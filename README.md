# SEO Master Pro

A full-stack keyword-research and on-page SEO audit workspace built with FastAPI, vanilla HTML/CSS/JavaScript, and SQLite.

## Deploy publicly on Render

This repository includes `render.yaml` and a Dockerfile. After connecting your Render account to GitHub, create a **Blueprint** from this repository and review the proposed `seo-master-pro` web service before deploying. Render will build the Dockerfile and expose a public `onrender.com` URL. The app health endpoint is `/api/health`.

## Features

- Google Autocomplete keyword suggestions with country and language selection.
- On-page SEO checklist for public HTML websites.
- Competitor page inspection using the same on-page checks.
- Saved research reports stored in SQLite.
- CSV export from the browser.
- Google Trends exploration links.

## Metric accuracy

Autocomplete suggestions are search phrase ideas, not verified monthly search volume. Unrestricted Google volume, CPC, and keyword difficulty data are not supplied by this free endpoint, so the app marks those figures unavailable instead of inventing them. The SEO audit score is a checklist heuristic, not a Google ranking metric.

## Repository build files

The two application source files are stored as `app.py.gz` and `index.html.gz` in this repository. The Dockerfile expands them to `app.py` and `index.html` during the image build before starting Uvicorn.

## Free hosting limitations

Render Free web services sleep after 15 minutes without traffic and can take about a minute to wake. Their filesystem is ephemeral, so SQLite saved reports can be lost when the service restarts, sleeps, or redeploys. Use this free deployment for testing, not as permanent storage for important data. See [Render's free-plan limitations](https://render.com/docs/free).

## Local Windows use

The downloadable project ZIP includes the regular `app.py` and `index.html` files. Extract the ZIP, install Python 3.10+, run `start.bat`, and open `http://127.0.0.1:8000`.
