# Deployment

This is a FastAPI application serving the frontend at `/` and API routes under `/api`.

## Docker deployment
- Runtime: Docker
- Dockerfile: `Dockerfile`
- App listens on `0.0.0.0:$PORT` (default 8000)
- Health check: `GET /api/health`

## Render
1. Create a Render Web Service from this GitHub repository.
2. Select the Docker runtime and the free instance for a test deployment.
3. Deploy the service.
4. Test `https://<your-service>.onrender.com/api/health` and the homepage.

## Important
Render free web services have an ephemeral filesystem and may spin down when idle. SQLite data may be lost when the instance restarts or is redeployed. For durable saved research, use persistent storage or move the database to managed PostgreSQL. The free hosting plan is suitable for evaluation, not a guarantee of production uptime.

No API keys are required for the included autocomplete endpoint. Search volume, CPC and true keyword difficulty require a separate authorized data provider; the app does not invent these metrics.
