"""7/30/90 trading-day LT/UT rolling win rates from cycle tables.

Refreshed by the hourly public_trades_drive_sync wake after cycle upserts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from backend.core.tail_backtest_cycles import (
    SERIES_TO_TABLE,
    expected_tickers_for_day,
    table_for_series,
)

log = logging.getLogger("tail_backtest_rolling_rates")

EST = ZoneInfo("America/New_York")
ROLLING_WINDOWS: tuple[int, ...] = (7, 30, 90)


@dataclass(frozen=True)
class TailWindowStats:
    cycles: int
    filled: int
    scored: int
    wins: int

    @property
    def win_rate(self) -> Optional[float]:
        if self.scored <= 0:
            return None
        return self.wins / self.scored

    @property
    def participation(self) -> Optional[float]:
        if self.cycles <= 0:
            return None
        return self.filled / self.cycles


@dataclass(frozen=True)
class RollingRateRow:
    series: str
    as_of_trading_day: date
    window_trading_days: int
    lt: TailWindowStats
    ut: TailWindowStats
    trading_days_in_window: int
    trading_days_with_rows: int


def is_trading_day(series: str, day: date) -> bool:
    """Crypto: every calendar day. Commodities: any expected session cycle that day."""
    return bool(expected_tickers_for_day(series, day))


def trading_days_ending(
    series: str,
    as_of: date,
    n: int,
    *,
    eligible_days: Optional[set[date]] = None,
) -> list[date]:
    """Last ``n`` trading days ending at ``as_of`` (inclusive), chronological.

    When ``eligible_days`` is provided (preferred for live/backfill), only those
    dates count — matching the chart rule of real tape days (≥100 public trades),
    not thin session calendar days.
    """
    if n <= 0:
        return []
    out: list[date] = []
    d = as_of
    # Commodities need extra calendar span for weekend dark hours / sparse skips.
    guard_limit = max(n * 5, n + 40)
    guard = 0
    while len(out) < n and guard < guard_limit:
        if eligible_days is not None:
            ok = d in eligible_days
        else:
            ok = is_trading_day(series, d)
        if ok:
            out.append(d)
        d -= timedelta(days=1)
        guard += 1
    out.reverse()
    return out


def _empty_stats() -> TailWindowStats:
    return TailWindowStats(cycles=0, filled=0, scored=0, wins=0)


def _aggregate_side(
    rows: Sequence[tuple[Optional[str], Optional[bool]]],
) -> TailWindowStats:
    """rows: (fill_side, win_loss) per cycle."""
    cycles = len(rows)
    filled = scored = wins = 0
    for fill_side, win_loss in rows:
        if fill_side is not None:
            filled += 1
        if win_loss is None:
            continue
        scored += 1
        if win_loss:
            wins += 1
    return TailWindowStats(cycles=cycles, filled=filled, scored=scored, wins=wins)


def compute_rolling_rate(
    conn,
    series: str,
    as_of: date,
    window_trading_days: int,
) -> RollingRateRow:
    series_u = series.strip().upper()
    table = table_for_series(series_u)
    days = trading_days_ending(series_u, as_of, window_trading_days)
    if not days:
        empty = _empty_stats()
        return RollingRateRow(
            series=series_u,
            as_of_trading_day=as_of,
            window_trading_days=window_trading_days,
            lt=empty,
            ut=empty,
            trading_days_in_window=0,
            trading_days_with_rows=0,
        )

    sql = f"""
        SELECT trading_day, lt_side, lt_win_loss, ut_side, ut_win_loss
        FROM historical_data.{table}
        WHERE trading_day = ANY(%s)
    """
    with conn.cursor() as cur:
        cur.execute(sql, (days,))
        fetched = cur.fetchall()

    days_with_rows = {r[0] for r in fetched if r[0] is not None}
    lt_pairs = [(r[1], r[2]) for r in fetched]
    ut_pairs = [(r[3], r[4]) for r in fetched]
    return RollingRateRow(
        series=series_u,
        as_of_trading_day=as_of,
        window_trading_days=window_trading_days,
        lt=_aggregate_side(lt_pairs),
        ut=_aggregate_side(ut_pairs),
        trading_days_in_window=len(days),
        trading_days_with_rows=len(days_with_rows),
    )


def _upsert_sql() -> str:
    # Single multi-row statement so statement-level NOTIFY fires once per batch.
    return """
        INSERT INTO historical_data.tail_backtest_rolling_rates (
            series, as_of_trading_day, window_trading_days,
            lt_cycles, lt_filled, lt_scored, lt_wins, lt_win_rate, lt_participation,
            ut_cycles, ut_filled, ut_scored, ut_wins, ut_win_rate, ut_participation,
            trading_days_in_window, trading_days_with_rows, updated_at
        ) VALUES %s
        ON CONFLICT (series, as_of_trading_day, window_trading_days) DO UPDATE SET
            lt_cycles = EXCLUDED.lt_cycles,
            lt_filled = EXCLUDED.lt_filled,
            lt_scored = EXCLUDED.lt_scored,
            lt_wins = EXCLUDED.lt_wins,
            lt_win_rate = EXCLUDED.lt_win_rate,
            lt_participation = EXCLUDED.lt_participation,
            ut_cycles = EXCLUDED.ut_cycles,
            ut_filled = EXCLUDED.ut_filled,
            ut_scored = EXCLUDED.ut_scored,
            ut_wins = EXCLUDED.ut_wins,
            ut_win_rate = EXCLUDED.ut_win_rate,
            ut_participation = EXCLUDED.ut_participation,
            trading_days_in_window = EXCLUDED.trading_days_in_window,
            trading_days_with_rows = EXCLUDED.trading_days_with_rows,
            updated_at = CURRENT_TIMESTAMP
    """


def _params(row: RollingRateRow) -> tuple:
    return (
        row.series,
        row.as_of_trading_day,
        row.window_trading_days,
        row.lt.cycles,
        row.lt.filled,
        row.lt.scored,
        row.lt.wins,
        row.lt.win_rate,
        row.lt.participation,
        row.ut.cycles,
        row.ut.filled,
        row.ut.scored,
        row.ut.wins,
        row.ut.win_rate,
        row.ut.participation,
        row.trading_days_in_window,
        row.trading_days_with_rows,
    )


def tail_score_from_win_rate(
    win_rate: Optional[float],
    *,
    side: str,
) -> Optional[int]:
    """Badge score shown in the tails UI (same formula as the chart page).

    ``win_rate`` is the fractional rate stored on ``tail_backtest_rolling_rates``
    (e.g. 0.0161). Converted to percent, then:
      LT: round((wr_pct - 1) * 100)
      UT: round((wr_pct - 99) * 100)
    """
    if win_rate is None:
        return None
    wr_pct = float(win_rate) * 100.0
    baseline = 99.0 if str(side).strip().lower() == "ut" else 1.0
    return int(round((wr_pct - baseline) * 100.0))


def notify_monitor_manager_tail_scores_updated(
    *,
    rows_updated: int,
    scores: dict[str, dict[str, Optional[int]]],
) -> None:
    """Alert monitor_manager that ``symbols_list`` LT/UT scores were rewritten.

    Notify-only for now (MM logs and ignores). Automation can hang off
    ``type=symbols_list_tail_scores_updated`` later. Uses the existing
    ``rec_io:mm:trade_events`` channel — not the db_changes backbone.
    """
    try:
        from backend.core.trading_redis_comms import (
            publish_monitor_manager_event,
            use_trading_redis_comms,
        )

        if not use_trading_redis_comms():
            return
        ok = publish_monitor_manager_event(
            {
                "type": "symbols_list_tail_scores_updated",
                "rows_updated": int(rows_updated),
                "scores": scores,
                "source": "tail_backtest_rolling_rates",
            }
        )
        if ok:
            log.info(
                "notified monitor_manager symbols_list_tail_scores_updated rows=%s",
                rows_updated,
            )
        else:
            log.warning(
                "monitor_manager notify skipped/failed for symbols_list_tail_scores_updated"
            )
    except Exception:
        log.exception("monitor_manager tail-score notify failed")


def sync_symbols_list_tail_scores(conn) -> int:
    """Write latest 30d LT/UT scores onto ``live_data.symbols_list``.

    Called whenever rolling rates are upserted so the roster stays the single
    place other surfaces can read the same scores the tails UI shows.
    After commit, notifies monitor_manager (alert only; no monitor DML yet).
    """
    from backend.core.tail_backtest_rolling_rates_read import SERIES_META

    scores: dict[str, dict[str, Optional[int]]] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (series)
                   series, lt_win_rate, ut_win_rate
            FROM historical_data.tail_backtest_rolling_rates
            WHERE window_trading_days = 30
            ORDER BY series, as_of_trading_day DESC
            """
        )
        latest = {str(r[0]).upper(): (r[1], r[2]) for r in cur.fetchall()}

        # Clear first so symbols without a 15m series (e.g. DOGE) stay NULL.
        cur.execute(
            """
            UPDATE live_data.symbols_list
            SET lower_tail_score = NULL, upper_tail_score = NULL
            """
        )

        updated = 0
        for series, meta in SERIES_META.items():
            sym = str(meta["symbol"]).upper()
            rates = latest.get(series.upper())
            if rates is None:
                continue
            lt_s = tail_score_from_win_rate(rates[0], side="lt")
            ut_s = tail_score_from_win_rate(rates[1], side="ut")
            scores[sym] = {"lower_tail_score": lt_s, "upper_tail_score": ut_s}
            cur.execute(
                """
                UPDATE live_data.symbols_list
                SET lower_tail_score = %s, upper_tail_score = %s
                WHERE UPPER(TRIM(symbol)) = %s
                """,
                (lt_s, ut_s, sym),
            )
            updated += cur.rowcount
    conn.commit()
    notify_monitor_manager_tail_scores_updated(rows_updated=updated, scores=scores)
    return updated


