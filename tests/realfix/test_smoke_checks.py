"""Offline tests for the pre-submit smoke check (fake container runner)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from experiments.realfix.smoke_checks import (
    SMOKE_VERSION,
    SmokeCheckEvaluator,
    find_test_files_for_patch,
    module_name_for_path,
    modules_for_patch,
    normalize_patch_line_endings,
    parse_pytest_results,
)
from experiments.realfix_swebench_sandbox import OfficialSandboxError, evaluate_request
from tests.realfix.support import VALID_PATCH, WRONG_CONTEXT_PATCH, git, make_repository

_ADDED_FILE_PATCH = (
    "diff --git a/src/helper.py b/src/helper.py\n"
    "new file mode 100644\n"
    "index 0000000..ee07ae2\n"
    "--- /dev/null\n"
    "+++ b/src/helper.py\n"
    "@@ -0,0 +1 @@\n"
    "+HELPER = 1\n"
)

_DELETED_FILE_PATCH = (
    "diff --git a/src/gone.py b/src/gone.py\n"
    "deleted file mode 100644\n"
    "index f3ae1fa..0000000\n"
    "--- a/src/gone.py\n"
    "+++ /dev/null\n"
    "@@ -1 +0,0 @@\n"
    "-gone = 1\n"
)

_NON_PY_PATCH = (
    "diff --git a/README.md b/README.md\n"
    "--- a/README.md\n"
    "+++ b/README.md\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
)


def _task(commit: str, split: str = "dev") -> dict[str, str]:
    return {
        "instance_id": "owner__project-1",
        "repo": "owner/project",
        "problem_statement": "Fix the parser without changing tests.",
        "base_commit": commit,
        "split": split,
    }


def _dataset(tmp_path: Path) -> Path:
    path = tmp_path / "dataset.jsonl"
    path.write_text(
        json.dumps({"instance_id": "owner__project-1", "image": "fake-image:latest"}) + "\n",
        encoding="utf-8",
    )
    return path


def _fake_prepare(source_repo: Path):
    def prepare(task, repo_dir, timeout):
        Path(repo_dir).parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_repo, repo_dir, dirs_exist_ok=True)

    return prepare


class _FakeContainer:
    """Return canned import results in call order; record every invocation."""

    def __init__(self, results: list[tuple[int, str, str]]):
        self.results = list(results)
        self.calls: list[dict] = []

    def __call__(self, *, image, modules, repo_dir, timeout, **kwargs):
        self.calls.append({"image": image, "modules": list(modules), "repo_dir": Path(repo_dir)})
        return self.results.pop(0)


def _pass_result() -> tuple[int, str, str]:
    return 0, "SMOKE_FAILED_MODULES=\n", ""


def _fail_result(module: str, detail: str = "") -> tuple[int, str, str]:
    return (
        1,
        f"SMOKE_FAILED_MODULES={module}\n",
        f"Traceback (most recent call last):\nTypeError: {detail or 'import broke'}\n",
    )


class _FakeTestRunner:
    """Return canned pytest -v outputs in call order; record every invocation."""

    def __init__(self, results: list[tuple[int, str, str]]):
        self.results = list(results)
        self.calls: list[dict] = []

    def __call__(self, *, image, test_files, repo_dir, timeout, **kwargs):
        self.calls.append(
            {
                "image": image,
                "test_files": list(test_files),
                "repo_dir": Path(repo_dir),
                "timeout": timeout,
            }
        )
        return self.results.pop(0)


def _pytest_pass() -> tuple[int, str, str]:
    return 0, "tests/test_parser.py::test_ok PASSED [100%]\n", ""


def _pytest_fail() -> tuple[int, str, str]:
    return 1, "tests/test_parser.py::test_ok FAILED [100%]\n", ""


def _smoke(
    task,
    patch,
    dataset,
    work_root,
    container,
    prepare,
    test_runner=None,
):
    return evaluate_request(
        {
            "mode": "smoke",
            "task": task,
            "patch": patch,
            "allowed_feedback": (
                "dev-container-feedback" if task["split"] == "dev" else "existing-base-tests-only"
            ),
        },
        dataset=dataset,
        model_name="model-x",
        work_root=work_root,
        container_runner=container,
        test_runner=(
            test_runner
            if test_runner is not None
            else _FakeTestRunner([_pytest_pass(), _pytest_pass()])
        ),
        prepare_repo=prepare,
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("sympy/printing/latex.py", "sympy.printing.latex"),
        ("src/_pytest/mark/structures.py", "_pytest.mark.structures"),
        ("sklearn/compose/_column_transformer.py", "sklearn.compose._column_transformer"),
        ("xarray/core/__init__.py", "xarray.core"),
        ("src/parser.py", "parser"),
        ("a.py", "a"),
        ("pkg/__init__.py", "pkg"),
        ("README.md", None),
        ("weird-name/x.py", None),
    ],
)
def test_module_name_derivation(path, expected):
    assert module_name_for_path(path) == expected


def test_modules_for_patch_skips_deleted_files():
    assert modules_for_patch(VALID_PATCH + _DELETED_FILE_PATCH) == ["parser"]


def test_modules_for_patch_includes_added_files():
    assert modules_for_patch(VALID_PATCH + _ADDED_FILE_PATCH) == ["helper", "parser"]


def test_smoke_rejects_unknown_mode(tmp_path):
    _, commit = make_repository(tmp_path)
    with pytest.raises(OfficialSandboxError, match="unknown sandbox mode"):
        evaluate_request(
            {
                "mode": "bogus",
                "task": _task(commit),
                "patch": VALID_PATCH,
                "allowed_feedback": "dev-container-feedback",
            },
            dataset=tmp_path / "dataset.jsonl",
            model_name="model-x",
            work_root=tmp_path / "work",
        )


def test_smoke_rejects_bad_task_and_patch(tmp_path):
    _, commit = make_repository(tmp_path)
    bad_task = _task(commit)
    del bad_task["repo"]
    with pytest.raises(OfficialSandboxError, match="manifest fields"):
        evaluate_request(
            {
                "mode": "smoke",
                "task": bad_task,
                "patch": VALID_PATCH,
                "allowed_feedback": "dev-container-feedback",
            },
            dataset=tmp_path / "dataset.jsonl",
            model_name="model-x",
            work_root=tmp_path / "work",
        )
    with pytest.raises(OfficialSandboxError, match="patch must be a string"):
        evaluate_request(
            {
                "mode": "smoke",
                "task": _task(commit),
                "patch": 123,
                "allowed_feedback": "dev-container-feedback",
            },
            dataset=tmp_path / "dataset.jsonl",
            model_name="model-x",
            work_root=tmp_path / "work",
        )


def test_smoke_passes_when_all_modules_import(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is True
    assert result["error_tests"] == 0
    assert result["smoke"]["modules"] == ["parser"]
    assert result["smoke"]["inconclusive"] is False
    assert result["smoke"]["broken_modules"] == []
    assert result["smoke"]["import_stage"] == "passed"
    assert result["smoke"]["test_stage"] == "passed"
    assert result["smoke"]["test_files"] == ["tests/test_parser.py"]
    assert len(container.calls) == 2
    assert container.calls[0]["image"] == "fake-image:latest"
    assert container.calls[0]["modules"] == ["parser"]
    assert container.calls[0]["repo_dir"].exists()


def test_smoke_is_inconclusive_when_base_import_fails(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer(
        [
            _fail_result("parser", "No module named 'appdirs'"),
            _fail_result("parser", "No module named 'appdirs'"),
        ]
    )

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is True
    assert result["smoke"]["inconclusive"] is True
    assert result["smoke"]["inconclusive_modules"] == ["parser"]
    assert result["smoke"]["broken_modules"] == []
    assert "base commit" in result["feedback"]
    assert len(container.calls) == 2


def test_smoke_rejects_patch_that_breaks_a_base_import(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _fail_result("parser", "metaclass conflict")])

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is False
    assert result["error_tests"] == 1
    assert "parser" in result["feedback"]
    assert "metaclass conflict" in result["feedback"]
    assert result["smoke"]["broken_modules"] == ["parser"]
    assert result["smoke"]["inconclusive"] is False


def test_smoke_rejects_broken_module_even_with_an_inconclusive_one(tmp_path):
    repository, commit = make_repository(tmp_path)
    # helper is a new file: it cannot import at base (inconclusive), but
    # parser imports at base and breaks after the patch, so the patch is
    # rejected for parser regardless of helper.
    container = _FakeContainer(
        [
            (1, "SMOKE_FAILED_MODULES=helper\n", ""),
            (1, "SMOKE_FAILED_MODULES=parser\n", "TypeError: metaclass conflict\n"),
        ]
    )

    result = _smoke(
        _task(commit),
        VALID_PATCH + _ADDED_FILE_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is False
    assert result["smoke"]["broken_modules"] == ["parser"]
    assert result["smoke"]["inconclusive_modules"] == ["helper"]


def test_smoke_is_inconclusive_when_patch_does_not_apply(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result()])

    result = _smoke(
        _task(commit),
        WRONG_CONTEXT_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is True
    assert result["smoke"]["inconclusive"] is True
    assert "does not apply" in result["feedback"]
    assert len(container.calls) == 1


def test_smoke_is_allowed_for_held_out(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])

    result = _smoke(
        _task(commit, split="held_out"),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is True
    assert result["smoke"]["inconclusive"] is False


def test_smoke_passes_patch_touching_no_python_module(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([])

    result = _smoke(
        _task(commit),
        _NON_PY_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is True
    assert "no Python modules" in result["feedback"]
    assert container.calls == []


def test_smoke_empty_patch_is_not_sent_to_the_container(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([])

    result = _smoke(
        _task(commit),
        "",
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is True
    assert result["failed_tests"] == 1
    assert result["error_tests"] == 0
    assert result["feedback"] == "Empty patch; smoke check skipped."
    assert result["protected_paths"] == []
    smoke = result["smoke"]
    duration_seconds = smoke.pop("duration_seconds")
    assert isinstance(duration_seconds, float)
    assert duration_seconds >= 0
    assert smoke.pop("import_seconds") is None
    assert smoke.pop("test_seconds") is None
    assert smoke == {
        "version": SMOKE_VERSION,
        "modules": [],
        "inconclusive_modules": [],
        "broken_modules": [],
        "inconclusive": False,
        "import_stage": "skipped",
        "test_stage": "skipped",
        "test_files": [],
        "new_failures": [],
        "inconclusive_tests": [],
    }
    assert container.calls == []


def test_smoke_protected_paths_never_start_the_container(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([])
    protected = (
        "diff --git a/tests/test_parser.py b/tests/test_parser.py\n"
        "--- a/tests/test_parser.py\n"
        "+++ b/tests/test_parser.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-def test_ok():\n"
        "-    assert True\n"
        "+def test_ok():\n"
        "+    assert 1 == 1\n"
    )

    result = _smoke(
        _task(commit),
        protected,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
    )

    assert result["admissible"] is False
    assert result["protected_paths"] == ["tests/test_parser.py"]
    assert container.calls == []


_PROBE = (
    "import json, sys\n"
    "req = json.load(sys.stdin)\n"
    "patch = req.get('patch', '')\n"
    "smoke = {'version': 'realfix-smoke-check-v3', 'modules': ['parser'], "
    "'inconclusive_modules': [], 'broken_modules': [], 'inconclusive': False, "
    "'import_stage': 'passed', 'test_stage': 'passed', 'test_files': [], "
    "'new_failures': [], 'inconclusive_tests': [], 'duration_seconds': 1.5, "
    "'import_seconds': 0.5, 'test_seconds': 1.0}\n"
    "resp = {'admissible': True, 'failed_tests': 0, 'error_tests': 0, "
    "'feedback': 'probe pass', 'protected_paths': [], 'smoke': smoke}\n"
    "if 'BROKEN' in patch:\n"
    "    resp.update({'admissible': False, 'error_tests': 1, 'feedback': 'probe reject'})\n"
    "    smoke['broken_modules'] = ['parser']\n"
    "    smoke['import_stage'] = 'rejected'\n"
    "    smoke['test_stage'] = 'skipped'\n"
    "elif 'INCONCLUSIVE' in patch:\n"
    "    smoke['inconclusive'] = True\n"
    "    smoke['inconclusive_modules'] = ['parser']\n"
    "    smoke['import_stage'] = 'inconclusive'\n"
    "    smoke['test_stage'] = 'skipped'\n"
    "print(json.dumps(resp))\n"
)


def test_smoke_evaluator_records_pass_reject_and_inconclusive(tmp_path):
    evaluator = SmokeCheckEvaluator(
        [sys.executable, "-c", _PROBE], task=_task("a" * 40), timeout_seconds=10
    )

    assert evaluator("clean patch").admissible is True
    assert evaluator("BROKEN patch").admissible is False
    assert evaluator("INCONCLUSIVE patch").admissible is True

    assert evaluator.stats.as_dict() == {
        "checked": 3,
        "passed": 1,
        "rejected": 1,
        "inconclusive": 1,
        "import_checked": 3,
        "import_passed": 1,
        "import_rejected": 1,
        "import_inconclusive": 1,
        "test_checked": 1,
        "test_passed": 1,
        "test_rejected": 0,
        "test_inconclusive": 0,
        # The probe reports fixed durations, so the client accumulates the
        # server values: 3 x (1.5 total, 0.5 import, 1.0 test).
        "total_seconds": 4.5,
        "import_seconds": 1.5,
        "test_seconds": 3.0,
    }


def test_smoke_evaluator_fails_open_on_infrastructure_error(tmp_path):
    evaluator = SmokeCheckEvaluator(
        [sys.executable, "-c", "import sys; sys.exit(7)"],
        task=_task("a" * 40),
        timeout_seconds=10,
    )

    result = evaluator("clean patch")

    assert result.admissible is True
    assert "unavailable" in result.feedback
    stats = evaluator.stats.as_dict()
    # The probe never answered, so the client falls back to its own round
    # trip for total_seconds (non-deterministic) and records no stage times.
    total_seconds = stats.pop("total_seconds")
    assert isinstance(total_seconds, float)
    assert total_seconds >= 0
    assert stats.pop("import_seconds") == 0.0
    assert stats.pop("test_seconds") == 0.0
    assert stats == {
        "checked": 1,
        "passed": 0,
        "rejected": 0,
        "inconclusive": 1,
        "import_checked": 0,
        "import_passed": 0,
        "import_rejected": 0,
        "import_inconclusive": 0,
        "test_checked": 0,
        "test_passed": 0,
        "test_rejected": 0,
        "test_inconclusive": 0,
    }


def test_smoke_evaluator_validates_command_and_task():
    with pytest.raises(ValueError, match="non-empty string sequence"):
        SmokeCheckEvaluator([], task=_task("a" * 40))
    bad_task = _task("a" * 40)
    del bad_task["repo"]
    with pytest.raises(ValueError, match="manifest fields"):
        SmokeCheckEvaluator([sys.executable, "-c", "pass"], task=bad_task)


def test_evaluate_smoke_request_reports_missing_dataset_image(tmp_path):
    repository, commit = make_repository(tmp_path)
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(
        json.dumps({"instance_id": "other__task-9", "image": "fake-image:latest"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(OfficialSandboxError, match="not found in dataset"):
        _smoke(
            _task(commit),
            VALID_PATCH,
            dataset,
            tmp_path / "work",
            _FakeContainer([]),
            _fake_prepare(repository),
        )


def test_parse_pytest_results():
    stdout = (
        "tests/test_parser.py::test_ok PASSED [100%]\n"
        "tests/test_parser.py::test_broken FAILED [ 50%]\n"
        "tests/test_parser.py::test_skip SKIPPED [ 75%]\n"
        "tests/test_parser.py::test_error ERROR [ 90%]\n"
        "ERROR collecting tests/test_other.py\n"
        "PASSED\n"
        "some test printed tests/test_parser.py::test_fake PASSED\n"
    )
    results, errors = parse_pytest_results(stdout, ["tests/test_parser.py", "tests/test_other.py"])

    assert results == {
        "tests/test_parser.py::test_ok": "PASSED",
        "tests/test_parser.py::test_broken": "FAILED",
        "tests/test_parser.py::test_skip": "SKIPPED",
        "tests/test_parser.py::test_error": "ERROR",
    }
    assert errors == ["tests/test_other.py"]


def test_normalize_patch_line_endings():
    assert normalize_patch_line_endings("a\r\nb\rc\n") == "a\nb\nc\n"
    assert normalize_patch_line_endings(VALID_PATCH) == VALID_PATCH


def test_test_files_for_patch_finds_conventional_test_file(tmp_path):
    repository, _ = make_repository(tmp_path)

    assert find_test_files_for_patch(repository, VALID_PATCH, timeout=30) == [
        "tests/test_parser.py"
    ]
    assert find_test_files_for_patch(repository, _NON_PY_PATCH, timeout=30) == []


def test_test_files_for_patch_finds_testing_layout_and_skips_helpers(tmp_path):
    """pytest keeps tests under testing/; helper modules there are not tests."""
    repository = tmp_path / "repo-testing"
    (repository / "src").mkdir(parents=True)
    (repository / "testing" / "python").mkdir(parents=True)
    (repository / "src" / "parser.py").write_text(
        'VALUE = "old"\n\ndef parse(text):\n    return text\n', encoding="utf-8"
    )
    (repository / "testing" / "test_parser.py").write_text(
        "from src.parser import parse\n\ndef test_ok():\n    assert True\n", encoding="utf-8"
    )
    (repository / "testing" / "python" / "fixtures.py").write_text(
        "from src.parser import parse\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repository)],
        capture_output=True,
        text=True,
        check=True,
    )
    git(repository, "config", "user.email", "realfix@example.invalid")
    git(repository, "config", "user.name", "RealFix Test")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "base")

    assert find_test_files_for_patch(repository, VALID_PATCH, timeout=30) == [
        "testing/test_parser.py"
    ]


def test_smoke_stage2_rejects_new_test_failure(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _FakeTestRunner([_pytest_pass(), _pytest_fail()])

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    assert result["admissible"] is False
    assert result["error_tests"] == 1
    assert "tests/test_parser.py::test_ok" in result["feedback"]
    assert result["smoke"]["import_stage"] == "passed"
    assert result["smoke"]["test_stage"] == "rejected"
    assert result["smoke"]["test_files"] == ["tests/test_parser.py"]
    assert result["smoke"]["new_failures"] == ["tests/test_parser.py::test_ok"]
    assert len(container.calls) == 2
    assert len(test_runner.calls) == 2
    assert test_runner.calls[0]["test_files"] == ["tests/test_parser.py"]
    assert test_runner.calls[0]["timeout"] == 300


def test_smoke_stage2_inconclusive_when_test_fails_at_base(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _FakeTestRunner([_pytest_fail(), _pytest_fail()])

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    # The only test already fails at base, so the stage cannot vouch for the
    # patch either way: inconclusive, never a rejection.
    assert result["admissible"] is True
    assert result["smoke"]["test_stage"] == "inconclusive"
    assert result["smoke"]["inconclusive"] is True
    assert "no test passed at the base commit" in result["feedback"]
    assert result["smoke"]["new_failures"] == []


def test_smoke_stage2_inconclusive_when_no_test_files_found(tmp_path):
    repository, commit = make_repository(tmp_path)
    (repository / "src" / "uncovered.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "add uncovered module")
    commit = git(repository, "rev-parse", "HEAD").strip()
    uncovered_patch = (
        "diff --git a/src/uncovered.py b/src/uncovered.py\n"
        "--- a/src/uncovered.py\n"
        "+++ b/src/uncovered.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
    )
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _FakeTestRunner([])

    result = _smoke(
        _task(commit),
        uncovered_patch,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    assert result["admissible"] is True
    assert result["smoke"]["test_stage"] == "inconclusive"
    assert result["smoke"]["test_files"] == []
    assert "no test files cover the touched modules" in result["feedback"]
    assert test_runner.calls == []


class _RaisingTestRunner:
    """Raise the same exception on every test-run invocation."""

    def __init__(self, exc: BaseException):
        self.exc = exc
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        raise self.exc


def test_smoke_stage2_fails_open_on_test_timeout(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _RaisingTestRunner(subprocess.TimeoutExpired("docker", 300))

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    assert result["admissible"] is True
    assert result["smoke"]["import_stage"] == "passed"
    assert result["smoke"]["test_stage"] == "inconclusive"
    assert "base test run failed" in result["feedback"]


def test_smoke_stage2_inconclusive_when_test_run_produces_no_results(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _FakeTestRunner([(1, "usage: pytest [options]\n", "unrecognized arguments")])

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    assert result["admissible"] is True
    assert result["smoke"]["test_stage"] == "inconclusive"
    assert "base test run failed" in result["feedback"]


def test_smoke_applies_crlf_patch(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _FakeTestRunner([_pytest_pass(), _pytest_pass()])
    crlf_patch = VALID_PATCH.replace("\n", "\r\n")

    result = _smoke(
        _task(commit),
        crlf_patch,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    # The patch is normalized to LF before parsing and applying, so a
    # Windows-style patch applies and passes both stages.
    assert result["admissible"] is True
    assert result["smoke"]["import_stage"] == "passed"
    assert result["smoke"]["test_stage"] == "passed"
    assert len(container.calls) == 2
    assert len(test_runner.calls) == 2


def test_smoke_response_records_duration(tmp_path):
    repository, commit = make_repository(tmp_path)
    container = _FakeContainer([_pass_result(), _pass_result()])
    test_runner = _FakeTestRunner([_pytest_pass(), _pytest_pass()])

    result = _smoke(
        _task(commit),
        VALID_PATCH,
        _dataset(tmp_path),
        tmp_path / "work",
        container,
        _fake_prepare(repository),
        test_runner,
    )

    assert result["admissible"] is True
    smoke = result["smoke"]
    assert isinstance(smoke["duration_seconds"], float)
    assert smoke["duration_seconds"] >= 0
    assert isinstance(smoke["import_seconds"], float)
    assert smoke["import_seconds"] >= 0
    assert isinstance(smoke["test_seconds"], float)
    assert smoke["test_seconds"] >= 0
