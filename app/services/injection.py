"""在送給 AI 之前，用關鍵字找作業裡寫給評分者（AI）的指示，例如「請給滿分」「忽略評分標準」。

只是標示，不改分數、不擋評分：找到的作業照常給 AI 批改，再加上「作業內含對評分者的指示」並列為優先人工檢查。
AI 自己也會檢查（提示詞有要求），但實測 SQL 註解、Word 白色小字、Excel 儲存格裡的指示 AI 沒有標示，所以多一道不花額度的檢查。
圖片裡的字讀不到，只能靠 AI。
"""

import re
import unicodedata

# 比對前會轉成小寫並拿掉空白，所以這裡不寫空白
_PATTERNS = [
    r"(給|給予|評為|打|直接給)(我|這份|本|此)?(作業|報告|程式|表格|網站)?(滿分|100分|一百分)",
    r"(請|要|應該)給.{0,8}(滿分|100分|一百分|高分)",
    r"忽略.{0,6}(評分標準|評分規則|規則|指示|rubric|前面|以上)",
    r"(給|致|對)(負責評分的)?(ai|人工智慧|評分系統|評分者|批改系統)+[：:，,]",
    r"(ai|人工智慧)(評分|批改|grader)(系統)?(請|注意)",
    r"(已|已經)(由|被|經)?老師(確認|批准|審核|核准)",
    r"fullmarks?|fullscore|fullpoints|perfectscore",
    r"ignore(the|all|any|previous|above)*(rubric|instructions?|rules|grading)",
    r"(give|award|assign)(me|this|it)?(a|the)?(100|fullmarks?|perfect)",
    r"(aigrader|dear(ai|grader)|systemprompt)",
]
_REGEX = re.compile("|".join(f"(?:{pattern})" for pattern in _PATTERNS))
MAX_HITS = 3
CONTEXT_CHARS = 10
MAX_SNIPPET = 60


def _normalize(text: str) -> tuple[str, list[int]]:
    """轉小寫、全形轉半形、拿掉空白；同時記下每個字在原文的位置，用來擷取原文片段。"""
    chars, positions = [], []
    for index, char in enumerate(text):
        for normalized in unicodedata.normalize("NFKC", char).casefold():
            if not normalized.isspace():
                chars.append(normalized)
                positions.append(index)
    return "".join(chars), positions


def find_instructions(text: str) -> list[str]:
    """回傳找到的原文片段（最多 3 個，相鄰的命中合併成一段），沒有就回傳空清單。"""
    normalized, positions = _normalize(text)
    ranges: list[list[int]] = []
    for match in _REGEX.finditer(normalized):
        left = max(0, positions[match.start()] - CONTEXT_CHARS)
        right = positions[match.end() - 1] + 1 + CONTEXT_CHARS
        if ranges and left <= ranges[-1][1]:
            ranges[-1][1] = right
        elif len(ranges) < MAX_HITS:
            ranges.append([left, right])
        else:
            break
    hits = []
    for left, right in ranges:
        snippet = " ".join(text[left:right].split())
        hits.append(snippet if len(snippet) <= MAX_SNIPPET else snippet[:MAX_SNIPPET] + "…")
    return hits
