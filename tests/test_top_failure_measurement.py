"""The measurement script decides what a number means, so its filters are tested.

Two failure modes are worth guarding, both silent:

  * A cluster filter bound as a parameter instead of spliced into the text.
    psycopg2 renders it as a quoted string, the predicate stops matching, and
    the header reports zeros while the ranking below it is computed from the
    same rows. Nothing raises. This is how the summary line came to read
    "0 failing evaluations" above a class with 1,511 labs.
  * An exclusion filter that also drops rows where `cluster_name IS NULL`.
    Unmapped rows are data we have not attributed yet, not data we asked to
    exclude, and quietly deleting them flatters every ranking.

No database is touched here; these are assertions about SQL text.
"""

from __future__ import annotations

import pytest

from scripts import top_failure_measurement as tfm


class TestClusterFilter:
    def test_no_filter_is_empty_text(self):
        assert tfm._cluster_filter(None, None) == ""

    def test_empty_lists_are_the_same_as_no_filter(self):
        assert tfm._cluster_filter([], []) == ""

    def test_include_uses_any_over_an_array(self):
        sql = tfm._cluster_filter(["ocpv03", "ocpv04"], None)
        assert "cluster_name = ANY(%(clusters)s)" in sql

    def test_exclude_uses_all_and_keeps_unmapped_rows(self):
        sql = tfm._cluster_filter(None, ["ocpv01"])
        assert "cluster_name <> ALL(%(exclude_clusters)s)" in sql
        assert "cluster_name IS NULL" in sql, (
            "rows with no cluster attribution must survive an exclusion filter"
        )

    def test_include_and_exclude_compose(self):
        sql = tfm._cluster_filter(["ocpv03"], ["ocpv01"])
        assert "= ANY(%(clusters)s)" in sql
        assert "<> ALL(%(exclude_clusters)s)" in sql


class TestContextSql:
    """The header must be filtered by the same predicate as the ranking."""

    def test_filter_is_spliced_into_the_text(self):
        sql = tfm._context_sql("AND cluster_name = ANY(%(clusters)s)")
        assert "AND cluster_name = ANY(%(clusters)s)" in sql

    def test_filter_is_not_left_as_a_placeholder(self):
        sql = tfm._context_sql("AND cluster_name = ANY(%(clusters)s)")
        assert "%(cluster_filter)s" not in sql, (
            "a bound filter renders as a quoted string literal and the WHERE "
            "clause silently stops being a predicate"
        )

    def test_the_ranking_and_the_header_build_the_same_predicate(self):
        # Both are fed the one filter string gather() computes, so a scope
        # change cannot reach one and miss the other.
        flt = tfm._cluster_filter(None, ["ocpv01", "ocpv02"])
        assert flt in tfm._context_sql(flt)
        assert flt in tfm._top_sql(flt)
        assert flt in tfm._chronic_sql(flt)
        assert flt in tfm._trend_sql(flt)


class TestGatherContract:
    """gather() is the seam between the CLI and the SQL; keep its shape stable."""

    def test_exclusion_reaches_every_query(self, monkeypatch):
        seen: list[str] = []

        def fake_rows(cur, sql, **params):
            seen.append(sql)
            if sql.strip() == "SELECT 1":
                return [] if "classes" in params else [{"unreviewed": 0}]
            if "count(*) " in sql and "GROUP BY" not in sql:
                return [{"failing_evaluations": 1, "labs_failing": 1,
                         "clusters": 1, "classes_seen": 1}]
            if "failure_class," in sql and "GROUP BY failure_class" in sql and "LIMIT" in sql:
                return [{"failure_class": "pods_not_ready", "occurrences": 1,
                         "labs": 1, "clusters": 1,
                         "first_seen": None, "last_seen": None}]
            return []

        monkeypatch.setattr(tfm, "_rows", fake_rows)
        monkeypatch.setattr(tfm, "RESOLUTION_SQL", "SELECT 1")
        monkeypatch.setattr(tfm, "INVESTIGATION_SQL", "SELECT 1")
        monkeypatch.setattr(tfm, "VERDICT_MIX_SQL", "SELECT 1")
        monkeypatch.setattr(tfm, "BACKLOG_SQL", "SELECT 1")

        data = tfm.gather(object(), days=7, top=1, clusters=None,
                          threshold=3, exclude_clusters=["ocpv01"])

        assert data["exclude_clusters"] == ["ocpv01"]
        filtered = [s for s in seen if "exclude_clusters" in s]
        assert len(filtered) >= 4, "every evaluations query must carry the exclusion"
        assert all("<> ALL(%(exclude_clusters)s)" in s for s in filtered)
