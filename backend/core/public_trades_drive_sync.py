"""Public-trades tape refresh + tail cycle/rolling score (hourly).

Default wake is **incremental**: last ``hours_back`` of tickers merged into day
CSVs, bulk market-result refresh, PG score/rolling. Every wake then moves
closed day CSVs to Drive as daily ``tar.xz`` archives and deletes the local
copies once Drive confirms them. Archive mode (opt-in) does full-day catchup.

Does not touch Redis, monitors, tenant DML, or the live ingest path.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from backend.core.cycle_gdrive_upload import (
    gdrive_upload_enabled,
    resolve_gdrive_oauth_paths,
    upload_cycle_packages,
)
from backend.core.cycle_packager import month_folder, package_root

log = logging.getLogger("public_trades_drive_sync")

EST = ZoneInfo("America/New_York")

DEFAULT_SERIES: tuple[str, ...] = (
    "KXBTC15M",
    "KXETH15M",
    "KXSOL15M",
    "KXXRP15M",
    "KXGOLD15M",
    "KXSILVER15M",
    "KXWTI15M",
)

_REPO = Path(__file__).resolve().parents[2]
TRADES_DIR = _REPO / "backend" / "data" / "historical_data" / "kalshi_public_trades"


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        raw = os.getenv(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return default


def et_today() -> date:
    return datetime.now(EST).date()


def interval_sec() -> float:
    try:
        return max(300.0, float(_env_first("PUBLIC_TRADES_DRIVE_SYNC_INTERVAL_SEC", default="3600")))
    except (TypeError, ValueError):
        return 3600.0


def lookback_days() -> int:
    """Archive-mode calendar days to force-refresh (full day CSVs).

    Default **2**. Hourly incremental mode does **not** use this — see ``hours_back``.
    """
    try:
        return max(1, int(_env_first("PUBLIC_TRADES_DRIVE_SYNC_LOOKBACK_DAYS", default="2")))
    except (TypeError, ValueError):
        return 2


def hours_back() -> float:
    """Incremental hourly window: previous hour + short safety net (default 2h)."""
    try:
        return max(0.5, float(_env_first("PUBLIC_TRADES_DRIVE_SYNC_HOURS_BACK", default="2")))
    except (TypeError, ValueError):
        return 2.0


def pull_workers() -> int:
    """Per-day Kalshi pull concurrency. Keep low on prod (default 1 for incremental)."""
    try:
        return max(1, min(4, int(_env_first("PUBLIC_TRADES_DRIVE_SYNC_WORKERS", default="1"))))
    except (TypeError, ValueError):
        return 1


def min_idle_sec() -> float:
    """Floor sleep after a wake so overruns cannot tight-loop (default 300s)."""
    try:
        return max(60.0, float(_env_first("PUBLIC_TRADES_DRIVE_SYNC_MIN_IDLE_SEC", default="300")))
    except (TypeError, ValueError):
        return 300.0


def archive_mode_enabled() -> bool:
    """Full day catchup before the daily Drive move (opt-in; heavy)."""
    raw = _env_first("PUBLIC_TRADES_DRIVE_SYNC_ARCHIVE", default="").lower()
    return raw in ("1", "true", "yes", "on")


def keep_local_days() -> int:
    """Eastern calendar days of day CSVs kept on disk (default 2: today + yesterday)."""
    try:
        return max(1, int(_env_first("PUBLIC_TRADES_KEEP_LOCAL_DAYS", default="2")))
    except (TypeError, ValueError):
        return 2


def max_moves_per_wake() -> int:
    """Cap on daily archives moved per hourly wake so a backlog drains gradually."""
    try:
        return max(1, int(_env_first("PUBLIC_TRADES_MAX_MOVES_PER_WAKE", default="14")))
    except (TypeError, ValueError):
        return 14


def sync_enabled() -> bool:
    raw = _env_first("PUBLIC_TRADES_DRIVE_SYNC", default="").lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    # Auto-on when Drive OAuth is present (same pattern as cycle packages).
    return gdrive_upload_enabled()


def series_list(override: Optional[Sequence[str]] = None) -> list[str]:
    if override:
        return [str(s).strip().upper() for s in override if str(s).strip()]
    raw = _env_first("PUBLIC_TRADES_DRIVE_SYNC_SERIES", default="")
    if raw:
        return [p.strip().upper() for p in raw.split(",") if p.strip()]
    return list(DEFAULT_SERIES)


def _python() -> str:
    venv = _REPO / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else sys.executable


def _run(argv: list[str], *, label: str) -> int:
    log.info("RUN %s: %s", label, " ".join(argv))
    t0 = time.time()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO)
    proc = subprocess.run(argv, cwd=str(_REPO), env=env)
    log.info("DONE %s rc=%s elapsed=%.1fs", label, proc.returncode, time.time() - t0)
    return int(proc.returncode)


def day_csv_path(series: str, day: date) -> Path:
    return TRADES_DIR / f"{series}_public_trades_{day.isoformat()}_et.csv"


def _parse_created_time_utc(raw: object) -> Optional[datetime]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # Same Kalshi 5-digit fraction normalization as tail_backtest_cycles.
    from backend.core.tail_backtest_cycles import _normalize_iso_fractional_seconds

    s = _normalize_iso_fractional_seconds(s)
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _last_trade_created_utc(path: Path) -> Optional[datetime]:
    """Last ``created_time`` in a day CSV (scan tail; files can be hundreds of MB)."""
    if not path.is_file() or path.stat().st_size <= 0:
        return None
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 256_000))
            chunk = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    last: Optional[datetime] = None
    for line in chunk.splitlines():
        if not line or line.startswith("trade_id"):
            continue
        parts = line.split(",")
        if len(parts) < 3:
            continue
        ts = _parse_created_time_utc(parts[2])
        if ts is not None:
            last = ts
    return last


def day_csv_incomplete(path: Path, day: date, *, today: date) -> bool:
    """True if a closed day's CSV ends before the last 15m settlement (~23:45 ET)."""
    if day >= today:
        return False
    if not path.is_file() or path.stat().st_size <= 0:
        return True
    last = _last_trade_created_utc(path)
    if last is None:
        return True
    day_end = datetime(day.year, day.month, day.day, 23, 45, tzinfo=EST).astimezone(
        timezone.utc
    )
    # Allow small API lag; truncated files (e.g. ending ~03:50Z vs ~04:45Z) fail this.
    return last < (day_end - timedelta(minutes=20))


