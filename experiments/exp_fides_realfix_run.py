"""Generate real RealFix predictions with the pinned minimal model scaffold.

Example (one development task only; this does not run the official evaluator):
  python experiments/exp_fides_realfix_run.py run --manifest <manifest> \
    --plan <plan> --arm base --instance-id <id> --base-url http://localhost:8000/v1 \
    --repository-cache artifacts/repositories --predictions artifacts/base.pilot.jsonl \
    --work-dir artifacts/pilot

For iterative or governed arms, append ``--sandbox-command ...`` as the final
argument. That command must execute candidates in the official container or an
equivalent security sandbox; this CLI never falls back to host test execution.

With ``--sandbox-command``, a pre-submit smoke check runs in the same
container before the sandbox evaluator: it imports each touched Python
module at the base commit and after the patch, and rejects candidates that
break an import. ``--no-smoke-check`` disables it. Without a sandbox
command there is no smoke check.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from experiments.realfix import RealFixError
from experiments.realfix.experiment_plan import ARMS, manifest_digest, validate_predictions
from experiments.realfix.model_client import OpenAICompatibleClient
from experiments.realfix.repair_runner import (
    MAX_OUTPUT_TOKENS,
    SCAFFOLD_VERSION,
    ExternalSandboxEvaluator,
    RealFixTaskRunner,
)
from experiments.realfix.smoke_checks import SmokeCheckEvaluator
from experiments.realfix_context import (
    GitRepositoryReader,
    RealFixContextError,
    clone_github_repository,
)

TEMPERATURE = 0.0
TOP_P = 1.0


def _comparable_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in metadata.items() if key != "selected_instance_ids"}


def _read_json(path: str | Path) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RealFixError(f"expected a JSON object in {path}")
    return value


def _configuration(
    manifest: Mapping[str, Any], plan: Mapping[str, Any], arm: str
) -> Mapping[str, Any]:
    expected_total = plan.get("expected_total", 30)
    if (
        not isinstance(expected_total, int)
        or isinstance(expected_total, bool)
        or expected_total <= 0
    ):
        raise RealFixError("experiment plan must pin a positive expected_total")
    tasks = manifest.get("tasks")
    if not isinstance(tasks, list) or len(tasks) != expected_total:
        raise RealFixError(f"RealFix runner requires exactly {expected_total} manifest tasks")
    ids = [task.get("instance_id") for task in tasks if isinstance(task, dict)]
    if plan.get("manifest_sha256") != manifest_digest(manifest):
        raise RealFixError("experiment plan and manifest do not match")
    if plan.get("task_ids") != ids:
        raise RealFixError("experiment plan task IDs do not match the manifest")
    if arm not in ARMS:
        raise RealFixError(f"unknown RealFix arm {arm!r}")
    common = plan.get("common")
    if not isinstance(common, Mapping):
        raise RealFixError("experiment plan has no common configuration")
    return common


def _base_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RealFixError("model base URL must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise RealFixError("model base URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise RealFixError("model base URL must not contain a query or fragment")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _extra_body(value: str | None) -> dict[str, Any] | None:
    """Parse a provider-specific JSON object passed through as OpenAI ``extra_body``."""
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise RealFixError(f"--extra-body is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RealFixError("--extra-body must be a JSON object")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="generate predictions without running SWE-bench")
    run.add_argument("--manifest", required=True)
    run.add_argument("--plan", required=True)
    run.add_argument("--arm", choices=ARMS, required=True)
    run.add_argument("--instance-id", action="append", help="repeat for selected pilot tasks")
    run.add_argument(
        "--resume",
        action="store_true",
        help=(
            "reuse an existing .partial file: skip instance IDs already present and "
            "append new predictions instead of overwriting from scratch"
        ),
    )
    run.add_argument("--allow-held-out", action="store_true")
    run.add_argument("--base-url", required=True, help="OpenAI-compatible model endpoint")
    run.add_argument("--api-key-env", default="OPENAI_API_KEY")
    run.add_argument("--model-timeout", type=float, default=300.0)
    run.add_argument(
        "--max-output-tokens",
        type=int,
        default=MAX_OUTPUT_TOKENS,
        help="per-call output cap; reasoning tokens count toward it when thinking is on",
    )
    run.add_argument(
        "--reasoning-effort",
        choices=("low", "high", "max"),
        help="DeepSeek thinking effort; omitted means the provider default",
    )
    run.add_argument(
        "--disable-thinking",
        action="store_true",
        help=(
            'send {"thinking": {"type": "disabled"}} as extra_body; required for '
            "DeepSeek models, whose thinking mode is on by default"
        ),
    )
    run.add_argument(
        "--extra-body",
        help=(
            "JSON object passed verbatim as OpenAI extra_body; use it for provider "
            "switches not covered by --disable-thinking"
        ),
    )
    run.add_argument("--repository-cache", type=Path, required=True)
    run.add_argument("--predictions", type=Path, required=True)
    run.add_argument("--work-dir", type=Path, required=True)
    run.add_argument("--prompt-cost-per-million", type=float)
    run.add_argument("--completion-cost-per-million", type=float)
    run.add_argument("--sandbox-timeout", type=float, default=1800.0)
    run.add_argument(
        "--sandbox-command",
        nargs=argparse.REMAINDER,
        help="container/equivalent evaluator command; must be the final argument",
    )
    run.add_argument(
        "--no-smoke-check",
        action="store_true",
        help="disable the pre-submit smoke check even when --sandbox-command is given",
    )
    return parser


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run(args: argparse.Namespace) -> dict[str, Any]:
    manifest = _read_json(args.manifest)
    plan = _read_json(args.plan)
    common = _configuration(manifest, plan, args.arm)
    tasks = manifest["tasks"]
    # Windows shells may inject a trailing CR into each --instance-id value when
    # the list is produced by a pipeline; normalise before matching so a CR never
    # silently drops a task or aborts the run with "unselected instance IDs".
    selected_ids = {
        instance_id.strip()
        for instance_id in (args.instance_id or [task["instance_id"] for task in tasks])
    }
    known_ids = {task["instance_id"] for task in tasks}
    if not selected_ids <= known_ids:
        raise RealFixError(f"unselected instance IDs: {sorted(selected_ids - known_ids)}")
    selected = [task for task in tasks if task["instance_id"] in selected_ids]
    if any(task["split"] == "held_out" for task in selected) and not args.allow_held_out:
        raise RealFixError("held-out generation requires explicit --allow-held-out")
    if args.arm != "base" and not args.sandbox_command:
        raise RealFixError(
            "non-base arms require --sandbox-command; host test execution is not a fallback"
        )
    partial_path = args.predictions.with_name(args.predictions.name + ".partial")
    for path in (args.predictions, partial_path):
        if not path.exists():
            continue
        # --resume is the explicit opt-in to continue an interrupted batch; the
        # partial file is the resume ledger and must be allowed to exist. The
        # final predictions file remains protected against overwriting.
        if args.resume and path == partial_path:
            continue
        raise RealFixError(f"refusing to overwrite prediction evidence: {path}")

    endpoint = _base_url(args.base_url)
    api_key = os.environ.get(args.api_key_env, "local-no-key")
    if getattr(args, "disable_thinking", False) and args.extra_body:
        raise RealFixError("--disable-thinking conflicts with --extra-body")
    extra_body = (
        {"thinking": {"type": "disabled"}}
        if getattr(args, "disable_thinking", False)
        else _extra_body(args.extra_body)
    )
    model = OpenAICompatibleClient(
        model=common["model_name_or_path"],
        base_url=endpoint,
        api_key=api_key,
        timeout=args.model_timeout,
        temperature=TEMPERATURE,
        top_p=TOP_P,
        max_tokens=args.max_output_tokens,
        extra_body=extra_body,
        reasoning_effort=getattr(args, "reasoning_effort", None),
    )
    client_metadata = {
        "model_name_or_path": common["model_name_or_path"],
        "base_url": endpoint,
        "api_key_env": args.api_key_env,
        "api_key_env_set": args.api_key_env in os.environ,
        "scaffold": SCAFFOLD_VERSION,
        "extra_body": extra_body,
        "decoding": {
            "temperature": TEMPERATURE,
            "top_p": TOP_P,
            "max_output_tokens_per_call": args.max_output_tokens,
            "reasoning_effort": getattr(args, "reasoning_effort", None),
        },
        "seed": common["seed"],
        "selected_instance_ids": [task["instance_id"] for task in selected],
        "official_evaluation": "not_run",
    }
    metadata_path = args.work_dir / args.arm / "client.json"
    if metadata_path.exists():
        existing = json.loads(metadata_path.read_text(encoding="utf-8"))
        # selected_instance_ids is per invocation; a resumed or per-task run is
        # still the same configuration and must not be rejected.
        if _comparable_metadata(existing) != _comparable_metadata(client_metadata):
            raise RealFixError(f"client configuration differs from existing {metadata_path}")
    else:
        _write_json(metadata_path, client_metadata)

    args.predictions.parent.mkdir(parents=True, exist_ok=True)
    partial = args.predictions.with_name(args.predictions.name + ".partial")
    completed_ids: set[str] = set()
    if args.resume and partial.exists():
        with partial.open("r", encoding="utf-8") as existing:
            for line in existing:
                try:
                    completed_ids.add(json.loads(line)["instance_id"])
                except (json.JSONDecodeError, KeyError, TypeError) as err:
                    raise RealFixError(
                        f"cannot resume from malformed partial file {partial}; "
                        "remove it or rerun without --resume"
                    ) from err
    pending = [task for task in selected if task["instance_id"] not in completed_ids]
    count = len(completed_ids)
    with partial.open("a" if args.resume else "w", encoding="utf-8", newline="\n") as predictions:
        for task in pending:
            repository = clone_github_repository(
                task["repo"], task["base_commit"], args.repository_cache
            )
            context = GitRepositoryReader(repository).context(
                task["base_commit"],
                task["problem_statement"],
                numbered=SCAFFOLD_VERSION.startswith("realfix-scaffold-v3"),
            )
            evaluator = (
                ExternalSandboxEvaluator(
                    args.sandbox_command,
                    task=task,
                    timeout_seconds=args.sandbox_timeout,
                )
                if args.sandbox_command
                else None
            )
            # NOTE: without a sandbox command there is no container to run
            # imports in. A host-side import fallback is deliberately not
            # provided: a host import cannot distinguish a patch-caused
            # failure from a missing third-party dependency, so it would be
            # inconclusive almost always.
            smoke_evaluator = (
                SmokeCheckEvaluator(
                    args.sandbox_command,
                    task=task,
                    timeout_seconds=args.sandbox_timeout,
                )
                if args.sandbox_command and not getattr(args, "no_smoke_check", False)
                else None
            )
            runner = RealFixTaskRunner(
                model,
                common,
                args.work_dir,
                prompt_cost_per_million=args.prompt_cost_per_million,
                completion_cost_per_million=args.completion_cost_per_million,
                max_output_tokens=args.max_output_tokens,
            )
            result = runner.run(
                task,
                arm=args.arm,
                repository_context=context,
                evaluator=evaluator,
                repository=repository,
                smoke_evaluator=smoke_evaluator,
            )
            predictions.write(json.dumps(result.prediction, ensure_ascii=False) + "\n")
            predictions.flush()
            count += 1
    partial.replace(args.predictions)

    validation = None
    if len(selected) == len(manifest["tasks"]):
        validation = validate_predictions(
            args.predictions,
            manifest,
            common["model_name_or_path"],
            plan.get("expected_total", 30),
        )
        _write_json(args.work_dir / args.arm / "validation.json", validation)
    return {
        "status": "model_predictions_generated_not_officially_evaluated",
        "arm": args.arm,
        "prediction_count": count,
        "full_manifest_validation": validation is not None,
        "official_evaluation": "not_run",
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = run(args)
    except (RealFixError, RealFixContextError) as exc:
        print(f"RealFix model execution failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"RealFix {result['arm']}: wrote {result['prediction_count']} prediction(s); "
        "official SWE-bench evaluation not run"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
