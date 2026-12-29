# Google API scripts (Drive, Docs, Sheets)

Use the same OAuth credentials as the gdrive MCP (`.cursor/gcp-oauth.keys.json`, `.cursor/gdrive-server-credentials.json`). **Write scope required** (drive; documents for Docs; spreadsheets for Sheets). Full setup: **.cursor/GOOGLE_DRIVE_MCP_SETUP.md**. **Canonical Drive read:** Use these scripts, not the G Drive MCP, for reliable access — see **docs/GDRIVE_ACCESS.md**.

**Enabled in GCP:** Drive API, Docs API, Sheets API (used by these scripts). Gmail API and Calendar API are enabled for future use.

## Read (search, read file, daily-briefing check)

- **search-drive.js** — Search Drive; same credentials as MCP.  
  `node scripts/gdrive/search-drive.js --folder "Cursor" "Cursor Notes"` → JSON array of `{ id, name, mimeType, parents }`.
- **read-file.js** — Read file by ID (Docs → text/plain, others as appropriate).  
  `node scripts/gdrive/read-file.js FILE_ID`
- **daily-briefing-drive-check.js** — One-shot for daily briefing: search Cursor Notes, read content, compare to `.cursor/archive/pm/daily_briefing_reviewed_drive.json`, update the log. Output: `{ "files": [{ "id", "name", "changed": boolean }], "error": null }`.  
  `node scripts/gdrive/daily-briefing-drive-check.js`

## Auth (write scope)

- **Server flow:** Run `node scripts/gdrive/create-doc.js auth` (leave running). Open the printed URL (or the one in `.cursor/gdrive-auth-url.txt`). After you allow access, the callback saves the token.
- **Paste code:** If the redirect hit “can’t be reached,” paste the full redirect URL:  
  `node scripts/gdrive/create-doc.js auth --code "localhost:3333/oauth2callback?code=4/0Afr..."`

Add scopes in GCP OAuth consent: `drive`, `documents`, `spreadsheets` (and re-run auth) so Docs and Sheets scripts work.

## Upload DB backups (Postgres dump → Drive)

Default Drive target (``eric@rec-io.com``): ``DATA / DB_BACKUPS``  
Folder ID: ``1yvZm4itVZGmDXlIu7qBeIFKbCTiITO3o`` (override with ``GDRIVE_DB_BACKUPS_FOLDER_ID``).

Create a local dump, then upload and prune to 14 files:

```bash
./scripts/backup/create_compressed_db_backup.sh
# last line of output is the .sql.gz path
node scripts/gdrive/upload-db-backup.js --file backup/db_backups/rec_io_db_backup_….sql.gz
# prune only / dry-run
node scripts/gdrive/upload-db-backup.js --prune-only --dry-run
```

Nightly cron runs this after the DO droplet snapshot — see ``docs/PRODUCTION_HOST.md``.

## Upload cycle packages (backtesting_data → Drive)

Default Drive target (``eric@rec-io.com``): ``DATA / HISTORICAL_DATA / BACKTESTING_DATA``  
Folder ID: ``1Jlhz57hSXMYe8Yr_GtIJsaXY0GAW6L1v`` (override with ``GDRIVE_BACKTESTING_DATA_FOLDER_ID``).

