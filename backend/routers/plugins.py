from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from config import get_settings
from core.dependencies import require_database
from core.security import require_user_id
from schemas.plugins import PluginPublishRequest

router = APIRouter(prefix="/api/plugins", tags=["plugins"])

# Plugin ownership is tied to the publishing account (authorId). Records written before this
# field existed have no owner; only configured admins (PLUGIN_ADMIN_EMAILS) may replace those.
PRIVATE_FIELDS = ("_id", "authorId")


def serialize_plugin(plugin: dict, include_code: bool) -> dict:
    item = dict(plugin)
    for field in PRIVATE_FIELDS:
        item.pop(field, None)
    if not include_code:
        item.pop("code", None)
    return item


@router.get("/market")
async def list_plugins(
    _: str = Depends(require_user_id),
    database: AsyncIOMotorDatabase = Depends(require_database),
) -> list[dict]:
    plugins = await database.marketplaceplugins.find({}, {"code": 0}).sort([("downloads", -1), ("createdAt", -1)]).to_list(length=500)
    return [serialize_plugin(plugin, include_code=False) for plugin in plugins]


@router.get("/market/{plugin_id}")
async def download_plugin(
    plugin_id: str,
    _: str = Depends(require_user_id),
    database: AsyncIOMotorDatabase = Depends(require_database),
) -> dict:
    plugin = await database.marketplaceplugins.find_one_and_update(
        {"pluginId": plugin_id},
        {"$inc": {"downloads": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if not plugin:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plugin not found")
    return serialize_plugin(plugin, include_code=True)


@router.post("/publish")
async def publish_plugin(
    payload: PluginPublishRequest,
    user_id: str = Depends(require_user_id),
    database: AsyncIOMotorDatabase = Depends(require_database),
) -> dict:
    user = await database.users.find_one({"_id": user_id}, {"name": 1, "email": 1})
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
    is_admin = str(user.get("email", "")).lower() in get_settings().plugin_admins

    values = payload.model_dump(by_alias=True)
    values["author"] = user.get("name") or "Unknown"  # authoritative display name
    values["authorId"] = user_id

    existing = await database.marketplaceplugins.find_one({"pluginId": values["pluginId"]})
    if existing:
        owner = existing.get("authorId")
        if not is_admin and owner != user_id:
            detail = (
                f"A plugin with ID '{values['pluginId']}' already exists and belongs to another account."
                if owner
                else f"A plugin with ID '{values['pluginId']}' already exists and has no verified owner. Ask the maintainer to update it."
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        if owner and owner != user_id:
            values["authorId"] = owner  # an admin edit must not silently transfer ownership
            values["author"] = existing.get("author", values["author"])
        values["downloads"] = existing.get("downloads", 0)
        values["createdAt"] = existing.get("createdAt")
        values["updatedAt"] = datetime.now(timezone.utc)
        await database.marketplaceplugins.replace_one({"pluginId": values["pluginId"]}, values)
        return serialize_plugin(values, include_code=True)

    values.update({"downloads": 0, "createdAt": datetime.now(timezone.utc), "updatedAt": datetime.now(timezone.utc)})
    try:
        await database.marketplaceplugins.insert_one(values)
    except Exception as error:
        if "duplicate key" in str(error).lower():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A plugin with this ID already exists.") from error
        raise
    return serialize_plugin(values, include_code=True)
