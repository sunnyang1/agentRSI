"""Offline CLI tests for controlled RealFix prediction generation."""

from __future__ import annotations

import argparse
import json
import sys

import pytest

from experiments.exp_fides_realfix_run import _base_url, _configuration, _extra_body, run
from experiments.realfix import RealFixError
from experiments.realfix.experiment_plan import build_experiment_plan
from experiments.realfix.model_client import ModelReply, ModelUsage
from experiments.realfix.smoke_checks import SMOKE_VERSION
from tests.realfix.test_experiment_plan import _manifest, _manifest_54


def _plan(manifest):
    return build_experiment_plan(
        manifest,
        model_name_or_path="model-x",
        scaffold="realfix-scaffold-v3",
        seed=7,
        token_budget=1000,
        model_call_budget=3,
    )


def _args(tmp_path, manifest, plan, arm="base", split="dev"):
    task = next(task for task in manifest["tasks"] if task["split"] == split)
    manifest_path = tmp_path / "manifest.json"
    plan_path = tmp_path / "plan.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    return argparse.Namespace(
        manifest=manifest_path,
        plan=plan_path,
        arm=arm,
        instance_id=[task["instance_id"]],
        resume=False,
        allow_held_out=False,
        base_url="http://127.0.0.1:8000/v1",
        api_key_env="TEST_REALFIX_KEY",
        extra_body=None,
        disable_thinking=False,
        max_output_tokens=4096,
        reasoning_effort=None,
        model_timeout=10.0,
        repository_cache=tmp_path / "repositories",
        predictions=tmp_path / f"{arm}.jsonl",
        work_dir=tmp_path / "work",
        prompt_cost_per_million=None,
        completion_cost_per_million=None,
        sandbox_timeout=10.0,
        sandbox_command=None,
    )


def test_disable_thinking_conflicts_with_extra_body(tmp_path):
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest))
    args.disable_thinking = True
    args.extra_body = '{"thinking": {"type": "enabled"}}'

    with pytest.raises(RealFixError, match="conflicts"):
        run(args)


def test_cli_rejects_held_out_without_explicit_opt_in(tmp_path):
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest), split="held_out")

    with pytest.raises(RealFixError, match="--allow-held-out"):
        run(args)


def test_cli_rejects_multi_candidate_arm_without_sandbox(tmp_path):
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest), arm="greedy")

    with pytest.raises(RealFixError, match="--sandbox-command"):
        run(args)


def test_base_url_rejects_embedded_credentials():
    with pytest.raises(RealFixError, match="credentials"):
        _base_url("https://user:secret@example.invalid/v1")


def test_configuration_accepts_parameterized_task_total(tmp_path):
    manifest = _manifest_54()
    plan = build_experiment_plan(
        manifest,
        model_name_or_path="model-x",
        scaffold="realfix-scaffold-v3",
        seed=7,
        token_budget=1000,
        model_call_budget=3,
        expected_total=54,
    )
    assert _configuration(manifest, plan, "base")["model_name_or_path"] == "model-x"

    plan_30 = _plan(_manifest(tmp_path))
    with pytest.raises(RealFixError, match="exactly 30"):
        _configuration(manifest, plan_30, "base")
    with pytest.raises(RealFixError, match="exactly 54"):
        _configuration(_manifest(tmp_path), plan, "base")


def test_extra_body_parser_requires_a_json_object():
    assert _extra_body(None) is None
    assert _extra_body('{"thinking": {"type": "disabled"}}') == {"thinking": {"type": "disabled"}}
    with pytest.raises(RealFixError, match="valid JSON"):
        _extra_body("{not json}")
    with pytest.raises(RealFixError, match="JSON object"):
        _extra_body('["thinking"]')


