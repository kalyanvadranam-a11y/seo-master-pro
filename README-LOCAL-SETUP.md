# SEO Master Pro — Local Setup

## Windows 10/11
1. Install Python 3.10 or newer from https://www.python.org/downloads/ and enable Add Python to PATH.
2. Download this repository as a ZIP and extract it.
3. Run `start.bat` from the project folder.
4. Open http://127.0.0.1:8000 in your browser.
5. Keep the terminal open while using the app.

## Features
- Keyword suggestions from Google Autocomplete with country and language options.
- Rule-based on-page audit of public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export from the browser.
- Google Trends explore links.

## Data limitations
Autocomplete suggestions are not complete search-volume data. Google does not provide unrestricted free monthly volume, CPC or keyword difficulty through this endpoint. These fields are intentionally shown as unavailable rather than fabricated. The audit score is a checklist heuristic, not a Google ranking signal.

## Production note
Before using for multiple public users, add authentication, per-user data isolation, rate limiting, robust SSRF/network egress protection, logging and backups. The bundled SQLite database is local to the host. On free ephemeral hosting, saved records can be lost across restarts/redeploys unless a persistent disk or managed database is configured.
