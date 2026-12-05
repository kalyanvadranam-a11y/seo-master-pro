# SEO Master Pro — deployment and features

The service is a FastAPI application that serves the frontend at `/` and JSON APIs under `/api`.

## Docker / Render
- Runtime: Docker
- Dockerfile: `Dockerfile`
- App listens on `0.0.0.0:$PORT` (default 8000)
- Health check: `GET /api/health`
- Render Blueprint configuration: `render.yaml`

## Backlink Tracker
1. Open **Backlink Tracker** in the app.
2. Enter the domain being tracked.
3. Export a page-level backlink CSV from Google Search Console's Links report (Latest links) or another backlink provider.
4. Upload the CSV. The first upload is a baseline; upload a later report to compare current links with the previous report.
5. The dashboard shows links in the latest export, unique referring domains, links newly detected or no longer listed versus the previous upload, upload history, and available date fields.

Daily and monthly counts are based on the date the tracker first observes a link in successive uploads. They are not proof of the exact date a link was created. If a source provides a reliable first-seen date column, the tracker also reports those values. A `Last crawled` date is a crawl timestamp, not a link-created timestamp.

## Other features
- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export from the browser.
- Google Trends exploration links.

## Metric accuracy
Google Search Console's Links report is a sample, not a complete backlink database. Autocomplete suggestions are search phrase ideas, not verified monthly search volume. Unrestricted monthly volume, CPC and true keyword difficulty need a separate authorized data provider. The app does not fabricate these figures.

## Free hosting limitations
Render Free services can spin down after inactivity and their local filesystem is ephemeral. SQLite research history may be lost when the instance restarts or redeploys. For durable history, configure persistent storage or a managed database.
