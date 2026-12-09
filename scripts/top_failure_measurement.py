#!/usr/bin/env python3
"""Rank failure classes by the thing that actually costs something: labs.

A count of failure events is not a measurement. `nested_api_not_ready` firing
40,000 times on one lab for six hours and `vault_decryption_failed` firing 40
times across 40 labs are the same number to `ORDER BY count(*)` and completely
different to the person who has to fix them. This ranks by distinct labs
affected first, occurrences second, and then reports what we did about each
one — because a class we detect perfectly and never act on is a cost, not a
win.

Read-only: every statement here is a SELECT. It is safe to point at
production.

What it prints, per class:

  labs            distinct lab_codes with a FAILING evaluation in the window

                  Warn is deliberately excluded. A rubric criterion marked
                  `required: false` produces `warn` when it misses, so a
                  warn-only class like `guest_agent_not_connected` can never
                  fail a lab. Ranking fail and warn together makes the largest
                  optional-criteria signal look like the largest defect.
  occurrences     failing evaluations
  clusters        spread — 1 cluster is a cluster problem, 6 is a bug
  chronic labs    labs that failed the same class >= --chronic-threshold
                  times; chronic is the improvement target, one-off is noise
  trend           occurrences this window vs the window before it
  resolved        human- or system-recorded resolutions, with median TTR
  verdicts        investigations that produced a real verdict, and spend
  unreviewed      completed investigations nobody has looked at

Usage:
  python3 -m scripts.top_failure_measurement --days 7
  python3 -m scripts.top_failure_measurement --days 7 --top 5 --json out.json
  python3 -m scripts.top_failure_measurement --days 30 --cluster ocpv04

Connection comes from --database-url, else STARGATE_DATABASE_URL, else
DATABASE_URL. Never pass a URL on the command line on a shared host: it lands
in shell history.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

def _evals_cte(days_param: str, cluster_filter: str) -> str:
    """Expanded, filtered evaluations.

    `failure_class` can hold a comma-joined list — 127 events and 18
    investigations did as of the 23 Nov review (P1.4) — and a plain GROUP BY
    turns `"image_pull_backoff, pod_pending"` into a class of its own, which
    then looks like a rare defect instead of two common ones. Splitting here
    means the ranking is over real classes. The filter stays on `evaluated_at`
    first because `idx_eval_evaluated_at` is the only thing keeping this off a
    full 85M-row scan.
    """
    return f"""
WITH ev AS (
    SELECT trim(unnest(string_to_array(failure_class, ','))) AS failure_class,
           lab_code,
           cluster_name,
           evaluated_at
    FROM evaluations
    WHERE evaluated_at > now() - make_interval(days => %({days_param})s)
      AND outcome = 'fail'
      AND failure_class IS NOT NULL
      AND failure_class <> ''
      {cluster_filter}
)
"""


def _top_sql(cluster_filter: str) -> str:
    return _evals_cte("days", cluster_filter) + """
SELECT failure_class,
       count(*)                              AS occurrences,
       count(DISTINCT lab_code)              AS labs,
       count(DISTINCT cluster_name)          AS clusters,
       min(evaluated_at)                     AS first_seen,
       max(evaluated_at)                     AS last_seen
FROM ev
WHERE failure_class <> ''
GROUP BY failure_class
ORDER BY labs DESC, occurrences DESC
LIMIT %(top)s
"""


def _chronic_sql(cluster_filter: str) -> str:
    return _evals_cte("days", cluster_filter) + """
SELECT failure_class, count(*) AS chronic_labs
FROM (
    SELECT failure_class, lab_code, count(*) AS c
    FROM ev
    WHERE failure_class = ANY(%(classes)s)
      AND lab_code IS NOT NULL
    GROUP BY failure_class, lab_code
    HAVING count(*) >= %(threshold)s
) per_lab
GROUP BY failure_class
"""


def _trend_sql(cluster_filter: str) -> str:
    return _evals_cte("double_days", cluster_filter) + """
