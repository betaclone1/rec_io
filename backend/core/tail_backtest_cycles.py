"""LT/UT backtest cycle rows → historical_data.*_tail_backtest_cycles.

Backtest tape only: first public print at the extreme
(LT: yes/no ≤ $0.01; UT: yes/no ≥ $0.99). Not the live OB monitor path.
Written by the hourly public_trades_drive_sync worker after catchup.
"""

from __future__ import annotations

import csv
import json
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from zoneinfo import ZoneInfo

from backend.core.kalshi_contract_settlement import kalshi_contract_settlement_end_est
from backend.core.market_watchdog.venues.kalshi.schedule import (
    commodity_15m_rest_session_open,
    is_commodity_15m_series,
    ticker_for_15m_end,
)

log = logging.getLogger("tail_backtest_cycles")

EST = ZoneInfo("America/New_York")

LT_LIMIT = 0.01
UT_LIMIT = 0.99

SERIES_TO_TABLE: dict[str, str] = {
    "KXBTC15M": "kxbtc15m_tail_backtest_cycles",
    "KXETH15M": "kxeth15m_tail_backtest_cycles",
    "KXSOL15M": "kxsol15m_tail_backtest_cycles",
    "KXXRP15M": "kxxrp15m_tail_backtest_cycles",
    "KXGOLD15M": "kxgold15m_tail_backtest_cycles",
    "KXSILVER15M": "kxsilver15m_tail_backtest_cycles",
    "KXWTI15M": "kxwti15m_tail_backtest_cycles",
}

# Known Kalshi maintenance / venue dark windows (Eastern calendar dates).
# Extend as Kalshi publishes outages; days in this set are not flagged as data_gap.
KNOWN_MAINTENANCE_DAYS_ET: frozenset[date] = frozenset()

# Day with fewer than this many public-trade rows → sparse gap (unless maintenance).
# Same floor the rolling charts used for commodity trading-day membership.
SPARSE_DAY_TRADE_FLOOR = 100

_REPO = Path(__file__).resolve().parents[2]
DEFAULT_TRADES_DIR = _REPO / "backend" / "data" / "historical_data" / "kalshi_public_trades"


@dataclass(frozen=True)
class TailFill:
    side: str  # yes | no
    fill_ts: datetime  # ET naive
    price: float


@dataclass
class CycleScore:
    ticker: str
    timestamp: datetime  # settlement end ET naive
    trading_day: date
    market_result: Optional[str]
    lt: Optional[TailFill]
    ut: Optional[TailFill]
    lt_win_loss: Optional[bool]
    ut_win_loss: Optional[bool]
    data_gap: bool = False
    data_gap_reason: Optional[str] = None


def table_for_series(series: str) -> str:
    key = str(series).strip().upper()
    if key not in SERIES_TO_TABLE:
        raise ValueError(f"unsupported series for tail_backtest_cycles: {series!r}")
    return SERIES_TO_TABLE[key]


