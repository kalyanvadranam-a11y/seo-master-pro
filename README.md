# SEO Master Pro

SEO keyword research, website audit and live backlink research workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Live Backlink Checker (DataForSEO)

The Backlink Checker accepts a domain, subdomain or page URL and retrieves:
- Total live backlinks.
- Referring domains and referring pages.
- New backlinks detected in the current UTC day.
- Lost backlinks detected in the current UTC day.
- New/lost referring domains for the current UTC day.
- Actual API cost returned by DataForSEO for each check.

### Required provider setup

The live checker requires a DataForSEO account and API credentials. Create an account at https://app.dataforseo.com/ and open API Access to obtain the API login and password. The provider advertises a small trial credit; requests after the credit is used are billed pay-as-you-go. Check current pricing before enabling it: https://dataforseo.com/pricing/backlinks/backlinks

In Render, open the `seo-master-pro` service → **Environment** and add:
- `DATAFORSEO_LOGIN`
- `DATAFORSEO_PASSWORD`
- `BACKLINK_ACCESS_KEY` (a private passcode you create for your SEO Master Pro workspace)

Set the values to the API login/password from DataForSEO (not the normal website sign-in password). The DataForSEO credentials stay in server-side environment variables and are not placed in the browser or committed to GitHub. The workspace passcode is required by the public API route to reduce the risk of visitors consuming your paid API balance. Enter it in Backlink Checker; optionally save it only in your own browser.

### Meaning of “new backlinks today”

DataForSEO's daily time series reports backlinks its crawler/index first detected during each UTC day. This is a provider-discovery date, not proof that the site owner published the link on that date. The current day's data may not be available immediately; when it is missing, the UI displays “Not reported yet,” not zero.

The total backlink count is the provider's current **live** index count. Counts can differ from Ahrefs, Semrush and other crawlers because their indexes and link-status rules differ.

The checker makes two paid provider calls per lookup: live summary and daily new/lost time series. The actual provider-reported charge for each response is displayed in the results.

## Free public link-graph alternative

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
