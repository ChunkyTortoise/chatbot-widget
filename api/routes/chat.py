import logging
import uuid

import redis.asyncio as aioredis
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.billing.quota import get_plan_limit, get_user_plan, reserve_message
from api.client_address import client_address
from api.config import settings
from api.dependencies import (
    get_db,
    get_redis,
    get_session_factory,
    verify_api_key_hash,
)
from api.models.chatbot import Chatbot
from api.schemas.chat import (
    MAX_SESSION_ID_LENGTH,
    ChatRequest,
    ChatResponse,
    resolve_session_id,
)
from api.seed import DEMO_CHATBOT_NAME, DEMO_OWNER_EMAIL
from api.services.chat_service import get_or_create_conversation, stream_response

router = APIRouter()
logger = logging.getLogger(__name__)

RATE_LIMIT_MAX = 10
RATE_LIMIT_WINDOW = 60


async def _resolve_chatbot_id(chatbot_id: str, db: AsyncSession) -> uuid.UUID:
    """Resolve chatbot_id string to UUID. Handles 'demo' as special case."""
    if chatbot_id == "demo":
        if not settings.demo_mode:
            raise HTTPException(status_code=404, detail="Demo mode not enabled")
        result = await db.execute(
            select(Chatbot).where(
                Chatbot.name == DEMO_CHATBOT_NAME,
                Chatbot.owner_email == DEMO_OWNER_EMAIL,
            )
        )
        demo_chatbot = result.scalar_one_or_none()
        if not demo_chatbot:
            raise HTTPException(status_code=404, detail="Demo chatbot not found")
        return demo_chatbot.id
    try:
        return uuid.UUID(chatbot_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid chatbot ID format")


async def _check_rate_limit(
    redis_client: aioredis.Redis, name: str, limit: int = RATE_LIMIT_MAX
) -> int | None:
    """Count one message for `name`. Returns seconds to wait if over, None if OK."""
    key = f"rate:{name}"
    count = await redis_client.incr(key)
    if count == 1:
        await redis_client.expire(key, RATE_LIMIT_WINDOW)
    if count > limit:
        ttl = await redis_client.ttl(key)
        if ttl < 0:  # the expiry was never set
            await redis_client.expire(key, RATE_LIMIT_WINDOW)
            return RATE_LIMIT_WINDOW
        return max(ttl, 1)
    return None


async def _retry_after(
    redis_client: aioredis.Redis, address: str, session_id: str
) -> int | None:
    """Apply the address limit, then the session limit.

    The caller chooses its session id, so the session limit cannot stand alone.
    """
    retry_after = await _check_rate_limit(
        redis_client, f"address:{address}", settings.chat_messages_per_address
    )
    if retry_after is not None:
        return retry_after
    return await _check_rate_limit(redis_client, f"session:{session_id}")


async def _reserve_monthly_message(
    redis_client: aioredis.Redis, chatbot_id: uuid.UUID, owner_email: str
) -> bool:
    """Count one message for the owner's plan, or for a chatbot with no owner."""
    if owner_email:
        account = owner_email
        limit = get_plan_limit(await get_user_plan(redis_client, owner_email))
    else:
        account = f"chatbot:{chatbot_id}"
        limit = settings.unowned_chatbot_monthly_messages
    return await reserve_message(redis_client, account, limit)


@router.post("/chat/{chatbot_id}", response_model=ChatResponse)
async def chat_rest(
    chatbot_id: str,
    payload: ChatRequest,
    request: Request,
    api_key: str | None = None,
    db: AsyncSession = Depends(get_db),
    redis_client: aioredis.Redis = Depends(get_redis),
):
    """Non-streaming REST chat endpoint."""
    resolved_id = await _resolve_chatbot_id(chatbot_id, db)
    result = await db.execute(
        select(Chatbot).where(Chatbot.id == resolved_id, Chatbot.is_active == True)
    )
    chatbot = result.scalar_one_or_none()
    if not chatbot:
        raise HTTPException(status_code=404, detail="Chatbot not found")

    if api_key and not verify_api_key_hash(api_key, chatbot.api_key_hash):
        raise HTTPException(status_code=403, detail="Invalid API key")

    session_id = resolve_session_id(payload.session_id)
    retry_after = await _retry_after(redis_client, client_address(request), session_id)
    if retry_after is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded"},
            headers={"Retry-After": str(retry_after)},
        )

    if not await _reserve_monthly_message(
        redis_client, resolved_id, chatbot.owner_email or ""
    ):
        raise HTTPException(status_code=429, detail="Monthly message quota exceeded")

    full_response = ""
    async for token in stream_response(resolved_id, session_id, payload.message, db):
        full_response += token

    conv = await get_or_create_conversation(resolved_id, session_id, db)
    return ChatResponse(
        response=full_response,
        session_id=session_id,
        conversation_id=str(conv.id),
    )


@router.websocket("/ws/chat/{chatbot_id}")
async def chat_websocket(
    websocket: WebSocket,
    chatbot_id: str,
    session_id: str | None = None,
    api_key: str | None = None,
    open_session: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    redis_client: aioredis.Redis = Depends(get_redis),
):
    """WebSocket streaming chat endpoint.

    It opens a database session per message, so an idle socket holds no connection.
    """
    # Resolve chatbot_id (handles "demo" string)
    async with open_session() as db:
        try:
            resolved_id = await _resolve_chatbot_id(chatbot_id, db)
        except HTTPException:
            chatbot = None
        else:
            result = await db.execute(
                select(Chatbot).where(
                    Chatbot.id == resolved_id, Chatbot.is_active == True
                )
            )
            chatbot = result.scalar_one_or_none()

    if not chatbot:
        await websocket.close(code=4004)
        return

    if api_key and not verify_api_key_hash(api_key, chatbot.api_key_hash):
        await websocket.close(code=4003)
        return

    if session_id and len(session_id) > MAX_SESSION_ID_LENGTH:
        await websocket.close(code=4000)
        return
    session_id = resolve_session_id(session_id)
    address = client_address(websocket)

    await websocket.accept()
    logger.info(f"WS connected: chatbot={chatbot_id} session={session_id}")

    owner_email = chatbot.owner_email or ""

    try:
        while True:
            user_message = await websocket.receive_text()

            if user_message.strip() == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            if len(user_message) > settings.max_message_length:
                await websocket.send_json(
                    {"type": "error", "content": "Message too long"}
                )
                continue

            retry_after = await _retry_after(redis_client, address, session_id)
            if retry_after is not None:
                await websocket.send_json(
                    {
                        "type": "error",
                        "content": "Rate limit exceeded",
                    }
                )
                await websocket.close(code=4029)
                return

            if not await _reserve_monthly_message(
                redis_client, resolved_id, owner_email
            ):
                await websocket.send_json(
                    {"type": "error", "content": "Monthly message quota exceeded"}
                )
                await websocket.close(code=4029)
                return

            await websocket.send_json({"type": "start"})

            try:
                async with open_session() as db:
                    async for token in stream_response(
                        resolved_id, session_id, user_message, db
                    ):
                        await websocket.send_json({"type": "token", "content": token})
                await websocket.send_json({"type": "end"})
            except Exception as e:
                logger.error(f"Stream error: {e}")
                await websocket.send_json(
                    {"type": "error", "content": "An error occurred"}
                )

    except WebSocketDisconnect:
        logger.info(f"WS disconnected: session={session_id}")
    except Exception as e:
        logger.error(f"WS error: {e}", exc_info=True)