SELECT failure_class,
       count(*) FILTER (WHERE evaluated_at > now() - make_interval(days => %(days)s)) AS current_window,
       count(*) FILTER (
           WHERE evaluated_at <= now() - make_interval(days => %(days)s)
             AND evaluated_at > now() - make_interval(days => %(double_days)s)
       ) AS prior_window
FROM ev
WHERE failure_class = ANY(%(classes)s)
GROUP BY failure_class
"""

RESOLUTION_SQL = """
SELECT failure_class,
       count(*)                                             AS records,
       count(*) FILTER (WHERE resolution_type = 'lifecycle_complete') AS teardown_only,
       count(*) FILTER (WHERE resolution_type <> 'lifecycle_complete') AS fault_resolutions,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY ttr_seconds) AS p50_ttr,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY ttr_seconds) AS p95_ttr
FROM resolution_records
WHERE detected_at > now() - make_interval(days => %(days)s)
  AND failure_class = ANY(%(classes)s)
GROUP BY failure_class
"""

INVESTIGATION_SQL = """
SELECT failure_class,
       count(*)                                                          AS investigations,
       count(*) FILTER (WHERE status = 'complete')                       AS complete,
       count(*) FILTER (WHERE trust_dimensions->>'verdict' IS NOT NULL)  AS with_verdict,
       count(*) FILTER (WHERE trust_dimensions->>'verdict' = 'UNKNOWN')  AS verdict_unknown,
       count(*) FILTER (
           WHERE status = 'complete' AND review_state = 'unreviewed'
       )                                                                 AS unreviewed,
       coalesce(sum(cost_estimate), 0)                                   AS spend_usd
FROM investigations
WHERE created_at > now() - make_interval(days => %(days)s)
  AND failure_class = ANY(%(classes)s)
GROUP BY failure_class
"""

def _context_sql(cluster_filter: str) -> str:
    # The filter must be spliced into the text, not bound as a parameter: bound,
    # psycopg2 renders it as a quoted string literal and the WHERE clause stops
    # being a predicate. The header then prints zeros while the ranking below it
    # is computed from the same rows — a contradiction that is easy to miss.
    return f"""
SELECT count(*)                                   AS failing_evaluations,
       count(DISTINCT lab_code)                   AS labs_failing,
       count(DISTINCT cluster_name)               AS clusters,
       count(DISTINCT failure_class)              AS classes_seen
FROM evaluations
WHERE evaluated_at > now() - make_interval(days => %(days)s)
  AND outcome = 'fail'
  {cluster_filter}
