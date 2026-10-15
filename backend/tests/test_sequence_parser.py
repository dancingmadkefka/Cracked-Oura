"""Regression tests for CSV double-quote unescaping and null-value guards.

The ingest fix in ``backend/src/ingestion`` (commit 1a7743f, mirrored upstream as
db254b2) repaired two silent failures caused by newer Oura exports:

1. Sequence columns (``heart_rate``, ``hrv``, ``sleep_phase_5_min``) are wrapped
   with standard CSV double-quote escaping (``"{""items"":[60]}``), which made
   ``_parse_sequence_to_timestamped_list`` fail JSON parsing and store NULL for
   ``hr_data`` / ``hrv_data``.
2. ``heartrate.csv`` rows without a ``bpm`` value aborted the whole batch insert
   with a NOT NULL constraint error instead of being skipped, and rows without a
   ``source`` column stored NULL in a NOT NULL column.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from backend.src.ingestion.base import IngestionBase
from backend.src.ingestion.key_migration import normalize_keys_if_needed
from backend.src.ingestion.runner import ingest_zip_blocking
from backend.src.models import HeartRate, SleepSession
from backend.tests.helpers.oura_export import zip_directory

# Raw ``heart_rate`` JSON re-encoded with CSV double-quote escaping, first wrapped
# in the outer quotes the export uses and then with those outer quotes stripped
# (which is what ``_clean_dataframe`` leaves behind).
ESCAPED_HEART_RATE_VARIANTS = (
    '"{""interval"":300.0,""items"":[60,62,58],""timestamp"":""2026-05-01T23:00:00""}"',
    '{""interval"":300.0,""items"":[60,62,58],""timestamp"":""2026-05-01T23:00:00""}',
)

HEARTRATE_WITH_BLANK_BPM = (
    "timestamp;bpm;source\n"
    "2026-05-01T10:00:00;60;rest\n"
    "2026-05-01T10:05:00;;rest\n"
    "2026-05-01T10:10:00;64;rest\n"
)

HEARTRATE_WITHOUT_SOURCE = (
    "timestamp;bpm\n" "2026-05-01T10:00:00;60\n" "2026-05-01T10:05:00;62\n"
)

SLEEPMODEL_WITH_ESCAPED_JSON = (
    "id;day;bedtime_start;bedtime_end;type;efficiency;average_heart_rate;average_hrv;"
    "heart_rate;hrv;sleep_phase_5_min\n"
    "sleep-1;2026-05-01;2026-05-01T23:00:00;2026-05-02T07:00:00;long_sleep;88;58;44;"
    '"{""interval"":300.0,""items"":[60,62,58],""timestamp"":""2026-05-01T23:00:00""}";'
    '"{""items"":[42,44],""timestamp"":""2026-05-01T23:00:00""}";4442222\n'
)


@pytest.fixture()
def patch_incremental_config(monkeypatch):
    store = {
        "incremental_ingest_enabled": True,
        "incremental_reprocess_window_days": 3,
    }

    monkeypatch.setattr(
        "backend.src.ingestion.runner.config_manager.get_config",
        lambda: dict(store),
    )
    return store


def _write_export(tmp_path: Path, **files: str) -> Path:
    export_dir = tmp_path / "export"
    export_dir.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (export_dir / name).write_text(content, encoding="utf-8")
    return export_dir


def _ingest(export_dir: Path, tmp_path: Path, db_session):
    zip_path = tmp_path / "export.zip"
    zip_directory(export_dir, zip_path)
    return ingest_zip_blocking(str(zip_path), db=db_session)


def test_escaped_json_sequence_is_unwrapped(db_session):
    """``""key""`` escaping must not hide sequence values behind a JSON decode error."""
    base = IngestionBase(db_session)
    start = datetime(2026, 5, 1, 23, 0, 0)

    for raw in ESCAPED_HEART_RATE_VARIANTS:
        parsed = base._parse_sequence_to_timestamped_list(raw, start, 300)
        assert parsed is not None, raw
        assert [item["value"] for item in parsed] == [60, 62, 58]
        assert parsed[0]["timestamp"] == "2026-05-01T23:00:00"
        assert parsed[2]["timestamp"] == "2026-05-01T23:10:00"


def test_plain_json_sequence_still_parses(db_session):
    """Guard the unescaping change against regressing older, plain JSON exports."""
    base = IngestionBase(db_session)
    parsed = base._parse_sequence_to_timestamped_list(
        '{"interval":300.0,"items":[50,52],"timestamp":"2026-05-01T23:00:00"}',
        datetime(2026, 5, 1, 23, 0, 0),
        300,
    )
    assert [item["value"] for item in parsed] == [50, 52]


def test_escaped_json_fields_persist_to_sleep_session(
    db_session, tmp_path, patch_incremental_config
):
    """End-to-end: hr_data/hrv_data must be stored, not left NULL."""
    normalize_keys_if_needed(db_session)
    export_dir = _write_export(
        tmp_path, **{"sleepmodel.csv": SLEEPMODEL_WITH_ESCAPED_JSON}
    )

    outcome = _ingest(export_dir, tmp_path, db_session)
    assert outcome.error is None

    db_session.expire_all()
    session = db_session.query(SleepSession).one()
    assert [item["value"] for item in session.hr_data] == [60, 62, 58]
    assert [item["value"] for item in session.hrv_data] == [42, 44]
    assert [item["value"] for item in session.sleep_phase_5_min] == [
        4,
        4,
        4,
        2,
        2,
        2,
        2,
    ]


def test_heart_rate_blank_bpm_rows_skipped_without_aborting_batch(
    db_session, tmp_path, patch_incremental_config
):
    """A missing bpm must only drop its own row, not roll back the batch."""
    normalize_keys_if_needed(db_session)
    export_dir = _write_export(tmp_path, **{"heartrate.csv": HEARTRATE_WITH_BLANK_BPM})

    outcome = _ingest(export_dir, tmp_path, db_session)
    assert outcome.error is None

    db_session.expire_all()
    rows = db_session.query(HeartRate).order_by(HeartRate.timestamp).all()
    assert [row.bpm for row in rows] == [60, 64]
    assert {row.source for row in rows} == {"rest"}


def test_heart_rate_missing_source_column_stores_empty_string(
    db_session, tmp_path, patch_incremental_config
):
    """``source`` is NOT NULL, so an absent column must fall back to an empty string."""
    normalize_keys_if_needed(db_session)
    export_dir = _write_export(tmp_path, **{"heartrate.csv": HEARTRATE_WITHOUT_SOURCE})

    outcome = _ingest(export_dir, tmp_path, db_session)
    assert outcome.error is None

    db_session.expire_all()
    rows = db_session.query(HeartRate).order_by(HeartRate.timestamp).all()
    assert [row.bpm for row in rows] == [60, 62]
    assert {row.source for row in rows} == {""}