def day_archive_path(series: str, day: date) -> Path:
    mid = datetime(day.year, day.month, day.day, 12, 0, tzinfo=EST)
    year_s, month_s = month_folder(mid)
    out_dir = package_root() / series / year_s / month_s
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{series}_public_trades_{day.isoformat()}_et.tar.xz"


def pull_day(
    series: str,
    day: date,
    *,
    force: bool,
    workers: int,
    hours_back: float | None = None,
) -> int:
    argv = [
        _python(),
        "scripts/backtest/pull_kxbtc15m_public_trades_day_csv.py",
        "--date",
        day.isoformat(),
        "--series",
        series,
        "--workers",
        str(workers),
    ]
    if hours_back is not None:
        argv.extend(["--hours-back", str(hours_back)])
    elif force:
        argv.append("--force-refresh")
    label = f"trades:{series}:{day.isoformat()}"
    if hours_back is not None:
        label += f":h{hours_back:g}"
    elif force:
        label += "F"
    return _run(argv, label=label)


def refresh_market_results_bulk_only(series: str) -> list[str]:
    """Update settlement cache only (no month CSV export) — hourly path."""
    failed: list[str] = []
    rc = _run(
        [
            _python(),
            "scripts/backtest/fetch_kxbtc15m_market_results_bulk.py",
            "--series",
            series,
        ],
        label=f"results_bulk:{series}",
    )
    if rc != 0:
        failed.append(f"results_bulk:{series}:rc={rc}")
    return failed


