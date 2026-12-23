"""Standalone importer: live current.json + vault claims into stocky.db (imp_ tables).

DB-DEPTH step 1 (claims parser + dedupe + supersedes) and step 2 (import live
current.json fully) from PORTFOLIO_PLAN.md §9. Standalone artifact: writes only
into `imp_*` tables so it can never collide with build_viewer.py's schema, and
never deletes or rewrites build_viewer's tables.

Design:
  * Lanes write notes only (append-only, dated sections under '## Stocky notes').
    This script is the batch import: it reads every note in the vault and upserts
    claims into imp_claims with a stable dedupe_key and a supersedes_claim_id
    link when a newer section restates the same fact.
  * dedupe_key = sha1(ticker|source_url|normalized-text-prefix160): same URL +
    same text = duplicate (skipped). Supersession requires BOTH word-set Jaccard
    >= 0.8 AND an identical first-6-token subject opener, so URL sharing or
    template wording alone never supersedes (Q4 guidance vs FY guidance in one
    release are different facts).
  * supersedes_claim_id points from a newer restatement to the prior claim it
    replaces; superseded_by is the reverse ('next') back-pointer, so
    `superseded_by IS NULL` identifies the current claim in a chain and the
    imp_claims_current view is a query-ready current-only set.
  * published_at = date parsed from the bullet's 'Source: <publisher>, YYYY-MM-DD'
    part; NULL when absent/invalid or later than the collection (section) date.
  * Live current.json is imported in full into imp_plan_* (positions, the 30
    candidates, the 13 conviction exclusions, per-position hypotheses, paper
    books, the long/short book, and run meta) so the DB alone can answer
    why-in / why-out (MU in, SNDK despite negative spillover, NVDA out).
  * The v6 pilot block (forecast ledger + ripple residual) and the
    per-position forecasts are imported as imp_plan_forecasts / imp_plan_v6 /
    imp_plan_selection / imp_plan_llm_review, plus the plan's rating matrix and
    top_buys/avoid lists, so the newest engine outputs (v6 forecast gap/ripple,
    selection trace, analyst ratings, buy/avoid reasons) are queryable from the
    DB too.
  * DB-DEPTH step 3 (this build): full untruncated Falsifiable bullets into
    imp_claim_full; every price-checkable test graded from `prices` into
    imp_test_outcomes (pass/fail/unresolvable/pending, upsert by
    claim_key/check_date/kind); per-position mark-to-market into
    imp_plan_position_outcomes. All imp_* only, canonical tables untouched.
  * DB-DEPTH step 4: imp_ingestion_batches audit row per run (notes/current
    fingerprints, canonical counts, imp_* counts, runtime) + an
    ingestion_log.jsonl companion line per run next to the DB (survives the
    rebuilds that recreate stocky.db; the table itself is the current-DB
    snapshot) + imp_sources provenance view (ticker, source_url, claim count,
    first/last seen).
  * DB-DEPTH step 5: imp_calibration_metrics (hit/miss by tier/kind/horizon)
    + an imp_test_overdue view.
  * DB-DEPTH step 6: temporal universe membership (imp_membership + a
    imp_membership_current view) derived from the seed and the additions
    waves — valid_from/valid_to, retirement reasons; the negative set is
    kept forever. Idempotent (unchanged rows are not rewritten).
  * DB-DEPTH step 7: full graph edges (rich metadata) into imp_edges and the
    live plan's decision ledger (why each candidate is in / out) into
    imp_decisions, both derived from graph.json / current.json so the imp_*
    layer answers relationship + why-in/why-out without the notes or the
    canonical tables. Idempotent upsert by edge_id / ticker; unchanged rows
    are not rewritten, absent rows are deleted and counted (edges only when
    the graph date is not older than what is already stored).
  * DB-DEPTH step 8: the live plan pinned to a sha256 of current.json in
    imp_plan_snapshots (immutable snapshot history, §4 plans) plus the plan
    blocks the per-table imports do not cover (sizing/Black-Litterman outputs,
    benchmarks, tech100, portfolio 1-month forecast, long/short book, trade
    rules, selection trace, clusters, data_gaps) into imp_plan_extras; and a
    per-claim source table imp_source_claims carrying the bitemporal pair
    published_at (when the source was published) vs collected_at (the note
    section date Stocky collected it) with the lag in days; an
    imp_claims_decay view applies the §4 half-life by tier at query time
    (rumor 7d, unconfirmed/unresolved 30d, reported 90d, confirmed 180d) and
    flags expired claims. Claims are immutable here, so the provenance table
    upserts by claim_id DO NOTHING and a second run writes nothing.
  * DB-DEPTH step 9: the deterministic position<->claim candidate pool
    (imp_position_claim_links) feeding §4's position_claims target, plus the
    §5 signal-firewall coverage views (imp_position_claim_coverage,
    imp_position_claim_eligible). Every field is derived from imp_claims / the
    claim-decay view / imp_claim_full and the documented engine filter (21-day
    window, T1/T2 only, no superseded/expired, two independent T2 domains);
    semantic SUPPORTS/OPPOSES/RISK stance is NOT invented — that stays with
    Claude/the engine. Idempotent upsert by (ticker, claim_id).
  * DB-DEPTH step 10: the §8 'ego-graph depth <=2' surface, derived only from
    the step-7 imp_edges (graph.json) — imp_graph_adj (bidirectional adjacency
    with edge metadata), imp_ego_depth (distinct root/depth/node with path,
    via, edge, confidence and hypothesis counts), and the imp_position_ego /
    imp_ego_summary views for the 12 live positions. Traversal is structural:
    no stance, score, weight or relationship is invented; edge role, source,
    confidence and the graph's own falsifiable hypothesis stay attached to
    the adjacency. Recomputed from imp_edges on every run; idempotent upsert
    by (edge_id, hop_dir) / (root, depth, node), stale rows deleted.
  * DB-DEPTH step 11: the DB side of §9 item 4 (viewer decision pages +
    calibration dashboard) and the §8 "Next" readout items — score
    waterfall, decision chain claim->feature->rank->weight, "Due this week"
    and the hit-rate ledger. imp_score_waterfall flattens the frozen plan
    snapshot's scores_json verbatim (one row per component, with a
    value_kind so numeric scores, booleans, dates and NULLs stay distinct;
    never re-weighted, normalized or recomputed). The imp_decision_chain,
    imp_due_this_week and imp_hit_rate_ledger views join only existing
    imp_* surfaces. Nothing here takes a stance, invents a score/weight/
    relationship, or supplies §4's "strongest opposing claim"; every field
    traces to a live file or an existing imp_* row. Views are query-time;
    the waterfall is an idempotent upsert with stale-key pruning, pinned
    to the current plan snapshot sha256.
  * DB-DEPTH step 12: two query-time readout views that make the §9 item 4
    surfaces renderable with one query each. imp_position_decision_page is a
    1:1 per-position dossier (12 rows) assembled from imp_decision_chain plus
    PRE-AGGREGATED one-to-many surfaces (waterfall, due-this-week, overdue,
    ego, claim decay) and the 1:1 outcome/risk tables, so no join fanout can
    inflate a count. imp_calibration_dashboard keeps the 16
    imp_hit_rate_ledger buckets uncollapsed and attaches tier-scoped structural
    counts only at the tier grain (never AVG across buckets; '(all)' keeps
    NULL). Both are structural: raw counts, verbatim JSON payloads and dates
    only; no stance, score, weight, driver/drag label, severity verdict or
    relationship is invented, and §4's "strongest opposing claim" stays with
    Claude/the engine. Views are dropped and recreated every run.
  * DB-DEPTH step 13: closes §4's ingestion_batches target "Reconciles
    universe vs notes vs files". imp_price_coverage is a per-ticker census
    derived READ-ONLY from build_viewer's canonical `prices` (daily closes),
    rebuilt with an idempotent upsert by ticker and stale-row pruning.
    imp_coverage_reconciliation is a 405-row query-time view keyed on
    imp_membership_current, joining ONLY pre-aggregated per-ticker CTEs from
    the notes/claims, source, graph, decision, position and price legs (no
    Cartesian fanout, counts/dates only); imp_coverage_orphans is the reverse
    direction, listing imp_* rows for tickers outside the live universe.
    Structural only: no stance, score, weight (except the verbatim frozen
    plan weight), severity verdict or relationship is invented, and the
    has_zero_claims flag is named after exactly what it measures (parsed
    dated-section bullets), not a verdict about the note file. Views are
    dropped before creation; canonical tables are never written.
  * DB-DEPTH step 14: the §7 metric 5 'risk concentration — effective bets,
    cluster weight (descriptive only)' and §4 'cluster (descriptive only;
    model v4/v5 have no live cluster caps)' surfaces, as three query-time
    views over existing imp_* objects: imp_position_concentration (12 rows,
    1:1 per frozen position: VERBATIM weight/actual_weight/cluster,
    deterministic weight_rank, share_of_position_weight_sum, cumulative
    weight), imp_concentration_summary (1 row: weight sums, HHI of frozen
    weight shares, effective_bets, top-3 share, cluster bucket counts) and
    imp_cluster_exposure (one row per frozen-position cluster bucket, with
    each leg pre-aggregated in its OWN CTE). Descriptive only: NO threshold
    flag, cap-breach boolean, severity label, score, new per-position weight
    or relationship is invented; §5 sizing/turnover and §7's SOX-beta /
    per-tier stress drawdown (needs returns outside imp_*) stay with Claude /
    the engine. Frozen `weight` and `actual_weight` are never conflated,
    re-normalized or CAST from text; denominators use NULLIF, shares are
    distinct from `weight`, rank/ties use ROW_NUMBER with a ticker tie-break
    and an explicit ROWS window frame, and every view is pinned to the single
    imp_plan_snapshot_current sha256. Views are dropped before creation.
  * DB-DEPTH step 15: the §7 metric 1 'frozen-plan OOS excess vs SPY and
    point-in-time EW-universe' surfaces, DESCRIPTIVE / gross (frictionless
    paper marks) only. imp_oos_returns is a materialized daily OOS return
    series derived READ-ONLY from build_viewer's canonical `prices` (LAG is
    computed over the FULL ordered series BEFORE the date > asof_price_date
    filter, so the first OOS bar keeps its asof->first-day return; prev_date
    and gap_days expose bar continuity); imp_oos_window is a per-ticker
    endpoint window (latest bar <= asof, latest bar > asof, simple
    oos_return = last_close/NULLIF(asof_close,0)-1, NULL — never 0 — when
    there is no later bar). Both are idempotent upserts with stale pruning,
    pinned to imp_plan_snapshot_current's sha256/asof; canonical tables are
    never written. Three query-time views over imp_* ONLY:
    imp_oos_benchmarks (SPY/QQQ/SOXX verbatim price series + an
    'EW_UNIVERSE_PIT' buy-and-hold equal-weight row from point-in-time
    membership, with n_universe_asof/n_universe_priced coverage so no
    post-asof survivorship filtering is hidden), imp_oos_calendar (one row
    per OOS date: priced/universe counts, mean daily simple return — NOT
    compounded — and max bar gap) and imp_oos_excess (1 row: VERBATIM frozen
    plan weight x imp_plan_position_outcomes.return_since_entry, gated on
    completeness with covered_frozen_weight; SPY and EW-universe returns;
    gross_excess_vs_spy / gross_excess_vs_ew_universe; endpoint dates and
    oos_trading_days exposed for alignment/small-sample honesty).
    Guardrails (agy Hydrogen design review, checked against §4/§5/§7/§8):
    point-in-time membership is valid_from <= asof AND (valid_to IS NULL OR
    valid_to > asof), never current-status filtering; benchmark returns use
    SIMPLE returns only (no compounding of daily means, no log/return
    convention mixing); frozen `weight` is never conflated with
    `actual_weight`; every 1:N leg is pre-aggregated in its OWN CTE; NULLIF
    guards on denominators; UNION ALL; DROP VIEW before CREATE. NOT claimed
    here and OUT OF SCOPE: net-of-costs / cost drag / turnover budget (§5,
    the engine's <month>.books.json owns those), SOX beta, alpha, Sharpe,
    annualized vol, tracking error, max drawdown / path risk, any 'beat' or
    performance verdict, stance, 'strongest opposing claim' (§4) or
    regenerated narrative (§8). §7 metric 1 says 'net of costs' — this DB
    surface is only its gross, frictionless descriptive component.


  * DB-DEPTH step 16: the DESCRIPTIVE input surface for §7 metric 3
    ('per-signal IC over ALL scored candidates, not just picks') — the raw
    (frozen signal, realized OOS return) pairs with NO IC, t-stat, p-value,
    correlation, rank verdict or severity computed. Two query-time views
    over imp_* objects ONLY, pinned to imp_plan_snapshot_current's sha256.
    imp_candidate_signal_returns is exactly 1 row per scored candidate
    (the full imp_plan_candidates set, picks AND non-picks), LEFT-joined
    (never INNER) so a name with no OOS mark or a missing signal stays with
    NULLs instead of being silently dropped into survivorship bias: frozen
    rank/composite0/composite/conviction/cluster/in_llm_call/is_picked
    (verbatim `selected`)/excluded, the four candidate-scope frozen signal
    components pivoted from imp_score_waterfall in their OWN CTE (only
    value_kind='num' rows, so a bool/str/date component is never CAST into
    a number; missing components stay NULL), the realized OOS window from
    imp_oos_window in its OWN 1:1 CTE (returns VERBATIM from step 15's
    NULLIF-guarded materialization, so no denominator arises here), and
    SPY / point-in-time EW-universe returns + oos_trading_days from
    imp_oos_benchmarks in their OWN 1-row CTE. excess_vs_spy /
    excess_vs_ew_universe are plain arithmetic differences of simple
    returns (NULL when either leg is NULL). n_numeric_signals is the sole
    COALESCE-to-0 (a COUNT). imp_candidate_signal_coverage is 1 row of
    structural completeness counts (n_candidates, n_distinct_tickers,
    n_picked, n_not_picked, n_with_oos_return, n_with_all_4_signals,
    n_with_excess_vs_spy, endpoint dates, oos_trading_days,
    n_universe_asof/priced) — no AVG rollup, threshold or verdict flag;
    it exists so the 'all scored candidates' grain is verifiable, not to
    grade anything. Guardrails (agy Hydrogen design review, checked
    against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md, files win):
    snapshot-pinned; full candidate set (both is_picked=1 and =0 rows),
    LEFT JOIN from candidates; every 1:N leg pre-aggregated in its OWN
    CTE; COALESCE-to-0 on counts only; no CAST of text to REAL, no
    invented score/weight/stance/relationship, no IC/Spearman/Pearson/
    t-stat/p-value/verdict/severity column; DROP VIEW before CREATE.
    §7 metric 3's IC computation, §4's 'strongest opposing claim', §5
    sizing/turnover and §7's net-of-costs grading stay with Claude/the
    engine/its learner; canonical tables are read-only.
  * DB-DEPTH step 18: the DESCRIPTIVE input surface for §5's "every sizing
    claim: claim_id -> URL -> retrieved_at" audit trail and §4's bitemporal
    `sources` / `claims` lifecycle, at FULL-CORPUS claim grain (not just the
    12 positions' links from step 9). Three query-time views over imp_*
    objects ONLY, pinned to the single imp_plan_snapshot_current sha256/asof;
    NO clock-dependent date('now'): the age reference is a DATA-PINNED
    claim_date = MAX ISO section_date, and expiry is measured against the
    frozen plan asof. imp_claim_provenance is 1:1 with imp_claims (LEFT JOINs
    to 1:1/DISTINCT CTEs only, so no fanout and no survivorship drop):
    VERBATIM claim metadata + the imp_source_claims bitemporal pair
    (published_at/collected_at/lag_days) + imp_claims_decay's clock-free
    half_life_days/anchor/expires_at + step-9 link fields only where they
    exist, plus purely descriptive temporal/completeness facts (age_days,
    days_after_plan_asof, days_to_expiry_at_plan_asof — signed, negative
    left visible, NULL on non-ISO; is_iso_*, has_*, membership flags).
    imp_claim_provenance_summary is 1 structural row of counts/extremes
    (no AVG rollup); imp_firewall_position_audit is 12 rows of COUNTS ONLY
    feeding §5's T2 two-domain check and §4's opposing-claim check WITHOUT
    asserting pass/fail. NO stance, score, weight, verdict, severity,
    firewall_pass, sizing_allowed, tier_compliant, decayed_strength,
    effective_confidence, staleness_score, revalidation/half-life policy,
    IC/beta/Sharpe/drawdown or invented relationship — the §5 firewall's
    pass/fail and §4's strongest-opposing-claim choice stay with Claude /
    the engine / its learner; confidence and half-life stay upstream
    metadata, not validated evidence. Guardrails (agy Hydrogen design
    second opinion, checked against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md,
    files win): ISO-shape GLOB before every julianday(), NULLIF(TRIM())
    with NULL (never 0.0 or '') for missing text, every 1:N leg collapsed
    in its OWN CTE (links GROUP BY claim_id; position audit pre-aggregates
    provenance and links separately), DISTINCT-ticker CTEs, COALESCE-to-0
    on counts only, no CAST of text to REAL, DROP VIEW before CREATE.
    §7 metric 4's cost drag / turnover and metric 5's SOX beta / per-tier
    stress drawdown stay with the engine. Canonical tables are read-only.
  * DB-DEPTH step 17: the DESCRIPTIVE input surface for §4's "edges ...
    expiry/revalidation (zero ever ended — decay required)". Three
    query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof. imp_edges_decay is exactly 1
    row per imp_edges row (LEFT JOINs to DISTINCT-ticker CTEs only, so no
    fanout and no survivorship drop): VERBATIM edge metadata
    (edge_id/src/dst/rel_type/directed/strength/confidence/role/what/
    source/discovered_at/valid_from/valid_to/ended/hypothesis/
    revenue_exposure/origin/seed_strength/imported_at/stats_json) plus
    purely descriptive temporal + completeness facts — age_days measured
    against a DATA-PINNED graph_date (MAX ISO valid_from, never
    date('now')), days_after_plan_asof, ended_duration_days (valid_to -
    valid_from when both ISO), is_iso_valid_from / is_iso_valid_to,
    has_* missingness booleans, and src/dst membership flags against the
    frozen plan's positions and candidates. imp_edges_decay_summary is
    1 row of structural counts/extremes (no AVG rollup across buckets);
    imp_edges_decay_census is a per-(rel_type, valid_from, confidence,
    strength) structural census. NO decayed_strength, effective_confidence,
    staleness_score, needs_revalidation verdict, severity, half-life
    policy, score, weight, stance or new relationship is invented — the
    §4 revalidation decision stays with Claude/the engine/its learner;
    edge confidence/strength/hypothesis remain upstream metadata, not
    validated evidence. Guardrails (agy Hydrogen design review, checked
    against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md, files win): NULLIF(TRIM())
    normalization with NULL (never 0.0 or '') for missing metadata,
    ISO-shape GLOB check before every julianday(), negative differences
    left visible (never clamped), every 1:N leg in its OWN CTE,
    COALESCE-to-0 on counts only, no CAST of text to REAL, DROP VIEW
    before CREATE. §7 metric 4's cost drag / turnover and metric 5's
    SOX beta / per-tier stress drawdown stay with the engine.
  * DB-DEPTH step 19: the DESCRIPTIVE input surface for §7 metric 2's
    "falsifiable-line Brier + hit rate by tier/source/lane — BY SOURCE",
    over ALL graded/ungraded imp_test_outcomes (not just the 680 step-9
    links). Three query-time views over imp_* objects ONLY, pinned to the
    single imp_plan_snapshot_current sha256/asof, with NO date('now'):
    imp_test_source_attribution is the DISTINCT (claim_key, source_domain)
    grain carrying VERBATIM outcome columns plus ISO/date/completeness
    facts; imp_calibration_by_source is one bucket per source domain
    (including a NULL unattributed bucket) with structural counts,
    hit_rate/miss_rate (NULLIF-guarded), and literal NULL brier/lane;
    imp_calibration_by_source_summary is 1 structural row exposing
    n_attribution_rows vs n_tests, domains, attributed/unattributed and
    multi-domain claims so attribution multiplicity is measurable. The
    join chain claim_key -> dedupe_key -> claim_id -> source_url uses a
    pure-SQL URL domain extraction matching `_source_domain()` (2,489
    domains, 0 mismatches); each 1:N leg is collapsed in its OWN DISTINCT
    CTE so duplicate URLs never inflate an outcome, and a LEFT JOIN keeps
    unattributed tests visible. NO stance, score, weight, verdict,
    severity, IC/beta/Sharpe/drawdown, correlation/p-value, revalidation
    policy or invented relationship — §4's strongest-opposing-claim, §5
    sizing/turnover and §7's Brier / net-of-costs grading stay with Claude
    / the engine / its learner. Guardrails (agy Hydrogen design second
    opinion, checked against §4/§5/§7/§8/§9 — files win): DROP VIEW
    before CREATE, COALESCE-to-0 on counts only, NULLIF on denominators,
    ISO GLOB before julianday(), negative differences left visible, no
    CAST of text to REAL.
  * DB-DEPTH step 20: the DESCRIPTIVE input surface for §4's "structured
    tests (variable/threshold/horizon/check-date/benchmark)" and §7 metric
    2's Brier-vs-base-rate INPUT over ALL 10,214 imp_claim_full Falsifiable
    bullets. Three query-time views over imp_* ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof, NO date('now'): imp_test_structure
    (1:1 with imp_claim_full; VERBATIM outcome columns + the verbatim
    falsifiable_fragment + 5 structural fields variable/threshold_raw/
    horizon_raw/check_date_raw/benchmark_raw parsed with SQLite-only
    deterministic string functions from a FIXED, ORDERED cue-token
    vocabulary, NULL on no match so an unstated benchmark is never
    backfilled), imp_test_structure_census (structural bucket counts by
    tier/kind/status + 5 has_* flags; no AVG rollup/verdict) and
    imp_test_structure_summary (1 row of grain conservation + distinct cue
    counts + literal NULL brier/base_rate/lane). NO stance, score, weight,
    verdict, severity, IC/beta/Sharpe/drawdown, correlation/p-value,
    Brier value, base-rate value, revalidation policy or invented
    relationship; §4's Brier scoring / 'strongest opposing claim', §5
    sizing/turnover and the 'expired-unresolved = miss' policy stay with
    Claude/the engine/its learner. Guardrails (agy Hydrogen design second
    opinion, checked against §4/§5/§7/§8/§9 — files win): DROP VIEW before
    CREATE, 1:1 grain with each join leg collapsed in its OWN CTE, zero
    recoding of outcome status, NULL (never ''/0.0) on missing cues,
    ISO GLOB before every julianday(), no CAST of text to REAL.
Usage:
  python import_current.py [--db PATH] [--notes DIR] [--current PATH]
Defaults: viewer/stocky.db, vault/companies, stock-bot/monthly_recommendations/current.json.

Caveat: build_viewer.py recreates stocky.db on each rebuild and then calls
this importer (best-effort, non-fatal; since 2026-12-13 06:25), so imp_* is
restored after a rebuild. Run this importer between rebuilds for DB depth /
independent queries, or into a scratch copy. The imp_ingestion_batches table
is the current-DB snapshot; viewer/ingestion_log.jsonl (next to the DB) is the
rebuild-surviving run history.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import datetime
from urllib.parse import urlparse

# Paths
BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
VAULT = r"C:/Users/David/Documents/Obsidian Vault/stock-network"
OUT = os.path.join(VAULT, "viewer")
CURRENT_JSON = os.path.join(BASE, "monthly_recommendations/current.json")
DB_PATH = os.path.join(OUT, "stocky.db")

DEFAULT_DB = DB_PATH
DEFAULT_NOTES = os.path.join(VAULT, "companies")
DEFAULT_CURRENT = CURRENT_JSON

# imp_ingestion_batches columns, in insert order (also used for the JSONL log).
BATCH_COLS = ("started_at", "finished_at", "db_path", "notes_files", "notes_bytes",
              "notes_agg_sha", "current_sha256", "current_month", "current_asof",
              "canonical_claims", "canonical_sections", "canonical_prices",
              "imp_claims", "imp_claims_current", "imp_test_outcomes",
              "imp_plan_positions", "runtime_s", "note")

SEC_RE = re.compile(r"^### New data collected — (\d{4}-\d{2}-\d{2})", re.M)
TIER_RE = re.compile(r"\[(CONFIRMED|REPORTED|UNCONFIRMED|RUMOR|UNRESOLVED)")
URL_RE = re.compile(r"https?://[^\s)]+")

def _tokens(x):
    return set(re.findall(r"[a-z0-9]+", (x or "").lower()))


def _subject(x):
    return tuple(re.findall(r"[a-z0-9]+", (x or "").lower())[:6])


def _dedupe_key(t, url, s):
    """Stable claim key: sha1(ticker|source_url|normalized-text-prefix160).
    Same URL + same text = duplicate (skipped)."""
    norm_text = re.sub(r"\s+", " ", s[:160].lower())
    return hashlib.sha1(f"{t}|{url}|{norm_text}".encode("utf-8")).hexdigest()


def _published_at(segment, section_date=None):
    """Publication date from the bullet's Source part; NULL if absent/invalid."""
    idx = segment.find("Source:")
    if idx < 0:
        return None
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", segment[idx:])
    if not m:
        return None
    try:
        datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if section_date and m.group(0) > section_date:
        return None  # event/contested date in Source text, not a publication date
    return m.group(0)


# --- DB-DEPTH step 3: Falsifiable-line parsing + grading from prices ---------
# Mirrors build_viewer.py's grading (C-20261208-15) so the standalone imp_*
# side can recompute it without the canonical rebuild: check_date = first ISO
# date in the segment >= section_date, else a month-day at the section year
# (rolled +1y if past); kind = price iff "close-to-close" appears; price tests
# grade only when a parseable ±X-Y% / X%-Y% band and a close on check_date
# exist, else pending (future/no date) or unresolvable (date reached, no band).
_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def _fals_seg(s):
    """Text after 'Falsifiable:' up to a following 'Sources:' marker."""
    m = re.search(r"Falsifiable(?:\s+line)?\s*[:\-]?\s*", s, re.I)
    if not m:
        return ""
    seg = s[m.end():]
    cut = re.search(r"\s+Sources?:\s", seg)
    if cut:
        seg = seg[:cut.start()]
    return re.sub(r"\s+", " ", seg).strip()


def _fals_check(seg, section_date):
    for mm in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", seg):
        try:
            datetime.date(int(mm.group(1)), int(mm.group(2)), int(mm.group(3)))
        except ValueError:
            continue
        if not section_date or mm.group(0) >= section_date:
            return mm.group(0)
    mm = re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", seg, re.I)
    if mm and section_date:
        mon = _MON.get(mm.group(1)[:3].lower())
        day = int(mm.group(2))
        yr = int(section_date[:4])
        try:
            d = datetime.date(yr, mon, day)
        except (ValueError, TypeError):
            return None
        if d.isoformat() < section_date:
            try:
                d = datetime.date(yr + 1, mon, day)
            except ValueError:
                return None
        return d.isoformat()
    return None


def _price_band(seg):
    m = re.search(r"±\s*(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\s*%", seg)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*[-–—]\s*(\d+(?:\.\d+)?)\s*%\s*band", seg, re.I)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def _past(date_str, today):
    """True if an ISO date string is strictly before `today`; False on a
    missing/invalid date (never raises inside the aggregation loop)."""
    try:
        return datetime.date.fromisoformat(date_str) < today
    except (TypeError, ValueError):
        return False


def _close_series(cur):
    """ticker -> [(date, close)] ordered by date, from the canonical prices table."""
    closes = {}
    for tk, dt, c in cur.execute("SELECT ticker, date, close FROM prices ORDER BY ticker, date"):
        closes.setdefault(tk, []).append((dt, c))
    return closes


def import_claim_full(cur, notes_dir, now):
    """Store the FULL (untruncated) text of bullets that carry a Falsifiable
    line, keyed by the same dedupe_key as imp_claims. Needed because
    imp_claims.text cuts at 600 chars and the Falsifiable segment often sits
    past that; grading must use the full bullet."""
    if not os.path.isdir(notes_dir):
        print(f"  claim_full: {notes_dir} not found, skipping")
        return 0
    inserted = 0
    for name in sorted(os.listdir(notes_dir)):
        if not name.endswith(".md"):
            continue
        t = name[:-3]
        path = os.path.join(notes_dir, name)
        try:
            txt = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        parts = SEC_RE.split(txt)
        sections = sorted((parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2))
        for date, body in sections:
            for line in body.splitlines():
                s = line.strip()
                if not s.startswith("-") or "Falsifiable" not in s:
                    continue
                m = TIER_RE.search(s)
                tier = m.group(1) if m else "UNTAGGED"
                um = URL_RE.search(s)
                url = um.group(0) if um else ""
                dkey = _dedupe_key(t, url, s)
                cur.execute(
                    "INSERT OR IGNORE INTO imp_claim_full "
                    "(claim_key, ticker, section_date, tier, full_text, imported_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (dkey, t, date, tier, s, now))
                if cur.rowcount:
                    inserted += 1
    return inserted


def evaluate_imp_tests(cur, now):
    """Grade every Falsifiable line with a check_date from `prices` into
    imp_test_outcomes (upsert by claim_key/check_date/kind: re-runs update in
    place, so a second run inserts nothing new). Non-price lines stay pending
    (never scored) and ungraded rows are explicit, never guessed."""
    closes = _close_series(cur)
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_test_outcomes (
        claim_key TEXT, ticker TEXT, section_date TEXT, tier TEXT, check_date TEXT,
        kind TEXT, status TEXT, observed TEXT, band_lo REAL, band_hi REAL,
        move_pct REAL, prices_to TEXT, evaluated_at TEXT,
        PRIMARY KEY (claim_key, check_date, kind))""")
    existing = {}
    for row in cur.execute("SELECT claim_key, check_date, kind, status, observed, band_lo, band_hi, move_pct, prices_to FROM imp_test_outcomes"):
        existing[(row[0], row[1], row[2])] = row[3:]
    stats = {"full": 0, "price": 0, "graded": 0, "pass": 0, "fail": 0,
             "unresolvable": 0, "pending": 0, "inserted": 0, "updated": 0, "skipped": 0}
    rows = cur.execute(
        "SELECT claim_key, ticker, section_date, tier, full_text FROM imp_claim_full"
    ).fetchall()
    # Fetch first: reusing the same cursor for the upsert below would reset
    # this SELECT mid-iteration (a live bug, seen as a handful of rows only).
    for claim_key, tk, sec, tier, full in rows:
        stats["full"] += 1
        seg = _fals_seg(full)
        chk = _fals_check(seg, sec) if seg else None
        kind = "price" if re.search(r"close-to-close", seg, re.I) else "non_price"
        if kind == "price":
            stats["price"] += 1
        status, obs, blo, bhi, move, pto = "pending", "", None, None, None, ""
        if kind == "price" and chk:
            series = closes.get(tk) or []
            latest_tk = series[-1][0] if series else ""
            if latest_tk and latest_tk >= chk:
                band = _price_band(seg)
                idxmap = {d: i for i, (d, c) in enumerate(series)}
                idx = idxmap.get(chk)
                if band and idx is not None and idx > 0 and series[idx - 1][1]:
                    mv = series[idx][1] / series[idx - 1][1] - 1.0
                    pct = abs(mv) * 100.0
                    status = "pass" if band[0] <= pct <= band[1] else "fail"
                    obs = f"close-to-close {chk} {mv * 100:.2f}% vs band {band[0]:g}-{band[1]:g}% (prices to {latest_tk})"
                    blo, bhi, move, pto = band[0], band[1], mv, latest_tk
                else:
                    status = "unresolvable"
                    obs = "price check_date reached but no parseable band and/or no close on check_date in prices"
            else:
                status = "pending"
                obs = "check_date in the future (prices to " + (latest_tk or "none") + ")"
        elif len(seg) < 10:
            status = "unresolvable"
            obs = "falsifiable segment empty/too short after parse"
        else:
            status = "pending"
            obs = "non-price or no check_date"
        key = (claim_key, chk or "", kind)
        row = (status, obs, blo, bhi, move, pto)
        prev = existing.get(key)
        if prev == row:
            stats["skipped"] += 1
            continue
        if kind == "price" and status in ("pass", "fail"):
            stats["graded"] += 1
        cur.execute(
            "INSERT INTO imp_test_outcomes "
            "(claim_key, ticker, section_date, tier, check_date, kind, status, observed, "
            "band_lo, band_hi, move_pct, prices_to, evaluated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(claim_key, check_date, kind) DO UPDATE SET "
            "ticker=excluded.ticker, section_date=excluded.section_date, "
            "tier=excluded.tier, status=excluded.status, observed=excluded.observed, "
            "band_lo=excluded.band_lo, band_hi=excluded.band_hi, "
            "move_pct=excluded.move_pct, prices_to=excluded.prices_to, "
            "evaluated_at=excluded.evaluated_at",
            (claim_key, tk, sec, tier, chk or "", kind, status, obs, blo, bhi, move, pto, now))
        stats["inserted" if prev is None else "updated"] += 1
        if status == "pass":
            stats["pass"] += 1
        elif status == "fail":
            stats["fail"] += 1
        elif status == "unresolvable":
            stats["unresolvable"] += 1
        else:
            stats["pending"] += 1
    return stats


def evaluate_imp_position_outcomes(cur, current_path, now):
    """Per-position mark-to-market from current.json entry price/date + latest
    close in `prices` (upsert by ticker; mirrors build_viewer's position_outcomes
    so the imp_* side answers 'what is the plan worth now' without a rebuild)."""
    if not os.path.exists(current_path):
        print(f"  position outcomes: {current_path} not found, skipping")
        return 0
    with open(current_path, encoding="utf-8") as f:
        data = json.load(f)
    closes = _close_series(cur)
    n = 0
    for p in data.get("positions") or []:
        t = p.get("ticker")
        if not t:
            continue
        entry_date = p.get("entry_date") or ""
        entry_price = p.get("entry_price")
        series = closes.get(t) or []
        # latest close on or after entry date, else the last available close
        later = [x for x in series if x[0] >= entry_date] if entry_date else []
        latest = later[-1] if later else (series[-1] if series else None)
        if latest is None or entry_price is None:
            continue
        ret = latest[1] / entry_price - 1.0
        w = p.get("actual_weight")
        if w is None:
            w = p.get("weight")
        w = w if w is not None else 0.0
        cur.execute(
            "INSERT INTO imp_plan_position_outcomes "
            "(ticker, entry_date, entry_price, latest_date, latest_close, "
            "return_since_entry, weight, contribution, imported_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(ticker) DO UPDATE SET "
            "entry_date=excluded.entry_date, entry_price=excluded.entry_price, "
            "latest_date=excluded.latest_date, latest_close=excluded.latest_close, "
            "return_since_entry=excluded.return_since_entry, weight=excluded.weight, "
            "contribution=excluded.contribution, imported_at=excluded.imported_at",
            (t, entry_date, entry_price, latest[0], latest[1], ret, w, ret * w, now))
        n += 1
    return n


def create_schema(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_meta (
        month TEXT, asof TEXT, created_at TEXT, capital REAL, cash REAL,
        invested REAL, simulated INTEGER, model_config_json TEXT, rationale TEXT,
        portfolio_summary_json TEXT, risk_flags_json TEXT, watchlist_json TEXT,
        imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_positions (
        ticker TEXT PRIMARY KEY, weight REAL, actual_weight REAL, dollars REAL,
        shares REAL, entry_price REAL, entry_date TEXT, composite REAL,
        conviction REAL, cluster INTEGER, in_llm_call INTEGER,
        reviewed_by_llm INTEGER, data_gaps_json TEXT, thesis TEXT, catalyst TEXT,
        risk TEXT, trade_json TEXT, forecast_1m_json TEXT, scores_json TEXT,
        position_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_candidates (
        ticker TEXT PRIMARY KEY, rank INTEGER, composite0 REAL, composite REAL,
        conviction REAL, cluster INTEGER, in_llm_call INTEGER, excluded INTEGER,
        selected INTEGER, scores_json TEXT, candidate_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_excluded (
        ticker TEXT PRIMARY KEY, conviction REAL, reason TEXT, excluded_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_hypotheses (
        ticker TEXT, idx INTEGER, text TEXT, check_text TEXT, test_json TEXT,
        PRIMARY KEY (ticker, idx))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_forecasts (
        ticker TEXT PRIMARY KEY, forecast_json TEXT, forecast_gap_raw REAL,
        forecast_1m_json TEXT, hold_band INTEGER, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_v6 (
        active INTEGER, forecast_month TEXT, n_forecasts INTEGER,
        tournament_weights_json TEXT, ripple_top_json TEXT, gap_mom_corr REAL,
        ripple_mom_corr REAL, hold_band_kept_json TEXT, diagnostics_json TEXT,
        note TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_selection (
        ticker TEXT PRIMARY KEY, cluster INTEGER, composite REAL, mean_corr REAL,
        adjusted REAL, hold_band INTEGER, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_llm_review (
        complete INTEGER, no_llm_run INTEGER, n_reviewed INTEGER,
        unreviewed_json TEXT, followup_json TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_ratings (
        ticker TEXT PRIMARY KEY, analyst_key TEXT, rec_mean REAL, target_mean REAL,
        upside_pct REAL, analyst_n INTEGER, llm_json TEXT, divergence INTEGER,
        divergence_text TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_top_buys (
        ticker TEXT PRIMARY KEY, composite REAL, reason TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_avoid (
        ticker TEXT PRIMARY KEY, composite REAL, reason TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_claims (
        claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT, section_date TEXT, published_at TEXT, tier TEXT,
        text TEXT, has_source INTEGER, source_url TEXT,
        dedupe_key TEXT UNIQUE, supersedes_claim_id INTEGER,
        superseded_by INTEGER, imported_at TEXT)""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_imp_claims_ticker ON imp_claims(ticker)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_imp_claims_dedupe ON imp_claims(dedupe_key)")
    # DB-DEPTH step 3 (nightly outcome/test evaluation from prices):
    #   imp_claim_full      full (untruncated) text for bullets carrying a
    #                      Falsifiable line, keyed by the same dedupe_key as
    #                      imp_claims (whose text cuts at 600 chars);
    #   imp_test_outcomes   per-test grading from `prices` (pass/fail/unresolvable
    #                      pending), recomputed on every importer run;
    #   imp_plan_position_outcomes  per-position mark-to-market from current.json
    #                      entry price/date + latest close.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_claim_full (
        claim_key TEXT PRIMARY KEY, ticker TEXT, section_date TEXT, tier TEXT,
        full_text TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_test_outcomes (
        claim_key TEXT, ticker TEXT, section_date TEXT, tier TEXT, check_date TEXT,
        kind TEXT, status TEXT, observed TEXT, band_lo REAL, band_hi REAL,
        move_pct REAL, prices_to TEXT, evaluated_at TEXT,
        PRIMARY KEY (claim_key, check_date, kind))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_position_outcomes (
        ticker TEXT PRIMARY KEY, entry_date TEXT, entry_price REAL, latest_date TEXT,
        latest_close REAL, return_since_entry REAL, weight REAL, contribution REAL,
        imported_at TEXT)""")
    # DB-DEPTH step 4: ingestion audit — one row per importer run with the
    # fingerprints/row counts that make every import reconcilable (§4
    # ingestion_batches: file hash, as-of, row counts). Never touches
    # build_viewer's canonical tables.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_ingestion_batches (
        run_id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT, finished_at TEXT, db_path TEXT,
        notes_files INTEGER, notes_bytes INTEGER, notes_agg_sha TEXT,
        current_sha256 TEXT, current_month TEXT, current_asof TEXT,
        canonical_claims INTEGER, canonical_sections INTEGER, canonical_prices INTEGER,
        imp_claims INTEGER, imp_claims_current INTEGER, imp_test_outcomes INTEGER,
        imp_plan_positions INTEGER, runtime_s REAL, note TEXT)""")
    # DB-DEPTH step 7: full graph edges (rich metadata) and the live plan's
    # decision ledger. Both are derived from live files, so the imp_* layer
    # can answer relationship and why-in/why-out questions without the notes
    # or the canonical tables. Upsert by edge_id / ticker; a second run with
    # unchanged inputs rewrites nothing.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_edges (
        edge_id TEXT PRIMARY KEY,
        src TEXT, dst TEXT, rel_type TEXT, directed INTEGER,
        strength TEXT, confidence TEXT, role TEXT, what TEXT, source TEXT,
        discovered_at TEXT, valid_from TEXT, valid_to TEXT, ended INTEGER,
        stats_json TEXT, hypothesis TEXT, revenue_exposure TEXT, origin TEXT,
        seed_strength TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_decisions (
        ticker TEXT PRIMARY KEY,
        rank INTEGER, decision TEXT, composite0 REAL, composite REAL,
        conviction REAL, cluster INTEGER, weight REAL, scores_json TEXT,
        thesis TEXT, catalyst TEXT, risk TEXT, reason TEXT,
        return_since_entry REAL, latest_date TEXT, is_position INTEGER,
        imported_at TEXT)""")
    # DB-DEPTH step 8: plan snapshot pinning (§4 plans: immutable, config
    # pinned by snapshot hash), the remaining live-plan blocks, and the
    # bitemporal source provenance per claim. See the module docstring.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_snapshots (
        sha256 TEXT PRIMARY KEY, month TEXT, asof TEXT, created_at TEXT,
        n_positions INTEGER, n_candidates INTEGER, n_excluded INTEGER,
        model_config_json TEXT, first_imported_at TEXT, last_imported_at TEXT,
        import_count INTEGER NOT NULL DEFAULT 1, note TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_extras (
        block TEXT PRIMARY KEY, n_rows INTEGER, json TEXT, imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_source_claims (
        claim_id INTEGER PRIMARY KEY, ticker TEXT, source_url TEXT,
        published_at TEXT, collected_at TEXT, lag_days INTEGER,
        imported_at TEXT)""")
    # DB-DEPTH step 13: the price-file leg of the §4 reconciliation. Read-only
    # derivation from canonical `prices`; never writes a canonical table.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_price_coverage (
        ticker TEXT PRIMARY KEY, first_date TEXT, last_date TEXT,
        n_closes INTEGER, last_close REAL, imported_at TEXT)""")
    # DB-DEPTH step 15: materialized OOS return series + per-ticker window,
    # derived READ-ONLY from canonical `prices` (see the module docstring).
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_oos_returns (
        ticker TEXT, date TEXT, prev_date TEXT, prev_close REAL, close REAL,
        ret_1d REAL, gap_days INTEGER, asof_price_date TEXT,
        plan_sha256 TEXT, imported_at TEXT,
        PRIMARY KEY (ticker, date))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_oos_window (
        ticker TEXT PRIMARY KEY, asof_price_date TEXT, asof_close REAL,
        last_price_date TEXT, last_close REAL, oos_return REAL,
        n_oos_bars INTEGER, plan_sha256 TEXT, imported_at TEXT)""")
    # DB-DEPTH step 25: materialized paper-book position grain. Parsed in
    # Python from imp_plan_books.payload_json (name='paper_books') so the
    # query-time views below stay imp_*-only (no json_each / json_extract in
    # a FROM/JOIN, the step-22 convention). VERBATIM book + position metadata,
    # pinned to the single frozen plan snapshot sha256, idempotent upsert with
    # stale pruning. No derived score/weight/verdict/relationship invented.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_paper_book_positions (
        plan_sha256 TEXT, book_name TEXT, book_desc TEXT, book_asof TEXT,
        entry_date TEXT, book_turnover REAL, conservative_pct REAL,
        flex_reason TEXT, dd_test TEXT, ticker TEXT, side INTEGER,
        sleeve TEXT, weight REAL, entry_price REAL, stop REAL,
        vol20_daily_pct REAL, traded REAL, imported_at TEXT,
        PRIMARY KEY (plan_sha256, book_name, ticker, side))""")
    # DB-DEPTH step 28: materialized daily CLOSE path inside the frozen OOS
    # window (date > asof_price_date) for the frozen positions only. Read from
    # canonical `prices` in Python (read-only), so the step-28 views stay
    # imp_*-only. One row per (plan sha, ticker, date); VERBATIM close.
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_position_close_path (
        plan_sha256 TEXT, ticker TEXT, date TEXT, close REAL,
        imported_at TEXT, PRIMARY KEY (plan_sha256, ticker, date))""")


def migrate_imp_schema(cur):
    """Add superseded_by (the 'next' back-pointer) and scores_json to existing
    imp_claims/imp_plan_positions. CREATE TABLE IF NOT EXISTS never alters an
    existing table, so a rebuild that wiped the DB (or an older importer run
    that left an old schema behind) needs these ALTERs, not a fresh create."""
    cols = [r[1] for r in cur.execute("PRAGMA table_info(imp_claims)")]
    if "superseded_by" not in cols:
        cur.execute("ALTER TABLE imp_claims ADD COLUMN superseded_by INTEGER")
    # Backfill from the parent pointer. Few links, so a Python loop avoids a
    # per-row correlated scan over the whole claims table.
    for child_id, parent_id in cur.execute(
            "SELECT claim_id, supersedes_claim_id FROM imp_claims "
            "WHERE supersedes_claim_id IS NOT NULL").fetchall():
        cur.execute(
            "UPDATE imp_claims SET superseded_by = ? "
            "WHERE claim_id = ? AND superseded_by IS NULL",
            (child_id, parent_id))
    cur.execute("CREATE INDEX IF NOT EXISTS idx_imp_claims_next ON imp_claims(superseded_by)")

    pcols = [r[1] for r in cur.execute("PRAGMA table_info(imp_plan_positions)")]
    if "scores_json" not in pcols:
        cur.execute("ALTER TABLE imp_plan_positions ADD COLUMN scores_json TEXT")


def extend_due_and_risks(cur, now):
    """DB-DEPTH step 3 extension: two derived surfaces the viewer/DB can
    answer without the notes or the plan file.
      imp_test_due        per falsifiable test: days to its check date and a
                          horizon bucket (overdue / due_7d / due_14d / future
                          / no_check_date / past_graded), plus
                          resolves_this_week for the 'Due this week' view.
      imp_plan_position_risks  per live plan position: latest close vs the
                          SELL STOP and review level from trade_json, and
                          whether either was touched between entry and the
                          latest close in `prices` (never guessed: NULL when
                          the input is missing).
    Both are rebuilt in place on every run (upserts by primary key); a second
    run reports zero changed rows."""
    today = datetime.date.today()
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_test_due (
        claim_key TEXT, ticker TEXT, section_date TEXT, tier TEXT, check_date TEXT,
        kind TEXT, status TEXT, days_to_check INTEGER, horizon TEXT,
        resolves_this_week INTEGER, evaluated_at TEXT,
        PRIMARY KEY (claim_key, check_date, kind))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_position_risks (
        ticker TEXT PRIMARY KEY, entry_date TEXT, entry_price REAL, latest_date TEXT,
        latest_close REAL, return_since_entry REAL, weight REAL, contribution REAL,
        stop_loss REAL, review_level REAL, take_profit REAL, sigma_month_pct REAL,
        distance_to_stop_pct REAL, distance_to_review_pct REAL,
        stop_touched_since_entry INTEGER, review_hit_since_entry INTEGER,
        imported_at TEXT)""")

    changed = 0
    for row in cur.execute(
            "SELECT claim_key, ticker, section_date, tier, check_date, kind, status FROM imp_test_outcomes"
    ).fetchall():
        ck, tk, sec, tier, chk, kind, status = row
        days = None
        horizon = "no_check_date"
        if chk:
            try:
                days = (datetime.date.fromisoformat(chk) - today).days
            except ValueError:
                days = None
            if days is not None:
                if days < 0:
                    horizon = "overdue" if status in ("pending", "unresolvable") else "past_graded"
                elif days <= 7:
                    horizon = "due_7d"
                elif days <= 14:
                    horizon = "due_14d"
                else:
                    horizon = "future"
        res = 1 if (days is not None and 0 <= days <= 7 and status == "pending") else 0
        vals = (ck, tk, sec, tier, chk or "", kind, status, days, horizon, res, now)
        cur.execute("SELECT status, days_to_check, horizon, resolves_this_week FROM imp_test_due "
                    "WHERE claim_key=? AND check_date IS ? AND kind=?",
                    (ck, chk or "", kind))
        prev = cur.fetchone()
        if prev != (status, days, horizon, res):
            cur.execute("INSERT INTO imp_test_due "
                        "(claim_key, ticker, section_date, tier, check_date, kind, status, "
                        "days_to_check, horizon, resolves_this_week, evaluated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(claim_key, check_date, kind) DO UPDATE SET "
                        "ticker=excluded.ticker, section_date=excluded.section_date, "
                        "tier=excluded.tier, status=excluded.status, days_to_check=excluded.days_to_check, "
                        "horizon=excluded.horizon, resolves_this_week=excluded.resolves_this_week, "
                        "evaluated_at=excluded.evaluated_at", vals)
            changed += 1

    closes = _close_series(cur)
    for tk, entry_date, entry_price, weight, trade_json in cur.execute(
            "SELECT ticker, entry_date, entry_price, weight, trade_json FROM imp_plan_positions"
    ).fetchall():
        trade = {}
        try:
            trade = json.loads(trade_json) if trade_json else {}
        except (TypeError, ValueError):
            trade = {}
        stop = trade.get("stop_loss")
        review = trade.get("review_level")
        series = closes.get(tk) or []
        later = [x for x in series if x[0] >= entry_date] if entry_date else []
        latest = later[-1] if later else (series[-1] if series else None)
        ret = None
        if latest and entry_price not in (None, 0):
            ret = latest[1] / entry_price - 1.0
        contribution = (ret * weight) if (ret is not None and weight is not None) else None
        dist_stop = dist_review = None
        stop_hit = review_hit = None
        if latest and stop not in (None, 0):
            dist_stop = (latest[1] - stop) / stop * 100.0
            window = [c for d, c in (later if entry_date else series)]
            if window:
                stop_hit = 1 if min(window) <= stop else 0
        if latest and review not in (None, 0):
            dist_review = (latest[1] - review) / review * 100.0
            window = [c for d, c in (later if entry_date else series)]
            if window:
                review_hit = 1 if max(window) >= review else 0
        vals = (tk, entry_date, entry_price, latest[0] if latest else None,
                latest[1] if latest else None, ret, weight, contribution,
                stop, review, trade.get("take_profit"), trade.get("sigma_month_pct"),
                dist_stop, dist_review, stop_hit, review_hit, now)
        cur.execute("SELECT entry_date, entry_price, latest_date, latest_close, return_since_entry, "
                    "weight, contribution, stop_loss, review_level, take_profit, sigma_month_pct, "
                    "distance_to_stop_pct, distance_to_review_pct, "
                    "stop_touched_since_entry, review_hit_since_entry "
                    "FROM imp_plan_position_risks WHERE ticker=?", (tk,))
        prev = cur.fetchone()
        if prev != (entry_date, entry_price, latest[0] if latest else None,
                    latest[1] if latest else None, ret, weight, contribution,
                    stop, review, trade.get("take_profit"), trade.get("sigma_month_pct"),
                    dist_stop, dist_review, stop_hit, review_hit):
            cur.execute("INSERT INTO imp_plan_position_risks "
                        "(ticker, entry_date, entry_price, latest_date, latest_close, "
                        "return_since_entry, weight, contribution, stop_loss, review_level, "
                        "take_profit, sigma_month_pct, distance_to_stop_pct, "
                        "distance_to_review_pct, stop_touched_since_entry, "
                        "review_hit_since_entry, imported_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(ticker) DO UPDATE SET "
                        "entry_date=excluded.entry_date, entry_price=excluded.entry_price, "
                        "latest_date=excluded.latest_date, latest_close=excluded.latest_close, "
                        "return_since_entry=excluded.return_since_entry, weight=excluded.weight, "
                        "contribution=excluded.contribution, stop_loss=excluded.stop_loss, "
                        "review_level=excluded.review_level, take_profit=excluded.take_profit, "
                        "sigma_month_pct=excluded.sigma_month_pct, "
                        "distance_to_stop_pct=excluded.distance_to_stop_pct, "
                        "distance_to_review_pct=excluded.distance_to_review_pct, "
                        "stop_touched_since_entry=excluded.stop_touched_since_entry, "
                        "review_hit_since_entry=excluded.review_hit_since_entry, "
                        "imported_at=excluded.imported_at", vals)
            changed += 1
    return changed


def evaluate_imp_calibration(cur, now):
    """DB-DEPTH step 5: the aggregate the §7 metrics need, computed from the
    per-test rows already graded by `evaluate_imp_tests` (never re-graded,
    never guessed): hit rate, miss rate and overdue-unresolved per tier, per
    test kind and per horizon bucket, plus a lane column.

    Hit rate = pass / (pass + fail). Miss rate = (fail + overdue-unresolved)
    / n_tests, where an unresolved test whose check date has passed counts as
    a miss per §4. Brier is recorded as NULL: claims carry a certainty tag
    (CONFIRMED/REPORTED/T3/T4), not a probability, so a Brier score would
    have to be invented. The lane bucket is present so the missing lane
    dimension is recorded in data rather than only in prose: every claim row
    has lane NULL (notes do not sign sections). The table is a snapshot
    rebuilt in place on every run (upsert by key), so a second run is a no-op.
    """
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_calibration_metrics (
        bucket_type TEXT, bucket TEXT, metric TEXT, value REAL, n INTEGER,
        note TEXT, evaluated_at TEXT,
        PRIMARY KEY (bucket_type, bucket, metric))""")
    cur.execute("DROP VIEW IF EXISTS imp_test_overdue")
    cur.execute("""CREATE VIEW imp_test_overdue AS
        SELECT o.claim_key, o.ticker, o.section_date, o.tier, o.check_date,
               o.kind, o.status, o.observed, o.move_pct, o.prices_to,
               CAST(julianday(date('now')) - julianday(o.check_date) AS INTEGER) AS days_overdue
        FROM imp_test_outcomes o
        WHERE o.status IN ('pending', 'unresolvable')
          AND o.check_date <> ''
          AND o.check_date < date('now')""")

    data = cur.execute(
        "SELECT o.tier, o.kind, o.status, o.check_date, d.horizon "
        "FROM imp_test_outcomes o "
        "LEFT JOIN imp_test_due d "
        "  ON d.claim_key = o.claim_key AND d.check_date = o.check_date "
        " AND d.kind = o.kind"
    ).fetchall()
    today = datetime.date.today()

    def agg(rows):
        n = len(rows)
        p = sum(1 for r in rows if r[2] == "pass")
        f = sum(1 for r in rows if r[2] == "fail")
        overdue = 0
        for r in rows:
            if r[2] not in ("pending", "unresolvable") or not r[3]:
                continue
            try:
                if datetime.date.fromisoformat(r[3]) < today:
                    overdue += 1
            except ValueError:
                continue
        miss = f + overdue
        graded = p + f
        return [
            ("n_tests", n, n, None),
            ("n_pass", p, n, None),
            ("n_fail", f, n, None),
            ("hit_rate", (p / graded) if graded else None, n, None),
            ("n_overdue_unresolved", overdue, n, None),
            ("n_miss_incl_overdue", miss, n, None),
            ("miss_rate", (miss / n) if n else None, n, None),
            ("brier", None, n, "NULL: claims carry no probability; tier is a certainty tag, not p(event)"),
        ]

    buckets = []
    buckets.append(("tier", "(all)", agg(data)))
    for key, label in ((0, "tier"), (1, "kind"), (4, "horizon")):
        groups = {}
        for r in data:
            k = r[key] if r[key] else ("(none)" if key == 4 else "other")
            groups.setdefault(k, []).append(r)
        for k, rows in groups.items():
            buckets.append((label, k, agg(rows)))
    # Lane: recorded as an explicit empty dimension (plan §7 asks by lane).
    buckets.append(("lane", "(none)", agg(data)))

    stats = {"buckets": len(buckets), "inserted": 0, "updated": 0, "skipped": 0,
             "pass": 0, "fail": 0, "overdue": 0}
    stats["pass"] = sum(1 for r in data if r[2] == "pass")
    stats["fail"] = sum(1 for r in data if r[2] == "fail")
    stats["overdue"] = sum(
        1 for r in data
        if r[2] in ("pending", "unresolvable") and r[3]
        and _past(r[3], today))
    for bt, bk, vals in buckets:
        for metric, value, nn, note in vals:
            key = (bt, bk, metric)
            cur.execute("SELECT value, n, note FROM imp_calibration_metrics "
                        "WHERE bucket_type=? AND bucket=? AND metric=?", key)
            prev = cur.fetchone()
            if prev == (value, nn, note):
                stats["skipped"] += 1
                continue
            cur.execute(
                "INSERT INTO imp_calibration_metrics "
                "(bucket_type, bucket, metric, value, n, note, evaluated_at) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(bucket_type, bucket, metric) DO UPDATE SET "
                "value=excluded.value, n=excluded.n, note=excluded.note, "
                "evaluated_at=excluded.evaluated_at",
                (bt, bk, metric, value, nn, note, now))
            stats["inserted" if prev is None else "updated"] += 1
    return stats


def create_imp_views(cur):
    cur.execute("DROP VIEW IF EXISTS imp_claims_current")
    cur.execute("DROP VIEW IF EXISTS imp_claims_superseded")
    cur.execute("DROP VIEW IF EXISTS imp_sources")
    cur.execute("""CREATE VIEW imp_claims_current AS
        SELECT * FROM imp_claims WHERE superseded_by IS NULL""")
    cur.execute("""CREATE VIEW imp_claims_superseded AS
        SELECT * FROM imp_claims WHERE superseded_by IS NOT NULL""")
    cur.execute("""CREATE VIEW imp_sources AS
        SELECT ticker, source_url, COUNT(*) AS claims,
               MIN(section_date) AS first_seen, MAX(section_date) AS last_seen,
               SUM(has_source) AS with_source
        FROM imp_claims WHERE source_url != ''
        GROUP BY ticker, source_url""")
    # DB-DEPTH step 8: query-time claim decay from the §4 half-life by tier.
    # The underlying claim is never mutated; this surface is recomputed on
    # every read and expires_at/days_left move with the clock.
    cur.execute("DROP VIEW IF EXISTS imp_claims_decay")
    cur.execute("""
        CREATE VIEW imp_claims_decay AS
        WITH base AS (
            SELECT claim_id, ticker, section_date, published_at, tier,
                   COALESCE(published_at, section_date) AS anchor,
                   CASE tier
                       WHEN 'RUMOR' THEN 7
                       WHEN 'UNCONFIRMED' THEN 30
                       WHEN 'UNRESOLVED' THEN 30
                       WHEN 'REPORTED' THEN 90
                       WHEN 'CONFIRMED' THEN 180
                       ELSE 30
                   END AS half_life_days
            FROM imp_claims)
        SELECT claim_id, ticker, section_date, published_at, tier, half_life_days,
               anchor,
               date(anchor, '+' || half_life_days || ' days') AS expires_at,
               CAST(julianday(date(anchor, '+' || half_life_days || ' days'))
                    - julianday(date('now')) AS INTEGER) AS days_left,
               CASE WHEN date(anchor, '+' || half_life_days || ' days') < date('now')
                    THEN 1 ELSE 0 END AS expired
        FROM base""")
    cur.execute("DROP VIEW IF EXISTS imp_plan_snapshot_current")
    cur.execute("""CREATE VIEW imp_plan_snapshot_current AS
        SELECT * FROM imp_plan_snapshots
        ORDER BY last_imported_at DESC, rowid DESC LIMIT 1""")


def import_plan(cur, current_path, now):
    if not os.path.exists(current_path):
        print(f"  plan: {current_path} not found, skipping")
        return 0
    with open(current_path, encoding="utf-8") as f:
        data = json.load(f)

    for t in ("imp_plan_meta", "imp_plan_positions", "imp_plan_candidates",
              "imp_plan_excluded", "imp_plan_hypotheses", "imp_plan_forecasts",
              "imp_plan_v6", "imp_plan_selection", "imp_plan_llm_review",
              "imp_plan_ratings", "imp_plan_top_buys", "imp_plan_avoid"):
        cur.execute(f"DELETE FROM {t}")  # our own tables only: full refresh is safe

    meta = (
        data.get("month"), data.get("asof"), data.get("created_at"),
        data.get("capital"), data.get("cash"), data.get("invested"),
        1 if data.get("simulated") else 0,
        json.dumps(data.get("model_config_snapshot"), default=str, ensure_ascii=False),
        data.get("rationale"),
        json.dumps(data.get("portfolio_summary"), default=str, ensure_ascii=False),
        json.dumps(data.get("risk_flags"), default=str, ensure_ascii=False),
        json.dumps(data.get("watchlist"), default=str, ensure_ascii=False),
        now,
    )
    cur.execute("INSERT INTO imp_plan_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", meta)

    n = 0
    for p in data.get("positions", []) or []:
        t = p.get("ticker")
        if not t:
            continue
        cur.execute("""INSERT OR REPLACE INTO imp_plan_positions
            (ticker, weight, actual_weight, dollars, shares, entry_price, entry_date,
             composite, conviction, cluster, in_llm_call, reviewed_by_llm,
             data_gaps_json, thesis, catalyst, risk, trade_json, forecast_1m_json, scores_json,
             position_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            t, p.get("weight"), p.get("actual_weight"), p.get("dollars"), p.get("shares"),
            p.get("entry_price"), p.get("entry_date"), p.get("composite"),
            p.get("conviction"), p.get("cluster"), 1 if p.get("in_llm_call") else 0,
            1 if p.get("reviewed_by_llm") else 0,
            json.dumps(p.get("data_gaps"), default=str, ensure_ascii=False),
            p.get("thesis"), p.get("catalyst"), p.get("risk"),
            json.dumps(p.get("trade"), default=str, ensure_ascii=False),
            json.dumps(p.get("forecast_1m"), default=str, ensure_ascii=False),
            json.dumps(p.get("scores", {}), default=str, ensure_ascii=False),
            json.dumps(p, default=str, ensure_ascii=False),
        ))
        n += 1
        # per-position falsifiable hypotheses (kept verbatim; viewer/DB query them)
        for i, h in enumerate(p.get("hypotheses") or []):
            if isinstance(h, dict):
                cur.execute("INSERT OR REPLACE INTO imp_plan_hypotheses VALUES (?,?,?,?,?)", (
                    t, i, h.get("text"), h.get("check_text"),
                    json.dumps(h, default=str, ensure_ascii=False)))
            elif isinstance(h, str):
                cur.execute("INSERT OR REPLACE INTO imp_plan_hypotheses VALUES (?,?,?,?,?)",
                            (t, i, h, None, h))

    for i, c in enumerate(data.get("candidates_considered") or []):
        t = c.get("ticker")
        if not t:
            continue
        cur.execute("""INSERT OR REPLACE INTO imp_plan_candidates
            (ticker, rank, composite0, composite, conviction, cluster, in_llm_call,
             excluded, selected, scores_json, candidate_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (
            t, i + 1, c.get("composite0"), c.get("composite"), c.get("conviction"),
            c.get("cluster"), 1 if c.get("in_llm_call") else 0,
            1 if c.get("excluded") else 0, 1 if c.get("selected") else 0,
            json.dumps(c.get("scores"), default=str, ensure_ascii=False),
            json.dumps(c, default=str, ensure_ascii=False),
        ))

    for e in data.get("excluded_by_conviction") or []:
        t = e.get("ticker")
        if not t:
            continue
        cur.execute("INSERT OR REPLACE INTO imp_plan_excluded "
                    "(ticker, conviction, reason, excluded_json) VALUES (?,?,?,?)",
                    (t, e.get("conviction"), e.get("reason"),
                     json.dumps(e, default=str, ensure_ascii=False)))

    # paper books + the long/short book, as JSON blobs (verbatim, no reinterpretation)
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_books (
        name TEXT PRIMARY KEY, asof TEXT, payload_json TEXT, imported_at TEXT)""")
    pb = data.get("paper_books")
    if pb:
        cur.execute("INSERT OR REPLACE INTO imp_plan_books VALUES (?,?,?,?)",
                    ("paper_books", pb.get("asof"),
                     json.dumps(pb, default=str, ensure_ascii=False), now))
    ls = data.get("long_short")
    if ls:
        cur.execute("INSERT OR REPLACE INTO imp_plan_books VALUES (?,?,?,?)",
                    ("long_short_130_30", ls.get("asof"),
                     json.dumps(ls, default=str, ensure_ascii=False), now))
    # v6 pilot block, per-position forecasts, selection trace, llm review,
    # analyst rating matrix and the top_buys/avoid lists (plan-level artifacts)
    n_forecasts = import_forecasts(cur, data.get("positions") or [], now)
    n_v6 = import_v6(cur, data, now)
    n_selection = import_selection(cur, data, now)
    n_llm = import_llm_review(cur, data, now)
    n_ratings = import_ratings(cur, data, now)
    n_buys, n_avoid = import_buys_avoid(cur, data, now)
    snap = import_plan_snapshots(cur, data, _file_sha256(current_path), now)
    ext = import_plan_extras(cur, data, now)
    import_plan._last_counts = {
        "forecasts": n_forecasts, "v6": n_v6, "selection": n_selection,
        "llm_review": n_llm, "ratings": n_ratings, "top_buys": n_buys,
        "avoid": n_avoid, "snapshot": snap, "extras": ext}
    return n


def import_forecasts(cur, positions, now):
    n = 0
    for p in positions:
        t = p.get("ticker")
        if not t:
            continue
        cur.execute("INSERT OR REPLACE INTO imp_plan_forecasts VALUES (?,?,?,?,?,?)", (
            t,
            json.dumps(p.get("forecasts"), default=str, ensure_ascii=False),
            p.get("forecast_gap_raw"),
            json.dumps(p.get("forecast_1m"), default=str, ensure_ascii=False),
            1 if p.get("hold_band") else 0,
            now))
        n += 1
    return n


def import_v6(cur, data, now):
    v = data.get("v6") or {}
    if not v:
        return 0
    cur.execute("INSERT OR REPLACE INTO imp_plan_v6 VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
        1 if v.get("active") else 0,
        v.get("forecast_month"),
        v.get("n_forecasts"),
        json.dumps(v.get("tournament_weights"), default=str, ensure_ascii=False),
        json.dumps(v.get("ripple_residual_top"), default=str, ensure_ascii=False),
        v.get("gap_mom_corr"),
        v.get("ripple_mom_corr"),
        json.dumps(v.get("hold_band_kept"), default=str, ensure_ascii=False),
        json.dumps(v.get("diagnostics"), default=str, ensure_ascii=False),
        v.get("note"),
        now))
    return 1


def import_selection(cur, data, now):
    n = 0
    for s in data.get("selection_trace") or []:
        t = s.get("ticker")
        if not t:
            continue
        cur.execute("INSERT OR REPLACE INTO imp_plan_selection VALUES (?,?,?,?,?,?,?)", (
            t, s.get("cluster"), s.get("composite"), s.get("mean_corr_to_picked"),
            s.get("adjusted"), 1 if s.get("hold_band") else 0, now))
        n += 1
    return n


def import_llm_review(cur, data, now):
    r = data.get("llm_review")
    if not r:
        return 0
    cur.execute("INSERT OR REPLACE INTO imp_plan_llm_review VALUES (?,?,?,?,?,?)", (
        1 if r.get("complete") else 0,
        1 if r.get("no_llm_run") else 0,
        r.get("n_reviewed"),
        json.dumps(r.get("unreviewed_selected"), default=str, ensure_ascii=False),
        json.dumps(r.get("followup"), default=str, ensure_ascii=False),
        now))
    return 1


def import_ratings(cur, data, now):
    n = 0
    for r in data.get("rating_matrix") or []:
        t = r.get("ticker")
        if not t:
            continue
        a = r.get("analyst") or {}
        cur.execute("INSERT OR REPLACE INTO imp_plan_ratings VALUES (?,?,?,?,?,?,?,?,?,?)", (
            t, a.get("key"), a.get("rec_mean"), a.get("target_mean"),
            a.get("upside_pct"), a.get("n"),
            json.dumps(r.get("llm"), default=str, ensure_ascii=False),
            1 if r.get("divergence") else 0, r.get("divergence_text"), now))
        n += 1
    return n


def import_buys_avoid(cur, data, now):
    counts = {"top_buys": 0, "avoid": 0}
    for bucket, table in (("top_buys", "imp_plan_top_buys"),
                         ("avoid", "imp_plan_avoid")):
        for r in data.get(bucket) or []:
            t = r.get("ticker")
            if not t:
                continue
            cur.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?)", (
                t, r.get("composite"), r.get("reason"), now))
            counts[bucket] += 1
    return counts["top_buys"], counts["avoid"]


def import_claims(cur, notes_dir, now):
    if not os.path.isdir(notes_dir):
        print(f"  claims: {notes_dir} not found, skipping")
        return 0, 0, 0

    # history keyed by (ticker, url) so supersession follows the same source
    hist = {}
    for cid, tk, url, tx in cur.execute(
            "SELECT claim_id, ticker, source_url, text FROM imp_claims "
            "WHERE source_url != '' ORDER BY claim_id"):
        hist.setdefault((tk, url), []).append((cid, _tokens(tx), _subject(tx)))
    for k in hist:
        hist[k] = hist[k][-20:]

    inserted = skipped = superseding = 0
    for name in sorted(os.listdir(notes_dir)):
        if not name.endswith(".md"):
            continue
        t = name[:-3]
        path = os.path.join(notes_dir, name)
        try:
            txt = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        parts = SEC_RE.split(txt)
        # [pre, date1, body1, date2, body2, ...] -> process in date order
        sections = sorted((parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2))
        for date, body in sections:
            for line in body.splitlines():
                s = line.strip()
                if not s.startswith("-"):
                    continue
                m = TIER_RE.search(s)
                tier = m.group(1) if m else "UNTAGGED"
                has_src = 1 if "Source:" in s else 0
                um = URL_RE.search(s)
                url = um.group(0) if um else ""
                norm_text = re.sub(r"\s+", " ", s[:160].lower())
                dkey = hashlib.sha1(f"{t}|{url}|{norm_text}".encode("utf-8")).hexdigest()
                sup = None
                if url:
                    tk = _tokens(s)
                    subj = _subject(s)
                    for pid, ptoks, psubj in reversed(hist.get((t, url), [])):
                        if psubj != subj:
                            continue
                        union = tk | ptoks
                        if union and len(tk & ptoks) / len(union) >= 0.8:
                            sup = pid
                            break
                cur.execute(
                    "INSERT OR IGNORE INTO imp_claims "
                    "(ticker, section_date, published_at, tier, text, has_source, "
                    " source_url, dedupe_key, supersedes_claim_id, superseded_by, imported_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (t, date, _published_at(s, date), tier, s[:600], has_src, url,
                     dkey, sup, None, now))
                if cur.rowcount:
                    inserted += 1
                    new_id = cur.lastrowid
                    if sup:
                        # 'next' back-pointer on the replaced claim: the head of
                        # the chain (current claim) is the one with superseded_by IS NULL.
                        cur.execute(
                            "UPDATE imp_claims SET superseded_by = ? "
                            "WHERE claim_id = ? AND superseded_by IS NULL",
                            (new_id, sup))
                        superseding += 1
                    if url:
                        h = hist.setdefault((t, url), [])
                        h.append((cur.lastrowid, _tokens(s), _subject(s)))
                        del h[:-20]
                else:
                    skipped += 1
    return inserted, skipped, superseding


def _notes_fingerprint(notes_dir):
    """Audit fingerprint of the notes corpus without re-reading content:
    .md count/size plus a sha256 over the sorted name:size list."""
    entries, total = [], 0
    for name in sorted(os.listdir(notes_dir)):
        if not name.endswith(".md"):
            continue
        p = os.path.join(notes_dir, name)
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        total += size
        entries.append(f"{name}:{size}")
    agg = hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest() if entries else ""
    return len(entries), total, agg


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def import_membership(cur, now):
    """DB-DEPTH step 6: temporal universe membership (§4 tickers target).

    Derives valid_from/valid_to from the two source-of-truth files:
      * raw_data/relationships_seed.json      — the 30 base tickers (core +
        supply_chain) with the seed date;
      * raw_data/universe_additions.json      — the 375 live additions plus
        every wave's `removed`/removed_reason.
    Live rows: valid_from = earliest wave date, or the seed date for base
    names, valid_to NULL. Retired rows: valid_to + reason, kept forever so
    the negative set survives rebuilds. The last wave event per ticker is
    authoritative: a name removed in any wave is retired even if it is still
    in the top-level tickers list (that list can be stale); a later wave
    that re-admits it wins.
    Idempotent: a row whose content is unchanged is not rewritten (so a
    second run reports 0 changed); rows that are neither live nor retired
    and still have valid_to NULL are stale and deleted, counted.
    """
    additions_path = os.path.join(BASE, "raw_data/universe_additions.json")
    seed_path = os.path.join(BASE, "raw_data/relationships_seed.json")
    if not (os.path.exists(additions_path) and os.path.exists(seed_path)):
        print("  membership: source files not found, skipping")
        return {"live": 0, "retired": 0, "seed": 0, "wave": 0,
                "unattributed": 0, "stale_deleted": 0, "total": 0}
    with open(additions_path, encoding="utf-8") as f:
        add = json.load(f)
    with open(seed_path, encoding="utf-8") as f:
        seed = json.load(f)

    live = set(add.get("tickers") or [])
    first_wave, wave_src = {}, {}
    removed = {}
    for w in add.get("waves") or []:
        d = w.get("date")
        src = w.get("source") or ""
        for t in w.get("tickers") or []:
            if t not in first_wave or (d and d < first_wave[t]):
                first_wave[t] = d
                wave_src[t] = src
        for t in w.get("removed") or []:
            # fall back to the wave source text when the wave carries no
            # per-ticker reason (e.g. QRVO: the source itself says why)
            reason = (w.get("removed_reason") or {}).get(t, "") or src
            removed[t] = (d, reason)
    base = set(seed.get("core_tickers") or []) | set(seed.get("supply_chain_tickers") or [])
    seed_date = seed.get("date")
    # A removal wave is authoritative unless a later wave re-admits the name:
    # the top-level tickers list can still hold names removed in the latest
    # wave, so derive live/retired from the last event per ticker, not from
    # the top-level list alone.
    last_event = {}
    for w in add.get("waves") or []:
        d = w.get("date")
        for t in w.get("tickers") or []:
            last_event[t] = (d, "add")
        for t in w.get("removed") or []:
            last_event[t] = (d, "remove")
    retired = {t for t, (d, k) in last_event.items() if k == "remove"}
    live_eff = (live | base) - retired

    cur.execute("""CREATE TABLE IF NOT EXISTS imp_membership (
        ticker TEXT PRIMARY KEY, valid_from TEXT, valid_to TEXT,
        membership TEXT, source_wave TEXT, removed_reason TEXT, imported_at TEXT)""")
    cur.execute("""CREATE VIEW IF NOT EXISTS imp_membership_current AS
        SELECT ticker, valid_from, membership, source_wave
        FROM imp_membership WHERE valid_to IS NULL""")

    rows, stats = [], {"live": 0, "retired": 0, "seed": 0, "wave": 0,
                      "unattributed": 0, "stale_deleted": 0, "total": 0, "changed": 0}
    for t in sorted(live_eff | retired):
        if t in live_eff:
            vf = first_wave.get(t) or (seed_date if t in base else None)
            membership = "wave" if t in first_wave else ("seed" if t in base else "unattributed")
            if membership == "unattributed":
                stats["unattributed"] += 1
            rows.append((t, vf, None, membership, wave_src.get(t), None, now))
            stats["live"] += 1
            if membership == "seed":
                stats["seed"] += 1
            else:
                stats["wave"] += 1
        else:
            vf = first_wave.get(t) or (seed_date if t in base else None)
            vt, reason = removed.get(t, (None, "absent from the live list; no retirement wave record"))
            rows.append((t, vf, vt, "retired", wave_src.get(t), reason, now))
            stats["retired"] += 1

    existing = {r[0]: r[1:] for r in cur.execute(
        "SELECT ticker, valid_from, valid_to, membership, source_wave, removed_reason "
        "FROM imp_membership")}
    for row in rows:
        t = row[0]
        old = existing.get(t)
        if old == row[1:6]:
            continue
        cur.execute("""INSERT INTO imp_membership
            (ticker, valid_from, valid_to, membership, source_wave, removed_reason, imported_at)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(ticker) DO UPDATE SET
              valid_from=excluded.valid_from, valid_to=excluded.valid_to,
              membership=excluded.membership, source_wave=excluded.source_wave,
              removed_reason=excluded.removed_reason, imported_at=excluded.imported_at""", row)
        stats["changed"] += 1
    # stale live rows (no longer live and not retired in the current waves)
    stale = [t for t, r in existing.items() if r[1] is None and t not in live_eff and t not in retired]
    for t in stale:
        cur.execute("DELETE FROM imp_membership WHERE ticker=? AND valid_to IS NULL", (t,))
        stats["stale_deleted"] += 1
    stats["total"] = len(rows)
    return stats


def _edge_key(e):
    """Stable edge key: sha1(from|to|type|directed). Direction is part of the
    key so a reversed edge is a new edge, not an overwrite."""
    return hashlib.sha1(
        f"{e.get('from', '')}|{e.get('to', '')}|{e.get('type', '')}|"
        f"{1 if e.get('directed') else 0}".encode("utf-8")
    ).hexdigest()


def import_edges(cur, graph_path, now):
    """DB-DEPTH step 7: full graph edges into imp_edges.

    Source: raw_data/graph.json (the pipeline's relationship graph). The
    canonical `edges` table keeps only src/dst/rel_type/strength; this keeps
    role/what/source/hypothesis/confidence/stats so the imp_* layer can say
    why two names are linked and how strong/certain the link is, with
    validity from discovered_at (or the graph date) and ended rows from
    graph.json's ended_edges kept with valid_to set.
    Idempotent: unchanged rows are not rewritten; rows absent from the graph
    are deleted only when the graph date is not older than the newest
    valid_from already stored (an older graph must not prune newer data).
    """
    empty = {"edges": 0, "ended": 0, "inserted": 0, "updated": 0,
             "skipped": 0, "stale_deleted": 0, "graph_date": ""}
    if not os.path.exists(graph_path):
        print(f"  edges: {graph_path} not found, skipping")
        return empty
    try:
        with open(graph_path, encoding="utf-8") as f:
            g = json.load(f)
    except (OSError, ValueError) as e:
        print(f"  edges: {graph_path} unreadable ({e}), skipping")
        return empty

    graph_date = g.get("date") or ""
    rows = {}
    for bucket, ended_flag in (("edges", 0), ("ended_edges", 1)):
        for e in g.get(bucket) or []:
            if not isinstance(e, dict):
                continue
            src, dst = e.get("from"), e.get("to")
            if not src or not dst:
                continue
            discovered = e.get("discovered_at") or graph_date
            stats = e.get("stats")
            k = _edge_key(e)
            rows[k] = (
                k, src, dst, e.get("type") or "",
                1 if e.get("directed") else 0,
                e.get("strength") or "", e.get("confidence") or "",
                e.get("role") or "", e.get("what") or "", e.get("source") or "",
                e.get("discovered_at") or "", discovered,
                discovered if ended_flag else None, ended_flag,
                json.dumps(stats, default=str, ensure_ascii=False) if stats is not None else "",
                e.get("hypothesis") or "", e.get("revenue_exposure") or "",
                e.get("origin") or "", e.get("seed_strength") or "", now,
            )

    existing = {r[0]: r[1:] for r in cur.execute(
        "SELECT edge_id, src, dst, rel_type, directed, strength, confidence, role, "
        "what, source, discovered_at, valid_from, valid_to, ended, stats_json, "
        "hypothesis, revenue_exposure, origin, seed_strength FROM imp_edges")}

    inserted = updated = skipped = 0
    for k, row in rows.items():
        old = existing.get(k)
        if old == row[1:-1]:
            skipped += 1
            continue
        cur.execute(
            """INSERT INTO imp_edges
               (edge_id, src, dst, rel_type, directed, strength, confidence, role,
                what, source, discovered_at, valid_from, valid_to, ended, stats_json,
                hypothesis, revenue_exposure, origin, seed_strength, imported_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(edge_id) DO UPDATE SET
                 src=excluded.src, dst=excluded.dst, rel_type=excluded.rel_type,
                 directed=excluded.directed, strength=excluded.strength,
                 confidence=excluded.confidence, role=excluded.role, what=excluded.what,
                 source=excluded.source, discovered_at=excluded.discovered_at,
                 valid_from=excluded.valid_from, valid_to=excluded.valid_to,
                 ended=excluded.ended, stats_json=excluded.stats_json,
                 hypothesis=excluded.hypothesis, revenue_exposure=excluded.revenue_exposure,
                 origin=excluded.origin, seed_strength=excluded.seed_strength,
                 imported_at=excluded.imported_at""", row)
        if old is None:
            inserted += 1
        else:
            updated += 1

    # Prune only when the graph is at least as new as the newest edge we hold.
    max_vf = cur.execute("SELECT MAX(valid_from) FROM imp_edges").fetchone()[0]
    stale_deleted = 0
    if (not max_vf or (graph_date and graph_date >= max_vf)):
        for k in existing:
            if k not in rows:
                cur.execute("DELETE FROM imp_edges WHERE edge_id=?", (k,))
                stale_deleted += 1

    return {"edges": len(rows),
            "ended": sum(1 for r in rows.values() if r[13] == 1),
            "inserted": inserted, "updated": updated, "skipped": skipped,
            "stale_deleted": stale_deleted, "graph_date": graph_date}


def import_plan_snapshots(cur, data, sha, now):
    """DB-DEPTH step 8: pin the live plan to a sha256 of current.json so each
    build is immutable and auditable (§4 plans: snapshot hash). One row per
    distinct plan file; re-importing the same file bumps import_count and
    last_imported_at but never rewrites an earlier snapshot."""
    if not sha:
        return {"inserted": 0, "updated": 0}
    prev = cur.execute("SELECT import_count FROM imp_plan_snapshots WHERE sha256=?",
                      (sha,)).fetchone()
    if prev is None:
        cur.execute("""INSERT INTO imp_plan_snapshots
            (sha256, month, asof, created_at, n_positions, n_candidates,
             n_excluded, model_config_json, first_imported_at, last_imported_at,
             import_count, note)
            VALUES (?,?,?,?,?,?,?,?,?,?,1,'current.json')""",
            (sha, data.get("month"), data.get("asof"), data.get("created_at"),
             len(data.get("positions") or []),
             len(data.get("candidates_considered") or []),
             len(data.get("excluded_by_conviction") or []),
             json.dumps(data.get("model_config_snapshot"), default=str, ensure_ascii=False),
             now, now))
        return {"inserted": 1, "updated": 0}
    cur.execute("""UPDATE imp_plan_snapshots
        SET last_imported_at=?, import_count=import_count+1
        WHERE sha256=?""", (now, sha))
    return {"inserted": 0, "updated": 1}


def import_plan_extras(cur, data, now):
    """DB-DEPTH step 8: the live-plan blocks the per-table imports do not
    cover — sizing/Black-Litterman outputs, benchmarks, tech100, the portfolio
    1-month forecast, the long/short book, trade rules, the selection trace,
    clusters and data_gaps — as one JSON row per block, so the DB alone can
    answer them. Full refresh per run: these are current-plan artifacts, not
    history (the snapshot table above preserves history)."""
    blocks = ("sizing", "benchmarks", "tech100", "forecast_1m_portfolio",
              "long_short", "trade_rules", "selection_trace", "clusters",
              "data_gaps")
    cur.execute("DELETE FROM imp_plan_extras")
    written, missing = 0, []
    for b in blocks:
        v = data.get(b)
        if v is None:
            missing.append(b)
            continue
        n = len(v) if isinstance(v, (list, dict)) else 1
        cur.execute("""INSERT INTO imp_plan_extras (block, n_rows, json, imported_at)
                       VALUES (?,?,?,?)""",
                    (b, n, json.dumps(v, default=str, ensure_ascii=False), now))
        written += 1
    return {"written": written, "missing": missing}


def import_source_claims(cur, now):
    """DB-DEPTH step 8: one row per claim carrying a source URL, with the
    bitemporal pair §4's sources table needs: published_at (when the source
    was published) vs collected_at (the note section date Stocky collected
    it) and the lag in days. Claims are immutable in this importer
    (dedupe_key UNIQUE), so rows are written ON CONFLICT DO NOTHING and a
    second run adds nothing; ids that lost their source URL are deleted and
    counted."""
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_source_claims (
        claim_id INTEGER PRIMARY KEY, ticker TEXT, source_url TEXT,
        published_at TEXT, collected_at TEXT, lag_days INTEGER,
        imported_at TEXT)""")
    rows = cur.execute(
        "SELECT claim_id, ticker, source_url, published_at, section_date "
        "FROM imp_claims WHERE source_url IS NOT NULL AND source_url != '' "
        "ORDER BY claim_id").fetchall()
    ins = skipped = 0
    for cid, tk, url, pub, sec in rows:
        lag = None
        if pub and sec:
            try:
                lag = (datetime.date.fromisoformat(sec)
                       - datetime.date.fromisoformat(pub)).days
            except ValueError:
                lag = None
        cur.execute(
            "INSERT INTO imp_source_claims "
            "(claim_id, ticker, source_url, published_at, collected_at, "
            " lag_days, imported_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(claim_id) DO NOTHING",
            (cid, tk, url, pub, sec, lag, now))
        if cur.rowcount:
            ins += 1
        else:
            skipped += 1
    stale = cur.execute(
        "DELETE FROM imp_source_claims WHERE claim_id NOT IN "
        "(SELECT claim_id FROM imp_claims "
        " WHERE source_url IS NOT NULL AND source_url != '')").rowcount
    return {"inserted": ins, "skipped": skipped, "stale_deleted": stale}


def import_decisions(cur, current_path, now):
    """DB-DEPTH step 7: decision ledger for the live plan into imp_decisions.

    One row per candidate_considered entry (42 in the current plan): IN for a
    selected position (with thesis/catalyst/risk/weight and the mark-to-market
    return from imp_plan_position_outcomes), OUT_EXCLUDED for
    excluded_by_conviction, otherwise OUT_NOT_SELECTED with the same reason
    build_viewer uses. Idempotent upsert by ticker; tickers no longer in the
    candidate list are deleted and counted.
    """
    empty = {"n": 0, "in": 0, "out_not_selected": 0, "out_excluded": 0,
             "inserted": 0, "updated": 0, "skipped": 0, "stale_deleted": 0}
    if not os.path.exists(current_path):
        print(f"  decisions: {current_path} not found, skipping")
        return empty
    try:
        with open(current_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"  decisions: {current_path} unreadable ({e}), skipping")
        return empty

    positions = {p.get("ticker"): p for p in (data.get("positions") or [])
                 if isinstance(p, dict) and p.get("ticker")}
    excluded = {e.get("ticker"): (e.get("reason") or "")
                for e in (data.get("excluded_by_conviction") or [])
                if isinstance(e, dict) and e.get("ticker")}
    outcomes = {r[0]: (r[1], r[2]) for r in cur.execute(
        "SELECT ticker, return_since_entry, latest_date FROM imp_plan_position_outcomes")}

    rows = {}
    for rank, c in enumerate(data.get("candidates_considered") or [], 1):
        if not isinstance(c, dict) or not c.get("ticker"):
            continue
        t = c["ticker"]
        p = positions.get(t) or {}
        if c.get("selected") and p:
            dec, reason = "IN", ""
        elif c.get("excluded") or t in excluded:
            dec, reason = "OUT_EXCLUDED", excluded.get(t) or "excluded_by_conviction"
        else:
            dec, reason = "OUT_NOT_SELECTED", "not in positions and not in excluded_by_conviction"
        scores = p.get("scores") if p.get("scores") is not None else (c.get("scores") or {})
        ret, latest = outcomes.get(t, (None, "")) if dec == "IN" else (None, "")
        rows[t] = (
            t, rank, dec, c.get("composite0"),
            p.get("composite") if p.get("composite") is not None else c.get("composite"),
            c.get("conviction"), c.get("cluster"),
            p.get("actual_weight") if p.get("actual_weight") is not None else p.get("weight"),
            json.dumps(scores, default=str, ensure_ascii=False),
            p.get("thesis") or "", p.get("catalyst") or "", p.get("risk") or "",
            reason, ret, latest or "", 1 if dec == "IN" else 0, now,
        )

    existing = {r[0]: r[1:] for r in cur.execute(
        "SELECT ticker, rank, decision, composite0, composite, conviction, cluster, "
        "weight, scores_json, thesis, catalyst, risk, reason, return_since_entry, "
        "latest_date, is_position FROM imp_decisions")}

    inserted = updated = skipped = 0
    for t, row in rows.items():
        old = existing.get(t)
        if old == row[1:-1]:
            skipped += 1
            continue
        cur.execute(
            """INSERT INTO imp_decisions
               (ticker, rank, decision, composite0, composite, conviction, cluster,
                weight, scores_json, thesis, catalyst, risk, reason,
                return_since_entry, latest_date, is_position, imported_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(ticker) DO UPDATE SET
                 rank=excluded.rank, decision=excluded.decision,
                 composite0=excluded.composite0, composite=excluded.composite,
                 conviction=excluded.conviction, cluster=excluded.cluster,
                 weight=excluded.weight, scores_json=excluded.scores_json,
                 thesis=excluded.thesis, catalyst=excluded.catalyst, risk=excluded.risk,
                 reason=excluded.reason, return_since_entry=excluded.return_since_entry,
                 latest_date=excluded.latest_date, is_position=excluded.is_position,
                 imported_at=excluded.imported_at""", row)
        if old is None:
            inserted += 1
        else:
            updated += 1

    stale_deleted = 0
    for t in existing:
        if t not in rows:
            cur.execute("DELETE FROM imp_decisions WHERE ticker=?", (t,))
            stale_deleted += 1

    return {"n": len(rows),
            "in": sum(1 for r in rows.values() if r[2] == "IN"),
            "out_not_selected": sum(1 for r in rows.values() if r[2] == "OUT_NOT_SELECTED"),
            "out_excluded": sum(1 for r in rows.values() if r[2] == "OUT_EXCLUDED"),
            "inserted": inserted, "updated": updated, "skipped": skipped,
            "stale_deleted": stale_deleted}


def _append_audit_log(db_path, row):
    """Rebuild-surviving run history: build_viewer.py recreates stocky.db on
    every rebuild, which would otherwise wipe imp_ingestion_batches and lose
    the audit trail. Append one JSON line per run next to the DB; failures are
    non-fatal (the DB row is already written by the caller)."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(db_path)),
                            "ingestion_log.jsonl")
        rec = dict(zip(BATCH_COLS, row))
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError as e:
        print(f"  audit log write failed (non-fatal): {e}")


def _log_ingestion(cur, db_path, started, notes_dir, current_path, cal=None, mem=None, extra=None):
    """Append one audit row: corpus/plan fingerprints, canonical row counts
    (untouched by the importer) and imp_* counts after the run."""
    n_files, n_bytes, agg = _notes_fingerprint(notes_dir)
    cursha = _file_sha256(current_path) if os.path.exists(current_path) else ""
    meta = cur.execute("SELECT month, asof FROM imp_plan_meta LIMIT 1").fetchone()

    def cnt(sql):
        try:
            return cur.execute(sql).fetchone()[0]
        except sqlite3.Error:
            return None

    finished = datetime.datetime.now()
    note = "ok"
    if cal:
        note = (f"ok; calibration buckets={cal['buckets']} pass={cal['pass']} "
                f"fail={cal['fail']} overdue_unresolved={cal['overdue']} "
                f"upsert inserted={cal['inserted']} updated={cal['updated']} "
                f"skipped={cal['skipped']}")
    if mem:
        note += (f"; membership live={mem['live']} retired={mem['retired']} "
                 f"seed={mem['seed']} wave={mem['wave']} "
                 f"unattributed={mem['unattributed']} stale_deleted={mem['stale_deleted']} "
                 f"changed={mem['changed']}")
    if extra:
        note += "; " + extra
    row = (
        started.isoformat(timespec="seconds"), finished.isoformat(timespec="seconds"),
        db_path, n_files, n_bytes, agg, cursha,
        meta[0] if meta else None, meta[1] if meta else None,
        cnt("SELECT COUNT(*) FROM claims"), cnt("SELECT COUNT(*) FROM sections"),
        cnt("SELECT COUNT(*) FROM prices"),
        cnt("SELECT COUNT(*) FROM imp_claims"),
        cnt("SELECT COUNT(*) FROM imp_claims WHERE superseded_by IS NULL"),
        cnt("SELECT COUNT(*) FROM imp_test_outcomes"),
        cnt("SELECT COUNT(*) FROM imp_plan_positions"),
        (finished - started).total_seconds(), note)
    cur.execute("""INSERT INTO imp_ingestion_batches
        (started_at, finished_at, db_path, notes_files, notes_bytes, notes_agg_sha,
         current_sha256, current_month, current_asof, canonical_claims, canonical_sections,
         canonical_prices, imp_claims, imp_claims_current, imp_test_outcomes,
         imp_plan_positions, runtime_s, note)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", row)
    _append_audit_log(db_path, row)
    return cur.lastrowid, row


def _source_domain(url):
    """Host of a source URL, lowercased and 'www.'-stripped, for the §5
    'two independent primary domains' T2 rule. Pure string parsing of the
    URL already stored on the claim; never fetched or inferred."""
    try:
        h = urlparse(url).netloc.lower()
    except (ValueError, TypeError):
        return ""
    if h.startswith("www."):
        h = h[4:]
    return h


def _days_between(a, b):
    try:
        return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days
    except (TypeError, ValueError):
        return None


def import_position_claim_links(cur, now):
    """DB-DEPTH step 9: the deterministic position<->claim candidate pool that
    feeds §4's `position_claims` target and makes §5's signal firewall queryable.

    For each of the 12 live plan positions, link every claim in imp_claims whose
    ticker matches, and classify it EXACTLY from data already in the imp_* layer
    and the documented engine rules — nothing is interpreted or invented:

      * firewall_class from the tier tag (T1 CONFIRMED, T2 REPORTED,
        T3 UNCONFIRMED, T4 RUMOR, UNRESOLVED, UNTAGGED);
      * is_current from superseded_by; expired/days_left/half_life_days from
        the query-time imp_claims_decay view;
      * source_domain parsed from the stored source_url;
      * has_falsifiable from imp_claim_full (same dedupe_key);
      * within_window = COALESCE(published_at, section_date) <= plan asof and
        within 21 days of it (C-20261208-2 / C-20261208-9: engine's
        stocky_claims filter, no look-ahead);
      * sizing_eligible = T1/T2 AND current AND not expired AND has_source
        AND within_window — the §5 firewall (T3/T4/UNRESOLVED never size a
        position; T2 needs two independent primary domains, checked in the
        coverage view).

    Deliberately NOT set: semantic SUPPORTS / OPPOSES / RISK stance or a
    'strongest opposing claim'. Those require interpreting claim text (a
    decision/analysis), cannot be derived deterministically from tags, and
    fabricating them would violate the grounded/read-only rule. This table
    supplies the auditable candidate pool; the opposing-claim choice stays
    with Claude/the engine. Idempotent upsert by (ticker, claim_id); a second
    run with unchanged claims rewrites nothing."""
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_position_claim_links (
        ticker TEXT, claim_id INTEGER, dedupe_key TEXT, section_date TEXT,
        published_at TEXT, tier TEXT, firewall_class TEXT, has_source INTEGER,
        source_url TEXT, source_domain TEXT, claim_text TEXT,
        is_current INTEGER, expired INTEGER, days_left INTEGER,
        half_life_days INTEGER, has_falsifiable INTEGER, within_window INTEGER,
        sizing_eligible INTEGER, imported_at TEXT,
        PRIMARY KEY (ticker, claim_id))""")

    positions = {r[0] for r in cur.execute("SELECT ticker FROM imp_plan_positions")}
    meta = cur.execute("SELECT asof FROM imp_plan_meta LIMIT 1").fetchone()
    asof = meta[0] if meta else None

    decay = {r[0]: r[1:] for r in cur.execute(
        "SELECT claim_id, expired, days_left, half_life_days FROM imp_claims_decay")}
    full = {r[0] for r in cur.execute("SELECT claim_key FROM imp_claim_full")}

    fw = {"CONFIRMED": "T1_PRIMARY", "REPORTED": "T2_REPORTED",
          "UNCONFIRMED": "T3_UNCONFIRMED", "RUMOR": "T4_RUMOR",
          "UNRESOLVED": "UNRESOLVED", "UNTAGGED": "UNTAGGED"}

    # Prior non-timestamp columns for change detection (idempotence).
    existing = {}
    for r in cur.execute(
            "SELECT ticker, claim_id, dedupe_key, section_date, published_at, tier, "
            "firewall_class, has_source, source_url, source_domain, claim_text, "
            "is_current, expired, days_left, half_life_days, has_falsifiable, "
            "within_window, sizing_eligible FROM imp_position_claim_links"):
        existing[(r[0], r[1])] = r[2:]

    stats = {"linked": 0, "inserted": 0, "updated": 0, "skipped": 0,
             "stale_deleted": 0, "eligible": 0, "positions": len(positions)}
    seen = set()
    rows = cur.execute(
        "SELECT claim_id, ticker, dedupe_key, section_date, published_at, tier, "
        "has_source, source_url, text, superseded_by FROM imp_claims").fetchall()
    for cid, tk, dkey, sec, pub, tier, has_src, url, text, sup in rows:
        if tk not in positions:
            continue
        seen.add((tk, cid))
        exp, days_left, hl = decay.get(cid, (None, None, None))
        fclass = fw.get(tier, "UNTAGGED")
        is_current = 1 if sup is None else 0
        expired = int(exp) if exp is not None else 0
        has_fals = 1 if dkey in full else 0
        eff = pub or sec
        within = 0
        if eff and asof:
            d = _days_between(eff, asof)
            within = 1 if (d is not None and 0 <= d <= 21) else 0
        eligible = 1 if (fclass in ("T1_PRIMARY", "T2_REPORTED") and is_current
                         and not expired and has_src and within) else 0
        vals = (dkey, sec, pub, tier, fclass, has_src, url or "",
                _source_domain(url or ""), text, is_current, expired,
                days_left, hl, has_fals, within, eligible)
        prev = existing.get((tk, cid))
        if prev == vals:
            stats["skipped"] += 1
        else:
            cur.execute(
                "INSERT INTO imp_position_claim_links "
                "(ticker, claim_id, dedupe_key, section_date, published_at, tier, "
                " firewall_class, has_source, source_url, source_domain, claim_text, "
                " is_current, expired, days_left, half_life_days, has_falsifiable, "
                " within_window, sizing_eligible, imported_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(ticker, claim_id) DO UPDATE SET "
                "dedupe_key=excluded.dedupe_key, section_date=excluded.section_date, "
                "published_at=excluded.published_at, tier=excluded.tier, "
                "firewall_class=excluded.firewall_class, has_source=excluded.has_source, "
                "source_url=excluded.source_url, source_domain=excluded.source_domain, "
                "claim_text=excluded.claim_text, is_current=excluded.is_current, "
                "expired=excluded.expired, days_left=excluded.days_left, "
                "half_life_days=excluded.half_life_days, "
                "has_falsifiable=excluded.has_falsifiable, "
                "within_window=excluded.within_window, "
                "sizing_eligible=excluded.sizing_eligible, imported_at=excluded.imported_at",
                (tk, cid) + vals + (now,))
            stats["inserted" if prev is None else "updated"] += 1
        stats["linked"] += 1
        stats["eligible"] += eligible
    for key in existing:
        if key not in seen:
            cur.execute("DELETE FROM imp_position_claim_links WHERE ticker=? AND claim_id=?", key)
            stats["stale_deleted"] += 1
    return stats


def create_position_claim_views(cur):
    """DB-DEPTH step 9: query-time firewall coverage per position. §5: T2
    requires two independent PRIMARY domains (distinct source hosts), T1 is a
    primary filing/release only; T3/T4/UNRESOLVED never size a position.
    The view aggregates the deterministic link table; it invents no stance."""
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_coverage")
    cur.execute("""CREATE VIEW imp_position_claim_coverage AS
        SELECT ticker,
               COUNT(*) AS n_claims,
               SUM(is_current) AS n_current,
               SUM(expired) AS n_expired,
               SUM(sizing_eligible) AS n_eligible,
               SUM(CASE WHEN firewall_class='T1_PRIMARY' AND sizing_eligible=1
                        THEN 1 ELSE 0 END) AS n_t1_eligible,
               SUM(CASE WHEN firewall_class='T2_REPORTED' AND sizing_eligible=1
                        THEN 1 ELSE 0 END) AS n_t2_eligible,
               COUNT(DISTINCT CASE WHEN sizing_eligible=1 AND source_domain<>''
                                   THEN source_domain END) AS n_domains_eligible,
               COUNT(DISTINCT CASE WHEN firewall_class='T2_REPORTED'
                                    AND sizing_eligible=1 AND source_domain<>''
                                   THEN source_domain END) AS n_t2_domains,
               SUM(has_falsifiable) AS n_falsifiable,
               SUM(within_window) AS n_within_window,
               CASE WHEN SUM(CASE WHEN firewall_class='T1_PRIMARY' AND sizing_eligible=1
                                  THEN 1 ELSE 0 END) >= 1
                         OR (SUM(CASE WHEN firewall_class='T2_REPORTED' AND sizing_eligible=1
                                      THEN 1 ELSE 0 END) >= 2
                             AND COUNT(DISTINCT CASE WHEN firewall_class='T2_REPORTED'
                                                AND sizing_eligible=1 AND source_domain<>''
                                               THEN source_domain END) >= 2)
                    THEN 1 ELSE 0 END AS firewall_ok,
               CASE WHEN COUNT(DISTINCT CASE WHEN firewall_class='T2_REPORTED'
                                        AND sizing_eligible=1 AND source_domain<>''
                                       THEN source_domain END) >= 2
                    THEN 1 ELSE 0 END AS t2_two_domains
        FROM imp_position_claim_links
        GROUP BY ticker""")
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_eligible")
    cur.execute("""CREATE VIEW imp_position_claim_eligible AS
        SELECT * FROM imp_position_claim_links WHERE sizing_eligible=1""")


def import_graph_adj(cur, now):
    """DB-DEPTH step 10: bidirectional adjacency from the step-7 imp_edges.

    One row per (edge_id, hop_dir): 'fwd' is src->dst as stored in graph.json,
    'rev' is the same edge for undirected ego traversal. Every row keeps the
    graph's own metadata (role, what, source, confidence, ended, valid_from,
    revenue_exposure and its falsifiable hypothesis) so a 2-hop neighbourhood
    can be explained and checked without re-reading the notes or the files.
    No relation is invented and no direction is inferred from rel_type: the
    stored `directed` flag is carried through unchanged.
    Idempotent upsert by (edge_id, hop_dir); stale rows are deleted."""
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_graph_adj (
        edge_id TEXT, hop_dir TEXT, u TEXT, v TEXT, rel_type TEXT,
        directed INTEGER, strength TEXT, confidence TEXT, ended INTEGER,
        valid_from TEXT, role TEXT, what TEXT, source TEXT,
        hypothesis TEXT, revenue_exposure TEXT, imported_at TEXT,
        PRIMARY KEY (edge_id, hop_dir))""")
    edges = cur.execute(
        "SELECT edge_id, src, dst, rel_type, directed, strength, confidence, "
        "ended, valid_from, role, what, source, hypothesis, revenue_exposure "
        "FROM imp_edges").fetchall()
    existing = {(r[0], r[1]): r[2:] for r in cur.execute(
        "SELECT edge_id, hop_dir, u, v, rel_type, directed, strength, "
        "confidence, ended, valid_from, role, what, source, hypothesis, "
        "revenue_exposure FROM imp_graph_adj")}
    stats = {"rows": 0, "inserted": 0, "updated": 0, "skipped": 0,
             "stale_deleted": 0}
    seen = set()
    for e in edges:
        eid, src, dst = e[0], e[1], e[2]
        if not src or not dst or src == dst:
            continue
        rest = e[3:]
        for hop_dir, u, v in (("fwd", src, dst), ("rev", dst, src)):
            key = (eid, hop_dir)
            seen.add(key)
            vals = (u, v) + rest
            prev = existing.get(key)
            if prev == vals:
                stats["skipped"] += 1
            else:
                cur.execute(
                    "INSERT INTO imp_graph_adj (edge_id, hop_dir, u, v, "
                    "rel_type, directed, strength, confidence, ended, "
                    "valid_from, role, what, source, hypothesis, "
                    "revenue_exposure, imported_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(edge_id, hop_dir) DO UPDATE SET "
                    "u=excluded.u, v=excluded.v, rel_type=excluded.rel_type, "
                    "directed=excluded.directed, strength=excluded.strength, "
                    "confidence=excluded.confidence, ended=excluded.ended, "
                    "valid_from=excluded.valid_from, role=excluded.role, "
                    "what=excluded.what, source=excluded.source, "
                    "hypothesis=excluded.hypothesis, "
                    "revenue_exposure=excluded.revenue_exposure, "
                    "imported_at=excluded.imported_at",
                    key + vals + (now,))
                stats["inserted" if prev is None else "updated"] += 1
            stats["rows"] += 1
    for key in existing:
        if key not in seen:
            cur.execute("DELETE FROM imp_graph_adj WHERE edge_id=? AND hop_dir=?", key)
            stats["stale_deleted"] += 1
    return stats


def import_ego_depth(cur, now):
    """DB-DEPTH step 10: ego graph of depth <=2 (§8 'Next'), materialized as
    distinct (root, depth, node) with deterministic path aggregate counts.

    Depth 1 = direct neighbours; depth 2 = neighbours of neighbours, excluding
    the root and the intermediate so no self/back edges appear. Counts are of
    distinct paths, intermediates, last-hop edges, ended edges, high-confidence
    edges, graph hypotheses and last-hop rel_types — all pure graph structure,
    no semantic stance, score or weight. Guardrails for consumers: these counts
    and `depth` reflect graph.json topology only (including multi-edge fanout),
    NOT economic exposure or conviction, and must never be used as ranking
    weights, risk scores or position-sizing inputs; `ended`, `confidence` and
    the graph's hypothesis are upstream metadata, not validated evidence.
    Recomputed from imp_graph_adj each run, so it cannot go stale; idempotent
    upsert by (root, depth, node). Determinism means faithful reproduction of
    graph.json at import time — not completeness or freshness of the graph."""
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_ego_depth (
        root TEXT, depth INTEGER, node TEXT, n_paths INTEGER, n_via INTEGER,
        n_edges INTEGER, n_ended INTEGER, n_high_conf INTEGER,
        n_hypotheses INTEGER, rel_types TEXT, imported_at TEXT,
        PRIMARY KEY (root, depth, node))""")
    adj = {}
    for u, v, eid, rel, conf, ended, hyp in cur.execute(
            "SELECT u, v, edge_id, rel_type, confidence, ended, hypothesis "
            "FROM imp_graph_adj"):
        adj.setdefault(u, []).append((v, eid, rel, conf, ended, hyp))
    agg = {}

    def add(root, depth, node, via, eid, rel, conf, ended, hyp):
        k = (root, depth, node)
        a = agg.get(k)
        if a is None:
            a = agg[k] = {"n_paths": 0, "via": set(), "edges": set(),
                          "ended": set(), "high": set(), "hyp": set(),
                          "rel": set()}
        a["n_paths"] += 1
        a["via"].add(via)
        a["edges"].add(eid)
        if ended:
            a["ended"].add(eid)
        if (conf or "").lower() == "high":
            a["high"].add(eid)
        if hyp:
            a["hyp"].add(hyp)
        if rel:
            a["rel"].add(rel)

    for u, nbrs in adj.items():
        for v, eid, rel, conf, ended, hyp in nbrs:
            add(u, 1, v, u, eid, rel, conf, ended, hyp)
            for w, eid2, rel2, conf2, ended2, hyp2 in adj.get(v, ()):
                if w == v or w == u:
                    continue
                add(u, 2, w, v, eid2, rel2, conf2, ended2, hyp2)

    existing = {(r[0], r[1], r[2]): r[3:] for r in cur.execute(
        "SELECT root, depth, node, n_paths, n_via, n_edges, n_ended, "
        "n_high_conf, n_hypotheses, rel_types FROM imp_ego_depth")}
    stats = {"rows": 0, "hop1": 0, "hop2": 0, "inserted": 0, "updated": 0,
             "skipped": 0, "stale_deleted": 0}
    seen = set()
    for (root, depth, node), a in agg.items():
        seen.add((root, depth, node))
        vals = (a["n_paths"], len(a["via"]), len(a["edges"]), len(a["ended"]),
                len(a["high"]), len(a["hyp"]), ",".join(sorted(a["rel"])))
        prev = existing.get((root, depth, node))
        if prev == vals:
            stats["skipped"] += 1
        else:
            cur.execute(
                "INSERT INTO imp_ego_depth (root, depth, node, n_paths, "
                "n_via, n_edges, n_ended, n_high_conf, n_hypotheses, "
                "rel_types, imported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(root, depth, node) DO UPDATE SET "
                "n_paths=excluded.n_paths, n_via=excluded.n_via, "
                "n_edges=excluded.n_edges, n_ended=excluded.n_ended, "
                "n_high_conf=excluded.n_high_conf, "
                "n_hypotheses=excluded.n_hypotheses, "
                "rel_types=excluded.rel_types, imported_at=excluded.imported_at",
                (root, depth, node) + vals + (now,))
            stats["inserted" if prev is None else "updated"] += 1
        stats["rows"] += 1
        stats["hop1" if depth == 1 else "hop2"] += 1
    for key in existing:
        if key not in seen:
            cur.execute("DELETE FROM imp_ego_depth WHERE root=? AND depth=? AND node=?", key)
            stats["stale_deleted"] += 1
    return stats


def create_ego_views(cur):
    """DB-DEPTH step 10: query-time surfaces over the materialized ego graph.
    Both views are strictly root-node filters over the 12 live positions (and
    per-root aggregates) — they carry no portfolio-impact, hedging, trade or
    action semantics, and are not pre-vetted signals. Consumers must keep
    `hop_dir`/`role` (see imp_graph_adj) rather than collapsing fwd/rev into
    undirected 'relatedness', since supplier vs customer asymmetry is in the
    edge metadata. DROP VIEW IF EXISTS before each CREATE — a second run
    otherwise fails and rolls back the transaction (SQLite has no CREATE OR
    REPLACE VIEW)."""
    cur.execute("DROP VIEW IF EXISTS imp_position_ego")
    cur.execute("""CREATE VIEW imp_position_ego AS
        SELECT e.root, e.depth, e.node, e.n_paths, e.n_via, e.n_edges,
               e.n_ended, e.n_high_conf, e.n_hypotheses, e.rel_types,
               p.weight, p.cluster, p.composite,
               CASE WHEN q.ticker IS NOT NULL THEN 1 ELSE 0 END AS node_is_position,
               CASE WHEN c.ticker IS NOT NULL THEN 1 ELSE 0 END AS node_is_candidate,
               c.selected AS node_selected
        FROM imp_ego_depth e
        JOIN imp_plan_positions p ON p.ticker = e.root
        LEFT JOIN imp_plan_positions q ON q.ticker = e.node
        LEFT JOIN imp_plan_candidates c ON c.ticker = e.node""")
    cur.execute("DROP VIEW IF EXISTS imp_ego_summary")
    cur.execute("""CREATE VIEW imp_ego_summary AS
        SELECT root,
               SUM(CASE WHEN depth=1 THEN 1 ELSE 0 END) AS n_hop1,
               SUM(CASE WHEN depth=2 THEN 1 ELSE 0 END) AS n_hop2,
               COUNT(*) AS n_neighbors, SUM(n_paths) AS n_paths,
               SUM(n_hypotheses) AS n_hypotheses,
               MAX(CASE WHEN depth=2 THEN 1 ELSE 0 END) AS has_depth2
        FROM imp_ego_depth GROUP BY root""")


# --- DB-DEPTH step 11: decision-readout surfaces (§9 item 4 / §8 "Next") ----
def import_score_waterfall(cur, now):
    """DB-DEPTH step 11: flatten the frozen snapshot's per-component scores
    verbatim into imp_score_waterfall (the "score waterfall" for per-ticker
    decision pages). Nothing is recomputed: scores_json is read from the
    step-2 imp_plan_positions / imp_plan_candidates tables, and each key
    becomes one row carrying raw value columns plus the structural
    rank/composite/conviction/weight chain from the same snapshot.

    value_kind keeps metadata from masquerading as a score: 'num' for
    int/float, 'bool' for True/False, 'str' for dates/strings, 'null' for
    None. value_num is NULL for every non-numeric kind (no COALESCE to 0,
    no CAST('text' AS REAL) silently producing 0.0). Non-numeric values
    live in value_text. Deliberately NOT derived: per-component weight or
    contribution back-solved from composite / composite0, driver/drag
    labels, or any stance. Those are engine decisions (§5).
    Idempotent upsert by (scope, ticker, component); keys dropped from a
    re-imported snapshot are pruned, and every row is pinned to the
    imp_plan_snapshot_current sha256 so a newer plan cannot be joined to
    older score components.
    """
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_score_waterfall (
        scope TEXT, ticker TEXT, component TEXT, value_kind TEXT,
        value_num REAL, value_text TEXT, rank INTEGER, composite REAL,
        conviction REAL, weight REAL, plan_sha256 TEXT, imported_at TEXT,
        PRIMARY KEY (scope, ticker, component))""")
    row = cur.execute("SELECT sha256 FROM imp_plan_snapshot_current LIMIT 1").fetchone()
    plan_sha = row[0] if row else None

    sources = [
        ("position", "SELECT ticker, NULL AS rank, composite, conviction, weight, "
                     "scores_json FROM imp_plan_positions"),
        ("candidate", "SELECT ticker, rank, composite, conviction, NULL AS weight, "
                      "scores_json FROM imp_plan_candidates"),
    ]
    stats = {"rows": 0, "inserted": 0, "updated": 0, "skipped": 0,
             "stale_deleted": 0, "numeric": 0, "components": set()}
    existing = {}
    for r in cur.execute(
            "SELECT scope, ticker, component, value_kind, value_num, value_text, "
            "rank, composite, conviction, weight, plan_sha256 FROM imp_score_waterfall"):
        existing[(r[0], r[1], r[2])] = r[3:]
    seen = set()
    for scope, q in sources:
        for tk, rank, composite, conviction, weight, sj in cur.execute(q).fetchall():
            try:
                scores = json.loads(sj) if sj else {}
            except (TypeError, ValueError):
                scores = {}
            if not isinstance(scores, dict):
                continue
            for comp in sorted(scores):
                v = scores[comp]
                if isinstance(v, bool):
                    kind, num, txt = "bool", None, ("1" if v else "0")
                elif isinstance(v, (int, float)):
                    kind, num, txt = "num", float(v), None
                    stats["numeric"] += 1
                elif v is None:
                    kind, num, txt = "null", None, None
                elif isinstance(v, str):
                    kind, num, txt = "str", None, v
                else:
                    kind, num, txt = "other", None, json.dumps(v, default=str, ensure_ascii=False)
                key = (scope, tk, comp)
                seen.add(key)
                stats["components"].add(comp)
                vals = (kind, num, txt, rank, composite, conviction, weight, plan_sha)
                prev = existing.get(key)
                if prev == vals:
                    stats["skipped"] += 1
                else:
                    cur.execute(
                        "INSERT INTO imp_score_waterfall "
                        "(scope, ticker, component, value_kind, value_num, value_text, "
                        " rank, composite, conviction, weight, plan_sha256, imported_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(scope, ticker, component) DO UPDATE SET "
                        "value_kind=excluded.value_kind, value_num=excluded.value_num, "
                        "value_text=excluded.value_text, rank=excluded.rank, "
                        "composite=excluded.composite, conviction=excluded.conviction, "
                        "weight=excluded.weight, plan_sha256=excluded.plan_sha256, "
                        "imported_at=excluded.imported_at",
                        key + vals + (now,))
                    stats["inserted" if prev is None else "updated"] += 1
                stats["rows"] += 1
    for key in existing:
        if key not in seen:
            cur.execute("DELETE FROM imp_score_waterfall "
                        "WHERE scope=? AND ticker=? AND component=?", key)
            stats["stale_deleted"] += 1
    stats["components"] = sorted(stats["components"])
    return stats


def create_decision_readout_views(cur):
    """DB-DEPTH step 11: three query-time surfaces for §9 item 4. They join
    only existing imp_* tables/views, take no stance and recompute no score.

      imp_decision_chain   per-position structured readout (rank -> composite
                           -> conviction -> weight) with the engine's own
                           decision/reason and the step-9 firewall coverage
                           counts. Counts are provenance/coverage only, never
                           labelled supporting/opposing/risk; §4's "strongest
                           opposing claim" stays with Claude/the engine.
      imp_due_this_week    UNION ALL (never UNION, which would dedupe distinct
                           events) of the clock-based "Due this week" items:
                           resolving tests, overdue tests, expiring claims,
                           earnings dates from the frozen snapshot, and
                           positions whose stop/review levels were touched.
                           days = days until due (negative = overdue). Only
                           factual source attributes are exposed; no
                           CRITICAL/AT_RISK/ACTION_REQUIRED verdicts and no
                           invented proximity threshold.
      imp_hit_rate_ledger  pivoted imp_calibration_metrics with sample sizes
                           next to every rate; no rollup row (AVG across
                           buckets would be Simpson's paradox), and brier
                           stays NULL as stored (claims carry no probability).
    """
    cur.execute("DROP VIEW IF EXISTS imp_decision_chain")
    cur.execute("""CREATE VIEW imp_decision_chain AS
        SELECT p.ticker, c.rank, d.decision, d.reason,
               c.composite0, p.composite, p.conviction, p.weight,
               s.sha256 AS plan_sha256,
               v.n_claims, v.n_current, v.n_expired, v.n_eligible,
               v.n_t1_eligible, v.n_t2_eligible, v.n_domains_eligible,
               v.n_t2_domains, v.n_falsifiable, v.n_within_window,
               v.firewall_ok, v.t2_two_domains,
               p.thesis, p.catalyst, p.risk
        FROM imp_plan_positions p
        LEFT JOIN imp_plan_candidates c ON c.ticker = p.ticker
        LEFT JOIN imp_decisions d ON d.ticker = p.ticker
        LEFT JOIN imp_position_claim_coverage v ON v.ticker = p.ticker
        CROSS JOIN imp_plan_snapshot_current s""")
    cur.execute("DROP VIEW IF EXISTS imp_due_this_week")
    cur.execute("""CREATE VIEW imp_due_this_week AS
        SELECT 'resolving_test' AS item_kind, 'imp_test_due' AS source_table,
               t.claim_key AS source_pk, t.ticker, t.check_date AS due_date,
               t.days_to_check AS days, t.tier, t.status,
               NULL AS value_num, NULL AS value_text,
               t.kind AS detail
        FROM imp_test_due t WHERE t.resolves_this_week = 1
        UNION ALL
        SELECT 'overdue_test', 'imp_test_overdue', o.claim_key, o.ticker,
               o.check_date, -o.days_overdue, o.tier, o.status,
               o.move_pct, o.observed, o.kind
        FROM imp_test_overdue o
        UNION ALL
        SELECT 'expiring_claim', 'imp_claims_decay', CAST(d.claim_id AS TEXT),
               d.ticker, d.expires_at, d.days_left, d.tier, NULL,
               NULL, d.published_at, 'half_life_days=' || d.half_life_days
        FROM imp_claims_decay d
        WHERE d.expired = 0 AND d.days_left BETWEEN 0 AND 7
          AND d.ticker IN (SELECT ticker FROM imp_plan_positions)
        UNION ALL
        SELECT 'earnings_date', 'imp_score_waterfall',
               w.ticker || ':' || w.component, w.ticker, w.value_text,
               CAST(julianday(date(w.value_text)) - julianday(date('now')) AS INTEGER),
               NULL, NULL, w.value_num, w.component, w.scope
        FROM imp_score_waterfall w
        WHERE w.component = 'earnings_date' AND w.value_kind = 'str'
          AND w.value_text GLOB '????-??-??'
          AND julianday(date(w.value_text)) - julianday(date('now')) BETWEEN 0 AND 7
        UNION ALL
        SELECT 'position_risk', 'imp_plan_position_risks', r.ticker, r.ticker,
               r.latest_date, NULL, NULL, NULL,
               r.distance_to_stop_pct, CAST(r.latest_close AS TEXT),
               'stop_touched=' || COALESCE(CAST(r.stop_touched_since_entry AS TEXT), 'NULL') ||
               ' review_hit=' || COALESCE(CAST(r.review_hit_since_entry AS TEXT), 'NULL')
        FROM imp_plan_position_risks r
        WHERE r.stop_touched_since_entry = 1 OR r.review_hit_since_entry = 1""")
    cur.execute("DROP VIEW IF EXISTS imp_hit_rate_ledger")
    cur.execute("""CREATE VIEW imp_hit_rate_ledger AS
        SELECT bucket_type, bucket, MAX(n) AS sample_n,
               MAX(CASE WHEN metric='n_tests' THEN value END) AS n_tests,
               MAX(CASE WHEN metric='n_pass' THEN value END) AS n_pass,
               MAX(CASE WHEN metric='n_fail' THEN value END) AS n_fail,
               MAX(CASE WHEN metric='hit_rate' THEN value END) AS hit_rate,
               MAX(CASE WHEN metric='n_overdue_unresolved' THEN value END) AS n_overdue_unresolved,
               MAX(CASE WHEN metric='n_miss_incl_overdue' THEN value END) AS n_miss_incl_overdue,
               MAX(CASE WHEN metric='miss_rate' THEN value END) AS miss_rate,
               MAX(CASE WHEN metric='brier' THEN value END) AS brier
        FROM imp_calibration_metrics
        GROUP BY bucket_type, bucket""")


# --- DB-DEPTH step 12: decision-page / calibration-dashboard readouts -------
def create_step12_views(cur):
    """DB-DEPTH step 12: two query-time surfaces over existing imp_* surfaces.

    imp_position_decision_page — one row per imp_plan_positions ticker (12).
    Every 1:N surface is collapsed in its own CTE BEFORE the join, so two
    one-to-many joins cannot multiply each other's counts (Cartesian fanout).
    Verbatim payloads (scores_json / trade_json / forecast_1m_json, decision
    reason/thesis/catalyst/risk, chain scores) are passed through unchanged;
    the waterfall components are a json_group_array of the step-11 VERBATIM
    components WITH their value_kind, never summed or normalized. All other
    additions are raw integer counts or dates. No stance, strength, severity,
    driver/drag label, ranking, weight or relationship is invented: topology
    and coverage counts are provenance, not conviction or sizing inputs, and
    §4's "strongest opposing claim" choice stays with Claude/the engine.

    imp_calibration_dashboard — exactly the 16 imp_hit_rate_ledger buckets,
    uncollapsed (no AVG rollup across buckets = no Simpson's paradox), with
    tier-scoped structural counts attached ONLY when bucket_type='tier' and
    bucket is a real tier. Other bucket types and the global '(all)' tier
    bucket keep NULL, never COALESCE-to-0. brier stays NULL as stored
    (claims carry no probability). Rates are never recomputed here.
    """
    cur.execute("DROP VIEW IF EXISTS imp_position_decision_page")
    cur.execute("""CREATE VIEW imp_position_decision_page AS
        WITH
        wf AS (
            SELECT ticker,
                   COUNT(*) AS n_waterfall_components,
                   SUM(CASE WHEN value_kind='num' THEN 1 ELSE 0 END) AS n_numeric_components,
                   json_group_array(json_object(
                       'component', component, 'value_kind', value_kind,
                       'value_num', value_num, 'value_text', value_text))
                       AS waterfall_components_json
            FROM imp_score_waterfall WHERE scope='position' GROUP BY ticker
        ),
        due AS (
            SELECT ticker,
                   COUNT(*) AS n_due_items,
                   MIN(due_date) AS earliest_due_date,
                   SUM(CASE WHEN days < 0 THEN 1 ELSE 0 END) AS n_overdue_items,
                   COUNT(DISTINCT item_kind) AS n_due_kinds
            FROM imp_due_this_week GROUP BY ticker
        ),
        ov AS (
            SELECT ticker, COUNT(*) AS n_overdue_tests
            FROM imp_test_overdue GROUP BY ticker
        ),
        ego AS (
            SELECT root AS ticker,
                   COUNT(*) AS n_ego_nodes,
                   SUM(CASE WHEN depth=1 THEN 1 ELSE 0 END) AS n_ego_hop1,
                   SUM(CASE WHEN depth=2 THEN 1 ELSE 0 END) AS n_ego_hop2,
                   SUM(CASE WHEN node_is_position=1 THEN 1 ELSE 0 END) AS n_ego_positions,
                   SUM(CASE WHEN node_is_candidate=1 THEN 1 ELSE 0 END) AS n_ego_candidates
            FROM imp_position_ego GROUP BY root
        ),
        decay AS (
            SELECT ticker,
                   COUNT(*) AS n_claims_decay,
                   SUM(CASE WHEN expired=1 THEN 1 ELSE 0 END) AS n_claims_expired,
                   SUM(CASE WHEN expired=0 AND days_left BETWEEN 0 AND 7
                            THEN 1 ELSE 0 END) AS n_claims_expiring_week
            FROM imp_claims_decay GROUP BY ticker
        )
        SELECT dc.ticker, dc.plan_sha256, dc.rank, dc.decision, dc.reason,
               dc.composite0, dc.composite, dc.conviction, dc.weight,
               dc.thesis, dc.catalyst, dc.risk,
               dc.n_claims, dc.n_current, dc.n_expired, dc.n_eligible,
               dc.n_t1_eligible, dc.n_t2_eligible, dc.n_domains_eligible,
               dc.n_t2_domains, dc.n_falsifiable, dc.n_within_window,
               dc.firewall_ok, dc.t2_two_domains,
               p.entry_price, p.entry_date, p.trade_json, p.forecast_1m_json,
               p.scores_json,
               wf.n_waterfall_components, wf.n_numeric_components,
               wf.waterfall_components_json,
               due.n_due_items, due.earliest_due_date, due.n_overdue_items,
               due.n_due_kinds,
               ov.n_overdue_tests,
               ego.n_ego_nodes, ego.n_ego_hop1, ego.n_ego_hop2,
               ego.n_ego_positions, ego.n_ego_candidates,
               decay.n_claims_decay, decay.n_claims_expired,
               decay.n_claims_expiring_week,
               o.latest_date, o.latest_close, o.return_since_entry,
               o.contribution,
               r.distance_to_stop_pct, r.stop_touched_since_entry,
               r.review_hit_since_entry
        FROM imp_decision_chain dc
        JOIN imp_plan_positions p ON p.ticker = dc.ticker
        LEFT JOIN imp_plan_position_outcomes o ON o.ticker = dc.ticker
        LEFT JOIN imp_plan_position_risks r ON r.ticker = dc.ticker
        LEFT JOIN wf ON wf.ticker = dc.ticker
        LEFT JOIN due ON due.ticker = dc.ticker
        LEFT JOIN ov ON ov.ticker = dc.ticker
        LEFT JOIN ego ON ego.ticker = dc.ticker
        LEFT JOIN decay ON decay.ticker = dc.ticker""")
    cur.execute("DROP VIEW IF EXISTS imp_calibration_dashboard")
    cur.execute("""CREATE VIEW imp_calibration_dashboard AS
        WITH
        due AS (
            SELECT tier, COUNT(*) AS n_resolving_week
            FROM imp_test_due WHERE resolves_this_week=1 GROUP BY tier
        ),
        ov AS (
            SELECT tier, COUNT(*) AS n_overdue_tests
            FROM imp_test_overdue GROUP BY tier
        ),
        decay AS (
            SELECT tier, COUNT(*) AS n_claims_tracked,
                   SUM(CASE WHEN expired=1 THEN 1 ELSE 0 END) AS n_claims_expired
            FROM imp_claims_decay GROUP BY tier
        )
        SELECT l.bucket_type, l.bucket, l.sample_n, l.n_tests, l.n_pass,
               l.n_fail, l.hit_rate, l.n_overdue_unresolved,
               l.n_miss_incl_overdue, l.miss_rate, l.brier,
               CASE WHEN l.bucket_type='tier' THEN d.n_resolving_week END
                   AS n_resolving_week,
               CASE WHEN l.bucket_type='tier' THEN ov.n_overdue_tests END
                   AS n_overdue_tests,
               CASE WHEN l.bucket_type='tier' THEN decay.n_claims_tracked END
                   AS n_claims_tracked,
               CASE WHEN l.bucket_type='tier' THEN decay.n_claims_expired END
                   AS n_claims_expired
        FROM imp_hit_rate_ledger l
        LEFT JOIN due d ON l.bucket_type='tier' AND l.bucket <> '(all)'
                       AND d.tier = l.bucket
        LEFT JOIN ov ON l.bucket_type='tier' AND l.bucket <> '(all)'
                       AND ov.tier = l.bucket
        LEFT JOIN decay ON l.bucket_type='tier' AND l.bucket <> '(all)'
                       AND decay.tier = l.bucket""")


# --- DB-DEPTH step 13: universe <-> notes <-> files reconciliation ---------
def import_price_coverage(cur, now):
    """DB-DEPTH step 13: the price-file leg of §4's 'Reconciles universe vs
    notes vs files' target, derived READ-ONLY from build_viewer's canonical
    `prices` (daily closes; the only price fact §4 keeps in the DB).

    Structural counts/dates only: first/last close date, number of closes and
    the last close. No stance, score, weight, verdict or relationship is
    invented and no canonical row is written. Idempotent upsert by ticker:
    unchanged rows are not rewritten, stale rows (tickers no longer in
    prices) are deleted. A ROW_NUMBER window (not a bare MAX(date) with
    SQLite's indeterminate bare columns) picks last_close deterministically.
    """
    rows = cur.execute("""
        WITH agg AS (
            SELECT ticker, MIN(date) AS first_date, MAX(date) AS last_date,
                   COUNT(close) AS n_closes
            FROM prices WHERE close IS NOT NULL GROUP BY ticker
        ),
        ranked AS (
            SELECT ticker, date, close,
                   ROW_NUMBER() OVER (PARTITION BY ticker
                                     ORDER BY date DESC, rowid DESC) AS rn
            FROM prices WHERE close IS NOT NULL
        ),
        last AS (
            SELECT ticker, date AS last_close_date, close AS last_close
            FROM ranked WHERE rn = 1
        )
        SELECT a.ticker, a.first_date, a.last_date, a.n_closes,
               l.last_close_date, l.last_close
        FROM agg a LEFT JOIN last l ON l.ticker = a.ticker
    """).fetchall()
    existing = {r[0]: tuple(r[1:]) for r in cur.execute(
        "SELECT ticker, first_date, last_date, n_closes, last_close "
        "FROM imp_price_coverage")}
    inserted = updated = skipped = 0
    seen = set()
    for t, first_date, last_date, n_closes, lcd, last_close in rows:
        seen.add(t)
        vals = (first_date, lcd or last_date, n_closes, last_close)
        old = existing.get(t)
        if old is None:
            cur.execute("INSERT INTO imp_price_coverage "
                        "(ticker, first_date, last_date, n_closes, last_close, imported_at) "
                        "VALUES (?,?,?,?,?,?)", (t,) + vals + (now,))
            inserted += 1
        elif old != vals:
            cur.execute("UPDATE imp_price_coverage SET first_date=?, last_date=?, "
                        "n_closes=?, last_close=?, imported_at=? WHERE ticker=?",
                        vals + (now, t))
            updated += 1
        else:
            skipped += 1
    stale = sorted(set(existing) - seen)
    for t in stale:
        cur.execute("DELETE FROM imp_price_coverage WHERE ticker=?", (t,))
    return {"rows": len(rows), "inserted": inserted, "updated": updated,
            "skipped": skipped, "stale_deleted": len(stale)}


def create_step13_views(cur):
    """DB-DEPTH step 13: the query-time reconciliation of §4's
    ingestion_batches target ('Reconciles universe vs notes vs files').

    imp_coverage_reconciliation — exactly one row per live universe name
    (imp_membership_current, 405), with per-ticker counts/dates from the
    notes/claims, source, graph, decision, position and price legs. EVERY
    1:N surface is pre-aggregated in its OWN CTE before the LEFT JOINs, so
    two one-to-many joins cannot inflate each other's counts (Cartesian
    fanout); even 1:1 surfaces are grouped by ticker as a guard. Counts are
    COALESCE'd to 0 (missing coverage is a gap, not a deleted universe row),
    dates stay NULL when there is no data. has_zero_claims is named strictly
    after what it measures — parsed dated-section bullets — so it is NOT a
    verdict about a blank/missing note file. plan_weight is the VERBATIM
    frozen plan weight, never recomputed. No stance, score, severity,
    driver/drag label or relationship is invented; §4's 'strongest opposing
    claim' and §5 sizing stay with Claude/the engine.

    imp_coverage_orphans — the reverse direction that a 405-row view cannot
    show: imp_* rows whose ticker is NOT in imp_membership_current (e.g.
    price history kept for retired names), one row per surface/ticker with
    the raw row count. Reconciliation blind spot closed without breaking
    the live-universe grain of the first view. UNION ALL, not UNION.

    Both views are dropped before creation (CREATE VIEW fails on a second
    run and would roll back the whole transaction).
    """
    cur.execute("DROP VIEW IF EXISTS imp_coverage_reconciliation")
    cur.execute("""CREATE VIEW imp_coverage_reconciliation AS
        WITH
        cl AS (
            SELECT ticker, COUNT(*) AS n_claims,
                   COUNT(DISTINCT section_date) AS n_sections,
                   MAX(section_date) AS last_section_date,
                   SUM(CASE WHEN tier <> 'UNTAGGED' THEN 1 ELSE 0 END) AS n_tagged_claims,
                   SUM(CASE WHEN has_source = 1 THEN 1 ELSE 0 END) AS n_claims_with_source,
                   MAX(published_at) AS last_published_at
            FROM imp_claims GROUP BY ticker
        ),
        cc AS (
            SELECT ticker, COUNT(*) AS n_claims_current
            FROM imp_claims_current GROUP BY ticker
        ),
        sc AS (
            SELECT ticker, COUNT(*) AS n_source_claims,
                   COUNT(DISTINCT source_url) AS n_source_urls
            FROM imp_source_claims GROUP BY ticker
        ),
        eg AS (
            SELECT root AS ticker, COUNT(*) AS n_ego_nodes,
                   SUM(CASE WHEN depth = 1 THEN 1 ELSE 0 END) AS n_ego_hop1,
                   SUM(CASE WHEN depth = 2 THEN 1 ELSE 0 END) AS n_ego_hop2
            FROM imp_ego_depth GROUP BY root
        ),
        ga AS (
            SELECT u AS ticker, COUNT(*) AS n_adj_rows,
                   COUNT(DISTINCT edge_id) AS n_adj_edges
            FROM imp_graph_adj GROUP BY u
        ),
        de AS (
            SELECT ticker, MAX(decision) AS decision,
                   MAX(rank) AS decision_rank, MAX(is_position) AS is_position
            FROM imp_decisions GROUP BY ticker
        ),
        pp AS (
            SELECT ticker, MAX(weight) AS plan_weight
            FROM imp_plan_positions GROUP BY ticker
        ),
        pc AS (
            SELECT ticker, MAX(first_date) AS price_first_date,
                   MAX(last_date) AS price_last_date,
                   MAX(n_closes) AS n_price_closes,
                   MAX(last_close) AS last_close
            FROM imp_price_coverage GROUP BY ticker
        ),
        pcl AS (
            SELECT ticker, COUNT(*) AS n_position_claim_links,
                   SUM(CASE WHEN sizing_eligible = 1 THEN 1 ELSE 0 END)
                       AS n_sizing_eligible
            FROM imp_position_claim_links GROUP BY ticker
        ),
        tst AS (
            SELECT ticker, COUNT(*) AS n_tests,
                   SUM(CASE WHEN status IN ('pass','fail') THEN 1 ELSE 0 END)
                       AS n_tests_graded
            FROM imp_test_outcomes GROUP BY ticker
        )
        SELECT m.ticker, m.valid_from, m.membership, m.source_wave,
               COALESCE(cl.n_claims, 0) AS n_claims,
               COALESCE(cl.n_sections, 0) AS n_sections,
               cl.last_section_date,
               COALESCE(cl.n_tagged_claims, 0) AS n_tagged_claims,
               COALESCE(cl.n_claims_with_source, 0) AS n_claims_with_source,
               cl.last_published_at,
               COALESCE(cc.n_claims_current, 0) AS n_claims_current,
               COALESCE(sc.n_source_claims, 0) AS n_source_claims,
               COALESCE(sc.n_source_urls, 0) AS n_source_urls,
               COALESCE(eg.n_ego_nodes, 0) AS n_ego_nodes,
               COALESCE(eg.n_ego_hop1, 0) AS n_ego_hop1,
               COALESCE(eg.n_ego_hop2, 0) AS n_ego_hop2,
               COALESCE(ga.n_adj_rows, 0) AS n_adj_rows,
               COALESCE(ga.n_adj_edges, 0) AS n_adj_edges,
               de.decision, de.decision_rank, de.is_position,
               CASE WHEN pp.ticker IS NULL THEN 0 ELSE 1 END AS in_plan,
               pp.plan_weight,
               pc.price_first_date, pc.price_last_date,
               COALESCE(pc.n_price_closes, 0) AS n_price_closes,
               pc.last_close,
               COALESCE(pcl.n_position_claim_links, 0) AS n_position_claim_links,
               COALESCE(pcl.n_sizing_eligible, 0) AS n_sizing_eligible,
               COALESCE(tst.n_tests, 0) AS n_tests,
               COALESCE(tst.n_tests_graded, 0) AS n_tests_graded,
               CASE WHEN COALESCE(cl.n_claims, 0) = 0 THEN 1 ELSE 0 END
                   AS has_zero_claims
        FROM imp_membership_current m
        LEFT JOIN cl ON cl.ticker = m.ticker
        LEFT JOIN cc ON cc.ticker = m.ticker
        LEFT JOIN sc ON sc.ticker = m.ticker
        LEFT JOIN eg ON eg.ticker = m.ticker
        LEFT JOIN ga ON ga.ticker = m.ticker
        LEFT JOIN de ON de.ticker = m.ticker
        LEFT JOIN pp ON pp.ticker = m.ticker
        LEFT JOIN pc ON pc.ticker = m.ticker
        LEFT JOIN pcl ON pcl.ticker = m.ticker
        LEFT JOIN tst ON tst.ticker = m.ticker""")

    cur.execute("DROP VIEW IF EXISTS imp_coverage_orphans")
    cur.execute("""CREATE VIEW imp_coverage_orphans AS
        WITH live AS (SELECT ticker FROM imp_membership_current),
        surfaces AS (
            SELECT 'imp_claims' AS surface, ticker, COUNT(*) AS n_rows
                FROM imp_claims GROUP BY ticker
            UNION ALL
            SELECT 'imp_claims_current', ticker, COUNT(*)
                FROM imp_claims_current GROUP BY ticker
            UNION ALL
            SELECT 'imp_source_claims', ticker, COUNT(*)
                FROM imp_source_claims GROUP BY ticker
            UNION ALL
            SELECT 'imp_ego_depth', root, COUNT(*) FROM imp_ego_depth GROUP BY root
            UNION ALL
            SELECT 'imp_graph_adj', u, COUNT(*) FROM imp_graph_adj GROUP BY u
            UNION ALL
            SELECT 'imp_decisions', ticker, COUNT(*) FROM imp_decisions GROUP BY ticker
            UNION ALL
            SELECT 'imp_plan_positions', ticker, COUNT(*)
                FROM imp_plan_positions GROUP BY ticker
            UNION ALL
            SELECT 'imp_price_coverage', ticker, 1 FROM imp_price_coverage
            UNION ALL
            SELECT 'imp_position_claim_links', ticker, COUNT(*)
                FROM imp_position_claim_links GROUP BY ticker
            UNION ALL
            SELECT 'imp_test_outcomes', ticker, COUNT(*)
                FROM imp_test_outcomes GROUP BY ticker
        )
        SELECT s.surface, s.ticker, s.n_rows
        FROM surfaces s
        WHERE s.ticker NOT IN (SELECT ticker FROM live)""")


# --- DB-DEPTH step 14: §7 metric 5 / §4 descriptive concentration -----------
def create_step14_views(cur):
    """DB-DEPTH step 14: the §7 metric 5 'risk concentration — effective bets,
    cluster weight (descriptive only)' and §4 'cluster (descriptive only;
    model v4/v5 have no live cluster caps: corr_penalty 0.0,
    max_cluster_weight 1.0, max_per_cluster 12)' surfaces.

    imp_position_concentration — exactly one row per frozen plan position
    (12), 1:1 with imp_plan_positions. weight, actual_weight and cluster are
    VERBATIM; weight_rank is ROW_NUMBER() over (weight DESC, ticker ASC) so
    ties are deterministic and top-3 means exactly 3 rows; cumulative_weight
    uses the explicit ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW frame
    (SQLite's default RANGE frame would lump tied weights together);
    share_of_position_weight_sum = weight / SUM(weight) with a NULLIF guard,
    kept DISTINCT from weight because the frozen sum need not be 1.0 (cash
    is in current.json, not in imp_*). Pinned to the single plan snapshot.

    imp_concentration_summary — 1 row, descriptive aggregates of the FROZEN
    weights only: n_positions, weight_sum/max/min, HHI = SUM(weight^2) /
    SUM(weight)^2 (the Herfindahl of the frozen weight shares, no CAST, no
    re-normalization), effective_bets = 1/HHI with NULLIF, the strict top-3
    weight sum/share, and cluster-bucket counts. n_clusters counts verbatim
    cluster buckets INCLUDING a NULL/empty bucket as its own bucket (so it
    agrees with imp_cluster_exposure's grain); largest_cluster_weight is the
    verbatim sum of the largest bucket. No threshold, cap, severity, score or
    sizing verdict — §5's turnover/sizing rules and §7's SOX-beta / per-tier
    stress drawdown (which need returns outside imp_*) are OUT OF SCOPE here.

    imp_cluster_exposure — one row per frozen-position cluster bucket. The
    position leg and the decision leg are pre-aggregated in their OWN CTEs
    before a LEFT JOIN on cluster (NULL-safe `IS`), so a decision-to-position
    join cannot multiply weights (Cartesian fanout). n_position_decisions /
    n_out_decisions / n_decision_rows are DECISION-ROW counts from
    imp_decisions, never distinct-position counts; clusters that exist only
    in imp_decisions (no frozen position) are intentionally not rows at this
    grain and remain visible in imp_decisions itself. COALESCE-to-0 on COUNTS
    only; shares/dates/verbatim values are never coalesced.

    All three views are dropped before creation and reference ONLY existing
    imp_* objects; canonical tables are never written. No stance, score,
    new per-position weight, driver/drag label, severity verdict or
    relationship is invented — §4's 'strongest opposing claim' and §5
    sizing stay with Claude/the engine.
    """
    cur.execute("DROP VIEW IF EXISTS imp_position_concentration")
    cur.execute("""CREATE VIEW imp_position_concentration AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        tot AS (SELECT SUM(weight) AS weight_sum FROM imp_plan_positions),
        ranked AS (
            SELECT p.ticker, p.weight, p.actual_weight, p.cluster,
                   ROW_NUMBER() OVER (ORDER BY p.weight DESC, p.ticker ASC)
                       AS weight_rank,
                   SUM(p.weight) OVER (ORDER BY p.weight DESC, p.ticker ASC
                       ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
                       AS cumulative_weight
            FROM imp_plan_positions p
        )
        SELECT r.ticker, r.weight, r.actual_weight, r.cluster, r.weight_rank,
               r.weight / NULLIF(t.weight_sum, 0)
                   AS share_of_position_weight_sum,
               r.cumulative_weight, t.weight_sum,
               s.sha256 AS plan_sha256, s.month, s.asof
        FROM ranked r CROSS JOIN tot t CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_concentration_summary")
    cur.execute("""CREATE VIEW imp_concentration_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        agg AS (
            SELECT COUNT(*) AS n_positions, SUM(weight) AS weight_sum,
                   MAX(weight) AS weight_max, MIN(weight) AS weight_min,
                   SUM(weight * weight) AS sum_weight_sq
            FROM imp_plan_positions
        ),
        top3 AS (
            SELECT SUM(weight) AS top3_weight_sum FROM (
                SELECT weight FROM imp_plan_positions
                ORDER BY weight DESC, ticker ASC LIMIT 3
            )
        ),
        cl AS (
            SELECT cluster, SUM(weight) AS cluster_weight
            FROM imp_plan_positions GROUP BY cluster
        ),
        clmax AS (
            SELECT COUNT(*) AS n_clusters,
                   MAX(cluster_weight) AS largest_cluster_weight FROM cl
        ),
        hhi AS (
            SELECT a.sum_weight_sq / NULLIF(a.weight_sum * a.weight_sum, 0)
                       AS hhi
            FROM agg a
        )
        SELECT s.sha256, s.month, s.asof,
               a.n_positions, a.weight_sum, a.weight_max, a.weight_min,
               c.n_clusters, c.largest_cluster_weight,
               h.hhi, 1.0 / NULLIF(h.hhi, 0) AS effective_bets,
               t.top3_weight_sum,
               t.top3_weight_sum / NULLIF(a.weight_sum, 0)
                   AS top3_weight_share
        FROM agg a CROSS JOIN snap s CROSS JOIN top3 t
                   CROSS JOIN clmax c CROSS JOIN hhi h""")

    cur.execute("DROP VIEW IF EXISTS imp_cluster_exposure")
    cur.execute("""CREATE VIEW imp_cluster_exposure AS
        WITH
        snap AS (SELECT sha256 FROM imp_plan_snapshot_current),
        pos AS (
            SELECT cluster, COUNT(*) AS n_positions,
                   SUM(weight) AS weight_sum
            FROM imp_plan_positions GROUP BY cluster
        ),
        dec AS (
            SELECT cluster,
                   SUM(CASE WHEN is_position = 1 THEN 1 ELSE 0 END)
                       AS n_position_decisions,
                   SUM(CASE WHEN is_position = 0 OR is_position IS NULL
                            THEN 1 ELSE 0 END) AS n_out_decisions,
                   COUNT(*) AS n_decision_rows
            FROM imp_decisions GROUP BY cluster
        ),
        tot AS (SELECT SUM(weight) AS weight_sum FROM imp_plan_positions)
        SELECT p.cluster, p.n_positions, p.weight_sum,
               COALESCE(d.n_position_decisions, 0) AS n_position_decisions,
               COALESCE(d.n_out_decisions, 0) AS n_out_decisions,
               COALESCE(d.n_decision_rows, 0) AS n_decision_rows,
               p.weight_sum / NULLIF(t.weight_sum, 0)
                   AS share_of_position_weight_sum,
               s.sha256 AS plan_sha256
        FROM pos p
        LEFT JOIN dec d ON d.cluster IS p.cluster
        CROSS JOIN tot t CROSS JOIN snap s""")


# --- DB-DEPTH step 15: §7 metric 1 descriptive OOS excess ------------------
def import_oos_returns(cur, now):
    """DB-DEPTH step 15: materialized daily OOS simple-return series derived
    READ-ONLY from the canonical `prices` table (build_viewer owns it).

    The window starts at asof_price_date = the latest trading bar <= the
    frozen plan's asof, taken from the price calendar itself. LAG is computed
    over each ticker's FULL ordered close series BEFORE the outer date filter,
    so the first OOS bar's prev_close is the asof bar (no dropped first
    return). prev_date/gap_days make holidays and halted/missing bars
    inspectable. ret_1d = close*1.0/NULLIF(prev_close,0) - 1 (simple return,
    REAL safe, NULL when there is no valid prior close). No stance, score,
    weight, cost, verdict or relationship is invented; no canonical row is
    written. Idempotent upsert by (ticker,date), stale rows pruned, every row
    pinned to imp_plan_snapshot_current's sha256 and asof_price_date.
    """
    snap = cur.execute("SELECT sha256, asof FROM imp_plan_snapshot_current").fetchone()
    sha, asof = (snap[0], snap[1]) if snap else ("", "")
    asof_price_date = cur.execute(
        "SELECT MAX(date) FROM prices WHERE date <= ?", (asof,)).fetchone()[0]
    rows = cur.execute("""
        WITH lagged AS (
            SELECT ticker, date, close,
                   LAG(date)  OVER w AS prev_date,
                   LAG(close) OVER w AS prev_close
            FROM prices WHERE close IS NOT NULL
            WINDOW w AS (PARTITION BY ticker ORDER BY date, rowid)
        )
        SELECT ticker, date, prev_date, prev_close, close,
               CASE WHEN prev_close > 0
                    THEN close * 1.0 / NULLIF(prev_close, 0) - 1 END AS ret_1d,
               CAST(julianday(date) - julianday(prev_date) AS INTEGER) AS gap_days
        FROM lagged
        WHERE date > ?
    """, (asof_price_date,)).fetchall()
    existing = {(r[0], r[1]): tuple(r[2:7]) for r in cur.execute(
        "SELECT ticker, date, prev_date, prev_close, close, ret_1d, gap_days "
        "FROM imp_oos_returns")}
    inserted = updated = skipped = 0
    seen = set()
    for t, d, prev_date, prev_close, close, ret_1d, gap_days in rows:
        key = (t, d)
        seen.add(key)
        vals = (prev_date, prev_close, close, ret_1d, gap_days)
        old = existing.get(key)
        if old is None:
            cur.execute("INSERT INTO imp_oos_returns "
                        "(ticker, date, prev_date, prev_close, close, ret_1d, "
                        "gap_days, asof_price_date, plan_sha256, imported_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        key + vals + (asof_price_date, sha, now))
            inserted += 1
        elif old != vals:
            cur.execute("UPDATE imp_oos_returns SET prev_date=?, prev_close=?, "
                        "close=?, ret_1d=?, gap_days=?, asof_price_date=?, "
                        "plan_sha256=?, imported_at=? WHERE ticker=? AND date=?",
                        vals + (asof_price_date, sha, now) + key)
            updated += 1
        else:
            skipped += 1
    stale = sorted(set(existing) - seen)
    for t, d in stale:
        cur.execute("DELETE FROM imp_oos_returns WHERE ticker=? AND date=?", (t, d))
    return {"rows": len(rows), "inserted": inserted, "updated": updated,
            "skipped": skipped, "stale_deleted": len(stale)}


def import_oos_window(cur, now):
    """DB-DEPTH step 15: per-ticker OOS endpoint window, READ-ONLY derivation
    from canonical `prices`.

    asof_close = the close on the ticker's latest bar <= asof_price_date (a
    <= asof rule, so a weekend/holiday asof or a ticker missing that exact
    bar resolves honestly); last_close = the close on its latest bar strictly
    after asof_price_date; oos_return = last_close*1.0/NULLIF(asof_close,0)-1
    (SIMPLE return, the same convention as the frozen-weight portfolio), and
    NULL — never 0.0 — when last_price_date <= asof_price_date (halted /
    single-bar ticker must not read as flat). n_oos_bars counts post-asof
    bars. Deterministic via ROW_NUMBER (never a bare MAX(date) with SQLite's
    indeterminate bare columns). Idempotent upsert by ticker, stale rows
    pruned, pinned to the current snapshot sha256. Canonical untouched.
    """
    snap = cur.execute("SELECT sha256, asof FROM imp_plan_snapshot_current").fetchone()
    sha, asof = (snap[0], snap[1]) if snap else ("", "")
    asof_price_date = cur.execute(
        "SELECT MAX(date) FROM prices WHERE date <= ?", (asof,)).fetchone()[0]
    rows = cur.execute("""
        WITH
        anchor AS (
            SELECT ticker, date, close,
                   ROW_NUMBER() OVER (PARTITION BY ticker
                                     ORDER BY date DESC, rowid DESC) AS rn
            FROM prices WHERE close IS NOT NULL AND date <= ?
        ),
        a AS (SELECT ticker, date AS asof_price_date, close AS asof_close
              FROM anchor WHERE rn = 1),
        tail AS (
            SELECT ticker, date, close,
                   ROW_NUMBER() OVER (PARTITION BY ticker
                                     ORDER BY date DESC, rowid DESC) AS rn
            FROM prices WHERE close IS NOT NULL AND date > ?
        ),
        l AS (SELECT ticker, date AS last_price_date, close AS last_close
              FROM tail WHERE rn = 1),
        bars AS (
            SELECT ticker, COUNT(*) AS n_oos_bars FROM prices
            WHERE close IS NOT NULL AND date > ? GROUP BY ticker
        )
        SELECT a.ticker, a.asof_price_date, a.asof_close,
               l.last_price_date, l.last_close,
               CASE WHEN l.last_price_date > a.asof_price_date
                         AND a.asof_close > 0
                    THEN l.last_close * 1.0 / NULLIF(a.asof_close, 0) - 1
               END AS oos_return,
               COALESCE(b.n_oos_bars, 0)
        FROM a LEFT JOIN l ON l.ticker = a.ticker
               LEFT JOIN bars b ON b.ticker = a.ticker
    """, (asof_price_date, asof_price_date, asof_price_date)).fetchall()
    existing = {r[0]: tuple(r[1:7]) for r in cur.execute(
        "SELECT ticker, asof_price_date, asof_close, last_price_date, "
        "last_close, oos_return, n_oos_bars FROM imp_oos_window")}
    inserted = updated = skipped = 0
    seen = set()
    for t, apd, ac, lpd, lc, oos_return, n_bars in rows:
        seen.add(t)
        vals = (apd, ac, lpd, lc, oos_return, n_bars)
        old = existing.get(t)
        if old is None:
            cur.execute("INSERT INTO imp_oos_window "
                        "(ticker, asof_price_date, asof_close, last_price_date, "
                        "last_close, oos_return, n_oos_bars, plan_sha256, imported_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (t,) + vals + (sha, now))
            inserted += 1
        elif old != vals:
            cur.execute("UPDATE imp_oos_window SET asof_price_date=?, "
                        "asof_close=?, last_price_date=?, last_close=?, "
                        "oos_return=?, n_oos_bars=?, plan_sha256=?, imported_at=? "
                        "WHERE ticker=?", vals + (sha, now, t))
            updated += 1
        else:
            skipped += 1
    stale = sorted(set(existing) - seen)
    for t in stale:
        cur.execute("DELETE FROM imp_oos_window WHERE ticker=?", (t,))
    return {"rows": len(rows), "inserted": inserted, "updated": updated,
            "skipped": skipped, "stale_deleted": len(stale)}


def create_step15_views(cur):
    """DB-DEPTH step 15: three query-time surfaces over imp_* objects ONLY.

    imp_oos_benchmarks — one row per series. SPY/QQQ/SOXX are VERBATIM
    canonical price series from imp_oos_window (their oos_return is a simple
    point-to-point return); 'EW_UNIVERSE_PIT' is the buy-and-hold equal-weight
    point-in-time universe: AVG(oos_return) over imp_membership rows with
    valid_from <= asof AND (valid_to IS NULL OR valid_to > asof), i.e. equal
    initial weights drifting with price, the SAME convention as the frozen
    plan's SUM(weight * return_since_entry). It is deliberately NOT a
    daily-rebalanced EW series (that would be PROD(1 + AVG(r_i,t)) - 1 and
    would conflate selection with rebalancing frequency). n_universe_asof /
    n_universe_priced expose missingness instead of silently dropping names
    that stop trading after asof. is_primary_benchmark is a descriptive role
    label from §7 metric 1 (SPY and the point-in-time EW universe; §7 says
    NOT SOXX), not a performance verdict.

    imp_oos_calendar — one row per OOS date: n_priced, n_with_return,
    mean_daily_return (cross-sectional mean of daily SIMPLE returns, NOT
    compounded/cumulative), max_gap_days, min_prev_date, and
    n_universe_priced/n_universe_asof coverage. Every date spine row is
    preserved (LEFT JOIN from the day aggregate), so a date with no priced
    universe member still shows up with 0.

    imp_oos_excess — exactly 1 row, gross / frictionless descriptive
    accounting. plan_return = SUM(frozen weight * return_since_entry) over
    imp_plan_positions LEFT JOIN imp_plan_position_outcomes, gated by
    COUNT(frozen_weight) = COUNT(return_since_entry) so a missing mark can
    never be silently treated as a 0% return; frozen_weight_sum and
    covered_frozen_weight are exposed. gross_excess_vs_spy /
    gross_excess_vs_ew_universe are plain differences of the simple returns.
    Endpoint dates (plan/spy/ew/window) and oos_trading_days are exposed so
    misalignment and small-sample variance are visible, not inferred. No
    costs, beta, Sharpe, drawdown, verdict, stance, 'strongest opposing
    claim' or narrative; §5 sizing/turnover and §7's SOX-beta / per-tier
    stress drawdown stay with Claude/the engine. All 1:N legs are
    pre-aggregated in their OWN CTEs (no Cartesian fanout), NULLIF guards on
    denominators, UNION ALL, and DROP VIEW before CREATE.
    """
    cur.execute("DROP VIEW IF EXISTS imp_oos_benchmarks")
    cur.execute("""CREATE VIEW imp_oos_benchmarks AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        pit AS (
            SELECT m.ticker FROM imp_membership m CROSS JOIN snap s
            WHERE m.valid_from <= s.asof
                  AND (m.valid_to IS NULL OR m.valid_to > s.asof)
        ),
        pit_stats AS (
            SELECT (SELECT COUNT(*) FROM pit) AS n_universe_asof,
                   COUNT(w.oos_return) AS n_universe_priced,
                   AVG(w.oos_return) AS ew_oos_return
            FROM pit LEFT JOIN imp_oos_window w ON w.ticker = pit.ticker
        ),
        bounds AS (
            SELECT MIN(asof_price_date) AS asof_price_date,
                   MAX(date) AS last_price_date,
                   COUNT(DISTINCT date) AS oos_trading_days
            FROM imp_oos_returns
        ),
        price_series AS (
            SELECT w.ticker AS series, w.asof_price_date, w.asof_close,
                   w.last_price_date, w.last_close, w.oos_return,
                   w.n_oos_bars, 'price_series_verbatim' AS basis,
                   CASE WHEN w.ticker = 'SPY' THEN 1 ELSE 0 END
                       AS is_primary_benchmark
            FROM imp_oos_window w WHERE w.ticker IN ('SPY','QQQ','SOXX')
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof,
               x.series, x.basis, x.asof_price_date, x.asof_close,
               x.last_price_date, x.last_close, x.oos_return, x.n_oos_bars,
               x.is_primary_benchmark, p.n_universe_asof,
               p.n_universe_priced, p.ew_oos_return, b.oos_trading_days
        FROM snap s CROSS JOIN price_series x
                   CROSS JOIN pit_stats p CROSS JOIN bounds b
        UNION ALL
        SELECT s.sha256, s.month, s.asof,
               'EW_UNIVERSE_PIT', 'ew_universe_pit_buy_hold',
               b.asof_price_date, NULL, b.last_price_date, NULL,
               p.ew_oos_return, NULL, 1,
               p.n_universe_asof, p.n_universe_priced, p.ew_oos_return,
               b.oos_trading_days
        FROM snap s CROSS JOIN pit_stats p CROSS JOIN bounds b""")

    cur.execute("DROP VIEW IF EXISTS imp_oos_calendar")
    cur.execute("""CREATE VIEW imp_oos_calendar AS
        WITH
        snap AS (SELECT sha256, asof FROM imp_plan_snapshot_current),
        pit AS (
            SELECT m.ticker FROM imp_membership m CROSS JOIN snap s
            WHERE m.valid_from <= s.asof
                  AND (m.valid_to IS NULL OR m.valid_to > s.asof)
        ),
        day AS (
            SELECT date, COUNT(*) AS n_priced,
                   COUNT(ret_1d) AS n_with_return,
                   AVG(ret_1d) AS mean_daily_return,
                   MAX(gap_days) AS max_gap_days,
                   MIN(prev_date) AS min_prev_date
            FROM imp_oos_returns GROUP BY date
        ),
        pit_day AS (
            SELECT r.date, COUNT(*) AS n_universe_priced
            FROM imp_oos_returns r JOIN pit ON pit.ticker = r.ticker
            WHERE r.ret_1d IS NOT NULL GROUP BY r.date
        )
        SELECT s.sha256 AS plan_sha256, s.asof,
               d.date, d.n_priced, d.n_with_return, d.mean_daily_return,
               d.max_gap_days, d.min_prev_date,
               COALESCE(p.n_universe_priced, 0) AS n_universe_priced,
               (SELECT COUNT(*) FROM pit) AS n_universe_asof
        FROM snap s CROSS JOIN day d
        LEFT JOIN pit_day p ON p.date = d.date""")

    cur.execute("DROP VIEW IF EXISTS imp_oos_excess")
    cur.execute("""CREATE VIEW imp_oos_excess AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        pos AS (
            SELECT p.ticker, p.weight AS frozen_weight,
                   o.return_since_entry, o.latest_date
            FROM imp_plan_positions p
            LEFT JOIN imp_plan_position_outcomes o ON o.ticker = p.ticker
        ),
        plan AS (
            SELECT COUNT(*) AS n_positions,
                   COUNT(return_since_entry) AS n_positions_priced,
                   SUM(frozen_weight) AS frozen_weight_sum,
                   SUM(CASE WHEN return_since_entry IS NOT NULL
                            THEN frozen_weight ELSE 0 END)
                       AS covered_frozen_weight,
                   CASE WHEN COUNT(frozen_weight) = COUNT(return_since_entry)
                        THEN SUM(frozen_weight * return_since_entry)
                   END AS plan_return,
                   MAX(latest_date) AS plan_last_price_date
            FROM pos
        ),
        bm AS (
            SELECT MAX(CASE WHEN series = 'SPY'
                            THEN oos_return END) AS spy_return,
                   MAX(CASE WHEN series = 'SPY'
                            THEN last_price_date END) AS spy_last_price_date,
                   MAX(CASE WHEN series = 'EW_UNIVERSE_PIT'
                            THEN oos_return END) AS ew_universe_return,
                   MAX(CASE WHEN series = 'EW_UNIVERSE_PIT'
                            THEN last_price_date END) AS ew_last_price_date,
                   MAX(CASE WHEN series = 'QQQ'
                            THEN oos_return END) AS qqq_return,
                   MAX(CASE WHEN series = 'SOXX'
                            THEN oos_return END) AS soxx_return,
                   MAX(n_universe_asof) AS n_universe_asof,
                   MAX(n_universe_priced) AS n_universe_priced,
                   MAX(oos_trading_days) AS oos_trading_days
            FROM imp_oos_benchmarks
        ),
        bounds AS (
            SELECT MIN(asof_price_date) AS asof_price_date,
                   MAX(last_price_date) AS last_price_date
            FROM imp_oos_window
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof,
               b.asof_price_date, b.last_price_date,
               p.plan_last_price_date, bm.spy_last_price_date,
               bm.ew_last_price_date,
               p.n_positions, p.n_positions_priced, p.frozen_weight_sum,
               p.covered_frozen_weight, p.plan_return,
               bm.spy_return, bm.ew_universe_return,
               bm.qqq_return, bm.soxx_return,
               p.plan_return - bm.spy_return AS gross_excess_vs_spy,
               p.plan_return - bm.ew_universe_return
                   AS gross_excess_vs_ew_universe,
               bm.n_universe_asof, bm.n_universe_priced, bm.oos_trading_days
        FROM snap s CROSS JOIN plan p CROSS JOIN bm CROSS JOIN bounds b""")



def create_step16_views(cur):
    """DB-DEPTH step 16: candidate-level frozen-signal x realized-OOS-return
    DESCRIPTIVE input surface (§7 metric 3 'per-signal IC over ALL scored
    candidates'). See the module docstring. Two query-time views over imp_*
    ONLY; NO IC/correlation/t-stat/p-value/verdict/severity computed."""
    cur.execute("DROP VIEW IF EXISTS imp_candidate_signal_returns")
    cur.execute("""CREATE VIEW imp_candidate_signal_returns AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        sig AS (
            SELECT wf.ticker,
                   MAX(CASE WHEN wf.component='analyst_upside'
                             AND wf.value_kind='num' THEN wf.value_num END)
                       AS analyst_upside,
                   MAX(CASE WHEN wf.component='momentum_12_1'
                             AND wf.value_kind='num' THEN wf.value_num END)
                       AS momentum_12_1,
                   MAX(CASE WHEN wf.component='customer_spillover'
                             AND wf.value_kind='num' THEN wf.value_num END)
                       AS customer_spillover,
                   MAX(CASE WHEN wf.component='quality'
                             AND wf.value_kind='num' THEN wf.value_num END)
                       AS quality,
                   COUNT(CASE WHEN wf.value_kind='num'
                              THEN wf.value_num END) AS n_numeric_signals
            FROM imp_score_waterfall wf CROSS JOIN snap s
            WHERE wf.scope='candidate' AND wf.plan_sha256 = s.sha256
            GROUP BY wf.ticker
        ),
        win AS (
            SELECT w.ticker, w.asof_price_date, w.asof_close,
                   w.last_price_date, w.last_close, w.oos_return, w.n_oos_bars
            FROM imp_oos_window w CROSS JOIN snap s
            WHERE w.plan_sha256 = s.sha256
        ),
        bm AS (
            SELECT MAX(CASE WHEN b.series='SPY'
                            THEN b.oos_return END) AS spy_return,
                   MAX(CASE WHEN b.series='EW_UNIVERSE_PIT'
                            THEN b.oos_return END) AS ew_universe_return,
                   MAX(b.oos_trading_days) AS oos_trading_days
            FROM imp_oos_benchmarks b CROSS JOIN snap s
            WHERE b.plan_sha256 = s.sha256
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof,
               c.ticker, c.rank, c.composite0, c.composite, c.conviction,
               c.cluster, c.in_llm_call, c.selected AS is_picked, c.excluded,
               sig.analyst_upside, sig.momentum_12_1, sig.customer_spillover,
               sig.quality, COALESCE(sig.n_numeric_signals, 0)
                   AS n_numeric_signals,
               win.asof_price_date, win.asof_close, win.last_price_date,
               win.last_close, win.oos_return, win.n_oos_bars,
               bm.spy_return, bm.ew_universe_return, bm.oos_trading_days,
               win.oos_return - bm.spy_return AS excess_vs_spy,
               win.oos_return - bm.ew_universe_return
                   AS excess_vs_ew_universe
        FROM snap s CROSS JOIN imp_plan_candidates c
        LEFT JOIN sig ON sig.ticker = c.ticker
        LEFT JOIN win ON win.ticker = c.ticker
        CROSS JOIN bm""")

    cur.execute("DROP VIEW IF EXISTS imp_candidate_signal_coverage")
    cur.execute("""CREATE VIEW imp_candidate_signal_coverage AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        m AS (
            SELECT COUNT(*) AS n_candidates,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   COUNT(CASE WHEN is_picked=1 THEN 1 END) AS n_picked,
                   COUNT(CASE WHEN is_picked=0 THEN 1 END) AS n_not_picked,
                   COUNT(oos_return) AS n_with_oos_return,
                   COUNT(CASE WHEN n_numeric_signals=4 THEN 1 END)
                       AS n_with_all_4_signals,
                   COUNT(excess_vs_spy) AS n_with_excess_vs_spy,
                   MAX(asof_price_date) AS asof_price_date,
                   MAX(last_price_date) AS last_price_date,
                   MAX(oos_trading_days) AS oos_trading_days
            FROM imp_candidate_signal_returns
        ),
        bm AS (
            SELECT MAX(n_universe_asof) AS n_universe_asof,
                   MAX(n_universe_priced) AS n_universe_priced
            FROM imp_oos_benchmarks
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof,
               m.n_candidates, m.n_distinct_tickers, m.n_picked,
               m.n_not_picked, m.n_with_oos_return, m.n_with_all_4_signals,
               m.n_with_excess_vs_spy, m.asof_price_date, m.last_price_date,
               m.oos_trading_days, bm.n_universe_asof, bm.n_universe_priced
        FROM snap s CROSS JOIN m CROSS JOIN bm""")


def create_step17_views(cur):
    """DB-DEPTH step 17: the §4 'edges ... expiry/revalidation (zero ever
    ended — decay required)' DESCRIPTIVE input surface. Three query-time
    views over imp_* objects ONLY; NO decayed strength, effective
    confidence, staleness score, revalidation verdict, severity, half-life
    policy, score, weight, stance or invented relationship — the §4
    revalidation decision stays with Claude/the engine/its learner, and
    edge confidence/strength/hypothesis remain upstream metadata rather
    than validated evidence. See the module docstring for the guardrails
    (agy Hydrogen design second opinion, checked against §4/§5/§7/§8/§9
    in PORTFOLIO_PLAN.md — files win)."""
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"
    cur.execute("DROP VIEW IF EXISTS imp_edges_decay")
    cur.execute(f"""CREATE VIEW imp_edges_decay AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        ref AS (
            SELECT MAX(valid_from) AS graph_date FROM imp_edges
            WHERE valid_from GLOB '{ISO}'
        ),
        base AS (
            SELECT e.*,
                   NULLIF(TRIM(e.valid_from), '') AS vf,
                   NULLIF(TRIM(e.valid_to), '') AS vt,
                   NULLIF(TRIM(e.discovered_at), '') AS da,
                   NULLIF(TRIM(e.source), '') AS src_txt,
                   NULLIF(TRIM(e.what), '') AS what_txt,
                   NULLIF(TRIM(e.role), '') AS role_txt,
                   NULLIF(TRIM(e.confidence), '') AS conf_txt,
                   NULLIF(TRIM(e.strength), '') AS str_txt,
                   NULLIF(TRIM(e.hypothesis), '') AS hyp_txt,
                   NULLIF(TRIM(e.revenue_exposure), '') AS rev_txt,
                   NULLIF(TRIM(e.seed_strength), '') AS seed_txt
            FROM imp_edges e
        ),
        pos AS (SELECT DISTINCT p.ticker FROM imp_plan_positions p CROSS JOIN snap s),
        cand AS (SELECT DISTINCT c.ticker FROM imp_plan_candidates c CROSS JOIN snap s)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               r.graph_date,
               b.edge_id, b.src, b.dst, b.rel_type, b.directed, b.strength,
               b.confidence, b.role, b.what, b.source, b.discovered_at,
               b.valid_from, b.valid_to, b.ended, b.hypothesis,
               b.revenue_exposure, b.origin, b.seed_strength, b.imported_at,
               b.stats_json,
               CASE WHEN b.vf GLOB '{ISO}' AND r.graph_date GLOB '{ISO}'
                    THEN CAST(julianday(substr(r.graph_date,1,10))
                              - julianday(substr(b.vf,1,10)) AS INTEGER)
                    ELSE NULL END AS age_days,
               CASE WHEN b.vf GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(b.vf,1,10))
                              - julianday(substr(s.asof,1,10)) AS INTEGER)
                    ELSE NULL END AS days_after_plan_asof,
               CASE WHEN b.vf GLOB '{ISO}' AND b.vt GLOB '{ISO}'
                    THEN CAST(julianday(substr(b.vt,1,10))
                              - julianday(substr(b.vf,1,10)) AS INTEGER)
                    ELSE NULL END AS ended_duration_days,
               CASE WHEN b.vf GLOB '{ISO}' THEN 1 ELSE 0 END AS is_iso_valid_from,
               CASE WHEN b.vt GLOB '{ISO}' THEN 1 ELSE 0 END AS is_iso_valid_to,
               CASE WHEN b.vf IS NULL THEN 0 ELSE 1 END AS has_valid_from,
               CASE WHEN b.vt IS NULL THEN 0 ELSE 1 END AS has_valid_to,
               CASE WHEN b.da IS NULL THEN 0 ELSE 1 END AS has_discovered_at,
               CASE WHEN b.src_txt IS NULL THEN 0 ELSE 1 END AS has_source,
               CASE WHEN b.what_txt IS NULL THEN 0 ELSE 1 END AS has_what,
               CASE WHEN b.role_txt IS NULL THEN 0 ELSE 1 END AS has_role,
               CASE WHEN b.conf_txt IS NULL THEN 0 ELSE 1 END AS has_confidence,
               CASE WHEN b.str_txt IS NULL THEN 0 ELSE 1 END AS has_strength,
               CASE WHEN b.hyp_txt IS NULL THEN 0 ELSE 1 END AS has_hypothesis,
               CASE WHEN b.rev_txt IS NULL THEN 0 ELSE 1 END AS has_revenue_exposure,
               CASE WHEN b.seed_txt IS NULL THEN 0 ELSE 1 END AS has_seed_strength,
               CASE WHEN p.ticker IS NOT NULL THEN 1 ELSE 0 END AS src_in_plan,
               CASE WHEN q.ticker IS NOT NULL THEN 1 ELSE 0 END AS dst_in_plan,
               CASE WHEN cp.ticker IS NOT NULL THEN 1 ELSE 0 END AS src_is_candidate,
               CASE WHEN cq.ticker IS NOT NULL THEN 1 ELSE 0 END AS dst_is_candidate,
               CASE WHEN p.ticker IS NOT NULL THEN 1 ELSE 0 END
                   + CASE WHEN q.ticker IS NOT NULL THEN 1 ELSE 0 END
                   AS n_endpoints_in_plan
        FROM base b CROSS JOIN snap s CROSS JOIN ref r
        LEFT JOIN pos p ON p.ticker = b.src
        LEFT JOIN pos q ON q.ticker = b.dst
        LEFT JOIN cand cp ON cp.ticker = b.src
        LEFT JOIN cand cq ON cq.ticker = b.dst""")

    cur.execute("DROP VIEW IF EXISTS imp_edges_decay_summary")
    cur.execute("""CREATE VIEW imp_edges_decay_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        m AS (
            SELECT COUNT(*) AS n_edges,
                   COUNT(DISTINCT edge_id) AS n_distinct_edge_ids,
                   SUM(CASE WHEN ended=1 THEN 1 ELSE 0 END) AS n_ended,
                   SUM(has_valid_from) AS n_with_valid_from,
                   SUM(is_iso_valid_from) AS n_iso_valid_from,
                   SUM(has_valid_to) AS n_with_valid_to,
                   SUM(is_iso_valid_to) AS n_iso_valid_to,
                   SUM(has_discovered_at) AS n_with_discovered_at,
                   SUM(has_source) AS n_with_source,
                   SUM(has_what) AS n_with_what,
                   SUM(has_role) AS n_with_role,
                   SUM(has_confidence) AS n_with_confidence,
                   SUM(has_strength) AS n_with_strength,
                   SUM(has_hypothesis) AS n_with_hypothesis,
                   SUM(has_revenue_exposure) AS n_with_revenue_exposure,
                   SUM(has_seed_strength) AS n_with_seed_strength,
                   COUNT(age_days) AS n_with_age_days,
                   COUNT(days_after_plan_asof) AS n_with_days_after_plan_asof,
                   COUNT(ended_duration_days) AS n_with_ended_duration_days,
                   COUNT(DISTINCT valid_from) AS n_distinct_valid_from,
                   MIN(valid_from) AS min_valid_from,
                   MAX(valid_from) AS max_valid_from,
                   MIN(age_days) AS min_age_days,
                   MAX(age_days) AS max_age_days,
                   SUM(CASE WHEN n_endpoints_in_plan=2 THEN 1 ELSE 0 END)
                       AS n_both_endpoints_in_plan,
                   SUM(CASE WHEN n_endpoints_in_plan>=1 THEN 1 ELSE 0 END)
                       AS n_any_endpoint_in_plan,
                   SUM(src_is_candidate) AS n_src_is_candidate,
                   SUM(dst_is_candidate) AS n_dst_is_candidate,
                   MAX(graph_date) AS graph_date
            FROM imp_edges_decay
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               m.graph_date, m.n_edges, m.n_distinct_edge_ids, m.n_ended,
               m.n_with_valid_from, m.n_iso_valid_from, m.n_with_valid_to,
               m.n_iso_valid_to, m.n_with_discovered_at, m.n_with_source,
               m.n_with_what, m.n_with_role, m.n_with_confidence,
               m.n_with_strength, m.n_with_hypothesis,
               m.n_with_revenue_exposure, m.n_with_seed_strength,
               m.n_with_age_days, m.n_with_days_after_plan_asof,
               m.n_with_ended_duration_days, m.n_distinct_valid_from,
               m.min_valid_from, m.max_valid_from, m.min_age_days,
               m.max_age_days, m.n_both_endpoints_in_plan,
               m.n_any_endpoint_in_plan, m.n_src_is_candidate,
               m.n_dst_is_candidate
        FROM snap s CROSS JOIN m""")

    cur.execute("DROP VIEW IF EXISTS imp_edges_decay_census")
    cur.execute("""CREATE VIEW imp_edges_decay_census AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        b AS (
            SELECT rel_type, valid_from, confidence, strength,
                   COUNT(*) AS n_edges,
                   SUM(CASE WHEN ended=1 THEN 1 ELSE 0 END) AS n_ended,
                   SUM(has_source) AS n_with_source,
                   SUM(has_hypothesis) AS n_with_hypothesis,
                   SUM(has_revenue_exposure) AS n_with_revenue_exposure,
                   MIN(age_days) AS min_age_days,
                   MAX(age_days) AS max_age_days,
                   SUM(src_in_plan) AS n_src_in_plan,
                   SUM(dst_in_plan) AS n_dst_in_plan
            FROM imp_edges_decay
            GROUP BY rel_type, valid_from, confidence, strength
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               b.rel_type, b.valid_from, b.confidence, b.strength,
               b.n_edges, b.n_ended, b.n_with_source, b.n_with_hypothesis,
               b.n_with_revenue_exposure, b.min_age_days, b.max_age_days,
               b.n_src_in_plan, b.n_dst_in_plan
        FROM snap s CROSS JOIN b
        GROUP BY s.sha256, s.month, s.asof, b.rel_type, b.valid_from,
                 b.confidence, b.strength""")


def create_step18_views(cur):
    """DB-DEPTH step 18: §5 signal-firewall provenance + §4 bitemporal
    claim-lifecycle DESCRIPTIVE input surface (see module docstring).

    Query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof. NO clock-dependent date('now'):
    age_days uses the DATA-PINNED claim_date (MAX ISO section_date) and
    days_to_expiry_at_plan_asof uses the frozen plan asof. Verbatim claim
    metadata only; NO stance, score, weight, verdict, severity, firewall
    pass/fail, sizing_allowed, tier_compliance, decayed strength, staleness
    score, revalidation policy or invented relationship. The §5 firewall's
    pass/fail and §4's strongest-opposing-claim choice stay with Claude /
    the engine / its learner; half-life and confidence stay upstream
    metadata. Guardrails (agy Hydrogen design second opinion, checked
    against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md — files win): ISO-shape GLOB
    before every julianday(), NULLIF(TRIM()) with NULL (never 0.0 or '') for
    missing text, negative differences left visible (never clamped), every
    1:N leg collapsed in its OWN CTE, DISTINCT-ticker CTEs, COALESCE-to-0
    on counts only, no CAST of text to REAL, DROP VIEW before CREATE.
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"
    cur.execute("DROP VIEW IF EXISTS imp_claim_provenance")
    cur.execute(f"""CREATE VIEW imp_claim_provenance AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        ref AS (
            SELECT MAX(section_date) AS claim_date FROM imp_claims
            WHERE section_date GLOB '{ISO}'
        ),
        src AS (
            SELECT claim_id, collected_at, published_at AS src_published_at,
                   source_url AS src_source_url, lag_days
            FROM imp_source_claims
        ),
        decay AS (
            SELECT claim_id, half_life_days, anchor, expires_at
            FROM imp_claims_decay
        ),
        links AS (
            SELECT claim_id,
                   MAX(firewall_class) AS firewall_class,
                   MAX(source_domain) AS source_domain,
                   MAX(has_source) AS link_has_source,
                   MAX(is_current) AS link_is_current,
                   MAX(has_falsifiable) AS link_has_falsifiable,
                   MAX(within_window) AS link_within_window,
                   MAX(sizing_eligible) AS link_sizing_eligible
            FROM imp_position_claim_links
            GROUP BY claim_id
        ),
        pos AS (SELECT DISTINCT p.ticker FROM imp_plan_positions p CROSS JOIN snap s),
        cand AS (SELECT DISTINCT c.ticker FROM imp_plan_candidates c CROSS JOIN snap s)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               r.claim_date,
               c.claim_id, c.ticker, c.section_date, c.published_at, c.tier,
               c.text, c.has_source, c.source_url, c.dedupe_key,
               c.supersedes_claim_id, c.superseded_by, c.imported_at,
               q.collected_at, q.src_published_at, q.src_source_url, q.lag_days,
               d.half_life_days, d.anchor, d.expires_at,
               l.firewall_class, l.source_domain, l.link_has_source,
               l.link_is_current, l.link_has_falsifiable,
               l.link_within_window, l.link_sizing_eligible,
               CASE WHEN c.section_date GLOB '{ISO}' AND r.claim_date GLOB '{ISO}'
                    THEN CAST(julianday(substr(r.claim_date,1,10))
                              - julianday(substr(c.section_date,1,10)) AS INTEGER)
                    ELSE NULL END AS age_days,
               CASE WHEN c.section_date GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(c.section_date,1,10))
                              - julianday(substr(s.asof,1,10)) AS INTEGER)
                    ELSE NULL END AS days_after_plan_asof,
               CASE WHEN d.expires_at GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(d.expires_at,1,10))
                              - julianday(substr(s.asof,1,10)) AS INTEGER)
                    ELSE NULL END AS days_to_expiry_at_plan_asof,
               CASE WHEN c.section_date GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_section_date,
               CASE WHEN c.published_at GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_published_at,
               CASE WHEN q.collected_at GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_collected_at,
               CASE WHEN q.src_published_at GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_src_published_at,
               CASE WHEN c.has_source=1 THEN 1 ELSE 0 END AS has_source_flag,
               CASE WHEN NULLIF(TRIM(c.source_url),'') IS NULL THEN 0 ELSE 1 END
                   AS has_url,
               CASE WHEN NULLIF(TRIM(c.dedupe_key),'') IS NULL THEN 0 ELSE 1 END
                   AS has_dedupe_key,
               CASE WHEN NULLIF(TRIM(c.text),'') IS NULL THEN 0 ELSE 1 END
                   AS has_text,
               CASE WHEN q.claim_id IS NULL THEN 0 ELSE 1 END AS has_source_row,
               CASE WHEN q.lag_days IS NULL THEN 0 ELSE 1 END AS has_lag_days,
               CASE WHEN d.half_life_days IS NULL THEN 0 ELSE 1 END
                   AS has_half_life,
               CASE WHEN d.expires_at IS NULL THEN 0 ELSE 1 END AS has_expires_at,
               CASE WHEN l.claim_id IS NULL THEN 0 ELSE 1 END AS has_link,
               CASE WHEN NULLIF(TRIM(l.source_domain),'') IS NULL THEN 0 ELSE 1 END
                   AS has_link_domain,
               CASE WHEN c.supersedes_claim_id IS NULL THEN 0 ELSE 1 END
                   AS has_supersedes,
               CASE WHEN c.superseded_by IS NULL THEN 0 ELSE 1 END
                   AS has_superseded_by,
               CASE WHEN c.superseded_by IS NULL THEN 1 ELSE 0 END AS is_current,
               CASE WHEN p.ticker IS NOT NULL THEN 1 ELSE 0 END AS in_plan,
               CASE WHEN k.ticker IS NOT NULL THEN 1 ELSE 0 END AS is_candidate
        FROM imp_claims c CROSS JOIN snap s CROSS JOIN ref r
        LEFT JOIN src q ON q.claim_id = c.claim_id
        LEFT JOIN decay d ON d.claim_id = c.claim_id
        LEFT JOIN links l ON l.claim_id = c.claim_id
        LEFT JOIN pos p ON p.ticker = c.ticker
        LEFT JOIN cand k ON k.ticker = c.ticker""")

    cur.execute("DROP VIEW IF EXISTS imp_claim_provenance_summary")
    cur.execute("""CREATE VIEW imp_claim_provenance_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        m AS (
            SELECT COUNT(*) AS n_claims,
                   COUNT(DISTINCT claim_id) AS n_distinct_claim_ids,
                   COUNT(DISTINCT ticker) AS n_tickers,
                   SUM(has_source_flag) AS n_with_source_flag,
                   SUM(has_url) AS n_with_url,
                   SUM(has_dedupe_key) AS n_with_dedupe_key,
                   SUM(has_text) AS n_with_text,
                   SUM(has_source_row) AS n_with_source_row,
                   SUM(has_lag_days) AS n_with_lag_days,
                   SUM(has_half_life) AS n_with_half_life,
                   SUM(has_expires_at) AS n_with_expires_at,
                   SUM(has_link) AS n_with_link,
                   SUM(has_link_domain) AS n_with_link_domain,
                   SUM(has_supersedes) AS n_with_supersedes,
                   SUM(has_superseded_by) AS n_with_superseded_by,
                   SUM(is_current) AS n_current,
                   SUM(is_iso_section_date) AS n_iso_section_date,
                   SUM(is_iso_published_at) AS n_iso_published_at,
                   SUM(is_iso_collected_at) AS n_iso_collected_at,
                   SUM(is_iso_src_published_at) AS n_iso_src_published_at,
                   SUM(has_source_flag+has_url+has_dedupe_key+has_text+
                       has_source_row+has_link+has_link_domain+has_supersedes+
                       has_superseded_by+is_current+in_plan+is_candidate)
                       AS n_flag_sum,
                   COUNT(age_days) AS n_with_age_days,
                   COUNT(days_after_plan_asof) AS n_with_days_after_plan_asof,
                   COUNT(days_to_expiry_at_plan_asof) AS n_with_days_to_expiry,
                   COUNT(DISTINCT source_domain) AS n_distinct_link_domains,
                   COUNT(DISTINCT firewall_class) AS n_firewall_classes,
                   MIN(lag_days) AS min_lag_days, MAX(lag_days) AS max_lag_days,
                   MIN(age_days) AS min_age_days, MAX(age_days) AS max_age_days,
                   MIN(days_to_expiry_at_plan_asof) AS min_days_to_expiry,
                   MAX(days_to_expiry_at_plan_asof) AS max_days_to_expiry,
                   MIN(section_date) AS min_section_date,
                   MAX(section_date) AS max_section_date,
                   MAX(claim_date) AS claim_date,
                   SUM(in_plan) AS n_in_plan, SUM(is_candidate) AS n_is_candidate
            FROM imp_claim_provenance
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               m.n_claims, m.n_distinct_claim_ids, m.n_tickers,
               m.n_with_source_flag, m.n_with_url, m.n_with_dedupe_key,
               m.n_with_text, m.n_with_source_row, m.n_with_lag_days,
               m.n_with_half_life, m.n_with_expires_at, m.n_with_link,
               m.n_with_link_domain, m.n_with_supersedes,
               m.n_with_superseded_by, m.n_current, m.n_iso_section_date,
               m.n_iso_published_at, m.n_iso_collected_at,
               m.n_iso_src_published_at, m.n_flag_sum, m.n_with_age_days,
               m.n_with_days_after_plan_asof, m.n_with_days_to_expiry,
               m.n_distinct_link_domains, m.n_firewall_classes,
               m.min_lag_days, m.max_lag_days, m.min_age_days, m.max_age_days,
               m.min_days_to_expiry, m.max_days_to_expiry,
               m.min_section_date, m.max_section_date, m.claim_date,
               m.n_in_plan, m.n_is_candidate
        FROM snap s CROSS JOIN m""")

    cur.execute("DROP VIEW IF EXISTS imp_firewall_position_audit")
    cur.execute("""CREATE VIEW imp_firewall_position_audit AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        pos AS (SELECT DISTINCT p.ticker FROM imp_plan_positions p CROSS JOIN snap s),
        prov AS (
            SELECT ticker,
                   COUNT(*) AS n_claims,
                   COUNT(DISTINCT source_domain) AS n_distinct_link_domains,
                   COUNT(DISTINCT source_url) AS n_distinct_urls,
                   SUM(has_url) AS n_with_url,
                   SUM(has_dedupe_key) AS n_with_dedupe_key,
                   SUM(has_source_row) AS n_with_retrieved_at,
                   SUM(has_lag_days) AS n_with_lag_days,
                   SUM(has_expires_at) AS n_with_expires_at,
                   SUM(has_link_domain) AS n_with_link_domain,
                   SUM(is_current) AS n_current,
                   SUM(has_supersedes) AS n_with_supersedes,
                   SUM(has_superseded_by) AS n_with_superseded_by,
                   SUM(CASE WHEN firewall_class='T1_PRIMARY' THEN 1 ELSE 0 END)
                       AS n_t1_class,
                   SUM(CASE WHEN firewall_class='T2_REPORTED' THEN 1 ELSE 0 END)
                       AS n_t2_class,
                   SUM(CASE WHEN link_sizing_eligible=1 THEN 1 ELSE 0 END)
                       AS n_sizing_eligible_links,
                   SUM(CASE WHEN link_has_falsifiable=1 THEN 1 ELSE 0 END)
                       AS n_falsifiable_links,
                   SUM(CASE WHEN link_within_window=1 THEN 1 ELSE 0 END)
                       AS n_within_window_links,
                   COUNT(age_days) AS n_with_age_days,
                   COUNT(days_after_plan_asof) AS n_with_days_after_plan_asof,
                   COUNT(days_to_expiry_at_plan_asof) AS n_with_days_to_expiry,
                   MIN(lag_days) AS min_lag_days, MAX(lag_days) AS max_lag_days,
                   MIN(age_days) AS min_age_days, MAX(age_days) AS max_age_days,
                   MIN(days_to_expiry_at_plan_asof) AS min_days_to_expiry,
                   MAX(days_to_expiry_at_plan_asof) AS max_days_to_expiry
            FROM imp_claim_provenance GROUP BY ticker
        ),
        lk AS (
            SELECT ticker,
                   COUNT(*) AS n_link_rows,
                   COUNT(DISTINCT source_domain) AS n_link_domains,
                   SUM(sizing_eligible) AS n_link_sizing_eligible,
                   SUM(has_falsifiable) AS n_link_falsifiable,
                   SUM(within_window) AS n_link_within_window
            FROM imp_position_claim_links GROUP BY ticker
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               p.ticker,
               COALESCE(v.n_claims,0) AS n_claims,
               COALESCE(v.n_distinct_link_domains,0) AS n_distinct_link_domains,
               COALESCE(v.n_distinct_urls,0) AS n_distinct_urls,
               COALESCE(v.n_with_url,0) AS n_with_url,
               COALESCE(v.n_with_dedupe_key,0) AS n_with_dedupe_key,
               COALESCE(v.n_with_retrieved_at,0) AS n_with_retrieved_at,
               COALESCE(v.n_with_lag_days,0) AS n_with_lag_days,
               COALESCE(v.n_with_expires_at,0) AS n_with_expires_at,
               COALESCE(v.n_with_link_domain,0) AS n_with_link_domain,
               COALESCE(v.n_current,0) AS n_current,
               COALESCE(v.n_with_supersedes,0) AS n_with_supersedes,
               COALESCE(v.n_with_superseded_by,0) AS n_with_superseded_by,
               COALESCE(v.n_t1_class,0) AS n_t1_class,
               COALESCE(v.n_t2_class,0) AS n_t2_class,
               COALESCE(v.n_sizing_eligible_links,0) AS n_sizing_eligible_links,
               COALESCE(v.n_falsifiable_links,0) AS n_falsifiable_links,
               COALESCE(v.n_within_window_links,0) AS n_within_window_links,
               COALESCE(v.n_with_age_days,0) AS n_with_age_days,
               COALESCE(v.n_with_days_after_plan_asof,0)
                   AS n_with_days_after_plan_asof,
               COALESCE(v.n_with_days_to_expiry,0) AS n_with_days_to_expiry,
               v.min_lag_days, v.max_lag_days, v.min_age_days, v.max_age_days,
               v.min_days_to_expiry, v.max_days_to_expiry,
               COALESCE(l.n_link_rows,0) AS n_link_rows,
               COALESCE(l.n_link_domains,0) AS n_link_domains,
               COALESCE(l.n_link_sizing_eligible,0) AS n_link_sizing_eligible,
               COALESCE(l.n_link_falsifiable,0) AS n_link_falsifiable,
               COALESCE(l.n_link_within_window,0) AS n_link_within_window
        FROM snap s CROSS JOIN pos p
        LEFT JOIN prov v ON v.ticker = p.ticker
        LEFT JOIN lk l ON l.ticker = p.ticker""")


def create_step19_views(cur):
    """DB-DEPTH step 19: the DESCRIPTIVE input surface for §7 metric 2's
    "falsifiable-line Brier + hit rate by tier/source/lane — BY SOURCE" over
    ALL 10,214 graded/ungraded tests (not just the 680 step-9 links).

    Three query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof. NO clock-based date('now') /
    CURRENT_DATE: past-due is measured against the DATA-PINNED frozen plan
    asof, and claim_date = MAX ISO section_date. brier and lane stay literal
    NULL (claims carry no probability; note sections are not signed by a
    lane), so nothing is fabricated for the §7 metric's Brier/lane legs.

    The join chain is imp_test_outcomes.claim_key -> imp_claims.dedupe_key
    -> imp_claims.claim_id -> imp_source_claims.claim_id -> source_url, with
    a pure-SQL URL domain extraction that matches the importer's own
    `_source_domain()` helper (verified: 2,489 domains, 0 mismatches). Each
    potentially 1:N leg is collapsed into its OWN DISTINCT CTE (src, ck)
    before the final attribution CTE, so duplicate URLs on one domain can
    never inflate an outcome 3x. The attribution grain is DISTINCT
    (claim_key, source_domain) — a test citing two domains appears once in
    each bucket, and the summary exposes n_attribution_rows vs n_tests so
    that duplication is measurable, never hidden. A LEFT JOIN keeps tests
    with no attributable source in a NULL-domain bucket (no survivorship
    drop). Imp_test_source_attribution carries VERBATIM outcome columns plus
    descriptive ISO/date/completeness facts only.

    NO stance, score, weight, verdict, severity, IC/beta/Sharpe/drawdown,
    correlation, p-value, revalidation policy or invented relationship.
    §4's 'strongest opposing claim', §5 sizing/turnover and §7's Brier /
    net-of-costs grading stay with Claude / the engine / its learner.
    Guardrails (agy Hydrogen design second opinion, checked against
    §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md — files win): DROP VIEW before
    CREATE, snapshot pinning, COALESCE-to-0 on counts only, NULLIF on
    every rate denominator, ISO-shape GLOB before every julianday(),
    negative date differences left visible, no CAST of text to REAL,
    every 1:N leg collapsed in its own CTE.
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"
    # Shared CTE chain: URL -> domain -> (claim_id, domain) ->
    # (dedupe_key, domain). All distinct-collapsed; imp_* objects only.
    PREFIX = """WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        u0 AS (SELECT DISTINCT TRIM(source_url) AS u FROM imp_source_claims
               WHERE NULLIF(TRIM(source_url),'') IS NOT NULL),
        u1 AS (SELECT u, CASE WHEN INSTR(u,'://')>0
                    THEN SUBSTR(u, INSTR(u,'://')+3) ELSE u END AS s FROM u0),
        u2 AS (SELECT u,s, SUBSTR(s,1, CASE WHEN INSTR(s,'/')>0
                    THEN INSTR(s,'/')-1 ELSE LENGTH(s) END) AS h1 FROM u1),
        u3 AS (SELECT u,s,h1, SUBSTR(h1,1, CASE WHEN INSTR(h1,'?')>0
                    THEN INSTR(h1,'?')-1 ELSE LENGTH(h1) END) AS h2 FROM u2),
        u4 AS (SELECT u,s,h1,h2, SUBSTR(h2,1, CASE WHEN INSTR(h2,'#')>0
                    THEN INSTR(h2,'#')-1 ELSE LENGTH(h2) END) AS h3 FROM u3),
        u5 AS (SELECT u,h3, SUBSTR(h3, CASE WHEN INSTR(h3,'@')>0
                    THEN INSTR(h3,'@')+1 ELSE 1 END) AS host FROM u4),
        dom AS (SELECT u, LOWER(CASE WHEN SUBSTR(host,1,4)='www.'
                    THEN SUBSTR(host,5) ELSE host END) AS source_domain FROM u5),
        src AS (SELECT DISTINCT sc.claim_id, d.source_domain
                FROM imp_source_claims sc LEFT JOIN dom d ON d.u = TRIM(sc.source_url)),
        ck AS (SELECT DISTINCT c.dedupe_key, s.source_domain
               FROM imp_claims c LEFT JOIN src s ON s.claim_id = c.claim_id)"""

    cur.execute("DROP VIEW IF EXISTS imp_test_source_attribution")
    cur.execute(f"""CREATE VIEW imp_test_source_attribution AS
        {PREFIX},
        attr AS (SELECT DISTINCT o.claim_key, k.source_domain,
                        o.ticker, o.section_date, o.tier, o.check_date, o.kind,
                        o.status, o.observed, o.band_lo, o.band_hi, o.move_pct,
                        o.prices_to, o.evaluated_at
                 FROM imp_test_outcomes o
                 LEFT JOIN ck k ON k.dedupe_key = o.claim_key),
        ref AS (SELECT MAX(section_date) AS claim_date FROM imp_claims
                WHERE section_date GLOB '{ISO}')
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               r.claim_date,
               a.claim_key, a.ticker, a.section_date, a.tier, a.check_date,
               a.kind, a.status, a.observed, a.band_lo, a.band_hi,
               a.move_pct, a.prices_to, a.evaluated_at,
               a.source_domain,
               CASE WHEN a.source_domain IS NULL THEN 0 ELSE 1 END
                   AS has_source_domain,
               CASE WHEN a.check_date GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_check_date,
               CASE WHEN a.section_date GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_section_date,
               CASE WHEN a.check_date GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(a.check_date,1,10))
                              - julianday(substr(s.asof,1,10)) AS INTEGER)
                    ELSE NULL END AS days_check_from_plan_asof,
               CASE WHEN a.section_date GLOB '{ISO}' AND r.claim_date GLOB '{ISO}'
                    THEN CAST(julianday(substr(r.claim_date,1,10))
                              - julianday(substr(a.section_date,1,10)) AS INTEGER)
                    ELSE NULL END AS age_days
        FROM attr a CROSS JOIN snap s CROSS JOIN ref r""")

    cur.execute("DROP VIEW IF EXISTS imp_calibration_by_source")
    cur.execute(f"""CREATE VIEW imp_calibration_by_source AS
        {PREFIX},
        attr AS (SELECT DISTINCT o.claim_key, k.source_domain, o.ticker,
                        o.check_date, o.kind, o.status
                 FROM imp_test_outcomes o
                 LEFT JOIN ck k ON k.dedupe_key = o.claim_key),
        buckets AS (
            SELECT source_domain,
                   COUNT(*) AS n_tests,
                   COUNT(DISTINCT claim_key) AS n_distinct_claim_keys,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN status='pass' THEN 1 ELSE 0 END) AS n_pass,
                   SUM(CASE WHEN status='fail' THEN 1 ELSE 0 END) AS n_fail,
                   SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS n_pending,
                   SUM(CASE WHEN status='unresolvable' THEN 1 ELSE 0 END)
                       AS n_unresolvable,
                   SUM(CASE WHEN status IN ('pass','fail') THEN 1 ELSE 0 END)
                       AS n_graded,
                   SUM(CASE WHEN kind='price' THEN 1 ELSE 0 END) AS n_price_kind,
                   COUNT(check_date) AS n_with_check_date,
                   SUM(CASE WHEN check_date GLOB '{ISO}' THEN 1 ELSE 0 END)
                       AS n_iso_check_date,
                   SUM(CASE WHEN status IN ('pending','unresolvable')
                             AND check_date GLOB '{ISO}'
                             AND check_date < snap.asof THEN 1 ELSE 0 END)
                       AS n_past_due_at_plan_asof,
                   MIN(check_date) AS min_check_date,
                   MAX(check_date) AS max_check_date
            FROM attr CROSS JOIN snap
            GROUP BY source_domain
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               b.source_domain,
               b.n_tests, b.n_distinct_claim_keys, b.n_distinct_tickers,
               b.n_pass, b.n_fail, b.n_pending, b.n_unresolvable, b.n_graded,
               b.n_price_kind, b.n_with_check_date, b.n_iso_check_date,
               b.n_past_due_at_plan_asof, b.min_check_date, b.max_check_date,
               1.0*b.n_pass/NULLIF(b.n_graded,0) AS hit_rate,
               1.0*(b.n_fail + b.n_past_due_at_plan_asof)/NULLIF(b.n_tests,0)
                   AS miss_rate,
               b.n_fail + b.n_past_due_at_plan_asof AS n_miss_incl_past_due,
               NULL AS brier, NULL AS lane
        FROM buckets b CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_calibration_by_source_summary")
    cur.execute(f"""CREATE VIEW imp_calibration_by_source_summary AS
        {PREFIX},
        attr AS (SELECT DISTINCT o.claim_key, k.source_domain
                 FROM imp_test_outcomes o
                 LEFT JOIN ck k ON k.dedupe_key = o.claim_key),
        m AS (
            SELECT COUNT(*) AS n_attribution_rows,
                   COUNT(DISTINCT claim_key) AS n_distinct_claim_keys,
                   COUNT(DISTINCT source_domain) AS n_domains,
                   COUNT(source_domain) AS n_attributed,
                   SUM(CASE WHEN source_domain IS NULL THEN 1 ELSE 0 END)
                       AS n_unattributed
            FROM attr
        ),
        multi AS (
            SELECT COUNT(*) AS n_multi_domain_claims FROM (
                SELECT claim_key FROM attr
                WHERE source_domain IS NOT NULL
                GROUP BY claim_key HAVING COUNT(*)>1)
        ),
        buck AS (
            SELECT COUNT(*) AS n_buckets, SUM(n_tests) AS sum_bucket_n_tests,
                   SUM(n_graded) AS sum_bucket_n_graded,
                   SUM(CASE WHEN n_graded>0 THEN 1 ELSE 0 END)
                       AS n_domains_with_graded,
                   MIN(n_tests) AS min_bucket_n_tests,
                   MAX(n_tests) AS max_bucket_n_tests
            FROM imp_calibration_by_source
        ),
        tst AS (
            SELECT COUNT(*) AS n_tests,
                   SUM(CASE WHEN status='pass' THEN 1 ELSE 0 END) AS n_pass,
                   SUM(CASE WHEN status='fail' THEN 1 ELSE 0 END) AS n_fail,
                   SUM(CASE WHEN check_date GLOB '{ISO}' THEN 1 ELSE 0 END)
                       AS n_iso_check_date
            FROM imp_test_outcomes
        ),
        ref AS (SELECT MAX(section_date) AS claim_date FROM imp_claims
                WHERE section_date GLOB '{ISO}')
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               r.claim_date,
               m.n_attribution_rows, m.n_distinct_claim_keys, m.n_domains,
               m.n_attributed, m.n_unattributed,
               multi.n_multi_domain_claims,
               buck.n_buckets, buck.sum_bucket_n_tests,
               buck.sum_bucket_n_graded, buck.n_domains_with_graded,
               buck.min_bucket_n_tests, buck.max_bucket_n_tests,
               tst.n_tests, tst.n_pass, tst.n_fail, tst.n_iso_check_date,
               NULL AS brier, NULL AS lane
        FROM snap s CROSS JOIN m CROSS JOIN multi CROSS JOIN buck
        CROSS JOIN tst CROSS JOIN ref r""")


def create_step20_views(cur):
    """DB-DEPTH step 20: the DESCRIPTIVE input surface for §4's "structured
    tests (variable/threshold/horizon/check-date/benchmark)" and §7 metric 2's
    "Brier vs base rate" INPUT, over ALL 10,214 imp_claim_full Falsifiable
    bullets (not just the 680 step-9 links or the 1,790 step-19 source buckets).

    Three query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof, with NO date('now') / CURRENT_DATE:
    age_days uses the DATA-PINNED claim_date (MAX ISO section_date) and
    days_check_from_plan_asof uses the frozen plan asof.

    imp_test_structure is 1:1 with imp_claim_full (LEFT JOIN to a defensive
    1:1 CTE of imp_test_outcomes collapsed by claim_key, so no join fanout).
    It carries VERBATIM outcome columns plus the verbatim `falsifiable_fragment`
    (the raw substring after the 'Falsifiable' marker, cut at the first
    Source:/Sources: marker) for parse-miss auditability, plus five STRUCTURAL
    fields parsed with SQLite-only deterministic string functions (INSTR,
    SUBSTR, TRIM, LOWER, GLOB): `variable`, `threshold_raw`, `horizon_raw`,
    `check_date_raw` (verbatim from imp_test_outcomes), `benchmark_raw`. The
    four parsed fields are a FIXED, ORDERED cue-token vocabulary: the first
    cue literally present in the fragment wins, NULL when nothing matches
    (NULLIF(TRIM()) normalization; no inferred defaults, so an unstated
    benchmark such as SPY is NEVER backfilled). `variable` is a structural
    token (price_move/guidance/revenue/...), NOT a stance, score or verdict.

    imp_test_structure_census is a structural bucket census grouped by
    tier/kind/status and the five has_* presence flags (counts only, no AVG
    rollup, no threshold/verdict flag). imp_test_structure_summary is 1
    structural row exposing grain conservation (n_tests == imp_claim_full
    rows == imp_test_outcomes rows), distinct cue-token counts and a NULL
    brier/base_rate/lane parity — §4's Brier-vs-base-rate scoring, §7 metric
    2's grading, §4's 'strongest opposing claim', §5 sizing/turnover and the
    "expired-unresolved counts as miss" policy stay with Claude / the engine /
    its learner.

    NO stance, score, weight, verdict, severity, IC/beta/Sharpe/drawdown,
    correlation/p-value, Brier value, base-rate value, revalidation policy or
    invented relationship. Guardrails (agy Hydrogen design second opinion,
    checked against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md — files win): DROP VIEW
    before CREATE, imp_*-only references, single-snapshot pinning, 1:1 grain
    with each join leg collapsed in its OWN CTE, zero recoding of outcome
    status, NULL (never ''/0.0) on missing/ambiguous cues, deterministic
    SQLite-only string parsing (no UDFs, no clock), ISO-shape GLOB before
    every julianday(), negative differences left visible, no CAST of text to
    REAL, COALESCE-to-0 on counts only.
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"

    # Fixed, ORDERED cue-token vocabularies. Each entry is a literal string
    # searched in LOWER(fragment); the first hit wins; NULL on no match.
    # `variable` is a structural token, never a stance/score/verdict.
    VARIABLE = """CASE
            WHEN INSTR(lw,'close-to-close')>0 OR INSTR(lw,'price target')>0
                 OR INSTR(lw,'close above')>0 OR INSTR(lw,'break below')>0
                 OR (INSTR(lw,'%')>0 AND (INSTR(lw,'move')>0
                     OR INSTR(lw,'return')>0))
                 THEN 'price_move'
            WHEN INSTR(lw,'guidance')>0 OR INSTR(lw,'outlook')>0
                 OR INSTR(lw,'guide ')>0 THEN 'guidance'
            WHEN INSTR(lw,'revenue')>0 OR INSTR(lw,'bookings')>0
                 OR INSTR(lw,'order intake')>0 OR INSTR(lw,'shipments')>0
                 THEN 'revenue'
            WHEN INSTR(lw,'margin')>0 OR INSTR(lw,'ebitda')>0
                 OR INSTR(lw,'yield')>0 THEN 'margin'
            WHEN INSTR(lw,' eps')>0 OR INSTR(lw,'earnings per share')>0
                 THEN 'eps'
            WHEN INSTR(lw,'10-k')>0 OR INSTR(lw,'10-q')>0
                 OR INSTR(lw,'8-k')>0 OR INSTR(lw,'6-k')>0
                 OR INSTR(lw,'20-f')>0 OR INSTR(lw,'filing')>0
                 OR INSTR(lw,'disclos')>0 THEN 'filing'
            WHEN INSTR(lw,'earnings date')>0 OR INSTR(lw,'results date')>0
                 OR INSTR(lw,'report date')>0 OR INSTR(lw,'report due')>0
                 OR INSTR(lw,'go-live')>0 OR INSTR(lw,'announcing the q')>0
                 THEN 'date_event'
            WHEN INSTR(lw,'partner')>0 OR INSTR(lw,'customer')>0
                 OR INSTR(lw,'contract')>0 OR INSTR(lw,'agreement')>0
                 OR INSTR(lw,'sourcing')>0 OR INSTR(lw,' lta')>0
                 THEN 'relationship'
            WHEN INSTR(lw,'launch')>0 OR INSTR(lw,'product')>0
                 OR INSTR(lw,'deploy')>0 OR INSTR(lw,'sampling')>0
                 OR INSTR(lw,'production')>0 THEN 'product'
            WHEN INSTR(lw,'approval')>0 OR INSTR(lw,'ruling')>0
                 OR INSTR(lw,'hearing')>0 OR INSTR(lw,'settlement')>0
                 OR INSTR(lw,'court')>0 THEN 'legal'
            WHEN INSTR(lw,'rating')>0 OR INSTR(lw,'target')>0
                 OR INSTR(lw,'reiterat')>0 OR INSTR(lw,'upgrade')>0
                 OR INSTR(lw,'downgrade')>0 THEN 'analyst_action'
            WHEN INSTR(lw,'earnings')>0 OR INSTR(lw,'q4 20')>0
                 OR INSTR(lw,'q3 20')>0 OR INSTR(lw,'fy20')>0
                 THEN 'earnings'
            ELSE NULL END"""
    THRESHOLD = """CASE
            WHEN INSTR(lw,'±')>0 THEN '±'
            WHEN INSTR(lw,'band')>0 THEN 'band'
            WHEN INSTR(lw,'%')>0 THEN '%'
            WHEN INSTR(lw,'at least')>0 THEN 'at least'
            WHEN INSTR(lw,'fewer than')>0 THEN 'fewer than'
            WHEN INSTR(lw,'more than')>0 THEN 'more than'
            WHEN INSTR(lw,'above ')>0 THEN 'above'
            WHEN INSTR(lw,'below ')>0 THEN 'below'
            WHEN INSTR(lw,'vs ')>0 THEN 'vs'
            WHEN INSTR(lw,'versus')>0 THEN 'versus'
            WHEN INSTR(frag,'$')>0 THEN '$'
            ELSE NULL END"""
    HORIZON = f"""CASE
            WHEN frag GLOB '*{ISO}' THEN 'ISO_DATE'
            WHEN INSTR(lw,'two quarters')>0 THEN 'two quarters'
            WHEN INSTR(lw,'within')>0 THEN 'within'
            WHEN INSTR(lw,'by 20')>0 THEN 'by YYYY'
            WHEN INSTR(lw,'mid-20')>0 THEN 'mid-YYYY'
            WHEN INSTR(lw,'end of')>0 THEN 'end of'
            WHEN INSTR(lw,'quarter')>0 THEN 'quarter'
            WHEN INSTR(lw,'month')>0 THEN 'month'
            WHEN INSTR(lw,'week')>0 THEN 'week'
            WHEN INSTR(lw,'next print')>0 THEN 'next print'
            WHEN INSTR(lw,'next ')>0 THEN 'next'
            WHEN INSTR(lw,'two-day')>0 THEN 'two-day'
            ELSE NULL END"""
    BENCHMARK = """CASE
            WHEN INSTR(lw,'spy')>0 THEN 'SPY'
            WHEN INSTR(lw,'soxx')>0 THEN 'SOXX'
            WHEN INSTR(lw,'ew-universe')>0 OR INSTR(lw,'ew universe')>0
                 THEN 'EW universe'
            WHEN INSTR(lw,'consensus')>0 THEN 'consensus'
            WHEN INSTR(lw,'base rate')>0 THEN 'base rate'
            WHEN INSTR(lw,'52-week')>0 OR INSTR(lw,'52 week')>0 THEN '52-week'
            WHEN INSTR(lw,'prior close')>0 THEN 'prior close'
            ELSE NULL END"""

    # Shared CTE chain. imp_* objects only. `oc` is the defensive 1:1 collapse
    # of the outcome leg; f0..f4 extract the verbatim Falsifiable fragment and
    # its lowercase twin with SQLite-only string functions (no UDF, no clock).
    PREFIX = f"""WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        ref AS (SELECT MAX(section_date) AS claim_date FROM imp_claims
                WHERE section_date GLOB '{ISO}'),
        oc AS (SELECT claim_key, ticker, section_date, tier, check_date, kind,
                      status, observed, band_lo, band_hi, move_pct, prices_to,
                      evaluated_at FROM imp_test_outcomes GROUP BY claim_key),
        f0 AS (SELECT claim_key, ticker, section_date, tier, full_text,
                      INSTR(full_text,'Falsifiable') AS p
               FROM imp_claim_full),
        f1 AS (SELECT *, CASE WHEN p>0
                    THEN SUBSTR(full_text, p + LENGTH('Falsifiable'))
                    ELSE NULL END AS tail FROM f0),
        f2 AS (SELECT *, INSTR(LOWER(tail),'source:') AS s1,
                      INSTR(LOWER(tail),'sources:') AS s2 FROM f1),
        f3 AS (SELECT *, NULLIF(TRIM(CASE
                    WHEN s1>0 AND (s2=0 OR s1<s2) THEN SUBSTR(tail,1,s1-1)
                    WHEN s2>0 THEN SUBSTR(tail,1,s2-1)
                    ELSE tail END),'') AS frag FROM f2),
        f4 AS (SELECT *, LOWER(frag) AS lw FROM f3)"""

    cur.execute("DROP VIEW IF EXISTS imp_test_structure")
    cur.execute(f"""CREATE VIEW imp_test_structure AS
        {PREFIX},
        parsed AS (
            SELECT f.claim_key, f.ticker, f.section_date, f.tier,
                   f.frag AS falsifiable_fragment,
                   o.check_date, o.kind, o.status, o.observed, o.band_lo,
                   o.band_hi, o.move_pct, o.prices_to, o.evaluated_at,
                   {VARIABLE} AS variable,
                   {THRESHOLD} AS threshold_raw,
                   {HORIZON} AS horizon_raw,
                   {BENCHMARK} AS benchmark_raw
            FROM f4 f LEFT JOIN oc o ON o.claim_key = f.claim_key
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               r.claim_date,
               p.claim_key, p.ticker, p.section_date, p.tier,
               p.falsifiable_fragment,
               p.variable, p.threshold_raw, p.horizon_raw,
               p.check_date AS check_date_raw, p.benchmark_raw,
               p.kind, p.status, p.observed, p.band_lo, p.band_hi,
               p.move_pct, p.prices_to, p.evaluated_at,
               CASE WHEN p.variable IS NULL THEN 0 ELSE 1 END AS has_variable,
               CASE WHEN p.threshold_raw IS NULL THEN 0 ELSE 1 END
                   AS has_threshold,
               CASE WHEN p.horizon_raw IS NULL THEN 0 ELSE 1 END AS has_horizon,
               CASE WHEN p.check_date IS NULL THEN 0 ELSE 1 END
                   AS has_check_date,
               CASE WHEN p.benchmark_raw IS NULL THEN 0 ELSE 1 END
                   AS has_benchmark,
               CASE WHEN p.check_date GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_check_date,
               CASE WHEN p.section_date GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_section_date,
               CASE WHEN p.check_date GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(p.check_date,1,10))
                              - julianday(substr(s.asof,1,10)) AS INTEGER)
                    ELSE NULL END AS days_check_from_plan_asof,
               CASE WHEN p.section_date GLOB '{ISO}' AND r.claim_date GLOB '{ISO}'
                    THEN CAST(julianday(substr(r.claim_date,1,10))
                              - julianday(substr(p.section_date,1,10)) AS INTEGER)
                    ELSE NULL END AS age_days
        FROM parsed p CROSS JOIN snap s CROSS JOIN ref r""")

    cur.execute("DROP VIEW IF EXISTS imp_test_structure_census")
    cur.execute(f"""CREATE VIEW imp_test_structure_census AS
        SELECT plan_sha256, month, plan_asof,
               tier, kind, status,
               has_variable, has_threshold, has_horizon, has_check_date,
               has_benchmark,
               COUNT(*) AS n_tests,
               COUNT(DISTINCT claim_key) AS n_distinct_claim_keys,
               COUNT(DISTINCT variable) AS n_distinct_variables,
               COUNT(DISTINCT threshold_raw) AS n_distinct_thresholds,
               COUNT(DISTINCT horizon_raw) AS n_distinct_horizons,
               COUNT(DISTINCT benchmark_raw) AS n_distinct_benchmarks,
               SUM(CASE WHEN is_iso_check_date=1 THEN 1 ELSE 0 END)
                   AS n_iso_check_date,
               SUM(CASE WHEN check_date_raw IS NOT NULL THEN 1 ELSE 0 END)
                   AS n_with_check_date,
               SUM(CASE WHEN age_days IS NOT NULL THEN 1 ELSE 0 END)
                   AS n_with_age,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM imp_test_structure
        GROUP BY plan_sha256, month, plan_asof, tier, kind, status,
                 has_variable, has_threshold, has_horizon, has_check_date,
                 has_benchmark""")

    cur.execute("DROP VIEW IF EXISTS imp_test_structure_summary")
    cur.execute(f"""CREATE VIEW imp_test_structure_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        ref AS (SELECT MAX(section_date) AS claim_date FROM imp_claims
                WHERE section_date GLOB '{ISO}'),
        m AS (
            SELECT COUNT(*) AS n_tests,
                   COUNT(DISTINCT claim_key) AS n_distinct_claim_keys,
                   COUNT(DISTINCT plan_sha256) AS n_plan_sha256,
                   SUM(has_variable) AS n_with_variable,
                   SUM(has_threshold) AS n_with_threshold,
                   SUM(has_horizon) AS n_with_horizon,
                   SUM(has_check_date) AS n_with_check_date,
                   SUM(has_benchmark) AS n_with_benchmark,
                   COUNT(falsifiable_fragment) AS n_with_fragment,
                   COUNT(DISTINCT variable) AS n_distinct_variables,
                   COUNT(DISTINCT threshold_raw) AS n_distinct_thresholds,
                   COUNT(DISTINCT horizon_raw) AS n_distinct_horizons,
                   COUNT(DISTINCT benchmark_raw) AS n_distinct_benchmarks,
                   SUM(CASE WHEN is_iso_check_date=1 THEN 1 ELSE 0 END)
                       AS n_iso_check_date,
                   SUM(CASE WHEN check_date_raw IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_check_date_raw,
                   SUM(CASE WHEN age_days IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_age
            FROM imp_test_structure
        ),
        b AS (
            SELECT COUNT(*) AS n_buckets,
                   SUM(n_tests) AS sum_bucket_n_tests,
                   MIN(n_tests) AS min_bucket_n_tests,
                   MAX(n_tests) AS max_bucket_n_tests
            FROM imp_test_structure_census
        ),
        cf AS (SELECT COUNT(*) AS n_full_bullets,
                      COUNT(DISTINCT claim_key) AS n_full_keys
               FROM imp_claim_full),
        co AS (SELECT COUNT(*) AS n_outcomes FROM imp_test_outcomes)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               r.claim_date,
               m.n_tests, m.n_distinct_claim_keys, m.n_plan_sha256,
               m.n_with_variable, m.n_with_threshold, m.n_with_horizon,
               m.n_with_check_date, m.n_with_benchmark, m.n_with_fragment,
               m.n_distinct_variables, m.n_distinct_thresholds,
               m.n_distinct_horizons, m.n_distinct_benchmarks,
               m.n_iso_check_date, m.n_with_check_date_raw, m.n_with_age,
               b.n_buckets, b.sum_bucket_n_tests, b.min_bucket_n_tests,
               b.max_bucket_n_tests,
               cf.n_full_bullets, cf.n_full_keys, co.n_outcomes,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM snap s CROSS JOIN ref r CROSS JOIN m CROSS JOIN b
        CROSS JOIN cf CROSS JOIN co""")


def create_step21_views(cur):
    """DB-DEPTH step 21: the DESCRIPTIVE input surface for §7 metric 2's
    'falsifiable-line hit rate BY TIER' and §4's 'structured tests scored by
    Brier vs base rate' INPUT, at step 20's PARSED STRUCTURAL-TOKEN grain.

    Step 19 gave the same calibration BY SOURCE DOMAIN; step 20 parsed the
    tokens (variable/threshold/horizon/check-date/benchmark) but its census
    carried counts only. Step 21 closes the loop: one query-time ledger view,
    imp_calibration_by_structure, that emits one bucket per (structure_dim,
    structure_token) across 8 dimensions (all/tier/kind/status/variable/
    threshold/horizon/benchmark) plus a per-dimension conservation view and a
    1-row structural summary. Each bucket carries VERBATIM structural counts
    and OBSERVED hit_rate/miss_rate (1.0*pass/NULLIF(graded,0)) — descriptive,
    NOT a verdict. brier, base_rate and lane stay literal NULL (claims carry no
    probability; note sections are not lane-signed; §4's Brier-vs-base-rate
    SCORING and §7's Brier grading stay with Claude / the engine / its learner).

    Views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof. NO date('now')/CURRENT_DATE:
    past-due is measured against the DATA-PINNED frozen plan asof (reusing
    step 20's days_check_from_plan_asof), negative differences left visible.
    The `tagged` CTE is a UNION ALL of 1:1 per-row dimension tags from
    imp_test_structure (itself 1:1 with imp_claim_full / imp_test_outcomes),
    so there is NO 1:N join and no Cartesian fanout; the snap/corpus legs are
    each collapsed to one row in their OWN CTE. Missing parsed tokens stay NULL
    (the NULL-token bucket IS the parse-miss census), never ''/'NONE'/0.0.
    SUM(CASE...ELSE 0 END) is a count, the only 0-default; no COALESCE-to-0
    on any value/date/token. NULLIF on every rate denominator. ISO-shape GLOB
    guards the check-date census column; no julianday() is recomputed here
    (step 20 already guarded days_check_from_plan_asof). No CAST of text to
    REAL, UNION ALL (never UNION), DROP VIEW before CREATE.

    NO stance, score, weight, verdict, severity, IC/beta/Sharpe/drawdown,
    correlation/p-value, Brier VALUE, base-rate VALUE, revalidation or
    half-life policy, churn/cost-drag, or invented relationship. §4's
    'strongest opposing claim', §5 sizing/turnover and §7's Brier /
    net-of-costs grading stay with Claude / the engine / its learner.
    Guardrails (agy Hydrogen design second opinion, checked against
    §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md — files win): complete the step-20
    loop, no multi-snapshot dependency, imp_*-only, snapshot pinning,
    descriptive-only rates with NULLIF, literal NULL parity columns,
    conservation over all 10,214 tests (no rows dropped by an inner join).
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"

    # 1:1 row tags: each test appears once per dimension. `tok` is the parsed
    # structural token (NULL = parse miss, kept visible as its own bucket).
    DIMS = [
        ("all", "NULL"),
        ("tier", "tier"),
        ("kind", "kind"),
        ("status", "status"),
        ("variable", "variable"),
        ("threshold", "threshold_raw"),
        ("horizon", "horizon_raw"),
        ("benchmark", "benchmark_raw"),
    ]
    tagged = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS structure_dim, %s AS structure_token, "
        "claim_key, ticker, status, kind, check_date_raw, is_iso_check_date, "
        "days_check_from_plan_asof FROM imp_test_structure" % (dim, tok)
        for dim, tok in DIMS
    )

    cur.execute("DROP VIEW IF EXISTS imp_calibration_by_structure")
    cur.execute(f"""CREATE VIEW imp_calibration_by_structure AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        tagged AS (
{tagged}
        ),
        agg AS (
            SELECT structure_dim, structure_token,
                   COUNT(*) AS n_tests,
                   COUNT(DISTINCT claim_key) AS n_distinct_claim_keys,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN status='pass' THEN 1 ELSE 0 END) AS n_pass,
                   SUM(CASE WHEN status='fail' THEN 1 ELSE 0 END) AS n_fail,
                   SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS n_pending,
                   SUM(CASE WHEN status='unresolvable' THEN 1 ELSE 0 END)
                       AS n_unresolvable,
                   SUM(CASE WHEN status IN ('pass','fail') THEN 1 ELSE 0 END)
                       AS n_graded,
                   SUM(CASE WHEN kind='price' THEN 1 ELSE 0 END) AS n_price_kind,
                   SUM(CASE WHEN check_date_raw IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_check_date,
                   SUM(CASE WHEN is_iso_check_date=1 THEN 1 ELSE 0 END)
                       AS n_iso_check_date,
                   SUM(CASE WHEN days_check_from_plan_asof < 0 THEN 1 ELSE 0 END)
                       AS n_past_due_at_plan_asof,
                   SUM(CASE WHEN check_date_raw GLOB '{ISO}' THEN 1 ELSE 0 END)
                       AS n_check_date_iso_shape,
                   MIN(check_date_raw) AS min_check_date,
                   MAX(check_date_raw) AS max_check_date
            FROM tagged GROUP BY structure_dim, structure_token
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.structure_dim, a.structure_token,
               a.n_tests, a.n_distinct_claim_keys, a.n_distinct_tickers,
               a.n_pass, a.n_fail, a.n_pending, a.n_unresolvable, a.n_graded,
               a.n_price_kind, a.n_with_check_date, a.n_iso_check_date,
               a.n_past_due_at_plan_asof, a.n_check_date_iso_shape,
               a.min_check_date, a.max_check_date,
               1.0*a.n_pass/NULLIF(a.n_graded,0) AS hit_rate,
               1.0*a.n_fail/NULLIF(a.n_graded,0) AS miss_rate,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM agg a CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_calibration_by_structure_conservation")
    cur.execute("""CREATE VIEW imp_calibration_by_structure_conservation AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        d AS (
            SELECT structure_dim, COUNT(*) AS n_buckets,
                   SUM(n_tests) AS sum_n_tests, SUM(n_graded) AS sum_n_graded,
                   SUM(n_pass) AS sum_n_pass, SUM(n_fail) AS sum_n_fail,
                   MIN(n_tests) AS min_bucket_n_tests,
                   MAX(n_tests) AS max_bucket_n_tests,
                   SUM(CASE WHEN n_graded>0 THEN 1 ELSE 0 END)
                       AS n_buckets_with_graded,
                   SUM(CASE WHEN structure_token IS NULL THEN 1 ELSE 0 END)
                       AS n_null_token_buckets
            FROM imp_calibration_by_structure GROUP BY structure_dim
        ),
        corpus AS (SELECT COUNT(*) AS n_tests,
                          SUM(CASE WHEN status IN ('pass','fail') THEN 1
                                   ELSE 0 END) AS n_graded,
                          SUM(CASE WHEN status='pass' THEN 1 ELSE 0 END)
                              AS n_pass,
                          SUM(CASE WHEN status='fail' THEN 1 ELSE 0 END)
                              AS n_fail
                   FROM imp_test_structure)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               d.structure_dim, d.n_buckets, d.sum_n_tests, d.sum_n_graded,
               d.sum_n_pass, d.sum_n_fail, d.min_bucket_n_tests,
               d.max_bucket_n_tests, d.n_buckets_with_graded,
               d.n_null_token_buckets,
               c.n_tests AS corpus_n_tests, c.n_graded AS corpus_n_graded,
               c.n_pass AS corpus_n_pass, c.n_fail AS corpus_n_fail,
               d.sum_n_tests - c.n_tests AS tests_delta,
               d.sum_n_graded - c.n_graded AS graded_delta,
               d.sum_n_pass - c.n_pass AS pass_delta,
               d.sum_n_fail - c.n_fail AS fail_delta,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM d CROSS JOIN corpus c CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_calibration_by_structure_summary")
    cur.execute("""CREATE VIEW imp_calibration_by_structure_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        b AS (SELECT COUNT(*) AS n_buckets,
                     COUNT(DISTINCT structure_dim) AS n_structure_dims,
                     SUM(CASE WHEN n_graded>0 THEN 1 ELSE 0 END)
                         AS n_buckets_with_graded,
                     SUM(CASE WHEN structure_token IS NULL THEN 1 ELSE 0 END)
                         AS n_null_token_buckets,
                     SUM(CASE WHEN hit_rate IS NOT NULL THEN 1 ELSE 0 END)
                         AS n_buckets_with_hit_rate
              FROM imp_calibration_by_structure),
        cv AS (SELECT COUNT(*) AS n_conservation_dims,
                      SUM(CASE WHEN tests_delta=0 AND graded_delta=0
                                    AND pass_delta=0 AND fail_delta=0
                               THEN 1 ELSE 0 END) AS n_dims_conserved,
                      SUM(sum_n_tests) AS sum_all_dim_tests,
                      MIN(sum_n_tests) AS min_dim_sum_n_tests,
                      MAX(sum_n_tests) AS max_dim_sum_n_tests
               FROM imp_calibration_by_structure_conservation),
        corpus AS (SELECT COUNT(*) AS n_tests,
                          SUM(CASE WHEN status IN ('pass','fail') THEN 1
                                   ELSE 0 END) AS n_graded,
                          SUM(CASE WHEN status='pass' THEN 1 ELSE 0 END)
                              AS n_pass,
                          SUM(CASE WHEN status='fail' THEN 1 ELSE 0 END)
                              AS n_fail
                   FROM imp_test_structure)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               b.n_buckets, b.n_structure_dims, b.n_buckets_with_graded,
               b.n_null_token_buckets, b.n_buckets_with_hit_rate,
               cv.n_conservation_dims, cv.n_dims_conserved,
               cv.sum_all_dim_tests, cv.min_dim_sum_n_tests,
               cv.max_dim_sum_n_tests,
               c.n_tests AS corpus_n_tests, c.n_graded AS corpus_n_graded,
               c.n_pass AS corpus_n_pass, c.n_fail AS corpus_n_fail,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM b CROSS JOIN cv CROSS JOIN corpus c CROSS JOIN snap s""")


def create_step22_views(cur):
    """DB-DEPTH step 22: the DESCRIPTIVE input surface pairing each frozen
    position's forecast_1m (and its v6 per-question forecast probabilities)
    with the realized gross OOS window -- §7's 'forecast vs realized' INPUT,
    NOT the grading.

    imp_position_forecast_vs_oos: (plan_sha256, ticker) grain, 1:1 with the
    12 frozen positions. VERBATIM forecast_1m fields (json_extract on the
    numeric JSON literals -> REAL/INTEGER, never CAST of text to REAL),
    verbatim v6 forecast_gap_raw / hold_band from imp_plan_forecasts, verbatim
    realized OOS endpoints/return/bars from imp_oos_window, and SPY /
    point-in-time EW-universe returns + oos_trading_days from imp_oos_benchmarks
    in a 1-row CTE. excess_vs_spy / excess_vs_ew_universe are plain arithmetic
    differences of simple returns (NULL when either leg NULL), matching step 16.

    imp_position_v6_question_vs_oos: (plan_sha256, ticker, question_key) grain,
    one row per (position, v6 question). Built as a UNION ALL of a FIXED
    ORDERED 6-key vocabulary over imp_plan_forecasts.forecast_json (no
    json_each, so every FROM/JOIN references imp_* objects ONLY); a question
    absent for a position is filtered out, never backfilled. p_pool / q_value
    are verbatim. The OOS and benchmark legs are collapsed into their OWN CTEs
    so the 1:N question rows cannot fan out.

    imp_position_forecast_vs_oos_summary: 1 structural row of counts/extremes
    (no AVG rollup, no verdict).

    Views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof. NO date('now')/CURRENT_DATE (the
    window dates come from the data-pinned imp_oos_window). NULL stays NULL,
    never 0.0/''; SUM(CASE...ELSE 0 END) in the summary is a count (the only
    0-default); NULLIF not needed (no division); no COALESCE anywhere; no CAST
    of text to REAL; DROP VIEW before CREATE; UNION ALL not UNION.
    brier/base_rate/lane stay LITERAL NULL parity columns (family convention
    from steps 19-21): §7's interval-coverage, pinball-loss and Brier GRADING,
    and §4's expired-unresolved-as-miss, stay with Claude / the engine /
    <month>.books.json.

    NO in_p10_p90 flag, forecast_error, beat_spy_flag, brier_term, pinball,
    interval_coverage, hit/miss/pass/fail/grade, stance, score, weight,
    verdict, severity, IC/correlation/p-value, beta, Sharpe, drawdown,
    revalidation/half-life policy, churn/cost-drag/turnover, or invented
    relationship. §4's 'strongest opposing claim' and §5 sizing/turnover stay
    with Claude / the engine / its learner.
    Guardrails (agy Hydrogen design 2nd opinion, ranked #1 2026-12-15, checked
    against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md -- files win): separate the
    1:1 forecast_1m grain from the 1:N v6-question grain, every leg in its OWN
    CTE, LEFT JOIN on exact grain keys, missing values NULL not 0, no derived
    grading column, imp_*-only, snapshot pinning.
    """
    VOCAB = ["ret_up", "beat_spy", "tail_up", "tail_dn", "pt_rev_up", "eps_beat"]
    qlegs = "\n            UNION ALL\n".join(
        "            SELECT ticker, '%s' AS question_key, "
        "json_extract(forecast_json, '$.%s.p_pool') AS p_pool, "
        "json_extract(forecast_json, '$.%s.q') AS q_value "
        "FROM imp_plan_forecasts" % (k, k, k)
        for k in VOCAB)

    cur.execute("DROP VIEW IF EXISTS imp_position_forecast_vs_oos")
    cur.execute("""CREATE VIEW imp_position_forecast_vs_oos AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        pos AS (SELECT ticker FROM imp_plan_positions),
        f1m AS (
            SELECT ticker,
                   json_extract(forecast_1m_json, '$.exp_return_pct')
                       AS exp_return_pct,
                   json_extract(forecast_1m_json, '$.p10_pct') AS p10_pct,
                   json_extract(forecast_1m_json, '$.p90_pct') AS p90_pct,
                   json_extract(forecast_1m_json, '$.p_beat_spy')
                       AS p_beat_spy,
                   json_extract(forecast_1m_json, '$.momentum_decile')
                       AS momentum_decile,
                   json_extract(forecast_1m_json, '$.method')
                       AS forecast_method
            FROM imp_plan_positions
        ),
        v6 AS (SELECT ticker, forecast_gap_raw, hold_band
               FROM imp_plan_forecasts),
        oos AS (SELECT ticker, asof_price_date, asof_close, last_price_date,
                       last_close, oos_return, n_oos_bars
                FROM imp_oos_window),
        bm AS (
            SELECT MAX(CASE WHEN series='SPY' THEN oos_return END)
                       AS spy_return,
                   MAX(CASE WHEN series='EW_UNIVERSE_PIT' THEN oos_return END)
                       AS ew_universe_return,
                   MAX(oos_trading_days) AS oos_trading_days
            FROM imp_oos_benchmarks
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               p.ticker,
               f.exp_return_pct, f.p10_pct, f.p90_pct, f.p_beat_spy,
               f.momentum_decile, f.forecast_method,
               v.forecast_gap_raw, v.hold_band,
               o.asof_price_date, o.asof_close, o.last_price_date, o.last_close,
               o.oos_return, o.n_oos_bars,
               b.spy_return, b.ew_universe_return, b.oos_trading_days,
               o.oos_return - b.spy_return AS excess_vs_spy,
               o.oos_return - b.ew_universe_return AS excess_vs_ew_universe,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM pos p
        LEFT JOIN f1m f ON f.ticker = p.ticker
        LEFT JOIN v6 v ON v.ticker = p.ticker
        LEFT JOIN oos o ON o.ticker = p.ticker
        CROSS JOIN bm b CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_position_v6_question_vs_oos")
    cur.execute(f"""CREATE VIEW imp_position_v6_question_vs_oos AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        q AS (
{qlegs}
        ),
        qrows AS (SELECT ticker, question_key, p_pool, q_value FROM q
                  WHERE p_pool IS NOT NULL OR q_value IS NOT NULL),
        oos AS (SELECT ticker, asof_price_date, last_price_date, oos_return,
                       n_oos_bars FROM imp_oos_window),
        bm AS (
            SELECT MAX(CASE WHEN series='SPY' THEN oos_return END)
                       AS spy_return,
                   MAX(CASE WHEN series='EW_UNIVERSE_PIT' THEN oos_return END)
                       AS ew_universe_return,
                   MAX(oos_trading_days) AS oos_trading_days
            FROM imp_oos_benchmarks
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               q.ticker, q.question_key, q.p_pool, q.q_value,
               o.asof_price_date, o.last_price_date, o.oos_return,
               o.n_oos_bars,
               b.spy_return, b.ew_universe_return, b.oos_trading_days,
               o.oos_return - b.spy_return AS excess_vs_spy,
               o.oos_return - b.ew_universe_return AS excess_vs_ew_universe,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM qrows q
        LEFT JOIN oos o ON o.ticker = q.ticker
        CROSS JOIN bm b CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_position_forecast_vs_oos_summary")
    cur.execute("""CREATE VIEW imp_position_forecast_vs_oos_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        p AS (
            SELECT COUNT(*) AS n_positions,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN exp_return_pct IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_exp_return,
                   SUM(CASE WHEN p10_pct IS NOT NULL
                                 AND p90_pct IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_interval,
                   SUM(CASE WHEN p_beat_spy IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_p_beat_spy,
                   SUM(CASE WHEN forecast_gap_raw IS NOT NULL
                                 THEN 1 ELSE 0 END) AS n_with_gap,
                   SUM(CASE WHEN hold_band = 1 THEN 1 ELSE 0 END)
                       AS n_hold_band,
                   SUM(CASE WHEN oos_return IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_oos_return,
                   MIN(oos_trading_days) AS min_oos_trading_days,
                   MAX(oos_trading_days) AS max_oos_trading_days
            FROM imp_position_forecast_vs_oos
        ),
        q AS (
            SELECT COUNT(*) AS n_question_rows,
                   COUNT(DISTINCT question_key) AS n_question_keys,
                   COUNT(DISTINCT ticker) AS n_tickers_with_questions,
                   SUM(CASE WHEN p_pool IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_p_pool,
                   SUM(CASE WHEN q_value IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_q_value
            FROM imp_position_v6_question_vs_oos
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               p.n_positions, p.n_distinct_tickers, p.n_with_exp_return,
               p.n_with_interval, p.n_with_p_beat_spy, p.n_with_gap,
               p.n_hold_band, p.n_with_oos_return,
               p.min_oos_trading_days, p.max_oos_trading_days,
               q.n_question_rows, q.n_question_keys,
               q.n_tickers_with_questions, q.n_with_p_pool, q.n_with_q_value,
               NULL AS brier, NULL AS base_rate, NULL AS lane
        FROM p CROSS JOIN q CROSS JOIN snap s""")


def create_step23_views(cur):
    """DB-DEPTH step 23: the DESCRIPTIVE input surface for §4's "tickers —
    temporal membership (valid_from/to, removed_at, reason). The negative set
    is kept forever" and §8's universe coverage / in-plan flags.

    Step 6 built the imp_membership table (412 rows: 405 live + 7 retired)
    and the live-only imp_membership_current view; step 13's
    imp_coverage_reconciliation is keyed on the 405 LIVE names with
    claim/graph/price COVERAGE counts; steps 15's PIT benchmark legs read
    imp_membership_current. NO existing view exposes the FULL membership
    lifecycle including the retired negative set, its wave/valid-from
    history, removed_reason, or validity duration. Step 23 fills that gap at
    query time with three views over imp_* objects ONLY:

    imp_membership_lifecycle: 1:1 with imp_membership (all 412 rows).
      VERBATIM membership metadata (ticker, valid_from, valid_to,
      membership, source_wave, removed_reason) + purely descriptive
      temporal/completeness facts: is_iso_*/has_* booleans,
      days_valid_from_to_plan_asof, days_plan_asof_to_valid_to and
      duration_days (ISO-GLOB guarded julianday differences, negative
      differences left visible), is_active_at_plan_asof (descriptive
      point-in-time VALIDITY at the DATA-PINNED frozen plan asof, the step-15
      convention: valid_from<=asof AND (valid_to IS NULL OR valid_to>asof)),
      and in_plan / is_candidate flags from DISTINCT-ticker CTEs.

    imp_membership_lifecycle_census: one bucket per (structure_dim,
      structure_token) over a FIXED ORDERED 9-dim vocabulary, built as a
      UNION ALL of 1:1 per-row dimension tags from imp_membership_lifecycle
      so there is NO 1:N join/fanout; NULL-token bucket IS the
      missing-value census (never ''/'NONE'/0.0). Structural counts only.

    imp_membership_lifecycle_conservation: 9 per-dim rows with signed
      deltas vs the corpus (every dim's sum_n_rows == 412).

    imp_membership_lifecycle_summary: 1 structural row of counts/extremes
      (no AVG rollup, no verdict).

    NO stance, score, weight, verdict, severity, retirement/revalidation
    policy, decayed strength, staleness, IC/beta/Sharpe/drawdown,
    correlation/p-value, churn/cost-drag/turnover or invented relationship.
    §4's 'strongest opposing claim', §5 sizing/turnover and §7's grading
    stay with Claude / the engine / its learner; membership flags come from
    existing imp_* tables, never a new relationship. is_active_at_plan_asof
    is PIT validity, NOT a current-status filter or a keep/retire decision.

    Guardrails (agy Hydrogen design 2nd opinion 2026-12-16, checked against
    §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md -- files win; its top pick,
    a position_claims SUPPORTS/OPPOSES/RISK role census, was REJECTED because
    no such table/column exists -- step 9 deliberately did not invent stance):
    query-time views over imp_* ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof, NEVER date('now')/CURRENT_DATE;
    ISO GLOB before every julianday(); NULLIF(TRIM()) normalization with NULL
    (never 0.0/'') for missing metadata; negative differences left visible;
    every 1:N leg in its OWN CTE with DISTINCT-ticker CTEs; COALESCE-to-0 on
    counts only (SUM(CASE...ELSE 0 END)); no CAST of text to REAL;
    DROP VIEW before CREATE; UNION ALL not UNION; brier/base_rate/lane stay
    OUT (parity with the step-13..18 descriptive surfaces).
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"

    cur.execute("DROP VIEW IF EXISTS imp_membership_lifecycle")
    cur.execute(f"""CREATE VIEW imp_membership_lifecycle AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        base AS (
            SELECT m.*,
                   NULLIF(TRIM(m.valid_from), '') AS vf,
                   NULLIF(TRIM(m.valid_to), '') AS vt,
                   NULLIF(TRIM(m.membership), '') AS mem,
                   NULLIF(TRIM(m.source_wave), '') AS wave,
                   NULLIF(TRIM(m.removed_reason), '') AS reason
            FROM imp_membership m
        ),
        pos AS (SELECT DISTINCT p.ticker FROM imp_plan_positions p CROSS JOIN snap s),
        cand AS (SELECT DISTINCT c.ticker FROM imp_plan_candidates c CROSS JOIN snap s)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               b.ticker, b.valid_from, b.valid_to, b.membership,
               b.source_wave, b.removed_reason,
               CASE WHEN b.vf GLOB '{ISO}' THEN 1 ELSE 0 END AS is_iso_valid_from,
               CASE WHEN b.vt GLOB '{ISO}' THEN 1 ELSE 0 END AS is_iso_valid_to,
               CASE WHEN b.vf IS NULL THEN 0 ELSE 1 END AS has_valid_from,
               CASE WHEN b.vt IS NULL THEN 0 ELSE 1 END AS has_valid_to,
               CASE WHEN b.wave IS NULL THEN 0 ELSE 1 END AS has_source_wave,
               CASE WHEN b.reason IS NULL THEN 0 ELSE 1 END AS has_removed_reason,
               CASE WHEN b.vf GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(s.asof,1,10))
                              - julianday(substr(b.vf,1,10)) AS INTEGER)
                    ELSE NULL END AS days_valid_from_to_plan_asof,
               CASE WHEN b.vt GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(b.vt,1,10))
                              - julianday(substr(s.asof,1,10)) AS INTEGER)
                    ELSE NULL END AS days_plan_asof_to_valid_to,
               CASE WHEN b.vf GLOB '{ISO}' AND b.vt GLOB '{ISO}'
                    THEN CAST(julianday(substr(b.vt,1,10))
                              - julianday(substr(b.vf,1,10)) AS INTEGER)
                    ELSE NULL END AS duration_days,
               CASE WHEN b.vf GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                         AND substr(b.vf,1,10) <= substr(s.asof,1,10)
                         AND (b.vt IS NULL OR (b.vt GLOB '{ISO}'
                              AND substr(b.vt,1,10) > substr(s.asof,1,10)))
                    THEN 1 ELSE 0 END AS is_active_at_plan_asof,
               CASE WHEN p.ticker IS NOT NULL THEN 1 ELSE 0 END AS in_plan,
               CASE WHEN c.ticker IS NOT NULL THEN 1 ELSE 0 END AS is_candidate
        FROM base b CROSS JOIN snap s
        LEFT JOIN pos p ON p.ticker = b.ticker
        LEFT JOIN cand c ON c.ticker = b.ticker""")

    # 1:1 row tags: each membership row appears once per dimension. The token
    # is NULL when the metadata is missing (kept visible as its own bucket).
    DIMS = [
        ("all", "'all'"),
        ("membership", "NULLIF(TRIM(membership),'')"),
        ("source_wave", "NULLIF(TRIM(source_wave),'')"),
        ("valid_from", "NULLIF(TRIM(valid_from),'')"),
        ("valid_to", "NULLIF(TRIM(valid_to),'')"),
        ("is_active_at_plan_asof", "CAST(is_active_at_plan_asof AS TEXT)"),
        ("has_removed_reason", "CAST(has_removed_reason AS TEXT)"),
        ("in_plan", "CAST(in_plan AS TEXT)"),
        ("is_candidate", "CAST(is_candidate AS TEXT)"),
    ]
    tagged = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS structure_dim, %s AS structure_token, "
        "ticker, valid_from, has_valid_to, has_removed_reason, "
        "is_active_at_plan_asof, in_plan, is_candidate, duration_days "
        "FROM imp_membership_lifecycle" % (dim, tok)
        for dim, tok in DIMS)

    cur.execute("DROP VIEW IF EXISTS imp_membership_lifecycle_census")
    cur.execute(f"""CREATE VIEW imp_membership_lifecycle_census AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        tagged AS (
{tagged}
        ),
        agg AS (
            SELECT structure_dim, structure_token,
                   COUNT(*) AS n_rows,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN has_valid_to=1 THEN 1 ELSE 0 END) AS n_ended,
                   SUM(CASE WHEN has_removed_reason=1 THEN 1 ELSE 0 END)
                       AS n_with_removed_reason,
                   SUM(CASE WHEN is_active_at_plan_asof=1 THEN 1 ELSE 0 END)
                       AS n_active_at_plan_asof,
                   SUM(CASE WHEN in_plan=1 THEN 1 ELSE 0 END) AS n_in_plan,
                   SUM(CASE WHEN is_candidate=1 THEN 1 ELSE 0 END)
                       AS n_is_candidate,
                   SUM(CASE WHEN duration_days IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_duration,
                   MIN(valid_from) AS min_valid_from,
                   MAX(valid_from) AS max_valid_from
            FROM tagged GROUP BY structure_dim, structure_token
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.structure_dim, a.structure_token,
               a.n_rows, a.n_distinct_tickers, a.n_ended,
               a.n_with_removed_reason, a.n_active_at_plan_asof,
               a.n_in_plan, a.n_is_candidate, a.n_with_duration,
               a.min_valid_from, a.max_valid_from
        FROM agg a CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_membership_lifecycle_conservation")
    cur.execute("""CREATE VIEW imp_membership_lifecycle_conservation AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        d AS (
            SELECT structure_dim, COUNT(*) AS n_buckets,
                   SUM(n_rows) AS sum_n_rows,
                   MIN(n_rows) AS min_bucket_n_rows,
                   MAX(n_rows) AS max_bucket_n_rows,
                   SUM(CASE WHEN structure_token IS NULL THEN 1 ELSE 0 END)
                       AS n_null_token_buckets
            FROM imp_membership_lifecycle_census GROUP BY structure_dim
        ),
        corpus AS (SELECT COUNT(*) AS n_rows FROM imp_membership_lifecycle)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               d.structure_dim, d.n_buckets, d.sum_n_rows,
               d.min_bucket_n_rows, d.max_bucket_n_rows,
               d.n_null_token_buckets,
               c.n_rows AS corpus_n_rows,
               d.sum_n_rows - c.n_rows AS rows_delta
        FROM d CROSS JOIN corpus c CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_membership_lifecycle_summary")
    cur.execute("""CREATE VIEW imp_membership_lifecycle_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        l AS (
            SELECT COUNT(*) AS n_membership_rows,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN is_active_at_plan_asof=1 THEN 1 ELSE 0 END)
                       AS n_active_at_plan_asof,
                   SUM(CASE WHEN has_valid_to=1 THEN 1 ELSE 0 END) AS n_ended,
                   SUM(CASE WHEN has_removed_reason=1 THEN 1 ELSE 0 END)
                       AS n_with_removed_reason,
                   SUM(CASE WHEN membership='seed' THEN 1 ELSE 0 END)
                       AS n_seed,
                   SUM(CASE WHEN membership='wave' THEN 1 ELSE 0 END)
                       AS n_wave,
                   SUM(CASE WHEN membership='retired' THEN 1 ELSE 0 END)
                       AS n_retired,
                   COUNT(DISTINCT source_wave) AS n_distinct_source_waves,
                   COUNT(DISTINCT valid_from) AS n_distinct_valid_from,
                   MIN(valid_from) AS min_valid_from,
                   MAX(valid_from) AS max_valid_from,
                   SUM(CASE WHEN is_iso_valid_from=1 THEN 1 ELSE 0 END)
                       AS n_iso_valid_from,
                   SUM(CASE WHEN is_iso_valid_to=1 THEN 1 ELSE 0 END)
                       AS n_iso_valid_to,
                   SUM(CASE WHEN duration_days IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_with_duration,
                   SUM(CASE WHEN in_plan=1 THEN 1 ELSE 0 END) AS n_in_plan,
                   SUM(CASE WHEN is_candidate=1 THEN 1 ELSE 0 END)
                       AS n_is_candidate
            FROM imp_membership_lifecycle
        ),
        b AS (SELECT COUNT(*) AS n_census_buckets,
                     COUNT(DISTINCT structure_dim) AS n_census_dims
              FROM imp_membership_lifecycle_census),
        v AS (SELECT COUNT(*) AS n_conservation_dims,
                     SUM(CASE WHEN rows_delta=0 THEN 1 ELSE 0 END)
                         AS n_dims_conserved
              FROM imp_membership_lifecycle_conservation)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               l.n_membership_rows, l.n_distinct_tickers,
               l.n_active_at_plan_asof, l.n_ended,
               l.n_with_removed_reason, l.n_seed, l.n_wave, l.n_retired,
               l.n_distinct_source_waves, l.n_distinct_valid_from,
               l.min_valid_from, l.max_valid_from, l.n_iso_valid_from,
               l.n_iso_valid_to, l.n_with_duration, l.n_in_plan,
               l.n_is_candidate,
               b.n_census_buckets, b.n_census_dims,
               v.n_conservation_dims, v.n_dims_conserved
        FROM l CROSS JOIN b CROSS JOIN v CROSS JOIN snap s""")


def create_step24_views(cur):
    """DB-DEPTH step 24: the DESCRIPTIVE freshness-aware per-ticker coverage
    surface closing §8's "coverage & tier-tag census ... Coverage currently
    counts any dated section -- freshness refinement queued" and feeding §5's
    21-day firewall window as a descriptive INPUT (never a verdict).

    Step 13's imp_coverage_reconciliation (405 live tickers) carries
    n_sections/n_claims/last_section_date but NO dated-window freshness, no
    tier split of the fresh claims and no post-asof activity. Step 18's
    imp_claim_provenance is claim-grain (19,664 rows) with age_days,
    days_after_plan_asof, is_current, tier, in_plan/is_candidate; step 23's
    imp_membership_lifecycle is the 412-row membership grain. NO existing
    view rolls the §5 21-day window up to the 405-ticker viewer grain with a
    verbatim tier split. Step 24 fills that gap at query time with four
    views over imp_* objects ONLY:

    imp_coverage_freshness: 1:1 with imp_coverage_reconciliation (405 rows).
      VERBATIM membership/source_wave/valid_from/n_sections/n_claims/
      n_claims_current/last_section_date + purely descriptive facts:
      is_iso_last_section_date, days_last_section_to_plan_asof and
      days_last_section_to_anchor (ISO-GLOB guarded julianday differences,
      negative differences left visible), in_plan/is_candidate from
      DISTINCT-ticker CTEs, n_sections_21d_pre_asof / n_sections_post_asof
      from a DISTINCT (ticker, section_date) CTE over imp_claims,
      n_claims_21d_pre_asof / n_claims_21d_current / n_claims_post_asof
      from imp_claim_provenance's verbatim is_iso_section_date +
      days_after_plan_asof (window = -21..0 days vs the frozen plan asof),
      and the 7 verbatim-tier buckets of those fresh claims (CONFIRMED,
      REPORTED, UNCONFIRMED, UNRESOLVED, RUMOR, UNTAGGED, tier_other for
      NULL/unrecognized) so no untiered claim is silently dropped, plus
      three structural 0/1 presence flags. Counts come from legs each
      collapsed in their OWN GROUP BY ticker CTE; COALESCE-to-0 on counts
      ONLY.

    imp_coverage_freshness_census: one bucket per (structure_dim,
      structure_token) over a FIXED ORDERED 12-dim vocabulary, built as a
      UNION ALL of 1:1 per-row dimension tags so there is NO 1:N join/fanout;
      the NULL-token bucket IS the missing-value census (never ''/'NONE'/0.0).

    imp_coverage_freshness_conservation: 1 row per dim with signed deltas vs
      the corpus (every dim's sum_n_rows == 405).

    imp_coverage_freshness_summary: 1 structural row of counts/extremes + the
      tier-bucket conservation delta (no AVG rollup, no verdict).

    NO stance, score, weight, verdict, severity, staleness/revalidation
    policy, decayed strength, IC/beta/Sharpe/drawdown, correlation/p-value,
    churn/cost-drag/turnover, firewall/sizing eligibility or invented
    relationship. §4's 'strongest opposing claim', §5's sizing/turnover and
    firewall PASS/FAIL, §7's grading and §8's narrative regeneration stay
    with Claude / the engine / its learner. The 21-day window is a plain
    descriptive date bucket, NOT a claim-eligibility judgement; plan-role
    flags come from existing imp_* tables, never a new relationship.

    Guardrails (agy Hydrogen design 2nd opinion 2026-12-16, checked against
    §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md -- files win; its premise of an
    imp_sections table and imp_plan_snapshot_current.plan_asof was REJECTED
    after probing the live DB: sections are derived from imp_claims and the
    pin uses snap.asof): query-time views over imp_* ONLY, pinned to the
    single imp_plan_snapshot_current sha256/asof, NEVER date('now')/
    CURRENT_DATE (age vs DATA-PINNED claim_date = MAX ISO section_date and
    the frozen plan asof); ISO GLOB before every julianday(); NULLIF(TRIM())
    with NULL (never 0.0/'') for missing metadata; negative differences left
    visible; every 1:N leg in its OWN CTE with DISTINCT-ticker CTEs;
    COALESCE-to-0 on counts only (SUM(CASE...ELSE 0 END)); no CAST of text
    to REAL (only CAST of a julianday difference AS INTEGER); DROP VIEW
    before CREATE; UNION ALL not UNION; brier/base_rate/lane stay OUT (parity
    with the step-13..18/23 descriptive surfaces).
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"

    cur.execute("DROP VIEW IF EXISTS imp_coverage_freshness")
    cur.execute(f"""CREATE VIEW imp_coverage_freshness AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        anchor AS (
            SELECT MAX(substr(section_date,1,10)) AS claim_date
            FROM imp_claims WHERE section_date GLOB '{ISO}'
        ),
        base AS (
            SELECT r.ticker, r.valid_from, r.membership, r.source_wave,
                   NULLIF(TRIM(r.last_section_date),'') AS lsd,
                   r.n_sections, r.n_claims, r.n_claims_current
            FROM imp_coverage_reconciliation r
        ),
        pos AS (SELECT DISTINCT p.ticker FROM imp_plan_positions p CROSS JOIN snap s),
        cand AS (SELECT DISTINCT c.ticker FROM imp_plan_candidates c CROSS JOIN snap s),
        claim_leg AS (
            SELECT cp.ticker,
                   COUNT(*) AS n_prov_claims,
                   SUM(CASE WHEN cp.is_current=1 THEN 1 ELSE 0 END)
                       AS n_prov_current,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                        THEN 1 ELSE 0 END) AS n_claims_21d_pre_asof,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND cp.is_current=1 THEN 1 ELSE 0 END)
                       AS n_claims_21d_current,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof > 0
                        THEN 1 ELSE 0 END) AS n_claims_post_asof,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND NULLIF(TRIM(cp.tier),'')='CONFIRMED'
                        THEN 1 ELSE 0 END) AS n_fresh21_confirmed,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND NULLIF(TRIM(cp.tier),'')='REPORTED'
                        THEN 1 ELSE 0 END) AS n_fresh21_reported,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND NULLIF(TRIM(cp.tier),'')='UNCONFIRMED'
                        THEN 1 ELSE 0 END) AS n_fresh21_unconfirmed,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND NULLIF(TRIM(cp.tier),'')='UNRESOLVED'
                        THEN 1 ELSE 0 END) AS n_fresh21_unresolved,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND NULLIF(TRIM(cp.tier),'')='RUMOR'
                        THEN 1 ELSE 0 END) AS n_fresh21_rumor,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND NULLIF(TRIM(cp.tier),'')='UNTAGGED'
                        THEN 1 ELSE 0 END) AS n_fresh21_untagged,
                   SUM(CASE WHEN cp.is_iso_section_date=1
                             AND cp.days_after_plan_asof BETWEEN -21 AND 0
                             AND (NULLIF(TRIM(cp.tier),'') IS NULL
                                  OR NULLIF(TRIM(cp.tier),'')
                                     NOT IN ('CONFIRMED','REPORTED',
                                             'UNCONFIRMED','UNRESOLVED',
                                             'RUMOR','UNTAGGED'))
                        THEN 1 ELSE 0 END) AS n_fresh21_tier_other
            FROM imp_claim_provenance cp
            GROUP BY cp.ticker
        ),
        sections AS (
            SELECT DISTINCT ticker, substr(section_date,1,10) AS sd
            FROM imp_claims WHERE section_date GLOB '{ISO}'
        ),
        section_leg AS (
            SELECT x.ticker,
                   SUM(CASE WHEN s.asof GLOB '{ISO}'
                             AND julianday(substr(s.asof,1,10))
                                 - julianday(x.sd) BETWEEN 0 AND 21
                        THEN 1 ELSE 0 END) AS n_sections_21d_pre_asof,
                   SUM(CASE WHEN s.asof GLOB '{ISO}'
                             AND julianday(x.sd)
                                 > julianday(substr(s.asof,1,10))
                        THEN 1 ELSE 0 END) AS n_sections_post_asof,
                   COUNT(*) AS n_sections_iso
            FROM sections x CROSS JOIN snap s
            GROUP BY x.ticker
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.claim_date,
               b.ticker, b.valid_from, b.membership, b.source_wave,
               b.lsd AS last_section_date,
               CASE WHEN b.lsd GLOB '{ISO}' THEN 1 ELSE 0 END
                   AS is_iso_last_section_date,
               CASE WHEN b.lsd GLOB '{ISO}' AND s.asof GLOB '{ISO}'
                    THEN CAST(julianday(substr(s.asof,1,10))
                              - julianday(substr(b.lsd,1,10)) AS INTEGER)
                    ELSE NULL END AS days_last_section_to_plan_asof,
               CASE WHEN b.lsd GLOB '{ISO}' AND a.claim_date GLOB '{ISO}'
                    THEN CAST(julianday(substr(a.claim_date,1,10))
                              - julianday(substr(b.lsd,1,10)) AS INTEGER)
                    ELSE NULL END AS days_last_section_to_anchor,
               b.n_sections, b.n_claims, b.n_claims_current,
               CASE WHEN p.ticker IS NOT NULL THEN 1 ELSE 0 END AS in_plan,
               CASE WHEN c.ticker IS NOT NULL THEN 1 ELSE 0 END AS is_candidate,
               COALESCE(sl.n_sections_21d_pre_asof,0)
                   AS n_sections_21d_pre_asof,
               COALESCE(sl.n_sections_post_asof,0) AS n_sections_post_asof,
               COALESCE(cl.n_claims_21d_pre_asof,0) AS n_claims_21d_pre_asof,
               COALESCE(cl.n_claims_21d_current,0) AS n_claims_21d_current,
               COALESCE(cl.n_claims_post_asof,0) AS n_claims_post_asof,
               COALESCE(cl.n_fresh21_confirmed,0) AS n_fresh21_confirmed,
               COALESCE(cl.n_fresh21_reported,0) AS n_fresh21_reported,
               COALESCE(cl.n_fresh21_unconfirmed,0) AS n_fresh21_unconfirmed,
               COALESCE(cl.n_fresh21_unresolved,0) AS n_fresh21_unresolved,
               COALESCE(cl.n_fresh21_rumor,0) AS n_fresh21_rumor,
               COALESCE(cl.n_fresh21_untagged,0) AS n_fresh21_untagged,
               COALESCE(cl.n_fresh21_tier_other,0) AS n_fresh21_tier_other,
               CASE WHEN COALESCE(cl.n_claims_21d_pre_asof,0)>0
                    THEN 1 ELSE 0 END AS has_fresh21_claim,
               CASE WHEN COALESCE(sl.n_sections_21d_pre_asof,0)>0
                    THEN 1 ELSE 0 END AS has_fresh21_section,
               CASE WHEN COALESCE(cl.n_claims_post_asof,0)>0
                    THEN 1 ELSE 0 END AS has_post_asof_claim
        FROM base b CROSS JOIN snap s CROSS JOIN anchor a
        LEFT JOIN pos p ON p.ticker = b.ticker
        LEFT JOIN cand c ON c.ticker = b.ticker
        LEFT JOIN claim_leg cl ON cl.ticker = b.ticker
        LEFT JOIN section_leg sl ON sl.ticker = b.ticker""")

    # 1:1 row tags: each coverage row appears once per dimension. The token
    # is NULL when the metadata is missing (kept visible as its own bucket).
    DIMS = [
        ("all", "'all'"),
        ("membership", "NULLIF(TRIM(membership),'')"),
        ("source_wave", "NULLIF(TRIM(source_wave),'')"),
        ("valid_from", "NULLIF(TRIM(valid_from),'')"),
        ("in_plan", "CAST(in_plan AS TEXT)"),
        ("is_candidate", "CAST(is_candidate AS TEXT)"),
        ("is_iso_last_section_date", "CAST(is_iso_last_section_date AS TEXT)"),
        ("last_section_date", "NULLIF(TRIM(last_section_date),'')"),
        ("fresh21_claim_bucket",
         "CASE WHEN n_claims_21d_pre_asof=0 THEN '0' "
         "WHEN n_claims_21d_pre_asof<=2 THEN '1-2' ELSE '3+' END"),
        ("fresh21_section_bucket",
         "CASE WHEN n_sections_21d_pre_asof=0 THEN '0' ELSE '1+' END"),
        ("fresh21_tier_presence",
         "CASE WHEN n_fresh21_confirmed>0 THEN 'has_confirmed' "
         "WHEN n_claims_21d_pre_asof>0 THEN 'no_confirmed' "
         "ELSE 'no_fresh_claims' END"),
        ("post_asof_activity",
         "CASE WHEN n_claims_post_asof>0 THEN 'has_post_asof' ELSE 'none' END"),
    ]
    tagged = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS structure_dim, %s AS structure_token, "
        "ticker, in_plan, is_candidate, has_fresh21_claim, "
        "n_claims_21d_pre_asof, n_sections_21d_pre_asof, "
        "days_last_section_to_plan_asof FROM imp_coverage_freshness"
        % (dim, tok)
        for dim, tok in DIMS)

    cur.execute("DROP VIEW IF EXISTS imp_coverage_freshness_census")
    cur.execute(f"""CREATE VIEW imp_coverage_freshness_census AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        tagged AS (
{tagged}
        ),
        agg AS (
            SELECT structure_dim, structure_token,
                   COUNT(*) AS n_rows,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN in_plan=1 THEN 1 ELSE 0 END) AS n_in_plan,
                   SUM(CASE WHEN is_candidate=1 THEN 1 ELSE 0 END)
                       AS n_is_candidate,
                   SUM(CASE WHEN has_fresh21_claim=1 THEN 1 ELSE 0 END)
                       AS n_with_fresh21_claim,
                   SUM(n_claims_21d_pre_asof) AS sum_n_claims_21d_pre_asof,
                   SUM(n_sections_21d_pre_asof)
                       AS sum_n_sections_21d_pre_asof,
                   SUM(CASE WHEN days_last_section_to_plan_asof IS NOT NULL
                        THEN 1 ELSE 0 END) AS n_with_days_last_section,
                   MIN(days_last_section_to_plan_asof)
                       AS min_days_last_section_to_plan_asof,
                   MAX(days_last_section_to_plan_asof)
                       AS max_days_last_section_to_plan_asof
            FROM tagged GROUP BY structure_dim, structure_token
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.structure_dim, a.structure_token,
               a.n_rows, a.n_distinct_tickers, a.n_in_plan,
               a.n_is_candidate, a.n_with_fresh21_claim,
               a.sum_n_claims_21d_pre_asof,
               a.sum_n_sections_21d_pre_asof,
               a.n_with_days_last_section,
               a.min_days_last_section_to_plan_asof,
               a.max_days_last_section_to_plan_asof
        FROM agg a CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_coverage_freshness_conservation")
    cur.execute("""CREATE VIEW imp_coverage_freshness_conservation AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        d AS (
            SELECT structure_dim, COUNT(*) AS n_buckets,
                   SUM(n_rows) AS sum_n_rows,
                   MIN(n_rows) AS min_bucket_n_rows,
                   MAX(n_rows) AS max_bucket_n_rows,
                   SUM(CASE WHEN structure_token IS NULL THEN 1 ELSE 0 END)
                       AS n_null_token_buckets
            FROM imp_coverage_freshness_census GROUP BY structure_dim
        ),
        corpus AS (SELECT COUNT(*) AS n_rows FROM imp_coverage_freshness)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               d.structure_dim, d.n_buckets, d.sum_n_rows,
               d.min_bucket_n_rows, d.max_bucket_n_rows,
               d.n_null_token_buckets,
               c.n_rows AS corpus_n_rows,
               d.sum_n_rows - c.n_rows AS rows_delta
        FROM d CROSS JOIN corpus c CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_coverage_freshness_summary")
    cur.execute("""CREATE VIEW imp_coverage_freshness_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        l AS (
            SELECT COUNT(*) AS n_tickers,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN in_plan=1 THEN 1 ELSE 0 END) AS n_in_plan,
                   SUM(CASE WHEN is_candidate=1 THEN 1 ELSE 0 END)
                       AS n_is_candidate,
                   SUM(CASE WHEN has_fresh21_claim=1 THEN 1 ELSE 0 END)
                       AS n_with_fresh21_claim,
                   SUM(CASE WHEN has_fresh21_section=1 THEN 1 ELSE 0 END)
                       AS n_with_fresh21_section,
                   SUM(CASE WHEN has_post_asof_claim=1 THEN 1 ELSE 0 END)
                       AS n_with_post_asof_claim,
                   SUM(n_claims_21d_pre_asof) AS total_fresh21_claims,
                   SUM(n_sections_21d_pre_asof) AS total_fresh21_sections,
                   SUM(n_fresh21_confirmed + n_fresh21_reported
                       + n_fresh21_unconfirmed + n_fresh21_unresolved
                       + n_fresh21_rumor + n_fresh21_untagged
                       + n_fresh21_tier_other) AS tier_buckets_sum,
                   SUM(CASE WHEN is_iso_last_section_date=1 THEN 1 ELSE 0 END)
                       AS n_iso_last_section_date,
                   MIN(last_section_date) AS min_last_section_date,
                   MAX(last_section_date) AS max_last_section_date
            FROM imp_coverage_freshness
        ),
        b AS (SELECT COUNT(*) AS n_census_buckets,
                     COUNT(DISTINCT structure_dim) AS n_census_dims
              FROM imp_coverage_freshness_census),
        v AS (SELECT COUNT(*) AS n_conservation_dims,
                     SUM(CASE WHEN rows_delta=0 THEN 1 ELSE 0 END)
                         AS n_dims_conserved
              FROM imp_coverage_freshness_conservation),
        a AS (SELECT MAX(claim_date) AS claim_date FROM imp_coverage_freshness)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.claim_date,
               l.n_tickers, l.n_distinct_tickers, l.n_in_plan,
               l.n_is_candidate, l.n_with_fresh21_claim,
               l.n_with_fresh21_section, l.n_with_post_asof_claim,
               l.total_fresh21_claims, l.total_fresh21_sections,
               l.tier_buckets_sum,
               l.tier_buckets_sum - l.total_fresh21_claims AS tier_delta,
               l.n_iso_last_section_date,
               l.min_last_section_date, l.max_last_section_date,
               b.n_census_buckets, b.n_census_dims,
               v.n_conservation_dims, v.n_dims_conserved
        FROM l CROSS JOIN b CROSS JOIN v CROSS JOIN a CROSS JOIN snap s""")


# --- DB-DEPTH step 25: paper-books descriptive holdings + gross OOS ---------
def import_paper_book_positions(cur, now):
    """DB-DEPTH step 25: materialized (plan_sha256, book_name, ticker, side)
    grain, parsed VERBATIM from imp_plan_books.payload_json (name='paper_books').

    Why a materialized table instead of a query-time view: step 22's convention
    keeps every FROM/JOIN in imp_* views at imp_*-only (no json_each / json_extract
    table functions), so a Python parse is the sanctioned way to unpack the
    JSON blob. Like step 15's imp_oos_returns / imp_oos_window, this is an
    idempotent upsert with stale pruning, pinned to the single
    imp_plan_snapshot_current sha256. Every field is VERBATIM book/position
    metadata; missing text is NULL (never ''/0.0), no arithmetic, no derived
    score/weight/verdict/relationship. The `book_turnover` column is the
    verbatim engine turnover field, NOT a §7 metric-4 cost-drag computation.
    """
    snap = cur.execute(
        "SELECT sha256, month, asof FROM imp_plan_snapshot_current").fetchone()
    sha = snap[0] if snap else ""
    row = cur.execute(
        "SELECT payload_json FROM imp_plan_books WHERE name='paper_books'").fetchone()
    if not row or not row[0]:
        payload = {}
    else:
        try:
            payload = json.loads(row[0])
        except (ValueError, TypeError):
            payload = {}
    books = payload.get("books") or {}
    book_asof = payload.get("asof")
    entry_date = payload.get("entry_date")

    def txt(v):
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    rows = []
    for bname in sorted(books):
        b = books[bname] or {}
        desc = txt(b.get("desc"))
        turnover = b.get("turnover")
        cpct = b.get("conservative_pct")
        flex = txt(b.get("flex_reason"))
        dd = txt(b.get("dd_test"))
        for p in (b.get("positions") or []):
            p = p or {}
            rows.append((
                sha, bname, desc, book_asof, entry_date, turnover, cpct,
                flex, dd, txt(p.get("ticker")), p.get("side"),
                txt(p.get("sleeve")), p.get("weight"), p.get("entry_price"),
                p.get("stop"), p.get("vol20_daily_pct"), p.get("traded")))
    # rows are 17-tuples in the table's column order (minus imported_at):
    #   plan_sha256, book_name, book_desc, book_asof, entry_date,
    #   book_turnover, conservative_pct, flex_reason, dd_test,
    #   ticker, side, sleeve, weight, entry_price, stop, vol20_daily_pct, traded
    # PK = (plan_sha256, book_name, ticker, side) = indices (0,1,9,10).
    COLS = ("plan_sha256", "book_name", "book_desc", "book_asof", "entry_date",
            "book_turnover", "conservative_pct", "flex_reason", "dd_test",
            "ticker", "side", "sleeve", "weight", "entry_price", "stop",
            "vol20_daily_pct", "traded")
    PK_IDX = (0, 1, 9, 10)
    VAL_IDX = [i for i in range(17) if i not in PK_IDX]
    existing = {tuple(r[i] for i in PK_IDX): tuple(r[i] for i in VAL_IDX)
                for r in cur.execute(
        "SELECT plan_sha256, book_name, book_desc, book_asof, entry_date, "
        "book_turnover, conservative_pct, flex_reason, dd_test, ticker, side, "
        "sleeve, weight, entry_price, stop, vol20_daily_pct, traded "
        "FROM imp_paper_book_positions")}
    inserted = updated = skipped = 0
    seen = set()
    for r in rows:
        key = tuple(r[i] for i in PK_IDX)
        vals = tuple(r[i] for i in VAL_IDX)
        seen.add(key)
        old = existing.get(key)
        if old is None:
            cur.execute("INSERT INTO imp_paper_book_positions (" +
                        ",".join(COLS) + ",imported_at) VALUES (" +
                        ",".join("?" for _ in range(18)) + ")", r + (now,))
            inserted += 1
        elif old != vals:
            setcols = [COLS[i] for i in VAL_IDX]
            cur.execute("UPDATE imp_paper_book_positions SET " +
                        ",".join(c + "=?" for c in setcols) +
                        ",imported_at=? WHERE plan_sha256=? AND book_name=? "
                        "AND ticker=? AND side=?",
                        vals + (now,) + key)
            updated += 1
        else:
            skipped += 1
    stale = sorted(set(existing) - seen)
    for sha_, bname, ticker, side in stale:
        cur.execute("DELETE FROM imp_paper_book_positions WHERE "
                    "plan_sha256=? AND book_name=? AND ticker=? AND side=?",
                    (sha_, bname, ticker, side))
    return {"rows": len(rows), "n_books": len(books), "inserted": inserted,
            "updated": updated, "skipped": skipped, "stale_deleted": len(stale)}


def create_step25_views(cur):
    """DB-DEPTH step 25: DESCRIPTIVE paper-books holdings & gross OOS
    comparator surface (§5 / §7 / §8 / §11). Zero of the 52 pre-step-25 imp_
    views referenced imp_plan_books, so the 8 paper books (485 frozen
    positions: momentum_top12, engine_no_ai, sleeves_30_70, main_with_stops,
    long_short_130_30, gap_only, v6_blind_exit, ew_universe) were unqueryable
    from the DB alone.

    Four query-time views over imp_* ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof:

    imp_paper_book_position_oos: 485 rows, 1:1 with imp_paper_book_positions.
      VERBATIM position metadata + imp_oos_window's asof/last price dates and
      oos_return, in_main_plan / main_plan_weight from a DISTINCT-ticker
      imp_plan_positions CTE, membership/source_wave from a DISTINCT-ticker
      imp_membership CTE, and the plain product weighted_oos_contribution =
      side * weight * oos_return (same frozen-weight x simple-return convention
      as step 15's imp_oos_excess). NULL, never 0.0, when any leg is NULL.

    imp_paper_books_oos: 8 rows (one per book). The position view aggregated
      in its OWN CTE, book metadata from a second GROUP BY book_name CTE, and
      a 1-row imp_oos_excess CTE (plan_return / spy_return / ew_universe_return
      / oos_trading_days). book_oos_return is COMPLETENESS-GATED: the SUM of
      contributions only when every position is priced, else NULL (step 15's
      completeness gate), so partial coverage never reads as a flat book.
      gross_excess_vs_main / _spy / _ew_universe are plain differences, NULL
      when either leg is NULL. n_* are counts (SUM(CASE..ELSE 0 END)).

    imp_paper_book_sleeves: descriptive (book_name, sleeve) sub-grain for
      §5/§11's conservative/aggressive split, without any dd_test verdict.

    imp_paper_books_summary: 1 structural conservation row (no AVG rollup,
      no verdict): sum_book_positions == COUNT(imp_paper_book_positions).

    NO stance, score, weight, verdict, severity, drawdown/DD-test pass-fail,
    maxDD, turnover/cost drag/Sharpe, IC/beta/correlation/p-value, Brier/
    grading, churn, sizing/firewall pass or invented relationship. §5's DD
    test and sizing, §7 metric 4's cost drag / metric 5's per-tier stress
    drawdown, §7's net-of-costs grading and §4's strongest opposing claim
    stay with Claude / the engine / <month>.books.json. These are GROSS
    frictionless paper marks, an INPUT surface, not net of costs.

    Guardrails (agy Hydrogen design second opinion 2026-12-16, checked against
    §4/§5/§7/§8/§9/§11 in PORTFOLIO_PLAN.md -- files win; its schema premise
    was verified against the live DB: imp_plan_books has 2 rows, no imp_sections
    table, snapshot column is asof): imp_*-only query-time views, pinned to the
    single sha256/asof, NEVER date('now')/CURRENT_DATE; JSON unpacked in the
    Python materializer (no json_each/json_extract in a FROM/JOIN);
    NULLIF(TRIM()) with NULL never ''/0.0 for missing text; every 1:N leg in
    its OWN CTE; COALESCE-to-0 on counts only; no CAST of text to REAL;
    DROP VIEW before CREATE; UNION ALL not UNION; brier/base_rate/lane OUT.
    """
    ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"

    cur.execute("DROP VIEW IF EXISTS imp_paper_book_position_oos")
    cur.execute(f"""CREATE VIEW imp_paper_book_position_oos AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        base AS (
            SELECT p.* FROM imp_paper_book_positions p CROSS JOIN snap s
            WHERE p.plan_sha256 = s.sha256
        ),
        win AS (
            SELECT DISTINCT w.ticker, w.asof_price_date, w.last_price_date,
                   w.oos_return, w.n_oos_bars
            FROM imp_oos_window w CROSS JOIN snap s
            WHERE w.plan_sha256 = s.sha256
        ),
        mainp AS (SELECT DISTINCT ticker, weight AS main_plan_weight
                  FROM imp_plan_positions),
        mem AS (SELECT DISTINCT ticker, membership, source_wave
                FROM imp_membership)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               b.book_name, b.book_desc, b.book_asof, b.entry_date,
               b.book_turnover, b.conservative_pct, b.flex_reason, b.dd_test,
               b.ticker, b.side, b.sleeve, b.weight, b.entry_price, b.stop,
               b.vol20_daily_pct, b.traded,
               w.asof_price_date, w.last_price_date, w.oos_return,
               w.n_oos_bars,
               CASE WHEN m.ticker IS NOT NULL THEN 1 ELSE 0 END AS in_main_plan,
               m.main_plan_weight,
               mm.membership, mm.source_wave,
               CASE WHEN w.oos_return IS NOT NULL AND b.side IS NOT NULL
                         AND b.weight IS NOT NULL
                    THEN b.side * b.weight * w.oos_return
               END AS weighted_oos_contribution
        FROM base b CROSS JOIN snap s
        LEFT JOIN win w ON w.ticker = b.ticker
        LEFT JOIN mainp m ON m.ticker = b.ticker
        LEFT JOIN mem mm ON mm.ticker = b.ticker""")

    cur.execute("DROP VIEW IF EXISTS imp_paper_books_oos")
    cur.execute("""CREATE VIEW imp_paper_books_oos AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        agg AS (
            SELECT book_name,
                   COUNT(*) AS n_positions,
                   SUM(CASE WHEN side > 0 THEN 1 ELSE 0 END) AS n_longs,
                   SUM(CASE WHEN side < 0 THEN 1 ELSE 0 END) AS n_shorts,
                   SUM(CASE WHEN oos_return IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_positions_priced,
                   SUM(CASE WHEN in_main_plan=1 THEN 1 ELSE 0 END)
                       AS n_overlap_with_main,
                   SUM(side * weight) AS net_weight_sum,
                   SUM(weight) AS gross_weight_sum,
                   SUM(CASE WHEN oos_return IS NOT NULL THEN weight ELSE 0 END)
                       AS priced_gross_weight_sum,
                   COUNT(weighted_oos_contribution) AS n_priced_contrib,
                   SUM(weighted_oos_contribution) AS contrib_sum
            FROM imp_paper_book_position_oos GROUP BY book_name
        ),
        meta AS (
            SELECT book_name,
                   NULLIF(TRIM(MIN(book_desc)),'') AS book_desc,
                   MIN(book_asof) AS book_asof, MIN(entry_date) AS entry_date,
                   MIN(book_turnover) AS book_turnover,
                   MIN(conservative_pct) AS conservative_pct,
                   NULLIF(TRIM(MIN(flex_reason)),'') AS flex_reason,
                   NULLIF(TRIM(MIN(dd_test)),'') AS dd_test
            FROM imp_paper_book_position_oos GROUP BY book_name
        ),
        bm AS (
            SELECT plan_return AS main_plan_return, spy_return,
                   ew_universe_return, oos_trading_days
            FROM imp_oos_excess
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.book_name, m.book_desc, m.book_asof, m.entry_date,
               m.book_turnover, m.conservative_pct, m.flex_reason, m.dd_test,
               a.n_positions, a.n_longs, a.n_shorts, a.n_positions_priced,
               a.n_overlap_with_main, a.net_weight_sum, a.gross_weight_sum,
               a.priced_gross_weight_sum,
               CASE WHEN a.n_priced_contrib = a.n_positions
                    THEN a.contrib_sum END AS book_oos_return,
               b.main_plan_return, b.spy_return, b.ew_universe_return,
               CASE WHEN a.n_priced_contrib = a.n_positions
                         AND b.main_plan_return IS NOT NULL
                    THEN a.contrib_sum - b.main_plan_return
               END AS gross_excess_vs_main,
               CASE WHEN a.n_priced_contrib = a.n_positions
                         AND b.spy_return IS NOT NULL
                    THEN a.contrib_sum - b.spy_return
               END AS gross_excess_vs_spy,
               CASE WHEN a.n_priced_contrib = a.n_positions
                         AND b.ew_universe_return IS NOT NULL
                    THEN a.contrib_sum - b.ew_universe_return
               END AS gross_excess_vs_ew_universe,
               b.oos_trading_days
        FROM agg a JOIN meta m ON m.book_name = a.book_name
        LEFT JOIN bm b ON 1=1 CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_paper_book_sleeves")
    cur.execute("""CREATE VIEW imp_paper_book_sleeves AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        sl AS (
            SELECT book_name, sleeve,
                   COUNT(*) AS n_positions,
                   SUM(CASE WHEN oos_return IS NOT NULL THEN 1 ELSE 0 END)
                       AS n_positions_priced,
                   SUM(weight) AS gross_weight_sum,
                   COUNT(weighted_oos_contribution) AS n_priced_contrib,
                   SUM(weighted_oos_contribution) AS contrib_sum
            FROM imp_paper_book_position_oos
            WHERE sleeve IS NOT NULL AND NULLIF(TRIM(sleeve),'') IS NOT NULL
            GROUP BY book_name, sleeve
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               sl.book_name, sl.sleeve, sl.n_positions,
               sl.n_positions_priced, sl.gross_weight_sum,
               CASE WHEN sl.n_priced_contrib = sl.n_positions
                    THEN sl.contrib_sum END AS sleeve_oos_return
        FROM sl CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_paper_books_summary")
    cur.execute("""CREATE VIEW imp_paper_books_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        b AS (SELECT * FROM imp_paper_books_oos),
        pos AS (SELECT COUNT(*) AS n_positions_total
                FROM imp_paper_book_position_oos),
        agg AS (
            SELECT COUNT(*) AS n_books,
                   SUM(n_positions) AS sum_book_positions,
                   SUM(n_positions_priced) AS sum_book_positions_priced,
                   SUM(n_positions) - SUM(n_positions_priced)
                       AS n_unpriced_book_positions,
                   SUM(CASE WHEN n_positions_priced = n_positions
                            THEN 1 ELSE 0 END) AS n_books_full_price_coverage,
                   SUM(CASE WHEN book_oos_return IS NOT NULL
                            THEN 1 ELSE 0 END) AS n_books_with_oos_return,
                   SUM(CASE WHEN conservative_pct IS NOT NULL
                            THEN 1 ELSE 0 END) AS n_books_with_conservative_pct,
                   MIN(oos_trading_days) AS min_oos_trading_days,
                   MAX(oos_trading_days) AS max_oos_trading_days
            FROM b
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.n_books, a.sum_book_positions, a.sum_book_positions_priced,
               a.n_unpriced_book_positions, a.n_books_full_price_coverage,
               a.n_books_with_oos_return, a.n_books_with_conservative_pct,
               a.min_oos_trading_days, a.max_oos_trading_days,
               p.n_positions_total,
               a.sum_book_positions - p.n_positions_total AS positions_delta
        FROM agg a CROSS JOIN pos p CROSS JOIN snap s""")


# --- DB-DEPTH step 26: plan universe funnel / decision-bucket census --------
def create_step26_views(cur):
    """DB-DEPTH step 26: the DESCRIPTIVE plan-universe funnel surface closing
    §9 item 2 ("Import live current.json fully; viewer must answer from DB
    alone: why is MU in, why SNDK despite negative spillover, why is NVDA
    out?") at the decided-name grain, plus §4/§8's decision-bucket census.

    Six frozen-plan bucket tables were completely unsurfaced (0 of the 56
    pre-step-26 imp_ views referenced them): imp_plan_selection (12),
    imp_plan_top_buys (3), imp_plan_avoid (3), imp_plan_excluded (0),
    imp_plan_candidates (42), imp_plan_positions (12). Step 11's
    imp_decision_chain is a 12-row per-position readout, step 7's
    imp_decisions carries the verbatim IN/OUT reason/thesis/catalyst/risk,
    but NO view exposed which bucket each name landed in with its verbatim
    reason strings alongside candidate/position/decision metadata. Step 26
    adds four query-time views over imp_* ONLY, pinned to the single
    imp_plan_snapshot_current sha256/asof:

    imp_plan_funnel: 1 row per (plan_sha256, ticker) at the 45-ticker anchor
      grain (DISTINCT union of the six bucket tables). Six 0/1 presence flags
      (in_selection/in_top_buys/in_avoid/in_excluded/is_candidate/in_plan),
      VERBATIM numeric/text metadata from each 1:1 bucket leg (selection
      cluster/composite/mean_corr/adjusted/hold_band; top_buys/avoid
      composite + reason; excluded conviction + reason; candidate
      rank/composite0/composite/conviction/cluster/in_llm_call/excluded/
      selected; position weight/actual_weight/composite/conviction/cluster;
      decision decision/reason/thesis/catalyst/risk), two 1:N legs collapsed
      in their OWN CTEs (n_claims from imp_claim_provenance GROUP BY ticker;
      n_graph_edges from a UNION ALL of imp_edges src+dst GROUP BY ticker),
      plus descriptive completeness (n_buckets, has_reason). Text is
      NULLIF(TRIM()) -> NULL never ''/0.0; COALESCE-to-0 on counts only.

    imp_plan_funnel_census: one bucket per (structure_dim, structure_token)
      over a FIXED ORDERED 12-dim vocabulary via UNION ALL of 1:1 per-row
      dimension tags (NO 1:N join/fanout); the NULL-token bucket IS the
      missing-value census (never ''/'NONE'/0.0). Structural counts +
      verbatim-field sums/min/max only.

    imp_plan_funnel_conservation: 1 row per dim with signed rows_delta vs
      the 45-row corpus (every dim conserved).

    imp_plan_funnel_summary: 1 structural row of counts/extremes + the
      bucket-preservation delta (no AVG rollup, no verdict).

    NO stance, score, weight (beyond VERBATIM frozen weight), verdict,
    severity, sizing/firewall pass, IC/beta/Sharpe/drawdown, correlation/
    p-value, brier/base_rate/lane, churn/cost-drag/turnover, date('now'),
    revalidation policy or invented relationship. §4's 'strongest opposing
    claim', §5's sizing/turnover, §7's grading and §8's narrative
    regeneration stay with Claude / the engine / <month>.books.json. All
    decision/reason/thesis fields are VERBATIM engine metadata, not a new
    judgement. Guardrails (agy Hydrogen design 2nd opinion 2026-12-16;
    checked against §4/§5/§7/§8/§9 in PORTFOLIO_PLAN.md -- files win;
    its #1 premise of a link-role column and its #3 premise of per-rating
    date/firm columns were REJECTED after probing the live DB, so the
    funnel (#2) was chosen and adapted to the real 1:1/1:N schema):
    imp_*-only, pinned sha256/asof, NEVER date('now')/CURRENT_DATE,
    every 1:N leg in its OWN CTE, COALESCE-to-0 on counts only,
    no CAST of text to REAL, DROP VIEW before CREATE, UNION ALL not UNION,
    brier/base_rate/lane OUT (step-13..25 parity).
    """
    cur.execute("DROP VIEW IF EXISTS imp_plan_funnel")
    cur.execute("""CREATE VIEW imp_plan_funnel AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        anchor AS (
            SELECT DISTINCT ticker FROM (
                SELECT ticker FROM imp_plan_selection
                UNION ALL SELECT ticker FROM imp_plan_top_buys
                UNION ALL SELECT ticker FROM imp_plan_avoid
                UNION ALL SELECT ticker FROM imp_plan_excluded
                UNION ALL SELECT ticker FROM imp_plan_candidates
                UNION ALL SELECT ticker FROM imp_plan_positions
            )
        ),
        sel AS (SELECT ticker, cluster AS sel_cluster,
                       composite AS sel_composite, mean_corr AS sel_mean_corr,
                       adjusted AS sel_adjusted, hold_band AS sel_hold_band
                FROM imp_plan_selection),
        tb AS (SELECT ticker, composite AS tb_composite,
                      NULLIF(TRIM(reason),'') AS tb_reason
               FROM imp_plan_top_buys),
        av AS (SELECT ticker, composite AS av_composite,
                      NULLIF(TRIM(reason),'') AS av_reason
               FROM imp_plan_avoid),
        ex AS (SELECT ticker, conviction AS ex_conviction,
                      NULLIF(TRIM(reason),'') AS ex_reason
               FROM imp_plan_excluded),
        cand AS (SELECT ticker, rank AS cand_rank,
                        composite0 AS cand_composite0,
                        composite AS cand_composite,
                        conviction AS cand_conviction,
                        cluster AS cand_cluster,
                        in_llm_call AS cand_in_llm_call,
                        excluded AS cand_excluded, selected AS cand_selected
                 FROM imp_plan_candidates),
        pos AS (SELECT ticker, weight AS pos_weight,
                       actual_weight AS pos_actual_weight,
                       composite AS pos_composite,
                       conviction AS pos_conviction, cluster AS pos_cluster
                FROM imp_plan_positions),
        dec AS (SELECT ticker, decision AS dec_decision,
                       NULLIF(TRIM(reason),'') AS dec_reason,
                       NULLIF(TRIM(thesis),'') AS dec_thesis,
                       NULLIF(TRIM(catalyst),'') AS dec_catalyst,
                       NULLIF(TRIM(risk),'') AS dec_risk
                FROM imp_decisions),
        claims_leg AS (SELECT ticker, COUNT(*) AS n_claims
                       FROM imp_claim_provenance GROUP BY ticker),
        edge_leg AS (
            SELECT ticker, COUNT(*) AS n_graph_edges FROM (
                SELECT src AS ticker FROM imp_edges
                UNION ALL SELECT dst AS ticker FROM imp_edges
            ) GROUP BY ticker
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.ticker,
               CASE WHEN sel.ticker  IS NOT NULL THEN 1 ELSE 0 END AS in_selection,
               CASE WHEN tb.ticker   IS NOT NULL THEN 1 ELSE 0 END AS in_top_buys,
               CASE WHEN av.ticker   IS NOT NULL THEN 1 ELSE 0 END AS in_avoid,
               CASE WHEN ex.ticker   IS NOT NULL THEN 1 ELSE 0 END AS in_excluded,
               CASE WHEN cand.ticker IS NOT NULL THEN 1 ELSE 0 END AS is_candidate,
               CASE WHEN pos.ticker  IS NOT NULL THEN 1 ELSE 0 END AS in_plan,
               sel.sel_cluster, sel.sel_composite, sel.sel_mean_corr,
               sel.sel_adjusted, sel.sel_hold_band,
               tb.tb_composite, tb.tb_reason,
               av.av_composite, av.av_reason,
               ex.ex_conviction, ex.ex_reason,
               cand.cand_rank, cand.cand_composite0, cand.cand_composite,
               cand.cand_conviction, cand.cand_cluster,
               cand.cand_in_llm_call, cand.cand_excluded, cand.cand_selected,
               pos.pos_weight, pos.pos_actual_weight, pos.pos_composite,
               pos.pos_conviction, pos.pos_cluster,
               dec.dec_decision, dec.dec_reason, dec.dec_thesis,
               dec.dec_catalyst, dec.dec_risk,
               COALESCE(cl.n_claims, 0) AS n_claims,
               COALESCE(e.n_graph_edges, 0) AS n_graph_edges,
               (CASE WHEN sel.ticker  IS NOT NULL THEN 1 ELSE 0 END
                + CASE WHEN tb.ticker   IS NOT NULL THEN 1 ELSE 0 END
                + CASE WHEN av.ticker   IS NOT NULL THEN 1 ELSE 0 END
                + CASE WHEN ex.ticker   IS NOT NULL THEN 1 ELSE 0 END
                + CASE WHEN cand.ticker IS NOT NULL THEN 1 ELSE 0 END
                + CASE WHEN pos.ticker  IS NOT NULL THEN 1 ELSE 0 END)
                   AS n_buckets,
               CASE WHEN dec.dec_reason IS NOT NULL OR tb.tb_reason IS NOT NULL
                         OR av.av_reason IS NOT NULL OR ex.ex_reason IS NOT NULL
                    THEN 1 ELSE 0 END AS has_reason
        FROM anchor a
        CROSS JOIN snap s
        LEFT JOIN sel  ON sel.ticker  = a.ticker
        LEFT JOIN tb   ON tb.ticker   = a.ticker
        LEFT JOIN av   ON av.ticker   = a.ticker
        LEFT JOIN ex   ON ex.ticker   = a.ticker
        LEFT JOIN cand ON cand.ticker = a.ticker
        LEFT JOIN pos  ON pos.ticker  = a.ticker
        LEFT JOIN dec  ON dec.ticker  = a.ticker
        LEFT JOIN claims_leg cl ON cl.ticker = a.ticker
        LEFT JOIN edge_leg e   ON e.ticker   = a.ticker""")

    # 1:1 row tags: each funnel row appears once per dimension. The token is
    # NULL when the metadata is missing (kept visible as its own bucket).
    DIMS = [
        ("all", "'all'"),
        ("in_selection", "CAST(in_selection AS TEXT)"),
        ("in_top_buys", "CAST(in_top_buys AS TEXT)"),
        ("in_avoid", "CAST(in_avoid AS TEXT)"),
        ("in_excluded", "CAST(in_excluded AS TEXT)"),
        ("is_candidate", "CAST(is_candidate AS TEXT)"),
        ("in_plan", "CAST(in_plan AS TEXT)"),
        ("cand_selected", "CAST(cand_selected AS TEXT)"),
        ("sel_hold_band", "CAST(sel_hold_band AS TEXT)"),
        ("dec_decision", "dec_decision"),
        ("has_reason", "CAST(has_reason AS TEXT)"),
        ("n_buckets", "CASE WHEN n_buckets=1 THEN '1' "
                      "WHEN n_buckets=2 THEN '2' ELSE '3+' END"),
    ]
    tagged = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS structure_dim, %s AS structure_token, "
        "ticker, in_plan, is_candidate, has_reason, cand_composite0, "
        "cand_rank, n_claims, n_graph_edges, n_buckets "
        "FROM imp_plan_funnel" % (dim, tok)
        for dim, tok in DIMS)

    cur.execute("DROP VIEW IF EXISTS imp_plan_funnel_census")
    cur.execute(f"""CREATE VIEW imp_plan_funnel_census AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        tagged AS (
{tagged}
        ),
        agg AS (
            SELECT structure_dim, structure_token,
                   COUNT(*) AS n_rows,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN in_plan=1 THEN 1 ELSE 0 END) AS n_in_plan,
                   SUM(CASE WHEN is_candidate=1 THEN 1 ELSE 0 END)
                       AS n_is_candidate,
                   SUM(CASE WHEN has_reason=1 THEN 1 ELSE 0 END)
                       AS n_with_reason,
                   SUM(n_claims) AS sum_n_claims,
                   SUM(n_graph_edges) AS sum_n_graph_edges,
                   SUM(n_buckets) AS sum_n_buckets,
                   MIN(cand_composite0) AS min_cand_composite0,
                   MAX(cand_composite0) AS max_cand_composite0,
                   MIN(cand_rank) AS min_cand_rank,
                   MAX(cand_rank) AS max_cand_rank
            FROM tagged GROUP BY structure_dim, structure_token
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               a.structure_dim, a.structure_token,
               a.n_rows, a.n_distinct_tickers, a.n_in_plan,
               a.n_is_candidate, a.n_with_reason,
               a.sum_n_claims, a.sum_n_graph_edges, a.sum_n_buckets,
               a.min_cand_composite0, a.max_cand_composite0,
               a.min_cand_rank, a.max_cand_rank
        FROM agg a CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_plan_funnel_conservation")
    cur.execute("""CREATE VIEW imp_plan_funnel_conservation AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        d AS (
            SELECT structure_dim, COUNT(*) AS n_buckets,
                   SUM(n_rows) AS sum_n_rows,
                   MIN(n_rows) AS min_bucket_n_rows,
                   MAX(n_rows) AS max_bucket_n_rows,
                   SUM(CASE WHEN structure_token IS NULL THEN 1 ELSE 0 END)
                       AS n_null_token_buckets
            FROM imp_plan_funnel_census GROUP BY structure_dim
        ),
        corpus AS (SELECT COUNT(*) AS n_rows FROM imp_plan_funnel)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               d.structure_dim, d.n_buckets, d.sum_n_rows,
               d.min_bucket_n_rows, d.max_bucket_n_rows,
               d.n_null_token_buckets,
               c.n_rows AS corpus_n_rows,
               d.sum_n_rows - c.n_rows AS rows_delta
        FROM d CROSS JOIN corpus c CROSS JOIN snap s""")

    cur.execute("DROP VIEW IF EXISTS imp_plan_funnel_summary")
    cur.execute("""CREATE VIEW imp_plan_funnel_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        l AS (
            SELECT COUNT(*) AS n_tickers,
                   COUNT(DISTINCT ticker) AS n_distinct_tickers,
                   SUM(CASE WHEN in_plan=1 THEN 1 ELSE 0 END) AS n_in_plan,
                   SUM(CASE WHEN is_candidate=1 THEN 1 ELSE 0 END)
                       AS n_is_candidate,
                   SUM(CASE WHEN in_selection=1 THEN 1 ELSE 0 END)
                       AS n_in_selection,
                   SUM(CASE WHEN in_top_buys=1 THEN 1 ELSE 0 END)
                       AS n_in_top_buys,
                   SUM(CASE WHEN in_avoid=1 THEN 1 ELSE 0 END) AS n_in_avoid,
                   SUM(CASE WHEN in_excluded=1 THEN 1 ELSE 0 END)
                       AS n_in_excluded,
                   SUM(CASE WHEN has_reason=1 THEN 1 ELSE 0 END)
                       AS n_with_reason,
                   SUM(n_buckets) AS sum_n_buckets,
                   SUM(n_claims) AS total_n_claims,
                   SUM(n_graph_edges) AS total_n_graph_edges,
                   MIN(cand_rank) AS min_cand_rank,
                   MAX(cand_rank) AS max_cand_rank,
                   MIN(cand_composite0) AS min_cand_composite0,
                   MAX(cand_composite0) AS max_cand_composite0
            FROM imp_plan_funnel
        ),
        b AS (SELECT COUNT(*) AS n_census_buckets,
                     COUNT(DISTINCT structure_dim) AS n_census_dims
              FROM imp_plan_funnel_census),
        v AS (SELECT COUNT(*) AS n_conservation_dims,
                     SUM(CASE WHEN rows_delta=0 THEN 1 ELSE 0 END)
                         AS n_dims_conserved
              FROM imp_plan_funnel_conservation)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               l.n_tickers, l.n_distinct_tickers, l.n_in_plan,
               l.n_is_candidate, l.n_in_selection, l.n_in_top_buys,
               l.n_in_avoid, l.n_in_excluded, l.n_with_reason,
               l.sum_n_buckets,
               l.sum_n_buckets - (l.n_in_selection + l.n_in_top_buys
                                  + l.n_in_avoid + l.n_in_excluded
                                  + l.n_is_candidate + l.n_in_plan)
                   AS bucket_delta,
               l.total_n_claims, l.total_n_graph_edges,
               l.min_cand_rank, l.max_cand_rank,
               l.min_cand_composite0, l.max_cand_composite0,
               b.n_census_buckets, b.n_census_dims,
               v.n_conservation_dims, v.n_dims_conserved
        FROM l CROSS JOIN b CROSS JOIN v CROSS JOIN snap s""")



# --- DB-DEPTH step 27: position trade levels vs the OOS last bar -------------
def create_step27_views(cur):
    """DB-DEPTH step 27: the DESCRIPTIVE trade-level surface for §11's
    stop / review / entry-limit levels (PORTFOLIO_PLAN.md §11, C-20261208-7).

    Before step 27 the frozen per-position `trade_json` (BUY LIMIT entry,
    SELL STOP stop_loss, review_level, take_profit, sigma, max loss) was
    stored in imp_plan_positions but NO view exposed it, and nothing put the
    levels next to the realized OOS window (imp_oos_window). Two query-time
    views over imp_* ONLY, pinned to the imp_plan_snapshot_current sha256/asof:

    imp_position_trade_levels: 1 row per frozen position (12). VERBATIM
      trade_json fields via json_extract (order, entry_limit,
      entry_valid_trading_days, stop_loss, stop_loss_pct, stop_order,
      review_level, review_note, take_profit, sigma_month_pct,
      max_loss_if_stopped_dollars); VERBATIM imp_oos_window endpoints
      (asof_close, last_close, last_price_date, oos_return, n_oos_bars)
      joined 1:1 on the PRIMARY KEY ticker. Plain level-vs-price distances
      (entry_limit vs asof_close, stop_loss vs last_close, review_level vs
      last_close): NULL when either leg is NULL, NULLIF on the denominator.
      last_bar_below_stop / last_bar_at_or_above_review are 0/1 comparisons
      of the LAST BAR ONLY against the frozen level (NULL when either leg is
      missing). They are NOT a triggered order, NOT a path event, and NOT a
      verdict.

    imp_position_trade_levels_summary: 1 structural row of counts (rows vs
      imp_plan_positions with rows_delta, order/stop/review/take-profit
      presence, priced-last-bar and last-bar level-comparison counts).

    Deliberately NOT computed here (deferred, needs the daily close path):
    whether a stop or review level was touched inside the OOS window (path
    min/max), max drawdown, stop hit-rate, sizing or any stop/trade policy.
    Those stay with the engine/<month>.books.json and §11's grading.

    NO stance, score, weight beyond the frozen trade fields, verdict,
    severity, IC/beta/Sharpe/drawdown, churn/cost-drag or invented
    relationship. Guardrails: imp_*-only, pinned sha256/asof, NEVER
    date('now'), every 1:1 leg joined on its PK, COALESCE-to-0 on counts only,
    NULLIF on every denominator, NULLIF(TRIM()) text (NULL never ''/0.0),
    no CAST of text to REAL, DROP VIEW before CREATE, UNION ALL not UNION.
    Rejected premise: none this step (the trade levels and OOS window both
    exist as imp_ columns; probed before building).
    """
    cur.execute("DROP VIEW IF EXISTS imp_position_trade_levels_summary")
    cur.execute("DROP VIEW IF EXISTS imp_position_trade_levels")
    cur.execute("""CREATE VIEW imp_position_trade_levels AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        tl AS (
            SELECT ticker, weight, entry_price, entry_date,
                   json_extract(trade_json, '$.order') AS order_type,
                   json_extract(trade_json, '$.entry_limit') AS entry_limit,
                   json_extract(trade_json, '$.entry_valid_trading_days') AS entry_valid_trading_days,
                   json_extract(trade_json, '$.stop_loss') AS stop_loss,
                   json_extract(trade_json, '$.stop_loss_pct') AS stop_loss_pct,
                   NULLIF(TRIM(json_extract(trade_json, '$.stop_order')), '') AS stop_order,
                   json_extract(trade_json, '$.review_level') AS review_level,
                   NULLIF(TRIM(json_extract(trade_json, '$.review_note')), '') AS review_note,
                   json_extract(trade_json, '$.take_profit') AS take_profit,
                   json_extract(trade_json, '$.sigma_month_pct') AS sigma_month_pct,
                   json_extract(trade_json, '$.max_loss_if_stopped_dollars') AS max_loss_if_stopped_dollars
            FROM imp_plan_positions
        )
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               tl.ticker, tl.weight, tl.entry_price, tl.entry_date,
               tl.order_type, tl.entry_limit, tl.entry_valid_trading_days,
               tl.stop_loss, tl.stop_loss_pct, tl.stop_order,
               tl.review_level, tl.review_note, tl.take_profit,
               tl.sigma_month_pct, tl.max_loss_if_stopped_dollars,
               w.asof_price_date, w.asof_close,
               w.last_price_date, w.last_close, w.oos_return, w.n_oos_bars,
               CASE WHEN tl.entry_limit IS NULL OR w.asof_close IS NULL THEN NULL
                    ELSE tl.entry_limit / NULLIF(w.asof_close, 0) - 1 END AS entry_limit_vs_asof_close_pct,
               CASE WHEN tl.stop_loss IS NULL OR w.last_close IS NULL THEN NULL
                    ELSE tl.stop_loss / NULLIF(w.last_close, 0) - 1 END AS stop_vs_last_close_pct,
               CASE WHEN tl.review_level IS NULL OR w.last_close IS NULL THEN NULL
                    ELSE tl.review_level / NULLIF(w.last_close, 0) - 1 END AS review_vs_last_close_pct,
               CASE WHEN tl.stop_loss IS NULL OR w.last_close IS NULL THEN NULL
                    WHEN w.last_close < tl.stop_loss THEN 1 ELSE 0 END AS last_bar_below_stop,
               CASE WHEN tl.review_level IS NULL OR w.last_close IS NULL THEN NULL
                    WHEN w.last_close >= tl.review_level THEN 1 ELSE 0 END AS last_bar_at_or_above_review
        FROM tl
        LEFT JOIN snap s ON 1=1
        LEFT JOIN imp_oos_window w ON w.ticker = tl.ticker
    """)
    cur.execute("""CREATE VIEW imp_position_trade_levels_summary AS
        SELECT COUNT(*) AS n_rows,
               (SELECT COUNT(*) FROM imp_plan_positions) AS n_positions,
               COUNT(*) - (SELECT COUNT(*) FROM imp_plan_positions) AS rows_delta,
               COALESCE(SUM(CASE WHEN order_type IS NOT NULL THEN 1 ELSE 0 END), 0) AS n_with_order,
               COALESCE(SUM(CASE WHEN order_type = 'BUY LIMIT' THEN 1 ELSE 0 END), 0) AS n_buy_limit,
               COALESCE(SUM(CASE WHEN stop_loss IS NOT NULL THEN 1 ELSE 0 END), 0) AS n_with_stop,
               COALESCE(SUM(CASE WHEN review_level IS NOT NULL THEN 1 ELSE 0 END), 0) AS n_with_review,
               COALESCE(SUM(CASE WHEN take_profit IS NOT NULL THEN 1 ELSE 0 END), 0) AS n_with_take_profit,
               COALESCE(SUM(CASE WHEN last_close IS NOT NULL THEN 1 ELSE 0 END), 0) AS n_priced_last_bar,
               COALESCE(SUM(CASE WHEN last_bar_below_stop = 1 THEN 1 ELSE 0 END), 0) AS n_last_bar_below_stop,
               COALESCE(SUM(CASE WHEN last_bar_at_or_above_review = 1 THEN 1 ELSE 0 END), 0) AS n_last_bar_at_or_above_review
        FROM imp_position_trade_levels
    """)


# --- DB-DEPTH step 28: frozen-position OOS close path vs stop / review --------
def import_position_close_path(cur, now):
    """DB-DEPTH step 28: materialize the DAILY CLOSES of each frozen position
    strictly after asof_price_date (the same OOS window as step 15's
    n_oos_bars), read READ-ONLY from canonical `prices`.

    Why materialized: the step-28 views must stay imp_*-only (step 22
    convention), and canonical `prices` cannot sit in a view FROM/JOIN. Per
    (ticker,date) a duplicate canonical row keeps the LAST inserted rowid, the
    same tie-break as step 15's window. Idempotent upsert keyed on
    (plan_sha256, ticker, date); rows of other snapshots and vanished bars are
    pruned. Canonical untouched. Close values are VERBATIM (no adjustment).
    """
    snap = cur.execute(
        "SELECT sha256, asof FROM imp_plan_snapshot_current").fetchone()
    sha, asof = (snap[0], snap[1]) if snap else ("", "")
    asof_price_date = cur.execute(
        "SELECT MAX(date) FROM prices WHERE date <= ?", (asof,)).fetchone()[0]
    tickers = [r[0] for r in cur.execute(
        "SELECT DISTINCT ticker FROM imp_plan_positions "
        "WHERE ticker IS NOT NULL ORDER BY ticker")]
    rows = {}
    if asof_price_date and tickers:
        ph = ",".join("?" for _ in tickers)
        for t, d, c in cur.execute(
                "SELECT ticker, date, close FROM prices WHERE ticker IN (" + ph +
                ") AND close IS NOT NULL AND date > ? ORDER BY rowid",
                tuple(tickers) + (asof_price_date,)):
            rows[(t, d)] = c   # later rowid overwrites an earlier duplicate
    stale_other = cur.execute(
        "DELETE FROM imp_position_close_path WHERE plan_sha256 IS NOT ?",
        (sha,)).rowcount
    existing = {(r[0], r[1]): r[2] for r in cur.execute(
        "SELECT ticker, date, close FROM imp_position_close_path "
        "WHERE plan_sha256 = ?", (sha,))}
    inserted = updated = skipped = 0
    seen = set()
    for (t, d), c in rows.items():
        seen.add((t, d))
        if (t, d) not in existing:
            cur.execute("INSERT INTO imp_position_close_path "
                        "(plan_sha256, ticker, date, close, imported_at) "
                        "VALUES (?,?,?,?,?)", (sha, t, d, c, now))
            inserted += 1
        elif existing[(t, d)] != c:
            cur.execute("UPDATE imp_position_close_path SET close=?, "
                        "imported_at=? WHERE plan_sha256=? AND ticker=? "
                        "AND date=?", (c, now, sha, t, d))
            updated += 1
        else:
            skipped += 1
    stale = sorted(set(existing) - seen)
    for t, d in stale:
        cur.execute("DELETE FROM imp_position_close_path WHERE plan_sha256=? "
                    "AND ticker=? AND date=?", (sha, t, d))
    return {"rows": len(rows), "tickers": len(tickers),
            "asof_price_date": asof_price_date, "inserted": inserted,
            "updated": updated, "skipped": skipped,
            "stale_deleted": len(stale), "other_sha_deleted": stale_other}


def create_step28_views(cur):
    """DB-DEPTH step 28: the DESCRIPTIVE close-path surface that step 27
    deferred ('whether a stop or review level was touched inside the OOS
    window', needs the daily close path).

    imp_position_path_levels: 1 row per frozen position (12), 1:1 on the
      PRIMARY KEY ticker of imp_position_trade_levels. Per position, over the
      DAILY CLOSES strictly after asof_price_date (imp_position_close_path):
      n_path_closes (COUNT of closes, COALESCE-to-0), path min/max close with
      their first dates, closes below stop_loss and at/above review_level
      (counts and first dates), two 0/1 flags any_close_below_stop_in_oos /
      any_close_at_or_above_review_in_oos, and path_bars_delta = n_path_closes
      minus imp_oos_window.n_oos_bars (conservation, expected 0).

    STATED SEMANTICS (the view is misread without these):
      - CLOSE-BASED, NOT INTRADAY. A close below stop_loss does not say a
        SELL STOP order would have filled (the order is on price, intraday);
        intraday lows/highs are not in our data.
      - stop_loss is an ABSOLUTE price, frozen as entry_limit * (1 - 30%)
        (the trade_json stop_loss_pct); it is NOT anchored to asof_close.
      - review_level is a thesis re-check level (trade_json review_note),
        NOT an automatic sell and NOT a take-profit; take_profit is verbatim.
      - The 0/1 flags are NULL when there is no close path or no level,
        and 0 when a path exists and no close crossed the level. NULL stays
        NULL, never 0.0; counts are COALESCE-to-0 only when a path exists.

    imp_position_path_levels_summary: 1 structural row (rows vs
      imp_plan_positions rows_delta, positions with a path, closes total,
      path/bar mismatches, flag counts). No AVG rollup, no verdict.

    NO stop-hit rate, drawdown, slippage/fill model, stop-policy or sizing
    verdict, severity, IC/beta/Sharpe, stance or invented relationship.
    Those stay with the engine / <month>.books.json (§5, §7, §11).
    Guardrails: imp_*-only views pinned to imp_plan_snapshot_current sha256,
    NEVER date('now'), every 1:N leg collapsed in its OWN GROUP BY ticker CTE,
    NULLIF on the denominators, no CAST text-to-REAL, DROP VIEW before CREATE,
    UNION-free. Rejected premise: none (probed: imp_position_trade_levels
    carries stop/review/asof_close/last_bar_* and imp_oos_window carries
    n_oos_bars; canonical prices is (ticker, date, close)).
    """
    cur.execute("DROP VIEW IF EXISTS imp_position_path_levels_summary")
    cur.execute("DROP VIEW IF EXISTS imp_position_path_levels")
    cur.execute("""CREATE VIEW imp_position_path_levels AS
        WITH
        pth AS (
            SELECT ticker, date, close FROM imp_position_close_path
            WHERE plan_sha256 = (SELECT sha256 FROM imp_plan_snapshot_current)
        ),
        agg AS (
            SELECT ticker, COUNT(close) AS n_path_closes,
                   MIN(close) AS path_min_close, MAX(close) AS path_max_close,
                   MIN(date) AS path_first_date, MAX(date) AS path_last_date
            FROM pth GROUP BY ticker
        ),
        mn_d AS (
            SELECT p.ticker, MIN(p.date) AS path_min_close_date
            FROM pth p JOIN agg a ON a.ticker = p.ticker
                                 AND p.close = a.path_min_close
            GROUP BY p.ticker
        ),
        mx_d AS (
            SELECT p.ticker, MIN(p.date) AS path_max_close_date
            FROM pth p JOIN agg a ON a.ticker = p.ticker
                                 AND p.close = a.path_max_close
            GROUP BY p.ticker
        ),
        stp AS (
            SELECT p.ticker,
                   SUM(CASE WHEN p.close < t.stop_loss THEN 1 ELSE 0 END)
                       AS n_below_stop,
                   MIN(CASE WHEN p.close < t.stop_loss THEN p.date END)
                       AS first_below_stop_date
            FROM pth p JOIN imp_position_trade_levels t ON t.ticker = p.ticker
            WHERE t.stop_loss IS NOT NULL
            GROUP BY p.ticker
        ),
        rvw AS (
            SELECT p.ticker,
                   SUM(CASE WHEN p.close >= t.review_level THEN 1 ELSE 0 END)
                       AS n_at_or_above_review,
                   MIN(CASE WHEN p.close >= t.review_level THEN p.date END)
                       AS first_at_or_above_review_date
            FROM pth p JOIN imp_position_trade_levels t ON t.ticker = p.ticker
            WHERE t.review_level IS NOT NULL
            GROUP BY p.ticker
        )
        SELECT tl.plan_sha256, tl.ticker,
               tl.entry_limit, tl.stop_loss, tl.review_level, tl.take_profit,
               tl.asof_close, tl.last_close, tl.last_price_date, tl.n_oos_bars,
               COALESCE(a.n_path_closes, 0) AS n_path_closes,
               a.path_first_date, a.path_last_date,
               a.path_min_close, mn.path_min_close_date,
               a.path_max_close, mx.path_max_close_date,
               CASE WHEN a.path_min_close IS NULL OR tl.stop_loss IS NULL THEN NULL
                    ELSE a.path_min_close / NULLIF(tl.stop_loss, 0) - 1
               END AS path_min_close_vs_stop_pct,
               CASE WHEN a.path_max_close IS NULL OR tl.review_level IS NULL THEN NULL
                    ELSE a.path_max_close / NULLIF(tl.review_level, 0) - 1
               END AS path_max_close_vs_review_pct,
               CASE WHEN COALESCE(a.n_path_closes, 0) = 0 OR tl.stop_loss IS NULL
                    THEN NULL ELSE COALESCE(stp.n_below_stop, 0) END
                   AS n_closes_below_stop,
               stp.first_below_stop_date,
               CASE WHEN COALESCE(a.n_path_closes, 0) = 0 OR tl.stop_loss IS NULL
                    THEN NULL
                    WHEN COALESCE(stp.n_below_stop, 0) > 0 THEN 1 ELSE 0
               END AS any_close_below_stop_in_oos,
               CASE WHEN COALESCE(a.n_path_closes, 0) = 0 OR tl.review_level IS NULL
                    THEN NULL ELSE COALESCE(rvw.n_at_or_above_review, 0) END
                   AS n_closes_at_or_above_review,
               rvw.first_at_or_above_review_date,
               CASE WHEN COALESCE(a.n_path_closes, 0) = 0 OR tl.review_level IS NULL
                    THEN NULL
                    WHEN COALESCE(rvw.n_at_or_above_review, 0) > 0 THEN 1 ELSE 0
               END AS any_close_at_or_above_review_in_oos,
               tl.last_bar_below_stop, tl.last_bar_at_or_above_review,
               CASE WHEN tl.n_oos_bars IS NULL THEN NULL
                    ELSE COALESCE(a.n_path_closes, 0) - tl.n_oos_bars
               END AS path_bars_delta
        FROM imp_position_trade_levels tl
        LEFT JOIN agg a ON a.ticker = tl.ticker
        LEFT JOIN mn_d mn ON mn.ticker = tl.ticker
        LEFT JOIN mx_d mx ON mx.ticker = tl.ticker
        LEFT JOIN stp ON stp.ticker = tl.ticker
        LEFT JOIN rvw ON rvw.ticker = tl.ticker
    """)
    cur.execute("""CREATE VIEW imp_position_path_levels_summary AS
        SELECT COUNT(*) AS n_rows,
               (SELECT COUNT(*) FROM imp_plan_positions) AS n_positions,
               COUNT(*) - (SELECT COUNT(*) FROM imp_plan_positions) AS rows_delta,
               COALESCE(SUM(CASE WHEN n_path_closes > 0 THEN 1 ELSE 0 END), 0)
                   AS n_with_path,
               COALESCE(SUM(n_path_closes), 0) AS n_path_closes_total,
               COALESCE(SUM(CASE WHEN path_bars_delta <> 0 THEN 1 ELSE 0 END), 0)
                   AS n_path_bars_mismatch,
               COALESCE(SUM(CASE WHEN any_close_below_stop_in_oos = 1
                                 THEN 1 ELSE 0 END), 0)
                   AS n_any_close_below_stop,
               COALESCE(SUM(CASE WHEN any_close_at_or_above_review_in_oos = 1
                                 THEN 1 ELSE 0 END), 0)
                   AS n_any_close_at_or_above_review,
               COALESCE(SUM(CASE WHEN last_bar_below_stop = 1
                                 THEN 1 ELSE 0 END), 0) AS n_last_bar_below_stop,
               COALESCE(SUM(CASE WHEN last_bar_at_or_above_review = 1
                                 THEN 1 ELSE 0 END), 0)
                   AS n_last_bar_at_or_above_review
        FROM imp_position_path_levels
    """)


def create_step29_views(cur):
    """DB-DEPTH step 29: DESCRIPTIVE full tier mix of the claims linked to each
    frozen position. Step 9 (imp_position_claim_coverage) counts only the
    sizing-eligible classes; the T3/T4/UNRESOLVED/UNTAGGED links were visible
    only inside n_claims. This breaks every linked claim down by its
    firewall_class, so the viewer can show what sits under a position without
    implying that it is sized.

    imp_position_claim_tier_mix: 1 row per frozen position (LEFT JOIN from
      imp_plan_positions, so a position with no links still shows with
      has_links=0 and zero counts). Six per-class counts plus n_other_class
      (any class outside the six-value vocabulary, incl. NULL, so unknown tags
      stay visible), n_links, the is_current / expired / within_window /
      sizing_eligible counts, and mix_delta = sum of the seven class counts
      minus n_links (conservation, expected 0). The 1:N leg is collapsed in its
      OWN GROUP BY ticker CTE. plan_sha256 = imp_plan_snapshot_current sha256.
    imp_position_claim_tier_mix_summary: 1 structural row (positions vs rows,
      links total vs imp_position_claim_links, mix_delta total, class totals).

    STATED SEMANTICS:
      - The class is the claim's own tier tag mapped to firewall_class (step 9):
        CONFIRMED->T1_PRIMARY, REPORTED->T2_REPORTED, UNCONFIRMED->T3_UNCONFIRMED,
        RUMOR->T4_RUMOR, UNRESOLVED, UNTAGGED. Verbatim tag, not re-graded.
      - A class count is NOT a sizing or firewall verdict. The T2 two-domain
        check and sizing_eligible stay in imp_position_claim_coverage and with
        §5 / the engine. No weighting, score, stance, IC or invented relationship.
      - Counts only; COALESCE-to-0 on counts; no CAST text-to-REAL; NEVER
        date('now'). DROP VIEW before CREATE; imp_*-only; UNION-free.
    Rejected/adapted premise: imp_plan_positions has no plan_sha256 column
    (PRIMARY KEY ticker), so the snapshot pin is a subselect on
    imp_plan_snapshot_current. Probed live: imp_position_claim_links carries
    ticker, claim_id, tier, firewall_class, is_current, expired, within_window,
    sizing_eligible.
    """
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_tier_mix_summary")
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_tier_mix")
    cur.execute("""CREATE VIEW imp_position_claim_tier_mix AS
        WITH
        lk AS (
            SELECT ticker,
                   COUNT(*) AS n_links,
                   SUM(CASE WHEN firewall_class = 'T1_PRIMARY' THEN 1 ELSE 0 END)
                       AS n_t1_primary,
                   SUM(CASE WHEN firewall_class = 'T2_REPORTED' THEN 1 ELSE 0 END)
                       AS n_t2_reported,
                   SUM(CASE WHEN firewall_class = 'T3_UNCONFIRMED' THEN 1 ELSE 0 END)
                       AS n_t3_unconfirmed,
                   SUM(CASE WHEN firewall_class = 'T4_RUMOR' THEN 1 ELSE 0 END)
                       AS n_t4_rumor,
                   SUM(CASE WHEN firewall_class = 'UNRESOLVED' THEN 1 ELSE 0 END)
                       AS n_unresolved,
                   SUM(CASE WHEN firewall_class = 'UNTAGGED' THEN 1 ELSE 0 END)
                       AS n_untagged,
                   SUM(CASE WHEN firewall_class IS NULL OR firewall_class NOT IN
                            ('T1_PRIMARY','T2_REPORTED','T3_UNCONFIRMED',
                             'T4_RUMOR','UNRESOLVED','UNTAGGED')
                            THEN 1 ELSE 0 END) AS n_other_class,
                   SUM(CASE WHEN is_current = 1 THEN 1 ELSE 0 END) AS n_current,
                   SUM(CASE WHEN expired = 1 THEN 1 ELSE 0 END) AS n_expired,
                   SUM(CASE WHEN within_window = 1 THEN 1 ELSE 0 END)
                       AS n_within_window,
                   SUM(CASE WHEN sizing_eligible = 1 THEN 1 ELSE 0 END)
                       AS n_sizing_eligible
            FROM imp_position_claim_links
            GROUP BY ticker
        )
        SELECT (SELECT sha256 FROM imp_plan_snapshot_current) AS plan_sha256,
               p.ticker, p.weight,
               CASE WHEN lk.ticker IS NULL THEN 0 ELSE 1 END AS has_links,
               COALESCE(lk.n_links, 0) AS n_links,
               COALESCE(lk.n_t1_primary, 0) AS n_t1_primary,
               COALESCE(lk.n_t2_reported, 0) AS n_t2_reported,
               COALESCE(lk.n_t3_unconfirmed, 0) AS n_t3_unconfirmed,
               COALESCE(lk.n_t4_rumor, 0) AS n_t4_rumor,
               COALESCE(lk.n_unresolved, 0) AS n_unresolved,
               COALESCE(lk.n_untagged, 0) AS n_untagged,
               COALESCE(lk.n_other_class, 0) AS n_other_class,
               COALESCE(lk.n_current, 0) AS n_current,
               COALESCE(lk.n_expired, 0) AS n_expired,
               COALESCE(lk.n_within_window, 0) AS n_within_window,
               COALESCE(lk.n_sizing_eligible, 0) AS n_sizing_eligible,
               (COALESCE(lk.n_t1_primary, 0) + COALESCE(lk.n_t2_reported, 0)
                + COALESCE(lk.n_t3_unconfirmed, 0) + COALESCE(lk.n_t4_rumor, 0)
                + COALESCE(lk.n_unresolved, 0) + COALESCE(lk.n_untagged, 0)
                + COALESCE(lk.n_other_class, 0)) - COALESCE(lk.n_links, 0)
                   AS mix_delta
        FROM imp_plan_positions p
        LEFT JOIN lk ON lk.ticker = p.ticker
    """)
    cur.execute("""CREATE VIEW imp_position_claim_tier_mix_summary AS
        SELECT COUNT(*) AS n_rows,
               (SELECT COUNT(*) FROM imp_plan_positions) AS n_positions,
               COUNT(*) - (SELECT COUNT(*) FROM imp_plan_positions) AS rows_delta,
               COALESCE(SUM(has_links), 0) AS n_positions_with_links,
               COALESCE(SUM(n_links), 0) AS n_links_total,
               (SELECT COUNT(*) FROM imp_position_claim_links) AS n_links_table,
               COALESCE(SUM(n_links), 0)
                   - (SELECT COUNT(*) FROM imp_position_claim_links) AS links_delta,
               COALESCE(SUM(mix_delta), 0) AS mix_delta_total,
               COALESCE(SUM(n_t1_primary), 0) AS n_t1_primary,
               COALESCE(SUM(n_t2_reported), 0) AS n_t2_reported,
               COALESCE(SUM(n_t3_unconfirmed), 0) AS n_t3_unconfirmed,
               COALESCE(SUM(n_t4_rumor), 0) AS n_t4_rumor,
               COALESCE(SUM(n_unresolved), 0) AS n_unresolved,
               COALESCE(SUM(n_untagged), 0) AS n_untagged,
               COALESCE(SUM(n_other_class), 0) AS n_other_class,
               COALESCE(SUM(n_sizing_eligible), 0) AS n_sizing_eligible
        FROM imp_position_claim_tier_mix
    """)


# --- DB-DEPTH step 30: analyst-ratings coverage over the LIVE universe --------
def create_step30_views(cur):
    """DB-DEPTH step 30: DESCRIPTIVE coverage of the engine's per-ticker ratings
    artifact (imp_plan_ratings) against the LIVE universe (imp_membership_current).
    Before step 30 no view read imp_plan_ratings. The live universe has grown past
    the ratings artifact: membership 445 live names vs 405 ratings rows, so 40 live
    names have no ratings row at all. This makes that gap queryable.

    imp_ratings_coverage: 1 row per LIVE membership name (LEFT JOIN from
      imp_membership_current; retired names excluded by its valid_to IS NULL).
      VERBATIM analyst_key / rec_mean / target_mean / upside_pct / analyst_n from
      imp_plan_ratings (1:1 on ticker, checked by the summary), plus 0/1
      presence flags (has_ratings, has_rec_mean, has_target_mean, has_analyst_n)
      and in_plan / is_candidate from DISTINCT-ticker CTEs.
    imp_ratings_coverage_census: buckets over a FIXED ORDERED 7-dim vocabulary
      via UNION ALL of 1:1 per-row tags (no fanout). The NULL analyst_key bucket
      is the no-ratings-row census, kept distinct from the literal 'none' token.
    imp_ratings_coverage_conservation: per dim, sum of bucket counts vs corpus
      rows (rows_delta expected 0).
    imp_ratings_coverage_summary: 1 structural row of counts (live vs rows,
      rows_delta, ratings rows not in the live set, rows with each field, in-plan
      and candidate names without ratings).

    STATED SEMANTICS:
      - Verbatim values only. No consensus, target, upside or rating is computed,
        re-derived or backfilled; a missing ratings row stays NULL, never 0.0.
      - 'none' is the artifact's own analyst_key token (no analyst coverage), kept
        verbatim and not mapped to NULL or to a verdict.
      - Counts and presence flags only. No stance, score, weight, verdict,
        severity, IC/beta/Sharpe, staleness, revalidation policy or relationship.
      - Rejected premise: none. Probed live first (imp_plan_ratings 405 rows, 405
        distinct tickers, 0 tickers outside the live universe, 40 live names
        without a row, analyst_key tokens buy/hold/none/strong_buy/underperform).
      - Snapshot pin = imp_plan_snapshot_current sha256. NEVER date('now').
        DROP VIEW before CREATE; UNION ALL; COALESCE-to-0 on counts only; no CAST
        text-to-REAL; imp_*-only FROM/JOIN.
    """
    cur.execute("DROP VIEW IF EXISTS imp_ratings_coverage_summary")
    cur.execute("DROP VIEW IF EXISTS imp_ratings_coverage_conservation")
    cur.execute("DROP VIEW IF EXISTS imp_ratings_coverage_census")
    cur.execute("DROP VIEW IF EXISTS imp_ratings_coverage")
    cur.execute("""CREATE VIEW imp_ratings_coverage AS
        WITH
        pp AS (SELECT DISTINCT ticker FROM imp_plan_positions),
        pc AS (SELECT DISTINCT ticker FROM imp_plan_candidates)
        SELECT (SELECT sha256 FROM imp_plan_snapshot_current) AS plan_sha256,
               m.ticker, m.valid_from, m.source_wave,
               CASE WHEN r.ticker IS NULL THEN 0 ELSE 1 END AS has_ratings,
               r.analyst_key, r.rec_mean, r.target_mean, r.upside_pct, r.analyst_n,
               CASE WHEN r.rec_mean IS NULL THEN 0 ELSE 1 END AS has_rec_mean,
               CASE WHEN r.target_mean IS NULL THEN 0 ELSE 1 END AS has_target_mean,
               CASE WHEN r.analyst_n IS NULL THEN 0 ELSE 1 END AS has_analyst_n,
               CASE WHEN pp.ticker IS NULL THEN 0 ELSE 1 END AS in_plan,
               CASE WHEN pc.ticker IS NULL THEN 0 ELSE 1 END AS is_candidate
        FROM imp_membership_current m
        LEFT JOIN imp_plan_ratings r ON r.ticker = m.ticker
        LEFT JOIN pp ON pp.ticker = m.ticker
        LEFT JOIN pc ON pc.ticker = m.ticker
    """)
    cur.execute("""CREATE VIEW imp_ratings_coverage_census AS
        SELECT 'in_plan' AS structure_dim, in_plan AS structure_token, COUNT(*) AS n_rows
          FROM imp_ratings_coverage GROUP BY in_plan
        UNION ALL
        SELECT 'is_candidate', is_candidate, COUNT(*)
          FROM imp_ratings_coverage GROUP BY is_candidate
        UNION ALL
        SELECT 'has_ratings', has_ratings, COUNT(*)
          FROM imp_ratings_coverage GROUP BY has_ratings
        UNION ALL
        SELECT 'analyst_key', analyst_key, COUNT(*)
          FROM imp_ratings_coverage GROUP BY analyst_key
        UNION ALL
        SELECT 'has_rec_mean', has_rec_mean, COUNT(*)
          FROM imp_ratings_coverage GROUP BY has_rec_mean
        UNION ALL
        SELECT 'has_target_mean', has_target_mean, COUNT(*)
          FROM imp_ratings_coverage GROUP BY has_target_mean
        UNION ALL
        SELECT 'has_analyst_n', has_analyst_n, COUNT(*)
          FROM imp_ratings_coverage GROUP BY has_analyst_n
    """)
    cur.execute("""CREATE VIEW imp_ratings_coverage_conservation AS
        SELECT structure_dim,
               COUNT(*) AS n_buckets,
               COALESCE(SUM(n_rows), 0) AS sum_n_rows,
               (SELECT COUNT(*) FROM imp_ratings_coverage) AS corpus_rows,
               COALESCE(SUM(n_rows), 0) - (SELECT COUNT(*) FROM imp_ratings_coverage)
                   AS rows_delta
        FROM imp_ratings_coverage_census
        GROUP BY structure_dim
    """)
    cur.execute("""CREATE VIEW imp_ratings_coverage_summary AS
        SELECT (SELECT COUNT(*) FROM imp_membership_current) AS n_live,
               COUNT(*) AS n_rows,
               COUNT(*) - (SELECT COUNT(*) FROM imp_membership_current) AS rows_delta,
               COALESCE(SUM(has_ratings), 0) AS n_with_ratings,
               COUNT(*) - COALESCE(SUM(has_ratings), 0) AS n_without_ratings,
               (SELECT COUNT(*) FROM imp_plan_ratings) AS n_ratings_table,
               (SELECT COUNT(*) FROM imp_plan_ratings) - COALESCE(SUM(has_ratings), 0)
                   AS n_ratings_not_live,
               COALESCE(SUM(has_rec_mean), 0) AS n_with_rec_mean,
               COALESCE(SUM(has_target_mean), 0) AS n_with_target_mean,
               COALESCE(SUM(has_analyst_n), 0) AS n_with_analyst_n,
               COALESCE(SUM(CASE WHEN analyst_key = 'none' THEN 1 ELSE 0 END), 0)
                   AS n_analyst_key_none,
               COALESCE(SUM(CASE WHEN in_plan = 1 AND has_ratings = 0 THEN 1 ELSE 0 END), 0)
                   AS n_in_plan_without_ratings,
               COALESCE(SUM(CASE WHEN is_candidate = 1 AND has_ratings = 0 THEN 1 ELSE 0 END), 0)
                   AS n_candidates_without_ratings
        FROM imp_ratings_coverage
    """)


# --- DB-DEPTH step 31: v6 forecast-config provenance + current.json extras ---
def create_step31_views(cur):
    """DB-DEPTH step 31: DESCRIPTIVE provenance of the v6 forecast-engine
    configuration and an inventory of the captured current.json extras blocks
    (§9 item 2 'Import live current.json fully; viewer must answer from DB
    alone', §11 forecast grading, §8 'Next' decision chain). Before step 31
    ZERO imp_* views referenced imp_plan_v6, imp_plan_meta,
    imp_plan_llm_review, imp_plan_extras or imp_plan_hypotheses, so the engine's
    forecast configuration (tournament weights, ripple residuals, hold-band
    kept names) and which extras blocks were captured were unqueryable from the
    DB alone.

    Six query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/month/asof:

    imp_plan_v6_config: 1 row (v6 CTE LIMIT 1), VERBATIM active /
      forecast_month / n_forecasts / gap_mom_corr / ripple_mom_corr / note and
      the four JSON blobs verbatim; has_* 0/1 presence flags; NULL-guarded
      json_array_length entry counts (NULL, never 0.0, when the blob is not an
      array); VERBATIM diagnostics ripple_n / n_forecasts via json_extract;
      n_extras_blocks count.
    imp_v6_tournament_weights: UNION ALL of a FIXED ORDERED 3-key model
      vocabulary (verified against the live tournament_weights_json); an absent
      key is filtered, never backfilled. tournament_weight is VERBATIM
      json_extract on the numeric JSON literal (REAL, no CAST text-to-REAL).
    imp_v6_ripple_top: UNION ALL of a FIXED ORDERED 25-index vocabulary (=
      diagnostics ripple_n) over ripple_top_json; in_plan / is_candidate from
      DISTINCT-ticker CTEs (descriptive membership flags, NO new relationship).
    imp_v6_hold_band_kept: UNION ALL of a FIXED ORDERED 12-index vocabulary
      over hold_band_kept_json; in_plan / is_candidate plus the VERBATIM
      hold_band flag from a 1:1 imp_plan_forecasts CTE.
    imp_plan_extras_inventory: 9 rows, 1:1 with imp_plan_extras; VERBATIM
      block / n_rows, descriptive json_kind (json_type), json_chars (length),
      has_json 0/1, NULL-guarded n_json_items (arrays only).
    imp_plan_v6_config_summary: 1 structural row of counts/extremes + signed
      rows_delta conservation checks (no AVG rollup, no verdict).

    STATED SEMANTICS:
      - Verbatim config metadata only. gap_mom_corr / ripple_mom_corr / residual
        / tournament_weight / hold_band are upstream engine diagnostics kept
        verbatim, NOT recomputed correlations, scores, weights or grades.
      - NO stance, score, verdict, severity, IC/correlation computed, beta,
        Sharpe, drawdown, Brier/grading, pinball, interval coverage, hit rate,
        churn/cost-drag/turnover, revalidation policy, firewall/sizing pass or
        invented relationship. §7's interval-coverage/pinball/Brier GRADING,
        §4's strongest opposing claim and §5 sizing stay with Claude / the
        engine / <month>.books.json.
      - Guardrails: imp_*-only FROM/JOIN (CTE-aware), pinned sha256/asof,
        NEVER date('now')/CURRENT_DATE; no CAST of text to REAL; no json_each
        in a FROM/JOIN (JSON unpacked via json_extract in SELECT + the Python
        fixed vocabularies, step-22/25 convention); every 1:N leg in its OWN
        CTE; COALESCE-to-0 on counts only; UNION ALL not UNION; DROP VIEW
        before CREATE; brier/base_rate/lane OUT (step-13..18/23 parity).
      - Rejected premise: none. Probed live first (imp_plan_v6 1 row,
        imp_plan_extras 9 blocks, imp_plan_hypotheses 0 rows, tournament keys
        carry '@' and '-' -> quoted JSON paths, sqlite 3.53.1 json_extract /
        json_type / json_array_length verified). Hy4 design 2nd opinion was
        requested (stocky_agy.py --label step31-design) but returned exit 4
        (research-lead daily cap 400 reached, auto mode); the live schema and
        PORTFOLIO_PLAN.md are the authority, files win.
    """
    TOURNAMENT_KEYS = ["claude-opus@claude-opus-5-5",
                       "claude-sonnet@claude-sonnet-5-5",
                       "gemini-neon@gemini-4-neon-medium"]
    RIPPLE_IDX = list(range(25))
    HOLD_IDX = list(range(12))

    cur.execute("DROP VIEW IF EXISTS imp_plan_v6_config_summary")
    cur.execute("DROP VIEW IF EXISTS imp_plan_extras_inventory")
    cur.execute("DROP VIEW IF EXISTS imp_v6_hold_band_kept")
    cur.execute("DROP VIEW IF EXISTS imp_v6_ripple_top")
    cur.execute("DROP VIEW IF EXISTS imp_v6_tournament_weights")
    cur.execute("DROP VIEW IF EXISTS imp_plan_v6_config")

    cur.execute("""CREATE VIEW imp_plan_v6_config AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        v6 AS (SELECT * FROM imp_plan_v6 LIMIT 1)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               v.active, v.forecast_month, v.n_forecasts,
               v.gap_mom_corr, v.ripple_mom_corr, v.note,
               v.tournament_weights_json, v.ripple_top_json,
               v.hold_band_kept_json, v.diagnostics_json,
               CASE WHEN v.tournament_weights_json IS NULL THEN 0 ELSE 1 END
                   AS has_tournament_weights,
               CASE WHEN v.ripple_top_json IS NULL THEN 0 ELSE 1 END
                   AS has_ripple_top,
               CASE WHEN v.hold_band_kept_json IS NULL THEN 0 ELSE 1 END
                   AS has_hold_band_kept,
               CASE WHEN v.diagnostics_json IS NULL THEN 0 ELSE 1 END
                   AS has_diagnostics,
               CASE WHEN json_type(v.ripple_top_json) = 'array'
                    THEN json_array_length(v.ripple_top_json) END
                   AS n_ripple_top_entries,
               CASE WHEN json_type(v.hold_band_kept_json) = 'array'
                    THEN json_array_length(v.hold_band_kept_json) END
                   AS n_hold_band_kept_entries,
               json_extract(v.diagnostics_json, '$.ripple_n')
                   AS diagnostics_ripple_n,
               json_extract(v.diagnostics_json, '$.n_forecasts')
                   AS diagnostics_n_forecasts,
               (SELECT COUNT(*) FROM imp_plan_extras) AS n_extras_blocks
        FROM v6 v CROSS JOIN snap s
    """)

    tw_legs = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS model_key, "
        "json_extract(tournament_weights_json, '$.\"%s\"') AS tournament_weight "
        "FROM v6" % (k, k) for k in TOURNAMENT_KEYS)
    cur.execute(f"""CREATE VIEW imp_v6_tournament_weights AS
        WITH
        snap AS (SELECT sha256 FROM imp_plan_snapshot_current),
        v6 AS (SELECT * FROM imp_plan_v6 LIMIT 1),
        q AS (
{tw_legs}
        )
        SELECT s.sha256 AS plan_sha256, q.model_key, q.tournament_weight
        FROM q CROSS JOIN snap s
        WHERE q.tournament_weight IS NOT NULL
    """)

    rt_legs = "\n            UNION ALL\n".join(
        "            SELECT %d AS ripple_idx, "
        "json_extract(ripple_top_json, '$[%d].ticker') AS ticker, "
        "json_extract(ripple_top_json, '$[%d].residual') AS residual "
        "FROM v6" % (i, i, i) for i in RIPPLE_IDX)
    cur.execute(f"""CREATE VIEW imp_v6_ripple_top AS
        WITH
        snap AS (SELECT sha256 FROM imp_plan_snapshot_current),
        v6 AS (SELECT * FROM imp_plan_v6 LIMIT 1),
        q AS (
{rt_legs}
        ),
        pp AS (SELECT DISTINCT ticker FROM imp_plan_positions),
        pc AS (SELECT DISTINCT ticker FROM imp_plan_candidates)
        SELECT s.sha256 AS plan_sha256, q.ripple_idx, q.ticker, q.residual,
               CASE WHEN pp.ticker IS NULL THEN 0 ELSE 1 END AS in_plan,
               CASE WHEN pc.ticker IS NULL THEN 0 ELSE 1 END AS is_candidate
        FROM q CROSS JOIN snap s
        LEFT JOIN pp ON pp.ticker = q.ticker
        LEFT JOIN pc ON pc.ticker = q.ticker
        WHERE q.ticker IS NOT NULL
    """)

    hb_legs = "\n            UNION ALL\n".join(
        "            SELECT %d AS hold_idx, "
        "json_extract(hold_band_kept_json, '$[%d]') AS ticker "
        "FROM v6" % (i, i) for i in HOLD_IDX)
    cur.execute(f"""CREATE VIEW imp_v6_hold_band_kept AS
        WITH
        snap AS (SELECT sha256 FROM imp_plan_snapshot_current),
        v6 AS (SELECT * FROM imp_plan_v6 LIMIT 1),
        q AS (
{hb_legs}
        ),
        pp AS (SELECT DISTINCT ticker FROM imp_plan_positions),
        pc AS (SELECT DISTINCT ticker FROM imp_plan_candidates),
        f AS (SELECT DISTINCT ticker, hold_band FROM imp_plan_forecasts)
        SELECT s.sha256 AS plan_sha256, q.hold_idx, q.ticker,
               f.hold_band,
               CASE WHEN pp.ticker IS NULL THEN 0 ELSE 1 END AS in_plan,
               CASE WHEN pc.ticker IS NULL THEN 0 ELSE 1 END AS is_candidate
        FROM q CROSS JOIN snap s
        LEFT JOIN pp ON pp.ticker = q.ticker
        LEFT JOIN pc ON pc.ticker = q.ticker
        LEFT JOIN f ON f.ticker = q.ticker
        WHERE q.ticker IS NOT NULL
    """)

    cur.execute("""CREATE VIEW imp_plan_extras_inventory AS
        SELECT (SELECT sha256 FROM imp_plan_snapshot_current) AS plan_sha256,
               e.block, e.n_rows,
               json_type(e.json) AS json_kind,
               length(e.json) AS json_chars,
               CASE WHEN e.json IS NULL THEN 0 ELSE 1 END AS has_json,
               CASE WHEN json_type(e.json) = 'array'
                    THEN json_array_length(e.json) END AS n_json_items
        FROM imp_plan_extras e
    """)

    cur.execute("""CREATE VIEW imp_plan_v6_config_summary AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        cfg AS (SELECT COUNT(*) AS n_rows FROM imp_plan_v6_config),
        tw AS (SELECT COUNT(*) AS n_rows FROM imp_v6_tournament_weights),
        rt AS (SELECT COUNT(*) AS n_rows FROM imp_v6_ripple_top),
        hb AS (SELECT COUNT(*) AS n_rows FROM imp_v6_hold_band_kept),
        ex AS (SELECT COUNT(*) AS n_rows,
                      COALESCE(SUM(n_rows), 0) AS sum_declared_rows,
                      COALESCE(SUM(has_json), 0) AS n_with_json
               FROM imp_plan_extras_inventory)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               cfg.n_rows AS n_config_rows,
               tw.n_rows AS n_tournament_weight_rows,
               rt.n_rows AS n_ripple_top_rows,
               hb.n_rows AS n_hold_band_kept_rows,
               ex.n_rows AS n_extras_blocks,
               ex.sum_declared_rows, ex.n_with_json,
               (SELECT COUNT(*) FROM imp_plan_v6) AS n_v6_table_rows,
               (SELECT COUNT(*) FROM imp_plan_meta) AS n_plan_meta_rows,
               (SELECT COUNT(*) FROM imp_plan_llm_review) AS n_llm_review_rows,
               (SELECT COUNT(*) FROM imp_plan_extras) AS n_extras_table_rows,
               (SELECT COUNT(*) FROM imp_plan_hypotheses) AS n_hypotheses_rows,
               (SELECT n_ripple_top_entries FROM imp_plan_v6_config)
                   AS config_n_ripple_top_entries,
               (SELECT n_hold_band_kept_entries FROM imp_plan_v6_config)
                   AS config_n_hold_band_kept_entries,
               rt.n_rows - (SELECT n_ripple_top_entries FROM imp_plan_v6_config)
                   AS ripple_rows_delta,
               hb.n_rows - (SELECT n_hold_band_kept_entries FROM imp_plan_v6_config)
                   AS hold_rows_delta,
               ex.n_rows - (SELECT COUNT(*) FROM imp_plan_extras) AS extras_rows_delta
        FROM cfg CROSS JOIN tw CROSS JOIN rt CROSS JOIN hb CROSS JOIN ex
             CROSS JOIN snap s
    """)


# --- DB-DEPTH step 32: universe-grain decision page (§9 item 2 / §8) ---
def create_step32_views(cur):
    """DB-DEPTH step 32: DESCRIPTIVE per-ticker decision page at the FULL live
    universe grain (§9 item 2 'Import live current.json fully; viewer must
    answer from DB alone: why is MU in, why SNDK despite negative spillover,
    why is NVDA out?' and §8 'Next: per-ticker decision pages ... decision chain
    claim->feature->rank->weight'). Before step 32 the only dossier was step 12's
    imp_position_decision_page (12 rows), so a live name with NO candidate row
    and NO decision row (e.g. NVDA) had no single DB surface showing its
    membership, ratings, coverage, freshness, graph and price facts next to the
    verbatim reason why it was not selected.

    Four query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256/month/asof:

    imp_universe_decision_page: 1 row per LIVE membership name, LEFT JOIN from
      imp_membership_current (445 rows at build time). VERBATIM membership,
      candidate, decision, selection, ratings, coverage, freshness and OOS
      metadata; 0/1 presence flags from DISTINCT-ticker CTEs; pre-aggregated
      descriptive counts for candidate-scope score-waterfall components, test
      outcomes and incident graph edges (src+dst) in their OWN CTEs. An absent
      leg stays NULL, never 0.0/''.
    imp_universe_decision_page_census: bucket census over a FIXED ORDERED
      11-dim vocabulary via UNION ALL of 1:1 per-row dimension tags; the
      NULL-token bucket IS the missing-value census (never ''/'NONE'/0.0).
    imp_universe_decision_page_conservation: 1 row per dim with signed
      rows_delta / claims_delta vs the page (all 0 expected).
    imp_universe_decision_page_summary: 1 structural row of counts/extremes
      with signed conservation deltas (no AVG rollup, no verdict).

    STATED SEMANTICS:
      - Verbatim / descriptive only. NO stance, score, weight (new), verdict,
        severity, IC/correlation computed, beta, Sharpe, drawdown, Brier/
        grading, pinball, interval coverage, hit rate, churn/cost-drag/turnover,
        revalidation policy, firewall/sizing pass or invented relationship.
        §7's grading, §4's 'strongest opposing claim' and §5 sizing stay with
        Claude / the engine / <month>.books.json. Presence flags are descriptive
        membership in existing imp_* tables, NOT a selection or sizing decision;
        a NULL decision/rank for a non-candidate is the honest 'why out' answer.
      - Guardrails: imp_*-only FROM/JOIN (CTE-aware), pinned sha256/asof, NEVER
        date('now')/CURRENT_DATE; every 1:N leg collapsed in its OWN GROUP BY
        ticker CTE; DISTINCT-ticker CTEs for flags; COALESCE-to-0 on counts
        only; no CAST of text to REAL; NULLIF(TRIM()) with NULL for census
        tokens; UNION ALL not UNION; DROP VIEW before CREATE; brier/base_rate/
        lane OUT (step-13..18/23 parity).
      - Rejected premise: none. Probed the live DB first (445 live membership,
        42 candidates, 42 decisions, 45 funnel rows, 405 ratings, 445 coverage
        /freshness/ratings-coverage rows, 448 OOS windows, 168 candidate-scope
        waterfall rows, 4,371 edges). Hy4 design 2nd opinion was requested
        (stocky_agy.py --label step32-design) but returned exit 4 (research-lead
        daily cap 400 reached, auto mode); the live schema and PORTFOLIO_PLAN.md
        are the authority, files win.
    """
    DIMS = [
        ("membership",     "NULLIF(TRIM(membership),'')"),
        ("source_wave",    "NULLIF(TRIM(source_wave),'')"),
        ("valid_from",     "NULLIF(TRIM(valid_from),'')"),
        ("in_plan",        "printf('%d',in_plan)"),
        ("is_candidate",   "printf('%d',is_candidate)"),
        ("has_decision",   "printf('%d',has_decision)"),
        ("has_ratings",    "printf('%d',has_ratings)"),
        ("has_oos_window", "printf('%d',has_oos_window)"),
        ("in_selection",   "printf('%d',in_selection)"),
        ("dec_decision",   "NULLIF(TRIM(dec_decision),'')"),
        ("analyst_key",    "NULLIF(TRIM(analyst_key),'')"),
    ]

    cur.execute("DROP VIEW IF EXISTS imp_universe_decision_page_summary")
    cur.execute("DROP VIEW IF EXISTS imp_universe_decision_page_conservation")
    cur.execute("DROP VIEW IF EXISTS imp_universe_decision_page_census")
    cur.execute("DROP VIEW IF EXISTS imp_universe_decision_page")

    cur.execute("""CREATE VIEW imp_universe_decision_page AS
        WITH
        snap AS (SELECT sha256, month, asof FROM imp_plan_snapshot_current),
        base AS (SELECT ticker, valid_from, membership, source_wave
                 FROM imp_membership_current),
        pp AS (SELECT DISTINCT ticker FROM imp_plan_positions),
        pc AS (SELECT DISTINCT ticker FROM imp_plan_candidates),
        dt AS (SELECT DISTINCT ticker FROM imp_decisions),
        rt AS (SELECT DISTINCT ticker FROM imp_plan_ratings),
        ow AS (SELECT DISTINCT ticker FROM imp_oos_window),
        pv AS (SELECT DISTINCT ticker FROM imp_price_coverage),
        st AS (SELECT DISTINCT ticker FROM imp_plan_selection),
        tb AS (SELECT DISTINCT ticker FROM imp_plan_top_buys),
        av AS (SELECT DISTINCT ticker FROM imp_plan_avoid),
        ex AS (SELECT DISTINCT ticker FROM imp_plan_excluded),
        cand AS (SELECT ticker, rank AS cand_rank, composite0 AS cand_composite0,
                        composite AS cand_composite, conviction AS cand_conviction,
                        cluster AS cand_cluster, in_llm_call AS cand_in_llm_call,
                        excluded AS cand_excluded, selected AS cand_selected,
                        scores_json AS cand_scores_json,
                        candidate_json AS cand_json
                 FROM imp_plan_candidates),
        dec AS (SELECT ticker, decision AS dec_decision, reason AS dec_reason,
                       thesis AS dec_thesis, catalyst AS dec_catalyst,
                       risk AS dec_risk, weight AS dec_weight,
                       return_since_entry AS dec_return_since_entry
                FROM imp_decisions),
        sel AS (SELECT ticker, composite AS sel_composite,
                       mean_corr AS sel_mean_corr, adjusted AS sel_adjusted,
                       hold_band AS sel_hold_band
                FROM imp_plan_selection),
        rat AS (SELECT ticker, analyst_key, rec_mean, target_mean,
                       upside_pct, analyst_n
                FROM imp_plan_ratings),
        cov AS (SELECT ticker, n_claims, n_sections, last_section_date,
                       n_claims_current, n_source_claims, n_ego_nodes,
                       n_ego_hop1, n_ego_hop2, n_price_closes, last_close,
                       n_position_claim_links, n_sizing_eligible, n_tests,
                       n_tests_graded, has_zero_claims, decision AS cov_decision,
                       decision_rank AS cov_decision_rank,
                       is_position AS cov_is_position, in_plan AS cov_in_plan,
                       plan_weight AS cov_plan_weight
                FROM imp_coverage_reconciliation),
        fresh AS (SELECT ticker, n_sections_21d_pre_asof,
                         n_sections_post_asof, n_claims_21d_pre_asof,
                         n_claims_21d_current, n_claims_post_asof,
                         n_fresh21_confirmed, n_fresh21_reported,
                         n_fresh21_unconfirmed, n_fresh21_unresolved,
                         n_fresh21_rumor, n_fresh21_untagged,
                         has_fresh21_claim, has_fresh21_section,
                         has_post_asof_claim
                  FROM imp_coverage_freshness),
        oos AS (SELECT ticker, asof_price_date, asof_close, last_price_date,
                       last_close AS oos_last_close, oos_return, n_oos_bars
                FROM imp_oos_window),
        ec AS (SELECT src AS ticker FROM imp_edges
               UNION ALL SELECT dst AS ticker FROM imp_edges),
        eg AS (SELECT ticker, COUNT(*) AS n_edges_incident
               FROM ec GROUP BY ticker),
        wf AS (SELECT ticker, COUNT(*) AS n_waterfall_components,
                      SUM(CASE WHEN value_kind='num' THEN 1 ELSE 0 END)
                          AS n_numeric_components,
                      json_group_array(json_object(
                          'component', component, 'value_kind', value_kind,
                          'value_num', value_num, 'value_text', value_text))
                          AS waterfall_components_json
               FROM imp_score_waterfall WHERE scope='candidate'
               GROUP BY ticker),
        tst AS (SELECT ticker, COUNT(*) AS n_test_rows,
                       SUM(CASE WHEN status IN ('pass','fail') THEN 1 ELSE 0 END)
                           AS n_graded_tests
                FROM imp_test_outcomes GROUP BY ticker)
        SELECT s.sha256 AS plan_sha256, s.month, s.asof AS plan_asof,
               m.ticker, m.valid_from, m.membership, m.source_wave,
               CASE WHEN pp.ticker IS NULL THEN 0 ELSE 1 END AS in_plan,
               CASE WHEN pc.ticker IS NULL THEN 0 ELSE 1 END AS is_candidate,
               CASE WHEN dt.ticker IS NULL THEN 0 ELSE 1 END AS has_decision,
               CASE WHEN rt.ticker IS NULL THEN 0 ELSE 1 END AS has_ratings,
               CASE WHEN ow.ticker IS NULL THEN 0 ELSE 1 END AS has_oos_window,
               CASE WHEN pv.ticker IS NULL THEN 0 ELSE 1 END AS has_price_coverage,
               CASE WHEN st.ticker IS NULL THEN 0 ELSE 1 END AS in_selection,
               CASE WHEN tb.ticker IS NULL THEN 0 ELSE 1 END AS in_top_buys,
               CASE WHEN av.ticker IS NULL THEN 0 ELSE 1 END AS in_avoid,
               CASE WHEN ex.ticker IS NULL THEN 0 ELSE 1 END AS in_excluded,
               c.cand_rank, c.cand_composite0, c.cand_composite,
               c.cand_conviction, c.cand_cluster, c.cand_in_llm_call,
               c.cand_excluded, c.cand_selected, c.cand_scores_json, c.cand_json,
               d.dec_decision, d.dec_reason, d.dec_thesis, d.dec_catalyst,
               d.dec_risk, d.dec_weight, d.dec_return_since_entry,
               sl.sel_composite, sl.sel_mean_corr, sl.sel_adjusted,
               sl.sel_hold_band,
               r.analyst_key, r.rec_mean, r.target_mean, r.upside_pct,
               r.analyst_n,
               v.n_claims, v.n_sections, v.last_section_date,
               v.n_claims_current, v.n_source_claims, v.n_ego_nodes,
               v.n_ego_hop1, v.n_ego_hop2, v.n_price_closes, v.last_close,
               v.n_position_claim_links, v.n_sizing_eligible, v.n_tests,
               v.n_tests_graded, v.has_zero_claims, v.cov_decision,
               v.cov_decision_rank, v.cov_is_position, v.cov_in_plan,
               v.cov_plan_weight,
               f.n_sections_21d_pre_asof, f.n_sections_post_asof,
               f.n_claims_21d_pre_asof, f.n_claims_21d_current,
               f.n_claims_post_asof, f.n_fresh21_confirmed,
               f.n_fresh21_reported, f.n_fresh21_unconfirmed,
               f.n_fresh21_unresolved, f.n_fresh21_rumor,
               f.n_fresh21_untagged, f.has_fresh21_claim,
               f.has_fresh21_section, f.has_post_asof_claim,
               o.asof_price_date, o.asof_close, o.last_price_date,
               o.oos_last_close, o.oos_return, o.n_oos_bars,
               w.n_waterfall_components, w.n_numeric_components,
               w.waterfall_components_json,
               t.n_test_rows, t.n_graded_tests,
               e.n_edges_incident
        FROM base m
        LEFT JOIN snap s ON 1=1
        LEFT JOIN pp ON pp.ticker = m.ticker
        LEFT JOIN pc ON pc.ticker = m.ticker
        LEFT JOIN dt ON dt.ticker = m.ticker
        LEFT JOIN rt ON rt.ticker = m.ticker
        LEFT JOIN ow ON ow.ticker = m.ticker
        LEFT JOIN pv ON pv.ticker = m.ticker
        LEFT JOIN st ON st.ticker = m.ticker
        LEFT JOIN tb ON tb.ticker = m.ticker
        LEFT JOIN av ON av.ticker = m.ticker
        LEFT JOIN ex ON ex.ticker = m.ticker
        LEFT JOIN cand c ON c.ticker = m.ticker
        LEFT JOIN dec d ON d.ticker = m.ticker
        LEFT JOIN sel sl ON sl.ticker = m.ticker
        LEFT JOIN rat r ON r.ticker = m.ticker
        LEFT JOIN cov v ON v.ticker = m.ticker
        LEFT JOIN fresh f ON f.ticker = m.ticker
        LEFT JOIN oos o ON o.ticker = m.ticker
        LEFT JOIN wf w ON w.ticker = m.ticker
        LEFT JOIN tst t ON t.ticker = m.ticker
        LEFT JOIN eg e ON e.ticker = m.ticker
    """)

    tag_legs = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS dim, %s AS token, "
        "n_claims, n_edges_incident, n_test_rows "
        "FROM imp_universe_decision_page" % (d, expr) for d, expr in DIMS)
    cur.execute(f"""CREATE VIEW imp_universe_decision_page_census AS
        WITH tags AS (
{tag_legs}
        )
        SELECT dim, token, COUNT(*) AS n_rows,
               COALESCE(SUM(n_claims), 0) AS sum_n_claims,
               COALESCE(SUM(n_edges_incident), 0) AS sum_n_edges_incident,
               COALESCE(SUM(n_test_rows), 0) AS sum_n_test_rows
        FROM tags GROUP BY dim, token
    """)

    cur.execute("""CREATE VIEW imp_universe_decision_page_conservation AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COALESCE(SUM(n_claims), 0) AS sum_n_claims,
                          COALESCE(SUM(n_edges_incident), 0) AS sum_n_edges,
                          COALESCE(SUM(n_test_rows), 0) AS sum_n_tests
                   FROM imp_universe_decision_page),
             b AS (SELECT dim, SUM(n_rows) AS bucket_rows,
                          SUM(sum_n_claims) AS bucket_claims,
                          SUM(sum_n_edges_incident) AS bucket_edges,
                          SUM(sum_n_test_rows) AS bucket_tests
                   FROM imp_universe_decision_page_census GROUP BY dim)
        SELECT b.dim, b.bucket_rows, p.n_rows AS page_rows,
               b.bucket_rows - p.n_rows AS rows_delta,
               b.bucket_claims - p.sum_n_claims AS claims_delta,
               b.bucket_edges - p.sum_n_edges AS edges_delta,
               b.bucket_tests - p.sum_n_tests AS tests_delta
        FROM b LEFT JOIN p ON 1=1
    """)

    cur.execute("""CREATE VIEW imp_universe_decision_page_summary AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COUNT(DISTINCT ticker) AS n_distinct_tickers,
                          COALESCE(SUM(in_plan), 0) AS n_in_plan,
                          COALESCE(SUM(is_candidate), 0) AS n_candidates,
                          COALESCE(SUM(has_decision), 0) AS n_has_decision,
                          COALESCE(SUM(has_ratings), 0) AS n_has_ratings,
                          COALESCE(SUM(has_oos_window), 0) AS n_has_oos_window,
                          COALESCE(SUM(in_selection), 0) AS n_in_selection,
                          COALESCE(SUM(CASE WHEN n_edges_incident IS NOT NULL
                                           THEN 1 ELSE 0 END), 0)
                              AS n_with_edges,
                          COALESCE(SUM(CASE WHEN n_claims IS NOT NULL
                                           THEN 1 ELSE 0 END), 0)
                              AS n_with_claims,
                          COALESCE(SUM(CASE WHEN has_fresh21_claim=1
                                           THEN 1 ELSE 0 END), 0)
                              AS n_with_fresh21_claim,
                          COALESCE(SUM(n_claims), 0) AS sum_n_claims,
                          COALESCE(SUM(n_test_rows), 0) AS sum_n_test_rows,
                          COALESCE(SUM(n_waterfall_components), 0)
                              AS sum_n_waterfall_components,
                          COUNT(plan_sha256) AS n_pinned_rows,
                          COUNT(DISTINCT plan_sha256) AS n_plan_sha
                   FROM imp_universe_decision_page),
             cen AS (SELECT COUNT(*) AS n_buckets,
                            COUNT(DISTINCT dim) AS n_dims
                     FROM imp_universe_decision_page_census)
        SELECT p.n_rows, p.n_distinct_tickers, p.n_in_plan, p.n_candidates,
               p.n_has_decision, p.n_has_ratings, p.n_has_oos_window,
               p.n_in_selection, p.n_with_edges, p.n_with_claims,
               p.n_with_fresh21_claim, p.sum_n_claims, p.sum_n_test_rows,
               p.sum_n_waterfall_components, p.n_pinned_rows, p.n_plan_sha,
               cen.n_buckets, cen.n_dims,
               p.n_rows - (SELECT COUNT(*) FROM imp_membership_current)
                   AS rows_delta,
               p.n_in_plan - (SELECT COUNT(*) FROM imp_plan_positions)
                   AS plan_rows_delta,
               p.n_candidates - (SELECT COUNT(*) FROM imp_plan_candidates)
                   AS candidate_rows_delta,
               p.n_has_decision - (SELECT COUNT(*) FROM imp_decisions)
                   AS decision_rows_delta,
               p.sum_n_claims -
                   (SELECT COALESCE(SUM(n_claims), 0)
                    FROM imp_coverage_reconciliation) AS claims_delta,
               p.sum_n_test_rows - (SELECT COUNT(*) FROM imp_test_outcomes)
                   AS test_rows_delta,
               p.sum_n_waterfall_components -
                   (SELECT COUNT(*) FROM imp_score_waterfall
                    WHERE scope='candidate') AS waterfall_rows_delta
        FROM p LEFT JOIN cen ON 1=1
    """)


# --- DB-DEPTH step 33: score-waterfall structural census (§8 / §9 item 2) -----
def create_step33_views(cur):
    """DB-DEPTH step 33: DESCRIPTIVE structural census of the frozen score
    waterfall (§8 'Next': score waterfall / decision chain; §9 item 2 'viewer
    must answer from DB alone'; §7 metric 3 'per-signal IC over ALL scored
    candidates' INPUT surface). Step 11 flattened current.json scores_json
    VERBATIM into imp_score_waterfall (300 rows at build time: 12 positions x
    11 components + 42 candidates x 4 components), pinned to the single plan
    snapshot sha256. Before step 33 NO view exposed the waterfall's OWN grain:
    which (scope, component, value_kind) cells exist, which components carry a
    numeric value, and whether every row is pinned to the frozen snapshot. The
    existing 5 referencing views consume the waterfall at ticker grain, never
    census its structure. This closes that structural/completeness gap so the
    importer's fidelity to the frozen scores_json is queryable from the DB alone.

    Four query-time views over imp_* objects ONLY, pinned to the single
    imp_plan_snapshot_current sha256 / asof:

    imp_score_waterfall_structure: 1:1 with imp_score_waterfall. VERBATIM
      scope/ticker/component/value_kind/value_num/value_text/rank/composite/
      conviction/weight/source_plan_sha256; a compound scope_component token
      (NULLIF(TRIM()) on both sides, so a missing part yields NULL, never '');
      descriptive 0/1 presence flags (has_value_num, has_value_text, has_rank,
      has_composite, has_conviction, has_weight), value_kind_is_num /
      value_kind_is_null (verbatim token tags, not computed scores) and
      is_pinned_sha (0/1, source_plan_sha256 == snapshot sha256).
    imp_score_waterfall_census: buckets over a FIXED ORDERED 11-dim vocabulary
      via UNION ALL of 1:1 per-row dimension tags (no fanout). The NULL-token
      bucket IS the missing-value census (never ''/'NONE'/0.0). Each bucket
      carries structural counts: n_rows, n_numeric_kind, n_with_value_num,
      n_pinned.
    imp_score_waterfall_conservation: 1 row per dim with signed rows_delta /
      numeric_kind_delta / value_num_delta / pinned_delta vs the structure
      (all 0 expected).
    imp_score_waterfall_summary: 1 structural row of counts/extremes with signed
      conservation deltas (no AVG rollup, no verdict).

    STATED SEMANTICS:
      - Verbatim / descriptive counts only. NO stance, score (new), weight
        (new), verdict, severity, IC/correlation computed, beta, Sharpe,
        drawdown, Brier/grading, hit rate, churn/cost-drag/turnover,
        revalidation policy or invented relationship. weight/conviction/
        composite/rank/value_num are VERBATIM columns of the existing table;
        only their PRESENCE is flagged, never re-derived or cast. §7's IC,
        §4's 'strongest opposing claim' and §5 sizing stay with Claude / the
        engine / <month>.books.json.
      - Guardrails: imp_*-only FROM/JOIN (CTE-aware), pinned sha256/asof via a
        1-row CTE LEFT JOIN ON 1=1, NEVER date('now')/CURRENT_DATE; no 1:N leg
        (single-table 1:1 tags); COALESCE-to-0 on counts only (SUM(CASE...));
        no CAST of text to REAL; NULLIF(TRIM()) with NULL for census tokens;
        UNION ALL not UNION; DROP VIEW before CREATE; every 1:N leg in its OWN
        CTE; brier/base_rate/lane OUT (step-13..18/23 parity).
      - Rejected premise: none. Probed the live DB first (300 rows; scopes
        position/candidate; 11 components; value_kind num/str/bool/null; 276
        num rows; 1 plan_sha256 = snapshot sha256; 42 tickers). Hy4 design 2nd
        opinion (stocky_agy.py --label step33-design, exit 0) ranked this
        surface #1 of 5 candidates and flagged uncollapsed component legs /
        ad hoc vocabulary as the main risk; the census uses a FIXED ORDERED
        vocabulary with 1:1 per-row tags only. Files win over the model's
        assumptions.
    """
    DIMS = [
        ("scope",           "NULLIF(TRIM(scope),'')"),
        ("component",       "NULLIF(TRIM(component),'')"),
        ("value_kind",      "NULLIF(TRIM(value_kind),'')"),
        ("scope_component", "NULLIF(TRIM(scope_component),'')"),
        ("has_value_num",   "printf('%d',has_value_num)"),
        ("has_value_text",  "printf('%d',has_value_text)"),
        ("has_rank",        "printf('%d',has_rank)"),
        ("has_composite",   "printf('%d',has_composite)"),
        ("has_conviction",  "printf('%d',has_conviction)"),
        ("has_weight",      "printf('%d',has_weight)"),
        ("is_pinned_sha",   "printf('%d',is_pinned_sha)"),
    ]

    cur.execute("DROP VIEW IF EXISTS imp_score_waterfall_summary")
    cur.execute("DROP VIEW IF EXISTS imp_score_waterfall_conservation")
    cur.execute("DROP VIEW IF EXISTS imp_score_waterfall_census")
    cur.execute("DROP VIEW IF EXISTS imp_score_waterfall_structure")

    cur.execute("""CREATE VIEW imp_score_waterfall_structure AS
        WITH snap AS (SELECT sha256, asof FROM imp_plan_snapshot_current)
        SELECT s.sha256 AS plan_sha256, s.asof AS plan_asof,
               w.scope, w.ticker, w.component, w.value_kind,
               w.value_num, w.value_text, w.rank, w.composite,
               w.conviction, w.weight,
               w.plan_sha256 AS source_plan_sha256,
               NULLIF(TRIM(w.scope),'') || ':' ||
                   NULLIF(TRIM(w.component),'') AS scope_component,
               CASE WHEN w.value_num IS NOT NULL THEN 1 ELSE 0 END
                   AS has_value_num,
               CASE WHEN w.value_text IS NOT NULL AND TRIM(w.value_text)<>''
                    THEN 1 ELSE 0 END AS has_value_text,
               CASE WHEN w.rank IS NOT NULL THEN 1 ELSE 0 END AS has_rank,
               CASE WHEN w.composite IS NOT NULL THEN 1 ELSE 0 END
                   AS has_composite,
               CASE WHEN w.conviction IS NOT NULL THEN 1 ELSE 0 END
                   AS has_conviction,
               CASE WHEN w.weight IS NOT NULL THEN 1 ELSE 0 END AS has_weight,
               CASE WHEN w.value_kind='num' THEN 1 ELSE 0 END
                   AS value_kind_is_num,
               CASE WHEN w.value_kind='null' THEN 1 ELSE 0 END
                   AS value_kind_is_null,
               CASE WHEN w.plan_sha256 = s.sha256 THEN 1 ELSE 0 END
                   AS is_pinned_sha
        FROM imp_score_waterfall w
        LEFT JOIN snap s ON 1=1
    """)

    tag_legs = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS dim, %s AS token, " % (d, expr) +
        "value_kind_is_num, has_value_num, is_pinned_sha "
        "FROM imp_score_waterfall_structure" for d, expr in DIMS)
    cur.execute(f"""CREATE VIEW imp_score_waterfall_census AS
        WITH tags AS (
{tag_legs}
        )
        SELECT dim, token, COUNT(*) AS n_rows,
               COALESCE(SUM(value_kind_is_num), 0) AS n_numeric_kind,
               COALESCE(SUM(has_value_num), 0) AS n_with_value_num,
               COALESCE(SUM(is_pinned_sha), 0) AS n_pinned
        FROM tags GROUP BY dim, token
    """)

    cur.execute("""CREATE VIEW imp_score_waterfall_conservation AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COALESCE(SUM(value_kind_is_num), 0) AS n_numeric_kind,
                          COALESCE(SUM(has_value_num), 0) AS n_with_value_num,
                          COALESCE(SUM(is_pinned_sha), 0) AS n_pinned
                   FROM imp_score_waterfall_structure),
             b AS (SELECT dim, SUM(n_rows) AS bucket_rows,
                          SUM(n_numeric_kind) AS bucket_numeric,
                          SUM(n_with_value_num) AS bucket_value_num,
                          SUM(n_pinned) AS bucket_pinned
                   FROM imp_score_waterfall_census GROUP BY dim)
        SELECT b.dim, b.bucket_rows, p.n_rows AS corpus_rows,
               b.bucket_rows - p.n_rows AS rows_delta,
               b.bucket_numeric - p.n_numeric_kind AS numeric_kind_delta,
               b.bucket_value_num - p.n_with_value_num AS value_num_delta,
               b.bucket_pinned - p.n_pinned AS pinned_delta
        FROM b LEFT JOIN p ON 1=1
    """)

    cur.execute("""CREATE VIEW imp_score_waterfall_summary AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COUNT(DISTINCT ticker) AS n_tickers,
                          COUNT(DISTINCT scope) AS n_scopes,
                          COUNT(DISTINCT component) AS n_components,
                          COUNT(DISTINCT value_kind) AS n_value_kinds,
                          COUNT(DISTINCT scope_component)
                              AS n_scope_component_cells,
                          COALESCE(SUM(value_kind_is_num), 0)
                              AS n_numeric_kind,
                          COALESCE(SUM(value_kind_is_null), 0) AS n_null_kind,
                          COALESCE(SUM(is_pinned_sha), 0) AS n_pinned,
                          COUNT(DISTINCT source_plan_sha256) AS n_source_sha,
                          COUNT(plan_sha256) AS n_pinned_rows
                   FROM imp_score_waterfall_structure),
             cen AS (SELECT COUNT(*) AS n_buckets,
                            COUNT(DISTINCT dim) AS n_dims
                     FROM imp_score_waterfall_census)
        SELECT (SELECT sha256 FROM imp_plan_snapshot_current) AS plan_sha256,
               (SELECT asof FROM imp_plan_snapshot_current) AS plan_asof,
               p.n_rows, p.n_tickers, p.n_scopes, p.n_components,
               p.n_value_kinds, p.n_scope_component_cells, p.n_numeric_kind,
               p.n_null_kind, p.n_pinned, p.n_source_sha, p.n_pinned_rows,
               cen.n_buckets, cen.n_dims,
               p.n_rows - (SELECT COUNT(*) FROM imp_score_waterfall)
                   AS rows_delta,
               p.n_numeric_kind -
                   (SELECT COUNT(*) FROM imp_score_waterfall
                    WHERE value_kind='num') AS numeric_kind_delta,
               p.n_null_kind -
                   (SELECT COUNT(*) FROM imp_score_waterfall
                    WHERE value_kind='null') AS null_kind_delta
        FROM p LEFT JOIN cen ON 1=1
    """)


# --- DB-DEPTH step 34: decision-ledger structural census (§4 / §9 item 2) -----
def create_step34_views(cur):
    """DB-DEPTH step 34: DESCRIPTIVE structural census of the frozen decision
    ledger (§4 'decisions + tests/outcomes - reason-coded changes'; §9 item 2
    'viewer must answer from DB alone: why is MU in, why is NVDA out?'; §8
    'Next': decision chain claim->feature->rank->weight). Step 7 imported
    current.json's decision ledger VERBATIM into imp_decisions (42 rows at build
    time: 12 IN with thesis/catalyst/risk/weight/return + 30 OUT_NOT_SELECTED
    with reason). Seven imp_ views reference imp_decisions but all consume it at
    TICKER grain (chain 12 rows, funnel 45, universe page 445, coverage,
    cluster exposure, orphans, summary); NO view exposed imp_decisions' OWN
    grain: which decisions carry a thesis/catalyst/risk/reason, which carry a
    frozen scores_json/weight, and how the in/out set is composed. This closes
    that structural/completeness gap so the importer's fidelity to the frozen
    decision ledger is queryable from the DB alone.

    Four query-time views over imp_* objects ONLY, with the single
    imp_plan_snapshot_current sha256 / asof joined as descriptive context
    (imp_decisions carries NO plan_sha256 column, so the snapshot is CONTEXT,
    not a claim that its rows are hash-pinned):

    imp_decisions_structure: 1:1 with imp_decisions. VERBATIM
      ticker/rank/decision/composite0/composite/conviction/cluster/weight/
      scores_json/thesis/catalyst/risk/reason/return_since_entry/latest_date/
      is_position; descriptive 0/1 presence flags (has_thesis, has_catalyst,
      has_risk, has_reason, has_scores_json, has_conviction, has_weight,
      has_cluster, has_composite0, has_composite, has_rank,
      has_return_since_entry), an is_iso_latest_date shape flag, a
      cluster_token (CASE-guarded printf on the nullable INTEGER) and the
      decision/is_position verbatim tags. Text presence uses TRIM(x)<>'' so
      whitespace-only text is never a present fact.
    imp_decisions_census: buckets over a FIXED ORDERED 14-dim vocabulary via
      UNION ALL of 1:1 per-row dimension tags (no fanout). The NULL-token
      bucket IS the missing-value census (never ''/'NONE'/0.0). Each bucket
      carries structural counts: n_rows, n_positions, n_with_reason,
      n_with_thesis, n_iso_latest_date.
    imp_decisions_conservation: 1 row per dim with signed rows_delta /
      positions_delta / reason_delta / thesis_delta / iso_delta vs the
      structure (all 0 expected).
    imp_decisions_summary: 1 structural row of counts/extremes with signed
      conservation deltas (no AVG rollup, no verdict).

    STATED SEMANTICS:
      - Verbatim / descriptive counts only. NO stance, score (new), weight
        (new), verdict, severity, reason-code judgement, IC/correlation,
        beta, Sharpe, drawdown, Brier/grading, hit rate, churn/cost-drag/
        turnover, revalidation policy or invented relationship.
        weight/composite/rank/return_since_entry/conviction/cluster are
        VERBATIM columns of the existing table; only their PRESENCE is
        flagged, never re-derived, CAST or graded. §4's 'strongest opposing
        claim', §5 sizing and §7's grading stay with Claude / the engine /
        <month>.books.json.
      - Guardrails: imp_*-only FROM/JOIN (CTE-aware), NEVER
        date('now')/CURRENT_DATE; no 1:N leg (single-table 1:1 tags);
        COALESCE-to-0 on counts only; no CAST of text to REAL;
        NULLIF(TRIM()) with NULL for census tokens; printf('%d') used only
        on INTEGER 0/1 flags (CASE-guarded on nullable cluster); UNION ALL
        not UNION; DROP VIEW before CREATE; every leg in its OWN CTE;
        brier/base_rate/lane OUT (step-13..18/23 parity).
      - Rejected premise: none. Probed the live DB first (42 rows; 17
        columns; decision 2 values; is_position 2; 23 clusters; 13 distinct
        thesis/catalyst/risk texts; reason 2 values incl. blank; scores_json
        42 distinct; conviction all NULL). Hy4 design 2nd opinion
        (stocky_agy.py --label step34-design, exit 0) ranked this #1 of 5
        candidate surfaces ('best fit and lowest fanout'); files win over the
        model's assumptions.
    """
    DIMS = [
        ("decision",              "NULLIF(TRIM(decision),'')"),
        ("is_position",           "printf('%d',is_position)"),
        ("has_thesis",            "printf('%d',has_thesis)"),
        ("has_catalyst",          "printf('%d',has_catalyst)"),
        ("has_risk",              "printf('%d',has_risk)"),
        ("has_reason",            "printf('%d',has_reason)"),
        ("has_scores_json",       "printf('%d',has_scores_json)"),
        ("has_conviction",        "printf('%d',has_conviction)"),
        ("has_weight",            "printf('%d',has_weight)"),
        ("has_cluster",           "printf('%d',has_cluster)"),
        ("has_return_since_entry","printf('%d',has_return_since_entry)"),
        ("is_iso_latest_date",    "printf('%d',is_iso_latest_date)"),
        ("cluster_token",         "cluster_token"),
        ("latest_date",           "NULLIF(TRIM(latest_date),'')"),
    ]

    cur.execute("DROP VIEW IF EXISTS imp_decisions_summary")
    cur.execute("DROP VIEW IF EXISTS imp_decisions_conservation")
    cur.execute("DROP VIEW IF EXISTS imp_decisions_census")
    cur.execute("DROP VIEW IF EXISTS imp_decisions_structure")

    cur.execute("""CREATE VIEW imp_decisions_structure AS
        WITH snap AS (SELECT sha256, asof FROM imp_plan_snapshot_current)
        SELECT s.sha256 AS plan_sha256, s.asof AS plan_asof,
               d.ticker, d.rank, d.decision, d.composite0, d.composite,
               d.conviction, d.cluster, d.weight, d.scores_json,
               d.thesis, d.catalyst, d.risk, d.reason,
               d.return_since_entry, d.latest_date, d.is_position,
               CASE WHEN d.thesis IS NOT NULL AND TRIM(d.thesis)<>''
                    THEN 1 ELSE 0 END AS has_thesis,
               CASE WHEN d.catalyst IS NOT NULL AND TRIM(d.catalyst)<>''
                    THEN 1 ELSE 0 END AS has_catalyst,
               CASE WHEN d.risk IS NOT NULL AND TRIM(d.risk)<>''
                    THEN 1 ELSE 0 END AS has_risk,
               CASE WHEN d.reason IS NOT NULL AND TRIM(d.reason)<>''
                    THEN 1 ELSE 0 END AS has_reason,
               CASE WHEN d.scores_json IS NOT NULL AND TRIM(d.scores_json)<>''
                    THEN 1 ELSE 0 END AS has_scores_json,
               CASE WHEN d.conviction IS NOT NULL THEN 1 ELSE 0 END
                    AS has_conviction,
               CASE WHEN d.weight IS NOT NULL THEN 1 ELSE 0 END AS has_weight,
               CASE WHEN d.cluster IS NOT NULL THEN 1 ELSE 0 END AS has_cluster,
               CASE WHEN d.composite0 IS NOT NULL THEN 1 ELSE 0 END
                    AS has_composite0,
               CASE WHEN d.composite IS NOT NULL THEN 1 ELSE 0 END
                    AS has_composite,
               CASE WHEN d.rank IS NOT NULL THEN 1 ELSE 0 END AS has_rank,
               CASE WHEN d.return_since_entry IS NOT NULL THEN 1 ELSE 0 END
                    AS has_return_since_entry,
               CASE WHEN d.latest_date
                    GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    THEN 1 ELSE 0 END AS is_iso_latest_date,
               CASE WHEN d.cluster IS NULL THEN NULL
                    ELSE printf('%d', d.cluster) END AS cluster_token
        FROM imp_decisions d
        LEFT JOIN snap s ON 1=1
    """)

    tag_legs = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS dim, %s AS token, " % (d, expr) +
        "is_position, has_reason, has_thesis, is_iso_latest_date "
        "FROM imp_decisions_structure" for d, expr in DIMS)
    cur.execute(f"""CREATE VIEW imp_decisions_census AS
        WITH tags AS (
{tag_legs}
        )
        SELECT dim, token, COUNT(*) AS n_rows,
               COALESCE(SUM(is_position), 0) AS n_positions,
               COALESCE(SUM(has_reason), 0) AS n_with_reason,
               COALESCE(SUM(has_thesis), 0) AS n_with_thesis,
               COALESCE(SUM(is_iso_latest_date), 0) AS n_iso_latest_date
        FROM tags GROUP BY dim, token
    """)

    cur.execute("""CREATE VIEW imp_decisions_conservation AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COALESCE(SUM(is_position), 0) AS n_positions,
                          COALESCE(SUM(has_reason), 0) AS n_with_reason,
                          COALESCE(SUM(has_thesis), 0) AS n_with_thesis,
                          COALESCE(SUM(is_iso_latest_date), 0)
                              AS n_iso_latest_date
                   FROM imp_decisions_structure),
             b AS (SELECT dim, SUM(n_rows) AS bucket_rows,
                          SUM(n_positions) AS bucket_positions,
                          SUM(n_with_reason) AS bucket_reason,
                          SUM(n_with_thesis) AS bucket_thesis,
                          SUM(n_iso_latest_date) AS bucket_iso
                   FROM imp_decisions_census GROUP BY dim)
        SELECT b.dim, b.bucket_rows, p.n_rows AS corpus_rows,
               b.bucket_rows - p.n_rows AS rows_delta,
               b.bucket_positions - p.n_positions AS positions_delta,
               b.bucket_reason - p.n_with_reason AS reason_delta,
               b.bucket_thesis - p.n_with_thesis AS thesis_delta,
               b.bucket_iso - p.n_iso_latest_date AS iso_delta
        FROM b LEFT JOIN p ON 1=1
    """)

    cur.execute("""CREATE VIEW imp_decisions_summary AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COUNT(DISTINCT ticker) AS n_tickers,
                          COUNT(DISTINCT decision) AS n_decisions,
                          COUNT(DISTINCT cluster) AS n_clusters,
                          COUNT(DISTINCT latest_date) AS n_latest_dates,
                          COALESCE(SUM(is_position), 0) AS n_positions,
                          COALESCE(SUM(has_thesis), 0) AS n_with_thesis,
                          COALESCE(SUM(has_catalyst), 0) AS n_with_catalyst,
                          COALESCE(SUM(has_risk), 0) AS n_with_risk,
                          COALESCE(SUM(has_reason), 0) AS n_with_reason,
                          COALESCE(SUM(has_scores_json), 0)
                              AS n_with_scores_json,
                          COALESCE(SUM(has_conviction), 0) AS n_with_conviction,
                          COALESCE(SUM(has_weight), 0) AS n_with_weight,
                          COALESCE(SUM(has_cluster), 0) AS n_with_cluster,
                          COALESCE(SUM(has_return_since_entry), 0)
                              AS n_with_return,
                          COALESCE(SUM(is_iso_latest_date), 0)
                              AS n_iso_latest_date
                   FROM imp_decisions_structure),
             cen AS (SELECT COUNT(*) AS n_buckets,
                            COUNT(DISTINCT dim) AS n_dims
                     FROM imp_decisions_census)
        SELECT (SELECT sha256 FROM imp_plan_snapshot_current) AS plan_sha256,
               (SELECT asof FROM imp_plan_snapshot_current) AS plan_asof,
               p.n_rows, p.n_tickers, p.n_decisions, p.n_clusters,
               p.n_latest_dates, p.n_positions, p.n_with_thesis,
               p.n_with_catalyst, p.n_with_risk, p.n_with_reason,
               p.n_with_scores_json, p.n_with_conviction, p.n_with_weight,
               p.n_with_cluster, p.n_with_return, p.n_iso_latest_date,
               cen.n_buckets, cen.n_dims,
               p.n_rows - (SELECT COUNT(*) FROM imp_decisions)
                   AS rows_delta,
               p.n_positions - (SELECT COUNT(*) FROM imp_decisions
                                WHERE is_position=1) AS positions_delta,
               p.n_with_reason -
                   (SELECT COUNT(*) FROM imp_decisions
                    WHERE reason IS NOT NULL AND TRIM(reason)<>'')
                   AS reason_delta
        FROM p LEFT JOIN cen ON 1=1
    """)


# --- DB-DEPTH step 35: position-claim-link structural census (§5 / §9 item 2) --
def create_step35_views(cur):
    """DB-DEPTH step 35: DESCRIPTIVE OWN-grain structural census of the
    step-9 deterministic position<->claim firewall link pool
    (§5 'signal firewall' / §9 item 2 'viewer must answer from DB alone';
    §4 'claims ... bitemporal lifecycle'). Eight imp_ views already reference
    imp_position_claim_links but ALL consume it at POSITION/CLAIM/coverage
    grain (step 29's tier mix = 12 rows, step 18's claim provenance,
    step 19's test attribution, firewall audit 12, coverage views, funnel /
    orphans, decision page counts); NO view exposed the LINK's OWN grain:
    which of the 1,176 deterministic links carry a published_at / source
    domain / falsifiable line, how the firewall classes, current/expired/
    window/sizing flags and half-lives compose, and the source-domain mix of
    the linked claims. This closes that structural/completeness gap so the
    step-9 link pool's fidelity is queryable from the DB alone.

    Four query-time views over imp_* objects ONLY, with the single
    imp_plan_snapshot_current sha256 / asof joined as descriptive CONTEXT
    (imp_position_claim_links carries NO plan_sha256 column, so the snapshot
    is CONTEXT, not a claim that its rows are hash-pinned):

    imp_position_claim_links_structure: 1:1 with imp_position_claim_links.
      VERBATIM ticker/claim_id/dedupe_key/section_date/published_at/tier/
      firewall_class/has_source/source_url/source_domain/claim_text/
      is_current/expired/days_left/half_life_days/has_falsifiable/
      within_window/sizing_eligible; descriptive 0/1 presence flags
      (has_published_at, has_source_url, has_source_domain, has_claim_text,
      has_days_left, has_half_life_days), is_iso_section_date /
      is_iso_published_at GLOB shape flags, and NULLIF(TRIM()) tokens
      (source_domain_token, half_life_token). Text presence uses
      TRIM(x)<>'' so whitespace-only text is never a present fact.
    imp_position_claim_links_census: buckets over a FIXED ORDERED 14-dim
      vocabulary via UNION ALL of 1:1 per-row dimension tags (no fanout).
      The NULL-token bucket IS the missing-value census (never ''/'NONE'/
      0.0); an empty source_domain lands there. Each bucket carries
      structural counts only: n_rows, n_sizing_eligible, n_expired,
      n_within_window, n_with_falsifiable, n_with_published_at.
    imp_position_claim_links_conservation: 1 row per dim with signed
      rows/sizing/expired/window/falsifiable/published deltas vs the
      structure (all 0 expected).
    imp_position_claim_links_summary: 1 structural row of counts/extremes
      with signed conservation deltas (no AVG rollup, no verdict).

    STATED SEMANTICS:
      - Verbatim / descriptive counts only. NO stance, score (new), weight
        (new), verdict, severity, firewall_pass, sizing_allowed, tier
        judgement, IC/correlation, beta, Sharpe, drawdown, Brier/grading,
        hit rate, churn/cost-drag/turnover, revalidation / half-life policy
        or invented relationship. firewall_class / sizing_eligible /
        within_window / expired / is_current / days_left / half_life_days
        are VERBATIM step-9 classifications and upstream metadata kept
        VERBATIM, not recomputed or graded: only their PRESENCE / token is
        used, never re-derived or CAST. §5's firewall PASS/FAIL and sizing,
        §4's 'strongest opposing claim' and §7's grading stay with Claude /
        the engine / <month>.books.json. The snapshot pin is CONTEXT only.
      - Guardrails: imp_*-only FROM/JOIN (CTE-aware), NEVER
        date('now')/CURRENT_DATE; no 1:N leg (single-table 1:1 tags);
        COALESCE-to-0 on counts only (SUM of 0/1 flags is a count); no CAST
        of text to REAL; NULLIF(TRIM()) with NULL for census tokens;
        printf('%d') used only on INTEGER 0/1 flags (CASE-guarded on the
        nullable half_life_days); UNION ALL not UNION; DROP VIEW before
        CREATE; every leg in its OWN CTE; brier/base_rate/lane OUT
        (step-13..18/23 parity).
      - Rejected premise: none. Probed the live DB first (1,176 rows;
        19 columns; claim_id/dedupe_key distinct 1,176; 12 tickers;
        5 firewall classes; 246 source domains incl. 20 blank;
        published_at NULL 81; has_source/is_current single-valued; every
        flag column INTEGER, 0 NULLs). Hy4 design 2nd opinion
        (stocky_agy.py --label step35-design, exit 0) ranked this surface
        #1 of 6 ('best single fit: small non-degenerate §5 firewall/
        link-grain descriptive flag census with minimal 1:N exposure and
        the least-represented grain'); files win over the model's
        assumptions.
    """
    DIMS = [
        ("firewall_class",      "NULLIF(TRIM(firewall_class),'')"),
        ("tier",                "NULLIF(TRIM(tier),'')"),
        ("source_domain_token", "source_domain_token"),
        ("has_published_at",    "printf('%d',has_published_at)"),
        ("is_iso_section_date", "printf('%d',is_iso_section_date)"),
        ("is_iso_published_at", "printf('%d',is_iso_published_at)"),
        ("is_current",          "printf('%d',is_current)"),
        ("expired",             "printf('%d',expired)"),
        ("within_window",       "printf('%d',within_window)"),
        ("sizing_eligible",     "printf('%d',sizing_eligible)"),
        ("has_falsifiable",     "printf('%d',has_falsifiable)"),
        ("has_source_url",      "printf('%d',has_source_url)"),
        ("has_days_left",       "printf('%d',has_days_left)"),
        ("half_life_token",     "half_life_token"),
    ]

    cur.execute("DROP VIEW IF EXISTS imp_position_claim_links_summary")
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_links_conservation")
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_links_census")
    cur.execute("DROP VIEW IF EXISTS imp_position_claim_links_structure")

    cur.execute("""CREATE VIEW imp_position_claim_links_structure AS
        WITH snap AS (SELECT sha256, asof FROM imp_plan_snapshot_current)
        SELECT s.sha256 AS plan_sha256, s.asof AS plan_asof,
               l.ticker, l.claim_id, l.dedupe_key, l.section_date,
               l.published_at, l.tier, l.firewall_class, l.has_source,
               l.source_url, l.source_domain, l.claim_text, l.is_current,
               l.expired, l.days_left, l.half_life_days,
               l.has_falsifiable, l.within_window, l.sizing_eligible,
               CASE WHEN l.published_at IS NOT NULL
                         AND TRIM(l.published_at)<>'' THEN 1 ELSE 0 END
                    AS has_published_at,
               CASE WHEN l.source_url IS NOT NULL
                         AND TRIM(l.source_url)<>'' THEN 1 ELSE 0 END
                    AS has_source_url,
               CASE WHEN l.source_domain IS NOT NULL
                         AND TRIM(l.source_domain)<>'' THEN 1 ELSE 0 END
                    AS has_source_domain,
               CASE WHEN l.claim_text IS NOT NULL
                         AND TRIM(l.claim_text)<>'' THEN 1 ELSE 0 END
                    AS has_claim_text,
               CASE WHEN l.days_left IS NOT NULL THEN 1 ELSE 0 END
                    AS has_days_left,
               CASE WHEN l.half_life_days IS NOT NULL THEN 1 ELSE 0 END
                    AS has_half_life_days,
               CASE WHEN l.section_date
                    GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    THEN 1 ELSE 0 END AS is_iso_section_date,
               CASE WHEN l.published_at
                    GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    THEN 1 ELSE 0 END AS is_iso_published_at,
               NULLIF(TRIM(l.source_domain),'') AS source_domain_token,
               CASE WHEN l.half_life_days IS NULL THEN NULL
                    ELSE printf('%d', l.half_life_days) END
                    AS half_life_token
        FROM imp_position_claim_links l
        LEFT JOIN snap s ON 1=1
    """)

    tag_legs = "\n            UNION ALL\n".join(
        "            SELECT '%s' AS dim, %s AS token, " % (d, expr) +
        "sizing_eligible, expired, within_window, has_falsifiable, "
        "has_published_at FROM imp_position_claim_links_structure"
        for d, expr in DIMS)
    cur.execute(f"""CREATE VIEW imp_position_claim_links_census AS
        WITH tags AS (
{tag_legs}
        )
        SELECT dim, token, COUNT(*) AS n_rows,
               COALESCE(SUM(sizing_eligible), 0) AS n_sizing_eligible,
               COALESCE(SUM(expired), 0) AS n_expired,
               COALESCE(SUM(within_window), 0) AS n_within_window,
               COALESCE(SUM(has_falsifiable), 0) AS n_with_falsifiable,
               COALESCE(SUM(has_published_at), 0) AS n_with_published_at
        FROM tags GROUP BY dim, token
    """)

    cur.execute("""CREATE VIEW imp_position_claim_links_conservation AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COALESCE(SUM(sizing_eligible), 0)
                              AS n_sizing_eligible,
                          COALESCE(SUM(expired), 0) AS n_expired,
                          COALESCE(SUM(within_window), 0)
                              AS n_within_window,
                          COALESCE(SUM(has_falsifiable), 0)
                              AS n_with_falsifiable,
                          COALESCE(SUM(has_published_at), 0)
                              AS n_with_published_at
                   FROM imp_position_claim_links_structure),
             b AS (SELECT dim, SUM(n_rows) AS bucket_rows,
                          SUM(n_sizing_eligible) AS bucket_sizing,
                          SUM(n_expired) AS bucket_expired,
                          SUM(n_within_window) AS bucket_window,
                          SUM(n_with_falsifiable) AS bucket_falsifiable,
                          SUM(n_with_published_at) AS bucket_published
                   FROM imp_position_claim_links_census GROUP BY dim)
        SELECT b.dim, b.bucket_rows, p.n_rows AS corpus_rows,
               b.bucket_rows - p.n_rows AS rows_delta,
               b.bucket_sizing - p.n_sizing_eligible AS sizing_delta,
               b.bucket_expired - p.n_expired AS expired_delta,
               b.bucket_window - p.n_within_window AS window_delta,
               b.bucket_falsifiable - p.n_with_falsifiable
                   AS falsifiable_delta,
               b.bucket_published - p.n_with_published_at
                   AS published_delta
        FROM b LEFT JOIN p ON 1=1
    """)

    cur.execute("""CREATE VIEW imp_position_claim_links_summary AS
        WITH p AS (SELECT COUNT(*) AS n_rows,
                          COUNT(DISTINCT ticker) AS n_tickers,
                          COUNT(DISTINCT claim_id) AS n_claim_ids,
                          COUNT(DISTINCT firewall_class)
                              AS n_firewall_classes,
                          COUNT(DISTINCT tier) AS n_tiers,
                          COUNT(DISTINCT source_domain_token) AS n_domains,
                          COALESCE(SUM(sizing_eligible), 0)
                              AS n_sizing_eligible,
                          COALESCE(SUM(expired), 0) AS n_expired,
                          COALESCE(SUM(within_window), 0)
                              AS n_within_window,
                          COALESCE(SUM(has_falsifiable), 0)
                              AS n_with_falsifiable,
                          COALESCE(SUM(has_published_at), 0)
                              AS n_with_published_at,
                          COALESCE(SUM(is_current), 0) AS n_current,
                          MIN(days_left) AS min_days_left,
                          MAX(days_left) AS max_days_left,
                          MIN(half_life_days) AS min_half_life_days,
                          MAX(half_life_days) AS max_half_life_days
                   FROM imp_position_claim_links_structure),
             cen AS (SELECT COUNT(*) AS n_buckets,
                            COUNT(DISTINCT dim) AS n_dims
                     FROM imp_position_claim_links_census)
        SELECT (SELECT sha256 FROM imp_plan_snapshot_current)
                   AS plan_sha256,
               (SELECT asof FROM imp_plan_snapshot_current) AS plan_asof,
               p.n_rows, p.n_tickers, p.n_claim_ids,
               p.n_firewall_classes, p.n_tiers, p.n_domains,
               p.n_sizing_eligible, p.n_expired, p.n_within_window,
               p.n_with_falsifiable, p.n_with_published_at, p.n_current,
               p.min_days_left, p.max_days_left,
               p.min_half_life_days, p.max_half_life_days,
               cen.n_buckets, cen.n_dims,
               p.n_rows - (SELECT COUNT(*) FROM imp_position_claim_links)
                   AS rows_delta,
               p.n_sizing_eligible -
                   (SELECT COUNT(*) FROM imp_position_claim_links
                    WHERE sizing_eligible=1) AS sizing_delta,
               p.n_expired -
                   (SELECT COUNT(*) FROM imp_position_claim_links
                    WHERE expired=1) AS expired_delta
        FROM p LEFT JOIN cen ON 1=1
    """)


def main():
    ap = argparse.ArgumentParser(description="Standalone importer: live plan + vault claims into imp_* tables.")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--notes", default=DEFAULT_NOTES)
    ap.add_argument("--current", default=DEFAULT_CURRENT)
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"Error: {args.db} not found (run build_viewer.py first to create it).")
        return
    started = datetime.datetime.now()
    now = started.isoformat(timespec="seconds")
    con = sqlite3.connect(args.db)
    cur = con.cursor()
    create_schema(cur)
    migrate_imp_schema(cur)

    n_pos = import_plan(cur, args.current, now)
    ins, skip, sup = import_claims(cur, args.notes, now)
    src = import_source_claims(cur, now)
    n_full = import_claim_full(cur, args.notes, now)
    ev = evaluate_imp_tests(cur, now)
    n_pos_out = evaluate_imp_position_outcomes(cur, args.current, now)
    n_ext = extend_due_and_risks(cur, now)
    cal = evaluate_imp_calibration(cur, now)
    mem = import_membership(cur, now)
    ed = import_edges(cur, os.path.join(BASE, "raw_data", "graph.json"), now)
    dec = import_decisions(cur, args.current, now)
    c = getattr(import_plan, "_last_counts", {})
    snap = c.get("snapshot") or {}
    ext = c.get("extras") or {}
    create_imp_views(cur)
    pcl = import_position_claim_links(cur, now)   # step 9 (needs imp_claims_decay view)
    create_position_claim_views(cur)
    adj = import_graph_adj(cur, now)              # step 10 (needs imp_edges)
    ego = import_ego_depth(cur, now)              # step 10
    create_ego_views(cur)                         # step 10
    wf = import_score_waterfall(cur, now)         # step 11
    create_decision_readout_views(cur)             # step 11
    create_step12_views(cur)                       # step 12 (query-time only)
    pcov = import_price_coverage(cur, now)         # step 13 (reads canonical prices)
    create_step13_views(cur)                       # step 13 (query-time only)
    create_step14_views(cur)                       # step 14 (query-time only)
    oosr = import_oos_returns(cur, now)           # step 15 (reads canonical prices RO)
    oosw = import_oos_window(cur, now)            # step 15 (reads canonical prices RO)
    create_step15_views(cur)                       # step 15 (query-time only)
    create_step16_views(cur)                       # step 16 (query-time only)
    create_step17_views(cur)                       # step 17 (query-time only)
    create_step18_views(cur)                       # step 18 (query-time only)
    create_step19_views(cur)                       # step 19 (query-time only)
    create_step20_views(cur)                       # step 20 (query-time only)
    create_step21_views(cur)                       # step 21 (query-time only)
    create_step22_views(cur)                       # step 22 (query-time only)
    create_step23_views(cur)                       # step 23 (query-time only)
    create_step24_views(cur)                       # step 24 (query-time only)
    pbp = import_paper_book_positions(cur, now)     # step 25 (materialized from imp_plan_books)
    create_step25_views(cur)                       # step 25 (query-time only)
    create_step26_views(cur)                       # step 26 (query-time only)
    create_step27_views(cur)                       # step 27 (query-time only)
    pcp = import_position_close_path(cur, now)     # step 28 (materialized from canonical prices RO)
    create_step28_views(cur)                       # step 28 (query-time only)
    create_step29_views(cur)                       # step 29 (query-time only)
    create_step30_views(cur)                       # step 30 (query-time only)
    create_step31_views(cur)                       # step 31 (query-time only)
    create_step32_views(cur)                       # step 32 (query-time only)
    create_step33_views(cur)                       # step 33 (query-time only)
    create_step34_views(cur)                       # step 34 (query-time only)
    create_step35_views(cur)                       # step 35 (query-time only)
    v6_cfg = cur.execute("SELECT COUNT(*) FROM imp_plan_v6_config").fetchone()[0]
    v6_tw = cur.execute("SELECT COUNT(*) FROM imp_v6_tournament_weights").fetchone()[0]
    v6_rt = cur.execute("SELECT COUNT(*) FROM imp_v6_ripple_top").fetchone()[0]
    v6_hb = cur.execute("SELECT COUNT(*) FROM imp_v6_hold_band_kept").fetchone()[0]
    v6_ex = cur.execute("SELECT COUNT(*) FROM imp_plan_extras_inventory").fetchone()[0]
    pbo_rows = cur.execute("SELECT COUNT(*) FROM imp_paper_books_oos").fetchone()[0]
    udp_rows = cur.execute("SELECT COUNT(*) FROM imp_universe_decision_page").fetchone()[0]
    pbs_rows = cur.execute("SELECT COUNT(*) FROM imp_paper_book_sleeves").fetchone()[0]
    tp_struct = cur.execute("SELECT COUNT(*) FROM imp_test_structure").fetchone()[0]
    tp_buckets = cur.execute("SELECT COUNT(*) FROM imp_test_structure_census").fetchone()[0]
    conc_pos = cur.execute("SELECT COUNT(*) FROM imp_position_concentration").fetchone()[0]
    conc_clusters = cur.execute("SELECT COUNT(*) FROM imp_cluster_exposure").fetchone()[0]
    cbs_buckets = cur.execute("SELECT COUNT(*) FROM imp_calibration_by_structure").fetchone()[0]
    cbs_dims = cur.execute("SELECT COUNT(*) FROM imp_calibration_by_structure_conservation").fetchone()[0]
    pfv_pos = cur.execute("SELECT COUNT(*) FROM imp_position_forecast_vs_oos").fetchone()[0]
    pfv_q = cur.execute("SELECT COUNT(*) FROM imp_position_v6_question_vs_oos").fetchone()[0]
    mlc_rows = cur.execute("SELECT COUNT(*) FROM imp_membership_lifecycle").fetchone()[0]
    mlc_buckets = cur.execute("SELECT COUNT(*) FROM imp_membership_lifecycle_census").fetchone()[0]
    cf_rows = cur.execute("SELECT COUNT(*) FROM imp_coverage_freshness").fetchone()[0]
    cf_buckets = cur.execute("SELECT COUNT(*) FROM imp_coverage_freshness_census").fetchone()[0]
    fn_rows = cur.execute("SELECT COUNT(*) FROM imp_plan_funnel").fetchone()[0]
    fn_buckets = cur.execute("SELECT COUNT(*) FROM imp_plan_funnel_census").fetchone()[0]
    rid, arow = _log_ingestion(
        cur, args.db, started, args.notes, args.current, cal, mem,
        extra=f"edges={ed['edges']} ended={ed['ended']} "
              f"inserted={ed['inserted']} updated={ed['updated']} "
              f"skipped={ed['skipped']} stale_deleted={ed['stale_deleted']} "
              f"decisions={dec['n']} in={dec['in']} "
              f"out_not_selected={dec['out_not_selected']} "
              f"out_excluded={dec['out_excluded']} "
              f"snapshot={snap.get('inserted', 0)}/{snap.get('updated', 0)} "
              f"extras={ext.get('written', 0)} "
              f"source_claims={src['inserted']}/{src['skipped']}/"
              f"{src['stale_deleted']} "
              f"position_claim_links={pcl['linked']} "
              f"ins={pcl['inserted']} upd={pcl['updated']} "
              f"eligible={pcl['eligible']} "
              f"ego_adj={adj['rows']} ego_depth={ego['rows']} "
              f"ego1={ego['hop1']} ego2={ego['hop2']} "
              f"ego_ins={ego['inserted']} ego_upd={ego['updated']} "
              f"waterfall={wf['rows']} wf_ins={wf['inserted']} "
              f"wf_upd={wf['updated']} wf_del={wf['stale_deleted']} "
              f"price_coverage={pcov['rows']} pcov_ins={pcov['inserted']} "
              f"pcov_upd={pcov['updated']} pcov_skip={pcov['skipped']} "
              f"pcov_del={pcov['stale_deleted']} "
              f"oos_ret={oosr['rows']}/{oosr['inserted']}/{oosr['updated']}/"
              f"{oosr['skipped']}/{oosr['stale_deleted']} "
              f"oos_win={oosw['rows']}/{oosw['inserted']}/{oosw['updated']}/"
              f"{oosw['skipped']}/{oosw['stale_deleted']} "
              f"conc_pos={conc_pos} conc_clusters={conc_clusters} "
              f"test_structure={tp_struct} structure_buckets={tp_buckets} "
              f"calibration_by_structure={cbs_buckets} cbs_dims={cbs_dims} "
              f"forecast_vs_oos={pfv_pos} v6_questions={pfv_q} "
              f"membership_lifecycle={mlc_rows} lifecycle_buckets={mlc_buckets} "
              f"coverage_freshness={cf_rows} freshness_buckets={cf_buckets} "
              f"paper_book_positions={pbp['rows']}/{pbp['n_books']}/"
              f"{pbp['inserted']}/{pbp['updated']}/{pbp['skipped']}/"
              f"{pbp['stale_deleted']} paper_books_oos={pbo_rows} "
              f"paper_book_sleeves={pbs_rows} "
              f"plan_funnel={fn_rows} funnel_buckets={fn_buckets} "
              f"v6_config={v6_cfg} v6_tournament={v6_tw} v6_ripple={v6_rt} "
              f"v6_hold_band={v6_hb} v6_extras={v6_ex} "
              f"universe_decision_page={udp_rows}")
    print(f"ingestion: run_id={rid} notes_files={arow[3]} notes_bytes={arow[4]} "
          f"notes_sha={arow[5][:12]} current_sha={arow[6][:12]} runtime={arow[16]:.1f}s")
    con.commit()

    total_claims = cur.execute("SELECT COUNT(*) FROM imp_claims").fetchone()[0]
    sup_links = cur.execute("SELECT COUNT(*) FROM imp_claims WHERE supersedes_claim_id IS NOT NULL").fetchone()[0]
    next_links = cur.execute("SELECT COUNT(*) FROM imp_claims WHERE superseded_by IS NOT NULL").fetchone()[0]
    current = cur.execute("SELECT COUNT(*) FROM imp_claims WHERE superseded_by IS NULL").fetchone()[0]
    by_tier = dict(cur.execute("SELECT tier, COUNT(*) FROM imp_claims GROUP BY tier").fetchall())
    meta = cur.execute("SELECT month, asof FROM imp_plan_meta LIMIT 1").fetchone()

    print(f"plan: {n_pos} positions imported (month={meta[0] if meta else None}, asof={meta[1] if meta else None})")
    print(f"plan artifacts: forecasts={c.get('forecasts')} v6={c.get('v6')} "
          f"selection={c.get('selection')} llm_review={c.get('llm_review')} "
          f"ratings={c.get('ratings')} top_buys={c.get('top_buys')} avoid={c.get('avoid')}")
    print(f"claims: inserted={ins} duplicates skipped={skip} superseding_links={sup} | "
          f"imp_claims total={total_claims} supersedes_links={sup_links} "
          f"next_links={next_links} current={current} | by tier={by_tier}")
    print(f"claim_full: {n_full} bullets (full Falsifiable text) | "
          f"tests: full={ev['full']} price={ev['price']} graded={ev['graded']} "
          f"pass={ev['pass']} fail={ev['fail']} unresolvable={ev['unresolvable']} "
          f"pending={ev['pending']} | upsert inserted={ev['inserted']} "
          f"updated={ev['updated']} skipped={ev['skipped']}")
    print(f"position outcomes: {n_pos_out}")
    print(f"path levels (step 28): closes_rows={pcp['rows']} tickers={pcp['tickers']} "
          f"asof_price_date={pcp['asof_price_date']} ins={pcp['inserted']} upd={pcp['updated']} "
          f"skip={pcp['skipped']} stale={pcp['stale_deleted']} other_sha={pcp['other_sha_deleted']}")
    n_due = cur.execute("SELECT COUNT(*) FROM imp_test_due").fetchone()[0]
    n_due_week = cur.execute("SELECT COUNT(*) FROM imp_test_due WHERE resolves_this_week=1").fetchone()[0]
    n_risk = cur.execute("SELECT COUNT(*) FROM imp_plan_position_risks").fetchone()[0]
    print(f"due/risks: {n_ext} changed rows; imp_test_due={n_due} rows "
          f"({n_due_week} due this week), imp_plan_position_risks={n_risk} rows")
    print(f"calibration: buckets={cal['buckets']} pass={cal['pass']} fail={cal['fail']} "
          f"overdue_unresolved={cal['overdue']} | upsert inserted={cal['inserted']} "
          f"updated={cal['updated']} skipped={cal['skipped']} | brier=NULL (no probabilities in claims)")
    print(f"membership: live={mem['live']} retired={mem['retired']} seed={mem['seed']} "
          f"wave={mem['wave']} unattributed={mem['unattributed']} "
          f"stale_deleted={mem['stale_deleted']} changed={mem['changed']} "
          f"total={mem['total']}")
    print(f"edges: source={ed['edges']} ended={ed['ended']} inserted={ed['inserted']} "
          f"updated={ed['updated']} skipped={ed['skipped']} "
          f"stale_deleted={ed['stale_deleted']} graph_date={ed['graph_date'] or '—'} | "
          f"imp_edges rows={cur.execute('SELECT COUNT(*) FROM imp_edges').fetchone()[0]}")
    print(f"decisions: {dec['n']} rows (IN={dec['in']} "
          f"OUT_NOT_SELECTED={dec['out_not_selected']} "
          f"OUT_EXCLUDED={dec['out_excluded']}) inserted={dec['inserted']} "
          f"updated={dec['updated']} skipped={dec['skipped']} "
          f"stale_deleted={dec['stale_deleted']} | imp_decisions rows="
          f"{cur.execute('SELECT COUNT(*) FROM imp_decisions').fetchone()[0]}")
    c = getattr(import_plan, "_last_counts", {})
    snap = c.get("snapshot") or {}
    ext = c.get("extras") or {}
    sha = _file_sha256(args.current) if os.path.exists(args.current) else ""
    print(f"plan snapshot: sha={sha[:12] or '—'} rows="
          f"{cur.execute('SELECT COUNT(*) FROM imp_plan_snapshots').fetchone()[0]} "
          f"insert/update={snap.get('inserted', 0)}/{snap.get('updated', 0)} | "
          f"extras blocks={ext.get('written', 0)}"
          + (f" missing={','.join(ext.get('missing') or [])}"
             if ext.get("missing") else "")
          + f" | source_claims inserted={src['inserted']} "
          f"skipped={src['skipped']} stale_deleted={src['stale_deleted']} | "
          f"imp_source_claims rows="
          f"{cur.execute('SELECT COUNT(*) FROM imp_source_claims').fetchone()[0]} | "
          f"imp_claims_decay rows="
          f"{cur.execute('SELECT COUNT(*) FROM imp_claims_decay').fetchone()[0]}")
    n_cov = cur.execute("SELECT COUNT(*) FROM imp_position_claim_coverage").fetchone()[0]
    n_fw = cur.execute("SELECT COUNT(*) FROM imp_position_claim_coverage WHERE firewall_ok=1").fetchone()[0]
    n_elig = cur.execute("SELECT COUNT(*) FROM imp_position_claim_eligible").fetchone()[0]
    print(f"position_claim_links: linked={pcl['linked']} over {pcl['positions']} positions "
          f"inserted={pcl['inserted']} updated={pcl['updated']} "
          f"skipped={pcl['skipped']} stale_deleted={pcl['stale_deleted']} | "
          f"eligible={pcl['eligible']} (view={n_elig}) | "
          f"imp_position_claim_coverage={n_cov} rows, firewall_ok={n_fw}")
    n_adj = cur.execute("SELECT COUNT(*) FROM imp_graph_adj").fetchone()[0]
    n_pego = cur.execute("SELECT COUNT(*) FROM imp_position_ego").fetchone()[0]
    n_esum = cur.execute("SELECT COUNT(*) FROM imp_ego_summary").fetchone()[0]
    print(f"ego_graph: adj={n_adj} (ins={adj['inserted']} upd={adj['updated']} "
          f"skip={adj['skipped']} del={adj['stale_deleted']}) | "
          f"depth rows={ego['rows']} (hop1={ego['hop1']} hop2={ego['hop2']}) "
          f"ins={ego['inserted']} upd={ego['updated']} "
          f"skip={ego['skipped']} del={ego['stale_deleted']} | "
          f"imp_position_ego={n_pego} rows, imp_ego_summary={n_esum} roots")
    n_chain = cur.execute("SELECT COUNT(*) FROM imp_decision_chain").fetchone()[0]
    n_dtw = cur.execute("SELECT COUNT(*) FROM imp_due_this_week").fetchone()[0]
    n_ledger = cur.execute("SELECT COUNT(*) FROM imp_hit_rate_ledger").fetchone()[0]
    print(f"decision_readout: waterfall={wf['rows']} rows "
          f"({wf['numeric']} numeric over {len(wf['components'])} components: "
          f"{','.join(wf['components'])}) ins={wf['inserted']} "
          f"upd={wf['updated']} skip={wf['skipped']} del={wf['stale_deleted']} | "
          f"imp_decision_chain={n_chain} rows, imp_due_this_week={n_dtw} rows, "
          f"imp_hit_rate_ledger={n_ledger} buckets")
    n_dpage = cur.execute("SELECT COUNT(*) FROM imp_position_decision_page").fetchone()[0]
    n_cdash = cur.execute("SELECT COUNT(*) FROM imp_calibration_dashboard").fetchone()[0]
    print(f"decision_page: imp_position_decision_page={n_dpage} rows "
          f"(positions={n_pos}), imp_calibration_dashboard={n_cdash} buckets")
    n_recon = cur.execute("SELECT COUNT(*) FROM imp_coverage_reconciliation").fetchone()[0]
    n_zero = cur.execute("SELECT COUNT(*) FROM imp_coverage_reconciliation "
                         "WHERE has_zero_claims=1").fetchone()[0]
    n_orph = cur.execute("SELECT COUNT(*) FROM imp_coverage_orphans").fetchone()[0]
    print(f"reconciliation: imp_price_coverage={pcov['rows']} rows "
          f"(ins={pcov['inserted']} upd={pcov['updated']} "
          f"skip={pcov['skipped']} del={pcov['stale_deleted']}) | "
          f"imp_coverage_reconciliation={n_recon} rows, "
          f"has_zero_claims={n_zero} | imp_coverage_orphans={n_orph} rows")
    n_conc = cur.execute("SELECT COUNT(*) FROM imp_position_concentration").fetchone()[0]
    n_cexp = cur.execute("SELECT COUNT(*) FROM imp_cluster_exposure").fetchone()[0]
    sm = cur.execute("SELECT effective_bets, hhi, top3_weight_share, "
                     "n_positions FROM imp_concentration_summary").fetchone()
    print(f"concentration: imp_position_concentration={n_conc} rows, "
          f"imp_concentration_summary=1 (effective_bets={sm[0]}, hhi={sm[1]}, "
          f"top3_share={sm[2]}, n_positions={sm[3]}), "
          f"imp_cluster_exposure={n_cexp} cluster buckets")
    n_bm = cur.execute("SELECT COUNT(*) FROM imp_oos_benchmarks").fetchone()[0]
    n_cal = cur.execute("SELECT COUNT(*) FROM imp_oos_calendar").fetchone()[0]
    ex = cur.execute("SELECT plan_return, spy_return, ew_universe_return, "
                     "gross_excess_vs_spy, gross_excess_vs_ew_universe, "
                     "oos_trading_days, n_universe_asof, n_universe_priced "
                     "FROM imp_oos_excess").fetchone()
    print(f"oos_excess: imp_oos_returns={oosr['rows']} rows "
          f"(ins={oosr['inserted']} upd={oosr['updated']} "
          f"skip={oosr['skipped']} del={oosr['stale_deleted']}), "
          f"imp_oos_window={oosw['rows']} rows "
          f"(ins={oosw['inserted']} upd={oosw['updated']} "
          f"skip={oosw['skipped']} del={oosw['stale_deleted']}) | "
          f"imp_oos_benchmarks={n_bm} series, imp_oos_calendar={n_cal} dates, "
          f"imp_oos_excess=1 (plan={ex[0]}, spy={ex[1]}, ew={ex[2]}, "
          f"gross_excess_spy={ex[3]}, gross_excess_ew={ex[4]}, "
          f"oos_days={ex[5]}, universe_asof={ex[6]} priced={ex[7]})")
    n_sig = cur.execute("SELECT COUNT(*) FROM imp_candidate_signal_returns").fetchone()[0]
    cov = cur.execute("SELECT n_candidates, n_picked, n_not_picked, "
                      "n_with_oos_return, n_with_all_4_signals "
                      "FROM imp_candidate_signal_coverage").fetchone()
    print(f"candidate_signal_returns: {n_sig} rows | "
          f"imp_candidate_signal_coverage=1 (n_candidates={cov[0]}, "
          f"picked={cov[1]}, not_picked={cov[2]}, "
          f"with_oos_return={cov[3]}, with_all_4_signals={cov[4]})")
    n_ed = cur.execute("SELECT COUNT(*) FROM imp_edges_decay").fetchone()[0]
    n_cen = cur.execute("SELECT COUNT(*) FROM imp_edges_decay_census").fetchone()[0]
    esm = cur.execute("SELECT graph_date, n_edges, n_ended, n_with_valid_from, "
                      "n_with_source, max_age_days, n_any_endpoint_in_plan "
                      "FROM imp_edges_decay_summary").fetchone()
    print(f"edges_decay: imp_edges_decay={n_ed} rows (1:1 with imp_edges), "
          f"imp_edges_decay_summary=1 (graph_date={esm[0]}, edges={esm[1]}, "
          f"ended={esm[2]}, with_valid_from={esm[3]}, with_source={esm[4]}, "
          f"max_age_days={esm[5]}, any_endpoint_in_plan={esm[6]}), "
          f"imp_edges_decay_census={n_cen} buckets")
    n_prov = cur.execute("SELECT COUNT(*) FROM imp_claim_provenance").fetchone()[0]
    n_audit = cur.execute("SELECT COUNT(*) FROM imp_firewall_position_audit").fetchone()[0]
    psm = cur.execute("SELECT n_claims, n_distinct_claim_ids, claim_date, "
                      "n_with_url, n_with_source_row, n_with_link, "
                      "n_current, n_with_lag_days, min_lag_days, max_lag_days, "
                      "n_distinct_link_domains FROM imp_claim_provenance_summary").fetchone()
    print(f"claim_provenance: imp_claim_provenance={n_prov} rows (1:1 with imp_claims), "
          f"imp_claim_provenance_summary=1 (n_claims={psm[0]}, "
          f"distinct_ids={psm[1]}, claim_date={psm[2]}, with_url={psm[3]}, "
          f"with_retrieved_at={psm[4]}, with_link={psm[5]}, current={psm[6]}, "
          f"with_lag={psm[7]}, lag_range={psm[8]}..{psm[9]}, "
          f"distinct_link_domains={psm[10]}), "
          f"imp_firewall_position_audit={n_audit} rows")
    n_attr = cur.execute("SELECT COUNT(*) FROM imp_test_source_attribution").fetchone()[0]
    n_src = cur.execute("SELECT COUNT(*) FROM imp_calibration_by_source").fetchone()[0]
    ssm = cur.execute("SELECT n_attribution_rows, n_distinct_claim_keys, "
                      "n_domains, n_attributed, n_unattributed, "
                      "n_multi_domain_claims, n_buckets, sum_bucket_n_tests, "
                      "n_tests, n_pass, n_fail, claim_date "
                      "FROM imp_calibration_by_source_summary").fetchone()
    print(f"calibration_by_source: imp_test_source_attribution={n_attr} rows, "
          f"imp_calibration_by_source={n_src} buckets, "
          f"imp_calibration_by_source_summary=1 "
          f"(attributions={ssm[0]}, distinct_claims={ssm[1]}, "
          f"domains={ssm[2]}, attributed={ssm[3]}, unattributed={ssm[4]}, "
          f"multi_domain={ssm[5]}, buckets={ssm[6]}, sum_bucket_tests={ssm[7]}, "
          f"tests={ssm[8]}, pass={ssm[9]}, fail={ssm[10]}, claim_date={ssm[11]}, "
          f"brier=NULL lane=NULL)")
    tsum = cur.execute("SELECT n_tests, n_distinct_claim_keys, n_plan_sha256, "
                       "n_with_variable, n_with_threshold, n_with_horizon, "
                       "n_with_check_date, n_with_benchmark, n_with_fragment, "
                       "n_distinct_variables, n_distinct_thresholds, "
                       "n_distinct_horizons, n_distinct_benchmarks, "
                       "n_buckets, sum_bucket_n_tests, n_full_bullets, "
                       "n_outcomes, claim_date "
                       "FROM imp_test_structure_summary").fetchone()
    print(f"test_structure: imp_test_structure={tp_struct} rows (1:1 with "
          f"imp_claim_full), imp_test_structure_census={tp_buckets} buckets, "
          f"imp_test_structure_summary=1 (tests={tsum[0]}, "
          f"distinct_keys={tsum[1]}, snapshots={tsum[2]}, "
          f"with_variable={tsum[3]}, with_threshold={tsum[4]}, "
          f"with_horizon={tsum[5]}, with_check_date={tsum[6]}, "
          f"with_benchmark={tsum[7]}, with_fragment={tsum[8]}, "
          f"variables={tsum[9]}, thresholds={tsum[10]}, horizons={tsum[11]}, "
          f"benchmarks={tsum[12]}, buckets={tsum[13]}, "
          f"sum_bucket_tests={tsum[14]}, full_bullets={tsum[15]}, "
          f"outcomes={tsum[16]}, claim_date={tsum[17]}, "
          f"brier=NULL base_rate=NULL lane=NULL)")
    csm = cur.execute("SELECT n_buckets, n_structure_dims, n_dims_conserved, "
                      "n_buckets_with_hit_rate, corpus_n_tests, corpus_n_pass "
                      "FROM imp_calibration_by_structure_summary").fetchone()
    print(f"calibration_by_structure: imp_calibration_by_structure={cbs_buckets} "
          f"buckets, imp_calibration_by_structure_conservation={cbs_dims} dims, "
          f"imp_calibration_by_structure_summary=1 (buckets={csm[0]}, "
          f"dims={csm[1]}, conserved={csm[2]}, with_hit_rate={csm[3]}, "
          f"corpus_tests={csm[4]}, corpus_pass={csm[5]}, "
          f"brier=NULL base_rate=NULL lane=NULL)")
    fsm = cur.execute("SELECT n_positions, n_with_exp_return, n_with_interval, "
                      "n_hold_band, n_with_oos_return, n_question_rows, "
                      "n_question_keys FROM imp_position_forecast_vs_oos_summary").fetchone()
    print(f"forecast_vs_oos: imp_position_forecast_vs_oos={pfv_pos} rows "
          f"(1:1 with positions), imp_position_v6_question_vs_oos={pfv_q} rows, "
          f"imp_position_forecast_vs_oos_summary=1 (positions={fsm[0]}, "
          f"with_exp_return={fsm[1]}, with_interval={fsm[2]}, "
          f"hold_band={fsm[3]}, with_oos_return={fsm[4]}, "
          f"question_rows={fsm[5]}, question_keys={fsm[6]}, "
          f"brier=NULL base_rate=NULL lane=NULL)")
    msm = cur.execute("SELECT n_membership_rows, n_active_at_plan_asof, "
                      "n_retired, n_census_buckets, n_dims_conserved "
                      "FROM imp_membership_lifecycle_summary").fetchone()
    print(f"membership_lifecycle: imp_membership_lifecycle={mlc_rows} rows "
          f"(1:1 with imp_membership), imp_membership_lifecycle_census="
          f"{mlc_buckets} buckets, imp_membership_lifecycle_conservation=9 "
          f"dims, imp_membership_lifecycle_summary=1 (rows={msm[0]}, "
          f"active_at_plan_asof={msm[1]}, retired={msm[2]}, "
          f"buckets={msm[3]}, dims_conserved={msm[4]})")
    cfs = cur.execute("SELECT n_tickers, n_with_fresh21_claim, "
                      "total_fresh21_claims, tier_delta, n_dims_conserved "
                      "FROM imp_coverage_freshness_summary").fetchone()
    print(f"coverage_freshness: imp_coverage_freshness={cf_rows} rows "
          f"(1:1 with imp_coverage_reconciliation), "
          f"imp_coverage_freshness_census={cf_buckets} buckets, "
          f"imp_coverage_freshness_conservation=12 dims, "
          f"imp_coverage_freshness_summary=1 (tickers={cfs[0]}, "
          f"with_fresh21_claim={cfs[1]}, fresh21_claims={cfs[2]}, "
          f"tier_delta={cfs[3]}, dims_conserved={cfs[4]})")
    pbs = cur.execute("SELECT n_books, sum_book_positions, "
                      "n_books_full_price_coverage, n_books_with_oos_return, "
                      "positions_delta FROM imp_paper_books_summary").fetchone()
    print(f"paper_books: imp_paper_book_positions={pbp['rows']} rows "
          f"({pbp['n_books']} books, ins={pbp['inserted']} "
          f"upd={pbp['updated']} skip={pbp['skipped']} "
          f"del={pbp['stale_deleted']}), imp_paper_book_position_oos="
          f"{cur.execute('SELECT COUNT(*) FROM imp_paper_book_position_oos').fetchone()[0]} rows, "
          f"imp_paper_books_oos={pbo_rows} books, "
          f"imp_paper_book_sleeves={pbs_rows} sleeves, "
          f"imp_paper_books_summary=1 (books={pbs[0]}, positions={pbs[1]}, "
          f"full_coverage={pbs[2]}, with_oos_return={pbs[3]}, "
          f"positions_delta={pbs[4]})")
    n_ls = cur.execute("SELECT COUNT(*) FROM imp_position_claim_links_structure").fetchone()[0]
    n_lc = cur.execute("SELECT COUNT(*) FROM imp_position_claim_links_census").fetchone()[0]
    n_lco = cur.execute("SELECT COUNT(*) FROM imp_position_claim_links_conservation").fetchone()[0]
    print(f"position_claim_links_census: structure={n_ls} rows, "
          f"census={n_lc} buckets, conservation={n_lco} dims, summary=1")
    con.close()


if __name__ == "__main__":
    main()
