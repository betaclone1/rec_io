#!/usr/bin/env python3
"""
Move a month of local public-trade day CSVs to Drive BACKTESTING_DATA as daily
.tar.xz archives. Each local CSV is deleted once Drive confirms its archive.

Layout:
  backtesting_data/KXBTC15M/{YYYY}/{YYYY_MM_MON}/KXBTC15M_public_trades_{YYYY-MM-DD}_et.tar.xz

Example:
  .venv/bin/python3 scripts/backtest/package_month_public_trades_to_drive.py --year 2026 --month 9
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.core.public_trades_drive_sync import (  # noqa: E402
    days_due_for_move,
    move_day_to_drive,
    package_day,
)

SERIES = "KXBTC15M"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--month", type=int, required=True)
    ap.add_argument("--series", default=SERIES)
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--dry-run-upload", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)

    days = [
        d
        for _, d in days_due_for_move([args.series])
        if d.year == args.year and d.month == args.month
    ]
    if not days:
        print("ERROR: no closed day CSVs found to package", flush=True)
        return 1

    for d in days:
        if args.skip_upload:
            package_day(args.series, d)
            continue
        if not move_day_to_drive(args.series, d, dry_run=args.dry_run_upload):
            print(f"upload failed {args.series} {d}", flush=True)
            return 1
    print("SKIP_UPLOAD_DONE" if args.skip_upload else "DRIVE_UPLOAD_OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