def upsert_rolling_rates(conn, rows: Sequence[RollingRateRow]) -> int:
    if not rows:
        return 0
    from psycopg2.extras import execute_values

    params = [_params(row) for row in rows]
    # CURRENT_TIMESTAMP is fixed in the template so the whole batch is one statement.
    template = (
        "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)"
    )
    with conn.cursor() as cur:
        execute_values(
            cur,
            _upsert_sql(),
            params,
            template=template,
            page_size=max(len(params), 1),
        )
    conn.commit()
    try:
        n_sym = sync_symbols_list_tail_scores(conn)
        log.info("symbols_list tail scores synced rows=%s", n_sym)
    except Exception:
        log.exception("symbols_list tail score sync failed after rolling upsert")
    return len(rows)


@dataclass(frozen=True)
class _DayAgg:
    cycles: int = 0
    lt_filled: int = 0
    lt_scored: int = 0
    lt_wins: int = 0
    ut_filled: int = 0
    ut_scored: int = 0
    ut_wins: int = 0
    # False when the day CSV was missing/sparse (< SPARSE_DAY_TRADE_FLOOR trades).
    tape_eligible: bool = True


def load_daily_aggregates(conn, series: str) -> dict[date, _DayAgg]:
    """One pass over the cycle table → per trading_day fill/score/win counts."""
    table = table_for_series(series)
    sql = f"""
        SELECT trading_day,
               count(*)::int,
               count(lt_side)::int,
               count(lt_win_loss)::int,
               count(*) FILTER (WHERE lt_win_loss IS TRUE)::int,
               count(ut_side)::int,
               count(ut_win_loss)::int,
               count(*) FILTER (WHERE ut_win_loss IS TRUE)::int,
               count(*) FILTER (WHERE NOT COALESCE(data_gap, FALSE))::int
        FROM historical_data.{table}
        GROUP BY trading_day
        ORDER BY trading_day
    """
    out: dict[date, _DayAgg] = {}
    with conn.cursor() as cur:
        cur.execute(sql)
        for row in cur.fetchall():
            non_gap = int(row[8])
            out[row[0]] = _DayAgg(
                cycles=int(row[1]),
                lt_filled=int(row[2]),
                lt_scored=int(row[3]),
                lt_wins=int(row[4]),
                ut_filled=int(row[5]),
                ut_scored=int(row[6]),
                ut_wins=int(row[7]),
                tape_eligible=non_gap > 0,
            )
    return out


