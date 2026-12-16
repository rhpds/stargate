"""A read cannot renew a dataset's age.

`_load_latest_babylon_inner()` called `record_source_fetch("babylon")` with no
timestamp, so the freshness stamp was the moment the loader ran. Every load
succeeded, so `_freshness.babylon` reported `fresh, age_seconds: 0` forever — while
the bytes it was describing were a scan written on 2026-08-21, 117 days earlier.
Nothing anywhere compared the data's age to the claim: `get_freshness()` only ever
looked at the stamp it had just written.

This is the same defect as `avg_wasted_minutes = 15` and `_cycle_complete: true`
from not crashing — a label asserting a measurement that was never taken. These
tests pin the corrected contract:

  * the age reported is the artifact's collection time (filename, else mtime), and
    reading the file again does not change it;
  * data that cannot be dated reports `unknown`, never `fresh`;
  * no data at all forgets the source rather than leaving the last good read
    standing;
  * a scan older than the threshold is logged, because the alternative is a page
    that renders old numbers as live ones.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from api import contracts
from api.routers import _shared as shared

#: The real artifact from the 2026-12-16 investigation: served as `fresh`.
STALE_ARTIFACT = "babylon-20260821-134023.json"
STALE_AT = datetime(2026, 8, 21, 13, 40, 23, tzinfo=timezone.utc)


def _payload(**overrides):
    data = {"pools": {"total_pools": 12}, "provisioning": {"total": 2900},
            "_cycle_complete": True}
    data.update(overrides)
    return data


def _write(directory: Path, name: str, mtime: datetime = None, **overrides) -> Path:
    path = directory / name
    path.write_text(json.dumps(_payload(**overrides)))
    if mtime is not None:
        stamp = mtime.timestamp()
        os.utime(path, (stamp, stamp))
    return path


def _age_seconds(source: str = "babylon"):
    return contracts.get_freshness()[source]["age_seconds"]


def _status(source: str = "babylon"):
    return contracts.get_freshness()[source]["status"]


@pytest.fixture(autouse=True)
def _isolated_loader_state(monkeypatch):
    """Fresh process-like state per test: no stale stamps, cold babylon cache."""
    contracts._source_timestamps.clear()
    monkeypatch.setattr(shared, "_babylon_cache", {"data": {}, "ts": 0.0})
    yield
    contracts._source_timestamps.clear()


def _load(tmp_path, monkeypatch):
    monkeypatch.setenv("STARGATE_SCAN_HISTORY_DIR", str(tmp_path))
    return shared._load_latest_babylon_inner()


class TestTheAgeIsTheData:
    def test_a_117_day_old_scan_is_not_fresh(self, tmp_path, monkeypatch):
        """The regression, exactly: this artifact reported age_seconds 0."""
        _write(tmp_path, STALE_ARTIFACT)
        _load(tmp_path, monkeypatch)

        expected = (datetime.now(timezone.utc) - STALE_AT).total_seconds()
        assert _age_seconds() == pytest.approx(expected, abs=120)
        assert _status() == "stale", "a 117-day-old scan was called fresh"

    def test_a_freshly_written_scan_is_fresh(self, tmp_path, monkeypatch):
        """The fix must not turn every scan stale — a live worker is still live."""
        now = datetime.now(timezone.utc)
        _write(tmp_path, f"babylon-{now.strftime('%Y%m%d-%H%M%S')}.json")
        _load(tmp_path, monkeypatch)

        assert _age_seconds() < 60
        assert _status() == "fresh"

    def test_loading_again_does_not_renew_the_age(self, tmp_path, monkeypatch):
        """Two reads of the same bytes describe one collection, not two."""
        _write(tmp_path, STALE_ARTIFACT)
        _load(tmp_path, monkeypatch)
        first_age = _age_seconds()
        first_fetched = contracts.get_freshness()["babylon"]["last_fetched"]

        monkeypatch.setattr(shared, "_babylon_cache", {"data": {}, "ts": 0.0})
        _load(tmp_path, monkeypatch)

        assert _age_seconds() >= first_age, "the second read made the data look younger"
        assert contracts.get_freshness()["babylon"]["last_fetched"] == first_fetched
        assert first_age > 3600

    def test_the_newest_complete_artifact_is_the_one_dated(self, tmp_path, monkeypatch):
        """Age must belong to the artifact actually served, not to the directory."""
        now = datetime.now(timezone.utc)
        _write(tmp_path, STALE_ARTIFACT)
        _write(tmp_path, f"babylon-{now.strftime('%Y%m%d-%H%M%S')}.json",
               provisioning={"total": 4242})

        data = _load(tmp_path, monkeypatch)

        assert data["provisioning"]["total"] == 4242
        assert _age_seconds() < 60


class TestWhichSignalDatedTheArtifact:
    """The basis is reported so a wrong age has an address."""

    def test_the_filename_dates_it_when_it_parses(self, tmp_path):
        path = _write(tmp_path, STALE_ARTIFACT,
                      mtime=datetime.now(timezone.utc))  # copied today
        collected_at, basis = shared._artifact_collected_at(path)

        assert basis == "filename"
        assert collected_at == STALE_AT, "a copy's mtime overrode the collection time"

    def test_a_fresh_mtime_does_not_override_an_old_name(self, tmp_path, monkeypatch):
        """Touching a file must not make its contents newer."""
        _write(tmp_path, STALE_ARTIFACT, mtime=datetime.now(timezone.utc))
        _load(tmp_path, monkeypatch)

        assert _age_seconds() > 24 * 3600

    def test_mtime_dates_a_renamed_file(self, tmp_path):
        written = datetime.now(timezone.utc) - timedelta(hours=2)
        path = _write(tmp_path, "babylon-latest-copy.json", mtime=written)
        collected_at, basis = shared._artifact_collected_at(path)

        assert basis == "mtime"
        assert abs((collected_at - written).total_seconds()) < 2

    def test_an_undatable_artifact_is_unavailable(self, tmp_path):
        collected_at, basis = shared._artifact_collected_at(tmp_path / "babylon-gone.json")

        assert (collected_at, basis) == (None, "unavailable")

    def test_undatable_data_reports_unknown_not_fresh(self, tmp_path, monkeypatch, caplog):
        _write(tmp_path, STALE_ARTIFACT)
        monkeypatch.setattr(shared, "_artifact_collected_at",
                            lambda path: (None, "unavailable"))

        with caplog.at_level("WARNING", logger="stargate"):
            data = _load(tmp_path, monkeypatch)

        assert data, "the loader still serves the data"
        assert _status() == "unknown", "undatable data was presented as fresh"
        assert "unknown age" in caplog.text


class TestNoDataIsNotFreshData:
    def test_an_empty_dir_and_empty_db_forgets_the_source(self, tmp_path, monkeypatch):
        contracts.record_source_fetch("babylon")  # a previous good read
        assert _status() == "fresh"

        monkeypatch.setattr(shared, "get_db", lambda: iter([None]))
        monkeypatch.setattr(shared.repository, "get_latest_scan_snapshot_with_timestamp",
                            lambda db, t, require_complete=True: (None, None))

        assert _load(tmp_path, monkeypatch) == {}
        assert _status() == "unknown", "an empty load left the last good read standing"
        assert _age_seconds() is None


class TestTheDatabasePathDatesItself:
    def test_the_row_reports_its_own_scanned_at(self, tmp_path, monkeypatch):
        scanned_at = datetime.now(timezone.utc) - timedelta(hours=2)

        class _FakeSession:
            def close(self):
                pass

        monkeypatch.setattr(shared, "get_db", lambda: iter([_FakeSession()]))
        monkeypatch.setattr(shared.repository, "get_latest_scan_snapshot_with_timestamp",
                            lambda db, t, require_complete=True: (_payload(), scanned_at))

        data = _load(tmp_path, monkeypatch)

        assert data["provisioning"]["total"] == 2900
        assert _age_seconds() == pytest.approx(7200, abs=120)
        assert _status() == "stale"

    def test_a_naive_scanned_at_is_read_as_utc(self):
        """SQLite hands back naive datetimes; treating them as local shifts the age."""
        observed = datetime.now(timezone.utc).replace(tzinfo=None)
        contracts.record_source_fetch("babylon", observed_at=observed)

        assert _age_seconds() < 5


class TestTheLoaderSaysWhenItIsStale:
    def test_an_old_scan_is_logged(self, tmp_path, monkeypatch, caplog):
        _write(tmp_path, STALE_ARTIFACT)

        with caplog.at_level("WARNING", logger="stargate"):
            _load(tmp_path, monkeypatch)

        assert "Babylon scan is" in caplog.text
        assert "basis=filename" in caplog.text

    def test_a_live_scan_is_not_logged(self, tmp_path, monkeypatch, caplog):
        now = datetime.now(timezone.utc)
        _write(tmp_path, f"babylon-{now.strftime('%Y%m%d-%H%M%S')}.json")

        with caplog.at_level("WARNING", logger="stargate"):
            _load(tmp_path, monkeypatch)

        assert "Babylon scan is" not in caplog.text

    def test_the_threshold_is_configurable(self, tmp_path, monkeypatch, caplog):
        twenty_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=20)
        _write(tmp_path, f"babylon-{twenty_minutes_ago.strftime('%Y%m%d-%H%M%S')}.json")

        with caplog.at_level("WARNING", logger="stargate"):
            _load(tmp_path, monkeypatch)
        assert "Babylon scan is" in caplog.text, "20 min exceeds the 600 s default"

        caplog.clear()
        monkeypatch.setattr(shared, "_babylon_cache", {"data": {}, "ts": 0.0})
        monkeypatch.setenv("STARGATE_BABYLON_SCAN_STALE_SECONDS", "3600")
        with caplog.at_level("WARNING", logger="stargate"):
            _load(tmp_path, monkeypatch)
        assert "Babylon scan is" not in caplog.text

    def test_a_malformed_threshold_falls_back_and_says_so(self, monkeypatch, caplog):
        monkeypatch.setenv("STARGATE_BABYLON_SCAN_STALE_SECONDS", "twenty minutes")

        with caplog.at_level("WARNING", logger="stargate"):
            seconds = shared._babylon_scan_stale_seconds()

        assert seconds == 600.0
        assert "not a number" in caplog.text

    def test_the_default_is_two_worker_cycles(self):
        """The worker writes every 300 s; one slow tick must not page anyone."""
        assert shared.BABYLON_SCAN_STALE_SECONDS_DEFAULT == 2 * 300


class TestRecordSourceFetchContract:
    def test_observed_at_is_what_is_reported(self):
        three_hours_ago = datetime.now(timezone.utc) - timedelta(hours=3)
        contracts.record_source_fetch("babylon", observed_at=three_hours_ago)

        assert _age_seconds() == pytest.approx(10800, abs=30)
        reported = datetime.fromisoformat(contracts.get_freshness()["babylon"]["last_fetched"])
        assert reported == pytest.approx(three_hours_ago, abs=timedelta(microseconds=1))

    def test_the_timestamp_free_call_still_means_now(self):
        """Other loaders pass no timestamp and are genuinely live reads."""
        contracts.record_source_fetch("labagator")

        assert _age_seconds("labagator") < 5
        assert _status("labagator") == "fresh"

    def test_forget_reports_unknown(self):
        contracts.record_source_fetch("babylon")
        contracts.forget_source_fetch("babylon")

        assert contracts.get_freshness()["babylon"] == {
            "age_seconds": None, "last_fetched": None, "status": "unknown"}

    def test_forgetting_an_unknown_source_is_harmless(self):
        contracts.forget_source_fetch("never_fetched")

        assert "never_fetched" not in contracts._source_timestamps


class TestOneSelectionRule:
    """The data getter and the timestamp getter must never disagree about the row."""

    def _snapshots(self, db):
        from db.models import ScanSnapshot
        now = datetime.now(timezone.utc)
        db.add_all([
            ScanSnapshot(scan_type="babylon_scan",
                         data={"provisioning": {"total": 100}, "_cycle_complete": True},
                         scanned_at=now - timedelta(minutes=4)),
            ScanSnapshot(scan_type="babylon_scan",
                         data={"provisioning": {"total": 101}, "_cycle_complete": False},
                         scanned_at=now - timedelta(minutes=1)),
        ])
        db.commit()

    def test_both_getters_pick_the_same_row(self, db):
        from db import repository
        self._snapshots(db)

        data = repository.get_latest_scan_snapshot(db, "babylon_scan", require_complete=True)
        timed_data, scanned_at = repository.get_latest_scan_snapshot_with_timestamp(
            db, "babylon_scan", require_complete=True)

        assert timed_data == data
        assert scanned_at is not None
        assert abs((datetime.now(timezone.utc) - scanned_at.replace(tzinfo=timezone.utc))
                   .total_seconds() - 240) < 120
    def test_the_timestamp_is_the_rows_own(self, db):
        from db import repository
        from db.models import ScanSnapshot
        scanned_at = datetime(2026, 8, 21, 13, 40, 23, tzinfo=timezone.utc)
        db.add(ScanSnapshot(scan_type="babylon_scan",
                            data={"pools": {}, "_cycle_complete": True},
                            scanned_at=scanned_at))
        db.commit()

        _, reported = repository.get_latest_scan_snapshot_with_timestamp(db, "babylon_scan")

        assert reported.replace(tzinfo=timezone.utc) == scanned_at

    def test_an_empty_table_is_none_not_now(self, db):
        from db import repository

        assert repository.get_latest_scan_snapshot_with_timestamp(db, "nothing_here") == (None, None)
