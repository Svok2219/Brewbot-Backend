import re
from uuid import UUID as UserId

from fastapi import APIRouter, Depends, Request

from .auth import require_maintainer
from .catalog import active_device
from .core import DB_ERROR, DEVICE_ID, UUID, clean, fail, json_body, query, require_origin

router = APIRouter(prefix="/api")
maintainer = [Depends(require_maintainer)]
ACCOUNT = 'id, user_name AS "userName", card_id AS "cardId", wallet_balance_paisa AS "walletBalancePaisa"'


def normalize_card(value: str) -> str:
    return re.sub(r"[\s:-]", "", value).upper()


async def lookup_user(request: Request, device_id: str, identifier: str):
    if UUID.fullmatch(identifier):
        return await query(request, f"""
            SELECT {ACCOUNT} FROM rfid_users WHERE device_id = %s AND is_active AND id = %s
        """, (device_id, UserId(identifier)))
    return await query(request, f"""
        SELECT {ACCOUNT} FROM rfid_users WHERE device_id = %s AND is_active AND lower(trim(card_id)) = %s LIMIT 1
    """, (device_id, normalize_card(identifier).lower()))


async def register_user(request: Request, device_id: str, user_name: str, card_id: str):
    return await query(request, """
        INSERT INTO rfid_users (device_id, user_name, card_id)
        SELECT %s, %s, %s WHERE NOT EXISTS (
            SELECT 1 FROM rfid_users WHERE device_id = %s AND is_active
            AND (lower(trim(card_id)) = lower(%s) OR lower(trim(user_name)) = lower(%s))
        )
        ON CONFLICT DO NOTHING RETURNING id
    """, (device_id, user_name, card_id, device_id, card_id, user_name))


@router.post("/rfid/register")
async def public_registration(request: Request):
    require_origin(request)
    body = await json_body(request)
    device_id = clean(body.get("deviceId"))
    user_name = " ".join(clean(body.get("userName")).split())
    raw_card = clean(body.get("cardHex"))
    card_id = normalize_card(raw_card)
    if (not DEVICE_ID.fullmatch(device_id) or not 2 <= len(user_name) <= 120
            or len(raw_card) > 96 or not re.fullmatch(r"(?:[A-F0-9]{2}){2,32}", card_id)):
        return {"result": "invalid"}
    try:
        if not await active_device(request, device_id):
            return {"result": "invalid"}
        saved = await register_user(request, device_id, user_name, card_id)
        return {"result": "saved" if saved else "duplicate"}
    except DB_ERROR:
        return {"result": "unavailable"}


@router.get("/rfid/lookup")
async def rfid_lookup(request: Request, deviceId: str = "", resultToken: str = "", identifier: str = ""):
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Invalid device.")
    try:
        if UUID.fullmatch(resultToken):
            topup = await query(request, """
                SELECT status, rfid_user_id FROM rfid_wallet_topups WHERE result_token = %s AND device_id = %s
            """, (resultToken, deviceId))
            if not topup:
                fail(404, "Payment result not found.")
            account = await query(request, f"SELECT {ACCOUNT} FROM rfid_users WHERE id = %s", (topup["rfid_user_id"],))
            return {"status": topup["status"], "account": account}
        identifier = identifier.strip()
        if not 1 <= len(identifier) <= 80:
            fail(400, "Enter a card number or user ID.")
        if not await active_device(request, deviceId):
            fail(400, "This device is not active.")
        account = await lookup_user(request, deviceId, identifier)
        if not account:
            fail(404, "No active RFID account matched that card number or user ID.")
        return {"account": account}
    except DB_ERROR:
        fail(503, "RFID account lookup is temporarily unavailable.")


@router.get("/admin/rfid-users", dependencies=maintainer)
async def rfid_users(request: Request, deviceId: str = ""):
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Invalid device.")
    try:
        users = await query(request, f"""
            SELECT {ACCOUNT}, created_at AS "createdAt" FROM rfid_users
            WHERE device_id = %s AND is_active ORDER BY user_name
        """, (deviceId,), many=True)
    except DB_ERROR:
        fail(503, "RFID users could not be loaded.")
    return {"users": users}


@router.post("/admin/rfid-users", status_code=201, dependencies=maintainer)
async def create_rfid_user(request: Request):
    require_origin(request)
    body = await json_body(request)
    device_id = clean(body.get("deviceId"))
    user_name = " ".join(clean(body.get("userName")).split())
    card_id = normalize_card(clean(body.get("cardId")))
    if not DEVICE_ID.fullmatch(device_id) or not 2 <= len(user_name) <= 120 or not re.fullmatch(r"[A-Z0-9_]{4,64}", card_id):
        fail(400, "Check the user name and RFID card number.")
    try:
        if not await active_device(request, device_id):
            fail(400, "This device is not active.")
        user = await register_user(request, device_id, user_name, card_id)
        if not user:
            fail(409, "That user name or card is already active for this device.")
    except DB_ERROR:
        fail(503, "RFID user could not be registered.")
    return {"user": user}


@router.delete("/admin/rfid-users", dependencies=maintainer)
async def deactivate_rfid_user(request: Request, id: str = "", deviceId: str = ""):
    require_origin(request)
    if not UUID.fullmatch(id) or not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Invalid RFID user.")
    try:
        user = await query(request, """
            UPDATE rfid_users SET is_active = false, updated_at = now()
            WHERE id = %s AND device_id = %s AND is_active RETURNING id
        """, (UserId(id), deviceId))
    except DB_ERROR:
        fail(503, "RFID access could not be deactivated.")
    if not user:
        fail(404, "Active RFID user not found.")
    return {"deactivated": True}
