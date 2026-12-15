"""
Replay sealed cycle packages as currently deployed Upper / Lower Tail agents would.

This is **not** the research exact-cent / cum-volume oracle. It mirrors live agents:

Upper Tail (crypto OB path)
  - Arm whenever TTC ∈ [min_time, max_time]
  - Place once when reconstructed book touch hits the monitor rail
    (``upper_tail_side_from_orderbook``, same as ``rail_trigger`` / arm check)
  - Agent always sends GTC limit ``post_only=False`` at L (DB order_type/TIF ignored)
  - Fill model ``at_limit``: book the full ``total_position`` at L on place
    (matches paper ``_fire_paper`` and size-1 live when the rail is liftable)
  - ``stop_loss_price`` ≤ 0 → hold to package ``market_result``

Upper Tail (tape path / commodities)
  - First public print ≥ L on exactly one side (``upper_tail_side_from_print``)

Lower Tail
  - Dual rest at cycle open (live places both sides; no depth gate in the agent)
  - Default fill model ``tape_first``: first exact-L public print
    (``paper_fill_side_from_print``) books full ``total_position`` — same as LT paper
    and the closest package analogue for size-1 live venue fills
  - Opt-in ``maker_queue``: join behind opening snapshot depth at L (stricter than live)
  - ``min_time`` > 0 cancels unfilled rests when TTC ≤ min_time (live cancel rule)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from backend.core.aes_btc15m_lower_tail_cutout import resolve_monitor_limit_dollars
from backend.core.cycle_package import (
    CyclePackage,
    iter_book_states,
    load_cycle_package,
)
from backend.core.orderbook_strike_prices import touch_dollars_from_orderbook_snapshot
from backend.core.upper_tail import (
    TRIGGER_ORDERBOOK,
    TRIGGER_TAPE,
    ttc_in_entry_window,
    upper_tail_side_from_orderbook,
    upper_tail_side_from_print,
    upper_tail_trigger_mode,
)
from backend.lower_tail_agent import (
    paper_fill_side_from_print,
    should_cancel_unfilled_at_min_ttc,
)
from backend.util.cycle_replay.trade_shape import normalize_trade_side, side_to_yes_no

_UTC = timezone.utc


def _parse_ts(raw: Any) -> Optional[datetime]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=_UTC)
    s = str(raw).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC)


def _f(v: Any) -> Optional[float]:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def monitor_settings_from_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize a monitor_list row (or JSON) into replay settings."""
    limit = resolve_monitor_limit_dollars(dict(row))
    symbol = str(row.get("symbol") or "").strip().upper()
    strategy = str(row.get("strategy") or "").strip()
    mode = str(row.get("trigger_mode") or "").strip().lower()
    if not mode:
        if strategy.lower() == "lower tail":
            mode = "maker_open"
        else:
            # Offline default mirrors agent intent without requiring live DB levels:
            # crypto continuum → orderbook rail; commodities / unknown → tape.
            crypto_ob = {"BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA"}
            mode = TRIGGER_ORDERBOOK if symbol in crypto_ob else TRIGGER_TAPE
    return {
        "monitor_id": str(row.get("monitor_id") or row.get("id") or row.get("db_id") or ""),
        "name": str(row.get("name") or ""),
        "symbol": symbol,
        "strategy": strategy,
        "min_time": _i(row.get("min_time"), 0),
        "max_time": _i(row.get("max_time"), 900),
        "limit_px": float(limit) if limit is not None else None,
        "min_ask": row.get("min_ask"),
        "max_ask": row.get("max_ask"),
        "total_position": max(1, _i(row.get("total_position"), 1)),
        "stop_loss_price": _f(row.get("stop_loss_price")) or 0.0,
        "trigger_mode": mode,
        "paper_trade": bool(row.get("paper_trade")),
        "test_filter": bool(row.get("test_filter")),
        # Live UT agent always GTC limit regardless of these DB columns.
        "agent_order_type": "limit",
        "agent_time_in_force": "good_till_canceled",
        # LT default tape_first mirrors agent; maker_queue is research-strict.
        "fill_model": (
            str(row.get("fill_model")).strip().lower()
            if row.get("fill_model") not in (None, "")
            else ("tape_first" if strategy.lower() == "lower tail" else "at_limit")
        ),
    }


