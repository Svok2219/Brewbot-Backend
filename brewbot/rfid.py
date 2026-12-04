from uuid import UUID as AccountId

from fastapi import APIRouter, Depends, Request

from .accounts import CARD_PATTERN, account_topup_status, normalize_card, require_account
from .auth import require_maintainer
from .core import DB_ERROR, UUID, clean, fail, json_body, query, require_origin

router = APIRouter(prefix="/api")


@router.get("/rfid/lookup")
async def rfid_lookup(request: Request, resultToken: str = "", identifier: str = ""):
    try:
        account = await require_account(request)
        if resultToken:
            result = await account_topup_status(request, resultToken, account["id"])
            account["walletBalancePaisa"] = result["walletBalancePaisa"]
            return {"status": result["status"], "account": account}
        identifier = identifier.strip()
        if not 1 <= len(identifier) <= 80:
            fail(400, "Enter a card number or user ID.")
        if normalize_card(identifier) != account["cardId"] and identifier.lower() != (account["studentId"] or "").lower():
            fail(403, "That identifier does not belong to your signed-in account.")
        return {"account": account}
    except DB_ERROR:
        fail(503, "RFID account lookup is temporarily unavailable.")


@router.get("/admin/rfid-users")
async def list_rfid_users(request: Request, device_id: str = Depends(require_maintainer)):
    try:
        users = await query(request, """
            SELECT a.id, a.user_name AS "userName", a.card_id AS "cardId",
                a.wallet_balance_paisa AS "walletBalancePaisa", link.created_at AS "createdAt"
            FROM wallet_account_devices link JOIN wallet_accounts a ON a.id = link.account_id
            WHERE link.device_id = %s ORDER BY a.user_name
        """, (device_id,), many=True)
    except DB_ERROR:
        fail(503, "RFID users could not be loaded.")
    return {"users": users}


@router.post("/admin/rfid-users", status_code=201)
async def add_rfid_user(request: Request, device_id: str = Depends(require_maintainer)):
    require_origin(request)
    body = await json_body(request)
    name = " ".join(clean(body.get("userName")).split())
    card = normalize_card(clean(body.get("cardId")))
    if not 2 <= len(name) <= 120 or not CARD_PATTERN.fullmatch(card):
        fail(400, "Check the user name and RFID card number.")
    try:
        async with request.app.state.db.connection() as conn:
            await conn.execute("""
                INSERT INTO wallet_accounts (user_name, card_id) VALUES (%s, %s)
                ON CONFLICT (card_id) DO NOTHING
            """, (name, card))
            cursor = await conn.execute("""
                INSERT INTO wallet_account_devices (account_id, device_id)
                SELECT id, %s FROM wallet_accounts WHERE card_id = %s
                ON CONFLICT (account_id, device_id) DO NOTHING RETURNING account_id
            """, (device_id, card))
            link = await cursor.fetchone()
            if not link:
                fail(409, "That RFID card is already linked to this device.")
            cursor = await conn.execute("""
                SELECT id, user_name AS "userName", card_id AS "cardId", wallet_balance_paisa AS "walletBalancePaisa"
                FROM wallet_accounts WHERE id = %s
            """, (link["account_id"],))
            user = await cursor.fetchone()
    except DB_ERROR:
        fail(503, "RFID user could not be registered.")
    return {"user": user}


@router.delete("/admin/rfid-users")
async def remove_rfid_user(request: Request, id: str = "", device_id: str = Depends(require_maintainer)):
    require_origin(request)
    if not UUID.fullmatch(id):
        fail(400, "Invalid RFID user.")
    try:
        user = await query(request, """
            DELETE FROM wallet_account_devices WHERE account_id = %s AND device_id = %s RETURNING account_id
        """, (AccountId(id), device_id))
    except DB_ERROR:
        fail(503, "RFID access could not be removed.")
    if not user:
        fail(404, "RFID account is not linked to this device.")
    return {"deactivated": True}
