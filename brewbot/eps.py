import base64
import hmac
import re
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

from .core import env

EPS_SANDBOX_API = "https://sandboxpgapi.eps.com.bd"


class EPSConfigurationError(Exception):
    pass


class EPSError(Exception):
    pass


@dataclass
class Verification:
    status: str
    merchant_id: str | None
    reference: str | None
    amount_paisa: int | None


def read_response(response) -> dict:
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or any(data.get(key) for key in ("ErrorCode", "errorCode", "ErrorMessage", "errorMessage")):
        raise EPSError("EPS sandbox request failed")
    return data


class EPS:
    def __init__(self, client):
        self.client = client
        self.username = env("EPS_USERNAME")
        self.password = env("EPS_PASSWORD")
        self.hash_key = env("EPS_HASH_KEY")
        self.merchant = env("EPS_MERCHANT_ID")
        self.store = env("EPS_STORE_ID")
        if not all((self.username, self.password, self.hash_key, self.merchant, self.store)):
            raise EPSConfigurationError()

    def hash(self, value: str) -> str:
        return base64.b64encode(hmac.digest(self.hash_key.encode(), value.encode(), "sha512")).decode()

    async def headers(self, transaction_id: str) -> dict:
        response = await self.client.post(
            f"{EPS_SANDBOX_API}/v1/Auth/GetToken",
            headers={"x-hash": self.hash(self.username)},
            json={"userName": self.username, "password": self.password},
        )
        token = read_response(response).get("token")
        if not isinstance(token, str) or not token:
            raise EPSError("EPS sandbox authentication failed")
        return {"Authorization": f"Bearer {token}", "x-hash": self.hash(transaction_id)}

    async def initialize(self, order_id: str, transaction_id: str, amount: int, callback_url: str,
                         product_name: str, customer_name: str = "") -> str:
        blank_fields = (
            "customerEmail customerAddress customerAddress2 customerCity customerState customerPostcode customerPhone "
            "shipmentName shipmentAddress shipmentAddress2 shipmentCity shipmentState shipmentPostcode shipmentCountry "
            "valueA valueB valueC valueD"
        )
        payload = dict.fromkeys(blank_fields.split(), "")
        payload.update({
            "merchantId": self.merchant,
            "storeId": self.store,
            "CustomerOrderId": order_id,
            "merchantTransactionId": transaction_id,
            "transactionTypeId": 1,
            "financialEntityId": 0,
            "transitionStatusId": 0,
            "totalAmount": amount / 100,
            "ipAddress": "0.0.0.0",
            "version": "1",
            "successUrl": f"{callback_url}?callbackOutcome=success",
            "failUrl": f"{callback_url}?callbackOutcome=failure",
            "cancelUrl": f"{callback_url}?callbackOutcome=cancel",
            "customerName": customer_name,
            "customerCountry": "BD",
            "shippingMethod": "NO",
            "noOfItem": "1",
            "productName": product_name,
            "productProfile": "general",
            "productCategory": "beverage",
            "ProductList": [{
                "ProductName": product_name, "NoOfItem": "1", "ProductProfile": "general",
                "ProductCategory": "beverage", "ProductPrice": f"{Decimal(amount) / 100:.2f}",
            }],
        })
        response = await self.client.post(
            f"{EPS_SANDBOX_API}/v1/EPSEngine/InitializeEPS",
            headers=await self.headers(transaction_id), json=payload,
        )
        redirect = read_response(response).get("RedirectURL")
        if isinstance(redirect, str):
            url = urlsplit(redirect)
            if url.scheme == "https" and url.hostname and url.hostname.endswith(".eps.com.bd") and not url.username:
                return redirect
        raise EPSError("EPS sandbox returned an unexpected payment URL")

    async def verify(self, transaction_id: str) -> Verification:
        response = await self.client.get(
            f"{EPS_SANDBOX_API}/v1/EPSEngine/CheckMerchantTransactionStatus",
            headers=await self.headers(transaction_id), params={"merchantTransactionId": transaction_id},
        )
        data = read_response(response)
        status = data.get("Status") or data.get("TransactionStatus")
        merchant_id = data.get("MerchantTransactionId") or data.get("merchantTransactionId")
        reference = data.get("EpsTransactionId") or data.get("EPSTransactionId")
        total = data.get("TotalAmount", data.get("totalAmount"))
        amount = str(total).strip()
        return Verification(
            status.strip().lower() if isinstance(status, str) else "unknown",
            merchant_id if isinstance(merchant_id, str) else None,
            reference if isinstance(reference, str) else None,
            int(Decimal(amount) * 100) if re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,2})?", amount) else None,
        )
