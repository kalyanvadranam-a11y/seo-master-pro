# SEO Master Pro — Deployment and API

## Runtime

FastAPI serves the frontend at `/` and JSON APIs under `/api`.
- Docker runtime: `Dockerfile`
- Port: `$PORT` (defaults to 8000)
- Health check: `GET /api/health`
- Render Blueprint: `render.yaml`

## Backlink Tracker — CSV import

The Backlink Tracker UI uses the CSV import endpoint:

`POST /api/backlinks/import`

The request is multipart form data:
- `site`: website domain or URL
- `file`: page-level backlink CSV
- `client_date`: browser-local date in `YYYY-MM-DD` format
- `client_month`: browser-local month in `YYYY-MM` format

CSV requirements:
- Maximum file size: 10 MB.
- Maximum rows: 100,000.
- Must include a source/referring-page URL column, for example “Linking page” or “Source URL”.
- A target URL column is used when available; otherwise the submitted website is used as the target.
- Optional “First seen” and “Last crawled” columns are used when present.

The first import for a domain creates a baseline. Subsequent imports compare unique source-page/target-page pairs against the preceding snapshot and report newly observed and no-longer-listed rows.

### Interpreting the metrics

- Newly detected means a link appeared in a later upload; it does not prove the exact date the link was created.
- A no-longer-listed row means it was absent from the newer CSV; it does not prove the page removed the link.
- “Last crawled” is a source-report crawl date, not a backlink-created date.
- Search Console exports and other providers can have different coverage. Results describe the uploaded report, not the entire web.

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export of keyword research from the browser.
- Google Trends exploration links.

Monthly search volume, CPC and true keyword difficulty require an authorized keyword-data provider. The free autocomplete endpoint does not provide those metrics.

## Free hosting caveat

Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite import history may be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable tracking.
