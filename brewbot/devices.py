import re
from uuid import uuid4

from fastapi import APIRouter, Request
from psycopg.errors import UniqueViolation

from .catalog import active_device, admin
from .core import DB_ERROR, DEVICE_ID, clean, fail, json_body, query, require_origin
from .passwords import hash_password

router = APIRouter(prefix="/api")
DEFAULT_DEVICE = "APD260209001"
EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
PHONE_PATTERN = re.compile(r"\+?[0-9][0-9\s().-]{5,30}")


async def maintainer_values(body: dict):
    name = " ".join(clean(body.get("maintainerName")).split())
    contact = clean(body.get("maintainerContact"))
    email = clean(body.get("maintainerEmail")).lower()
    password = body.get("maintainerPassword")
    if (not 2 <= len(name) <= 120 or not PHONE_PATTERN.fullmatch(contact)
            or len(email) > 254 or not EMAIL_PATTERN.fullmatch(email)
            or not isinstance(password, str) or not 12 <= len(password) <= 1024):
        fail(400, "Enter a maintainer name, valid contact number, email, and a password of at least 12 characters.")
    return name, contact, email, await hash_password(password)


@router.get("/admin/devices", dependencies=admin)
async def list_devices(request: Request):
    try:
        rows = await query(request, """
            SELECT d.device_id AS "deviceId", d.university_name AS "universityName", d.location_name AS "locationName",
              d.is_active AS "isActive", m.name AS "maintainerName", m.contact AS "maintainerContact",
              m.email AS "maintainerEmail"
            FROM devices d LEFT JOIN device_maintainers m USING (device_id)
            ORDER BY d.university_name, d.location_name
        """, many=True)
    except DB_ERROR:
        fail(503, "Devices could not be loaded.")
    return {"devices": rows}


@router.get("/devices/{device_id}/maintainer")
async def public_maintainer(request: Request, device_id: str):
    try:
        row = await query(request, """
            SELECT m.name, m.contact FROM device_maintainers m
            JOIN devices d USING (device_id) WHERE m.device_id = %s AND d.is_active
        """, (device_id,))
    except DB_ERROR:
        fail(503, "Maintainer details are temporarily unavailable.")
    return {"maintainer": row}


@router.post("/admin/devices", status_code=201, dependencies=admin)
async def create_device(request: Request):
    require_origin(request)
    body = await json_body(request)
    university = " ".join(clean(body.get("universityName")).split())
    location = " ".join(clean(body.get("locationName")).split())
    if not 2 <= len(university) <= 160 or not 2 <= len(location) <= 160:
        fail(400, "Enter the campus and location for the device.")
    name, contact, email, password_hash = await maintainer_values(body)
    device_id = f"BB-{uuid4().hex[:12].upper()}"
    try:
        async with request.app.state.db.connection() as conn:
            await conn.execute("""
                INSERT INTO devices (device_id, university_name, location_name) VALUES (%s, %s, %s)
            """, (device_id, university, location))
            await conn.execute("""
                INSERT INTO device_maintainers (device_id, name, contact, email, password_hash)
                VALUES (%s, %s, %s, %s, %s)
            """, (device_id, name, contact, email, password_hash))
            await conn.execute("""
                INSERT INTO products (id, device_id, name, description, price_paisa, image_url, stock, is_active, sort_order)
                SELECT id || '-' || gen_random_uuid()::text, %s, name, description, price_paisa, image_url, stock, is_active, sort_order
                FROM products WHERE device_id = %s
            """, (device_id, DEFAULT_DEVICE))
    except UniqueViolation:
        fail(409, "That maintainer email is already assigned, or the device could not be created.")
    except DB_ERROR:
        fail(503, "The device could not be created.")
    return {"device": {
        "deviceId": device_id, "universityName": university, "locationName": location, "isActive": True,
        "maintainerName": name, "maintainerContact": contact, "maintainerEmail": email,
    }}


@router.put("/admin/devices", dependencies=admin)
async def update_device_maintainer(request: Request):
    require_origin(request)
    body = await json_body(request)
    device_id = clean(body.get("deviceId"))
    if not DEVICE_ID.fullmatch(device_id):
        fail(400, "Select a valid device.")
    name, contact, email, password_hash = await maintainer_values(body)
    try:
        if not await active_device(request, device_id):
            fail(404, "Active device not found.")
        await query(request, """
            INSERT INTO device_maintainers (device_id, name, contact, email, password_hash)
            VALUES (%s, %s, %s, %s, %s) ON CONFLICT (device_id) DO UPDATE SET
              name = EXCLUDED.name, contact = EXCLUDED.contact, email = EXCLUDED.email,
              password_hash = EXCLUDED.password_hash, updated_at = now()
        """, (device_id, name, contact, email, password_hash))
    except UniqueViolation:
        fail(409, "That maintainer email is already assigned to another device.")
    except DB_ERROR:
        fail(503, "Maintainer details could not be saved.")
    return {"maintainerName": name, "maintainerContact": contact, "maintainerEmail": email}
