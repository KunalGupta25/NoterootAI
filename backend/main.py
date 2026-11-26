import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from config import get_settings
from core.database import mongo
from core.middleware import install_middleware
from core.neo4j_driver import neo4j
from core.rate_limit import limiter
from routers.auth import router as auth_router
from routers.ai import router as ai_router
from routers.graph import router as graph_router
from routers.notes import router as notes_router
from routers.plugins import router as plugins_router
from services.vector_store import vector_store

settings = get_settings()
logger = logging.getLogger(__name__)


async def _connect_mongo():
    try:
        await mongo.connect(settings)
        await mongo.ensure_indexes()
    except Exception:
        logging.exception("MongoDB connection failed; the service will remain available for health checks")


async def _connect_neo4j():
    try:
        await neo4j.connect(settings)
    except Exception:
        logging.exception("Neo4j connection failed; the service will remain available for health checks")
        return
    try:
        await vector_store.ensure_schema()
        counts = await vector_store.migrate_legacy()
        if any(counts.values()):
            logger.info("Vector store migration applied: %s", counts)
    except Exception:
        logging.exception("Neo4j schema/migration step failed; continuing without it")


@asynccontextmanager
async def lifespan(_: FastAPI):
    mongo_task = asyncio.create_task(_connect_mongo())
    neo4j_task = asyncio.create_task(_connect_neo4j())
    yield
    mongo_task.cancel()
    neo4j_task.cancel()
    await neo4j.close()
    await mongo.close()


def create_app() -> FastAPI:
    # Interactive API docs are only useful (and only exposed) outside production.
    docs = {} if not settings.is_production else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title=settings.app_name, lifespan=lifespan, **docs)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    # Middleware runs outermost-first in reverse order of registration: CORS is added last so it wraps
    # everything (rate-limit rejections, 413s and 500s still carry CORS headers and stay readable in the browser).
    install_middleware(app)
    app.add_middleware(SlowAPIMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_origin_regex=settings.effective_cors_origin_regex,
        # Auth uses a Bearer header, not cookies, so credentialed CORS is unnecessary.
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Retry-After"],
        max_age=600,
    )

    @app.get("/health")
    @app.get("/api/health")
    @limiter.exempt
    async def health() -> dict:
        return {
            "status": "ok",
            "message": "NoteRoot API is running",
            "db": {
                "mongo": mongo.is_connected,
                "neo4j": neo4j.is_connected,
            },
        }

    app.include_router(auth_router)
    app.include_router(ai_router)
    app.include_router(notes_router)
    app.include_router(graph_router)
    app.include_router(plugins_router)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse(status_code=error.status_code, content={"error": error.detail}, headers=error.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_: Request, error: RequestValidationError) -> JSONResponse:
        problems = [
            f"{'.'.join(str(part) for part in item.get('loc', ()) if part != 'body')}: {item.get('msg', 'invalid')}"
            for item in error.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={"error": "Invalid request: " + "; ".join(problems[:5]), "detail": jsonable_errors(error)},
        )

    return app


def jsonable_errors(error: RequestValidationError) -> list[dict]:
    return [{"loc": list(item.get("loc", ())), "msg": str(item.get("msg", "")), "type": str(item.get("type", ""))} for item in error.errors()]


app = create_app()
