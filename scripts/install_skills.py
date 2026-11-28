#!/usr/bin/env python3
"""Install complete project skill bundles in a DSH home, retaining old versions."""
import argparse
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

NAMES = ("ecommerce-hosts", "ecommerce-locations", "overseas-ecommerce-writer", "overseas-ecommerce-director")


def manifest(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and p.name != ".DS_Store"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsh-home", type=Path, default=Path(os.environ.get("DSH_HOME", str(Path.home() / ".dsh"))))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--update", action="store_true", help="Back up and replace differing installations")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1] / ".agents" / "skills"
    target = args.dsh_home.expanduser().resolve() / "skills"
    for name in NAMES:
        src, dst = source / name, target / name
        if not (src / "SKILL.md").is_file() or dst.is_symlink():
            raise SystemExit("Missing source or symlinked destination: " + name)
        equal = dst.is_dir() and manifest(src) == manifest(dst)
        if args.check:
            if not equal:
                raise SystemExit("Installation differs: " + name)
        elif not equal:
            if dst.exists() and not args.update:
                raise SystemExit("Installation differs; use --update to back up and replace: " + name)
            target.mkdir(parents=True, exist_ok=True)
            staged = target / (".install-" + uuid.uuid4().hex)
            shutil.copytree(src, staged, ignore=shutil.ignore_patterns(".DS_Store"))
            if manifest(src) != manifest(staged):
                raise SystemExit("Source changed while copying; installation left unchanged")
            backup = None
            if dst.exists():
                backups = args.dsh_home / "skill-backups"
                backups.mkdir(parents=True, exist_ok=True)
                backup = backups / (name + "-" + uuid.uuid4().hex[:12])
                os.replace(dst, backup)
            try:
                os.replace(staged, dst)
            except OSError:
                if backup:
                    os.replace(backup, dst)
                raise
        print(json.dumps({"name": name, "path": str(dst), "files": len(manifest(dst)), "verified": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
