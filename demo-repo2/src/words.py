import re

# 单词候选片段：连续的字母或数字（标点、空格等会自然把它们切开）
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def count_words(text):
    """统计文本里的单词数。

    规则（与 tests/test_words.py 的期望一致）：
    - 单词只由字母或数字组成，标点符号不算单词的一部分；
    - 长度至少 2 个字符才算一个单词（单个字符的词被忽略）；
    - 至少要包含一个字母，纯数字串（如 "2026"）不计为单词。
    """
    return sum(
        1
        for word in _WORD_TOKEN_RE.findall(text)
        if len(word) >= 2 and any(ch.isalpha() for ch in word)
    )