def test_offline_single_dev_cli_generation_is_not_an_official_eval(tmp_path, monkeypatch):
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest))
    patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"

    class FakeModel:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def generate(self, messages, *, seed, max_tokens=None, reasoning_effort=None):
            return ModelReply(
                text=patch,
                usage=ModelUsage(prompt_tokens=5, completion_tokens=7, total_tokens=12),
                raw_response={"id": "offline-cli", "choices": []},
            )

    class FakeReader:
        def __init__(self, repository):
            self.repository = repository

        def context(self, base_commit, problem_statement, **kwargs):
            return f"PROBLEM STATEMENT\n{problem_statement}\nBASE SOURCE\nVALUE = 1"

    monkeypatch.setattr("experiments.exp_fides_realfix_run.OpenAICompatibleClient", FakeModel)
    monkeypatch.setattr(
        "experiments.exp_fides_realfix_run.clone_github_repository",
        lambda repo, base_commit, cache_dir: tmp_path,
    )
    monkeypatch.setattr("experiments.exp_fides_realfix_run.GitRepositoryReader", FakeReader)

    class PassThroughGate:
        """The fake manifest has no real base commit; gate tests cover the gate."""

        def __init__(self, *args, **kwargs):
            from experiments.realfix.applicability_gate import GateStats

            self.stats = GateStats()

        def evaluate(self, patch):
            self.stats.checked += 1
            self.stats.passed += 1
            return None

    monkeypatch.setattr("experiments.realfix.repair_runner.PatchApplicabilityGate", PassThroughGate)
    monkeypatch.delenv(args.api_key_env, raising=False)

    result = run(args)

    assert result == {
        "status": "model_predictions_generated_not_officially_evaluated",
        "arm": "base",
        "prediction_count": 1,
        "full_manifest_validation": False,
        "official_evaluation": "not_run",
    }
    prediction = json.loads(args.predictions.read_text(encoding="utf-8"))
    assert prediction["model_patch"] == patch
    assert prediction["model_name_or_path"] == "model-x"
    metadata = json.loads((args.work_dir / "base" / "client.json").read_text(encoding="utf-8"))
    assert metadata["api_key_env_set"] is False
    assert metadata["official_evaluation"] == "not_run"


def _stub_generation(tmp_path, monkeypatch):
    """Make run() deterministic and offline; return the fake model's patch."""
    patch_text = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"

    class FakeModel:
        def __init__(self, **kwargs):
            pass

        def generate(self, messages, *, seed, max_tokens=None, reasoning_effort=None):
            from experiments.realfix.model_client import ModelReply, ModelUsage

            return ModelReply(
                text=patch_text,
                usage=ModelUsage(prompt_tokens=5, completion_tokens=7, total_tokens=12),
                raw_response={"id": "offline", "choices": []},
            )

    class FakeReader:
        def __init__(self, repository):
            pass

        def context(self, base_commit, problem_statement, **kwargs):
            return "BASE SOURCE"

    class PassThroughGate:
        def __init__(self, *args, **kwargs):
            from experiments.realfix.applicability_gate import GateStats

            self.stats = GateStats()

        def evaluate(self, patch):
            self.stats.checked += 1
            self.stats.passed += 1
            return None

    monkeypatch.setattr("experiments.exp_fides_realfix_run.OpenAICompatibleClient", FakeModel)
    monkeypatch.setattr(
        "experiments.exp_fides_realfix_run.clone_github_repository",
        lambda repo, base_commit, cache_dir: tmp_path,
    )
    monkeypatch.setattr("experiments.exp_fides_realfix_run.GitRepositoryReader", FakeReader)
    monkeypatch.setattr("experiments.realfix.repair_runner.PatchApplicabilityGate", PassThroughGate)
    return patch_text


def test_instance_ids_with_trailing_cr_are_normalised(tmp_path, monkeypatch):
    """Windows pipelines append CR to IDs; they must still match the manifest."""
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest))
    task_id = args.instance_id[0]
    args.instance_id = [task_id + "\r"]
    _stub_generation(tmp_path, monkeypatch)
    monkeypatch.delenv(args.api_key_env, raising=False)

    result = run(args)
    assert result["prediction_count"] == 1
    assert json.loads(args.predictions.read_text(encoding="utf-8"))["instance_id"] == task_id


