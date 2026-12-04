import base64
import hmac
import re
import time

from fastapi import APIRouter, Request, Response

from .core import DB_ERROR, DEVICE_ID, clean, env, fail, json_body, public_origin, query, require_origin

from .passwords import decode, encode, verify_password

router = APIRouter(prefix="/api")
ADMIN_COOKIE = "brewbot_admin_session"
MAINTAINER_COOKIE = "brewbot_maintainer_session"
ADMIN_AGE = 7 * 24 * 60 * 60
MAINTAINER_AGE = 12 * 60 * 60


def signature(payload: str, role: str) -> str:
    secret = env(f"{role.upper()}_SESSION_SECRET") or env("BETTER_AUTH_SECRET")
    if role == "account" and not secret:
        secret = env("ADMIN_SESSION_SECRET") or env("MAINTAINER_SESSION_SECRET")
    if len(secret) < 32:
        raise ValueError("Missing session signing secret")
    digest = hmac.digest(secret.encode(), payload.encode(), "sha256")
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def session_subject(request: Request, role: str, cookie: str) -> str | None:
    token = request.cookies.get(cookie, "")
    parts = token.split(".")
    if len(parts) != 3:
        return None
    subject, expires, signed = parts
    if not re.fullmatch(r"[0-9]{1,16}", expires) or int(expires) <= time.time() * 1000:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", signed):
        return None
    try:
        if hmac.compare_digest(signature(f"{subject}.{expires}", role), signed):
            return subject
    except ValueError:
        pass
    return None


def write_cookie(response: Response, request: Request, cookie: str, role: str, subject: str, max_age: int):
    payload = f"{subject}.{time.time_ns() // 1_000_000 + max_age * 1000}"
    value = f"{payload}.{signature(payload, role)}" if max_age else ""
    response.set_cookie(
        cookie, value, max_age=max_age, httponly=True,
        secure=public_origin(request).startswith("https://"), samesite="lax",
    )


async def admin_user(request: Request):
    subject = session_subject(request, "admin", ADMIN_COOKIE)
    if subject and re.fullmatch(r"[0-9]{1,16}", subject):
        try:
            return await query(request, "SELECT id, email FROM admin WHERE id = %s", (int(subject),))
        except DB_ERROR:
            fail(503, "Admin access could not be verified.")
    return None


async def require_admin(request: Request):
    if not await admin_user(request):
        fail(401, "Admin access required.")


async def maintainer_device(request: Request):
    subject = session_subject(request, "maintainer", MAINTAINER_COOKIE)
    if not subject:
        return None
    try:
        device_id = decode(subject).decode()
    except (ValueError, UnicodeError):
        return None
    if not DEVICE_ID.fullmatch(device_id):
        return None
    try:
        return await query(request, """
            SELECT device_id AS "deviceId", university_name AS "universityName", location_name AS "locationName"
            FROM devices WHERE device_id = %s AND is_active
        """, (device_id,))
    except DB_ERROR:
        fail(503, "Maintainer access could not be verified.")


async def require_maintainer(request: Request) -> str:
    device = await maintainer_device(request)
    if not device:
        fail(401, "Maintainer access required.")
    return device["deviceId"]


@router.get("/admin/session")
async def admin_session(request: Request):
    user = await admin_user(request)
    return {"user": user, "authorized": user is not None}


@router.get("/maintainer/session")
async def maintainer_session(request: Request):
    device = await maintainer_device(request)
    return {"device": device, "authorized": device is not None}


@router.post("/admin/sign-in")
async def admin_sign_in(request: Request, response: Response):
    require_origin(request)
    body = await json_body(request)
    email = clean(body.get("email")).lower()
    password = body.get("password")
    if not email or len(email) > 254 or re.search(r"\s", email) or "@" not in email:
        fail(400, "Invalid request.")
    if not isinstance(password, str) or not 1 <= len(password) <= 1024:
        fail(400, "Invalid request.")
    try:
        user = await query(request, """
            SELECT id FROM admin WHERE email = %s
            AND password_hash = crypt(encode(digest(%s, 'sha256'), 'hex'), password_hash)
        """, (email, password))
        if not user:
            fail(401, "Email or password is incorrect.")
        write_cookie(response, request, ADMIN_COOKIE, "admin", str(user["id"]), ADMIN_AGE)
    except (*DB_ERROR, ValueError):
        fail(500, "Unable to sign in right now.")
    return {"success": True}


@router.post("/admin/sign-out")
async def admin_sign_out(request: Request, response: Response):
    require_origin(request)
    write_cookie(response, request, ADMIN_COOKIE, "admin", "", 0)
    return {"success": True}


@router.post("/maintainer/sign-in")
async def maintainer_sign_in(request: Request, response: Response):
    require_origin(request)
    body = await json_body(request)
    email = clean(body.get("email")).lower()
    password = body.get("password")
    if not email or len(email) > 254 or "@" not in email or not isinstance(password, str) or not 1 <= len(password) <= 1024:
        fail(400, "Enter your maintainer email and password.")
    try:
        maintainer = await query(request, """
            SELECT m.device_id, m.password_hash FROM device_maintainers m
            JOIN devices d USING (device_id) WHERE lower(m.email) = %s AND d.is_active
        """, (email,))
        if not await verify_password(password, maintainer["password_hash"] if maintainer else None):
            fail(401, "Email or password is incorrect.")
        write_cookie(response, request, MAINTAINER_COOKIE, "maintainer", encode(maintainer["device_id"].encode()), MAINTAINER_AGE)
    except (*DB_ERROR, ValueError):
        fail(503, "Maintainer sign-in is unavailable.")
    return {"success": True}


@router.post("/maintainer/sign-out")
async def maintainer_sign_out(request: Request, response: Response):
    require_origin(request)
    write_cookie(response, request, MAINTAINER_COOKIE, "maintainer", "", 0)
    return {"success": True}
