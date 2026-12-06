#!/usr/bin/env python3
"""Classical (fundamental) analysis inputs: deterministic, no LLM.

Per ticker -> raw_data/fundamentals/<T>.json (annual + TTM statements, ratios, Piotroski/Altman, valuation incl. DCF and
reverse DCF, universe percentiles, flags). A second pass computes universe percentiles + industry medians and writes
raw_data/fundamentals/_summary.json.

Currency handling: statement numbers stay in `financial_currency` (ratios are unit-free). Everything that mixes market
data and statements (EV, P/E, P/FCF, DCF) converts statements to USD with `fx_to_usd` (USD per 1 unit of financial
currency, yfinance `<CCY>USD=X`). Per-share DCF value divides by market_cap/price (ADR-equivalent share count), so ADR
ratios do not matter.

Usage: python collectors/fundamentals.py [--tickers A B] [--peers-only] [--skip-fresh-hours H]
"""
import argparse, math, sys, time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RAW, load_json, load_universe, log, run_main, save_json  # noqa: E402

OUT = RAW / "fundamentals"
RF, ERP, KD_PRE, TAX_DEFAULT, TERMINAL_G = 0.045, 0.05, 0.05, 0.21, 0.03

FLOW_KEYS = ["revenue", "gross_profit", "operating_income", "net_income", "ebitda", "operating_cash_flow", "capex",
             "free_cash_flow", "sbc", "interest_expense", "shares_diluted", "eps_diluted"]
STOCK_KEYS = ["total_assets", "total_equity", "total_debt", "cash", "current_assets", "current_liabilities"]
AUX_FLOW = ["pretax_income", "tax_provision", "da"]
AUX_STOCK = ["retained_earnings", "total_liabilities", "long_term_debt", "shares_outstanding"]

