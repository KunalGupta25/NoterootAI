import json
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from config import get_settings as load_app_settings
from core.dependencies import require_database
from core.rate_limit import AUTH_LOGIN_LIMIT, AUTH_SIGNUP_LIMIT, limiter
from core.security import (
    MAX_PASSWORD_BYTES,
    burn_password_check,
    create_access_token,
    decrypt,
    encrypt,
    hash_password,
    require_user_id,
    verify_password,
)
from schemas.auth import BUILTIN_PROVIDER_IDS, Credentials, LoginCredentials, SettingsUpdate

router = APIRouter(prefix="/api/auth", tags=["auth"])

MAX_PROVIDER_KEY_LENGTH = 512
MAX_CUSTOM_PROVIDER_BYTES = 8_192
MAX_PLUGIN_SETTINGS_BYTES = 512_000
MAX_PLUGIN_URL_LENGTH = 300


def public_user(user: dict) -> dict[str, str]:
    return {"id": str(user["_id"]), "name": user["name"], "email": user["email"]}


def is_demo_account(user: dict) -> bool:
    return str(user.get("email", "")).lower() in load_app_settings().demo_accounts


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


@router.post("/signup", status_code=status.HTTP_201_CREATED)
@limiter.limit(AUTH_SIGNUP_LIMIT)
async def signup(request: Request, payload: Credentials, database: AsyncIOMotorDatabase = Depends(require_database)) -> dict:
    name = payload.name.strip()
    email = str(payload.email).lower()
    if not name or len(payload.password) < 8:
        raise _bad_request("Name, valid email, and 8+ character password are required")
    if len(payload.password.encode()) > MAX_PASSWORD_BYTES:
        raise _bad_request(f"Password must be at most {MAX_PASSWORD_BYTES} bytes long")
    if await database.users.find_one({"email": email}, {"_id": 1}):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists")

    user = {
        "_id": str(uuid4()),
        "name": name,
        "email": email,
        "passwordHash": hash_password(payload.password),
        "providerKeys": {},
        "customProviders": [],
        "pluginSettings": {},
        "installedCommunityPlugins": [],
        "theme": "dark",
        "activeProvider": "gemini",
    }
    try:
        await database.users.insert_one(user)
    except Exception as error:
        if "duplicate key" in str(error).lower():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists") from error
        raise
    return {"token": create_access_token(user["_id"]), "user": public_user(user)}


@router.post("/login")
@limiter.limit(AUTH_LOGIN_LIMIT)
async def login(request: Request, payload: LoginCredentials, database: AsyncIOMotorDatabase = Depends(require_database)) -> dict:
    user = await database.users.find_one({"email": str(payload.email).lower()})
    if not user:
        burn_password_check(payload.password)  # same cost whether or not the account exists
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
    if not verify_password(payload.password, user["passwordHash"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
    return {"token": create_access_token(str(user["_id"])), "user": public_user(user)}


@router.get("/me")
async def me(user_id: str = Depends(require_user_id), database: AsyncIOMotorDatabase = Depends(require_database)) -> dict:
    user = await database.users.find_one({"_id": user_id})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return {"user": public_user(user)}


@router.get("/settings")
async def read_settings(user_id: str = Depends(require_user_id), database: AsyncIOMotorDatabase = Depends(require_database)) -> dict:
    user = await database.users.find_one({"_id": user_id})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    demo = is_demo_account(user)
    # Shared demo account: keys never leave the browser that typed them, so visitors cannot see each other's.
    provider_keys = {} if demo else {provider: decrypt(key) for provider, key in user.get("providerKeys", {}).items()}
    custom_providers = []
    for provider in [] if demo else user.get("customProviders", []):
        item = dict(provider)
        item["apiKey"] = decrypt(item.get("apiKey", ""))
        custom_providers.append(item)
    return {
        "theme": user.get("theme", "dark"),
        "activeProvider": user.get("activeProvider", "gemini"),
        "providerKeys": provider_keys,
        "customProviders": custom_providers,
        "pluginSettings": user.get("pluginSettings", {}),
        "installedCommunityPlugins": user.get("installedCommunityPlugins", []),
    }


def _validate_settings(updates: dict) -> None:
    keys = updates.get("providerKeys")
    if keys is not None:
        for provider, value in keys.items():
            if provider not in BUILTIN_PROVIDER_IDS:
                raise _bad_request(f"Unknown provider: {provider[:40]}")
            if len(value) > MAX_PROVIDER_KEY_LENGTH:
                raise _bad_request("Provider key is too long")
    for provider in updates.get("customProviders") or []:
        if len(json.dumps(provider, default=str)) > MAX_CUSTOM_PROVIDER_BYTES:
            raise _bad_request("Custom provider configuration is too large")
    plugin_settings = updates.get("pluginSettings")
    if plugin_settings is not None and len(json.dumps(plugin_settings, default=str)) > MAX_PLUGIN_SETTINGS_BYTES:
        raise _bad_request("Plugin settings are too large")
    for url in updates.get("installedCommunityPlugins") or []:
        if len(url) > MAX_PLUGIN_URL_LENGTH:
            raise _bad_request("Plugin URL is too long")
    theme = updates.get("theme")
    if theme is not None and theme not in {"dark", "light"}:
        raise _bad_request("Unknown theme")


@router.put("/settings")
async def update_settings(
    payload: SettingsUpdate,
    user_id: str = Depends(require_user_id),
    database: AsyncIOMotorDatabase = Depends(require_database),
) -> dict[str, bool]:
    user = await database.users.find_one({"_id": user_id}, {"email": 1})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    updates = payload.model_dump(exclude_unset=True, by_alias=True)
    if is_demo_account(user):
        updates.pop("providerKeys", None)
        updates.pop("customProviders", None)
    _validate_settings(updates)

    if updates.get("providerKeys") is not None:
        updates["providerKeys"] = {provider: encrypt(value) for provider, value in updates["providerKeys"].items()}
    if updates.get("customProviders") is not None:
        protected_providers = []
        for provider in updates["customProviders"]:
            item = dict(provider)
            if item.get("apiKey"):
                item["apiKey"] = encrypt(str(item["apiKey"]))
            protected_providers.append(item)
        updates["customProviders"] = protected_providers
    if not updates:
        return {"success": True}
    result = await database.users.update_one({"_id": user_id}, {"$set": updates})
    if not result.matched_count:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return {"success": True}
