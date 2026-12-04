import re
import unicodedata
from uuid import uuid4

from fastapi import APIRouter, Depends, Request

from .auth import require_admin
from .core import DB_ERROR, DEVICE_ID, clean, fail, json_body, query, require_origin

router = APIRouter(prefix="/api")
admin = [Depends(require_admin)]
PRODUCT_FIELDS = """id, name, description, price_paisa AS "pricePaisa", image_url AS image,
    stock, is_active AS "isActive", sort_order AS "sortOrder", updated_at AS "updatedAt", device_id AS "deviceId" """
DEVICE_FIELDS = 'device_id AS "deviceId", university_name AS "universityName", location_name AS "locationName"'


async def active_device(request: Request, device_id: str):
    return await query(request, f"SELECT {DEVICE_FIELDS} FROM devices WHERE device_id = %s AND is_active", (device_id,))


async def available_product(request: Request, product_id, device_id: str):
    if not isinstance(product_id, str) or not product_id:
        return None
    return await query(request, f"""
        SELECT {PRODUCT_FIELDS} FROM products
        WHERE id = %s AND device_id = %s AND is_active AND stock > 0
          AND EXISTS (SELECT 1 FROM devices WHERE devices.device_id = products.device_id AND devices.is_active)
    """, (product_id, device_id))


@router.get("/devices/{device_id}")
async def device(request: Request, device_id: str):
    return {"device": await active_device(request, device_id)}


@router.get("/products")
async def products(request: Request, deviceId: str = ""):
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "A valid device is required.")
    try:
        rows = await query(request, f"""
            SELECT {PRODUCT_FIELDS} FROM products WHERE device_id = %s AND is_active
              AND EXISTS (SELECT 1 FROM devices WHERE devices.device_id = products.device_id AND devices.is_active)
            ORDER BY sort_order, name
        """, (deviceId,), many=True)
    except DB_ERROR:
        fail(503, "The menu is temporarily unavailable.")
    return {"products": rows}


@router.get("/products/{product_id}")
async def product(request: Request, product_id: str, deviceId: str = ""):
    if not DEVICE_ID.fullmatch(deviceId):
        fail(400, "A valid device is required.")
    return {"product": await available_product(request, product_id, deviceId)}


@router.get("/admin/products", dependencies=admin)
async def all_products(request: Request, deviceId: str = ""):
    if deviceId and not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Select a valid device.")
    try:
        if deviceId and not await active_device(request, deviceId):
            fail(404, "Active device not found.")
        rows = await query(request, f"""
            SELECT {PRODUCT_FIELDS} FROM products
            WHERE (%s = '' OR device_id = %s) ORDER BY sort_order, name
        """, (deviceId, deviceId), many=True)
    except DB_ERROR:
        fail(503, "Products could not be loaded.")
    return {"products": rows}


def allowed_image(value: str) -> bool:
    return not value or bool(re.match(r"^/(?![/\\])|^https://", value, re.I))


def product_values(body: dict) -> tuple:
    name = clean(body.get("name"))
    description = clean(body.get("description"))
    image = clean(body.get("image"))
    active = body.get("isActive")
    numbers = [(body.get("pricePaisa"), 1, 100_000_000), (body.get("stock"), 0, 65), (body.get("sortOrder"), 0, 100_000)]
    if (
        not 1 <= len(name) <= 120 or len(description) > 1000 or len(image) > 2048
        or not allowed_image(image) or not isinstance(active, bool)
        or any(type(value) not in (int, float) or not low <= value <= high or value != int(value)
               for value, low, high in numbers)
    ):
        fail(400, "Check the product details and try again.")
    price, stock, sort_order = (int(value) for value, _, _ in numbers)
    return name, description, image, price, stock, sort_order, active


