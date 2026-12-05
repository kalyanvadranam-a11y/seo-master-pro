# SEO Master Pro — Deployment and API

## Runtime

FastAPI serves the frontend at `/` and JSON APIs under `/api`.
- Docker runtime: `Dockerfile`
- Port: `$PORT` (defaults to 8000)
- Health check: `GET /api/health`
- Render Blueprint: `render.yaml`

## Direct backlink lookup (recommended)

The Backlink Tracker can fetch link information directly from a pasted website URL using Bing Webmaster Tools.

### One-time setup

1. Add the website to Bing Webmaster Tools and verify ownership: https://www.bing.com/webmasters/
2. Open **Settings → API Access → Generate API Key**.
3. Paste the site's URL and API key in SEO Master Pro → Backlink Tracker.
4. Optionally save the key in browser local storage for future scans.

The key is supplied by the browser with each scan and is not persisted by the FastAPI service in SQLite. A key can only query sites available in the corresponding verified Bing Webmaster Tools account.

### Scan endpoint

`POST /api/backlinks/bing/scan`

JSON body:
```json
{
  "site_url": "https://example.com/",
  "api_key": "YOUR_BING_WEBMASTER_API_KEY",
  "client_date": "2026-12-05",
  "client_month": "2026-12"
}
```

The scan requests link counts and link details from Bing Webmaster Tools, stores a snapshot and compares it with the most recent earlier complete scan. Response coverage can be partial when the source API provides only a subset of details. Incomplete scans are not treated as proof that omitted links were lost.

### Interpreting the metrics

- Total links and referring pages are based on the Bing API result set and its reported counts.
- Referring domains are unique source hosts in the returned link-detail sample.
- Newly detected today/month are links first seen by this tracker on a scan in the browser's local calendar day/month. They are not verified creation timestamps.
- Lost/no-longer-listed links are only compared against a previous complete scan.
- Bing's link-detail response does not supply actual link-created or last-crawled dates; those fields are labelled unavailable.

Bing's link index is not a complete view of all links on the web. Google Search Console does not expose its Links report through the Search Console API. Direct URL scans are for properties verified in the user's Bing Webmaster Tools account, not arbitrary competitor domains.

## Optional CSV import

A page-level backlink CSV export can still be uploaded as a second data source. The first upload creates a baseline; later uploads detect newly observed and no-longer-listed rows. Date metrics represent observation by this tracker unless the provider supplies reliable dates.

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export from the browser.
- Google Trends exploration links.

Monthly search volume, CPC and true keyword difficulty require an authorized keyword-data provider. The free autocomplete endpoint does not provide those metrics.

## Free hosting caveat

Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite scan history may be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable tracking.
