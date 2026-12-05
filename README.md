# SEO Master Pro

SEO keyword research, website audit and backlink research workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## URL-only Backlink Checker

Paste any domain or full website URL into Backlink Checker. No CSV upload, API key or site verification is required.

The free checker uses OpenPageScore's public API, based on Common Crawl's domain-level web graph. It shows:
- **Referring domains (last 12 months):** distinct linking domains across the last four non-overlapping releases.
- **Referring domains (latest release):** distinct linking domains in the newest quarterly release.
- **Top referring domains:** domain, last-seen release and score.
- **Domain authority indicators:** OpenPageScore, Common Crawl PageRank Score and Crawl Priority.

### Important metric definitions

A referring domain is a domain-to-domain relationship: one source domain with at least one link to the target domain. It is **not** a count of individual hyperlinks or source page URLs. The public graph does not provide an exact total number of page-level backlinks or anchor text, so those metrics are labelled “Not reported”.

### Daily counts are not available

OpenPageScore imports a new Common Crawl graph quarterly. It cannot reliably say how many backlinks were created today or provide a daily new-backlink count. The app displays “Not available” rather than showing a false zero. Daily new-link monitoring requires a continuously refreshed backlink crawler or a separate provider that returns dated page-level link records.

Source: https://openpagescore.com/api and https://openpagescore.com/methodology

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
