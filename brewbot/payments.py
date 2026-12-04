import re
import secrets
import time
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from psycopg import sql

from .accounts import require_account
from .catalog import available_product
from .core import DB_ERROR, DEVICE_ID, UUID, clean, fail, json_body, logger, origin, public_origin, query, require_origin
from .eps import EPS, EPSConfigurationError, EPSError

router = APIRouter(prefix="/api/payments/eps")
GATEWAY_ERROR = (EPSConfigurationError, EPSError, ValueError, httpx.HTTPError)
PAYMENTS = "payment_attempts"
WALLET = "rfid_wallet_topups"


def payment_ids(prefix: str) -> tuple[str, str, str]:
    millis = time.time_ns() // 1_000_000
    return f"{millis}{secrets.randbelow(1_000_000_000):09d}", f"{prefix}{uuid4()}", str(uuid4())


async def mark_failed(request: Request, table: str, transaction_id: str):
    try:
        await query(request, sql.SQL("""
            UPDATE {} SET status = 'failed', updated_at = now()
            WHERE merchant_transaction_id = %s AND status = 'pending'
        """).format(sql.Identifier(table)), (transaction_id,))
    except DB_ERROR:
        logger.warning("Could not record failed EPS initialization")


def fail_gateway(error: Exception, wallet: bool = False):
    if isinstance(error, EPSConfigurationError):
        fail(503, "Online payments are not configured yet. Please contact the administrator.")
    fail(502, "The payment gateway could not be opened. Please try again." if wallet
         else "We couldn't open the payment gateway. Please try again.")


