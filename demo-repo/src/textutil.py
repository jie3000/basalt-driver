import re


def slugify(text):
    """把文本转成 URL 友好的 slug。"""
    text = text.lower()
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"[^a-z0-9-]", "", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def count_words(text):
    """统计文本里的单词数（按任意空白切分，忽略空串）。"""
    return len(text.split())