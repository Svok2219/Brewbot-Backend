from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from . import accounts, auth, campaigns, catalog, devices, payments, purchase, rfid
from .core import env

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = AsyncConnectionPool(
        env("DATABASE_URL"), open=False, min_size=0, max_size=5, timeout=5,
        kwargs={"row_factory": dict_row, "connect_timeout": 5, "prepare_threshold": None},
    )
    async with pool, httpx.AsyncClient(timeout=15) as http:
        app.state.db = pool
        app.state.http = http
        yield


app = FastAPI(title="BrewBot API", lifespan=lifespan)


@app.middleware("http")
async def set_cache_policy(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.get("/health")
async def health():
    return {"status": "ok"}


for router in (auth.router, catalog.router, campaigns.router, devices.router, accounts.router, rfid.router, payments.router, purchase.router):
    app.include_router(router)
