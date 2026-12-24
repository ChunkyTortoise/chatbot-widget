import uuid

from pydantic import BaseModel, Field

from api.config import settings

MAX_SESSION_ID_LENGTH = 100  # conversations.session_id


def resolve_session_id(session_id: str | None) -> str:
    """The caller's session id, or a new one if it sent none.

    "default" names no particular caller, so it counts as none.
    """
    if session_id is None or session_id.strip() in ("", "default"):
        return f"sess_{uuid.uuid4().hex}"
    return session_id


class ChatRequest(BaseModel):
    message: str = Field(max_length=settings.max_message_length)
    session_id: str | None = Field(default=None, max_length=MAX_SESSION_ID_LENGTH)


class ChatResponse(BaseModel):
    response: str
    session_id: str
    conversation_id: str
