"""Shared helpers for the engine (stages 3-6): paths, JSON IO, config, prices, month math, run context."""
import json, os, shutil, sys, tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "engine"
RAW = ROOT / "raw_data"
STATUS = ROOT / "status.json"
LOGS = ENGINE / "logs"
BENCHMARKS = ["SPY", "QQQ", "SOXX"]
DEFAULT_CONFIG_PATH = ENGINE / "model_config.json"

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SIGNALS = ["analyst_upside", "momentum_12_1", "customer_spillover", "quality", "llm_conviction", "target_revision",
           "forecast_gap", "ripple_residual"]   # v6 (2026-12-09): forecast ledger gap + ripple residual, 0 when missing

DEFAULT_CONFIG = {
    "version": 1,
    "updated": None,
    "capital": 30000,
    "n_positions": 7,
    "max_weight": 0.25,
    "min_weight": 0.05,
    "corr_penalty": 0.5,
    "signal_weights": {"analyst_upside": 0.25, "momentum_12_1": 0.20, "customer_spillover": 0.15,
                       "quality": 0.10, "llm_conviction": 0.30},
    "weight_floor": 0.05,
    "cluster_cut": 0.5,            # average-linkage distance (1-corr) cut
    "max_per_cluster": 2,
    "max_cluster_weight": 0.35,
    "candidate_pool": 20,          # reviewed by the first agy call
    "wide_pool": 30,               # fallback pool if the rules cannot fill n_positions
    "bl_prior": "equal",           # "equal" | "market_cap"
    "max_weight_change": 0.05,
    "bl": {"risk_aversion": 2.5, "view_scale": 0.10, "tau": 0.05, "learner_view_scale": 0.10},
    "cautions": [],   # [{ticker, kind: caution|veto, penalty, reason, added, expires}]
}


def log(*a):
    print(*a, flush=True)


def load_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, obj, indent=2):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=indent, ensure_ascii=False, default=_default)
        os.replace(tmp, p)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _default(o):
    try:
        import numpy as np
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            return None if np.isnan(o) else float(o)
        if isinstance(o, np.bool_):
            return bool(o)
    except Exception:
        pass
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return str(o)


class Ctx:
    """Where outputs go. Default = real project dirs; --out-dir redirects everything (for dry runs)."""

    def __init__(self, out_dir=None, config=None):
        if out_dir:
            base = Path(out_dir).resolve()
            self.rec_dir = base / "monthly_recommendations"
            self.learn_dir = base / "monthly_learner"
            self.out_dir = base / "output"
            self.config_path = Path(config).resolve() if config else base / "model_config.json"
            self.overridden = True
        else:
            self.rec_dir = ROOT / "monthly_recommendations"
            self.learn_dir = ROOT / "monthly_learner"
            self.out_dir = ENGINE / "output"
            self.config_path = Path(config).resolve() if config else DEFAULT_CONFIG_PATH
            self.overridden = bool(config)
        self.hist_dir = self.config_path.parent / "model_config_history"
        for d in (self.rec_dir, self.learn_dir, self.out_dir):
            d.mkdir(parents=True, exist_ok=True)

    def plan_path(self, month):
        return self.rec_dir / f"{month}.json"

    def track_path(self, month):
        return self.rec_dir / f"{month}.tracking.json"

    def learn_path(self, month):
        return self.learn_dir / f"{month}.json"


def add_ctx_args(ap):
    ap.add_argument("--out-dir", default=None, help="redirect recommendations/learner/features/config to this dir (dry runs)")
    ap.add_argument("--config", default=None, help="model_config.json path override")
    return ap


def ctx_from(args):
    return Ctx(getattr(args, "out_dir", None), getattr(args, "config", None))


def load_config(path=DEFAULT_CONFIG_PATH):
    path = Path(path)
    cfg = load_json(path)
    if cfg is None:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["updated"] = datetime.now().isoformat(timespec="seconds")
        save_json(path, cfg)
    # fill missing keys from defaults
    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
    return cfg


def save_config(cfg, ctx, keep_history=True, tag=None):
    cfg["updated"] = datetime.now().isoformat(timespec="seconds")
    if keep_history and ctx.config_path.exists():
        ctx.hist_dir.mkdir(parents=True, exist_ok=True)
        stamp = tag or datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(ctx.config_path, ctx.hist_dir / f"model_config_{stamp}.json")
    save_json(ctx.config_path, cfg)


def active_cautions(cfg, asof):
    out = []
    for c in cfg.get("cautions", []):
        if c.get("expires") and str(c["expires"]) < str(asof):
            continue
        out.append(c)
    return out


# ---------------------------------------------------------------- prices
def load_prices(asof=None, include_benchmarks=True):
    import pandas as pd
    d = load_json(RAW / "price_data.json", {"tickers": {}})["tickers"]
    df = pd.DataFrame({t: pd.Series(v) for t, v in d.items()})
    df.index = pd.to_datetime(df.index)
    df = df.sort_index()
    if asof is not None:
        df = df.loc[: pd.Timestamp(asof)]
    if not include_benchmarks:
        df = df[[c for c in df.columns if c not in BENCHMARKS]]
    return df


def load_universe_list():
    g = load_json(RAW / "graph.json", {})
    return list(g.get("universe") or [])


# ---------------------------------------------------------------- months
def month_str(d):
    return f"{d.year:04d}-{d.month:02d}"


def prev_month(m):
    y, mo = map(int, m.split("-"))
    mo -= 1
    if mo == 0:
        y, mo = y - 1, 12
    return f"{y:04d}-{mo:02d}"


def next_month(m):
    y, mo = map(int, m.split("-"))
    mo += 1
    if mo == 13:
        y, mo = y + 1, 1
    return f"{y:04d}-{mo:02d}"


def month_end(m):
    nm = next_month(m)
    y, mo = map(int, nm.split("-"))
    return date(y, mo, 1) - timedelta(days=1)


def month_start(m):
    y, mo = map(int, m.split("-"))
    return date(y, mo, 1)


def jsonable_float(x, nd=4):
    try:
        import math
        if x is None or (isinstance(x, float) and math.isnan(x)):
            return None
        return round(float(x), nd)
    except Exception:
        return None
