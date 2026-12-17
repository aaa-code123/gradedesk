import io
import zipfile

import pytest

from app.services import annotations, queries
from app.services.annotations import Comment, annotated_source, split_lines
from app.services.pdf_fonts import find_fonts


def _c(line, body, color="#d32f2f"):
    return {line: [Comment(line, 1, line, color, body)]}


def test_split_lines_matches_display():
    assert split_lines("a\r\nb\n") == ["a", "b"]
    assert split_lines("a\rb") == ["a", "b"]
    assert split_lines("") == [""]
    assert split_lines("a\n\n") == ["a", ""]


def test_php_uses_html_or_php_comments_by_position():
    code = "<p>hi</p>\n<?php\n    echo 1;\n?>\n<p>end</p>\n"
    comments = {**_c(1, "標題"), **_c(3, "少了分號?> 測試"), **_c(5, "結尾 --> 測試")}
    out = annotated_source(code.encode(), "a.php", comments).decode()
    assert out.splitlines() == [
        "<!-- 【助教】標題 -->",
        "<p>hi</p>",
        "<?php",
        "    // 【助教】少了分號?＞ 測試",
        "    echo 1;",
        "?>",
        "<!-- 【助教】結尾 --＞ 測試 -->",
        "<p>end</p>",
    ]


def test_comment_styles_and_unsupported():
    assert annotated_source(b"SELECT 1;", "q.sql", _c(1, "x")).decode() == "-- 【助教】x\nSELECT 1;"
    assert annotated_source(b"a{}", "s.css", _c(1, "x */ y")).decode() == "/* 【助教】x *／ y */\na{}"
    assert annotated_source(b"hello", "r.txt", _c(1, "x")).decode() == "【助教】x\nhello"
    assert annotated_source(b"\tx = 1", "a.py", _c(1, "第一行\n第二行")).decode() == "\t# 【助教】第一行\n\t# 　　　　第二行\n\tx = 1"
    for name in ("a.json", "a.ipynb", "a.csv"):
        assert annotated_source(b"{}", name, _c(1, "x")) is None
        assert not annotations.supports_source(name)


def test_source_keeps_encoding_newlines_and_bom():
    big5 = "SELECT 姓名\r\nFROM 學生;\r\n".encode("cp950")
    out = annotated_source(big5, "q.sql", _c(2, "資料表名稱"))
    assert out == "SELECT 姓名\r\n-- 【助教】資料表名稱\r\nFROM 學生;\r\n".encode("cp950")
    bom = b"\xef\xbb\xbf<?php echo 1;"
    assert annotated_source(bom, "a.php", _c(1, "x")).startswith(b"\xef\xbb\xbf<!-- ")
    assert not annotated_source(b"<?php echo 1;", "a.php", _c(1, "x")).startswith(b"\xef\xbb\xbf")
    # 讀不出編碼（亂碼）時不改原檔，只能輸出 PDF
    assert annotated_source(b"\xff\xfe\xfa bad", "a.sql", _c(1, "x")) is None


def test_pdf_without_fonts_gives_clear_error(monkeypatch):
    monkeypatch.setattr("app.services.pdf_fonts.find_fonts", lambda: None)
    with pytest.raises(annotations.FontsMissing, match="原檔加註解"):
        annotations.annotated_pdf("t", "s", [])


def _sample(client, db):
    location = client.post("/samples", follow_redirects=False).headers["location"]
    assignment_id = int(location.rsplit("/", 1)[1])
    subs = {row["account"]: row["id"] for row in queries.list_submissions(db, assignment_id)}
    submission_id = subs["S11000001"]
    file_id = next(r["id"] for r in queries.list_files(db, submission_id) if r["rel_path"].endswith("index.html"))
    return assignment_id, submission_id, file_id, subs


