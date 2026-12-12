"""M3 supervisor: five-arm dev comparison at reasoning high, interleaved rounds.

Pre-registration: experiments/m3_preregistration_zh.md (Amendment A included).
This driver only orchestrates; it does not change experiment code.

Each round runs one repeat of every arm on the six dev tasks. Arm order rotates
per round so one arm's three repeats are not clustered in one time window. Every
arm-run is merged and officially scored; per-task traces, predictions, results,
timing and harness diagnostics are recorded under experiments/m3/ and
artifacts/m3/. Infrastructure failures are retried; an incomplete arm-run is
logged and can be re-run by starting the same round/arm again (completed tasks
are skipped).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

ROOT = Path("/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES")
MANIFEST = ROOT / "experiments/realfix_30_manifest.json"
PLAN = ROOT / "experiments/realfix_30_plan_v3_recommended.json"
PY = ROOT / ".venv-linux/bin/python"
M3 = ROOT / "artifacts/m3"
PRED_ROOT = ROOT / "artifacts/predictions"
EVAL_ROOT = ROOT / "logs/evaluation"
RESULT_ROOT = ROOT / "experiments/m3"

ARMS = ["base", "iterative", "greedy", "fides_single_line", "fides_full_archive"]
ROUNDS = 3
TASK_ATTEMPTS = 5
TASK_WORKERS = int(os.environ.get("M3_TASK_WORKERS", "2"))
MODEL_TIMEOUT = 300
MAX_OUTPUT_TOKENS = "65536"
REASONING_EFFORT = "high"
BASE_URL = "https://api.deepseek.com/v1"
TASK_TIMEOUT_SECONDS = 7200
LOG_PATH = RESULT_ROOT / "m3_supervisor.log"
EVENTS_PATH = RESULT_ROOT / "m3_runlog.jsonl"


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    line = f"[{utc_now()}] {message}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def record_event(event: dict) -> None:
    entry = {"ts_utc": utc_now(), **event}
    with EVENTS_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def dev_ids() -> list[str]:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return [task["instance_id"] for task in manifest["tasks"] if task["split"] == "dev"]


def arm_order(round_index: int) -> list[str]:
    shift = (2 * (round_index - 1)) % len(ARMS)
    return ARMS[shift:] + ARMS[:shift]


def run_id_for(round_index: int, arm: str) -> str:
    return f"m3-r{round_index}-{arm}"


def api_alive() -> bool:
    code = (
        "from openai import OpenAI; import os; "
        "c=OpenAI(api_key=os.environ['DEEPSEEK_API_KEY'],"
        "base_url='https://api.deepseek.com', timeout=20); "
        "c.chat.completions.create(model='deepseek-flash',"
        "messages=[{'role':'user','content':'ping'}],max_tokens=2,"
        "extra_body={'thinking':{'type':'disabled'}})"
    )
    return subprocess.run([str(PY), "-c", code], cwd=ROOT, timeout=60).returncode == 0


def wait_for_api() -> None:
    deadline = time.time() + 3600
    while time.time() < deadline:
        if api_alive():
            return
        log("API unavailable; waiting 60s")
        time.sleep(60)
    raise SystemExit("API unavailable for 60 minutes")


def wait_for_docker() -> None:
    deadline = time.time() + 1800
    while time.time() < deadline:
        if subprocess.run(["docker", "version"], capture_output=True).returncode == 0:
            return
        log("Docker unavailable; waiting 30s")
        time.sleep(30)
    raise SystemExit("Docker unavailable for 30 minutes")


def run_task(round_index: int, arm: str, instance: str) -> bool:
    run_id = run_id_for(round_index, arm)
    work = M3 / "work" / run_id
    part = M3 / "parts" / run_id / f"{instance}.jsonl"
    part.parent.mkdir(parents=True, exist_ok=True)
    run_dir = work / arm / instance
    if (run_dir / "trace.json").exists() and (run_dir / "prediction.json").exists():
        if not part.exists() or part.stat().st_size == 0:
            prediction = json.loads((run_dir / "prediction.json").read_text(encoding="utf-8"))
            part.write_text(
                json.dumps(prediction, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        return True
    part.unlink(missing_ok=True)
    Path(str(part) + ".partial").unlink(missing_ok=True)
    shutil.rmtree(run_dir, ignore_errors=True)

    command = [
        str(PY),
        "experiments/exp_fides_realfix_run.py",
        "run",
        "--manifest",
        str(MANIFEST),
        "--plan",
        str(PLAN),
        "--arm",
        arm,
        "--instance-id",
        instance,
        "--base-url",
        BASE_URL,
        "--api-key-env",
        "DEEPSEEK_API_KEY",
        "--max-output-tokens",
        MAX_OUTPUT_TOKENS,
        "--reasoning-effort",
        REASONING_EFFORT,
        "--model-timeout",
        str(MODEL_TIMEOUT),
        "--repository-cache",
        "artifacts/repositories",
        "--predictions",
        str(part),
        "--work-dir",
        str(work),
    ]
    if arm != "base":
        command += [
            "--sandbox-command",
            "bash",
            str(ROOT / "scripts/m3_sandbox.sh"),
            "--dataset",
            "data/SWE-bench_Verified.jsonl",
            "--model-name",
            "deepseek-flash",
            "--work-root",
            str(M3 / "sandbox" / run_id),
            "--timeout",
            "1800",
        ]
    for attempt in range(1, TASK_ATTEMPTS + 1):
        wait_for_api()
        started = time.time()
        log(f"{run_id}/{instance}: attempt {attempt} start")
        # Inherit stdio and run in a new session: a timed-out CLI that has
        # spawned docker children must not leave the supervisor blocked on a
        # pipe held open by those grandchildren. On timeout kill the whole
        # process group instead of waiting for pipe EOF.
        process = subprocess.Popen(command, cwd=ROOT, start_new_session=True)
        try:
            code = process.wait(timeout=TASK_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except OSError:
                process.kill()
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pass
            code = 124
        elapsed = time.time() - started
        if code == 0 and part.exists() and part.stat().st_size > 0:
            log(f"{run_id}/{instance}: done in {elapsed / 60:.1f} min")
            record_event(
                {"event": "task_done", "round": round_index, "arm": arm,
                 "instance": instance, "seconds": round(elapsed, 1)}
            )
            return True
        log(f"{run_id}/{instance}: failed (exit {code}) after {elapsed / 60:.1f} min; retrying")
        shutil.rmtree(run_dir, ignore_errors=True)
        part.unlink(missing_ok=True)
        Path(str(part) + ".partial").unlink(missing_ok=True)
        # exit 1 is almost always a model/API failure: back off longer
        time.sleep(300 * attempt if code == 1 else 60 * attempt)
    record_event({"event": "task_failed", "round": round_index, "arm": arm, "instance": instance})
    return False


def merge_run(round_index: int, arm: str, ids: list[str]) -> Path | None:
    run_id = run_id_for(round_index, arm)
    records = {}
    for instance in ids:
        part = M3 / "parts" / run_id / f"{instance}.jsonl"
        if part.exists() and part.stat().st_size > 0:
            records[instance] = json.loads(part.read_text(encoding="utf-8").strip())
    if len(records) != len(ids):
        missing = [instance for instance in ids if instance not in records]
        log(f"{run_id}: incomplete, missing {missing}")
        return None
    target = PRED_ROOT / run_id / "predictions.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for instance in ids:
            handle.write(json.dumps(records[instance], ensure_ascii=False) + "\n")
    log(f"{run_id}: merged {target}")
    return target


def existing_result(round_index: int, arm: str) -> dict | None:
    run_id = run_id_for(round_index, arm)
    for path in sorted(EVAL_ROOT.glob(f"{run_id}-*/results.json")):
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def score_run(round_index: int, arm: str, target: Path) -> dict | None:
    run_id = run_id_for(round_index, arm)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()[:8]
    score_id = f"{run_id}-{digest}"
    log(f"{run_id}: scoring as {score_id}")
    completed = subprocess.run(
        [
            str(PY),
            "scripts/eval_predictions.py",
            "--dataset",
            "data/SWE-bench_Verified.jsonl",
            "--predictions",
            str(target),
            "--run-id",
            score_id,
            "--workers",
            "2",
            "--timeout",
            "900",
        ],
        cwd=ROOT,
        timeout=3600,
    )
    if completed.returncode != 0:
        log(f"{run_id}: scoring failed")
        return None
    return json.loads((EVAL_ROOT / score_id / "results.json").read_text(encoding="utf-8"))


def diagnostics_for(run_id: str, ids: list[str]) -> dict:
    """Harness diagnostics: calls, candidates, admissibility, rejections per task."""
    arm = run_id.split("-", 2)[-1]
    tasks = {}
    for instance in ids:
        trace_path = M3 / "work" / run_id / arm / instance / "trace.json"
        resources_path = M3 / "work" / run_id / arm / instance / "resources.json"
        if not trace_path.exists():
            continue
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        resources = {}
        if resources_path.exists():
            resources = json.loads(resources_path.read_text(encoding="utf-8"))
        search = trace.get("search") or {}
        candidates = search.get("candidates") or []
        rejections = search.get("rejections") or []
        tasks[instance] = {
            "model_calls": resources.get("model_calls"),
            "total_tokens": resources.get("total_tokens"),
            "wall_seconds": round(resources.get("wall_time_ms", 0) / 1000, 1)
            if resources.get("wall_time_ms")
            else None,
            "candidates": len(candidates),
            "admissible": sum(
                1
                for candidate in candidates
                if (candidate.get("evaluation") or {}).get("admissible")
            ),
            "rejections": len(rejections),
            "promotions": len(search.get("promotions") or []),
        }
    return {"run_id": run_id, "arm": arm, "tasks": tasks}


def collect_verdict(ids: list[str], rounds: int) -> dict:
    resolved_by_run: dict[str, dict[str, int]] = {}
    resolved_ids: dict[str, list[str]] = {}
    for round_index in range(1, rounds + 1):
        for arm in ARMS:
            run_id = run_id_for(round_index, arm)
            result = existing_result(round_index, arm)
            if result is None:
                continue
            resolved_by_run.setdefault(arm, {})[run_id] = result["resolved_instances"]
            resolved_ids[run_id] = result.get("resolved_ids", [])
    summary = {}
    for arm, runs in resolved_by_run.items():
        summary[arm] = {
            "runs": runs,
            "mean_resolved": sum(runs.values()) / len(runs) if runs else None,
        }
    # per-task majority table
    for arm in ARMS:
        runs = [run_id_for(r, arm) for r in range(1, rounds + 1)]
        per_task = {}
        for instance in ids:
            per_task[instance] = sum(
                1
                for run_id in runs
                if instance in resolved_ids.get(run_id, [])
            )
        summary.setdefault(arm, {})["per_task_resolved_runs"] = per_task
    controls = ["base", "iterative", "greedy"]
    governed = ["fides_single_line", "fides_full_archive"]
    means = {arm: summary.get(arm, {}).get("mean_resolved") for arm in ARMS}
    control_means = {arm: means.get(arm) for arm in controls}
    best_control = max(
        (value for value in control_means.values() if value is not None), default=None
    )
    edge = {}
    for arm in governed:
        if means.get(arm) is None or best_control is None:
            continue
        majority_tasks = [
            instance
            for instance in ids
            if summary.get(arm, {}).get("per_task_resolved_runs", {}).get(instance, 0) >= 2
            and all(
                summary.get(control, {}).get("per_task_resolved_runs", {}).get(instance, 0) < 2
                for control in controls
            )
        ]
        edge[arm] = {
            "mean_resolved": means[arm],
            "best_control_mean": best_control,
            "delta": means[arm] - best_control,
            "majority_tasks": majority_tasks,
            "g2_threshold_met": means[arm] - best_control >= 1.0 and len(majority_tasks) >= 1,
        }
    return {
        "rounds": rounds,
        "tasks": ids,
        "arms": summary,
        "best_control_mean": best_control,
        "edge": edge,
        "verdict_rule": "G2: governed mean - best control mean >= 1 task; majority-task condition; predictions must differ.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=ROUNDS)
    parser.add_argument("--start-round", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    RESULT_ROOT.mkdir(parents=True, exist_ok=True)
    ids = dev_ids()
    code_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    experiment_tree_sha = subprocess.run(
        ["git", "rev-parse", "HEAD:experiments"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    start = {
        "started_utc": utc_now(),
        "code_sha": code_sha,
        "experiments_tree_sha": experiment_tree_sha,
        "plan": str(PLAN.relative_to(ROOT)),
        "config": {
            "model": "deepseek-flash",
            "scaffold": "realfix-scaffold-v3",
            "reasoning_effort": REASONING_EFFORT,
            "max_output_tokens": int(MAX_OUTPUT_TOKENS),
            "token_budget": 300000,
            "model_call_budget": 12,
            "base_url": BASE_URL,
        },
        "rounds": args.rounds,
        "task_workers": TASK_WORKERS,
        "arm_order": {str(r): arm_order(r) for r in range(1, args.rounds + 1)},
    }
    start_path = RESULT_ROOT / "m3_start.json"
    if start_path.exists():
        # Resume: keep the frozen first-start record, record the relaunch separately.
        start["first_start"] = json.loads(start_path.read_text(encoding="utf-8"))
        (RESULT_ROOT / "m3_resume.json").write_text(
            json.dumps(start, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    else:
        start_path.write_text(
            json.dumps(start, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    log(f"M3 start code={code_sha} rounds={args.rounds} workers={TASK_WORKERS} order={start['arm_order']}")
    if args.dry_run:
        log("dry-run: no model calls")
        return 0

    wait_for_docker()
    for round_index in range(args.start_round, args.rounds + 1):
        for arm in arm_order(round_index):
            run_id = run_id_for(round_index, arm)
            if existing_result(round_index, arm) is not None:
                log(f"{run_id}: already scored; skipping")
                continue
            log(f"=== {run_id} start ===")
            started = time.time()
            def run_one(instance: str, r: int = round_index, a: str = arm) -> bool:
                return run_task(r, a, instance)

            with concurrent.futures.ThreadPoolExecutor(max_workers=TASK_WORKERS) as pool:
                outcomes = list(pool.map(run_one, ids))
            failures = [instance for instance, ok in zip(ids, outcomes, strict=True) if not ok]
            if failures:
                log(f"{run_id}: incomplete tasks {failures}; not scored (re-run to resume)")
                continue
            target = merge_run(round_index, arm, ids)
            if target is None:
                continue
            result = score_run(round_index, arm, target)
            if result is None:
                continue
            log(
                f"=== {run_id} resolved {result['resolved_instances']}/{result['total_instances']} "
                f"in {(time.time() - started) / 60:.1f} min ==="
            )
            record_event(
                {
                    "event": "run_scored",
                    "round": round_index,
                    "arm": arm,
                    "run_id": run_id,
                    "resolved": result["resolved_instances"],
                    "total": result["total_instances"],
                    "resolved_ids": result.get("resolved_ids", []),
                    "seconds": round(time.time() - started, 1),
                }
            )
            diag = diagnostics_for(run_id, ids)
            diag_path = RESULT_ROOT / f"diagnostics-{run_id}.json"
            diag_path.write_text(
                json.dumps(diag, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )

    verdict = collect_verdict(ids, args.rounds)
    verdict_path = RESULT_ROOT / "m3_verdict.json"
    verdict_path.write_text(
        json.dumps(verdict, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    log(f"M3 finished; verdict written to {verdict_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
