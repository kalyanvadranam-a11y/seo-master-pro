# SEO Master Pro — Deployment and API

## Runtime
- FastAPI frontend: `/`
- Health check: `GET /api/health`
- Provider status: `GET /api/providers/status`
- Docker port: `$PORT` (default 8000)
- Render Blueprint: `render.yaml`

## Free-first backlink prospect search

- `GET /api/backlink-prospects/direct?url=https://example.com&category=all&country=India`
- `GET /api/backlink-prospects/search?campaign_id=1&category=all`

The application uses public DuckDuckGo HTML/Lite search by default and falls back to a public Bing RSS search feed when DuckDuckGo is unavailable or challenged. It returns up to 10 potential sites, does not verify placements, and never publishes links automatically. Search limits are 20 requests per connection per rolling hour and 300 requests per service per UTC day. Results are best-effort and depend on public search-provider availability.

An owner may optionally configure `SERPAPI_API_KEY` in Render Environment to use structured Google organic results through SerpApi. The key must remain server-side. SerpApi usage is governed by the plan attached to that account key; it is not an unlimited free service.

## Public backlink overview

`GET /api/backlinks/lookup?url=example.com`

Uses OpenPageScore / Common Crawl domain-level link graph data. Referring-domain graph counts are not counts of every individual hyperlink. The free source does not provide a complete referring-page list or daily new/lost backlink events. Those unavailable values are returned as null rather than being invented.

`GET /api/backlinks/opensource?url=example.com` exposes the domain-level data directly.

## Verified-site backlink data

`POST /api/backlinks/bing/scan`

The Bing Webmaster JSON/HTTP API can return link details for a website verified in the Bing Webmaster account. The API key is supplied per request and is not written to the application database. Competitor data is not exposed through this private-site API.

Official docs: https://learn.microsoft.com/en-us/bingwebmaster/

## Keyword research

`GET /api/keywords?q=example&country=in&language=en`

Uses Google Autocomplete for suggested phrases. These are keyword ideas, not monthly search-volume or CPC measurements. Google Search Console analytics requires owner authorization to a verified property; it is not represented as public keyword-volume data here.

## Other features
- On-page SEO checklist.
- Competitor page inspection.
- Saved research in SQLite.
- CSV keyword export.
- Google Trends exploration links.

## Free hosting caveat
Render Free services may spin down after inactivity and use an ephemeral filesystem. SQLite saved research can be lost after restart or redeploy. Use persistent storage or managed PostgreSQL for durable research history.
