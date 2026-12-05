# SEO Master Pro

SEO keyword research, website audit and backlink tracking workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Backlink Tracker — CSV upload workflow

The Backlink Tracker uses a **CSV upload workflow**. No Bing API key is required.

1. Open Google Search Console: https://search.google.com/search-console/
2. Select the website you want to monitor.
3. Open **Links → External links → Top linking sites** or the **Latest links** export, depending on the available report.
4. Download the page-level CSV export.
5. In SEO Master Pro, open **Backlink Tracker**, enter the website domain, choose the CSV file, and click **Upload CSV & compare**.
6. The first upload creates a baseline. Upload a fresh CSV again later to compare the current report with the previous one.

The importer accepts page-level backlink CSVs with a source/referring-page URL column. It supports common headers such as “Linking page”, “Source URL”, “Referring page URL”, “Target URL”, “First seen”, and “Last crawled”. Maximum upload size is 10 MB and 100,000 rows.

### Interpreting the metrics

- Backlinks and referring domains are calculated from unique source-page and target-page pairs in the uploaded report.
- Newly detected/no-longer-listed counts compare successive uploads. They indicate when the tracker first observed a change, not the exact date a backlink was created or removed from the web.
- “Last crawled” is the source report’s crawl date; it does not mean the backlink was created on that date.
- CSVs from different providers may use different column names and may contain different coverage. The importer needs a page-level source URL column.

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports and backlink import history in SQLite.
- CSV export of keyword research from the browser.
- Google Trends exploration links.

Keyword autocomplete suggestions are search phrase ideas, not verified monthly search volume. Monthly volume, CPC and true keyword difficulty require an authorized data provider; the app does not invent these figures.

## Deploy publicly

The repository includes `render.yaml` and a Dockerfile. Connect the repository to Render and create a Blueprint, or deploy it as a Docker Web Service. The app serves the frontend at `/` and the health endpoint at `/api/health`.

## Free hosting note

Render Free services may sleep after inactivity and their local filesystem is ephemeral. SQLite scan/import history can be lost on restart or redeploy. For durable tracking history, configure persistent storage or move the database to a managed PostgreSQL service.