def test_add_edit_delete_comments(client, db):
    assignment_id, submission_id, file_id, subs = _sample(client, db)
    base = f"/assignments/{assignment_id}/submissions/{submission_id}"
    page = client.get(base).text
    assert f'id="f{file_id}-L1"' in page and f'id="cf-{file_id}"' in page and "annotate.js" in page
    assert "下載批改檔" not in page

    response = client.post(f"{base}/comments", data={"file_id": file_id, "line": 2, "color": "#1565c0",
                                                      "body": "請加上 lang 屬性"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].endswith(f"#f{file_id}-L2")
    client.post(f"{base}/comments", data={"file_id": file_id, "line": 3, "color": "custom",
                                          "custom_color": "#FF4081", "body": "", "preset": "網頁沒有標題"})
    stored = annotations.list_comments(db, submission_id)[file_id]
    assert stored[2][0].body == "請加上 lang 屬性" and stored[2][0].color == "#1565c0"
    assert stored[3][0].body == "網頁沒有標題" and stored[3][0].color == "#ff4081"

    page = client.get(base).text
    assert 'data-color="#1565c0"' in page and "請加上 lang 屬性" in page and "下載批改檔" in page

    # 驗證：行號、顏色、空白內容、別份作業的檔案
    for data, message in (({"line": 9999, "body": "x"}, "行號"), ({"line": 1, "color": "red", "body": "x"}, "顏色"),
                          ({"line": 1, "body": " "}, "請輸入")):
        response = client.post(f"{base}/comments", data={"file_id": file_id, "color": "#d32f2f", **data},
                               follow_redirects=False)
        assert message in client.get(response.headers["location"]).text
    other = subs["S11000006"]
    response = client.post(f"/assignments/{assignment_id}/submissions/{other}/comments",
                           data={"file_id": file_id, "line": 1, "body": "x"}, follow_redirects=False)
    assert "不能加逐行註解" in client.get(response.headers["location"]).text

    comment_id = stored[2][0].id
    client.post(f"{base}/comments/{comment_id}", data={"color": "#2e7d32", "body": "改過了"})
    assert annotations.list_comments(db, submission_id)[file_id][2][0].body == "改過了"
    # 從別份作業的網址不能改
    assert client.post(f"/assignments/{assignment_id}/submissions/{other}/comments/{comment_id}",
                       data={"body": "x"}).status_code == 404
    client.post(f"{base}/comments/{comment_id}", data={"delete": "1"})
    assert 2 not in annotations.list_comments(db, submission_id)[file_id]


def test_download_annotated_files(client, db):
    assignment_id, submission_id, file_id, _ = _sample(client, db)
    base = f"/assignments/{assignment_id}/submissions/{submission_id}"
    response = client.get(f"{base}/annotated?format=source", follow_redirects=False)
    assert "還沒有逐行註解" in client.get(response.headers["location"]).text
    client.post(f"{base}/comments", data={"file_id": file_id, "line": 1, "color": "#d32f2f", "body": "註解一"})

    source = client.get(f"{base}/annotated?format=source")
    assert source.status_code == 200 and "attachment" in source.headers["content-disposition"]
    assert "S11000001" in source.headers["content-disposition"]
    assert source.content.decode("utf-8").startswith("<!-- 【助教】註解一 -->")

    if find_fonts() is None:
        pytest.skip("這台電腦沒有中文字型，PDF 部分不測")
    pdf = client.get(f"{base}/annotated?format=pdf")
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF")
    both = client.get(f"{base}/annotated?format=both")
    names = zipfile.ZipFile(io.BytesIO(both.content)).namelist()
    assert names == ["S11000001_範例學生甲_批改.pdf", "S11000001_範例學生甲_批改_index.html"]

    whole = client.get(f"/assignments/{assignment_id}/annotated.zip?format=both")
    assert zipfile.ZipFile(io.BytesIO(whole.content)).namelist() == names
    assert "1 位學生有逐行註解或畫記" in client.get(f"/assignments/{assignment_id}").text
    response = client.get(f"/assignments/{assignment_id}/annotated.zip?format=bad", follow_redirects=False)
    assert "不支援的格式" in client.get(response.headers["location"]).text
