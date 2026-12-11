import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from words import count_words  # noqa: E402


def check(got, want, msg):
    assert got == want, "%s: got %r, want %r" % (msg, got, want)


check(count_words("hello world"), 2, "basic")
check(count_words("hi, there!"), 2, "punctuation not a word")
check(count_words("a bb ccc"), 2, "single-char words are ignored")
check(count_words(""), 0, "empty")
check(count_words("2026 is here"), 2, "digits count, single digit ignored")

print("5 tests passed")