def test_resume_appends_and_skips_completed_ids(tmp_path, monkeypatch):
    """--resume must keep prior predictions and only generate the remaining tasks."""
    manifest = _manifest(tmp_path)
    plan = _plan(manifest)
    args = _args(tmp_path, manifest, plan)
    dev_ids = [task["instance_id"] for task in manifest["tasks"] if task["split"] == "dev"]
    if len(dev_ids) < 2:
        pytest.skip("fixture needs at least two dev tasks")
    args.instance_id = dev_ids
    args.resume = True
    patch_text = _stub_generation(tmp_path, monkeypatch)
    monkeypatch.delenv(args.api_key_env, raising=False)

    partial = args.predictions.with_name(args.predictions.name + ".partial")
    prior = {"instance_id": dev_ids[0], "model_patch": "prior patch"}
    partial.write_text(json.dumps(prior) + "\n", encoding="utf-8")

    result = run(args)
    rows = [json.loads(line) for line in args.predictions.read_text(encoding="utf-8").splitlines()]
    assert result["prediction_count"] == len(dev_ids)
    assert rows[0] == prior
    assert {row["instance_id"] for row in rows[1:]} == set(dev_ids[1:])
    assert all(row["model_patch"] == patch_text for row in rows[1:])


_PROBE = (
    "import json, sys\n"
    "req = json.load(sys.stdin)\n"
    "print(json.dumps({'admissible': True, 'failed_tests': 0, 'error_tests': 0, "
    "'feedback': 'probe ok', 'protected_paths': [], "
    "'smoke': {'version': 'realfix-smoke-check-v3', 'modules': [], "
    "'inconclusive_modules': [], 'broken_modules': [], 'inconclusive': False, "
    "'import_stage': 'passed', 'test_stage': 'passed', 'test_files': [], "
    "'new_failures': [], 'inconclusive_tests': []}}))\n"
)


def _trace(tmp_path, args):
    traces = list((args.work_dir / "base").glob("*/trace.json"))
    assert len(traces) == 1
    return json.loads(traces[0].read_text(encoding="utf-8"))


def test_cli_builds_smoke_evaluator_from_sandbox_command(tmp_path, monkeypatch):
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest))
    _stub_generation(tmp_path, monkeypatch)
    args.sandbox_command = [sys.executable, "-c", _PROBE]
    monkeypatch.delenv(args.api_key_env, raising=False)

    result = run(args)

    assert result["prediction_count"] == 1
    pipeline = _trace(tmp_path, args)["patch_pipeline"]
    assert pipeline["smoke_check"] == SMOKE_VERSION
    stats = pipeline["smoke_stats"]
    # The probe reports no durations, so the client falls back to its own
    # round trip for total_seconds (non-deterministic) and no stage times.
    total_seconds = stats.pop("total_seconds")
    assert isinstance(total_seconds, float)
    assert total_seconds >= 0
    assert stats.pop("import_seconds") == 0.0
    assert stats.pop("test_seconds") == 0.0
    assert stats == {
        "checked": 1,
        "passed": 1,
        "rejected": 0,
        "inconclusive": 0,
        "import_checked": 1,
        "import_passed": 1,
        "import_rejected": 0,
        "import_inconclusive": 0,
        "test_checked": 1,
        "test_passed": 1,
        "test_rejected": 0,
        "test_inconclusive": 0,
    }


def test_cli_no_smoke_check_flag_skips_the_smoke_check(tmp_path, monkeypatch):
    manifest = _manifest(tmp_path)
    args = _args(tmp_path, manifest, _plan(manifest))
    _stub_generation(tmp_path, monkeypatch)
    args.sandbox_command = [sys.executable, "-c", _PROBE]
    args.no_smoke_check = True
    monkeypatch.delenv(args.api_key_env, raising=False)

    result = run(args)

    assert result["prediction_count"] == 1
    pipeline = _trace(tmp_path, args)["patch_pipeline"]
    assert pipeline["smoke_check"] == "not_configured"
    assert pipeline["smoke_stats"] == {
        "checked": 0,
        "passed": 0,
        "rejected": 0,
        "inconclusive": 0,
        "import_checked": 0,
        "import_passed": 0,
        "import_rejected": 0,
        "import_inconclusive": 0,
        "test_checked": 0,
        "test_passed": 0,
        "test_rejected": 0,
        "test_inconclusive": 0,
        "total_seconds": 0.0,
        "import_seconds": 0.0,
        "test_seconds": 0.0,
    }
