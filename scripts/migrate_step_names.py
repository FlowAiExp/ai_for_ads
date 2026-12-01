"""One-time, idempotent migration from 00-04 run identities to step names.

Run names are stable (`ads-...`), but attempts and state keys used the old
numeric stage names. This script renames existing run directories and rewrites
their state so old runs keep working with the current CLI.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_pipeline

STAGE_MAP = {"00": "step0", "01": "step1", "02": "step2", "03": "step4", "04": "step_final", "step3": "step4"}


def _paths(value):
    if isinstance(value, str):
        for old, new in STAGE_MAP.items():
            value = value.replace(f"attempts/{old}-", f"attempts/{new}-")
        return value
    if isinstance(value, list):
        return [_paths(item) for item in value]
    if isinstance(value, dict):
        return {key: _paths(item) for key, item in value.items()}
    return value


def migrate_run(run: Path) -> bool:
    state_file = run / "state.json"
    if not state_file.is_file():
        return False
    state = json.loads(state_file.read_text(encoding="utf-8"))
    changed = False
    attempts = run / "attempts"
    if attempts.is_dir():
        for child in list(attempts.iterdir()):
            for old, new in STAGE_MAP.items():
                if child.name.startswith(old + "-"):
                    target = attempts / (new + child.name[len(old):])
                    if target.exists():
                        raise SystemExit(f"refusing to overwrite {target}")
                    child.rename(target)
                    changed = True
                    break
    for key in ("steps", "sessions", "stage_models"):
        value = state.get(key)
        if isinstance(value, dict):
            renamed = {STAGE_MAP.get(name, name): item for name, item in value.items()}
            if renamed != value:
                state[key] = renamed
                changed = True
    chain = state.get("stage_chain")
    if isinstance(chain, dict):
        for key in ("stages", "review"):
            if isinstance(chain.get(key), list):
                renamed = [STAGE_MAP.get(item, item) for item in chain[key]]
                if renamed != chain[key]:
                    chain[key] = renamed
                    changed = True
    if isinstance(state.get("review_stages"), list):
        renamed = [STAGE_MAP.get(item, item) for item in state["review_stages"]]
        if renamed != state["review_stages"]:
            state["review_stages"] = renamed
            changed = True
    migrated = _paths(state)
    if migrated != state:
        state = migrated
        changed = True
    if changed:
        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        run_pipeline.write_run_index(run, state)
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description="Rename old 00-04 run attempts/state to step names")
    parser.add_argument("--runs", type=Path, default=Path(__file__).resolve().parents[1] / "runs")
    args = parser.parse_args()
    root = args.runs.resolve()
    if root.name != "runs":
        raise SystemExit("--runs must point at a runs directory")
    migrated = 0
    for run in sorted(root.glob("ads-*")):
        if migrate_run(run):
            migrated += 1
            print(run.name)
    print(f"migrated {migrated} run(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
