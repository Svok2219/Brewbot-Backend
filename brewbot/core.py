import logging
import os
import re
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from psycopg import Error
from psycopg_pool import PoolTimeout

DB_ERROR = (Error, PoolTimeout)
DEVICE_ID = re.compile(r"[A-Z0-9_-]{1,64}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
logger = logging.getLogger("brewbot")


def fail(status: int, message: str):
    raise HTTPException(status, message)


def env(name: str) -> str:
    return os.getenv(name, "").strip()


def clean(value) -> str:
    return value.strip() if isinstance(value, str) else ""


async def json_body(request: Request) -> dict:
    try:
        value = await request.json()
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def query(request: Request, sql: str, params=(), *, many=False):
    async with request.app.state.db.connection() as connection:
        cursor = await connection.execute(sql, params)
        if cursor.description:
            return await (cursor.fetchall() if many else cursor.fetchone())


def origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username:
            return f"{parsed.scheme}://{parsed.netloc.lower()}"
    except ValueError:
        pass
    return ""


def public_origin(request: Request) -> str:
    configured = origin(env("FRONTEND_ORIGIN"))
    if configured:
        return configured
    browser_origin = origin(request.headers.get("origin", ""))
    if browser_origin and request.headers.get("sec-fetch-site") == "same-origin":
        return browser_origin
    return origin(str(request.base_url))


def require_origin(request: Request):
    candidate = origin(request.headers.get("origin", ""))
    if not candidate or candidate != public_origin(request):
        fail(403, "Invalid request origin.")
