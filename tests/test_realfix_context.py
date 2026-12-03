"""Offline tests for RealFix patch extraction and read-only repository context."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments.realfix_context import (
    GitRepositoryReader,
    RealFixContextError,
    clone_github_repository,
    extract_unified_diff,
)


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout.strip()


def _repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "fixture"
    repository.mkdir()
    _git(repository, "init", "--quiet")
    _git(repository, "config", "user.name", "RealFix Test")
    _git(repository, "config", "user.email", "realfix@example.invalid")

    files = {
        "README.md": "Fixture project documentation.\n",
        "src/alpha.py": 'VALUE = "base-alpha"\n',
        "src/zeta.py": 'VALUE = "base-zeta"\n',
        "src/long.py": "LONG = " + repr("x" * 2000) + "\n",
        "tests/test_solution.py": 'SECRET = "held-out test patch"\n',
        "src/binary.py": "print('placeholder')\n",
    }
    for name, content in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (repository / "src" / "binary.py").write_bytes(b"\x00\xffbinary\x00")
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "base")
    return repository, _git(repository, "rev-parse", "HEAD")


def _docs_heavy_repository(tmp_path: Path) -> tuple[Path, str]:
    """Repo shaped like the matplotlib-25332 failure: documentation files sort
    lexically before the source file the fix needs, and the problem statement
    never names that file, so it falls outside max_files under the old order.
    """
    repository = tmp_path / "docs-heavy"
    repository.mkdir()
    _git(repository, "init", "--quiet")
    _git(repository, "config", "user.name", "RealFix Test")
    _git(repository, "config", "user.email", "realfix@example.invalid")

    files = {
        "README.md": "Fixture project documentation.\n",
        "pyproject.toml": '[project]\nname = "fixture"\n',
        "doc/guide-a.rst": "Guide A.\n",
        "doc/guide-b.rst": "Guide B.\n",
        "doc/guide-c.rst": "Guide C.\n",
        "doc/guide-d.rst": "Guide D.\n",
        "doc/guide-e.rst": "Guide E.\n",
        "doc/guide-f.rst": "Guide F.\n",
        "doc/guide-g.rst": "Guide G.\n",
        "doc/guide-h.rst": "Guide H.\n",
        "lib/cbook.py": 'def align_labels():\n    return "aligned"\n',
    }
    for name, content in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "base")
    return repository, _git(repository, "rev-parse", "HEAD")


class RealFixContextTests(unittest.TestCase):
    def test_context_keeps_needed_source_when_docs_crowd_it_out(self):
        """Regression test for G1 (matplotlib-25332 shape).

        The problem statement never names the source file the fix needs, and
        documentation files sort lexically before it, so under the old
        mentioned -> documentation -> lexically sorted sources order the
        source file fell outside max_files and never reached the model.
        Code files must rank above prose documentation.
        """
        with tempfile.TemporaryDirectory() as temporary:
            repository, base_commit = _docs_heavy_repository(Path(temporary))
            statement = (
                "Bug: unable to pickle a figure after calling align_labels(); "
                "pickling fails with TypeError: cannot pickle "
                "'weakref.ReferenceType' object."
            )

            context = GitRepositoryReader(repository).context(base_commit, statement)

            self.assertIn("BEGIN FILE: lib/cbook.py", context)
            self.assertLess(
                context.index("BEGIN FILE: lib/cbook.py"),
                context.index("BEGIN FILE: doc/guide-a.rst"),
            )
            # Documentation is still present when the budget allows it.
            self.assertIn("BEGIN FILE: doc/guide-a.rst", context)

            numbered = GitRepositoryReader(repository).context(
                base_commit, statement, numbered=True
            )
            self.assertIn("     1 | def align_labels():", numbered)

    def test_extract_fenced_diff_ignores_surrounding_explanation(self):
        response = """I found the issue.