def _write_tar_xz(out_path: Path, members: Sequence[tuple[str, Path | bytes]]) -> None:
    """Write a ``.tar.xz`` atomically, using the xz CLI for threaded compression."""
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.unlink(missing_ok=True)

    def _add_all(tar: tarfile.TarFile) -> None:
        for name, src in members:
            if isinstance(src, bytes):
                info = tarfile.TarInfo(name=name)
                info.size = len(src)
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(src))
            else:
                tar.add(src, arcname=name)

    xz = shutil.which("xz")
    try:
        if xz:
            with tmp.open("wb") as fh:
                proc = subprocess.Popen(
                    [xz, "-0", "-T2", "-c"], stdin=subprocess.PIPE, stdout=fh
                )
                try:
                    with tarfile.open(fileobj=proc.stdin, mode="w|") as tar:
                        _add_all(tar)
                finally:
                    proc.stdin.close()
                    rc = proc.wait()
                if rc != 0:
                    raise RuntimeError(f"xz exited {rc} for {out_path}")
        else:
            with tarfile.open(tmp, "w:xz", preset=0) as tar:
                _add_all(tar)
        with tarfile.open(tmp, "r|xz") as tar:
            got = [m.name for m in tar]
        if got != [n for n, _ in members]:
            raise RuntimeError(f"archive member mismatch for {out_path}: {got}")
        tmp.replace(out_path)
    finally:
        tmp.unlink(missing_ok=True)