Mirrors local layout under that folder (e.g. ``KXBTC15M/2026/2026_07_JUL/*.tar.xz``). Creates missing subfolders. Skips uploads when a same-name file already has the same MD5. After a successful create, update, or skip, and once Drive's MD5 matches the local file, the local ``.tar.xz`` is removed so Drive holds the only copy. Pass ``--keep-local`` to leave the local file, or ``--preserve-existing`` to store a differing file beside the existing Drive copy.

The supervisor program ``cycle_packager`` calls this after each successful local package when credentials resolve (``CYCLE_GDRIVE_UPLOAD=1``; legacy ``BTC15M_CYCLE_GDRIVE_UPLOAD``). Each wake also retries any cycle package left on disk by an earlier failed move. Disable with ``CYCLE_GDRIVE_UPLOAD=0``.

## Public trades (daily archives → Drive)

Same Drive root (``BACKTESTING_DATA``). Layout:

```
{SERIES}/{YYYY}/{YYYY_MM_MON}/{SERIES}_public_trades_{YYYY-MM-DD}_et.tar.xz
```

Members: the day ``*_public_trades_*_et.csv`` and a manifest JSON. Older history (through November 2026) is stored as month bundles ``{SERIES}_public_trades_{YYYY-MM}_et.tar.xz``; days missing from or changed since those bundles are stored as daily archives.

Supervisor program ``public_trades_drive_sync`` (background only — not on the live trading path) wakes hourly: refresh the last ``PUBLIC_TRADES_DRIVE_SYNC_HOURS_BACK`` hours (default 2) of each series' day CSV, refresh market results, upsert exact-cent LT/UT rows into ``historical_data.*_tail_backtest_cycles``, then move closed day CSVs to Drive and delete them locally after the upload is verified. ``PUBLIC_TRADES_KEEP_LOCAL_DAYS`` (default 2: today and yesterday) sets how many days stay on disk, and ``PUBLIC_TRADES_MAX_MOVES_PER_WAKE`` (default 14) caps each wake. Env: ``PUBLIC_TRADES_DRIVE_SYNC`` (auto-on when OAuth present), ``PUBLIC_TRADES_DRIVE_SYNC_INTERVAL_SEC`` (default 3600), ``PUBLIC_TRADES_DRIVE_SYNC_SKIP_SCORE=1`` to skip PG scoring.

```bash
# One wake (dry-run upload)
PYTHONPATH=$(pwd) .venv/bin/python backend/public_trades_drive_sync.py --once --dry-run-upload

# Move every closed day CSV on disk to Drive
PYTHONPATH=$(pwd) .venv/bin/python backend/public_trades_drive_sync.py --once --backfill-local-months
```

```bash
# Preview
node scripts/gdrive/upload-backtesting-data.js --dry-run

# Upload all local .tar.xz packages
node scripts/gdrive/upload-backtesting-data.js

# Upload specific files only
node scripts/gdrive/upload-backtesting-data.js --file path/to/TICKER.tar.xz
```

Auth must be ``eric@rec-io.com`` (same ``.cursor/gdrive-server-credentials.json`` as other scripts).

## create-doc.js — Docs and plain text

From repo root. **Default: when the user asks for a "doc" or "document" on Drive, create a Google Doc** (do not use `--text-file`). Use `--text-file` only when they explicitly want a plain text file.

```bash
# Empty Doc in Cursor folder
node scripts/gdrive/create-doc.js --folder "Cursor" "My Doc"

# Google Doc with body (needs Google Docs API enabled in GCP)
node scripts/gdrive/create-doc.js --folder "Cursor" "My Doc" "First paragraph."

# Plain text file (use only when user explicitly wants .txt)
node scripts/gdrive/create-doc.js --text-file --folder "Cursor" "Notes" "Some text."

# By folder ID
node scripts/gdrive/create-doc.js --folder-id FOLDER_ID "Title"
```

With a body and no `--text-file`, the script creates a Google Doc if Docs API is enabled. Enable **Google Docs API** in GCP (APIs & Services → Library) for real Docs.

## create-account-history-sheet.js — Spreadsheet from DB

Creates a new Google Sheet in REC_IO/Cursor with the contents of `users.account_history_0001` (all columns, newest first). Requires **Sheets API** enabled and scope `https://www.googleapis.com/auth/spreadsheets`. Uses `export_account_history.py` (same folder) to export from PostgreSQL; ensure `.env` / DB_* or REC_DB_* are set.

```bash
node scripts/gdrive/create-account-history-sheet.js
```

Each run creates a **new** sheet named "account_history". To update an existing sheet, the script would need to be extended (e.g. accept a sheet ID and clear/rewrite).

## export_account_history.py

Exports `users.account_history_0001` to CSV on stdout. Used by create-account-history-sheet.js. Run from repo root with `PYTHONPATH` set; loads DB config from `.env` and `backend.core.config.database`.

## Delete

```bash
node scripts/gdrive/create-doc.js delete FILE_ID [FILE_ID ...]
```

## Env (optional)

`GDRIVE_OAUTH_PATH`, `GDRIVE_CREDENTIALS_PATH` — default to `<repo>/.cursor/gcp-oauth.keys.json` and `.cursor/gdrive-server-credentials.json`.

## Dependencies

`npm install` in this directory (adds `googleapis`). Python: project `backend` and `dotenv` for export_account_history.py.