def _touch_floats(yes: Dict[str, str], no: Dict[str, str]) -> Dict[str, Optional[float]]:
    touch = touch_dollars_from_orderbook_snapshot({"yes": yes, "no": no, "valid": True}) or {}
    return {
        "yes_ask": _f(touch.get("yes_ask_dollars")),
        "no_ask": _f(touch.get("no_ask_dollars")),
        "yes_bid": _f(touch.get("yes_bid_dollars")),
        "no_bid": _f(touch.get("no_bid_dollars")),
    }


def _opening_depth_at_limit(pkg: CyclePackage, limit_px: float) -> Tuple[float, float]:
    """First non-empty snapshot depth at exact L on YES/NO (live join-behind)."""
    L = round(float(limit_px), 2)
    for s in pkg.snapshots:
        yes = s.get("yes") or {}
        no = s.get("no") or {}
        if not yes and not no:
            continue

        def _depth(book: Dict[str, Any]) -> float:
            total = 0.0
            for k, v in (book or {}).items():
                try:
                    if abs(round(float(k), 2) - L) < 1e-9:
                        total += float(v)
                except (TypeError, ValueError):
                    continue
            return total

        return _depth(yes), _depth(no)
    return 0.0, 0.0


def _settlement(
    *,
    side_yn: str,
    fill_qty: float,
    limit_px: float,
    market_result: Optional[str],
) -> Dict[str, Any]:
    mr = (market_result or "").strip().lower()
    su = side_to_yes_no(side_yn)
    outlay = float(fill_qty) * float(limit_px)
    if mr not in ("yes", "no") or fill_qty <= 0:
        return {
            "market_result": mr or None,
            "win_loss": None,
            "sell_price": None,
            "pnl": -outlay if fill_qty > 0 else 0.0,
            "outlay": outlay,
        }
    won = mr == su
    sell = 1.0 if won else 0.0
    pnl = (float(fill_qty) * sell) - outlay
    return {
        "market_result": mr,
        "win_loss": "W" if won else "L",
        "sell_price": sell,
        "pnl": pnl,
        "outlay": outlay,
    }


@dataclass
class TailCycleResult:
    package_path: str
    market_ticker: str
    strategy: str
    settings: Dict[str, Any]
    participated: bool
    side: Optional[str] = None  # Y/N
    entry_ts: Optional[str] = None
    entry_ttc: Optional[float] = None
    fill_qty: float = 0.0
    buy_price: Optional[float] = None
    win_loss: Optional[str] = None
    pnl: float = 0.0
    market_result: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)
    skip_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "package_path": self.package_path,
            "market_ticker": self.market_ticker,
            "strategy": self.strategy,
            "settings": self.settings,
            "participated": self.participated,
            "side": self.side,
            "entry_ts": self.entry_ts,
            "entry_ttc": self.entry_ttc,
            "fill_qty": self.fill_qty,
            "buy_price": self.buy_price,
            "win_loss": self.win_loss,
            "pnl": self.pnl,
            "market_result": self.market_result,
            "detail": self.detail,
            "skip_reason": self.skip_reason,
        }


