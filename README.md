# SEO Master Pro

SEO keyword research, website audit and backlink tracking workspace built with FastAPI, HTML/CSS/JavaScript and SQLite.

## Public deployment
This repository includes `render.yaml` and a Dockerfile. Connect the repository to Render and create a Blueprint to deploy the service. The application serves its frontend at `/`; the health endpoint is `/api/health`.

## Backlink Tracker
Open **Backlink Tracker**, enter a domain, and upload a page-level backlink CSV (for example, an export from Google Search Console's Links report). The first upload is a baseline. Upload later reports to compare backlinks with the previous snapshot and track newly observed and no-longer-listed links, referring domains and upload history.

Important: counts are limited to the source report. Google Search Console's Links report is a sample, not a comprehensive backlink index. The daily/monthly new counts show when this tracker first observed links across successive uploads; they do not prove the exact link creation date. `Last crawled` means the referring page's crawl date, not when the backlink was created.

Keyword autocomplete suggestions do not provide verified monthly search volume, CPC or keyword difficulty. These metrics require an authorized data provider; this free-first app does not invent them.

## Free hosting note
The Render free service may sleep during inactivity and has an ephemeral filesystem. SQLite history can be lost on restart or redeploy; use persistent storage or a managed database for durable records.
