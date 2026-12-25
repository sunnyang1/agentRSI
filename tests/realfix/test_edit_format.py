"""Tests for structured edits and deterministic diff construction."""

from __future__ import annotations

import subprocess

import pytest

from experiments.realfix.edit_format import Edit, EditFormatError, build_patch, parse_edits
from experiments.realfix_context import GitRepositoryReader
from tests.realfix.support import make_repository


def _apply(repository, patch: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), "apply", "--check", "-"],
        input=patch,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_parse_fenced_edits():
    text = (
        "Here you go:\n```json\n"
        '{"edits": [{"path": "src/parser.py", "old": "a", "new": "b"}]}\n'
        "```\n"
    )

    edits = parse_edits(text)

    assert edits == [Edit(path="src/parser.py", old="a", new="b")]


def test_parse_bare_list_and_single_edit_object():
    assert parse_edits('[{"path": "x.py", "old": "a", "new": "b"}]') == [
        Edit(path="x.py", old="a", new="b")
    ]
    assert parse_edits('{"path": "x.py", "old": "a", "new": "b"}') == [
        Edit(path="x.py", old="a", new="b")
    ]


def test_non_json_returns_none_and_bad_shape_raises():
    assert parse_edits("diff --git a/x b/x") is None
    with pytest.raises(EditFormatError, match="edits"):
        parse_edits('{"edits": "not a list"}')
    with pytest.raises(EditFormatError, match="path"):
        parse_edits('{"edits": [{"path": "", "old": "a", "new": "b"}]}')


def test_build_patch_produces_an_applicable_diff(tmp_path):
    repository, commit = make_repository(tmp_path)

    patch = build_patch(
        repository,
        commit,
        [Edit(path="src/parser.py", old='VALUE = "old"', new='VALUE = "new"')],
    )

    assert patch.startswith("diff --git a/src/parser.py b/src/parser.py\n")
    assert 'VALUE = "new"' in patch
    assert _apply(repository, patch).returncode == 0


def test_range_edit_replaces_numbered_lines(tmp_path):
    repository, commit = make_repository(tmp_path)

    patch = build_patch(
        repository,
        commit,
        [Edit(path="src/parser.py", start_line=1, end_line=1, new='VALUE = "new"')],
    )

    assert 'VALUE = "new"' in patch
    assert _apply(repository, patch).returncode == 0


def test_build_patch_rejects_truncated_python_edit(tmp_path):
    """A truncated replacement ("if (") must be rejected, not turned into a patch."""
    repository, commit = make_repository(tmp_path)

    with pytest.raises(EditFormatError, match="invalid Python syntax"):
        build_patch(
            repository,
            commit,
            [Edit(path="src/parser.py", start_line=1, end_line=1, new="    if (")],
        )


def test_build_patch_accepts_multiline_python_block(tmp_path):
    """A complete multi-line replacement must still pass the syntax gate."""
    repository, commit = make_repository(tmp_path)

    patch = build_patch(
        repository,
        commit,
        [
            Edit(
                path="src/parser.py",
                start_line=1,
                end_line=1,
                new='VALUE = "new"\nif VALUE:\n    VALUE = "used"',
            )
        ],
    )

    assert "if VALUE:" in patch
    assert _apply(repository, patch).returncode == 0


def test_range_edit_rejects_out_of_bounds(tmp_path):
    repository, commit = make_repository(tmp_path)

    with pytest.raises(EditFormatError, match="outside"):
        build_patch(
            repository,
            commit,
            [Edit(path="src/parser.py", start_line=1, end_line=99, new="x")],
        )


def test_numbered_context_exposes_line_numbers(tmp_path):
    repository, commit = make_repository(tmp_path)

    context = GitRepositoryReader(repository).context(commit, "fix the parser", numbered=True)

    assert '     1 | VALUE = "old"' in context
    assert "     4 |     return text" in context


def test_build_patch_rejects_missing_ambiguous_noop_and_protected_edits(tmp_path):
    repository, commit = make_repository(tmp_path)

    with pytest.raises(EditFormatError, match="not found"):
        build_patch(repository, commit, [Edit("src/parser.py", "MISSING", "x")])
    with pytest.raises(EditFormatError, match="appears"):
        build_patch(repository, commit, [Edit("src/parser.py", "text", "value")])
    with pytest.raises(EditFormatError, match="do not change"):
        build_patch(repository, commit, [Edit("src/parser.py", "VALUE", "VALUE")])
    with pytest.raises(EditFormatError, match="protected"):
        build_patch(repository, commit, [Edit("tests/test_parser.py", "assert", "assert")])


def test_build_patch_handles_multiple_files(tmp_path):
    repository, commit = make_repository(tmp_path)
    (repository / "src" / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-q", "-m", "other"], check=True)
    commit = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    patch = build_patch(
        repository,
        commit,
        [
            Edit("src/parser.py", 'VALUE = "old"', 'VALUE = "new"'),
            Edit("src/other.py", "OTHER = 1", "OTHER = 2"),
        ],
    )

    assert patch.count("diff --git") == 2
    assert _apply(repository, patch).returncode == 0