@router.post("/initialize")
async def initialize(request: Request):
    frontend = public_origin(request)
    browser_origin = request.headers.get("origin")
    if (request.headers.get("sec-fetch-site") == "cross-site"
            or browser_origin not in (None, "null") and origin(browser_origin) != frontend):
        fail(403, "Invalid checkout origin.")
    body = await json_body(request)
    if not body:
        fail(400, "Please review the checkout details and try again.")
    device_id = clean(body.get("deviceId"))
    if not DEVICE_ID.fullmatch(device_id):
        fail(400, "This checkout requires a valid device. Please return to the menu and try again.")
    try:
        product = await available_product(request, body.get("productId"), device_id)
        if not product:
            fail(400, "This product is unavailable for the selected device.")
        transaction_id, order_id, token = payment_ids("BREW-")
        await query(request, """
            INSERT INTO payment_attempts (merchant_transaction_id, customer_order_id, result_token,
                product_id, product_name, device_id, amount_paisa)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (transaction_id, order_id, token, product["id"], product["name"], device_id, product["pricePaisa"]))
    except DB_ERROR:
        fail(503, "Checkout is temporarily unavailable. Please try again shortly.")
    try:
        redirect = await EPS(request.app.state.http).initialize(
            order_id, transaction_id, product["pricePaisa"], f"{frontend}/api/payments/eps/return", product["name"],
        )
    except GATEWAY_ERROR as error:
        await mark_failed(request, PAYMENTS, transaction_id)
        fail_gateway(error)
    return {"redirectUrl": redirect}


@router.post("/wallet-initialize")
async def initialize_wallet(request: Request):
    require_origin(request)
    body = await json_body(request)
    amount = body.get("amountPaisa")
    key = clean(body.get("idempotencyKey")).lower()
    if (not UUID.fullmatch(key) or type(amount) not in (int, float)
            or amount not in (10_000, 20_000, 50_000, 100_000)):
        fail(400, "Choose a valid wallet top-up amount.")
    amount = int(amount)
    try:
        account = await require_account(request)
        transaction_id, order_id, token = payment_ids("BREW-WALLET-")
        inserted = await query(request, """
            INSERT INTO rfid_wallet_topups (merchant_transaction_id, customer_order_id, result_token,
                wallet_account_id, user_name, amount_paisa, idempotency_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING RETURNING merchant_transaction_id
        """, (transaction_id, order_id, token, account["id"], account["userName"], amount, key))
        if not inserted:
            existing = await query(request, """
                SELECT wallet_account_id, amount_paisa, redirect_url FROM rfid_wallet_topups WHERE idempotency_key = %s
            """, (key,))
            if existing and (existing["wallet_account_id"], existing["amount_paisa"]) != (account["id"], amount):
                fail(409, "This payment reference was already used for different details.")
            if existing and existing["redirect_url"]:
                return {"redirectUrl": existing["redirect_url"]}
            fail(409, "This top-up is already being prepared. Try again shortly.")

        try:
            redirect = await EPS(request.app.state.http).initialize(
                order_id, transaction_id, amount, f"{public_origin(request)}/api/payments/eps/wallet-return",
                "BrewBot Universal Wallet Top-up", account["userName"],
            )
        except GATEWAY_ERROR as error:
            await mark_failed(request, WALLET, transaction_id)
            fail_gateway(error, wallet=True)
        await query(request, """
            UPDATE rfid_wallet_topups SET redirect_url = %s, updated_at = now() WHERE merchant_transaction_id = %s
        """, (redirect, transaction_id))
    except DB_ERROR:
        fail(503, "Wallet top-up is temporarily unavailable.")
    return {"redirectUrl": redirect}


async def credit_wallet(conn, topup: dict, transaction_id: str):
    account_id = topup["wallet_account_id"]
    if not account_id and topup["rfid_user_id"]:
        cursor = await conn.execute("""
            SELECT a.id FROM wallet_accounts a JOIN rfid_users r
                ON a.card_id = upper(regexp_replace(trim(r.card_id), '[[:space:]:-]+', '', 'g'))
            WHERE r.id = %s
        """, (topup["rfid_user_id"],))
        account = await cursor.fetchone()
        if account:
            account_id = account["id"]
            await conn.execute("""
                UPDATE rfid_wallet_topups SET wallet_account_id = %s WHERE merchant_transaction_id = %s
            """, (account_id, transaction_id))
    if not account_id:
        cursor = await conn.execute("""
            UPDATE rfid_users SET wallet_balance_paisa = wallet_balance_paisa + %s, updated_at = now()
            WHERE id = %s RETURNING id
        """, (topup["amount_paisa"], topup["rfid_user_id"]))
        if not await cursor.fetchone():
            raise ValueError("Top-up account missing")
        return
    cursor = await conn.execute("""
        UPDATE wallet_accounts SET wallet_balance_paisa = wallet_balance_paisa + %s, updated_at = now()
        WHERE id = %s RETURNING wallet_balance_paisa
    """, (topup["amount_paisa"], account_id))
    account = await cursor.fetchone()
    if not account:
        raise ValueError("Top-up account missing")
    await conn.execute("""
        INSERT INTO wallet_transactions (account_id, type, amount_paisa, balance_after_paisa, reference)
        VALUES (%s, 'topup', %s, %s, %s)
    """, (account_id, topup["amount_paisa"], account["wallet_balance_paisa"], f"topup:{transaction_id}"))


async def settle(request: Request, table: str, transaction_id: str, attempt: dict):
    try:
        verification = await EPS(request.app.state.http).verify(transaction_id)
    except GATEWAY_ERROR:
        return
    matches = verification.merchant_id == transaction_id and verification.amount_paisa == attempt["amount_paisa"]
    if matches and verification.status == "success":
        status = "paid"
    elif verification.status == "pending" and (matches or table == PAYMENTS):
        status = "pending"
    elif verification.status in ("canceled", "cancelled") and (matches or table == PAYMENTS):
        status = "cancelled"
    else:
        status = "failed"

    async with request.app.state.db.connection() as connection:
        cursor = await connection.execute(sql.SQL("""
            UPDATE {} SET status = %s, eps_transaction_id = %s, updated_at = now(),
                paid_at = CASE WHEN %s = 'paid' THEN now() ELSE NULL END
            WHERE merchant_transaction_id = %s AND status <> 'paid' RETURNING *
        """).format(sql.Identifier(table)), (status, verification.reference, status, transaction_id))
        updated = await cursor.fetchone()
        if status != "paid" or not updated:
            return
        if table == WALLET:
            await credit_wallet(connection, updated, transaction_id)
        else:
            await connection.execute("""
                UPDATE products SET stock = stock - 1, updated_at = now()
                WHERE id = %s AND device_id = COALESCE(%s, device_id) AND stock > 0
            """, (updated["product_id"], updated["device_id"]))


async def payment_return(request: Request, table: str):
    wallet = table == WALLET
    path = "/account" if wallet else "/checkout/result"
    transaction_id = request.query_params.get("merchantTransactionId", request.query_params.get("MerchantTransactionId", ""))
    if not re.fullmatch(r"[0-9]{10,30}", transaction_id):
        return RedirectResponse(path)
    try:
        attempt = await query(request, sql.SQL("""
            SELECT status, amount_paisa, result_token, device_id FROM {} WHERE merchant_transaction_id = %s
        """).format(sql.Identifier(table)), (transaction_id,))
        if not attempt:
            return RedirectResponse(path)
        if attempt["status"] != "paid":
            await settle(request, table, transaction_id, attempt)
        params = {"resultToken": attempt["result_token"]} if wallet else {"ref": attempt["result_token"]}
        if wallet and attempt["device_id"]:
            params["deviceId"] = attempt["device_id"]
        return RedirectResponse(f"{path}?{urlencode(params)}")
    except (*DB_ERROR, ValueError):
        return RedirectResponse(path)


@router.get("/return")
async def checkout_return(request: Request):
    return await payment_return(request, PAYMENTS)


@router.get("/wallet-return")
async def wallet_return(request: Request):
    return await payment_return(request, WALLET)


@router.get("/result")
async def checkout_result(request: Request, ref: str = ""):
    if not UUID.fullmatch(ref):
        return {"attempt": None}
    try:
        attempt = await query(request, """
            SELECT p.status, p.product_name AS "productName", p.amount_paisa AS "amountPaisa",
                p.payment_method AS "paymentMethod",
                p.device_id AS "deviceId", d.university_name AS "universityName", d.location_name AS "locationName",
                p.customer_order_id AS "customerOrderId", p.eps_transaction_id AS "epsTransactionId",
                p.paid_at AS "paidAt", p.updated_at AS "updatedAt", p.created_at AS "createdAt"
            FROM payment_attempts p LEFT JOIN devices d USING (device_id)
            WHERE p.result_token = %s
        """, (ref,))
    except DB_ERROR:
        fail(503, "Payment confirmation is temporarily unavailable.")
    return {"attempt": attempt}
