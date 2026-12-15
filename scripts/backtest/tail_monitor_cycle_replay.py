#!/usr/bin/env python3
"""
Replay sealed cycle packages as currently deployed Upper / Lower Tail monitors.

Mirrors live agents (rail GTC place for UT; dual-rest maker fill for LT), not the
research exact-cent / cum≥N oracles.

Examples:

  # BTC Upper Tail like mon_0001_10073 over Nov 5 ET packages
  python3 scripts/backtest/tail_monitor_cycle_replay.py \\
    --packages-root backend/data/historical_data/backtesting_data/KXBTC15M \\
    --day 2026-11-05 --series KXBTC15M \\
    --settings-json '{"strategy":"Upper Tail","symbol":"BTC","min_time":0,"max_time":900,"min_ask":0.99,"max_ask":0.99,"total_position":1}'

  # Same for Lower Tail (10074)
  python3 scripts/backtest/tail_monitor_cycle_replay.py \\
    --packages-root backend/data/historical_data/backtesting_data/KXBTC15M \\
    --day 2026-11-05 --series KXBTC15M \\
    --settings-json '{"strategy":"Lower Tail","symbol":"BTC","min_time":0,"max_time":900,"min_ask":0.01,"max_ask":0.01,"total_position":1}'

  # Load criteria from a JSON file exported from monitor_list
  python3 scripts/backtest/tail_monitor_cycle_replay.py \\
    --package path/to/TICKER.tar.xz --settings-file mon_10073.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.util.cycle_replay.tail_monitor_replay import (
    discover_packages,
    monitor_settings_from_row,
    run_tail_monitor_replay,
    settings_from_json_file,
)


# Deployed user_0001 live Tail monitors (prod snapshot 2026-11-06). Override with --settings-*.
DEPLOYED_PRESETS: Dict[str, Dict[str, Any]] = {
    "10073": {
        "id": 10073,
        "name": "mon_0001_10073",
        "symbol": "BTC",
        "strategy": "Upper Tail",
        "min_time": 0,
        "max_time": 900,
        "min_ask": 0.99,
        "max_ask": 0.99,
        "total_position": 1,
        "stop_loss_price": 0.0,
        "trigger_mode": "orderbook",
    },
    "10074": {
        "id": 10074,
        "name": "mon_0001_10074",
        "symbol": "BTC",
        "strategy": "Lower Tail",
        "min_time": 0,
        "max_time": 900,
        "min_ask": 0.01,
        "max_ask": 0.01,
        "total_position": 1,
        "stop_loss_price": 0.0,
    },
    "10075": {
        "id": 10075,
        "name": "mon_0001_10075",
        "symbol": "ETH",
        "strategy": "Upper Tail",
        "min_time": 0,
        "max_time": 900,
        "min_ask": 0.99,
        "max_ask": 0.99,
        "total_position": 1,
        "stop_loss_price": 0.0,
        "trigger_mode": "orderbook",
    },
    "10076": {
        "id": 10076,
        "name": "mon_0001_10076",
        "symbol": "ETH",
        "strategy": "Lower Tail",
        "min_time": 0,
        "max_time": 900,
        "min_ask": 0.01,
        "max_ask": 0.01,
        "total_position": 1,
        "stop_loss_price": 0.0,
    },
}


def _load_settings(args: argparse.Namespace) -> Dict[str, Any]:
    if args.settings_file:
        return settings_from_json_file(args.settings_file)
    if args.settings_json:
        raw = json.loads(args.settings_json)
        if not isinstance(raw, dict):
            raise SystemExit("--settings-json must be an object")
        return monitor_settings_from_row(raw)
    if args.monitor_preset:
        key = str(args.monitor_preset).strip()
        if key not in DEPLOYED_PRESETS:
            known = ", ".join(sorted(DEPLOYED_PRESETS))
            raise SystemExit(f"Unknown --monitor-preset {key!r}; known: {known}")
        return monitor_settings_from_row(DEPLOYED_PRESETS[key])
    raise SystemExit("Provide --monitor-preset, --settings-json, or --settings-file")


def _packages(args: argparse.Namespace) -> List[Path]:
    found: List[Path] = []
    for p in args.package or []:
        found.append(Path(p))
    if args.packages_root:
        found.extend(
            discover_packages(
                Path(args.packages_root),
                series=args.series,
                day_et=args.day,
            )
        )
    # de-dupe preserve order
    out: List[Path] = []
    seen = set()
    for p in found:
        rp = p.expanduser().resolve()
        if rp in seen:
            continue
        seen.add(rp)
        out.append(rp)
    if not out:
        raise SystemExit("No packages found")
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--package", action="append", default=[], help="One package path (repeatable)")
    ap.add_argument("--packages-root", help="Directory tree of sealed .tar.xz packages")
    ap.add_argument("--series", help="Filter e.g. KXBTC15M / KXETH15M")
    ap.add_argument("--day", help="Eastern calendar day YYYY-MM-DD (ticker token filter)")
    ap.add_argument("--monitor-preset", help="Deployed monitor id preset: 10073, 10074, 10075, 10076")
    ap.add_argument("--settings-json", help="Monitor criteria JSON object")
    ap.add_argument("--settings-file", help="Path to monitor criteria JSON")
    ap.add_argument(
        "--fill-model",
        choices=("at_limit", "tape_first", "maker_queue"),
        help="Override fill model (UT default at_limit; LT default tape_first; "
        "maker_queue = join behind opening depth, stricter than live LT)",
    )
    ap.add_argument("--json-out", help="Write full per-cycle JSON to this path")
    ap.add_argument("--show-cycles", action="store_true", help="Print one line per cycle")
    args = ap.parse_args(argv)

    settings = _load_settings(args)
    if args.fill_model:
        settings["fill_model"] = args.fill_model
    packages = _packages(args)
    results, summary = run_tail_monitor_replay(packages, settings)

    payload = {
        "settings": settings,
        "summary": summary,
        "cycles": [r.to_dict() for r in results],
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2, default=str))
        print(f"wrote {args.json_out}")

    s = summary
    print(
        f"strategy={settings.get('strategy')} symbol={settings.get('symbol')} "
        f"L={settings.get('limit_px')} size={settings.get('total_position')} "
        f"window={settings.get('min_time')}-{settings.get('max_time')} "
        f"mode={settings.get('trigger_mode')}"
    )
    wr = f"{s['win_rate_pct']:.1f}%" if s["win_rate_pct"] is not None else "n/a"
    print(
        f"cycles={s['cycles']} participated={s['participated']} "
        f"participation={s['participation_pct']:.1f}% "
        f"W={s['wins']} L={s['losses']} WR={wr} "
        f"pnl={s['pnl_sum']:+.4f}"
    )
    if s.get("skip_reasons"):
        print(f"skips={s['skip_reasons']}")
    if args.show_cycles:
        for r in results:
            if r.participated:
                print(
                    f"  FILL {r.market_ticker} side={r.side} ttc={r.entry_ttc} "
                    f"wl={r.win_loss} pnl={r.pnl:+.4f} entry={r.entry_ts}"
                )
            else:
                print(f"  SKIP {r.market_ticker} reason={r.skip_reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
