"""Weekly backup of the Obsidian vault (script-only Hermes cron job, no agent).

Zips the whole vault to D:/Hermes/backups/obsidian_vault/vault_YYYY-MM-DD_HHMM.zip with a manifest
(path, size, sha256 per file), then compares with the previous backup and reports files that were deleted
or shrank by more than half, so a run that rewrote large chunks of notes is visible.
Restore: unzip the chosen backup over (or next to) the vault folder.
Keeps the newest 52 backups (about a year)."""
import hashlib, json, os, sys, zipfile
from datetime import datetime
from pathlib import Path

VAULT = Path(r"C:\Users\David\Documents\Obsidian Vault")
DEST = Path(r"D:\Hermes\backups\obsidian_vault")
KEEP = 52
SKIP_DIRS = {".trash"}


def manifest_of(root):
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel.split("/")[0].startswith("_backup_") or any(part in SKIP_DIRS for part in p.parts):
            continue
        data = p.read_bytes()
        out[rel] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return out


def main():
    if not VAULT.is_dir():
        print(f"BACKUP FAILED: vault not found at {VAULT}")
        sys.exit(1)
    DEST.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    man = manifest_of(VAULT)
    zpath = DEST / f"vault_{stamp}.zip"
    tmp = zpath.with_suffix(".zip.part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in man:
            z.write(VAULT / rel, rel)
        z.writestr("_manifest.json", json.dumps(man, indent=0))
    with zipfile.ZipFile(tmp) as z:          # verify before keeping it
        bad = z.testzip()
    if bad:
        tmp.unlink()
        print(f"BACKUP FAILED: corrupt entry {bad}")
        sys.exit(1)
    tmp.replace(zpath)
    (DEST / f"vault_{stamp}.manifest.json").write_text(json.dumps(man, indent=0), encoding="utf-8")

    prev = sorted(DEST.glob("vault_*.manifest.json"))
    prev = [p for p in prev if p.name != f"vault_{stamp}.manifest.json"]
    lines = [f"Obsidian vault backup OK: {zpath} ({zpath.stat().st_size / 1e6:.1f} MB, {len(man)} files)"]
    if prev:
        old = json.loads(prev[-1].read_text(encoding="utf-8"))
        gone = [f for f in old if f not in man]
        shrunk = [f for f in old if f in man and old[f]["size"] > 2000 and man[f]["size"] < old[f]["size"] * 0.5]
        changed = sum(1 for f in old if f in man and old[f]["sha256"] != man[f]["sha256"])
        new = sum(1 for f in man if f not in old)
        lines.append(f"Since {prev[-1].name[6:21]}: {changed} changed, {new} new, {len(gone)} deleted, {len(shrunk)} shrank >50%")
        if gone or shrunk:
            lines.append("WARNING - check these (restore from the previous backup if the loss was not intended):")
            lines += [f"  deleted: {f}" for f in gone[:40]]
            lines += [f"  shrank:  {f} ({old[f]['size']} -> {man[f]['size']} bytes)" for f in shrunk[:40]]
    for z in sorted(DEST.glob("vault_*.zip"))[:-KEEP]:
        z.unlink()
        m = z.with_suffix(".manifest.json")
        if m.exists():
            m.unlink()
    print("\n".join(lines))


if __name__ == "__main__":
    main()