@router.post("/admin/products", status_code=201, dependencies=admin)
async def create_product(request: Request):
    require_origin(request)
    body = await json_body(request)
    values = product_values(body)
    device_id = clean(body.get("deviceId"))
    if not DEVICE_ID.fullmatch(device_id):
        fail(400, "Choose an active device for this product.")
    normalized = unicodedata.normalize("NFKD", values[0].lower())
    slug = re.sub(r"[^a-z0-9]+", "-", re.sub("[\u0300-\u036f]", "", normalized)).strip("-") or "product"
    try:
        row = await query(request, f"""
            INSERT INTO products (name, description, image_url, price_paisa, stock, sort_order, is_active, id, device_id)
            SELECT %s, %s, %s, %s, %s, %s, %s, %s, device_id FROM devices
            WHERE device_id = %s AND is_active RETURNING {PRODUCT_FIELDS}
        """, (*values, f"{slug}-{uuid4().hex[:8]}", device_id))
    except DB_ERROR:
        fail(409, "Product could not be created.")
    if not row:
        fail(400, "Choose an active device for this product.")
    return {"product": row}


@router.patch("/admin/products/{product_id}", dependencies=admin)
async def update_product(request: Request, product_id: str, deviceId: str = ""):
    require_origin(request)
    body = await json_body(request)
    values = product_values(body)
    requested_device = body.get("deviceId", deviceId)
    if not isinstance(requested_device, str) or (requested_device and not DEVICE_ID.fullmatch(requested_device)):
        fail(400, "Select a valid device.")
    if deviceId and deviceId != requested_device:
        fail(400, "Product device does not match the selected device.")
    try:
        row = await query(request, f"""
            UPDATE products SET name = %s, description = %s, image_url = %s, price_paisa = %s, stock = %s,
              sort_order = %s, is_active = %s, updated_at = now()
            WHERE id = %s AND (%s = '' OR device_id = %s) RETURNING {PRODUCT_FIELDS}
        """, (*values, product_id, requested_device, requested_device))
    except DB_ERROR:
        fail(500, "Product could not be updated.")
    if not row:
        fail(404, "Product not found.")
    return {"product": row}


@router.delete("/admin/products/{product_id}", dependencies=admin)
async def archive_product(request: Request, product_id: str, deviceId: str = ""):
    require_origin(request)
    if deviceId and not DEVICE_ID.fullmatch(deviceId):
        fail(400, "Select a valid device.")
    try:
        row = await query(request, """
            UPDATE products SET is_active = false, updated_at = now()
            WHERE id = %s AND (%s = '' OR device_id = %s) RETURNING id
        """, (product_id, deviceId, deviceId))
    except DB_ERROR:
        fail(500, "Product could not be archived.")
    if not row:
        fail(404, "Product not found.")
    return {"success": True}


@router.get("/admin/dashboard", dependencies=admin)
async def dashboard(request: Request):
    try:
        orders = await query(request, """
            SELECT p.customer_order_id AS id, p.created_at AS "createdAt", p.product_name AS "productName",
              p.status, p.amount_paisa AS "amountPaisa", p.eps_transaction_id AS "paymentReference",
              p.payment_method AS "paymentMethod",
              p.device_id AS "deviceId", d.location_name AS "locationName"
            FROM payment_attempts p LEFT JOIN devices d USING (device_id)
            ORDER BY p.created_at DESC LIMIT 100
        """, many=True)
        devices = await query(request, f"""
            SELECT {DEVICE_FIELDS} FROM devices WHERE is_active ORDER BY university_name, location_name
        """, many=True)
        totals = await query(request, """
            SELECT count(*) AS "ordersToday",
              coalesce(sum(amount_paisa) FILTER (WHERE status = 'paid'), 0) AS "paidTotalPaisa"
            FROM payment_attempts
            WHERE created_at >= (date_trunc('day', now() AT TIME ZONE 'Asia/Dhaka') AT TIME ZONE 'Asia/Dhaka')
        """)
    except DB_ERROR:
        fail(503, "Live admin data could not be loaded.")
    return {"devices": devices, "orders": orders, **totals}