def replay_upper_tail_package(
    package: Path | str | CyclePackage,
    settings: Mapping[str, Any],
) -> TailCycleResult:
    pkg = package if isinstance(package, CyclePackage) else load_cycle_package(package)
    cfg = monitor_settings_from_row(settings) if "limit_px" not in settings else dict(settings)
    if cfg.get("limit_px") is None and ("min_ask" in settings or "max_ask" in settings):
        cfg = monitor_settings_from_row(settings)
    limit = cfg.get("limit_px")
    base = TailCycleResult(
        package_path=str(pkg.path),
        market_ticker=pkg.market_ticker,
        strategy="Upper Tail",
        settings=cfg,
        participated=False,
        market_result=pkg.market_result,
    )
    if limit is None or float(limit) <= 0 or float(limit) >= 1:
        base.skip_reason = "invalid_limit"
        return base

    limit_px = float(limit)
    contracts = max(1, int(cfg.get("total_position") or 1))
    min_time = int(cfg.get("min_time") or 0)
    max_time = int(cfg.get("max_time") or 900)
    mode = str(cfg.get("trigger_mode") or TRIGGER_ORDERBOOK).lower()
    if mode not in (TRIGGER_ORDERBOOK, TRIGGER_TAPE):
        # Allow passing a symbol so mode resolves like the agent.
        mode = upper_tail_trigger_mode(cfg.get("symbol") or settings.get("symbol"))

    hit_side: Optional[str] = None
    hit_ts: Optional[datetime] = None
    hit_ttc: Optional[float] = None
    hit_detail: Dict[str, Any] = {}

    if mode == TRIGGER_TAPE:
        for rec in pkg.public_trades:
            ts = _parse_ts(rec.get("created_time") or rec.get("ts") or rec.get("received_at"))
            if ts is None:
                continue
            if ts < pkg.open_utc or ts > pkg.close_utc:
                continue
            ttc = (pkg.close_utc - ts).total_seconds()
            if not ttc_in_entry_window(ttc=ttc, min_time=min_time, max_time=max_time):
                continue
            side = upper_tail_side_from_print(
                yes_price=_f(rec.get("yes_price_dollars")),
                no_price=_f(rec.get("no_price_dollars")),
                limit_px=limit_px,
            )
            if not side:
                continue
            hit_side, hit_ts, hit_ttc = side, ts, ttc
            hit_detail = {
                "path": "tape",
                "print_yes": rec.get("yes_price_dollars"),
                "print_no": rec.get("no_price_dollars"),
                "trade_id": rec.get("trade_id"),
            }
            break
    else:
        # Delta-second book reconstruction — closer to rail_trigger than 1 Hz strike ticks.
        for book in iter_book_states(pkg):
            ttc = (pkg.close_utc - book.timestamp).total_seconds()
            if not ttc_in_entry_window(ttc=ttc, min_time=min_time, max_time=max_time):
                continue
            touch = _touch_floats(book.yes, book.no)
            side = upper_tail_side_from_orderbook(
                yes_ask=touch["yes_ask"],
                no_ask=touch["no_ask"],
                yes_bid=touch["yes_bid"],
                no_bid=touch["no_bid"],
                limit_px=limit_px,
            )
            if not side:
                continue
            hit_side, hit_ts, hit_ttc = side, book.timestamp, ttc
            hit_detail = {"path": "book", "touch": touch}
            break

    if not hit_side or hit_ts is None:
        base.skip_reason = "no_rail_in_window"
        return base

    settle = _settlement(
        side_yn=hit_side,
        fill_qty=float(contracts),
        limit_px=limit_px,
        market_result=pkg.market_result,
    )
    base.participated = True
    base.side = normalize_trade_side(hit_side)
    base.entry_ts = hit_ts.isoformat().replace("+00:00", "Z")
    base.entry_ttc = float(hit_ttc) if hit_ttc is not None else None
    base.fill_qty = float(contracts)
    base.buy_price = limit_px
    base.win_loss = settle["win_loss"]
    base.pnl = float(settle["pnl"])
    base.detail = {
        **hit_detail,
        "fill_model": "at_limit_on_place",
        "agent_place": "gtc_limit_post_only_false",
        "stop_loss_price": cfg.get("stop_loss_price"),
        **{k: settle[k] for k in ("outlay", "sell_price")},
    }
    return base