def package_day(series: str, day: date) -> Optional[Path]:
    """Build the daily tar.xz for one day CSV. Returns path or None if no CSV."""
    csv_path = day_csv_path(series, day)
    if not csv_path.is_file() or csv_path.stat().st_size <= 0:
        return None
    out_path = day_archive_path(series, day)
    manifest = {
        "series": series,
        "day": day.isoformat(),
        "members": [{"name": csv_path.name, "bytes": csv_path.stat().st_size}],
    }
    _write_tar_xz(
        out_path,
        [
            (csv_path.name, csv_path),
            (
                f"{series}_public_trades_{day.isoformat()}_manifest.json",
                (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
            ),
        ],
    )
    log.info("wrote %s bytes=%s", out_path, out_path.stat().st_size)
    return out_path


def local_day_csvs(series: Sequence[str]) -> list[tuple[str, date]]:
    """(series, day) for every non-empty day CSV on disk, oldest first."""
    found: list[tuple[str, date]] = []
    for ser in series:
        prefix = f"{ser}_public_trades_"
        for p in TRADES_DIR.glob(f"{prefix}*_et.csv"):
            mid = p.name[len(prefix) : -len("_et.csv")]
            if len(mid) != 10:
                continue
            try:
                d = date.fromisoformat(mid)
            except ValueError:
                continue
            if p.stat().st_size > 0:
                found.append((ser, d))
    return sorted(found, key=lambda x: (x[1], x[0]))


def days_due_for_move(
    series: Sequence[str], *, keep_days: Optional[int] = None, today: Optional[date] = None
) -> list[tuple[str, date]]:
    today = today or et_today()
    keep = keep_local_days() if keep_days is None else max(1, keep_days)
    cutoff = today - timedelta(days=keep - 1)
    return [(s, d) for s, d in local_day_csvs(series) if d < cutoff]


def flush_stale_pull_caches(series: Sequence[str], *, today: Optional[date] = None) -> int:
    """Drop per-ticker pull caches for closed days that already have a day CSV."""
    today = today or et_today()
    removed = 0
    for ser in series:
        pat = re.compile(rf"\.cache_{re.escape(ser)}_(\d{{4}}-\d{{2}}-\d{{2}})$")
        for c in TRADES_DIR.glob(f".cache_{ser}_*"):
            m = pat.match(c.name)
            if not m or not c.is_dir():
                continue
            d = date.fromisoformat(m.group(1))
            csv_path = day_csv_path(ser, d)
            if d < today and csv_path.is_file() and csv_path.stat().st_size > 0:
                shutil.rmtree(c, ignore_errors=True)
                removed += 1
    return removed


def move_day_to_drive(series: str, day: date, *, dry_run: bool = False) -> bool:
    """Archive one day CSV to Drive and delete it locally after a verified upload."""
    csv_path = day_csv_path(series, day)
    if dry_run:
        log.info("DRY_RUN move %s", csv_path)
        return True
    if not gdrive_upload_enabled():
        client, token = resolve_gdrive_oauth_paths()
        log.error("Drive upload disabled or missing OAuth (client=%s token=%s)", client, token)
        return False
    before = csv_path.stat()
    archive = package_day(series, day)
    if archive is None:
        return True
    ok = upload_cycle_packages([archive], preserve_existing=True, timeout_sec=1800)
    if not ok or archive.exists():
        # The CSV is still here; the next wake rebuilds the archive.
        archive.unlink(missing_ok=True)
        return False
    after = csv_path.stat()
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        log.warning("%s changed during archive; keeping local copy", csv_path)
        return False
    csv_path.unlink()
    shutil.rmtree(TRADES_DIR / f".cache_{series}_{day.isoformat()}", ignore_errors=True)
    log.info("moved %s %s to Drive and removed local CSV", series, day.isoformat())
    return True


def move_closed_days(
    series: Sequence[str],
    *,
    keep_days: Optional[int] = None,
    limit: Optional[int] = None,
    score: bool = True,
    dry_run: bool = False,
) -> tuple[int, list[str]]:
    """Score then move closed day CSVs to Drive. Returns (moved, failures)."""
    due = days_due_for_move(series, keep_days=keep_days)
    if limit is not None:
        due = due[:limit]
    if not due:
        return 0, []
    moved = 0
    failed: list[str] = []
    for ser, d in due:
        try:
            if score and not dry_run:
                from backend.core.tail_backtest_cycles import score_and_upsert_range

                _, score_failed = score_and_upsert_range([ser], d, d, root=TRADES_DIR)
                if score_failed:
                    failed.extend(score_failed)
                    continue
            if move_day_to_drive(ser, d, dry_run=dry_run):
                moved += 1
            else:
                failed.append(f"move:{ser}:{d.isoformat()}")
                break
        except Exception as e:
            log.exception("move failed %s %s", ser, d)
            failed.append(f"move:{ser}:{d.isoformat()}:{e}")
            break
    return moved, failed


def catchup_days(
    series: Sequence[str],
    *,
    lookback: int,
    workers: int,
    force_recent_days: int = 2,
    skip_trades: bool = False,
    skip_results: bool = False,
) -> list[str]:
    """Full-day catchup for the lookback window (archive mode)."""
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    today = et_today()
    start = today - timedelta(days=max(0, lookback - 1))
    force_cut = today - timedelta(days=max(0, force_recent_days - 1))
    failed: list[str] = []
    if not skip_trades:
        for ser in series:
            d = start
            while d <= today:
                path = day_csv_path(ser, d)
                exists = path.is_file()
                force = d >= force_cut
                truncated = exists and day_csv_incomplete(path, d, today=today)
                if force or not exists or truncated:
                    if truncated and not force:
                        log.warning("day CSV truncated — force re-pull %s %s", ser, d.isoformat())
                    rc = pull_day(ser, d, force=True, workers=workers)
                    if rc != 0:
                        failed.append(f"trades:{ser}:{d.isoformat()}:rc={rc}")
                d += timedelta(days=1)
    if not skip_results:
        for ser in series:
            failed.extend(refresh_market_results_bulk_only(ser))
    return failed


def score_cycles_enabled() -> bool:
    raw = _env_first("PUBLIC_TRADES_DRIVE_SYNC_SKIP_SCORE", default="").lower()
    return raw not in ("1", "true", "yes", "on")


def days_touched_by_hours_back(hb: float, *, now: Optional[datetime] = None) -> list[date]:
    """Eastern calendar days that intersect ``[now - hb, now]``."""
    now_et = now.astimezone(EST) if now is not None else datetime.now(EST)
    if now_et.tzinfo is None:
        now_et = now_et.replace(tzinfo=EST)
    start = (now_et - timedelta(hours=max(0.25, float(hb)))).date()
    end = now_et.date()
    out: list[date] = []
    d = start
    while d <= end:
        out.append(d)
        d += timedelta(days=1)
    return out


def run_hourly_incremental(
    series: Sequence[str],
    *,
    hb: float,
    workers: int,
    skip_trades: bool = False,
    skip_results: bool = False,
) -> tuple[list[str], int]:
    """
    Default wake: refresh only tickers in the recent hour window, bulk market
    results. The Drive move happens afterwards in ``run_once``.

    Returns ``(failures, score_lookback_days)``.
    """
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    days = days_touched_by_hours_back(hb)
    failed: list[str] = []
    log.info(
        "incremental hours_back=%s days=%s series=%s workers=%s",
        hb,
        [d.isoformat() for d in days],
        list(series),
        workers,
    )
    if not skip_trades:
        for ser in series:
            for d in days:
                rc = pull_day(ser, d, force=False, workers=workers, hours_back=hb)
                if rc != 0:
                    failed.append(f"trades:{ser}:{d.isoformat()}:h{hb:g}:rc={rc}")
    if not skip_results:
        for ser in series:
            failed.extend(refresh_market_results_bulk_only(ser))
    return failed, max(1, len(days))


def run_once(
    *,
    series: Optional[Sequence[str]] = None,
    lookback: Optional[int] = None,
    hours: Optional[float] = None,
    workers: Optional[int] = None,
    dry_run_upload: bool = False,
    skip_trades: bool = False,
    skip_results: bool = False,
    skip_package: bool = False,
    skip_upload: bool = False,
    skip_score: bool = False,
    backfill_local_months: bool = False,
    archive: Optional[bool] = None,
) -> int:
    """
    Default = incremental hourly (recent ``hours_back`` + score/rolling).

    Every mode ends by moving closed day CSVs to Drive and deleting them locally.
    Archive mode (``PUBLIC_TRADES_DRIVE_SYNC_ARCHIVE=1`` or ``archive=True``)
    does a full-day catchup first. ``backfill_local_months`` moves every closed
    day on disk in one pass.
    """
    ser = series_list(series)
    wk = workers if workers is not None else pull_workers()
    do_archive = archive if archive is not None else archive_mode_enabled()
    do_score = (not skip_score) and score_cycles_enabled()
    hb = hours if hours is not None else hours_back()
    lb = lookback if lookback is not None else lookback_days()
    failed: list[str] = []
    score_lb = lb
    mode = "archive" if (do_archive or backfill_local_months) else "incremental"

    log.info(
        "wake start mode=%s series=%s hours_back=%s lookback=%s workers=%s "
        "backfill_local=%s score=%s trades_dir=%s package_root=%s",
        mode,
        ser,
        hb,
        lb,
        wk,
        backfill_local_months,
        do_score,
        TRADES_DIR,
        package_root(),
    )

    if backfill_local_months:
        if not skip_results:
            for s in ser:
                failed.extend(refresh_market_results_bulk_only(s))
    elif do_archive:
        failed = catchup_days(
            ser,
            lookback=lb,
            workers=wk,
            skip_trades=skip_trades,
            skip_results=skip_results,
        )
    else:
        failed, score_lb = run_hourly_incremental(
            ser,
            hb=hb,
            workers=wk,
            skip_trades=skip_trades,
            skip_results=skip_results,
        )

    scored = 0
    rolling = 0
    if do_score:
        from backend.core.tail_backtest_cycles import score_lookback_for_sync
        from backend.core.tail_backtest_rolling_rates import (
            refresh_rolling_rates_after_score,
        )

        try:
            scored, score_failed = score_lookback_for_sync(
                ser, lookback_days=score_lb, root=TRADES_DIR
            )
            failed.extend(score_failed)
            log.info("tail_backtest_cycles upserted=%s", scored)
        except Exception as e:
            log.exception("tail_backtest_cycles scoring failed")
            failed.append(f"score:fatal:{e}")
        try:
            # Keep current as_of (+ lookback days) 7/30/90 snapshots current.
            # Windows look back through whatever cycle history is already in PG.
            rolling, roll_failed = refresh_rolling_rates_after_score(
                ser, lookback_days=max(score_lb, 1)
            )
            failed.extend(roll_failed)
            log.info("tail_backtest_rolling_rates upserted=%s", rolling)
        except Exception as e:
            log.exception("tail_backtest_rolling_rates refresh failed")
            failed.append(f"rolling:fatal:{e}")

    moved = 0
    if not (skip_package or skip_upload):
        if not dry_run_upload:
            flushed = flush_stale_pull_caches(ser)
            if flushed:
                log.info("flushed %s stale pull cache dir(s)", flushed)
        moved, move_failed = move_closed_days(
            ser,
            keep_days=max(keep_local_days(), score_lb),
            limit=None if backfill_local_months else max_moves_per_wake(),
            score=do_score,
            dry_run=dry_run_upload,
        )
        failed.extend(move_failed)
    if failed:
        log.warning("failures=%s", failed)
    log.info(
        "wake done mode=%s moved=%s scored=%s rolling=%s failures=%s",
        mode,
        moved,
        scored,
        rolling,
        len(failed),
    )
    return 1 if failed else 0
