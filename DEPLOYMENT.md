# SEO Master Pro — Deployment and API

## Runtime

FastAPI serves the frontend at `/` and JSON APIs under `/api`.
- Docker runtime: `Dockerfile`
- Port: `$PORT` (defaults to 8000)
- Health check: `GET /api/health`
- Render Blueprint: `render.yaml`

## URL-only backlink checker

`GET /api/backlinks/lookup?url=example.com&limit=100`

- Accepts a domain, host or full URL.
- No API key or ownership verification is required.
- Returns OpenPageScore, Common Crawl PageRank Score, Crawl Priority, referring-domain count and a list of referring domains.
- Results are read from the free OpenPageScore API and cached by SEO Master Pro for six hours.

### Source limitations

OpenPageScore's graph is built from Common Crawl and refreshed quarterly. Its links endpoint returns domain-to-domain connections, not source-page URLs, target-page URLs or anchor text. It is a partial open-web sample and will generally show fewer referring domains than commercial crawlers. OpenPageScore is not Google's PageRank and its OpenPageScore is not Ahrefs Domain Rating.

Source documentation:
- https://openpagescore.com/api
- https://openpagescore.com/methodology
- https://openpagescore.com/terms

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export of keyword research from the browser.
- Google Trends exploration links.

Monthly search volume, CPC and true keyword difficulty require an authorized keyword-data provider. The free autocomplete endpoint does not provide those metrics.

## Free hosting caveat

Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite saved research can be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable saved reports.
