from uuid import uuid4

from fastapi import APIRouter, Request

from .accounts import require_account
from .core import DB_ERROR, DEVICE_ID, UUID, clean, fail, json_body, require_origin

router = APIRouter(prefix="/api/payments/wallet")


@router.post("/purchase")
async def wallet_purchase(request: Request):
    require_origin(request)
    body = await json_body(request)
    device_id = clean(body.get("deviceId"))
    product_id = clean(body.get("productId"))
    key = clean(body.get("idempotencyKey")).lower()
    if not DEVICE_ID.fullmatch(device_id) or not 1 <= len(product_id) <= 160 or not UUID.fullmatch(key):
        fail(400, "This wallet payment could not be started.")
    try:
        account = await require_account(request)
        account_id = account["id"]
        async with request.app.state.db.connection() as conn:
            cursor = await conn.execute("""
                SELECT wallet_balance_paisa FROM wallet_accounts WHERE id = %s FOR UPDATE
            """, (account_id,))
            wallet = await cursor.fetchone()
            if not wallet:
                fail(404, "Your wallet account is unavailable.")
            cursor = await conn.execute("""
                SELECT result_token, product_id, device_id FROM payment_attempts
                WHERE wallet_account_id = %s AND wallet_idempotency_key = %s
            """, (account_id, key))
            existing = await cursor.fetchone()
            if existing:
                if (existing["product_id"], existing["device_id"]) != (product_id, device_id):
                    fail(409, "This payment reference was already used for different details.")
                return {"resultToken": existing["result_token"]}

            cursor = await conn.execute("""
                SELECT p.name, p.price_paisa, p.stock FROM products p JOIN devices d USING (device_id)
                WHERE p.id = %s AND p.device_id = %s AND p.is_active AND d.is_active FOR UPDATE OF p
            """, (product_id, device_id))
            product = await cursor.fetchone()
            if not product:
                fail(404, "This product is no longer available at this device.")
            if product["stock"] <= 0:
                fail(409, "This product is out of stock.")
            amount = product["price_paisa"]
            balance = wallet["wallet_balance_paisa"] - amount
            if balance < 0:
                fail(409, "Your wallet balance is too low. Add balance and try again.")

            order_id = uuid4()
            token = str(uuid4())
            await conn.execute("""
                INSERT INTO payment_attempts (merchant_transaction_id, customer_order_id, result_token,
                    product_id, product_name, device_id, amount_paisa, status, payment_method,
                    wallet_account_id, wallet_idempotency_key, paid_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'paid', 'wallet', %s, %s, now())
            """, (f"WALLET-{order_id}", f"BREW-WALLET-{order_id}", token,
                  product_id, product["name"], device_id, amount, account_id, key))
            await conn.execute("""
                UPDATE wallet_accounts SET wallet_balance_paisa = %s, updated_at = now() WHERE id = %s
            """, (balance, account_id))
            await conn.execute("""
                UPDATE products SET stock = stock - 1, updated_at = now()
                WHERE id = %s AND device_id = %s
            """, (product_id, device_id))
            await conn.execute("""
                INSERT INTO wallet_transactions (account_id, type, amount_paisa, balance_after_paisa, reference)
                VALUES (%s, 'purchase', %s, %s, %s)
            """, (account_id, -amount, balance, f"purchase:{account_id}:{key}"))
    except DB_ERROR:
        fail(503, "Wallet payment is temporarily unavailable.")
    return {"resultToken": token}
