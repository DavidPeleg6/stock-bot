"""Daily: mark-to-market the active plan (no-op if none)."""
import argparse, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import log, add_ctx_args, ctx_from, load_json
import track, archive, tech100


def main():
    ap = argparse.ArgumentParser()
    add_ctx_args(ap)
    ctx = ctx_from(ap.parse_args())
    try:
        tech100.write_index()      # our own equal-weight index; refreshed daily regardless of an active plan
    except Exception as e:
        log(f"[run_daily] tech100 failed: {e}")
    if not load_json(ctx.rec_dir / "current.json"):
        log("[run_daily] no active plan; nothing to track")
        return
    track.run(None, False, ctx)
    try:
        import paper_books
        if Path(ctx.rec_dir).resolve() == paper_books.REC.resolve():   # live run only, not dry runs
            paper_books.track()      # alternative paper books (long/short, sleeves, momentum shadow, main-with-stops)
    except Exception as e:
        log(f"[run_daily] paper books failed: {e!r}")
    archive.run(ctx)


if __name__ == "__main__":
    main()
