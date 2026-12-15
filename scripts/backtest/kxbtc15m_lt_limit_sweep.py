#!/usr/bin/env python3
"""
BTC Lower-Tail first-touch limit sweep (experiment).

Baseline = current LT model (first yes/no print ≤ L), L from $0.01 .. $0.10.
Over a calendar window of day CSVs, compute per-limit win rates and rolling
7/30/90 trading-day averages (same cycle aggregation idea as the tails UI).

Fair reference for buying at L: ~L as win probability (no vig). Edge ≈ WR − L.

Example:
  PYTHONPATH=$(pwd) .venv/bin/python scripts/backtest/kxbtc15m_lt_limit_sweep.py \\
    --days 90 --out /tmp/btc_lt_limit_sweep
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.core.tail_backtest_cycles import (  # noqa: E402
    _win_loss,
    first_exact_touch,
    load_market_result_cache,
    market_result_for,
    trades_dir,
)

log = logging.getLogger("lt_limit_sweep")

SERIES = "KXBTC15M"
LIMITS = tuple(round(0.01 * i, 2) for i in range(1, 11))  # 0.01 .. 0.10
ROLL_WINDOWS = (7, 30, 90)


@dataclass
class DaySideStats:
    cycles: int = 0
    filled: int = 0
    scored: int = 0
    wins: int = 0

    def add(self, fill_side: Optional[str], win_loss: Optional[bool]) -> None:
        self.cycles += 1
        if fill_side is not None:
            self.filled += 1
        if win_loss is None:
            return
        self.scored += 1
        if win_loss:
            self.wins += 1

    @property
    def wr(self) -> Optional[float]:
        if self.scored <= 0:
            return None
        return self.wins / self.scored


def _load_mr_cache(root: Path) -> dict[str, Any]:
    cache = load_market_result_cache(root / ".cache_market_result_by_ticker.json")
    if cache:
        return cache
    # Fall back to cycle table on configured DB (prod or local).
    try:
        from backend.core.config.database import get_system_postgresql_connection

        conn = get_system_postgresql_connection()
        if conn is None:
            return {}
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ticker, market_result
                    FROM historical_data.kxbtc15m_tail_backtest_cycles
                    WHERE market_result IN ('yes', 'no')
                    """
                )
                out: dict[str, Any] = {}
                for ticker, mr in cur.fetchall():
                    out[str(ticker)] = {"mr": str(mr)}
                log.info("loaded market_result from DB rows=%s", len(out))
                return out
        finally:
            conn.close()
    except Exception as e:
        log.warning("DB market_result load failed: %s", e)
        return {}


def _iter_day_tickers(day_csv: Path):
    """Yield (ticker, rows) for each contiguous ticker block."""
    cur_t: Optional[str] = None
    cur_rows: list[dict] = []
    with day_csv.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            t = (row.get("ticker") or "").strip()
            if not t:
                continue
            if cur_t is None:
                cur_t = t
            if t != cur_t:
                yield cur_t, cur_rows
                cur_t = t
                cur_rows = [row]
            else:
                cur_rows.append(row)
        if cur_t is not None:
            yield cur_t, cur_rows


def score_day_limits(
    day_csv: Path,
    cache: dict[str, Any],
    limits: tuple[float, ...],
) -> dict[float, DaySideStats]:
    stats = {L: DaySideStats() for L in limits}
    for ticker, rows in _iter_day_tickers(day_csv):
        mr = market_result_for(cache, ticker)
        for L in limits:
            fill = first_exact_touch(rows, L)
            stats[L].add(fill.side if fill else None, _win_loss(fill, mr))
    return stats


