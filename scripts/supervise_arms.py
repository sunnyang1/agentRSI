"""Supervise the RealFix dev arm runs inside WSL, one task at a time.

The whole-arm CLI aborts an arm on a single transient failure (network outage,
OOM-killed container). This supervisor runs one task per invocation, skips tasks
that already have a trace, retries failures, waits out API outages, and merges
per-task predictions in manifest order.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path("/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES")
MANIFEST = ROOT / "experiments/realfix_30_manifest.json"
PLAN = ROOT / "experiments/realfix_30_plan_v3_think6.json"
WORK = ROOT / "artifacts/deepseek-v3-arms"
PARTS = ROOT / "artifacts/predictions/deepseek-v3-arms/parts"
PRED_ROOT = ROOT / "artifacts/predictions/deepseek-v3-arms"
SANDBOX = ROOT / "artifacts/sandbox-dev"
PY = ROOT / ".venv-linux/bin/python"

ARMS = ["base", "iterative", "greedy", "fides_single_line", "fides_full_archive"]
TASK_ATTEMPTS = 3
API_WAIT_SECONDS = 30 * 60


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%S%z')}] {message}", flush=True)


def dev_ids() -> list[str]:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return [task["instance_id"] for task in manifest["tasks"] if task["split"] == "dev"]


def seed_parts() -> None:
    """Seed per-task parts from any existing whole-arm partial file."""
    for arm in ARMS:
        PARTS.mkdir(parents=True, exist_ok=True)
        partial = PRED_ROOT / f"{arm}.jsonl.partial"
        if not partial.exists() or partial.stat().st_size == 0:
            continue
        for line in partial.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            target = PARTS / arm / f"{record['instance_id']}.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")


def api_alive() -> bool:
    code = (
        "from openai import OpenAI; import os; "
        "c=OpenAI(api_key=os.environ['DEEPSEEK_API_KEY'], base_url='https://api.deepseek.com', timeout=20); "
        "c.chat.completions.create(model='deepseek-flash',"
        "messages=[{'role':'user','content':'ping'}],max_tokens=2,"
        "extra_body={'thinking':{'type':'disabled'}})"
    )
    completed = subprocess.run([str(PY), "-c", code], cwd=ROOT, timeout=60)
    return completed.returncode == 0


def wait_for_api() -> None:
    deadline = time.time() + API_WAIT_SECONDS
    while time.time() < deadline:
        if api_alive():
            return
        log("API unavailable; waiting 60s")
        time.sleep(60)
    raise SystemExit("API stayed unavailable for 30 minutes")


def run_task(arm: str, instance: str) -> bool:
    part = PARTS / arm / f"{instance}.jsonl"
    part.parent.mkdir(parents=True, exist_ok=True)
    if part.exists() and part.stat().st_size > 0:
        return True
    part.unlink(missing_ok=True)
    Path(str(part) + ".partial").unlink(missing_ok=True)
    # Remove an incomplete/failed run directory so the CLI can start cleanly.
    shutil.rmtree(WORK / arm / instance, ignore_errors=True)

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
        "https://api.deepseek.com",
        "--api-key-env",
        "DEEPSEEK_API_KEY",
        "--max-output-tokens",
        "8192",
        "--disable-thinking",
        "--model-timeout",
        "600",
        "--repository-cache",
        "artifacts/repositories",
        "--predictions",
        str(part),
        "--work-dir",
        str(WORK),
    ]
    if arm != "base":
        command += [
            "--sandbox-command",
            str(PY),
            "experiments/realfix_swebench_sandbox.py",
            "--dataset",
            "data/SWE-bench_Verified.jsonl",
            "--model-name",
            "deepseek-flash",
            "--work-root",
            str(SANDBOX / arm),
            "--timeout",
            "1800",
        ]
    for attempt in range(1, TASK_ATTEMPTS + 1):
        wait_for_api()
        log(f"{arm}/{instance}: attempt {attempt}")
        try:
            completed = subprocess.run(command, cwd=ROOT, timeout=4200)
            code = completed.returncode
        except subprocess.TimeoutExpired:
            code = 124
        if code == 0 and part.exists() and part.stat().st_size > 0:
            log(f"{arm}/{instance}: done")
            return True
        log(f"{arm}/{instance}: failed (exit {code}); retrying")
        shutil.rmtree(WORK / arm / instance, ignore_errors=True)
        part.unlink(missing_ok=True)
        Path(str(part) + ".partial").unlink(missing_ok=True)
        time.sleep(60 * attempt)
    return False


def merge_arm(arm: str, ids: list[str]) -> bool:
    records: dict[str, dict] = {}
    for instance in ids:
        part = PARTS / arm / f"{instance}.jsonl"
        if part.exists():
            records[instance] = json.loads(part.read_text(encoding="utf-8").strip())
    if len(records) != len(ids):
        missing = [instance for instance in ids if instance not in records]
        log(f"{arm}: incomplete, missing {missing}")
        return False
    target = PRED_ROOT / f"{arm}.jsonl"
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for instance in ids:
            handle.write(json.dumps(records[instance], ensure_ascii=False) + "\n")
    log(f"{arm}: merged {target}")
    return True


def main() -> int:
    os.chdir(ROOT)
    shutil.rmtree(PARTS, ignore_errors=True)
    seed_parts()
    ids = dev_ids()
    failures: list[str] = []
    for arm in ARMS:
        for instance in ids:
            run_dir = WORK / arm / instance
            part = PARTS / arm / f"{instance}.jsonl"
            if (run_dir / "trace.json").exists() and (run_dir / "prediction.json").exists():
                if not part.exists():
                    part.parent.mkdir(parents=True, exist_ok=True)
                    prediction = json.loads(
                        (run_dir / "prediction.json").read_text(encoding="utf-8")
                    )
                    part.write_text(
                        json.dumps(prediction, ensure_ascii=False) + "\n", encoding="utf-8"
                    )
                continue
            if not run_task(arm, instance):
                failures.append(f"{arm}/{instance}")
        merge_arm(arm, ids)
    if failures:
        log(f"FAILED TASKS: {failures}")
        return 1
    log("ALL ARMS COMPLETE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
