import re
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, Request, Response
from starlette.datastructures import UploadFile

from .auth import require_admin
from .catalog import allowed_image
from .core import DB_ERROR, env, fail, logger, query, require_origin

router = APIRouter(prefix="/api")
ARTWORK_URL = "/api/campaign/artwork"
PRIVATE_PREFIX = "private-blob:"
ARTWORK_TYPES = {"image/avif": "avif", "image/gif": "gif", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
ARTWORK_PATH = re.compile(r"campaigns/[0-9a-f-]{36}\.(?:avif|gif|jpg|png|webp)", re.I)
MAX_ARTWORK_BYTES = 4 * 1024 * 1024
BLOB_API = "https://vercel.com/api/blob"
CAMPAIGN_FIELDS = 'id, headline, supporting_text AS "supportingText", artwork_url AS "artworkUrl"'


async def active_campaign(request: Request):
    return await query(request, f"SELECT {CAMPAIGN_FIELDS} FROM campaigns WHERE is_active LIMIT 1")


def private_path(value: str | None) -> str | None:
    if value and value.startswith(PRIVATE_PREFIX):
        path = value[len(PRIVATE_PREFIX):]
        return path if ARTWORK_PATH.fullmatch(path) else None
    return None


def serialize(row):
    if row and private_path(row["artworkUrl"]):
        row["artworkUrl"] = ARTWORK_URL
    return row


def blob_settings():
    token = env("BLOB_READ_WRITE_TOKEN")
    match = re.fullmatch(r"vercel_blob_rw_([a-zA-Z0-9]+)_.+", token)
    if not match:
        raise ValueError("Missing Blob store credentials")
    store_id = match[1]
    return f"https://{store_id}.private.blob.vercel-storage.com", {
        "Authorization": f"Bearer {token}",
        "x-vercel-blob-store-id": store_id,
        "x-api-version": "13",
    }


async def upload_artwork(request: Request, content: bytes, content_type: str) -> str:
    _, headers = blob_settings()
    path = f"campaigns/{uuid4()}.{ARTWORK_TYPES[content_type]}"
    response = await request.app.state.http.put(
        f"{BLOB_API}/", params={"pathname": path}, content=content,
        headers={**headers, "x-vercel-blob-access": "private", "x-content-type": content_type, "x-add-random-suffix": "0"},
    )
    response.raise_for_status()
    if response.json().get("pathname") != path:
        raise ValueError("Unexpected Blob pathname")
    return path


async def delete_artwork(request: Request, path: str):
    base, headers = blob_settings()
    response = await request.app.state.http.post(
        f"{BLOB_API}/delete", headers=headers, json={"urls": [f"{base}/{path}"]},
    )
    response.raise_for_status()


@router.get("/campaign")
@router.get("/admin/campaign", dependencies=[Depends(require_admin)])
async def campaign(request: Request):
    try:
        return {"campaign": serialize(await active_campaign(request))}
    except DB_ERROR:
        fail(503, "The campaign is temporarily unavailable.")


@router.get("/campaign/artwork")
async def artwork(request: Request):
    try:
        row = await active_campaign(request)
        path = private_path(row["artworkUrl"]) if row else None
        if not path:
            return Response(status_code=404)

        base, auth_headers = blob_settings()
        upstream_headers = {"Authorization": auth_headers["Authorization"]}
        if etag := request.headers.get("if-none-match"):
            upstream_headers["If-None-Match"] = etag
        async with request.app.state.http.stream("GET", f"{base}/{path}", headers=upstream_headers) as result:
            headers = {"Cache-Control": "public, max-age=0, must-revalidate", "X-Content-Type-Options": "nosniff"}
            if etag := result.headers.get("etag"):
                headers["ETag"] = etag
            if result.status_code in (304, 404):
                return Response(status_code=result.status_code, headers=headers)
            result.raise_for_status()
            content_type = next(mime for mime, extension in ARTWORK_TYPES.items() if path.lower().endswith(f".{extension}"))
            content = bytearray()
            async for chunk in result.aiter_bytes():
                content.extend(chunk)
                if len(content) > MAX_ARTWORK_BYTES:
                    raise ValueError("Artwork exceeds the size limit")
            return Response(bytes(content), media_type=content_type, headers=headers)
    except (*DB_ERROR, httpx.HTTPError, ValueError):
        fail(503, "Campaign artwork is temporarily unavailable.")


@router.put("/admin/campaign", dependencies=[Depends(require_admin)])
async def save_campaign(request: Request):
    require_origin(request)
    uploaded = None
    warning = None
    try:
        async with request.form(max_files=1, max_fields=8) as form:
            headline, supporting_text, artwork_url = (form.get(key) for key in ("headline", "supportingText", "artworkUrl"))
            file = form.get("artwork")
            if (not all(isinstance(value, str) for value in (headline, supporting_text, artwork_url))
                    or file is not None and not isinstance(file, UploadFile)):
                fail(400, "Check the campaign details and try again.")
            headline, supporting_text, artwork_url = (value.strip() for value in (headline, supporting_text, artwork_url))
            if not 1 <= len(headline) <= 100 or len(supporting_text) > 400 or len(artwork_url) > 2048 or not allowed_image(artwork_url):
                fail(400, "Check the campaign details and try again.")
            if file and file.size:
                content_type = (file.content_type or "").lower()
                if content_type not in ARTWORK_TYPES or file.size > MAX_ARTWORK_BYTES:
                    fail(400, "Choose a supported image smaller than 4 MB.")
                try:
                    uploaded = await upload_artwork(request, await file.read(), content_type)
                except (httpx.HTTPError, ValueError):
                    logger.warning("Campaign artwork upload failed")
                    warning = "Campaign text was saved, but the new artwork could not be uploaded. Existing artwork was retained."

        if uploaded:
            artwork_url = PRIVATE_PREFIX + uploaded
        elif artwork_url == ARTWORK_URL:
            existing = await active_campaign(request)
            if not existing or not private_path(existing["artworkUrl"]):
                fail(409, "Campaign artwork could not be verified.")
            artwork_url = existing["artworkUrl"]

        row = await query(request, f"""
            INSERT INTO campaigns (headline, supporting_text, artwork_url, is_active)
            VALUES (%s, %s, %s, true)
            ON CONFLICT (is_active) WHERE is_active DO UPDATE SET headline = EXCLUDED.headline,
                supporting_text = EXCLUDED.supporting_text, artwork_url = EXCLUDED.artwork_url, updated_at = now()
            RETURNING {CAMPAIGN_FIELDS}
        """, (headline, supporting_text, artwork_url or None))
    except DB_ERROR:
        if uploaded:
            try:
                await delete_artwork(request, uploaded)
            except (httpx.HTTPError, ValueError):
                logger.warning("Campaign artwork cleanup failed")
        fail(503, "Campaign could not be saved.")
    return {"campaign": serialize(row), "warning": warning}
