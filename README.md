# SEO Master Pro

SEO keyword research, website audit and backlink research workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Free-first provider setup

The app does not send paid DataForSEO requests. DataForSEO credentials are not required and are not read by the active application.

### Keyword research
- Google Autocomplete provides suggested search phrases.
- Suggestions are phrase ideas, not verified monthly search volume.
- Search volume, CPC and keyword difficulty are not fabricated.

### Backlink prospect discovery
- Uses public DuckDuckGo HTML/Lite search without an API key.
- Search allowance: up to 20 prospect searches per connection per rolling hour and 300 per service per UTC day to protect free public search providers.
- If DuckDuckGo is unavailable or challenged, the app tries a public Bing RSS search feed.
- An optional SerpApi Google Search key can be configured on the server as `SERPAPI_API_KEY`. SerpApi advertises a limited free tier; usage and any billing depend on the account plan attached to the key.
- Results are possible websites to review, not confirmed backlinks or placements.
- The app does not publish or submit links automatically.

### Backlink profile data
- Public backlink lookup uses OpenPageScore / Common Crawl free domain-level link graph data.
- It reports referring-domain graph signals from crawl releases, not complete individual backlink totals, referring pages, or daily new/lost link events.
- The Bing Webmaster JSON/HTTP API scan can retrieve data for a website verified in the Bing Webmaster account. The API key is supplied per scan and is not saved to the server database.
- CSV import is available for backlink exports from Google Search Console or other tools.

### Other features
- On-page SEO checklist for public HTML pages.
- Competitor page inspection.
- Saved research reports in SQLite.
- CSV export of keyword research.
- Google Trends exploration links.

## Optional SerpApi setup

To use structured Google organic results instead of the free public search providers, create a SerpApi account and set the key as a server-side Render environment variable:

- `SERPAPI_API_KEY`

Do not put this key in the browser or commit it to GitHub. The app automatically falls back to DuckDuckGo and Bing RSS when the key is absent or SerpApi is unavailable. SerpApi usage is subject to the plan associated with the supplied account key.

## Deployment

The repository includes `render.yaml` and a Dockerfile. The app serves the frontend at `/`, the health endpoint at `/api/health`, and provider capability information at `/api/providers/status`.

## Free hosting note

Render Free services may sleep after inactivity and their local filesystem is ephemeral. SQLite saved research can be lost on restart or redeploy. For durable saved reports, configure persistent storage or use a managed PostgreSQL service.