def trades_dir() -> Path:
    raw = os.getenv("KALSHI_PUBLIC_TRADES_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_TRADES_DIR


def load_market_result_cache(path: Optional[Path] = None) -> dict[str, Any]:
    p = path or (trades_dir() / ".cache_market_result_by_ticker.json")
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log.warning("market_result cache unreadable %s: %s", p, e)
        return {}
    return data if isinstance(data, dict) else {}


def market_result_for(cache: dict[str, Any], ticker: str) -> Optional[str]:
    v = cache.get(ticker)
    if isinstance(v, dict):
        mr = v.get("mr")
    else:
        mr = v
    if mr in ("yes", "no"):
        return str(mr)
    return None


def _normalize_iso_fractional_seconds(s: str) -> str:
    """Pad/truncate fractional seconds to 1–6 digits so fromisoformat accepts Kalshi stamps.

    Kalshi often emits 5-digit fractions (e.g. ``...09.59756Z``). Python's
    ``datetime.fromisoformat`` rejects those (needs 0 or 1–6 digits), which used
    to drop early ≤$0.01 prints and flip LT side to a later parseable trade.
    """
    if "." not in s:
        return s
    head, frac_and_rest = s.split(".", 1)
    digits = []
    i = 0
    while i < len(frac_and_rest) and frac_and_rest[i].isdigit():
        digits.append(frac_and_rest[i])
        i += 1
    if not digits:
        return s
    frac = "".join(digits)[:6].ljust(6, "0")
    return f"{head}.{frac}{frac_and_rest[i:]}"


def _parse_created_time_et_naive(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = _normalize_iso_fractional_seconds(s)
    try:
        if s.endswith("Z"):
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # Treat naive as already ET wall (rare); keep as-is.
        return dt.replace(microsecond=0)
    return dt.astimezone(EST).replace(tzinfo=None, microsecond=0)


def _price_dollars(raw: object) -> Optional[float]:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def first_exact_touch(rows: Sequence[dict], limit: float) -> Optional[TailFill]:
    """First chronological extreme tape print on yes or no.

    LT (``limit`` ≤ 0.5, typically 0.01): first print with yes **or** no **≤ limit**
    (bought at 1¢ or cheaper). UT (``limit`` ≥ 0.5, typically 0.99): first print
    with yes **or** no **≥ limit**.

    Uses the printed dollar price as-is — no ``round(..., 2)`` rewrite.
    """
    L = float(limit)
    longshot = L <= 0.5
    ordered = sorted(
        rows,
        key=lambda r: (str(r.get("created_time") or ""), str(r.get("trade_id") or "")),
    )
    for r in ordered:
        y = _price_dollars(r.get("yes_price_dollars"))
        n = _price_dollars(r.get("no_price_dollars"))
        side: Optional[str] = None
        price: Optional[float] = None
        if longshot:
            if y is not None and y <= L + 1e-12:
                side, price = "yes", y
            elif n is not None and n <= L + 1e-12:
                side, price = "no", n
        else:
            if y is not None and y >= L - 1e-12:
                side, price = "yes", y
            elif n is not None and n >= L - 1e-12:
                side, price = "no", n
        if side is None or price is None:
            continue
        ts = _parse_created_time_et_naive(r.get("created_time"))
        if ts is None:
            continue
        return TailFill(side=side, fill_ts=ts, price=float(price))
    return None


def _win_loss(fill: Optional[TailFill], market_result: Optional[str]) -> Optional[bool]:
    if fill is None or market_result not in ("yes", "no"):
        return None
    return fill.side == market_result


def settlement_end_et_naive(ticker: str) -> Optional[datetime]:
    end = kalshi_contract_settlement_end_est(ticker)
    if end is None:
        return None
    return end.replace(tzinfo=None)


def expected_tickers_for_day(series: str, trading_day: date) -> list[str]:
    """Cycles expected to list that Eastern day (crypto 96; commodities session-gated)."""
    series_u = series.strip().upper()
    start_midnight = datetime(
        trading_day.year, trading_day.month, trading_day.day, 0, 0, tzinfo=EST
    )
    out: list[str] = []
    for i in range(96):
        end = start_midnight + timedelta(minutes=15 * i)
        if is_commodity_15m_series(series_u):
            open_t = end - timedelta(minutes=15)
            if not commodity_15m_rest_session_open(series_u, open_t):
                continue
        out.append(ticker_for_15m_end(series_u, end))
    return out


def _day_gap(
    series: str,
    trading_day: date,
    *,
    day_csv: Path,
    trade_row_count: int,
) -> tuple[bool, Optional[str]]:
    if trading_day in KNOWN_MAINTENANCE_DAYS_ET:
        return False, None
    if not day_csv.is_file() or day_csv.stat().st_size <= 0:
        return True, "missing_day_csv"
    if trade_row_count < SPARSE_DAY_TRADE_FLOOR:
        return True, "sparse_day_tape"
    return False, None


def _score_ticker_rows(
    ticker: str,
    rows: list[dict],
    *,
    trading_day: date,
    cache: dict[str, Any],
    gap: bool,
    gap_reason: Optional[str],
) -> Optional[CycleScore]:
    """Score a single ticker from its trade rows only (caller holds one ticker at a time)."""
    ts = settlement_end_et_naive(ticker)
    if ts is None:
        return None
    mr = market_result_for(cache, ticker)
    lt = first_exact_touch(rows, LT_LIMIT)
    ut = first_exact_touch(rows, UT_LIMIT)
    return CycleScore(
        ticker=ticker,
        timestamp=ts,
        trading_day=trading_day,
        market_result=mr,
        lt=lt,
        ut=ut,
        lt_win_loss=_win_loss(lt, mr),
        ut_win_loss=_win_loss(ut, mr),
        data_gap=gap,
        data_gap_reason=gap_reason if gap else None,
    )


def iter_score_day(
    series: str,
    trading_day: date,
    *,
    cache: Optional[dict[str, Any]] = None,
    root: Optional[Path] = None,
):
    """Yield one ``CycleScore`` at a time.

    Day CSVs are ticker-contiguous. Stream the file and keep **only the current
    ticker's rows** in memory, flush/score/discard, then move on. Never materialize
    the full day tape as ``dict[ticker, list[row]]``.
    """
    series_u = series.strip().upper()
    root = root or trades_dir()
    cache = (
        cache
        if cache is not None
        else load_market_result_cache(root / ".cache_market_result_by_ticker.json")
    )
    day_csv = root / f"{series_u}_public_trades_{trading_day.isoformat()}_et.csv"

    expected = list(expected_tickers_for_day(series_u, trading_day))
    seen_on_tape: set[str] = set()
    trade_row_count = 0

    if day_csv.is_file() and day_csv.stat().st_size > 0:
        # Thin line count for sparse/missing gap, then score pass. Peak RAM = one
        # ticker block (day CSVs are ticker-contiguous).
        with day_csv.open(encoding="utf-8") as f:
            next(f, None)  # header
            trade_row_count = sum(1 for _ in f)

        gap, gap_reason = _day_gap(
            series_u, trading_day, day_csv=day_csv, trade_row_count=trade_row_count
        )

        cur_ticker: Optional[str] = None
        cur_rows: list[dict] = []

        def _flush(ticker: str, rows: list[dict]) -> Optional[CycleScore]:
            seen_on_tape.add(ticker)
            return _score_ticker_rows(
                ticker,
                rows,
                trading_day=trading_day,
                cache=cache,
                gap=gap,
                gap_reason=gap_reason,
            )

        with day_csv.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                t = (row.get("ticker") or "").strip()
                if not t:
                    continue
                if cur_ticker is None:
                    cur_ticker = t
                if t != cur_ticker:
                    sc = _flush(cur_ticker, cur_rows)
                    if sc is not None:
                        yield sc
                    cur_ticker = t
                    cur_rows = [row]
                else:
                    cur_rows.append(row)
            if cur_ticker is not None:
                sc = _flush(cur_ticker, cur_rows)
                if sc is not None:
                    yield sc
    else:
        gap, gap_reason = _day_gap(
            series_u, trading_day, day_csv=day_csv, trade_row_count=0
        )

    # Expected session cycles with no tape rows (null fills).
    for ticker in expected:
        if ticker in seen_on_tape:
            continue
        sc = _score_ticker_rows(
            ticker,
            [],
            trading_day=trading_day,
            cache=cache,
            gap=gap,
            gap_reason=gap_reason,
        )
        if sc is not None:
            yield sc


def score_day(
    series: str,
    trading_day: date,
    *,
    cache: Optional[dict[str, Any]] = None,
    root: Optional[Path] = None,
) -> list[CycleScore]:
    """Score expected session cycles plus any extra tickers present on the day CSV.

    Implementation streams one ticker at a time (see ``iter_score_day``).
    """
    return list(iter_score_day(series, trading_day, cache=cache, root=root))


def _upsert_sql(table: str) -> str:
    return f"""
        INSERT INTO historical_data.{table} (
            "timestamp", ticker, trading_day, market_result,
            lt_fill_ts, lt_side, lt_price, lt_win_loss,
            ut_fill_ts, ut_side, ut_price, ut_win_loss,
            data_gap, data_gap_reason, updated_at
        ) VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, CURRENT_TIMESTAMP
        )
        ON CONFLICT (ticker) DO UPDATE SET
            "timestamp" = EXCLUDED."timestamp",
            trading_day = EXCLUDED.trading_day,
            market_result = COALESCE(EXCLUDED.market_result, historical_data.{table}.market_result),
            lt_fill_ts = EXCLUDED.lt_fill_ts,
            lt_side = EXCLUDED.lt_side,
            lt_price = EXCLUDED.lt_price,
            lt_win_loss = CASE
                WHEN EXCLUDED.market_result IS NOT NULL THEN EXCLUDED.lt_win_loss
                WHEN EXCLUDED.lt_side IS NOT NULL
                     AND historical_data.{table}.market_result IN ('yes', 'no')
                THEN (EXCLUDED.lt_side = historical_data.{table}.market_result)
                ELSE EXCLUDED.lt_win_loss
            END,
            ut_fill_ts = EXCLUDED.ut_fill_ts,
            ut_side = EXCLUDED.ut_side,
            ut_price = EXCLUDED.ut_price,
            ut_win_loss = CASE
                WHEN EXCLUDED.market_result IS NOT NULL THEN EXCLUDED.ut_win_loss
                WHEN EXCLUDED.ut_side IS NOT NULL
                     AND historical_data.{table}.market_result IN ('yes', 'no')
                THEN (EXCLUDED.ut_side = historical_data.{table}.market_result)
                ELSE EXCLUDED.ut_win_loss
            END,
            data_gap = EXCLUDED.data_gap,
            data_gap_reason = EXCLUDED.data_gap_reason,
            updated_at = CURRENT_TIMESTAMP
    """


def _row_params(s: CycleScore) -> tuple:
    return (
        s.timestamp,
        s.ticker,
        s.trading_day,
        s.market_result,
        s.lt.fill_ts if s.lt else None,
        s.lt.side if s.lt else None,
        s.lt.price if s.lt else None,
        s.lt_win_loss,
        s.ut.fill_ts if s.ut else None,
        s.ut.side if s.ut else None,
        s.ut.price if s.ut else None,
        s.ut_win_loss,
        s.data_gap,
        s.data_gap_reason,
    )


def upsert_scores(conn, series: str, scores: Sequence[CycleScore]) -> int:
    if not scores:
        return 0
    table = table_for_series(series)
    sql = _upsert_sql(table)
    params = [_row_params(s) for s in scores]
    with conn.cursor() as cur:
        cur.executemany(sql, params)
    conn.commit()
    return len(scores)


def discover_day_csvs(
    series: Sequence[str],
    *,
    root: Optional[Path] = None,
    start: Optional[date] = None,
    end: Optional[date] = None,
) -> list[tuple[str, date]]:
    """Return (series, day) pairs for non-empty day CSVs on disk."""
    root = root or trades_dir()
    out: list[tuple[str, date]] = []
    for ser in series:
        ser_u = str(ser).strip().upper()
        prefix = f"{ser_u}_public_trades_"
        for p in sorted(root.glob(f"{prefix}*_et.csv")):
            if p.stat().st_size <= 0:
                continue
            mid = p.name[len(prefix) : -len("_et.csv")]
            if len(mid) != 10:
                continue
            try:
                d = date.fromisoformat(mid)
            except ValueError:
                continue
            if start is not None and d < start:
                continue
            if end is not None and d > end:
                continue
            out.append((ser_u, d))
    return out


def score_and_upsert_range(
    series: Sequence[str],
    start: date,
    end: date,
    *,
    conn=None,
    root: Optional[Path] = None,
) -> tuple[int, list[str]]:
    """Score [start, end] inclusive for each series; upsert into PG. Returns (rows, failures)."""
    from backend.core.config.database import get_system_postgresql_connection

    own_conn = conn is None
    if own_conn:
        conn = get_system_postgresql_connection()
    root = root or trades_dir()
    cache = load_market_result_cache(root / ".cache_market_result_by_ticker.json")
    failed: list[str] = []
    total = 0
    try:
        for ser in series:
            ser_u = str(ser).strip().upper()
            try:
                table_for_series(ser_u)
            except ValueError as e:
                failed.append(str(e))
                continue
            d = start
            while d <= end:
                try:
                    scores = score_day(ser_u, d, cache=cache, root=root)
                    total += upsert_scores(conn, ser_u, scores)
                except Exception as e:
                    log.exception("score failed %s %s", ser_u, d)
                    failed.append(f"score:{ser_u}:{d.isoformat()}:{e}")
                d += timedelta(days=1)
    finally:
        if own_conn and conn is not None:
            conn.close()
    return total, failed


def score_lookback_for_sync(
    series: Sequence[str],
    *,
    lookback_days: int,
    root: Optional[Path] = None,
) -> tuple[int, list[str]]:
    today = datetime.now(EST).date()
    start = today - timedelta(days=max(0, lookback_days - 1))
    root = root or trades_dir()
    total = 0
    failed: list[str] = []
    # Skip days whose CSV is absent (e.g. already moved to Drive) so stored
    # scores are not overwritten with empty results.
    for ser_u, d in discover_day_csvs(series, root=root, start=start, end=today):
        n, errs = score_and_upsert_range([ser_u], d, d, root=root)
        total += n
        failed.extend(errs)
    return total, failed
