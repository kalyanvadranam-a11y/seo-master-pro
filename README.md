# SEO Master Pro

SEO keyword research, website audit and backlink research workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Backlink Checker — URL only

Paste a domain or full website URL into **Backlink Checker** and click **Check backlinks**. No CSV upload, API key or site ownership verification is required.

The checker uses the free OpenPageScore API, based on the public Common Crawl domain-level link graph. It returns:
- Referring domains discovered in the link graph.
- OpenPageScore, Common Crawl PageRank Score and Crawl Priority.
- Last-seen crawl release for each referring domain.

### Important coverage limits

- The data is domain-level: it lists domains that link to the target domain, not individual source-page URLs, target-page URLs or anchor text.
- A full page URL is normalized to its registered domain by the data provider.
- The link graph is a sample of the web, not a complete backlink index. Counts can be lower than Ahrefs, Moz or Semrush.
- The data is refreshed quarterly from Common Crawl releases. It is not a live crawler.
- A domain missing from the graph may still have backlinks; absence is not proof that no backlinks exist.
- OpenPageScore is not Google's PageRank and should not be represented as Ahrefs Domain Rating.
- The app attributes backlink data to OpenPageScore and caches lookups for six hours.

Source and methodology: https://openpagescore.com/api and https://openpagescore.com/methodology

## Other features

- Google Autocomplete keyword suggestions with country and language options.
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export of keyword research from the browser.
- Google Trends exploration links.

Keyword autocomplete suggestions are search phrase ideas, not verified monthly search volume. Monthly volume, CPC and true keyword difficulty require an authorized data provider; the app does not invent those figures.

## Deploy publicly

The repository includes `render.yaml` and a Dockerfile. Connect the repository to Render and create a Blueprint, or deploy it as a Docker Web Service. The app serves the frontend at `/` and the health endpoint at `/api/health`.

## Free hosting note

Render Free services may sleep after inactivity and their local filesystem is ephemeral. SQLite saved research can be lost on restart or redeploy. For durable saved reports, configure persistent storage or move the database to a managed PostgreSQL service.
