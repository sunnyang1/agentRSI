"""Validate the official sandbox feedback path with a known-good patch (no model call)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path("/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES")
WRAPPER = ROOT / "scripts/m3_sandbox.sh"


def main() -> int:
    manifest = json.loads(
        (ROOT / "experiments/realfix_30_manifest.json").read_text(encoding="utf-8")
    )
    task = next(item for item in manifest["tasks"] if item["instance_id"] == "astropy__astropy-8707")
    patch = None
    for line in (ROOT / "artifacts/predictions/g1-head-20261208-high/run1-base.jsonl").read_text(
        encoding="utf-8"
    ).splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("instance_id") == "astropy__astropy-8707":
            patch = record.get("model_patch") or record.get("patch")
    if not patch:
        raise SystemExit("known-good patch not found")
    request = {"task": task, "patch": patch, "allowed_feedback": "dev-container-feedback"}
    completed = subprocess.run(
        [
            "bash",
            str(WRAPPER),
            "--dataset",
            "data/SWE-bench_Verified.jsonl",
            "--model-name",
            "deepseek-flash",
            "--work-root",
            "artifacts/m3-sandbox-test",
            "--timeout",
            "1800",
        ],
        input=json.dumps(request),
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=2400,
    )
    print("exit", completed.returncode)
    print("stderr", completed.stderr[-1500:])
    try:
        value = json.loads(completed.stdout)
        print("result", json.dumps(value, ensure_ascii=False)[:1200])
    except json.JSONDecodeError:
        print("stdout", completed.stdout[-1500:])
        return 1
    (ROOT / "artifacts/m3-sandbox-test").mkdir(parents=True, exist_ok=True)
    (ROOT / "artifacts/m3-sandbox-test/result.json").write_text(
        json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
