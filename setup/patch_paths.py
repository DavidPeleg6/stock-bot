#!/usr/bin/env python3
"""Rewrite the original machine's hardcoded paths for a new machine.

The live install hardcodes a few absolute paths (Python, Obsidian vault, agy binary, Hermes home,
project root). Run this once on the installed copy, after filling in .env:

    python setup/patch_paths.py --env .env --target <folder with the installed files> [--dry-run]

It rewrites text files (.py .md .json .txt .yaml .html) under --target only. Both backslash and
forward-slash spellings of each path are replaced. Nothing is deleted.
"""
import argparse, re
from pathlib import Path

ORIGINAL = {
    "STOCKBOT_ROOT": r"C:\Users\David\Desktop\stock-bot",
    "PYTHON_EXE": r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe",
    "OBSIDIAN_VAULT_PATH": r"C:\Users\David\Documents\Obsidian Vault",
    "AGY_BIN": r"C:\Users\David\AppData\Local\agy\bin\agy.exe",
    "HERMES_HOME": r"D:\Hermes",
}
EXT = {".py", ".md", ".json", ".txt", ".yaml", ".yml", ".html"}


def read_env(path):
    vals = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"')
    return vals


def variants(p):
    p = p.rstrip("\\/")
    back, fwd = p.replace("/", "\\"), p.replace("\\", "/")
    return [back, fwd, back.replace("\\", "\\\\")]  # last one = JSON-escaped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=".env")
    ap.add_argument("--target", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    env = read_env(a.env)
    pairs = []
    # longest original first, so the Python path is replaced before a shorter prefix could match
    for key, old in sorted(ORIGINAL.items(), key=lambda kv: -len(kv[1])):
        new = env.get(key)
        if not new or new.replace("/", "\\").rstrip("\\").lower() == old.lower():
            continue
        for o, n in zip(variants(old), variants(new)):
            pairs.append((o, n))
    if not pairs:
        print("nothing to change (.env paths equal the originals or are empty)")
        return
    changed = 0
    for f in Path(a.target).rglob("*"):
        if not f.is_file() or f.suffix.lower() not in EXT or ".git" in f.parts:
            continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        new = text
        for o, n in pairs:
            new = re.sub(re.escape(o), lambda _m, n=n: n, new, flags=re.IGNORECASE)
        if new != text:
            changed += 1
            print(("would patch " if a.dry_run else "patched ") + str(f))
            if not a.dry_run:
                f.write_text(new, encoding="utf-8")
    print(f"{changed} file(s) {'would change' if a.dry_run else 'changed'}")


if __name__ == "__main__":
    main()