def rolling_wr(
    daily: dict[date, dict[float, DaySideStats]],
    as_of: date,
    window: int,
    limit: float,
) -> Optional[tuple[float, int, int]]:
    """Return (wr, wins, scored) over last ``window`` calendar days with data."""
    days = sorted(d for d in daily if d <= as_of)
    if not days:
        return None
    use = days[-window:] if len(days) >= window else days
    wins = scored = 0
    for d in use:
        s = daily[d].get(limit)
        if s is None:
            continue
        wins += s.wins
        scored += s.scored
    if scored <= 0:
        return None
    return wins / scored, wins, scored


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=90, help="Lookback calendar days ending today ET")
    ap.add_argument("--end", default="", help="End date YYYY-MM-DD (default: today)")
    ap.add_argument(
        "--out",
        default="/tmp/btc_lt_limit_sweep",
        help="Output directory prefix (writes .json + .csv)",
    )
    ap.add_argument("--root", default="", help="Override public-trades root")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [lt_limit_sweep] %(message)s",
    )

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = end - timedelta(days=max(1, args.days) - 1)
    root = Path(args.root) if args.root else trades_dir()
    cache = _load_mr_cache(root)
    if not cache:
        log.error("no market_result cache; cannot score W/L")
        return 1

    daily: dict[date, dict[float, DaySideStats]] = {}
    missing: list[str] = []
    d = start
    while d <= end:
        day_csv = root / f"{SERIES}_public_trades_{d.isoformat()}_et.csv"
        if not day_csv.is_file() or day_csv.stat().st_size < 200:
            missing.append(d.isoformat())
            d += timedelta(days=1)
            continue
        log.info("scoring %s", d)
        daily[d] = score_day_limits(day_csv, cache, LIMITS)
        d += timedelta(days=1)

    # Full-window totals per limit
    totals: dict[str, Any] = {}
    for L in LIMITS:
        agg = DaySideStats()
        for day_stats in daily.values():
            s = day_stats[L]
            agg.cycles += s.cycles
            agg.filled += s.filled
            agg.scored += s.scored
            agg.wins += s.wins
        fair = L
        wr = agg.wr
        totals[f"{L:.2f}"] = {
            "limit": L,
            "fair": fair,
            "cycles": agg.cycles,
            "filled": agg.filled,
            "scored": agg.scored,
            "wins": agg.wins,
            "wr": wr,
            "wr_pct": None if wr is None else wr * 100.0,
            "edge": None if wr is None else wr - fair,
            "edge_pct_pts": None if wr is None else (wr - fair) * 100.0,
            "score_like_ui": None
            if wr is None
            else int(round((wr * 100.0 - fair * 100.0) * 100.0)),
        }

    # Latest rolling 7/30/90 per limit (as_of = last scored day)
    as_of = max(daily) if daily else end
    rolling: dict[str, Any] = {"as_of": as_of.isoformat(), "windows": {}}
    for w in ROLL_WINDOWS:
        rolling["windows"][str(w)] = {}
        for L in LIMITS:
            cell = rolling_wr(daily, as_of, w, L)
            fair = L
            if cell is None:
                rolling["windows"][str(w)][f"{L:.2f}"] = None
            else:
                wr, wins, scored = cell
                rolling["windows"][str(w)][f"{L:.2f}"] = {
                    "wr": wr,
                    "wr_pct": wr * 100.0,
                    "wins": wins,
                    "scored": scored,
                    "fair": fair,
                    "edge": wr - fair,
                    "edge_pct_pts": (wr - fair) * 100.0,
                    "score_like_ui": int(round((wr * 100.0 - fair * 100.0) * 100.0)),
                }

    # Time series of 30d rolling edge for each limit (for trend)
    series_30: dict[str, list[dict[str, Any]]] = {f"{L:.2f}": [] for L in LIMITS}
    for day in sorted(daily):
        for L in LIMITS:
            cell = rolling_wr(daily, day, 30, L)
            if cell is None:
                continue
            wr, wins, scored = cell
            series_30[f"{L:.2f}"].append(
                {
                    "as_of": day.isoformat(),
                    "wr_pct": wr * 100.0,
                    "edge_pct_pts": (wr - L) * 100.0,
                    "wins": wins,
                    "scored": scored,
                }
            )

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "series": SERIES,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days_scored": len(daily),
        "days_missing": missing,
        "limits": [float(L) for L in LIMITS],
        "totals": totals,
        "rolling_latest": rolling,
        "rolling_30d_series": series_30,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    json_path = out_dir / "summary.json"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Compact CSV: one row per limit
    csv_path = out_dir / "by_limit.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "limit",
                "fair",
                "wr_pct",
                "edge_pct_pts",
                "score_like_ui",
                "wins",
                "scored",
                "filled",
                "cycles",
                "roll7_wr_pct",
                "roll7_edge",
                "roll30_wr_pct",
                "roll30_edge",
                "roll90_wr_pct",
                "roll90_edge",
            ]
        )
        for L in LIMITS:
            key = f"{L:.2f}"
            t = totals[key]
            r7 = rolling["windows"]["7"].get(key) or {}
            r30 = rolling["windows"]["30"].get(key) or {}
            r90 = rolling["windows"]["90"].get(key) or {}

            def _pct(cell, field):
                v = cell.get(field) if cell else None
                return "" if v is None else f"{v:.4f}"

            w.writerow(
                [
                    key,
                    f"{L:.2f}",
                    "" if t["wr_pct"] is None else f"{t['wr_pct']:.4f}",
                    "" if t["edge_pct_pts"] is None else f"{t['edge_pct_pts']:.4f}",
                    t["score_like_ui"] if t["score_like_ui"] is not None else "",
                    t["wins"],
                    t["scored"],
                    t["filled"],
                    t["cycles"],
                    _pct(r7, "wr_pct"),
                    _pct(r7, "edge_pct_pts"),
                    _pct(r30, "wr_pct"),
                    _pct(r30, "edge_pct_pts"),
                    _pct(r90, "wr_pct"),
                    _pct(r90, "edge_pct_pts"),
                ]
            )

    log.info("wrote %s and %s scored_days=%s missing=%s", json_path, csv_path, len(daily), len(missing))

    # Console summary
    print(f"\nBTC LT limit sweep  {start} → {end}  scored_days={len(daily)} missing={len(missing)}")
    print(f"{'L':>5} {'fair%':>7} {'WR%':>8} {'edge_pp':>8} {'score':>6} {'W/S':>12} | 7d_edge 30d_edge 90d_edge")
    for L in LIMITS:
        key = f"{L:.2f}"
        t = totals[key]
        r7 = rolling["windows"]["7"].get(key)
        r30 = rolling["windows"]["30"].get(key)
        r90 = rolling["windows"]["90"].get(key)

        def _e(cell):
            if not cell:
                return "   —  "
            return f"{cell['edge_pct_pts']:+6.2f}"

        wr = "   —  " if t["wr_pct"] is None else f"{t['wr_pct']:7.3f}"
        edge = "   —  " if t["edge_pct_pts"] is None else f"{t['edge_pct_pts']:+7.3f}"
        sc = "  —  " if t["score_like_ui"] is None else f"{t['score_like_ui']:+5d}"
        print(
            f"{L:5.2f} {L*100:6.1f}% {wr} {edge} {sc} "
            f"{t['wins']:5d}/{t['scored']:<5d} | {_e(r7)}  {_e(r30)}  {_e(r90)}"
        )
    print(f"\nas_of rolling = {as_of}  out={out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
