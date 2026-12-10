"""The arithmetic and quoting behind the absent-evidence measurement.

`scripts/measure_absent_evidence.py` produces the number that authorises a
production behaviour change (~1,900 failures/day moving from FAIL to
INDETERMINATE), so the parts of it that can be checked without a database are
checked here: the truthiness mirror of the evaluator, the normal-approximation
interval, and the SQL literal quoting that stands between a run id and the
statement sent to a 59 GB table.

The analysis loop itself needs production data and is deliberately not faked.
"""

import importlib.util
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT_DIR / "scripts" / "measure_absent_evidence.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("measure_absent_evidence", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def measure():
    return _load_script()


class TestTruthy:
    """`_truthy` must agree with `engine.rubric_evaluator._is_truthy`."""

    @pytest.mark.parametrize("value", [None, False, 0, 0.0, -1, "", "false", "no", "pending"])
    def test_falsy(self, measure, value):
        assert measure._truthy(value) is False

    @pytest.mark.parametrize("value", [True, 1, 0.5, "true", "TRUE", "yes", "1", "pass", "ok", "ready"])
    def test_truthy(self, measure, value):
        assert measure._truthy(value) is True

    def test_matches_the_evaluator(self, measure):
        """The local copy exists to keep the arithmetic testable if the
        evaluator moves; it must not drift from it meanwhile."""
        from engine.rubric_evaluator import _is_truthy

        values = [None, False, True, 0, 1, -1, 0.5, "", "false", "true", "ready", [], {}, [0]]
        for value in values:
            assert measure._truthy(value) == _is_truthy(value), value


class TestNormalInterval:
    def test_reproduces_the_reported_interval(self, measure):
        """96/399 = 24.1% (19.9%–28.3%) is the headline number."""
        lo, hi = measure._normal_interval(96 / 399, 399)
        assert lo == pytest.approx(0.1986, abs=1e-4)
        assert hi == pytest.approx(0.2826, abs=1e-4)

    def test_reproduces_the_uniform_sample_interval(self, measure):
        """3/11 = 27.3% (1%–54% rounded) is the corroborating small sample."""
        lo, hi = measure._normal_interval(3 / 11, 11)
        assert lo == pytest.approx(0.00954, abs=1e-4)
        assert hi == pytest.approx(0.53592, abs=1e-4)

    def test_zero_and_one_are_pinned_to_the_boundary(self, measure):
        assert measure._normal_interval(0.0, 100) == (0.0, 0.0)
        assert measure._normal_interval(1.0, 100) == (1.0, 1.0)

    def test_no_sample_means_no_claim(self, measure):
        assert measure._normal_interval(0.5, 0) == (0.0, 1.0)

    def test_is_symmetric_and_clipped(self, measure):
        lo, hi = measure._normal_interval(0.5, 400)
        assert (0.5 - lo) == pytest.approx(hi - 0.5)
        for p in (0.005, 0.995, 0.02, 0.98):
            lo, hi = measure._normal_interval(p, 10)
            assert 0.0 <= lo <= p <= hi <= 1.0


class TestSqlLiteral:
    def test_doubles_single_quotes(self, measure):
        assert measure._sql_literal("O'Brien") == "O''Brien"
        assert measure._sql_literal("a'b'c") == "a''b''c"

    def test_leaves_ordinary_values_alone(self, measure):
        for value in ("run-123", "stage_1", "", "a b"):
            assert measure._sql_literal(value) == value

    def test_evidence_sql_contains_only_escaped_literals(self, measure):
        pairs = [("run-O'Brien", "stage-1"), ("run-2", "stage-'x'")]
        sql = measure.evidence_sql(pairs)
        assert "run-O''Brien" in sql
        assert "stage-''x''" in sql
        # Every quote in the generated VALUES block is part of a doubled pair.
        assert "O'Brien" not in sql
        assert "'stage-'x''" not in sql

    def test_evidence_sql_is_a_select_on_run_id(self, measure):
        sql = measure.evidence_sql([("r", "s")])
        assert sql.strip().lower().startswith("select")
        assert "on e.run_id = s.run_id" in sql
        assert "order by e.run_id, e.stage_id, e.timestamp, e.id" in sql


class TestSqlIsReadOnly:
    """No statement the script can emit may write to production."""

    def test_only_selects_are_generated(self, measure):
        statements = [
            measure.sample_sql(400, 24),
            measure.sample_sql(400, 24, only_failures=True),
            measure.census_sql(24),
            measure.evidence_sql([("r", "s")]),
        ]
        for sql in statements:
            assert sql.strip().lower().startswith("select")
            for verb in ("insert", "update", "delete", "create", "drop", "alter", "truncate"):
                assert verb not in sql.lower(), (verb, sql)
