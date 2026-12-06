"""Weekly pipeline: universe -> refresh_prices -> correlations -> edge_stats -> signals --force -> build_graph.
discover_links runs just before build_graph (skip with --skip-discovery). Failures are logged, later steps still run. Run: python collectors/run_weekly.py"""
import sys
sys.path.insert(0, __import__("os").path.dirname(__file__))
from run_daily import run_pipeline

if __name__ == "__main__":
    disc = (None, ()) if "--skip-discovery" in sys.argv else ("discover_links", ())
    run_pipeline([("universe", ()), ("refresh_prices", ()), ("correlations", ()), ("edge_stats", ()),
                  ("signals", ("--force",)), ("sec_events", ()), ("sec_events", ("--events",)), ("news", ()),
                  disc, ("build_graph", ())], "weekly")
    sys.exit(0)
