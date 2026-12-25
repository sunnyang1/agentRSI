"""Tests for tolerant diff extraction, hunk repair, and path classification."""

from __future__ import annotations

import pytest

from experiments.realfix.patch_policy import (
    PatchFormatError,
    changed_paths,
    extract_diff,
    normalize_patch,
    protected_paths,
    repair_hunk_headers,
)

_VALID = """diff --git a/src/parser.py b/src/parser.py
--- a/src/parser.py
+++ b/src/parser.py
@@ -1,3 +1,3 @@
-VALUE = "old"
+VALUE = "new"
 def parse(text):
     return text
"""


def test_valid_patch_passes_through_unchanged():
    assert normalize_patch(_VALID) == _VALID


def test_short_hunk_header_is_repaired_from_the_body():
    miscounted = _VALID.replace("@@ -1,3 +1,3 @@", "@@ -1 +1 @@")

    repaired, repairs = repair_hunk_headers(miscounted)

    assert repairs == 1
    assert "@@ -1,3 +1,3 @@" in repaired
    assert normalize_patch(miscounted) == _VALID


def test_long_hunk_header_is_repaired_down():
    miscounted = _VALID.replace("@@ -1,3 +1,3 @@", "@@ -1,9 +1,9 @@")

    repaired, _ = repair_hunk_headers(miscounted)

    assert "@@ -1,3 +1,3 @@" in repaired


def test_extraction_keeps_body_lines_beyond_the_declared_counts():
    text = (
        "Here is the fix:\n\n"
        "```diff\n"
        + _VALID.replace("@@ -1,3 +1,3 @@", "@@ -1 +1 @@")
        + "```\n\nThis should resolve the issue.\n"
    )

    extracted = extract_diff(text)

    assert extracted.startswith("diff --git ")
    assert extracted.count("\n") == _VALID.count("\n")
    assert normalize_patch(text) == _VALID


def test_headerless_diff_is_accepted():
    headerless = _VALID.split("diff --git a/src/parser.py b/src/parser.py\n", 1)[1]
    text = "```diff\n" + headerless + "```\n"

    assert normalize_patch(text) == headerless


def test_prose_only_and_empty_inputs_produce_no_patch():
    assert extract_diff("") == ""
    assert extract_diff("I could not find a fix.") == ""
    assert normalize_patch("") == ""


def test_trailing_prose_after_patch_is_dropped():
    text = _VALID + "\nExplanation: this replaces the old value.\n"

    assert normalize_patch(text) == _VALID


def test_changed_and_protected_paths():
    patch = _VALID.replace("src/parser.py", "tests/test_parser.py")

    assert changed_paths(patch) == ["tests/test_parser.py"]
    assert protected_paths(patch) == ["tests/test_parser.py"]
    assert protected_paths(_VALID) == []


def test_absolute_and_parent_paths_are_protected():
    patch = _VALID.replace("a/src/parser.py", "a/../src/parser.py").replace(
        "b/src/parser.py", "b/../src/parser.py"
    )

    assert protected_paths(patch)


def test_non_diff_text_raises_format_error():
    with pytest.raises(PatchFormatError):
        changed_paths("diff --git a/x b/x\n@@ broken @@\n")
