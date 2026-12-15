"""Unit tests for deployed-monitor-shaped Tail cycle replay."""

from __future__ import annotations

import csv
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from backend.util.cycle_replay.tail_monitor_replay import (
    monitor_settings_from_row,
    replay_lower_tail_package,
    replay_upper_tail_package,
    summarize_tail_results,
)


def _write_pkg(path: Path, *, mr: str = "yes") -> Path:
    open_utc = "2026-11-05T15:00:00+00:00"
    close_utc = "2026-11-05T15:15:00+00:00"
    meta = {
        "market_ticker": "KXBTC15M-TEST",
        "cycle_open_utc": open_utc,
        "cycle_close_utc": close_utc,
        "schema_version": 4,
    }
    market_meta = {"market_result": mr, "floor_strike": "100000"}
    # Opening mid book, then a later second with YES bid at 0.99.
    snap_buf = io.StringIO()
    sw = csv.DictWriter(snap_buf, fieldnames=["received_at", "seq", "yes", "no"])
    sw.writeheader()
    sw.writerow(
        {
            "received_at": open_utc,
            "seq": "1",
            "yes": json.dumps({"0.450000": "10"}),
            "no": json.dumps({"0.450000": "10"}),
        }
    )
    deltas_buf = io.StringIO()
    dw = csv.DictWriter(
        deltas_buf,
        fieldnames=["received_at", "snapshot_seq", "side", "price", "delta"],
    )
    dw.writeheader()
    # Build YES bid 0.99 (and clear mid) at T+60s.
    dw.writerow(
        {
            "received_at": "2026-11-05T15:01:00+00:00",
            "snapshot_seq": "1",
            "side": "yes",
            "price": "0.99",
            "delta": "5",
        }
    )
    trades_buf = io.StringIO()
    tw = csv.DictWriter(
        trades_buf,
        fieldnames=[
            "trade_id",
            "created_time",
            "yes_price_dollars",
            "no_price_dollars",
            "count_fp",
        ],
    )
    tw.writeheader()
    # Opening depth at 0.01 YES=3 ahead; print 5@0.01 YES after open → fill 1 behind.
    tw.writerow(
        {
            "trade_id": "t1",
            "created_time": "2026-11-05T15:00:05+00:00",
            "yes_price_dollars": "0.0100",
            "no_price_dollars": "0.9900",
            "count_fp": "5.00",
        }
    )

    with tarfile.open(path, "w:xz") as tar:

        def _add(name: str, text: str) -> None:
            data = text.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

        _add("meta.json", json.dumps(meta))
        _add("market_meta.json", json.dumps(market_meta))
        _add("snapshot.csv", snap_buf.getvalue())
        _add("deltas.csv", deltas_buf.getvalue())
        # Opening LT depth at 0.01 on YES only (in a second snapshot-style row via
        # replacing first snap yes map — include 0.01 in opening snap for LT).
        _add("public_trades.csv", trades_buf.getvalue())
        _add("strike_table.csv", "timestamp\n")
        _add("price_ring.csv", "timestamp\n")
        _add("metrics_ring.csv", "timestamp\n")
        _add("volume_path.csv", "timestamp\n")
        _add("quality.json", json.dumps({"status": "OK"}))
    return path


def _write_lt_pkg(path: Path) -> Path:
    open_utc = "2026-11-05T15:00:00+00:00"
    close_utc = "2026-11-05T15:15:00+00:00"
    meta = {
        "market_ticker": "KXBTC15M-LTTEST",
        "cycle_open_utc": open_utc,
        "cycle_close_utc": close_utc,
        "schema_version": 4,
    }
    market_meta = {"market_result": "yes", "floor_strike": "100000"}
    snap_buf = io.StringIO()
    sw = csv.DictWriter(snap_buf, fieldnames=["received_at", "seq", "yes", "no"])
    sw.writeheader()
    sw.writerow(
        {
            "received_at": open_utc,
            "seq": "1",
            "yes": json.dumps({"0.010000": "3"}),
            "no": json.dumps({"0.010000": "0"}),
        }
    )
    trades_buf = io.StringIO()
    tw = csv.DictWriter(
        trades_buf,
        fieldnames=[
            "trade_id",
            "created_time",
            "yes_price_dollars",
            "no_price_dollars",
            "count_fp",
        ],
    )
    tw.writeheader()
    tw.writerow(
        {
            "trade_id": "t1",
            "created_time": "2026-11-05T15:00:05+00:00",
            "yes_price_dollars": "0.0100",
            "no_price_dollars": "0.9900",
            "count_fp": "5.00",
        }
    )
    with tarfile.open(path, "w:xz") as tar:

        def _add(name: str, text: str) -> None:
            data = text.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

        _add("meta.json", json.dumps(meta))
        _add("market_meta.json", json.dumps(market_meta))
        _add("snapshot.csv", snap_buf.getvalue())
        _add("deltas.csv", "received_at,snapshot_seq,side,price,delta\n")
        _add("public_trades.csv", trades_buf.getvalue())
        _add("strike_table.csv", "timestamp\n")
        _add("price_ring.csv", "timestamp\n")
        _add("metrics_ring.csv", "timestamp\n")
        _add("volume_path.csv", "timestamp\n")
        _add("quality.json", json.dumps({"status": "OK"}))
    return path


