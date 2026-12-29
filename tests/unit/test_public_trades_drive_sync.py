"""Unit tests for public-trades Drive sync helpers (no network)."""

from __future__ import annotations

import tarfile
from datetime import date, datetime
from zoneinfo import ZoneInfo

import backend.core.public_trades_drive_sync as sync

EST = ZoneInfo("America/New_York")


def test_day_archive_path_layout(tmp_path, monkeypatch):
    monkeypatch.setenv("CYCLE_PACKAGE_ROOT", str(tmp_path))
    p = sync.day_archive_path("KXBTC15M", date(2026, 9, 3))
    assert p.name == "KXBTC15M_public_trades_2026-09-03_et.tar.xz"
    assert p.parent.name == "2026_09_SEP"
    assert p.parent.parent.name == "2026"
    assert p.parent.parent.parent.name == "KXBTC15M"


def test_days_touched_by_hours_back_same_day():
    now = datetime(2026, 11, 19, 15, 30, tzinfo=EST)
    days = sync.days_touched_by_hours_back(2.0, now=now)
    assert days == [date(2026, 11, 19)]


def test_days_touched_by_hours_back_crosses_midnight():
    now = datetime(2026, 11, 19, 0, 45, tzinfo=EST)
    days = sync.days_touched_by_hours_back(2.0, now=now)
    assert days == [date(2026, 11, 18), date(2026, 11, 19)]


def test_archive_mode_default_off(monkeypatch):
    monkeypatch.delenv("PUBLIC_TRADES_DRIVE_SYNC_ARCHIVE", raising=False)
    assert sync.archive_mode_enabled() is False
    monkeypatch.setenv("PUBLIC_TRADES_DRIVE_SYNC_ARCHIVE", "1")
    assert sync.archive_mode_enabled() is True


def _setup(tmp_path, monkeypatch):
    trades = tmp_path / "trades"
    pkg = tmp_path / "pkg"
    trades.mkdir()
    pkg.mkdir()
    monkeypatch.setattr(sync, "TRADES_DIR", trades)
    monkeypatch.setenv("CYCLE_PACKAGE_ROOT", str(pkg))
    monkeypatch.setattr(sync, "gdrive_upload_enabled", lambda: True)
    return trades, pkg


def _csv(trades, d):
    p = trades / f"KXBTC15M_public_trades_{d.isoformat()}_et.csv"
    p.write_text("trade_id\nx\n")
    return p


def test_days_due_for_move_keeps_recent(tmp_path, monkeypatch):
    trades, _ = _setup(tmp_path, monkeypatch)
    for n in (1, 2, 3):
        _csv(trades, date(2026, 9, n))
    (trades / "empty.csv").write_text("")
    due = sync.days_due_for_move(["KXBTC15M"], keep_days=2, today=date(2026, 9, 3))
    assert due == [("KXBTC15M", date(2026, 9, 1))]


def test_package_day_writes_archive(tmp_path, monkeypatch):
    trades, _ = _setup(tmp_path, monkeypatch)
    d = date(2026, 9, 1)
    csv_path = _csv(trades, d)
    out = sync.package_day("KXBTC15M", d)
    with tarfile.open(out, "r:xz") as tar:
        assert tar.extractfile(csv_path.name).read() == csv_path.read_bytes()


def test_move_day_removes_local_after_upload(tmp_path, monkeypatch):
    trades, pkg = _setup(tmp_path, monkeypatch)
    d = date(2026, 9, 1)
    csv_path = _csv(trades, d)
    cache = trades / ".cache_KXBTC15M_2026-09-01"
    cache.mkdir()

    def fake_upload(paths, **kw):
        assert kw["preserve_existing"] is True
        for p in paths:
            p.unlink()
        return True

    monkeypatch.setattr(sync, "upload_cycle_packages", fake_upload)
    assert sync.move_day_to_drive("KXBTC15M", d) is True
    assert not csv_path.exists()
    assert not cache.exists()
    assert not list(pkg.rglob("*.tar.xz*"))


def test_move_day_keeps_csv_when_upload_fails(tmp_path, monkeypatch):
    trades, pkg = _setup(tmp_path, monkeypatch)
    d = date(2026, 9, 1)
    csv_path = _csv(trades, d)
    monkeypatch.setattr(sync, "upload_cycle_packages", lambda paths, **kw: False)
    assert sync.move_day_to_drive("KXBTC15M", d) is False
    assert csv_path.exists()
    assert not list(pkg.rglob("*.tar.xz*"))


def test_incremental_wake_moves_closed_days(tmp_path, monkeypatch):
    trades, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("PUBLIC_TRADES_DRIVE_SYNC_ARCHIVE", raising=False)
    monkeypatch.delenv("PUBLIC_TRADES_KEEP_LOCAL_DAYS", raising=False)
    monkeypatch.setattr(sync, "et_today", lambda: date(2026, 9, 3))
    monkeypatch.setattr(sync, "run_hourly_incremental", lambda *a, **k: ([], 1))
    old = _csv(trades, date(2026, 9, 1))
    recent = _csv(trades, date(2026, 9, 2))

    def fake_upload(paths, **kw):
        for p in paths:
            p.unlink()
        return True

    monkeypatch.setattr(sync, "upload_cycle_packages", fake_upload)
    assert sync.run_once(series=["KXBTC15M"], skip_score=True) == 0
    assert not old.exists()
    assert recent.exists()
