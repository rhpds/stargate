"""Prometheus metrics for StarGate API."""

from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST


def request_metric_labels(request):
    """Only bounded, registered route templates belong in metric labels.

    Raw URLs contain unbounded user/resource IDs, including on 404s and SPA
    fallbacks. Route matching has completed when the response is recorded.
    """
    method = request.method if request.method in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "OTHER"
    route = request.scope.get("route")
    path = getattr(route, "path", None) or "<unmatched>"
    return method, path

http_requests_total = Counter(
    "stargate_http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)

http_request_duration = Histogram(
    "stargate_http_request_duration_seconds",
    "HTTP request duration",
    ["method", "path"],
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30],
)

llm_calls_total = Counter(
    "stargate_llm_calls_total",
    "Total LLM calls",
    ["endpoint", "success"],
)

llm_call_duration = Histogram(
    "stargate_llm_call_duration_seconds",
    "LLM call duration",
    ["endpoint"],
    buckets=[0.5, 1, 2.5, 5, 10, 30, 60, 90],
)

llm_tokens_total = Counter(
    "stargate_llm_tokens_total",
    "Total LLM tokens consumed",
    ["endpoint", "type"],
)

cache_operations = Counter(
    "stargate_cache_operations_total",
    "Cache hits and misses",
    ["cache", "result"],
)

mv_refresh_duration = Gauge(
    "stargate_mv_refresh_duration_seconds",
    "Last MV refresh duration",
)

scanner_clusters_healthy = Gauge(
    "stargate_scanner_clusters_healthy",
    "Number of healthy clusters from last scan",
)

#: Per-cluster verdict from the latest tier-1 snapshot. Numeric so a rule can
#: express "at least one cluster is critical or unreachable" without matching
#: on label values: 2=healthy, 1=warning, 0=critical or error. The aggregate
#: `scanner_clusters_healthy` above cannot express that distinction — a
#: capacity warning and an unreachable cluster both merely lower the count.
cluster_health = Gauge(
    "stargate_cluster_health",
    "Per-cluster scan verdict: 2=healthy, 1=warning, 0=critical or error",
    ["cluster"],
)

#: Unix time of the last completed tier-1 tick, per cluster, republished from
#: the snapshot's own `scanned_at`. Deliberately a timestamp and not an age
#: computed here: an age only moves when the publisher runs, and the case this
#: exists to catch is the publisher no longer running. Prometheus evaluates
#: `time() - stargate_cluster_last_scan_timestamp_seconds`, which keeps
#: advancing whether or not a new snapshot arrives.
cluster_last_scan = Gauge(
    "stargate_cluster_last_scan_timestamp_seconds",
    "Unix timestamp of the last completed tier-1 scan, per cluster",
    ["cluster"],
)

# Tier-3 freshness is per namespace, not per tick: the cluster-scan snapshot
# that drives `scanner_clusters_healthy` is refreshed every five minutes and
# stays fresh while tier 3 is wedged. See api/tier3_freshness.py for how these
# are derived from `runs`.
tier3_sweep_age_seconds = Gauge(
    "stargate_tier3_sweep_age_seconds",
    "Age of the least recently scanned live sandbox namespace, per cluster",
    ["cluster"],
)

tier3_never_scanned = Gauge(
    "stargate_tier3_never_scanned",
    "Live sandbox namespaces with no tier-3 run in the lookback window",
    ["cluster"],
)

tier3_live_namespaces = Gauge(
    "stargate_tier3_live_namespaces",
    "Live sandbox namespaces the scanner is rotating through",
    ["cluster"],
)

#: Lab namespaces the cluster has but tier 3 cannot reach: the namespace
#: exists and nothing runs in it, so no pod puts it in the rotation. Kept
#: separate from `tier3_live_namespaces` because they answer different
#: questions — that one is "how far behind is the sweep", this one is "how
#: much of the fleet is not in the sweep at all". A lab in this state is not
#: necessarily broken (it may be a reservation nobody has started), but
#: StarGate currently cannot say either way, and silence is not evidence.
tier3_unobserved_namespaces = Gauge(
    "stargate_tier3_unobserved_namespaces",
    "Lab namespaces with no pods, invisible to the tier-3 rotation",
    ["cluster"],
)

# Investigation classification quality. Published from the API refresh loop
# (see api/investigation_metrics.py), not computed at scrape time: these are
# aggregates, and /metrics is scraped every 15 s and sits behind the probes.
#: Windowed (default 7 days, `STARGATE_INVESTIGATION_METRIC_WINDOW_DAYS`), not
#: lifetime: a lifetime count only grows, so it can never show the unclassified
#: share falling. `none` means a report completed without stating a verdict —
#: a compliance failure, not a diagnosis of "unknown".
investigations_by_verdict = Gauge(
    "stargate_investigations_by_verdict",
    "Investigations created in the recent window, by verdict (none = no verdict stated)",
    ["verdict"],
)

#: Completed investigations nobody has reviewed. Review is the durable
#: classification channel: an approval writes a KnowledgeEntry keyed
#: `lab_code:failure_class`, which later investigations match. The queue was
#: 3,153 deep against 9 reviewed when this gauge was added, and nothing
#: surfaced that.
investigation_review_backlog = Gauge(
    "stargate_investigation_review_backlog",
    "Completed investigations awaiting human review",
)

#: Age of the newest *newly written* reclamation record. Deliberately not the
#: newest gap-evaluation timestamp: `_record_gap_detections` refreshes existing
#: episodes' `evaluated_at` every cycle, so a stalled feed keeps looking fresh.
#: Only a new teardown can produce a new record, which is what makes this age
#: the signal that a dead feed cannot fake. The feed stopped on 2026-12-03 and
#: nothing noticed.
lifecycle_outcome_age = Gauge(
    "stargate_lifecycle_outcome_age_seconds",
    "Age of the newest newly written reclamation record (feed liveness)",
)

#: GeoLux delivery outcomes. The failure counter is labelled by the status of
#: the final attempt (HTTP code, "network", or the exception type) so both the
#: drop rate and its cause are visible: 8.4% of deliveries were lost to 429s
#: on 8-9 Dec 2026 and nothing counted them — the loss was measured by
#: grepping logs.
geolux_delivered_total = Counter(
    "stargate_geolux_delivered_total",
    "Events successfully delivered to GeoLux",
)
geolux_delivery_failures = Counter(
    "stargate_geolux_delivery_failures_total",
    "GeoLux deliveries lost after all retries, by final status",
    ["status"],
)
