import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import bcrypt
import jwt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, Request, status

from config import get_settings

TOKEN_EXPIRES_DAYS = 7
ALGORITHM = "HS256"
MIN_PRODUCTION_SECRET_LENGTH = 32
MAX_PASSWORD_BYTES = 72  # bcrypt ignores everything past 72 bytes
_DEV_JWT_SECRET = "noteroot-dev-secret-change-me"
logger = logging.getLogger(__name__)


@lru_cache
def _warn_short_secret() -> None:
    logger.warning("JWT_SECRET is shorter than %d characters; use a long random value.", MIN_PRODUCTION_SECRET_LENGTH)


def _jwt_secret() -> str:
    settings = get_settings()
    if settings.jwt_secret:
        if settings.is_production and len(settings.jwt_secret) < MIN_PRODUCTION_SECRET_LENGTH:
            _warn_short_secret()
        return settings.jwt_secret
    if settings.is_production:
        raise RuntimeError("JWT_SECRET must be configured in production")
    return _DEV_JWT_SECRET


def create_access_token(user_id: str) -> str:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=TOKEN_EXPIRES_DAYS)
    return jwt.encode({"userId": user_id, "iat": now, "exp": expires_at}, _jwt_secret(), algorithm=ALGORITHM)


async def require_user_id(request: Request) -> str:
    header = request.headers.get("Authorization", "")
    token = header[7:] if header.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    try:
        payload = jwt.decode(token, _jwt_secret(), algorithms=[ALGORITHM])
        user_id = payload.get("userId")
    except jwt.PyJWTError as error:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from error
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
    return user_id


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode()[:MAX_PASSWORD_BYTES], password_hash.encode())
    except (ValueError, TypeError):
        return False


@lru_cache
def _dummy_hash() -> str:
    return hash_password("noteroot-timing-equalizer")


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check so login timing does not reveal which emails exist."""
    verify_password(password, _dummy_hash())


def _encryption_key() -> bytes:
    settings = get_settings()
    configured = settings.encryption_key
    if configured:
        try:
            key = bytes.fromhex(configured)
        except ValueError as error:
            raise RuntimeError("ENCRYPTION_KEY must be hexadecimal") from error
        if len(key) != 32:
            raise RuntimeError("ENCRYPTION_KEY must contain 32 bytes encoded as hexadecimal")
        return key
    if settings.is_production:
        raise RuntimeError("ENCRYPTION_KEY must be configured in production")
    return hashlib.scrypt(_DEV_JWT_SECRET.encode(), salt=b"salt", n=16384, r=8, p=1, dklen=32)


def encrypt(value: str) -> str:
    if not value:
        return value
    iv = os.urandom(16)
    encrypted = AESGCM(_encryption_key()).encrypt(iv, value.encode(), None)
    ciphertext, auth_tag = encrypted[:-16], encrypted[-16:]
    # `iv:authTag:ciphertext` format kept so previously stored values stay readable.
    return f"{iv.hex()}:{auth_tag.hex()}:{ciphertext.hex()}"


def decrypt(value: str) -> str:
    if not value:
        return value
    try:
        iv_hex, auth_tag_hex, ciphertext_hex = value.split(":", maxsplit=2)
        encrypted = bytes.fromhex(ciphertext_hex) + bytes.fromhex(auth_tag_hex)
        return AESGCM(_encryption_key()).decrypt(bytes.fromhex(iv_hex), encrypted, None).decode()
    except Exception:
        # Existing plain-text provider keys remain readable during migration.
        return value if ":" not in value else ""