def replay_lower_tail_package(
    package: Path | str | CyclePackage,
    settings: Mapping[str, Any],
) -> TailCycleResult:
    pkg = package if isinstance(package, CyclePackage) else load_cycle_package(package)
    cfg = monitor_settings_from_row(settings) if "limit_px" not in settings else dict(settings)
    if cfg.get("limit_px") is None and ("min_ask" in settings or "max_ask" in settings):
        cfg = monitor_settings_from_row(settings)
    limit = cfg.get("limit_px")
    base = TailCycleResult(
        package_path=str(pkg.path),
        market_ticker=pkg.market_ticker,
        strategy="Lower Tail",
        settings=cfg,
        participated=False,
        market_result=pkg.market_result,
    )
    if limit is None or float(limit) <= 0 or float(limit) >= 1:
        base.skip_reason = "invalid_limit"
        return base

    limit_px = round(float(limit), 2)
    contracts = float(max(1, int(cfg.get("total_position") or 1)))
    min_time = int(cfg.get("min_time") or 0)
    fill_model = str(cfg.get("fill_model") or "tape_first").strip().lower()
    ahead_yes, ahead_no = _opening_depth_at_limit(pkg, limit_px)
    ordered = sorted(
        pkg.public_trades,
        key=lambda r: (str(r.get("created_time") or ""), str(r.get("trade_id") or "")),
    )

    first_ts: Optional[datetime] = None
    fill_side: Optional[str] = None
    fill_qty = 0.0
    cancelled_min_ttc = False
    detail_extra: Dict[str, Any] = {
        "fill_model": fill_model,
        "ahead_yes": ahead_yes,
        "ahead_no": ahead_no,
        "limit_px": limit_px,
        "contracts": contracts,
    }

    if fill_model == "maker_queue":
        ahead = {"yes": max(0.0, ahead_yes), "no": max(0.0, ahead_no)}
        filled = {"yes": 0.0, "no": 0.0}
        resting = {"yes": contracts, "no": contracts}
        active = {"yes": True, "no": True}
        for rec in ordered:
            ts = _parse_ts(rec.get("created_time") or "")
            if ts is None or ts < pkg.open_utc:
                continue
            if ts > pkg.close_utc:
                break
            ttc = int((pkg.close_utc - ts).total_seconds())
            if should_cancel_unfilled_at_min_ttc(min_time=min_time, ttc=ttc):
                if filled["yes"] <= 0 and filled["no"] <= 0:
                    cancelled_min_ttc = True
                    break
            try:
                y = round(float(rec["yes_price_dollars"]), 2)
                n = round(float(rec["no_price_dollars"]), 2)
                qty = float(rec.get("count_fp") or rec.get("count") or 0)
            except (TypeError, ValueError, KeyError):
                continue
            if qty <= 0:
                continue
            side = None
            if abs(y - limit_px) < 1e-9:
                side = "yes"
            elif abs(n - limit_px) < 1e-9:
                side = "no"
            else:
                continue
            if not active[side]:
                continue
            eat = min(qty, ahead[side])
            ahead[side] -= eat
            rem = qty - eat
            if rem <= 0:
                continue
            take = min(rem, resting[side])
            if take <= 0:
                continue
            filled[side] += take
            resting[side] -= take
            if first_ts is None:
                first_ts = ts
                fill_side = side
                other = "no" if side == "yes" else "yes"
                active[other] = False
                resting[other] = 0.0
            if filled[side] >= contracts - 1e-9:
                active[side] = False
                break
        if fill_side:
            fill_qty = filled[fill_side]
            detail_extra.update(
                {
                    "path": "maker_queue",
                    "ahead_remaining_yes": ahead["yes"],
                    "ahead_remaining_no": ahead["no"],
                    "full_fill": fill_qty >= contracts - 1e-9,
                    "partial": 0 < fill_qty < contracts - 1e-9,
                }
            )
    else:
        # Default: agent paper / size-1 live analogue — first exact-L print.
        for rec in ordered:
            ts = _parse_ts(rec.get("created_time") or "")
            if ts is None or ts < pkg.open_utc:
                continue
            if ts > pkg.close_utc:
                break
            ttc = int((pkg.close_utc - ts).total_seconds())
            if should_cancel_unfilled_at_min_ttc(min_time=min_time, ttc=ttc):
                cancelled_min_ttc = True
                break
            side = paper_fill_side_from_print(
                yes_price=_f(rec.get("yes_price_dollars")),
                no_price=_f(rec.get("no_price_dollars")),
                limit_px=limit_px,
            )
            if not side:
                continue
            first_ts = ts
            fill_side = side
            fill_qty = contracts
            detail_extra["path"] = "tape_first"
            break

    if not fill_side or first_ts is None or fill_qty <= 0:
        base.skip_reason = "cancelled_min_ttc" if cancelled_min_ttc else "no_fill"
        base.detail = detail_extra
        return base

    ttc = (pkg.close_utc - first_ts).total_seconds()
    settle = _settlement(
        side_yn=fill_side,
        fill_qty=fill_qty,
        limit_px=limit_px,
        market_result=pkg.market_result,
    )
    base.participated = True
    base.side = normalize_trade_side(fill_side)
    base.entry_ts = first_ts.isoformat().replace("+00:00", "Z")
    base.entry_ttc = float(ttc)
    base.fill_qty = float(fill_qty)
    base.buy_price = limit_px
    base.win_loss = settle["win_loss"]
    base.pnl = float(settle["pnl"])
    base.detail = {
        **detail_extra,
        **{k: settle[k] for k in ("outlay", "sell_price")},
    }
    return base