SPEC = {  # key: (statement, [row names in priority order], transform)
    "revenue": ("inc", ["Total Revenue", "Operating Revenue"], None),
    "gross_profit": ("inc", ["Gross Profit"], None),
    "cost_of_revenue": ("inc", ["Cost Of Revenue", "Reconciled Cost Of Revenue"], None),
    "operating_income": ("inc", ["Operating Income", "Total Operating Income As Reported", "EBIT"], None),
    "net_income": ("inc", ["Net Income Common Stockholders", "Net Income",
                           "Net Income From Continuing Operation Net Minority Interest"], None),
    "ebitda": ("inc", ["EBITDA", "Normalized EBITDA"], None),
    "interest_expense": ("inc", ["Interest Expense", "Interest Expense Non Operating"], abs),
    "pretax_income": ("inc", ["Pretax Income"], None),
    "tax_provision": ("inc", ["Tax Provision"], None),
    "shares_diluted": ("inc", ["Diluted Average Shares"], None),
    "eps_diluted": ("inc", ["Diluted EPS"], None),
    "operating_cash_flow": ("cf", ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"], None),
    "capex": ("cf", ["Capital Expenditure", "Purchase Of PPE"], abs),
    "free_cash_flow": ("cf", ["Free Cash Flow"], None),
    "sbc": ("cf", ["Stock Based Compensation"], None),
    "da": ("cf", ["Depreciation And Amortization", "Depreciation Amortization Depletion"], None),
    "total_assets": ("bs", ["Total Assets"], None),
    "total_equity": ("bs", ["Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"], None),
    "total_debt": ("bs", ["Total Debt"], None),
    "lt_debt_raw": ("bs", ["Long Term Debt And Capital Lease Obligation", "Long Term Debt"], None),
    "st_debt_raw": ("bs", ["Current Debt And Capital Lease Obligation", "Current Debt"], None),
    "cash": ("bs", ["Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"], None),
    "current_assets": ("bs", ["Current Assets"], None),
    "current_liabilities": ("bs", ["Current Liabilities"], None),
    "retained_earnings": ("bs", ["Retained Earnings"], None),
    "total_liabilities": ("bs", ["Total Liabilities Net Minority Interest"], None),
    "long_term_debt": ("bs", ["Long Term Debt And Capital Lease Obligation", "Long Term Debt"], None),
    "shares_outstanding": ("bs", ["Ordinary Shares Number", "Share Issued"], None),
}


# ---------- small numeric helpers ----------
def num(x):
    try:
        if x is None:
            return None
        x = float(x)
        return None if (math.isnan(x) or math.isinf(x)) else x
    except Exception:
        return None


def div(a, b):
    a, b = num(a), num(b)
    return None if a is None or b is None or b == 0 else a / b


def sub(a, b):
    a, b = num(a), num(b)
    return None if a is None or b is None else a - b


def add(a, b):
    a, b = num(a), num(b)
    return None if a is None or b is None else a + b


def mul(a, b):
    a, b = num(a), num(b)
    return None if a is None or b is None else a * b


def cagr(first, last, n):
    first, last = num(first), num(last)
    if first is None or last is None or first <= 0 or last <= 0 or n <= 0:
        return None
    return (last / first) ** (1.0 / n) - 1


def rnd(x, n=4):
    x = num(x)
    return None if x is None else round(x, n)


# ---------- statement access ----------
def _frame(t, name):
    try:
        df = getattr(t, name)
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            return pd.DataFrame()
        df = df.copy()
        df.columns = pd.to_datetime(df.columns)
        return df.sort_index(axis=1)
    except Exception:
        return pd.DataFrame()


def row(df, names):
    """Series indexed by column date; combines fallbacks column-wise (first non-null name wins)."""
    out = None
    for n in names:
        if n in df.index:
            s = pd.to_numeric(df.loc[n], errors="coerce")
            if isinstance(s, pd.DataFrame):
                s = s.iloc[0]
            out = s if out is None else out.combine_first(s)
    return out


def at(series, d, tol_days=45):
    """Value of series at date d (exact or nearest within tol)."""
    if series is None or len(series) == 0:
        return None
    if d in series.index:
        return num(series[d])
    diffs = abs(series.index - d)
    i = int(np.argmin(diffs))
    if diffs[i] <= pd.Timedelta(days=tol_days):
        return num(series.iloc[i])
    return None


def build_period_table(frames, dates, keys):
    """frames: dict inc/bs/cf DataFrames. Returns {key: [value per date]} (raw statement values, derived fallbacks)."""
    t = {}
    for k in keys:
        st, names, tf = SPEC[k]
        s = row(frames[st], names) if not frames[st].empty else None
        vals = [at(s, d) for d in dates]
        if tf:
            vals = [None if v is None else tf(v) for v in vals]
        t[k] = vals
    return t


def derive(t, n):
    """Fill derived fallbacks in a period table (lists of length n)."""
    g = lambda k: t.get(k, [None] * n)
    t["gross_profit"] = [a if a is not None else (sub(r, c) if c is not None else None)
                         for a, r, c in zip(g("gross_profit"), g("revenue"), g("cost_of_revenue"))]
    t["ebitda"] = [a if a is not None else add(o, d) for a, o, d in zip(g("ebitda"), g("operating_income"), g("da"))]
    t["free_cash_flow"] = [a if a is not None else sub(o, c) for a, o, c in
                           zip(g("free_cash_flow"), g("operating_cash_flow"), g("capex"))]
    if "total_debt" in t:
        t["total_debt"] = [a if a is not None else (add(l, s) if l is not None and s is not None else l)
                           for a, l, s in zip(g("total_debt"), g("lt_debt_raw"), g("st_debt_raw"))]
    return t


# ---------- FX ----------
_FX = {}


def fx_to_usd(ccy):
    if not ccy or ccy == "USD":
        return 1.0, None
    if ccy in _FX:
        return _FX[ccy]
    import yfinance as yf
    scale = 1.0
    code = ccy
    if ccy in ("GBp", "GBX"):
        code, scale = "GBP", 0.01
    rate, note = None, None
    for sym, inv in ((f"{code}USD=X", False), (f"{code}=X", True)):
        try:
            h = yf.Ticker(sym).history(period="5d")["Close"].dropna()
            if len(h):
                v = float(h.iloc[-1])
                rate = (1.0 / v if inv else v) * scale
                note = f"fx via {sym}"
                break
        except Exception:
            continue
    _FX[ccy] = (rate, note)
    return rate, note


# ---------- DCF ----------
def pv_stage(fcf0, g, years, w):
    pv, f = 0.0, fcf0
    for t in range(1, years + 1):
        f *= (1 + g)
        pv += f / (1 + w) ** t
    return pv, f


def dcf_ev(fcf0, g, years, w, gt=TERMINAL_G):
    pv, flast = pv_stage(fcf0, g, years, w)
    tv = flast * (1 + gt) / (w - gt)
    return pv + tv / (1 + w) ** years


def reverse_dcf(fcf0, ev_target, w, years=10, gt=TERMINAL_G):
    lo, hi = -0.30, 1.00
    if fcf0 is None or fcf0 <= 0 or ev_target is None or ev_target <= 0:
        return None, "n/a (non-positive FCF or EV)"
    if dcf_ev(fcf0, hi, years, w, gt) < ev_target:
        return None, ">100% growth needed"
    if dcf_ev(fcf0, lo, years, w, gt) > ev_target:
        return lo, "below -30% (floor)"
    for _ in range(80):
        mid = (lo + hi) / 2
        if dcf_ev(fcf0, mid, years, w, gt) < ev_target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2, None


# ---------- scores ----------
def piotroski(A):
    """A = annual table dict (lists oldest->newest). Uses last two fiscal years."""
    def pair(k):
        v = A.get(k, [])
        return (v[-2], v[-1]) if len(v) >= 2 else (None, None)
    ta0, ta1 = pair("total_assets"); ni0, ni1 = pair("net_income"); cfo0, cfo1 = pair("operating_cash_flow")
    d0, d1 = pair("total_debt"); ca0, ca1 = pair("current_assets"); cl0, cl1 = pair("current_liabilities")
    sh0, sh1 = pair("shares_use"); gp0, gp1 = pair("gross_profit"); rv0, rv1 = pair("revenue")
    roa0, roa1 = div(ni0, ta0), div(ni1, ta1)
    lev0, lev1 = div(d0, ta0), div(d1, ta1)
    cr0, cr1 = div(ca0, cl0), div(ca1, cl1)
    gm0, gm1 = div(gp0, rv0), div(gp1, rv1)
    at0, at1 = div(rv0, ta0), div(rv1, ta1)
    comp = {
        "roa_positive": None if roa1 is None else roa1 > 0,
        "cfo_positive": None if cfo1 is None else cfo1 > 0,
        "roa_improving": None if roa0 is None or roa1 is None else roa1 > roa0,
        "cfo_gt_net_income": None if cfo1 is None or ni1 is None else cfo1 > ni1,
        "leverage_falling": None if lev0 is None or lev1 is None else lev1 < lev0,
        "current_ratio_improving": None if cr0 is None or cr1 is None else cr1 > cr0,
        "no_dilution": None if sh0 is None or sh1 is None else sh1 <= sh0 * 1.005,
        "gross_margin_improving": None if gm0 is None or gm1 is None else gm1 > gm0,
        "asset_turnover_improving": None if at0 is None or at1 is None else at1 > at0,
    }
    avail = sum(v is not None for v in comp.values())
    return {"score": sum(1 for v in comp.values() if v) if avail >= 5 else None, "available": avail,
            "components": comp}


def altman(ttm_aux, mcap_native):
    ta = ttm_aux.get("total_assets"); tl = ttm_aux.get("total_liabilities")
    wc = sub(ttm_aux.get("current_assets"), ttm_aux.get("current_liabilities"))
    re_ = ttm_aux.get("retained_earnings"); ebit = ttm_aux.get("operating_income"); sales = ttm_aux.get("revenue")
    parts = [div(wc, ta), div(re_, ta), div(ebit, ta), div(mcap_native, tl), div(sales, ta)]
    if any(p is None for p in parts[:1] + parts[2:]):
        return None
    if parts[1] is None:  # missing retained earnings -> treat as 0 (conservative), note via caller
        parts[1] = 0.0
    z = 1.2 * parts[0] + 1.4 * parts[1] + 3.3 * parts[2] + 0.6 * parts[3] + 1.0 * parts[4]
    return z


# ---------- per ticker ----------
def last_valid(lst):
    for v in reversed(lst):
        if v is not None:
            return v
    return None


def analyse(ticker):
    import yfinance as yf
    tk = yf.Ticker(ticker)
    info = {}
    try:
        info = tk.info or {}
    except Exception:
        info = {}
    gaps = []
    inc, bs, cf = _frame(tk, "income_stmt"), _frame(tk, "balance_sheet"), _frame(tk, "cashflow")
    qinc, qbs, qcf = (_frame(tk, "quarterly_income_stmt"), _frame(tk, "quarterly_balance_sheet"),
                      _frame(tk, "quarterly_cashflow"))
    if inc.empty:
        gaps.append("no income_stmt")
    if bs.empty:
        gaps.append("no balance_sheet")
    if cf.empty:
        gaps.append("no cashflow")
    if qinc.empty:
        gaps.append("no quarterly statements (TTM from latest annual)")

    fin_ccy = info.get("financialCurrency") or info.get("currency") or "USD"
    px_ccy = info.get("currency") or "USD"
    fx, fxnote = fx_to_usd(fin_ccy)
    pfx, _ = fx_to_usd(px_ccy)
    if fx is None:
        gaps.append(f"no FX rate for {fin_ccy}; USD valuation unavailable")
    if fin_ccy != "USD":
        gaps.append(f"statements in {fin_ccy}; valuation converted at {fx} ({fxnote})")

    # --- annual
    frames = {"inc": inc, "bs": bs, "cf": cf}
    dates = []
    if not inc.empty:
        rev_s = row(inc, SPEC["revenue"][1])
        dates = [d for d in inc.columns if rev_s is not None and num(rev_s.get(d)) is not None][-5:]
    n = len(dates)
    akeys = list(SPEC)
    At = derive(build_period_table(frames, dates, akeys), n) if n else {k: [] for k in akeys}
    # shares used for dilution test: diluted avg shares, else shares outstanding
    At["shares_use"] = [a if a is not None else b for a, b in zip(At["shares_diluted"], At["shares_outstanding"])] if n else []
    # newer yfinance drops the "Diluted EPS"/"Diluted Average Shares" rows: derive EPS = net income / shares used
    # (statement currency; only growth rates use it, so the unit cancels)
    if n:
        At["eps_diluted"] = [e if e is not None else (ni / sh if (ni is not None and sh) else None)
                             for e, ni, sh in zip(At["eps_diluted"], At["net_income"], At["shares_use"])]
    annual ={k: [rnd(v, 6) for v in At[k]] for k in FLOW_KEYS + STOCK_KEYS}
    annual_aux = {k: [rnd(v, 6) for v in At[k]] for k in AUX_FLOW + AUX_STOCK}
    fiscal_years = [d.year for d in dates]
    for k in ("revenue", "operating_income", "net_income", "free_cash_flow", "total_assets", "total_equity"):
        if n and all(v is None for v in annual[k]):
            gaps.append(f"annual {k} missing")

    # --- TTM
    use_q = not qinc.empty
    ttm, ttm_src = {}, {}
    qdates_inc = list(qinc.columns)[-4:] if use_q else []
    qframes = {"inc": qinc, "bs": qbs, "cf": qcf}
    for k in FLOW_KEYS + AUX_FLOW + ["cost_of_revenue"]:
        st, names, tf = SPEC[k]
        val, src = None, None
        qf = qframes[st]
        if use_q and not qf.empty:
            s = row(qf, names)
            if s is not None:
                s = s.dropna().sort_index()
                if tf:
                    s = s.apply(tf)
                if len(s) >= 4 and (k not in ("shares_diluted",)):
                    last4 = s.iloc[-4:]
                    val, src = float(last4.sum()), "quarterly_sum"
                elif k == "shares_diluted" and len(s):
                    val, src = float(s.iloc[-1]), "latest_quarter"
        if val is None:
            val = last_valid(At[k]) if n else None
            src = "annual_fallback" if val is not None else None
        ttm[k], ttm_src[k] = val, src
    # derived fallbacks for ttm
    if ttm["gross_profit"] is None and ttm["revenue"] is not None and ttm["cost_of_revenue"] is not None:
        ttm["gross_profit"] = ttm["revenue"] - ttm["cost_of_revenue"]
    if ttm["ebitda"] is None:
        ttm["ebitda"] = add(ttm["operating_income"], ttm["da"])
    if ttm["free_cash_flow"] is None:
        ttm["free_cash_flow"] = sub(ttm["operating_cash_flow"], ttm["capex"])
    # TTM stocks: latest quarterly balance sheet else latest annual
    qbs_t = {}
    if use_q and not qbs.empty:
        qd = [d for d in qbs.columns][-1:]
        qt = derive(build_period_table({"inc": qinc, "bs": qbs, "cf": qcf}, qd, STOCK_KEYS + AUX_STOCK +
                                       ["lt_debt_raw", "st_debt_raw"]), 1)
        qbs_t = {k: (v[0] if v else None) for k, v in qt.items()}
    for k in STOCK_KEYS + AUX_STOCK:
        v = qbs_t.get(k)
        if v is None and n:
            v = last_valid(At[k])
            ttm_src[k] = "annual_fallback" if v is not None else None
        else:
            ttm_src[k] = "latest_quarter" if v is not None else None
        ttm[k] = v
    ttm_as_of = (str(qinc.columns[-1].date()) if use_q else (str(dates[-1].date()) if n else None))
    if use_q and any(s == "annual_fallback" for s in ttm_src.values()):
        fb = sorted(k for k, s in ttm_src.items() if s == "annual_fallback")
        gaps.append("ttm annual fallback: " + ",".join(fb))

    ttm_out = {k: rnd(ttm.get(k), 6) for k in FLOW_KEYS}
    ttm_out["as_of"] = ttm_as_of
    ttm_out["balance"] = {k: rnd(ttm.get(k), 6) for k in STOCK_KEYS + AUX_STOCK}

    # --- ratios
    def per_year(num_k, den_k="revenue"):
        return [rnd(div(a, b), 4) for a, b in zip(annual[num_k], annual[den_k])]
    fcf_m = per_year("free_cash_flow")
    gm_y, om_y, nm_y = per_year("gross_profit"), per_year("operating_income"), per_year("net_income")
    rev_n = len([v for v in annual["revenue"] if v is not None])
    c_span = 3 if len(annual["revenue"]) >= 4 else len(annual["revenue"]) - 1
    rev_cagr = cagr(annual["revenue"][-1 - c_span], annual["revenue"][-1], c_span) if c_span >= 2 else None
    eps_cagr = cagr(annual["eps_diluted"][-1 - c_span], annual["eps_diluted"][-1], c_span) if c_span >= 2 else None
    if c_span < 3 and c_span >= 2:
        gaps.append(f"cagr over {c_span}y only (short history)")
    if c_span < 2:
        gaps.append("history < 3 fiscal years; no CAGR")

    # tax rate
    tax_rate = None
    if ttm.get("pretax_income") and ttm.get("tax_provision") is not None and ttm["pretax_income"] > 0:
        tax_rate = min(max(ttm["tax_provision"] / ttm["pretax_income"], 0.0), 0.35)
    tax_used = tax_rate if tax_rate is not None else TAX_DEFAULT
    invested = None
    if ttm["total_debt"] is not None or ttm["total_equity"] is not None:
        invested = (ttm["total_debt"] or 0) + (ttm["total_equity"] or 0) - (ttm["cash"] or 0)
    nopat = mul(ttm["operating_income"], 1 - tax_used)
    roic = div(nopat, invested) if invested and invested > 0 else None
    dupont = {"net_margin": rnd(div(ttm["net_income"], ttm["revenue"])),
              "asset_turnover": rnd(div(ttm["revenue"], ttm["total_assets"])),
              "equity_multiplier": rnd(div(ttm["total_assets"], ttm["total_equity"]))}
    ic = div(ttm["operating_income"], ttm["interest_expense"]) if ttm["interest_expense"] else None
    nd = sub(ttm["total_debt"], ttm["cash"])
    nd_ebitda = div(nd, ttm["ebitda"]) if ttm["ebitda"] and ttm["ebitda"] > 0 else None
    om3 = [v for v in om_y if v is not None][-3:]
    if len(om3) >= 3:
        d = om3[-1] - om3[0]
        trend = "expanding" if d > 0.01 else "contracting" if d < -0.01 else "stable"
    else:
        trend = None
    ratios = {
        "gross_margin": gm_y, "operating_margin": om_y, "net_margin": nm_y, "fcf_margin": fcf_m,
        "ttm_margins": {"gross": rnd(div(ttm["gross_profit"], ttm["revenue"])),
                        "operating": rnd(div(ttm["operating_income"], ttm["revenue"])),
                        "net": rnd(div(ttm["net_income"], ttm["revenue"])),
                        "fcf": rnd(div(ttm["free_cash_flow"], ttm["revenue"]))},
        "roe": rnd(div(ttm["net_income"], ttm["total_equity"]) if ttm["total_equity"] and ttm["total_equity"] > 0 else None),
        "roa": rnd(div(ttm["net_income"], ttm["total_assets"])),
        "roic": rnd(roic), "tax_rate_used": rnd(tax_used), "dupont": dupont,
        "revenue_cagr_3y": rnd(rev_cagr), "eps_cagr_3y": rnd(eps_cagr), "cagr_years": c_span if c_span >= 2 else None,
        "fcf_conversion": rnd(div(ttm["free_cash_flow"], ttm["net_income"]) if (ttm["net_income"] or 0) > 0 else None),
        "sbc_pct_revenue": rnd(div(ttm["sbc"], ttm["revenue"])),
        "interest_coverage": rnd(ic, 2), "net_debt_to_ebitda": rnd(nd_ebitda, 2),
        "current_ratio": rnd(div(ttm["current_assets"], ttm["current_liabilities"]), 2),
        "capex_pct_revenue": rnd(div(ttm["capex"], ttm["revenue"])),
        "margin_trend": trend,
    }

    # --- valuation
    price = num(info.get("currentPrice")) or num(info.get("regularMarketPrice")) or num(info.get("previousClose"))
    mcap_raw = num(info.get("marketCap"))
    mcap_usd = mcap_raw * pfx if (mcap_raw and pfx) else None
    if mcap_usd is None:
        gaps.append("no market cap")
    if price is None:
        gaps.append("no price")
    shares_mkt = (mcap_raw / price) if (mcap_raw and price) else None
    conv = (lambda v: None if v is None or fx is None else v * fx)
    debt_u, cash_u = conv(ttm["total_debt"]), conv(ttm["cash"])
    ev_usd = (mcap_usd + (debt_u or 0) - (cash_u or 0)) if mcap_usd is not None else None
    ni_u, fcf_u, ebitda_u, rev_u = (conv(ttm["net_income"]), conv(ttm["free_cash_flow"]), conv(ttm["ebitda"]),
                                    conv(ttm["revenue"]))
    pe_ttm = div(mcap_usd, ni_u) if (ni_u or 0) > 0 else None
    # forward EPS (currency heuristic for ADRs)
    fwd_eps = num(info.get("forwardEps"))
    fwd_note = None
    if fwd_eps is not None and shares_mkt and ni_u and ni_u > 0 and fin_ccy != px_ccy and fx:
        r_as_is = (fwd_eps * shares_mkt * (pfx or 1)) / ni_u
        r_conv = (fwd_eps * fx * shares_mkt * (pfx or 1)) / ni_u
        if abs(math.log(max(r_conv, 1e-9))) < abs(math.log(max(r_as_is, 1e-9))) and (r_as_is > 5 or r_as_is < 0.2):
            fwd_eps = fwd_eps * fx
            fwd_note = f"forwardEps looked like {fin_ccy}; converted"
            gaps.append(fwd_note)
    pe_fwd = div(price, fwd_eps) if (fwd_eps or 0) > 0 else None
    eps_growth = None
    peg_basis = None
    if fwd_eps and shares_mkt and ni_u and ni_u > 0 and fwd_eps > 0:
        g = fwd_eps * shares_mkt * (pfx or 1) / ni_u - 1
        if g > 0:
            eps_growth, peg_basis = g, "forward EPS vs TTM"
    if eps_growth is None and eps_cagr and eps_cagr > 0:
        eps_growth, peg_basis = eps_cagr, "eps_cagr_3y"
    peg = div(pe_fwd, eps_growth * 100) if (pe_fwd and eps_growth) else None

    beta_raw = num(info.get("beta"))
    beta = min(max(beta_raw if beta_raw is not None else 1.0, 0.8), 2.0)
    if beta_raw is None:
        gaps.append("no beta (1.0 assumed)")
    ke = RF + beta * ERP
    kd = KD_PRE * (1 - TAX_DEFAULT)
    if mcap_usd:
        dd = debt_u or 0
        wacc = (mcap_usd * ke + dd * kd) / (mcap_usd + dd)
    else:
        wacc = None

    dcf = {"method": "2-stage FCF DCF", "terminal_growth": TERMINAL_G, "wacc": rnd(wacc), "beta_used": rnd(beta, 3),
           "cost_of_equity": rnd(ke), "cost_of_debt_after_tax": rnd(kd)}
    fcf_base, base_note = None, None
    if fcf_u is not None and fcf_u > 0:
        fcf_base, base_note = fcf_u, "TTM FCF"
    else:
        ann = [conv(v) for v in annual["free_cash_flow"][-3:] if v is not None]
        if ann and sum(ann) / len(ann) > 0:
            fcf_base, base_note = sum(ann) / len(ann), "3y avg annual FCF (TTM FCF non-positive)"
    g0 = min(max(rev_cagr if rev_cagr is not None else 0.0, 0.0), 0.25)
    g5 = 0.5 * g0 + 0.5 * 0.05
    dcf.update({"fcf_base": rnd(fcf_base, 2), "fcf_base_basis": base_note, "growth_5y": rnd(g5),
                "growth_blend": "0.5*min(max(rev_cagr_3y,0),25%) + 0.5*5%"})
    rev_dcf, rev_note = None, None
    if fcf_base and wacc and mcap_usd and shares_mkt and price and ev_usd:
        evd = dcf_ev(fcf_base, g5, 5, wacc)
        eq = evd - (debt_u or 0) + (cash_u or 0)
        iv = eq / shares_mkt / (pfx or 1)
        if iv <= 0:   # debt exceeds the DCF enterprise value: equity worth ~0 on this model, not "-280%"
            dcf.update({"intrinsic_ev_usd": rnd(evd, 0), "intrinsic_value_per_share": 0.0, "upside_pct": -1.0,
                        "note": "net debt exceeds DCF enterprise value; upside floored at -100%"})
        else:
            dcf.update({"intrinsic_ev_usd": rnd(evd, 0), "intrinsic_value_per_share": rnd(iv, 2),
                        "upside_pct": rnd(iv / price - 1)})
        # same DCF on owner FCF = FCF - stock-based comp (SBC is a real cost to shareholders; flatters software DCFs)
        sbc_u = conv(ttm.get("sbc"))
        if sbc_u is not None and sbc_u > 0:
            base2 = fcf_base - sbc_u
            if base2 > 0:
                iv2 = (dcf_ev(base2, g5, 5, wacc) - (debt_u or 0) + (cash_u or 0)) / shares_mkt / (pfx or 1)
                dcf.update({"fcf_base_after_sbc": rnd(base2, 2), "intrinsic_value_per_share_after_sbc": rnd(max(iv2, 0.0), 2),
                            "upside_pct_after_sbc": rnd(max(iv2 / price - 1, -1.0))})
            else:
                dcf.update({"fcf_base_after_sbc": rnd(base2, 2), "intrinsic_value_per_share_after_sbc": None,
                            "upside_pct_after_sbc": None, "note_after_sbc": "FCF minus SBC is not positive"})
        rev_dcf, rev_note = reverse_dcf(fcf_base, ev_usd, wacc)
    else:
        dcf.update({"intrinsic_value_per_share": None, "upside_pct": None,
                    "note": "no positive FCF base" if not fcf_base else "missing market data"})
        gaps.append("DCF unavailable: " + dcf["note"])
    valuation = {
        "price": rnd(price, 4), "price_currency": px_ccy, "market_cap_usd": rnd(mcap_usd, 0), "ev_usd": rnd(ev_usd, 0),
        "pe_ttm": rnd(pe_ttm, 2), "pe_fwd": rnd(pe_fwd, 2),
        "ev_ebitda": rnd(div(ev_usd, ebitda_u) if (ebitda_u or 0) > 0 else None, 2),
        "ev_sales": rnd(div(ev_usd, rev_u), 2),
        "p_fcf": rnd(div(mcap_usd, fcf_u) if (fcf_u or 0) > 0 else None, 2),
        "fcf_yield": rnd(div(fcf_u, mcap_usd)),
        "peg": rnd(peg, 2), "peg_basis": peg_basis, "dcf": dcf,
        "reverse_dcf_implied_growth": rnd(rev_dcf), "reverse_dcf_note": rev_note,
        "reverse_dcf_basis": "FCF growth p.a. over 10y then 3% terminal, same WACC, matching current EV",
    }

    # --- scores
    pio = piotroski(At)
    mc_native = (mcap_usd / fx) if (mcap_usd and fx) else None
    az = altman({**{k: ttm.get(k) for k in ("total_assets", "total_liabilities", "current_assets", "current_liabilities",
                                            "retained_earnings", "operating_income", "revenue")}}, mc_native)
    scores = {"piotroski_f": pio["score"], "piotroski": pio, "altman_z": rnd(az, 2),
              "altman_note": "manufacturing formula; less meaningful for asset-light software/services"}
    if pio["score"] is None:
        gaps.append("piotroski: insufficient data")
    if az is None:
        gaps.append("altman_z unavailable")

    # --- flags
    flags = []
    def F(c, s):
        if c:
            flags.append(s)
    F((ttm["free_cash_flow"] or 0) < 0 and ttm["free_cash_flow"] is not None, "negative FCF")
    F((ratios["sbc_pct_revenue"] or 0) > 0.10, "SBC > 10% of revenue")
    F(nd is not None and nd < 0, "net cash")
    F(trend == "contracting", "margin compression 3y")
    F(trend == "expanding", "margin expansion 3y")
    F(pio["score"] is not None and pio["score"] <= 3, "F-score <= 3")
    F(pio["score"] is not None and pio["score"] >= 8, "F-score >= 8")
    F(az is not None and az < 1.8, "Altman Z < 1.8")
    F(nd_ebitda is not None and nd_ebitda > 3, "net debt/EBITDA > 3")
    F(ic is not None and ic < 3, "interest coverage < 3")
    F(ttm["net_income"] is not None and ttm["net_income"] < 0, "negative earnings")
    F(rev_cagr is not None and rev_cagr < 0, "revenue shrinking (3y CAGR < 0)")
    F(ratios["current_ratio"] is not None and ratios["current_ratio"] < 1, "current ratio < 1")
    F(ratios["fcf_conversion"] is not None and ratios["fcf_conversion"] < 0.7, "FCF conversion < 70%")
    F(rev_dcf is not None and rev_dcf > 0.25, "priced for >25% FCF growth (reverse DCF)")
    F(dcf.get("upside_pct") is not None and dcf["upside_pct"] > 0.3, "DCF upside > 30%")
    F(dcf.get("upside_pct") is not None and dcf["upside_pct"] < -0.3, "DCF downside > 30%")
    F(roic is not None and roic > 0.25, "ROIC > 25%")
    F(roic is not None and wacc is not None and roic < wacc, "ROIC < WACC")

    prof = {"name": info.get("longName") or info.get("shortName"), "sector": info.get("sector"),
            "industry": info.get("industry"), "country": info.get("country"), "beta_raw": beta_raw,
            "earnings_growth_yf": num(info.get("earningsGrowth")), "revenue_growth_yf": num(info.get("revenueGrowth"))}
    return {
        "ticker": ticker, "as_of": datetime.now().isoformat(timespec="seconds"), "currency": px_ccy,
        "financial_currency": fin_ccy, "fx_to_usd": rnd(fx, 8), "fx_note": fxnote,
        "units_note": "statement values in financial_currency (raw units); valuation block in USD",
        "profile": prof, "fiscal_years": fiscal_years, "fiscal_year_ends": [str(d.date()) for d in dates],
        "annual": annual, "annual_aux": annual_aux, "ttm": ttm_out, "ratios": ratios, "scores": scores,
        "valuation": valuation, "peers": None, "flags": flags, "data_gaps": gaps,
    }


# ---------- second pass ----------
PCT_METRICS = {
    "gross_margin": lambda d: d["ratios"]["ttm_margins"]["gross"],
    "operating_margin": lambda d: d["ratios"]["ttm_margins"]["operating"],
    "roic": lambda d: d["ratios"]["roic"],
    "revenue_cagr_3y": lambda d: d["ratios"]["revenue_cagr_3y"],
    "fcf_yield": lambda d: d["valuation"]["fcf_yield"],
    "ev_ebitda": lambda d: d["valuation"]["ev_ebitda"],
    "piotroski_f": lambda d: d["scores"]["piotroski_f"],
}
MEDIAN_EXTRA = {"pe_fwd": lambda d: d["valuation"]["pe_fwd"], "ev_sales": lambda d: d["valuation"]["ev_sales"]}


def peers_pass(tickers):
    docs = {}
    for t in tickers:
        d = load_json(OUT / f"{t}.json")
        if d:
            docs[t] = d
    allm = {**PCT_METRICS, **MEDIAN_EXTRA}
    vals = {m: {t: num(f(d)) for t, d in docs.items()} for m, f in allm.items()}
    ind_of = {t: (d["profile"].get("industry"), d["profile"].get("sector")) for t, d in docs.items()}

    def group(t):
        ind, sec = ind_of[t]
        members = [x for x in docs if ind_of[x][0] == ind and ind]
        if len(members) >= 4:
            return f"industry:{ind}", members
        members = [x for x in docs if ind_of[x][1] == sec and sec]
        return (f"sector:{sec}", members) if len(members) >= 2 else ("universe", list(docs))

    summary = []
    for t, d in docs.items():
        pc = {}
        for m in PCT_METRICS:
            v = vals[m][t]
            pool = [x for x in vals[m].values() if x is not None]
            if v is None or len(pool) < 5:
                pc[m] = None
                continue
            lower = sum(1 for x in pool if x < v); eq = sum(1 for x in pool if x == v)
            pc[m] = round(100 * (lower + 0.5 * eq) / len(pool), 1)
        gname, members = group(t)
        med = {}
        for m in allm:
            pool = [vals[m][x] for x in members if vals[m][x] is not None and x != t]
            med[m] = rnd(float(np.median(pool)), 4) if len(pool) >= 2 else None
        d["peers"] = {"universe_percentiles": pc, "percentile_note": "0-100 rank of the ticker's value within the "
                      f"universe ({len(docs)} tickers); higher = larger value (for ev_ebitda higher = more expensive)",
                      "group": gname, "group_n": len(members), "group_medians_ex_self": med}
        save_json(OUT / f"{t}.json", d)
        v, r = d["valuation"], d["ratios"]
        summary.append({
            "ticker": t, "name": d["profile"].get("name"), "sector": d["profile"].get("sector"),
            "industry": d["profile"].get("industry"), "financial_currency": d["financial_currency"],
            "market_cap_usd": v["market_cap_usd"], "price": v["price"],
            "gross_margin": r["ttm_margins"]["gross"], "operating_margin": r["ttm_margins"]["operating"],
            "net_margin": r["ttm_margins"]["net"], "fcf_margin": r["ttm_margins"]["fcf"], "roic": r["roic"],
            "roe": r["roe"], "revenue_cagr_3y": r["revenue_cagr_3y"], "fcf_conversion": r["fcf_conversion"],
            "net_debt_to_ebitda": r["net_debt_to_ebitda"], "current_ratio": r["current_ratio"],
            "pe_ttm": v["pe_ttm"], "pe_fwd": v["pe_fwd"], "ev_ebitda": v["ev_ebitda"], "p_fcf": v["p_fcf"],
            "fcf_yield": v["fcf_yield"], "peg": v["peg"], "wacc": v["dcf"].get("wacc"),
            "dcf_value": v["dcf"].get("intrinsic_value_per_share"), "dcf_upside_pct": v["dcf"].get("upside_pct"),
            "reverse_dcf_growth": v["reverse_dcf_implied_growth"], "piotroski_f": d["scores"]["piotroski_f"],
            "altman_z": d["scores"]["altman_z"], "margin_trend": r["margin_trend"], "percentiles": pc,
            "flags": d["flags"], "n_data_gaps": len(d["data_gaps"]),
        })
    save_json(OUT / "_summary.json", {"as_of": datetime.now().isoformat(timespec="seconds"), "n": len(summary),
                                      "rows": summary})
    return len(summary)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--peers-only", action="store_true")
    ap.add_argument("--skip-fresh-hours", type=float, default=0)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    universe = load_universe()["tickers"]
    todo = a.tickers or universe
    if not a.peers_only:
        for i, t in enumerate(todo, 1):
            f = OUT / f"{t}.json"
            if a.skip_fresh_hours and f.exists() and (time.time() - f.stat().st_mtime) < a.skip_fresh_hours * 3600:
                log(f"[{i}/{len(todo)}] {t}: fresh, skipped")
                continue
            doc = None
            for attempt in range(2):
                try:
                    doc = analyse(t)
                    break
                except Exception as e:
                    log(f"  {t}: attempt {attempt + 1} failed: {type(e).__name__}: {e}")
                    time.sleep(1.5)
            if doc is None:
                doc = {"ticker": t, "as_of": datetime.now().isoformat(timespec="seconds"), "currency": None,
                       "fiscal_years": [], "annual": {}, "ttm": {}, "ratios": {"ttm_margins": {}}, "scores": {},
                       "valuation": {"dcf": {}}, "peers": None, "flags": [], "profile": {},
                       "financial_currency": None, "data_gaps": ["fetch failed"]}
            save_json(f, doc)
            log(f"[{i}/{len(todo)}] {t}: years={len(doc['fiscal_years'])} gaps={len(doc['data_gaps'])} "
                f"F={doc['scores'].get('piotroski_f')} dcf_up={doc['valuation']['dcf'].get('upside_pct')}")
            time.sleep(0.3)
    n = peers_pass(universe)
    log(f"peers pass + summary written for {n} tickers")


if __name__ == "__main__":
    run_main(main)
