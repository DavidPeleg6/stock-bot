"""Portfolio construction helpers shared by recommend.py and backtest.py (PyPortfolioOpt Black-Litterman)."""
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")


def cov_lw(px):
    from pypfopt import risk_models
    return risk_models.CovarianceShrinkage(px, frequency=252).ledoit_wolf()


def compute_clusters(corr, cut=0.5):
    """Average-linkage hierarchical clustering on distance 1-corr, cut at `cut`. Returns ({ticker: id}, {id: [members]}); ids 1..k by size."""
    from scipy.cluster.hierarchy import linkage, fcluster
    from scipy.spatial.distance import squareform
    c = corr.copy().fillna(0.0)
    c = (c + c.T) / 2
    d = (1.0 - c.values).clip(min=0)
    np.fill_diagonal(d, 0.0)
    if len(c) < 2:
        return {t: 1 for t in c.index}, {1: list(c.index)}
    lab = fcluster(linkage(squareform(d, checks=False), method="average"), t=cut, criterion="distance")
    groups = {}
    for t, l in zip(c.index, lab):
        groups.setdefault(int(l), []).append(t)
    order = sorted(groups.values(), key=lambda m: (-len(m), m[0]))
    members = {i + 1: m for i, m in enumerate(order)}
    return {t: i for i, m in members.items() for t in m}, members


def mean_pairwise_corr(corr, tickers):
    t = list(tickers)
    if len(t) < 2:
        return None
    m = corr.loc[t, t].values
    return float((m.sum() - len(t)) / (len(t) * (len(t) - 1)))


def market_prior(S, mcaps, delta, mode="equal"):
    """Implied prior returns. mode 'equal': equal-weight 'caps' (no mega-cap bias); 'market_cap': real caps (equal if missing)."""
    from pypfopt import black_litterman
    tick = list(S.index)
    caps = pd.Series({t: (mcaps or {}).get(t) for t in tick}, dtype=float)
    if mode == "equal" or caps.isna().any() or (caps <= 0).any():
        caps = pd.Series(1.0, index=tick)   # equal-cap fallback
    return black_litterman.market_implied_prior_returns(caps, delta, S, risk_free_rate=0.0), caps


def black_litterman_weights(px, mcaps, views=None, cfg=None, return_info=False, clusters=None):
    """px: price DataFrame of the selected names (>= ~200 rows). views: list of {ticker, q, conf} with q = absolute
    annualized expected return. Returns weights Series (sums to 1) and info dict. Falls back to equal weight on failure."""
    from pypfopt import BlackLittermanModel, EfficientFrontier
    cfg = cfg or {}
    n = px.shape[1]
    tick = list(px.columns)
    wmin, wmax = cfg.get("min_weight", 0.05), cfg.get("max_weight", 0.25)
    bl = cfg.get("bl", {})
    info = {"method": "black_litterman_max_sharpe", "fallback": None}
    eq = pd.Series(1.0 / n, index=tick)
    try:
        S = cov_lw(px)
        pi, caps = market_prior(S, mcaps, bl.get("risk_aversion", 2.5), cfg.get("bl_prior", "equal"))
        info["bl_prior"] = cfg.get("bl_prior", "equal")
        info["prior_annual"] = {t: round(float(pi[t]), 4) for t in tick}
        info["equal_cap_prior"] = bool((caps == 1.0).all())
        if views:
            P = np.zeros((len(views), n))
            Q = np.zeros(len(views))
            conf = []
            for i, v in enumerate(views):
                P[i, tick.index(v["ticker"])] = 1.0
                Q[i] = v["q"]
                conf.append(float(np.clip(v.get("conf", 0.5), 0.05, 0.95)))
            m = BlackLittermanModel(S, pi=pi, Q=Q, P=P, omega="idzorek", view_confidences=conf, tau=bl.get("tau", 0.05))
            mu = m.bl_returns()
            S_post = m.bl_cov()
            info["views"] = [{"ticker": v["ticker"], "q": round(float(v["q"]), 4), "conf": round(float(c), 2),
                              "src": v.get("src")} for v, c in zip(views, conf)]
        else:
            mu, S_post = pi, S
        info["posterior_annual"] = {t: round(float(mu[t]), 4) for t in tick}
        ef = EfficientFrontier(mu, S_post, weight_bounds=(wmin, wmax))
        cap = cfg.get("max_cluster_weight")
        if clusters and cap and cap < 1.0:
            mapper = {t: f"c{clusters[t]}" for t in tick}
            ef.add_sector_constraints(mapper, {}, {c: cap for c in set(mapper.values())})
            info["cluster_cap"] = cap
        ef.max_sharpe(risk_free_rate=0.0)
        w = pd.Series(ef.clean_weights(cutoff=0.0, rounding=None)).reindex(tick).fillna(0.0)
        w = w / w.sum()
        info["exp_return"], info["exp_vol"], info["sharpe"] = (round(float(x), 4) for x in ef.portfolio_performance(risk_free_rate=0.0))
        return (w, info) if return_info else w
    except Exception as e:  # solver / data failure -> equal weight
        info["method"] = "equal_weight"
        info["fallback"] = f"{type(e).__name__}: {e}"
        return (eq, info) if return_info else eq