def replay_tail_package(
    package: Path | str | CyclePackage,
    settings: Mapping[str, Any],
) -> TailCycleResult:
    strategy = str(settings.get("strategy") or "").strip().lower()
    if strategy == "lower tail":
        return replay_lower_tail_package(package, settings)
    if strategy == "upper tail":
        return replay_upper_tail_package(package, settings)
    raise ValueError(f"Unsupported strategy for tail monitor replay: {settings.get('strategy')!r}")


def summarize_tail_results(results: Sequence[TailCycleResult]) -> Dict[str, Any]:
    cycles = len(results)
    parts = [r for r in results if r.participated]
    wins = sum(1 for r in parts if r.win_loss == "W")
    losses = sum(1 for r in parts if r.win_loss == "L")
    unknown = sum(1 for r in parts if r.win_loss not in ("W", "L"))
    skipped = [r.skip_reason for r in results if not r.participated]
    skip_counts: Dict[str, int] = {}
    for s in skipped:
        key = s or "unknown"
        skip_counts[key] = skip_counts.get(key, 0) + 1
    n = len(parts)
    return {
        "cycles": cycles,
        "participated": n,
        "participation_pct": (100.0 * n / cycles) if cycles else 0.0,
        "wins": wins,
        "losses": losses,
        "unknown_result": unknown,
        "win_rate_pct": (100.0 * wins / (wins + losses)) if (wins + losses) else None,
        "pnl_sum": sum(float(r.pnl) for r in parts),
        "skip_reasons": skip_counts,
    }


def discover_packages(
    root: Path,
    *,
    series: Optional[str] = None,
    day_et: Optional[str] = None,
) -> List[Path]:
    """Find ``*.tar.xz`` under a backtesting_data tree, optionally filtered by day ET code."""
    root = root.expanduser().resolve()
    if root.is_file() and root.name.endswith(".tar.xz"):
        return [root]
    paths: List[Path] = []
    if not root.is_dir():
        return paths
    needle = None
    if day_et:
        # day_et YYYY-MM-DD → package token e.g. 26NOV05
        dt = datetime.strptime(day_et, "%Y-%m-%d")
        needle = dt.strftime("%y%b%d").upper()
    for p in sorted(root.rglob("*.tar.xz")):
        if series and series.upper() not in p.name.upper() and series.upper() not in str(p).upper():
            # Prefer ticker prefix match when series given
            if not p.name.upper().startswith(series.upper()):
                parent_ok = series.upper() in str(p.parent).upper()
                if not parent_ok:
                    continue
        if needle and needle not in p.name.upper():
            continue
        paths.append(p)
    return paths


def settings_from_json_file(path: Path | str) -> Dict[str, Any]:
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, dict):
        raise ValueError("settings JSON must be an object")
    return monitor_settings_from_row(raw)


def run_tail_monitor_replay(
    packages: Iterable[Path | str | CyclePackage],
    settings: Mapping[str, Any],
) -> Tuple[List[TailCycleResult], Dict[str, Any]]:
    results = [replay_tail_package(p, settings) for p in packages]
    return results, summarize_tail_results(results)
