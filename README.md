# SEO Master Pro

SEO keyword research, website audit and live backlink research workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Public Backlink Checker — URL only

Visitors paste a domain, subdomain or page URL and click **Check backlinks**. No visitor account, passcode, private key, API key or CSV upload is required.

The checker calls DataForSEO from the server and shows:
- Total live backlinks.
- Referring domains and referring pages.
- New backlinks detected in the current UTC day.
- Lost backlinks detected in the current UTC day.
- New/lost referring domains for the current UTC day.
- Actual API cost returned by DataForSEO for each check.

### One-time owner setup (not shown to visitors)

The site owner must configure the DataForSEO API login and password as server-side Render Environment variables:
- `DATAFORSEO_LOGIN`
- `DATAFORSEO_PASSWORD`

Obtain the credentials from https://app.dataforseo.com/api-access. Never put them in the browser or GitHub. Visitors only enter a website URL.

### Cost and public-use limits

DataForSEO charges for Backlinks API requests and returned rows. Each lookup makes one live-summary call and one daily-timeseries call. The current provider-reported cost is displayed after the check. See https://dataforseo.com/pricing/backlinks/backlinks.

To limit unexpected charges, the public endpoint defaults to 5 checks per client IP per hour and 50 checks across the service per UTC day. These in-memory limits reset if the service restarts and are a basic guardrail, not a full production-grade quota system. You can adjust the defaults with Render Environment variables `BACKLINK_PER_IP_PER_HOUR` and `BACKLINK_GLOBAL_PER_DAY`.

### Meaning of “new backlinks today”

DataForSEO's daily time series reports backlinks its crawler/index first detected during each UTC day. This is a provider-discovery date, not proof that the website owner published the link on that date. The current day's data may not be available immediately; when it is missing, the UI displays “Not reported yet,” not zero.

The total backlink count is the provider's current **live** index count. Counts can differ from Ahrefs, Semrush and other crawlers because their indexes and link-status rules differ.

## Free alternative

`GET /api/backlinks/opensource?url=example.com` returns OpenPageScore / Common Crawl domain-level referring-domain data. It does not return individual backlink totals or daily link changes.

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export of keyword research from the browser.
- Google Trends exploration links.

Keyword autocomplete suggestions are search phrase ideas, not verified monthly search volume. Monthly volume, CPC and true keyword difficulty require an authorized data provider; the app does not invent these figures.

## Deployment

The repository includes `render.yaml` and a Dockerfile. The app serves the frontend at `/` and the health endpoint at `/api/health`.

## Free hosting note

Render Free services may sleep after inactivity and their local filesystem is ephemeral. SQLite saved research can be lost on restart or redeploy. For durable saved reports, configure persistent storage or use a managed PostgreSQL service.
