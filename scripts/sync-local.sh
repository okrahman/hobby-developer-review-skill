#!/usr/bin/env bash
# Copy only managed files. Preserve local notes and previous metadata layout.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 - "$@" <<'PY'
import argparse
import hashlib
from pathlib import Path
import shutil

p = argparse.ArgumentParser()
p.add_argument("--dry-run", action="store_true")
dry = p.parse_args().dry_run
src = Path("hobby-project-review")
legacy = {
    "references/budgets.md": "b45e76a88c7d6ed8e24c2d1168982d92c083687a66705002dbf8b8cbdab979ad",
    "references/preflight.md": "84b6571b0b56bffabf8132fa00bade7e0091feaaeb49c08bdc15e73361162932",
    "references/profiles/hermes.md": "95cfc71bfbe57b0abf6346b2b3906be11c91d60013ab6397db01881ba655311c",
}
files = sorted(f for f in src.rglob("*") if f.is_file() and
               f.suffix in {".md", ".py", ".yaml"} and "__pycache__" not in f.parts)
if src / "SKILL.md" not in files:
    raise SystemExit("Missing canonical skill")
for folder in (".codex/skills", ".cline/skills", "Downloads"):
    root = Path.home() / folder / src.name
    for f in files:
        rel = f.relative_to(src)
        dest = root / rel
        targets = [dest]
        if rel == Path("agents/openai.yaml") and (root / "openai.yaml").exists():
            if not dest.exists() and folder != ".codex/skills":
                targets = []
            targets.append(root / "openai.yaml")
        for target in targets:
            if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()):
                raise SystemExit(f"Unexpected destination link: {target}")
            if target.exists() and target.read_bytes() == f.read_bytes():
                continue
            print("update", target)
            if not dry:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                if target.read_bytes() != f.read_bytes():
                    raise SystemExit(f"Verification failed: {target}")
    for name, expected in legacy.items():
        old = root / name
        if old.is_file() and old.resolve().is_relative_to(root.resolve()):
            if hashlib.sha256(old.read_bytes()).hexdigest() != expected:
                print("preserve modified legacy file", old)
                continue
            print("retire", old)
            if not dry:
                old.unlink()
    print("previewed" if dry else "verified", root)
PY
