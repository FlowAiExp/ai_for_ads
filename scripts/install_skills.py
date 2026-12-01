#!/usr/bin/env python3
"""Install complete project skill bundles in one or more DSH homes, retaining old versions.

A machine can run several DSH environments (for example ``~/.dsh`` for the desktop
app and ``~/.dsh-headless`` for the launchd web service). Media bytes are not
committed, so each home keeps its own installed copy of the skill packages; this
command keeps them identical to the repository source.

Usage:
  python3 -B scripts/install_skills.py --check
  python3 -B scripts/install_skills.py --update
  python3 -B scripts/install_skills.py --update --dsh-home ~/.dsh --dsh-home ~/.dsh-headless
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

NAMES = ("ecommerce-hosts", "ecommerce-locations", "overseas-ecommerce-writer", "overseas-ecommerce-director")
# Homes that exist on a typical workstation; only ones with a skills/ directory are used.
CANDIDATES = (Path.home() / ".dsh", Path.home() / ".dsh-headless")


def manifest(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and p.name != ".DS_Store"}


def resolve_homes(values):
    """Every DSH home that already holds skills.

    Several homes can coexist on one machine (desktop app and the launchd web
    service). Media bytes are not committed, so each home needs its own installed
    copy; syncing only the one named by $DSH_HOME is how they drift. Default to all
    detected homes and let $DSH_HOME extend the list rather than replace it.
    """
    if values:
        return [value.expanduser().resolve() for value in values]
    detected = [path for path in CANDIDATES if (path / "skills").is_dir()]
    env = os.environ.get("DSH_HOME")
    if env:
        extra = Path(env).expanduser().resolve()
        if extra not in [path.resolve() for path in detected] and (extra / "skills").is_dir():
            detected.append(extra)
    if not detected:
        raise SystemExit("No DSH home detected; pass --dsh-home explicitly")
    return detected


def install_home(home: Path, source: Path, update: bool, check: bool):
    target = home / "skills"
    rows, problems = [], []
    for name in NAMES:
        src, dst = source / name, target / name
        if not (src / "SKILL.md").is_file() or dst.is_symlink():
            problems.append(f"{home}: missing source or symlinked destination for {name}")
            continue
        equal = dst.is_dir() and manifest(src) == manifest(dst)
        if equal:
            rows.append({"home": str(home), "name": name, "installed": True, "changed": False})
            continue
        if check:
            problems.append(f"{home}: installation differs: {name}")
            continue
        if dst.exists() and not update:
            problems.append(f"{home}: installation differs, use --update: {name}")
            continue
        target.mkdir(parents=True, exist_ok=True)
        staged = target / (".install-" + uuid.uuid4().hex)
        shutil.copytree(src, staged, ignore=shutil.ignore_patterns(".DS_Store"))
        if manifest(src) != manifest(staged):
            shutil.rmtree(staged, ignore_errors=True)
            problems.append(f"{home}: source changed while copying {name}; left unchanged")
            continue
        backup = None
        if dst.exists():
            backups = home / "skill-backups"
            backups.mkdir(parents=True, exist_ok=True)
            backup = backups / (name + "-" + uuid.uuid4().hex[:12])
            os.replace(dst, backup)
        try:
            os.replace(staged, dst)
        except OSError:
            if backup:
                os.replace(backup, dst)
            raise
        rows.append({"home": str(home), "name": name, "installed": True, "changed": True,
                     "files": len(manifest(dst)), **({"backup": str(backup)} if backup else {})})
    return rows, problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsh-home", type=Path, action="append",
                        help="DSH home to install into; repeat for several. Defaults to $DSH_HOME, "
                             "else every detected home under ~/.dsh and ~/.dsh-headless")
    parser.add_argument("--check", action="store_true", help="Report differences without changing anything")
    parser.add_argument("--update", action="store_true", help="Back up and replace differing installations")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1] / ".agents" / "skills"
    homes = resolve_homes(args.dsh_home)
    rows, problems = [], []
    for home in homes:
        home_rows, home_problems = install_home(home, source, args.update, args.check)
        rows += home_rows
        problems += home_problems
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    for problem in problems:
        print("error: " + problem, file=sys.stderr)
    if problems:
        raise SystemExit(1)
    if len(homes) > 1:
        print(json.dumps({"homes": [str(home) for home in homes], "consistent": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
