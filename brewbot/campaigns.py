import re
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, Request, Response
from starlette.datastructures import UploadFile

from .auth import require_admin
from .catalog import active_device, allowed_image
from .core import DB_ERROR, DEVICE_ID, env, fail, logger, query, require_origin

router = APIRouter(prefix="/api")
ARTWORK_URL = "/api/campaign/artwork"
PRIVATE_PREFIX = "private-blob:"
ARTWORK_TYPES = {"image/avif": "avif", "image/gif": "gif", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
ARTWORK_PATH = re.compile(r"campaigns/[0-9a-f-]{36}\.(?:avif|gif|jpg|png|webp)", re.I)
MAX_ARTWORK_BYTES = 4 * 1024 * 1024
BLOB_API = "https://vercel.com/api/blob"
CAMPAIGN_FIELDS = 'id, headline, supporting_text AS "supportingText", artwork_url AS "artworkUrl", target_url AS "targetUrl"'


async def active_campaign(request: Request, device_id: str):
    return await query(request, f"""
        SELECT {CAMPAIGN_FIELDS} FROM campaigns WHERE device_id = %s AND is_active
          AND EXISTS (SELECT 1 FROM devices WHERE devices.device_id = campaigns.device_id AND devices.is_active)
    """, (device_id,))


def artwork_url_for(device_id: str) -> str:
    return f"{ARTWORK_URL}?{urlencode({'deviceId': device_id})}"


def private_path(value: str | None) -> str | None:
    if value and value.startswith(PRIVATE_PREFIX):
        path = value[len(PRIVATE_PREFIX):]
        return path if ARTWORK_PATH.fullmatch(path) else None
    return None


def serialize(row, device_id: str):
    if row and private_path(row["artworkUrl"]):
        row["artworkUrl"] = artwork_url_for(device_id)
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
async def campaign(request: Request, deviceId: str = ""):
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "A valid device is required.")
    try:
        return {"campaign": serialize(await active_campaign(request, deviceId), deviceId)}
    except DB_ERROR:
        fail(503, "The campaign is temporarily unavailable.")


@router.get("/campaign/artwork")
async def artwork(request: Request, deviceId: str = ""):
    if not DEVICE_ID.fullmatch(deviceId):
        return Response(status_code=404)
    try:
        row = await active_campaign(request, deviceId)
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
async def save_campaign(request: Request, deviceId: str = ""):
    require_origin(request)
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Choose an active device for this campaign.")
    uploaded = None
    warning = None
    scoped_artwork_url = artwork_url_for(deviceId)
    try:
        if not await active_device(request, deviceId):
            fail(400, "Choose an active device for this campaign.")
        async with request.form(max_files=1, max_fields=8) as form:
            headline, supporting_text, artwork_url = (form.get(key) for key in ("headline", "supportingText", "artworkUrl"))
            file = form.get("artwork")
            raw_target = form.get("targetUrl")
            if raw_target is not None and not isinstance(raw_target, str):
                fail(400, "Enter a valid advertiser URL.")
            target_url = raw_target.strip() if raw_target else None
            if target_url:
                try:
                    target = urlsplit(target_url)
                    valid_target = (target.scheme in ("http", "https") and bool(target.hostname)
                                    and target.username is None and target.password is None)
                except ValueError:
                    valid_target = False
                if not valid_target or len(target_url) > 2048:
                    fail(400, "Enter a valid advertiser URL.")
            if (not all(isinstance(value, str) for value in (headline, supporting_text, artwork_url))
                    or file is not None and not isinstance(file, UploadFile)):
                fail(400, "Check the campaign details and try again.")
            headline, supporting_text, artwork_url = (value.strip() for value in (headline, supporting_text, artwork_url))
            if not 1 <= len(headline) <= 100 or len(supporting_text) > 400 or len(artwork_url) > 2048 or not allowed_image(artwork_url):
                fail(400, "Check the campaign details and try again.")
            if artwork_url.partition("?")[0] == ARTWORK_URL and artwork_url != scoped_artwork_url:
                fail(400, "Choose artwork for the selected device.")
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
        elif artwork_url == scoped_artwork_url:
            existing = await active_campaign(request, deviceId)
            if not existing or not private_path(existing["artworkUrl"]):
                fail(409, "Campaign artwork could not be verified.")
            artwork_url = existing["artworkUrl"]

        row = await query(request, f"""
            INSERT INTO campaigns (device_id, headline, supporting_text, artwork_url, target_url, is_active)
            VALUES (%s, %s, %s, %s, %s, true)
            ON CONFLICT (device_id) WHERE is_active DO UPDATE SET headline = EXCLUDED.headline,
                supporting_text = EXCLUDED.supporting_text, artwork_url = EXCLUDED.artwork_url,
                target_url = CASE WHEN %s THEN EXCLUDED.target_url ELSE campaigns.target_url END,
                updated_at = now()
            RETURNING {CAMPAIGN_FIELDS}
        """, (deviceId, headline, supporting_text, artwork_url or None, target_url, raw_target is not None))
    except DB_ERROR:
        if uploaded:
            try:
                await delete_artwork(request, uploaded)
            except (httpx.HTTPError, ValueError):
                logger.warning("Campaign artwork cleanup failed")
        fail(503, "Campaign could not be saved.")
    return {"campaign": serialize(row, deviceId), "warning": warning}


@router.delete("/admin/campaign", dependencies=[Depends(require_admin)])
async def remove_campaign(request: Request, deviceId: str = ""):
    require_origin(request)
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Select a valid device.")
    try:
        if not await active_device(request, deviceId):
            fail(404, "Active device not found.")
        await query(request, """
            UPDATE campaigns SET is_active = false, updated_at = now() WHERE device_id = %s AND is_active
        """, (deviceId,))
    except DB_ERROR:
        fail(503, "Campaign could not be removed.")
    return {"campaign": None}
