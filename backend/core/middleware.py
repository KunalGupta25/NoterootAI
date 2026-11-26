import logging
import time
import uuid

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

MAX_BODY_SIZE = 1_048_576  # 1 MB default
LARGE_BODY_SIZE = 10_485_760  # 10 MB for notes (embedded images) and embedding requests
LARGE_BODY_PREFIXES = ("/api/notes", "/embed")


def body_limit_for(path: str, default: int) -> int:
    return max(default, LARGE_BODY_SIZE) if path.startswith(LARGE_BODY_PREFIXES) else default


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_SIZE):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = body_limit_for(scope.get("path", ""), self.max_bytes)
        too_large = JSONResponse(
            status_code=413,
            content={"error": f"Request body too large. Maximum size is {limit} bytes."},
        )

        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    if int(value) > limit:
                        await too_large(scope, receive, send)
                        return
                except ValueError:
                    pass

        received_bytes = 0
        rejected = False

        async def receive_wrapper():
            nonlocal received_bytes, rejected
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > limit:
                    # Answer right away: raising here would be rewritten to a 422 by FastAPI's body parser.
                    rejected = True
                    await too_large(scope, receive, send)
                    return {"type": "http.disconnect"}
            return message

        async def send_wrapper(message):
            if rejected:
                return  # the 413 has already been sent; ignore whatever the app emits afterwards
            await send(message)

        await self.app(scope, receive_wrapper, send_wrapper)


class RequestContextMiddleware:
    """Adds a request id, logs timings, and turns unhandled errors into JSON 500s.

    It sits inside the CORS middleware, so even error responses carry CORS headers and the browser
    shows the real error instead of an opaque "CORS error".
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = str(uuid.uuid4())
        started_at = time.perf_counter()
        response_started = False

        async def send_wrapper(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = headers
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                logger.info(
                    "%s %s %.3fs",
                    scope.get("method"),
                    scope.get("path"),
                    time.perf_counter() - started_at,
                )
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            logger.exception("Unhandled error on %s %s (request %s)", scope.get("method"), scope.get("path"), request_id)
            if response_started:
                raise
            response = JSONResponse(
                status_code=500,
                content={"error": "Internal server error"},
                headers={"x-request-id": request_id},
            )
            await response(scope, receive, send)


def install_middleware(app) -> None:
    app.add_middleware(RequestBodyLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)
