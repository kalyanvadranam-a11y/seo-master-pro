# SEO Master Pro — Deployment and API

## Runtime

FastAPI serves the frontend at `/` and JSON APIs under `/api`.
- Docker runtime: `Dockerfile`
- Port: `$PORT` (defaults to 8000)
- Health check: `GET /api/health`
- Render Blueprint: `render.yaml`

## URL-only backlink lookup

`GET /api/backlinks/lookup?url=example.com&limit=100`

No API key, CSV upload or site ownership verification is required. The response includes:
- `referring_domains_12_months`: distinct referring domains over the last four Common Crawl releases (~12 months).
- `referring_domains_latest_release`: distinct referring domains in the newest release.
- `referring_domains`: rows containing the referring domain, scores and `last_seen` release.
- `daily_counts_available=false`, `new_backlinks_today=null`, `individual_backlinks_total=null`.

### Important limits

OpenPageScore's graph is domain-level. One row means at least one connection between two domains; it is not a count of page-level hyperlinks. The source does not supply individual referring-page URLs, anchor text, a count of all individual backlinks, or daily link-created dates. The graph is refreshed quarterly from Common Crawl and is a sample of the web, not a complete commercial index. “Not available” means the source does not supply the metric, not zero.

Sources:
- https://openpagescore.com/api
- https://openpagescore.com/methodology

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export of keyword research from the browser.
- Google Trends exploration links.

Monthly search volume, CPC and true keyword difficulty require an authorized keyword-data provider.

## Free hosting caveat

Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite saved research can be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable saved reports.
