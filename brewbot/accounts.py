import re
from uuid import UUID as AccountId

from fastapi import APIRouter, Request, Response
from psycopg.errors import UniqueViolation

from .auth import ADMIN_AGE, session_subject, write_cookie
from .core import DB_ERROR, DEVICE_ID, UUID, clean, fail, json_body, query, require_origin
from .passwords import hash_password, verify_password

router = APIRouter(prefix="/api")
WALLET_COOKIE = "brewbot_wallet_session"
CARD_PATTERN = re.compile(r"(?:[A-F0-9]{2}){2,32}")
ACCOUNT_FIELDS = """
    id, user_name AS "userName", student_id AS "studentId", card_id AS "cardId",
    wallet_balance_paisa AS "walletBalancePaisa"
"""


def normalize_card(value: str) -> str:
    return re.sub(r"[\s:-]", "", value).upper()


def public_account(account: dict) -> dict:
    return {key: value for key, value in account.items() if key != "password_hash"}


async def get_account(request: Request):
    subject = session_subject(request, "account", WALLET_COOKIE)
    if not subject or not UUID.fullmatch(subject):
        return None
    return await query(request, f"SELECT {ACCOUNT_FIELDS} FROM wallet_accounts WHERE id = %s", (AccountId(subject),))


async def require_account(request: Request):
    account = await get_account(request)
    if not account:
        fail(401, "Sign in to use your wallet.")
    return account


async def link_device(conn, account_id, device_id: str):
    if not device_id:
        return
    cursor = await conn.execute("SELECT 1 FROM devices WHERE device_id = %s AND is_active", (device_id,))
    if not await cursor.fetchone():
        fail(404, "The selected device is unavailable.")
    await conn.execute("""
        INSERT INTO wallet_account_devices (account_id, device_id) VALUES (%s, %s)
        ON CONFLICT (account_id, device_id) DO NOTHING
    """, (account_id, device_id))


@router.get("/account")
async def account_details(request: Request):
    try:
        return {"account": await require_account(request)}
    except DB_ERROR:
        fail(503, "Your account is temporarily unavailable.")


@router.post("/account", status_code=201)
async def create_account(request: Request, response: Response):
    require_origin(request)
    body = await json_body(request)
    user_name = " ".join(clean(body.get("userName")).split())
    raw_card = clean(body.get("cardHex"))
    card = normalize_card(raw_card) or None
    student_id = " ".join(clean(body.get("studentId")).split()) or None
    device_id = clean(body.get("deviceId"))
    password = body.get("password")
    if (not 2 <= len(user_name) <= 120 or (raw_card and (not card or not CARD_PATTERN.fullmatch(card)))
            or (student_id and len(student_id) > 80) or (not card and not student_id)
            or not isinstance(password, str) or not 12 <= len(password) <= 128
            or ("deviceId" in body and not DEVICE_ID.fullmatch(device_id))):
        fail(400, "Enter a name, student ID or card HEX, and a password of at least 12 characters.")

    password_hash = await hash_password(password)
    try:
        async with request.app.state.db.connection() as conn:
            cursor = await conn.execute(f"""
                SELECT {ACCOUNT_FIELDS}, password_hash
                FROM wallet_accounts WHERE card_id = %s OR lower(trim(student_id)) = lower(%s)
                ORDER BY id FOR UPDATE
            """, (card, student_id))
            matches = await cursor.fetchall()
            if len(matches) > 1:
                fail(409, "The card and student ID belong to different accounts.")
            if matches:
                account = matches[0]
                if account["password_hash"]:
                    fail(409, "This account already has a password. Please sign in.")
                if (card and account["cardId"] != card) or (student_id and account["studentId"] and
                        account["studentId"].lower() != student_id.lower()):
                    fail(409, "The card or student ID does not match this account.")
                cursor = await conn.execute(f"""
                    UPDATE wallet_accounts SET password_hash = %s, student_id = coalesce(student_id, %s), updated_at = now()
                    WHERE id = %s RETURNING {ACCOUNT_FIELDS}
                """, (password_hash, student_id, account["id"]))
            else:
                if not card:
                    fail(409, "Enter your card HEX to create a new account.")
                cursor = await conn.execute(f"""
                    INSERT INTO wallet_accounts (user_name, student_id, card_id, password_hash)
                    VALUES (%s, %s, %s, %s) RETURNING {ACCOUNT_FIELDS}
                """, (user_name, student_id, card, password_hash))
            account = await cursor.fetchone()
            await link_device(conn, account["id"], device_id)
            write_cookie(response, request, WALLET_COOKIE, "account", str(account["id"]), ADMIN_AGE)
    except UniqueViolation:
        fail(409, "That student ID or card is already linked to another account.")
    except (*DB_ERROR, ValueError):
        fail(503, "Account registration is temporarily unavailable.")
    return {"account": account}


@router.post("/account/sign-in")
async def account_sign_in(request: Request, response: Response):
    require_origin(request)
    body = await json_body(request)
    identifier = clean(body.get("identifier"))
    device_id = clean(body.get("deviceId"))
    password = body.get("password")
    if (not 1 <= len(identifier) <= 80 or not isinstance(password, str) or not 1 <= len(password) <= 128
            or ("deviceId" in body and not DEVICE_ID.fullmatch(device_id))):
        fail(400, "Enter your student ID or card HEX and password.")
    card = normalize_card(identifier)
    try:
        rows = await query(request, f"""
            SELECT {ACCOUNT_FIELDS}, password_hash FROM wallet_accounts
            WHERE card_id = %s OR lower(trim(student_id)) = lower(%s)
        """, (card if CARD_PATTERN.fullmatch(card) else None, identifier), many=True)
        account = rows[0] if len(rows) == 1 else None
        if not await verify_password(password, account["password_hash"] if account else None):
            fail(401, "The student ID/card HEX or password is incorrect.")
        if device_id:
            async with request.app.state.db.connection() as conn:
                await link_device(conn, account["id"], device_id)
        write_cookie(response, request, WALLET_COOKIE, "account", str(account["id"]), ADMIN_AGE)
    except (*DB_ERROR, ValueError):
        fail(503, "Sign-in is temporarily unavailable.")
    return {"account": public_account(account)}


@router.post("/account/sign-out")
async def account_sign_out(request: Request, response: Response):
    require_origin(request)
    write_cookie(response, request, WALLET_COOKIE, "account", "", 0)
    return {"signedOut": True}


async def account_topup_status(request: Request, result_token: str, account_id):
    if not UUID.fullmatch(result_token):
        fail(400, "Invalid top-up reference.")
    topup = await query(request, """
        SELECT t.status, a.wallet_balance_paisa AS "walletBalancePaisa"
        FROM rfid_wallet_topups t JOIN wallet_accounts a ON a.id = t.wallet_account_id
        WHERE t.result_token = %s AND a.id = %s
    """, (result_token, account_id))
    if not topup:
        fail(404, "Top-up not found.")
    return topup


@router.get("/account/topup")
async def topup_result(request: Request, resultToken: str = ""):
    try:
        account = await require_account(request)
        return await account_topup_status(request, resultToken, account["id"])
    except DB_ERROR:
        fail(503, "Top-up status is temporarily unavailable.")