"""

VERDICT_MIX_SQL = """
SELECT coalesce(trust_dimensions->>'verdict', '(none)') AS verdict, count(*) AS n
FROM investigations
WHERE created_at > now() - make_interval(days => %(days)s)
GROUP BY 1
ORDER BY 2 DESC
"""

BACKLOG_SQL = """
SELECT count(*) AS unreviewed
FROM investigations
WHERE status = 'complete' AND review_state = 'unreviewed'
"""


def _connect(url: Optional[str], statement_timeout: int = 600):
    import psycopg2

    dsn = url or os.environ.get("STARGATE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit(
            "No database URL. Set STARGATE_DATABASE_URL or pass --database-url.\n"
            "Inside the cluster: oc port-forward deploy/stargate-postgres 5432:5432"
        )
    conn = psycopg2.connect(dsn)
    # The evidence table is ~85M rows and 30 GB (Nov 19 measurement). A runaway
    # window query should fail with a clear timeout, not hold a port-forward
    # open indefinitely.
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = %s", (statement_timeout * 1000,))
    conn.commit()
    return conn


def _rows(cur, sql: str, **params) -> List[Dict[str, Any]]:
    cur.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _money(v: Optional[float]) -> str:
    return "—" if v is None else f"${v:,.2f}"


def _num(v: Optional[float]) -> str:
    return "—" if v is None else f"{v:,.0f}"


def _cluster_filter(clusters: Optional[List[str]], exclude: Optional[List[str]]) -> str:
    """Build the cluster predicate for the shared CTEs.

    `exclude` exists because onboarding is not instantaneous: a cluster added
    three days ago is inside a 7-day window with three days of coverage, and
    folding its partial window into a ranking silently dilutes every class it
    has not had time to accumulate. Excluding it here and measuring it in its
    own window is the only honest comparison.

    A NULL cluster_name is kept by an exclusion filter: it is unmapped data,
    not excluded data.
    """
    parts = []
    if clusters:
        parts.append("AND cluster_name = ANY(%(clusters)s)")
    if exclude:
        parts.append("AND (cluster_name IS NULL OR cluster_name <> ALL(%(exclude_clusters)s))")
    return "\n      ".join(parts)


def gather(
    cur,
    days: int,
    top: int,
    clusters: Optional[List[str]],
    threshold: int,
    exclude_clusters: Optional[List[str]] = None,
) -> Dict[str, Any]:
    cluster_filter = _cluster_filter(clusters, exclude_clusters)
    base = {
        "days": days,
        "cluster_filter": cluster_filter,
        "clusters": clusters,
        "exclude_clusters": exclude_clusters,
    }
    cluster = clusters[0] if clusters and len(clusters) == 1 else (clusters or None)

    leaders = _rows(cur, _top_sql(cluster_filter), top=top, **base)
    if not leaders:
        return {"window_days": days, "cluster": cluster, "classes": [], "context": {}}

    classes = [r["failure_class"] for r in leaders]
    params = {**base, "classes": classes, "threshold": threshold, "double_days": days * 2}

    chronic = {r["failure_class"]: r["chronic_labs"]
               for r in _rows(cur, _chronic_sql(cluster_filter), **params)}
    trend = {r["failure_class"]: r
             for r in _rows(cur, _trend_sql(cluster_filter), **params)}
    resolutions = {r["failure_class"]: r for r in _rows(cur, RESOLUTION_SQL, **params)}
    investigations = {r["failure_class"]: r for r in _rows(cur, INVESTIGATION_SQL, **params)}

    for row in leaders:
        cls = row["failure_class"]
        row["chronic_labs"] = chronic.get(cls, 0)
        t = trend.get(cls) or {}
        row["prior_window"] = t.get("prior_window", 0)
        row["current_window"] = t.get("current_window", 0)
        row["resolutions"] = resolutions.get(cls) or {}
        row["investigations"] = investigations.get(cls) or {}

    context = _rows(
        cur,
        _context_sql(cluster_filter),
        days=days,
        clusters=clusters or [],
        exclude_clusters=exclude_clusters or [],
    )
    verdict_mix = _rows(cur, VERDICT_MIX_SQL, days=days)
    backlog = _rows(cur, BACKLOG_SQL)[0]["unreviewed"]

    return {
        "window_days": days,
        "cluster": cluster,
        "clusters": clusters,
        "exclude_clusters": exclude_clusters,
        "chronic_threshold": threshold,
        "classes": leaders,
        "context": context[0] if context else {},
        "verdict_mix": verdict_mix,
        "review_backlog": backlog,
    }


def render(data: Dict[str, Any], triage_minutes: float) -> None:
    ctx = data["context"] or {}
    print()
    scope = ""
    clusters = data.get("clusters") or []
    exclude = data.get("exclude_clusters") or []
    if clusters:
        scope += f", clusters {', '.join(clusters)}"
    if exclude:
        scope += f", excluding {', '.join(exclude)}"
    print(f"Top failure classes — last {data['window_days']} days{scope}")
    print(f"  {_num(ctx.get('failing_evaluations'))} failing evaluations · "
          f"{_num(ctx.get('labs_failing'))} labs · "
          f"{_num(ctx.get('clusters'))} clusters · "
          f"{_num(ctx.get('classes_seen'))} distinct classes")
    print()

    header = (
        f"{'#':>2}  {'failure_class':34s} {'labs':>5} {'occ':>7} {'clu':>4} "
        f"{'chron':>5} {'trend':>7} {'resolved':>8} {'verdict':>8} {'unrev':>6} {'spend':>9}"
    )
    print(header)
    print("-" * len(header))
    for i, row in enumerate(data["classes"], 1):
        inv = row["investigations"] or {}
        res = row["resolutions"] or {}
        cur_n, prev_n = row["current_window"], row["prior_window"]
        trend = "new" if not prev_n else f"{(cur_n - prev_n) / prev_n * 100:+.0f}%"
        verdict_n = inv.get("with_verdict") or 0
        inv_n = inv.get("investigations") or 0
        verdict = f"{verdict_n}/{inv_n}" if inv_n else "0/0"
        print(
            f"{i:>2}  {(row['failure_class'] or '?')[:34]:34s} "
            f"{row['labs']:>5} {row['occurrences']:>7} {row['clusters']:>4} "
            f"{row['chronic_labs']:>5} {trend:>7} {res.get('fault_resolutions', 0):>8} "
            f"{verdict:>8} {inv.get('unreviewed', 0):>6} {_money(inv.get('spend_usd')):>9}"
        )

    print()
    print("Resolution timing (rows with a recorded TTR):")
    any_ttr = False
    for row in data["classes"]:
        res = row["resolutions"] or {}
        if res.get("p50_ttr"):
            any_ttr = True
            print(f"  {(row['failure_class'] or '?')[:34]:34s} "
                  f"p50 {res['p50_ttr'] / 60:6.0f} min · p95 {res['p95_ttr'] / 60:7.0f} min")
    if not any_ttr:
        print("  none — no class in the top N has a recorded detection→resolution pair.")

    print()
    print(f"Verdict mix in window (all classes): "
          + ", ".join(f"{v['verdict'].lower()} {v['n']}" for v in data["verdict_mix"]))
    print(f"Review backlog (all time, completed but unreviewed): {_num(data['review_backlog'])}")

    inv_total = sum((r["investigations"] or {}).get("investigations", 0) for r in data["classes"])
    inv_classified = sum((r["investigations"] or {}).get("with_verdict", 0) for r in data["classes"])
    if inv_total:
        share = inv_classified / inv_total
        hours = inv_classified * triage_minutes / 60
        print()
        print(f"Value inputs (assumption: {triage_minutes:.0f} min of human triage per classification)")
        print(f"  classified without a human: {inv_classified}/{inv_total} ({share:.0%}) "
              f"≈ {hours:,.1f} engineer-hours in {data['window_days']} days")
        print(f"  still queued for review:    {_num(data['review_backlog'])} "
              f"≈ {data['review_backlog'] * triage_minutes / 60:,.0f} engineer-hours of debt")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="window in days (default 7)")
    ap.add_argument("--top", type=int, default=5, help="how many classes to rank (default 5)")
    ap.add_argument("--cluster", action="append", metavar="NAME",
                    help="restrict to this cluster_name; repeat for several")
    ap.add_argument("--exclude-cluster", action="append", metavar="NAME",
                    help="drop this cluster_name; repeat for several (use to keep a "
                         "recently-onboarded cluster's partial window out of the ranking)")
    ap.add_argument("--chronic-threshold", type=int, default=3,
                    help="failures on one lab before it counts as chronic (default 3)")
    ap.add_argument("--triage-minutes", type=float, default=25.0,
                    help="assumed human minutes per manual triage, for the value line (default 25)")
    ap.add_argument("--json", metavar="PATH", help="also write the raw result as JSON")
    ap.add_argument("--database-url", help="override STARGATE_DATABASE_URL")
    ap.add_argument("--statement-timeout", type=int, default=600,
                    help="per-statement timeout in seconds (default 600)")
    args = ap.parse_args()

    conn = _connect(args.database_url, args.statement_timeout)
    try:
        cur = conn.cursor()
        data = gather(cur, args.days, args.top, args.cluster, args.chronic_threshold,
                      exclude_clusters=args.exclude_cluster)
    finally:
        conn.rollback()  # read-only; nothing to commit
        conn.close()

    if not data["classes"]:
        print(f"No failing evaluations in the last {args.days} days.", file=sys.stderr)
        return 1

    render(data, args.triage_minutes)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(data, f, indent=2, default=str)
        print(f"\nraw: {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
