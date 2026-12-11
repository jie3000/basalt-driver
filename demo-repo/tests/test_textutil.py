import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from textutil import count_words, slugify  # noqa: E402


def check(got, want, msg):
    assert got == want, "%s: got %r, want %r" % (msg, got, want)


check(slugify("Hello World"), "hello-world", "slug basic")
check(slugify("  A_B  c  "), "a-b-c", "slug underscore and trim")
check(slugify("Py3.12  is  great!"), "py312-is-great", "slug strip punctuation")
check(slugify("!!!"), "", "slug only punctuation")
check(count_words("a b  c"), 3, "count multiple spaces")
check(count_words(""), 0, "count empty")
check(count_words("one"), 1, "count single")

print("7 tests passed")
