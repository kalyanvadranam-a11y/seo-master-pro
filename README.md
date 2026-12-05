# SEO Master Pro

SEO keyword research, website audit and backlink tracking workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Backlink Tracker — paste a website URL

The Backlink Tracker now supports direct backlink lookups through the Bing Webmaster Tools JSON API. You do not need to upload a CSV for this workflow.

1. Add and verify your website in Bing Webmaster Tools: https://www.bing.com/webmasters/
2. In Bing Webmaster Tools, open **Settings → API Access → Generate API Key**.
3. In SEO Master Pro, open **Backlink Tracker**, paste the site URL, enter the Bing API key, and click **Find backlinks**.
4. Save the API key in the browser if you want to reuse it. The key is sent to the app only for the scan request and is not stored in the server database.
5. Run another scan later to compare the latest observed links with the earlier scan. CSV import remains available as an optional alternative.

### Coverage and date limitations

- The Bing API key only returns sites registered and verified in that Bing Webmaster Tools account. It does not provide arbitrary competitor backlink data.
- Bing's backlink data is a partial view of its link index, not a complete list of every backlink on the internet.
- Daily and monthly "newly detected" totals mean the tracker first observed a link between scans. They do not prove the exact date the link was created.
- The API's link-details response does not supply the backlink creation date or the referring page's last-crawled date; the UI marks unavailable fields as not provided.
- If a scan is incomplete, the tracker avoids treating absent rows as lost backlinks.

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports and backlink scan history in SQLite.
- CSV export of keyword research from the browser.
- URL-based backlink scans for websites verified in Bing Webmaster Tools; no backlink CSV upload is required.
- Google Trends exploration links.

Keyword autocomplete suggestions are search phrase ideas, not verified monthly search volume. Monthly volume, CPC and true keyword difficulty require an authorized data provider; the app does not invent these figures.

## Deploy publicly

The repository includes `render.yaml` and a Dockerfile. Connect the repository to Render and create a Blueprint, or deploy it as a Docker Web Service. The app serves the frontend at `/` and the health endpoint at `/api/health`.

## Free hosting note

Render Free services may sleep after inactivity and their local filesystem is ephemeral. SQLite scan history can be lost on restart or redeploy. For durable daily/monthly history, configure persistent storage or move the database to a managed PostgreSQL service.
