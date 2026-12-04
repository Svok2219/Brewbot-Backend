# BrewBot API

This FastAPI service owns PostgreSQL access, admin and maintainer sessions, product and campaign management, RFID accounts, and EPS sandbox payments. The Next.js frontend proxies browser requests under `/api` and uses the same API for server-rendered pages.

## Run locally

Use Python 3.11 or newer. Copy `.env.example` to `.env` if you do not already have one and fill in the service credentials.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn brewbot.main:app --reload --port 8000
```

Start the sibling frontend with `./run.sh`. It defaults to `http://127.0.0.1:8000` for API requests. For deployment, set `BACKEND_URL` in the frontend environment to the API origin and `FRONTEND_ORIGIN` in the backend environment to the public frontend origin. EPS return URLs use the frontend origin.

The service uses `DATABASE_URL` for runtime queries. On a new database, apply the SQL files in `migrations/` in numeric order using `DATABASE_URL_UNPOOLED`. The included migrations create the schema. Device, product, and admin records come from the existing database or must be provisioned on a fresh one. Admin sign-in uses the existing password hashes in the `admin` table.

Open `http://127.0.0.1:8000/docs` for the API reference.