def tape_eligible_days(aggs: dict[date, _DayAgg]) -> set[date]:
    """Trading days that match the chart rule: real tape, not sparse/missing."""
    return {d for d, a in aggs.items() if a.tape_eligible}


def _stats_from_days(aggs: dict[date, _DayAgg], days: Sequence[date]) -> tuple[TailWindowStats, TailWindowStats, int]:
    lt_c = lt_f = lt_s = lt_w = 0
    ut_c = ut_f = ut_s = ut_w = 0
    with_rows = 0
    for d in days:
        a = aggs.get(d)
        if a is None or not a.tape_eligible:
            continue
        with_rows += 1
        lt_c += a.cycles
        lt_f += a.lt_filled
        lt_s += a.lt_scored
        lt_w += a.lt_wins
        ut_c += a.cycles
        ut_f += a.ut_filled
        ut_s += a.ut_scored
        ut_w += a.ut_wins
    return (
        TailWindowStats(cycles=lt_c, filled=lt_f, scored=lt_s, wins=lt_w),
        TailWindowStats(cycles=ut_c, filled=ut_f, scored=ut_s, wins=ut_w),
        with_rows,
    )


def refresh_rolling_rates_for_series(
    conn,
    series: str,
    as_of_days: Sequence[date],
    *,
    windows: Sequence[int] = ROLLING_WINDOWS,
    daily: Optional[dict[date, _DayAgg]] = None,
) -> int:
    """Recompute and upsert all windows for each as_of day."""
    series_u = series.strip().upper()
    aggs = daily if daily is not None else load_daily_aggregates(conn, series_u)
    eligible = tape_eligible_days(aggs)
    rows: list[RollingRateRow] = []
    for as_of in as_of_days:
        for w in windows:
            days = trading_days_ending(
                series_u, as_of, int(w), eligible_days=eligible
            )
            lt, ut, with_rows = _stats_from_days(aggs, days)
            rows.append(
                RollingRateRow(
                    series=series_u,
                    as_of_trading_day=as_of,
                    window_trading_days=int(w),
                    lt=lt,
                    ut=ut,
                    trading_days_in_window=len(days),
                    trading_days_with_rows=with_rows,
                )
            )
    return upsert_rolling_rates(conn, rows)


