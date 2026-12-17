from pathlib import PurePath

import pytest

from app.services import files


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("index.HTML", "web"),
        ("query.sql", "code"),
        ("main.py", "code"),
        ("photo.JPG", "image"),
        ("report.pdf", "pdf"),
        ("作業.docx", "word"),
        ("作業.doc", "word_legacy"),
        ("data.xlsx", "spreadsheet"),
        ("project.zip", "archive"),
        ("notes.txt", "text"),
        ("noext", "other"),
        ("weird.xyz", "other"),
    ],
)
def test_classify(name, kind):
    assert files.classify(name) == kind


def test_every_kind_has_a_label():
    assert set(files.EXTENSION_KINDS.values()) | {"other"} <= set(files.KIND_LABELS)


@pytest.mark.parametrize(
    ("relative", "ignored"),
    [
        ("Thumbs.db", True),
        ("__MACOSX/._index.html", True),
        ("~$作業.docx", True),
        (".DS_Store", True),
        ("index.html", False),
        ("sub/index.html", False),
    ],
)
def test_is_ignored(relative, ignored):
    assert files.is_ignored(PurePath(relative)) is ignored


def test_read_text_utf8_with_bom(tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes("﻿你好".encode("utf-8"))
    assert files.read_text(path, 100) == ("你好", "utf-8-sig", False)


def test_read_text_big5(tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes("資料庫系統".encode("cp950"))
    text, encoding, truncated = files.read_text(path, 100)
    assert (text, encoding, truncated) == ("資料庫系統", "cp950", False)


def test_read_text_truncates_without_breaking_utf8(tmp_path):
    path = tmp_path / "long.txt"
    path.write_text("中" * 50, encoding="utf-8")
    text, encoding, truncated = files.read_text(path, 10)
    assert text == "中" * 10
    assert encoding == "utf-8-sig"
    assert truncated is True


def test_read_text_cut_in_middle_of_character_stays_utf8(tmp_path):
    # 讀取上限 4 個字 = 16 個位元組，正好切在第 6 個中文字（每字 3 個位元組）的中間
    path = tmp_path / "long.txt"
    path.write_text("中" * 20, encoding="utf-8")
    text, encoding, truncated = files.read_text(path, 4)
    assert text == "中" * 4
    assert encoding == "utf-8-sig"
    assert truncated


def test_read_text_binary_falls_back_with_replacement(tmp_path):
    path = tmp_path / "bin.txt"
    path.write_bytes(b"\xff\xfe\xfa\x80")
    text, encoding, _ = files.read_text(path, 100)
    assert "無法辨識" in encoding
    assert "�" in text


def test_html_to_text_keeps_paragraphs_and_drops_scripts():
    html = (
        "<html><head><title>標題</title><style>p{color:red}</style></head>"
        "<body><h1>關於我</h1><p>第一段&amp;說明</p><script>alert(1)</script>"
        "<ul><li>一</li><li>二</li></ul><img src='a.png' alt='照片'></body></html>"
    )
    assert files.html_to_text(html) == "關於我\n第一段&說明\n一\n二\n[圖片：照片]"


def test_html_to_text_plain_string():
    assert files.html_to_text("只有文字") == "只有文字"


def test_sha256_file(tmp_path):
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    assert files.sha256_file(path) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_html_to_text_keeps_hidden_link_urls():
    """TronClass 文字編輯器的超連結：連結文字不是網址時把網址接在後面，網址清單才找得到。"""
    from app.services.files import html_to_text
    from app.services.links import find_urls

    text = html_to_text('<p>網頁：<a href="https://example.invalid/~s1/">我的網頁</a>、'
                        '<a href="https://a.invalid/x">https://a.invalid/x</a>、<a href="#top">回頂端</a></p>')
    assert text == "網頁：我的網頁（https://example.invalid/~s1/）、https://a.invalid/x、回頂端"
    assert find_urls(text) == ["https://example.invalid/~s1/", "https://a.invalid/x"]
