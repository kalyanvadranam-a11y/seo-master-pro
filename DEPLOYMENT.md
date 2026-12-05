# SEO Master Pro — Deployment and API

## Runtime
- FastAPI frontend: `/`
- Health check: `GET /api/health`
- Docker port: `$PORT` (default 8000)
- Render Blueprint: `render.yaml`

## Live backlink lookup

`GET /api/backlinks/lookup?url=example.com`

Requires server-side environment variables:
- `DATAFORSEO_LOGIN`
- `DATAFORSEO_PASSWORD`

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

Provider pricing is pay-as-you-go. Every user-initiated lookup can incur charges. The app returns and displays the provider's actual reported cost. Do not publish the API login/password in the repository or browser: configure them only in Render Environment.

Official docs:
- https://docs.dataforseo.com/v3/backlinks/summary/live/
- https://docs.dataforseo.com/v3/backlinks/timeseries_new_lost_summary/live/
- https://dataforseo.com/pricing/backlinks/backlinks

## Free alternative

`GET /api/backlinks/opensource?url=example.com` is retained for OpenPageScore / Common Crawl domain-level referring-domain data only. It cannot provide total page-level backlinks or daily new/lost counts.

## Other features
- Google Autocomplete keyword suggestions.
- On-page SEO checklist.
- Competitor page inspection.
- Saved research in SQLite.
- CSV keyword export.
- Google Trends links.

## Free hosting caveat
Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite saved research can be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable research history.