def test_monitor_settings_from_row_ut():
    s = monitor_settings_from_row(
        {
            "id": 10073,
            "symbol": "BTC",
            "strategy": "Upper Tail",
            "min_time": 0,
            "max_time": 900,
            "min_ask": 0.99,
            "max_ask": 0.99,
            "total_position": 1,
        }
    )
    assert s["limit_px"] == 0.99
    assert s["trigger_mode"] == "orderbook"


def test_upper_tail_fires_on_rail(tmp_path: Path):
    pkg = _write_pkg(tmp_path / "ut.tar.xz", mr="yes")
    r = replay_upper_tail_package(
        pkg,
        {
            "strategy": "Upper Tail",
            "symbol": "BTC",
            "min_time": 0,
            "max_time": 900,
            "min_ask": 0.99,
            "max_ask": 0.99,
            "total_position": 1,
            "trigger_mode": "orderbook",
        },
    )
    assert r.participated
    assert r.side == "Y"
    assert r.win_loss == "W"
    assert r.buy_price == 0.99
    assert r.detail.get("path") == "book"
    # Entry should be at/after the delta second that put 0.99 on the book.
    assert r.entry_ts is not None
    assert "15:01:00" in r.entry_ts or datetime.fromisoformat(
        r.entry_ts.replace("Z", "+00:00")
    ) >= datetime(2026, 11, 5, 15, 1, 0, tzinfo=timezone.utc)


def test_lower_tail_tape_first_default(tmp_path: Path):
    pkg = _write_lt_pkg(tmp_path / "lt.tar.xz")
    r = replay_lower_tail_package(
        pkg,
        {
            "strategy": "Lower Tail",
            "symbol": "BTC",
            "min_time": 0,
            "max_time": 900,
            "min_ask": 0.01,
            "max_ask": 0.01,
            "total_position": 1,
        },
    )
    assert r.participated
    assert r.side == "Y"
    assert r.fill_qty == 1.0
    assert r.win_loss == "W"
    assert r.detail["path"] == "tape_first"


def test_lower_tail_maker_queue(tmp_path: Path):
    pkg = _write_lt_pkg(tmp_path / "lt.tar.xz")
    r = replay_lower_tail_package(
        pkg,
        {
            "strategy": "Lower Tail",
            "symbol": "BTC",
            "min_time": 0,
            "max_time": 900,
            "min_ask": 0.01,
            "max_ask": 0.01,
            "total_position": 1,
            "fill_model": "maker_queue",
        },
    )
    assert r.participated
    assert r.side == "Y"
    assert r.fill_qty == 1.0
    assert r.win_loss == "W"
    assert r.detail["ahead_yes"] == 3.0
    assert r.detail["path"] == "maker_queue"


def test_summarize():
    pkg_settings = {
        "strategy": "Upper Tail",
        "symbol": "BTC",
        "limit_px": 0.99,
        "min_time": 0,
        "max_time": 900,
        "total_position": 1,
        "trigger_mode": "orderbook",
    }
    # Empty synthetic: use summarize on hand-built results via skip
    from backend.util.cycle_replay.tail_monitor_replay import TailCycleResult

    rows = [
        TailCycleResult(
            package_path="a",
            market_ticker="a",
            strategy="Upper Tail",
            settings=pkg_settings,
            participated=True,
            win_loss="W",
            pnl=0.01,
        ),
        TailCycleResult(
            package_path="b",
            market_ticker="b",
            strategy="Upper Tail",
            settings=pkg_settings,
            participated=False,
            skip_reason="no_rail_in_window",
        ),
    ]
    s = summarize_tail_results(rows)
    assert s["cycles"] == 2
    assert s["participated"] == 1
    assert s["participation_pct"] == 50.0
    assert s["wins"] == 1
