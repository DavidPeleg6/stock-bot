"""Shared helpers for the stock-network collectors: paths, JSON IO, universe, price/return loading."""
import json, os, sys, tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw_data"
OHLCV = RAW / "ohlcv"
HISTORY = RAW / "history"
ALERTS = RAW / "alerts"
STATUS = ROOT / "status.json"
BENCHMARKS = ["SPY", "QQQ", "SOXX"]

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def today():
    return date.today().isoformat()


def log(*a):
    print(*a, flush=True)


def load_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, obj, indent=2):
    """Atomic write: temp file in same dir, then os.replace."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=indent, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load_universe():
    """Return universe dict {date,tickers,core,supply_chain,benchmarks}; builds from relationships.json if universe.json missing."""
    u = load_json(RAW / "universe.json")
    if u:
        return u
    import universe
    return universe.build(write=False)


def load_prices(include_benchmarks=True):
    """DataFrame of closes (index=datetime, columns=tickers) from price_data.json."""
    import pandas as pd
    d = load_json(RAW / "price_data.json", {"tickers": {}})["tickers"]
    df = pd.DataFrame({t: pd.Series(v) for t, v in d.items()})
    df.index = pd.to_datetime(df.index)
    df = df.sort_index()
    if not include_benchmarks:
        df = df[[c for c in df.columns if c not in BENCHMARKS]]
    return df


def load_returns(include_benchmarks=True):
    return load_prices(include_benchmarks).pct_change(fill_method=None).iloc[1:]


def run_main(fn):
    try:
        fn()
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        sys.exit(1)
