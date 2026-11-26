import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from config import get_settings
from core.rate_limit import (
    AGENT_LIMIT,
    ASSIST_LIMIT,
    CHAT_LIMIT,
    EMBED_BULK_LIMIT,
    EMBED_LIMIT,
    MODELS_LIMIT,
    SEARCH_LIMIT,
    SUGGEST_LIMIT,
    limiter,
)
from core.security import require_user_id
from providers.factory import classify_provider_error, get_provider_async
from schemas.ai import (
    AgentRequest, AssistRequest, CapabilitiesResponse, ChatRequest, EmbedBulkRequest,
    EmbedRequest, EmbedResponse, ModelsRequest, ModelsResponse, SearchRequest,
    SearchResponse, SuggestRequest, SuggestResponse
)
from services.agent_service import run_agent
from services.ai_service import assist, chat, embed_note, search_notes, suggest_notes
from services.web_search import web_search_service

logger = logging.getLogger(__name__)

# Every endpoint that touches notes, embeddings or a provider key requires a valid session.
# Only /assist/capabilities (no user data) is public.
router = APIRouter(tags=["ai"])


def _http_error(err: Exception) -> HTTPException:
    status_code, message = classify_provider_error(err)
    if status_code >= 500:
        logger.warning("AI request failed: %s", err, exc_info=True)
    return HTTPException(status_code=status_code, detail=message)


@router.post("/embed", response_model=EmbedResponse)
@limiter.limit(EMBED_LIMIT)
async def embed(request: Request, body: EmbedRequest, user_id: str = Depends(require_user_id)) -> EmbedResponse:
    try:
        await get_provider_async(body.provider, body.api_key, body.custom_base_url)
        return EmbedResponse(note_id=body.note_id, chunks=await embed_note(body, user_id))
    except Exception as error:
        raise _http_error(error) from error


@router.post("/embed/bulk")
@limiter.limit(EMBED_BULK_LIMIT)
async def embed_bulk(request: Request, body: EmbedBulkRequest, user_id: str = Depends(require_user_id)) -> dict:
    results = []
    for item in body.notes:
        try:
            results.append({"note_id": item.note_id, "status": "ok", "chunks": await embed_note(item, user_id)})
        except Exception as error:
            _, message = classify_provider_error(error)
            results.append({"note_id": item.note_id, "status": "error", "error": message})
    return {"results": results}


@router.post("/search", response_model=SearchResponse)
@limiter.limit(SEARCH_LIMIT)
async def search(request: Request, body: SearchRequest, user_id: str = Depends(require_user_id)) -> SearchResponse:
    try:
        await get_provider_async(body.provider, body.api_key, body.custom_base_url)
        return await search_notes(body, user_id)
    except Exception as error:
        raise _http_error(error) from error


@router.post("/suggest", response_model=SuggestResponse)
@limiter.limit(SUGGEST_LIMIT)
async def suggest(request: Request, body: SuggestRequest, user_id: str = Depends(require_user_id)) -> SuggestResponse:
    try:
        await get_provider_async(body.provider, body.api_key, body.custom_base_url)
        return await suggest_notes(body, user_id)
    except Exception as error:
        raise _http_error(error) from error


SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


async def _validate_request_provider(provider: str, api_key: str | None, custom_base_url: str | None, model: str | None) -> None:
    try:
        await get_provider_async(provider, api_key, custom_base_url)
        if not (model and model.strip()):
            raise HTTPException(status_code=400, detail="No model selected. Fetch available models from the provider and pick one.")
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/chat")
@limiter.limit(CHAT_LIMIT)
async def streaming_chat(request: Request, body: ChatRequest, user_id: str = Depends(require_user_id)) -> StreamingResponse:
    await _validate_request_provider(body.provider, body.api_key, body.custom_base_url, body.model)
    return StreamingResponse(chat(body, user_id), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/assist")
@limiter.limit(ASSIST_LIMIT)
async def streaming_assist(request: Request, body: AssistRequest, user_id: str = Depends(require_user_id)) -> StreamingResponse:
    await _validate_request_provider(body.provider, body.api_key, body.custom_base_url, body.model)
    return StreamingResponse(assist(body, user_id), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/assist/capabilities", response_model=CapabilitiesResponse)
async def assist_capabilities() -> CapabilitiesResponse:
    settings = get_settings()
    return CapabilitiesResponse(
        web_available=web_search_service.is_available(),
        web_provider=settings.web_search_provider or None,
    )


@router.post("/agent")
@limiter.limit(AGENT_LIMIT)
async def agent(request: Request, body: AgentRequest, _: str = Depends(require_user_id)) -> StreamingResponse:
    await _validate_request_provider(body.provider, body.api_key, body.custom_base_url, body.model)
    return StreamingResponse(run_agent(body), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/models", response_model=ModelsResponse)
@limiter.limit(MODELS_LIMIT)
async def fetch_models(request: Request, body: ModelsRequest, _: str = Depends(require_user_id)) -> ModelsResponse:
    try:
        provider = await get_provider_async(body.provider, body.api_key, body.custom_base_url)
        models = await provider.list_models()
        return ModelsResponse(provider=body.provider, models=models)
    except Exception as error:
        raise _http_error(error) from error