def backfill_rolling_rates_all_history(
    series: Sequence[str],
) -> tuple[int, list[str]]:
    """Rebuild 7/30/90 snapshots for every trading day that has cycle rows (plus gaps in between)."""
    from backend.core.config.database import get_system_postgresql_connection

    failed: list[str] = []
    total = 0
    conn = get_system_postgresql_connection()
    try:
        for ser in series:
            ser_u = str(ser).strip().upper()
            if ser_u not in SERIES_TO_TABLE:
                failed.append(f"rolling:unsupported:{ser_u}")
                continue
            try:
                daily = load_daily_aggregates(conn, ser_u)
                if not daily:
                    continue
                eligible = tape_eligible_days(daily)
                as_ofs = sorted(eligible) if eligible else sorted(daily)
                total += refresh_rolling_rates_for_series(
                    conn, ser_u, as_ofs, daily=daily
                )
            except Exception as e:
                log.exception("rolling backfill failed %s", ser_u)
                failed.append(f"rolling:{ser_u}:{e}")
    finally:
        conn.close()
    return total, failed


def refresh_rolling_rates_after_score(
    series: Sequence[str],
    *,
    lookback_days: int = 1,
    as_of: Optional[date] = None,
) -> tuple[int, list[str]]:
    """
    Refresh rolling snapshots for each series.

    Upserts windows for every trading day from (as_of - lookback) through as_of
    so hourly wakes keep the current day current and recent history intact.
    """
    from backend.core.config.database import get_system_postgresql_connection

    today = as_of or datetime.now(EST).date()
    start = today - timedelta(days=max(0, lookback_days - 1))
    failed: list[str] = []
    total = 0
    conn = get_system_postgresql_connection()
    try:
        for ser in series:
            ser_u = str(ser).strip().upper()
            if ser_u not in SERIES_TO_TABLE:
                failed.append(f"rolling:unsupported:{ser_u}")
                continue
            daily = load_daily_aggregates(conn, ser_u)
            eligible = tape_eligible_days(daily)
            as_ofs: list[date] = []
            d = start
            while d <= today:
                if d in eligible or (not eligible and is_trading_day(ser_u, d)):
                    as_ofs.append(d)
                d += timedelta(days=1)
            if not as_ofs:
                as_ofs = [today]
            try:
                total += refresh_rolling_rates_for_series(
                    conn, ser_u, as_ofs, daily=daily
                )
            except Exception as e:
                log.exception("rolling refresh failed %s", ser_u)
                failed.append(f"rolling:{ser_u}:{e}")
    finally:
        conn.close()
    return total, failed
