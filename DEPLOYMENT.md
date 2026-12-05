# SEO Master Pro — Deployment and API

## Runtime
- FastAPI frontend: `/`
- Health check: `GET /api/health`
- Docker port: `$PORT` (default 8000)
- Render Blueprint: `render.yaml`

## Public URL-only backlink lookup

`GET /api/backlinks/lookup?url=example.com`

No visitor login, private passcode, API key or CSV file is required. The website owner must configure these server-side Render Environment variables:
- `DATAFORSEO_LOGIN`
- `DATAFORSEO_PASSWORD`

Visitors only paste a URL. DataForSEO credentials are used by the FastAPI backend and are never sent to the browser.

The endpoint calls:
- `POST /v3/backlinks/summary/live` with `backlinks_status_type=live`.
- `POST /v3/backlinks/timeseries_new_lost_summary/live` with `group_range=day` for the current UTC day and two preceding days.

Response metrics:
- `total_live_backlinks`: current live backlinks in the provider's index.
- `referring_domains`, `referring_pages`.
- `new_backlinks_today`, `lost_backlinks_today`.
- `new_referring_domains_today`, `lost_referring_domains_today`.
- `daily_data_available_today`, `daily_date_utc`.
- `request_cost_usd`: combined provider-reported cost for the two calls.

Daily new backlinks are links first detected by the provider on that UTC day, not confirmed publication timestamps. The current day's row may not be ready; missing data is returned as null and shown as “Not reported yet,” never as zero.

### Public usage guardrails

Each visitor lookup can incur provider charges. The actual provider-reported cost is displayed. The public route defaults to 5 checks per client IP per hour and 50 checks across the service per UTC day. Configure `BACKLINK_PER_IP_PER_HOUR` and `BACKLINK_GLOBAL_PER_DAY` in Render Environment to change these limits. Because they are in memory, the limits reset when the service restarts; use a shared quota store for stricter production billing protection.

Provider pricing: https://dataforseo.com/pricing/backlinks/backlinks

Official docs:
- https://docs.dataforseo.com/v3/backlinks/summary/live/
- https://docs.dataforseo.com/v3/backlinks/timeseries_new_lost_summary/live/

## Free alternative

`GET /api/backlinks/opensource?url=example.com` is retained for OpenPageScore / Common Crawl domain-level referring-domain data only.

## Other features
- Google Autocomplete keyword suggestions.
- On-page SEO checklist.
- Competitor page inspection.
- Saved research in SQLite.
- CSV keyword export.
- Google Trends links.

## Free hosting caveat
Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite saved research can be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable research history.
