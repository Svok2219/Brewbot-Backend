import base64
from asyncio import to_thread
from hashlib import scrypt
from hmac import compare_digest
from secrets import token_bytes


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def derive(password: str, salt: bytes) -> bytes:
    return scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=64)


async def hash_password(password: str) -> str:
    salt = token_bytes(16)
    return f"scrypt${encode(salt)}${encode(await to_thread(derive, password, salt))}"


async def verify_password(password: str, stored: str | None) -> bool:
    parts = (stored or "").split("$")
    try:
        salt, expected = (decode(part) for part in parts[1:]) if len(parts) == 3 and parts[0] == "scrypt" else (b"", b"")
    except (ValueError, UnicodeError):
        salt, expected = b"", b""
    valid = len(salt) == 16 and len(expected) == 64
    derived = await to_thread(derive, password, salt if valid else bytes(16))
    return compare_digest(derived, expected if valid else bytes(64)) and valid