```diff
diff --git a/src/alpha.py b/src/alpha.py
index 1111111..2222222 100644
--- a/src/alpha.py
+++ b/src/alpha.py
@@ -1 +1 @@
-VALUE = "base-alpha"
+VALUE = "fixed"
```
This change fixes the issue."""

        self.assertEqual(
            extract_unified_diff(response),
            "diff --git a/src/alpha.py b/src/alpha.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/alpha.py\n"
            "+++ b/src/alpha.py\n"
            "@@ -1 +1 @@\n"
            '-VALUE = "base-alpha"\n'
            '+VALUE = "fixed"\n',
        )

    def test_extract_bare_multifile_diff_preserves_all_file_sections(self):
        response = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1 +1 @@
-old_a
+new_a
diff --git a/b.py b/b.py
--- a/b.py
+++ b/b.py
@@ -1 +1 @@
-old_b
+new_b

Explanation that is not part of the patch."""

        patch = extract_unified_diff(response)

        self.assertTrue(patch.startswith("diff --git a/a.py b/a.py\n"))
        self.assertIn("\ndiff --git a/b.py b/b.py\n", patch)
        self.assertTrue(patch.endswith("+new_b\n"))
        self.assertNotIn("Explanation", patch)

    def test_extract_diff_returns_empty_for_empty_or_non_diff_output(self):
        self.assertEqual(extract_unified_diff(""), "")
        self.assertEqual(
            extract_unified_diff("No patch is necessary.\n```text\nnot a diff\n```"), ""
        )

    def test_context_uses_base_versions_prioritizes_mentions_and_excludes_tests(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository, base_commit = _repository(Path(temporary))
            modified = repository / "src" / "alpha.py"
            modified.write_text('VALUE = "uncommitted-working-tree"\n', encoding="utf-8")
            (repository / "untracked.py").write_text("UNTRACKED = True\n", encoding="utf-8")
            status_before = _git(repository, "status", "--porcelain")
            statement = "Please fix src/zeta.py; the parser returns the wrong value."

            context = GitRepositoryReader(repository).context(base_commit, statement)

            self.assertIn(statement, context)
            self.assertIn('VALUE = "base-zeta"', context)
            self.assertIn('VALUE = "base-alpha"', context)
            self.assertNotIn("uncommitted-working-tree", context)
            self.assertNotIn("UNTRACKED", context)
            self.assertNotIn("held-out test patch", context)
            self.assertNotIn("tests/test_solution.py", context)
            self.assertNotIn("src/binary.py", context)
            self.assertLess(
                context.index("BEGIN FILE: src/zeta.py"), context.index("BEGIN FILE: README.md")
            )
            self.assertLess(
                context.index("BEGIN FILE: src/zeta.py"), context.index("BEGIN FILE: src/alpha.py")
            )
            self.assertEqual(
                modified.read_text(encoding="utf-8"), 'VALUE = "uncommitted-working-tree"\n'
            )
            self.assertEqual(_git(repository, "status", "--porcelain"), status_before)

    def test_context_enforces_file_and_character_limits_with_truncation(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository, base_commit = _repository(Path(temporary))
            reader = GitRepositoryReader(repository)
            statement = "Fix src/long.py and keep src/zeta.py unchanged."

            one_file = reader.context(base_commit, statement, max_files=1)
            self.assertEqual(one_file.count("--- BEGIN FILE:"), 1)
            self.assertIn("BEGIN FILE: src/long.py", one_file)
            self.assertNotIn("BEGIN FILE: src/zeta.py", one_file)

            full = reader.context(base_commit, "Fix src/long.py", max_files=1)
            limit = len(full) // 2
            truncated = reader.context(base_commit, "Fix src/long.py", max_files=1, max_chars=limit)
            self.assertLessEqual(len(truncated), limit)
            self.assertIn("BEGIN FILE: src/long.py", truncated)
            self.assertIn("[file truncated]", truncated)
            self.assertTrue(truncated.endswith("--- END FILE: src/long.py ---\n"))
            self.assertEqual(reader.context(base_commit, statement, max_chars=0), "")

    def test_context_rejects_non_commit_base_without_touching_worktree(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository, _ = _repository(Path(temporary))
            status_before = _git(repository, "status", "--porcelain")

            with self.assertRaisesRegex(RealFixContextError, "base_commit"):
                GitRepositoryReader(repository).context("not-a-commit", "Fix src/alpha.py")

            self.assertEqual(_git(repository, "status", "--porcelain"), status_before)

    def test_tree_does_not_force_blob_size_downloads_for_partial_clones(self):
        tree_record = b"100644 blob " + b"a" * 40 + b"\tsrc/alpha.py\0"
        with patch(
            "experiments.realfix_context._run_git",
            return_value=subprocess.CompletedProcess([], 0, tree_record, b""),
        ) as run_git:
            blobs = GitRepositoryReader(Path("unused"))._tree("b" * 40)

        self.assertEqual(len(blobs), 1)
        self.assertEqual(blobs[0].size, -1)
        self.assertNotIn("-l", run_git.call_args.args[0])

    def test_clone_uses_shallow_base_fetch_with_extended_timeouts(self):
        with (
            patch(
                "experiments.realfix_context._run_git",
                return_value=subprocess.CompletedProcess([], 0, b"", b""),
            ) as run_git,
            patch("experiments.realfix_context._commit_exists", return_value=False),
        ):
            clone_github_repository("owner/repo", "a" * 40, Path("unused-cache"))

        self.assertGreaterEqual(run_git.call_count, 3)
        self.assertTrue(all(call.kwargs.get("timeout") == 1800 for call in run_git.call_args_list))
        cat_file_calls = [
            call for call in run_git.call_args_list if call.args[0][:2] == ["cat-file", "-e"]
        ]
        self.assertTrue(cat_file_calls)
        self.assertTrue(all(call.kwargs["no_lazy_fetch"] for call in cat_file_calls))
        fetch_call = next(call for call in run_git.call_args_list if "fetch" in call.args[0])
        self.assertIn("--depth=1", fetch_call.args[0])

    def test_clone_retries_transient_network_failure(self):
        outcomes = [
            subprocess.CompletedProcess(["clone"], 1, b"", b"temporary disconnect"),
            subprocess.CompletedProcess(["clone"], 0, b"", b""),
            subprocess.CompletedProcess(["fetch"], 0, b"", b""),
            subprocess.CompletedProcess(["cat-file"], 0, b"", b""),
        ]

        with (
            patch("experiments.realfix_context._run_git", side_effect=outcomes) as run_git,
            patch("experiments.realfix_context._commit_exists", return_value=False),
        ):
            clone_github_repository("owner/repo", "a" * 40, Path("unused-cache"))

        clone_calls = [call for call in run_git.call_args_list if call.args[0][0] == "clone"]
        self.assertEqual(len(clone_calls), 2)

    def test_existing_image_cache_gets_safe_origin_remote(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "cache" / "owner" / "repo"
            (repository / ".git").mkdir(parents=True)
            outcomes = [
                subprocess.CompletedProcess(["remote"], 2, b"", b"no origin"),
                subprocess.CompletedProcess(["remote"], 0, b"", b""),
                subprocess.CompletedProcess(["fetch"], 0, b"", b""),
                subprocess.CompletedProcess(["cat-file"], 0, b"", b""),
            ]
            with (
                patch("experiments.realfix_context._run_git", side_effect=outcomes) as run_git,
                patch("experiments.realfix_context._commit_exists", return_value=False),
            ):
                clone_github_repository("owner/repo", "a" * 40, Path(temporary) / "cache")

        remote_add = next(
            call
            for call in run_git.call_args_list
            if call.args[0][:3] == ["remote", "add", "origin"]
        )
        self.assertIn("https://github.com/owner/repo.git", remote_add.args[0])

    def test_existing_remote_without_url_is_updated_not_duplicated(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "cache" / "owner" / "repo"
            (repository / ".git").mkdir(parents=True)
            outcomes = [
                subprocess.CompletedProcess(["config"], 1, b"", b""),
                subprocess.CompletedProcess(["remote", "add"], 128, b"", b"already exists"),
                subprocess.CompletedProcess(["remote", "set-url"], 0, b"", b""),
                subprocess.CompletedProcess(["fetch"], 0, b"", b""),
                subprocess.CompletedProcess(["cat-file"], 0, b"", b""),
            ]
            with (
                patch("experiments.realfix_context._run_git", side_effect=outcomes) as run_git,
                patch("experiments.realfix_context._commit_exists", return_value=False),
            ):
                clone_github_repository("owner/repo", "a" * 40, Path(temporary) / "cache")

        set_url = next(
            call
            for call in run_git.call_args_list
            if call.args[0][:3] == ["remote", "set-url", "origin"]
        )
        self.assertIn("https://github.com/owner/repo.git", set_url.args[0])

    def test_clone_rejects_invalid_repository_name_before_any_git_call(self):
        invalid_names = [
            "owner",
            "owner/repo/extra",
            "../repo",
            "owner//repo",
            "https://github.com/owner/repo",
        ]
        with tempfile.TemporaryDirectory() as temporary:
            for repo in invalid_names:
                with (
                    self.subTest(repo=repo),
                    patch(
                        "experiments.realfix_context.subprocess.run",
                        side_effect=AssertionError("Git must not be called"),
                    ),
                ):
                    with self.assertRaisesRegex(RealFixContextError, "owner/repo"):
                        clone_github_repository(repo, "a" * 40, Path(temporary) / "cache")


if __name__ == "__main__":
    unittest.main()
