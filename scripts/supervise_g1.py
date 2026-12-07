"""Supervise the three G1 base repeats inside WSL, one task at a time.

Whole-run invocations abort when a single DeepSeek call stalls (observed 15+ min
hangs). This driver runs one task per CLI call, skips completed traces, retries
stalled/failed tasks with a shorter model timeout, then scores each run and
checks the G1 mean criteria.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path("/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES")
MANIFEST = ROOT / "experiments/realfix_30_manifest.json"
PLAN = ROOT / "experiments/realfix_30_plan_v3_recommended.json"
RUNS = 3
TASK_ATTEMPTS = 2
MODEL_TIMEOUT = int(os.environ.get("G1_MODEL_TIMEOUT", "360"))
MODEL_MAX_OUTPUT = os.environ.get("G1_MAX_OUTPUT", "65536")
MODEL_EFFORT = os.environ.get("G1_EFFORT", "max")
CONFIG_SUFFIX = os.environ.get("G1_SUFFIX", "")
WORK_ROOT = ROOT / f"artifacts/g1-head-20261208{CONFIG_SUFFIX}"
PRED_ROOT = ROOT / f"artifacts/predictions/g1-head-20261208{CONFIG_SUFFIX}"
PY = ROOT / ".venv-linux/bin/python"
LOG = ROOT / "artifacts/logs/g1-supervisor.log"


def log(message: str) -> None:
    line = f"[{time.strftime('%Y-%m-%dT%H:%M:%S%z')}] {message}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def dev_ids() -> list[str]:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return [task["instance_id"] for task in manifest["tasks"] if task["split"] == "dev"]


def api_alive() -> bool:
    code = (
        "from openai import OpenAI; import os; "
        "c=OpenAI(api_key=os.environ['DEEPSEEK_API_KEY'],"
        "base_url='https://api.deepseek.com', timeout=15); "
        "c.chat.completions.create(model='deepseek-flash',"
        "messages=[{'role':'user','content':'ping'}],max_tokens=2,"
        "extra_body={'thinking':{'type':'disabled'}})"
    )
    return subprocess.run([str(PY), "-c", code], cwd=ROOT, timeout=40).returncode == 0


def wait_for_api() -> None:
    deadline = time.time() + 1800
    while time.time() < deadline:
        if api_alive():
            return
        log("API unavailable; waiting 60s")
        time.sleep(60)
    raise SystemExit("API unavailable for 30 minutes")


def wait_for_docker() -> None:
    deadline = time.time() + 900
    while time.time() < deadline:
        if subprocess.run(["docker", "version"], capture_output=True).returncode == 0:
            return
        log("Docker unavailable; waiting 30s")
        time.sleep(30)
    raise SystemExit("Docker unavailable for 15 minutes")


def run_task(run_dir: Path, instance: str) -> bool:
    part = run_dir / "parts" / f"{instance}.jsonl"
    part.parent.mkdir(parents=True, exist_ok=True)
    if part.exists() and part.stat().st_size > 0:
        return True
    part.unlink(missing_ok=True)
    Path(str(part) + ".partial").unlink(missing_ok=True)
    shutil.rmtree(run_dir / "base" / instance, ignore_errors=True)

    command = [
        str(PY), "experiments/exp_fides_realfix_run.py", "run",
        "--manifest", str(MANIFEST),
        "--plan", str(PLAN),
        "--arm", "base",
        "--instance-id", instance,
        "--base-url", "https://api.deepseek.com/v1",
        "--api-key-env", "DEEPSEEK_API_KEY",
        "--max-output-tokens", MODEL_MAX_OUTPUT,
        "--reasoning-effort", MODEL_EFFORT,
        "--model-timeout", str(MODEL_TIMEOUT),
        "--repository-cache", "artifacts/repositories",
        "--predictions", str(part),
        "--work-dir", str(run_dir),
    ]
    for attempt in range(1, TASK_ATTEMPTS + 1):
        wait_for_api()
        log(f"{run_dir.name}/{instance}: attempt {attempt}")
        try:
            code = subprocess.run(command, cwd=ROOT, timeout=3000).returncode
        except subprocess.TimeoutExpired:
            code = 124
        if code == 0 and part.exists() and part.stat().st_size > 0:
            log(f"{run_dir.name}/{instance}: done")
            return True
        log(f"{run_dir.name}/{instance}: failed (exit {code}); retrying")
        shutil.rmtree(run_dir / "base" / instance, ignore_errors=True)
        part.unlink(missing_ok=True)
        Path(str(part) + ".partial").unlink(missing_ok=True)
        time.sleep(60)
    return False


def merge_run(run_dir: Path, ids: list[str]) -> Path | None:
    records: dict[str, dict] = {}
    for instance in ids:
        run_dir_path = run_dir / "base" / instance
        part = run_dir / "parts" / f"{instance}.jsonl"
        if part.exists() and part.stat().st_size > 0:
            records[instance] = json.loads(part.read_text(encoding="utf-8").strip())
        elif (run_dir_path / "prediction.json").exists():
            records[instance] = json.loads(
                (run_dir_path / "prediction.json").read_text(encoding="utf-8")
            )
    if len(records) != len(ids):
        missing = [instance for instance in ids if instance not in records]
        log(f"{run_dir.name}: incomplete, missing {missing}")
        return None
    target = PRED_ROOT / f"{run_dir.name}-base.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for instance in ids:
            handle.write(json.dumps(records[instance], ensure_ascii=False) + "\n")
    log(f"{run_dir.name}: merged {target}")
    return target


def score(target: Path, run_index: int) -> dict:
    digest = hashlib.sha256(target.read_bytes()).hexdigest()[:8]
    run_id = f"g1head-r{run_index}-{digest}"
    log(f"scoring {run_id}")
    completed = subprocess.run(
        [
            str(PY), "scripts/eval_predictions.py",
            "--dataset", "data/SWE-bench_Verified.jsonl",
            "--predictions", str(target),
            "--run-id", run_id,
            "--workers", "2",
            "--timeout", "900",
        ],
        cwd=ROOT,
        timeout=2400,
    )
    if completed.returncode != 0:
        log(f"scoring failed for {run_id}")
        return {}
    path = ROOT / "logs/evaluation" / run_id / "results.json"
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    os.chdir(ROOT)
    ids = dev_ids()
    results = []
    for index in range(1, RUNS + 1):
        run_dir = WORK_ROOT / f"run{index}"
        log(f"=== RUN {index} start ===")
        for instance in ids:
            if not run_task(run_dir, instance):
                log(f"=== RUN {index} task failed: {instance} ===")
        target = merge_run(run_dir, ids)
        if target is None:
            results.append({"run": index, "status": "incomplete"})
            continue
        data = score(target, index)
        if not data:
            results.append({"run": index, "status": "unscored"})
            continue
        total = data["total_instances"]
        admissible = total - data["error_instances"] - data["empty_patch_instances"]
        results.append(
            {
                "run": index,
                "resolved": data["resolved_instances"],
                "admissible": admissible,
                "total": total,
                "resolved_ids": data.get("resolved_ids", []),
                "run_id": f"g1head-r{index}",
            }
        )
        log(f"=== RUN {index} resolved {data['resolved_instances']}/{total} ===")

    complete = [item for item in results if "resolved" in item]
    summary = {"runs": results, "complete_runs": len(complete)}
    if complete:
        summary["mean_resolved"] = sum(item["resolved"] for item in complete) / len(complete)
        summary["mean_admissible_rate"] = sum(
            item["admissible"] / item["total"] for item in complete
        ) / len(complete)
        summary["g1_met"] = (
            len(complete) >= 3
            and summary["mean_resolved"] >= 2.0
            and summary["mean_admissible_rate"] >= 0.90
        )
    out = ROOT / f"experiments/results/g1-head-supervised-summary{CONFIG_SUFFIX}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    log("SUMMARY " + json.dumps(summary))
    return 0 if summary.get("g1_met") else 1


if __name__ == "__main__":
    raise SystemExit(main())
