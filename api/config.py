from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Values published in this repo: the defaults below and past .env.example values.
PUBLISHED_SECRETS = frozenset(
    {
        "dev-admin-key",
        "dev-secret-key",
        "dev-jwt-secret",
        "change-me-in-production",
        "your-jwt-secret",
        "whsec_...",
    }
)
MIN_SECRET_LENGTH = 16

# The start commands close a WebSocket that sends a larger frame (--ws-max-size).
WEBSOCKET_FRAME_BYTES = 65536
UTF8_MAX_BYTES = 4  # per character


def is_private_secret(value: str, min_length: int = 1) -> bool:
    """False for a blank, short or published value. `docker --env-file` keeps quotes."""
    bare = value.strip().strip("\"'").strip()
    return len(bare) >= min_length and bare not in PUBLISHED_SECRETS


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: str = (
        "postgresql+asyncpg://chatbot:chatbot@localhost:5432/chatbot_widget"
    )
    redis_url: str = "redis://localhost:6379/0"
    anthropic_api_key: str = ""
    admin_key: str = "dev-admin-key"
    secret_key: str = "dev-secret-key"
    environment: str = "development"

    # Widget defaults
    default_system_prompt: str = (
        "You are a helpful assistant. Answer questions concisely and helpfully "
        "based on the provided context. If you don't know something, say so."
    )

    # Supabase auth
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_jwt_secret: str = "dev-jwt-secret"

    # Stripe billing
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_pro_price_id: str = ""
    stripe_business_price_id: str = ""

    # Demo mode: skips auth and Stripe, so it only starts in development
    demo_mode: bool = False

    @model_validator(mode="after")
    def _check_deploy_settings(self) -> "Settings":
        if self.environment == "development":
            return self
        if self.demo_mode:
            raise ValueError(f"DEMO_MODE is not allowed in {self.environment}")
        unset = [
            name
            for name in ("admin_key", "secret_key", "supabase_jwt_secret")
            if not is_private_secret(getattr(self, name), MIN_SECRET_LENGTH)
        ]
        if self.stripe_secret_key and not is_private_secret(self.stripe_webhook_secret):
            unset.append("stripe_webhook_secret")
        if unset:
            raise ValueError(
                f"In {self.environment}, set a private value "
                f"(keys: {MIN_SECRET_LENGTH}+ characters) for: {', '.join(unset)}"
            )
        return self

    # Chat limits. The session limit (api/routes/chat.py) applies as well.
    chat_messages_per_address: int = Field(default=30, ge=1)  # per 60 seconds
    unowned_chatbot_monthly_messages: int = Field(default=5000, ge=1)
    max_message_length: int = Field(  # characters
        default=4000, ge=1, le=WEBSOCKET_FRAME_BYTES // UTF8_MAX_BYTES
    )
    # Proxies between callers and the API. Leave 0 if callers can also reach the
    # API directly: with 1 or more, X-Forwarded-For decides the caller's address.
    trusted_proxy_hops: int = Field(default=0, ge=0)

    # Gemini embedding
    gemini_api_key: str = ""

    # RAG settings
    embedding_model: str = "gemini-embedding-2-preview"
    embedding_dim: int = 768
    retrieval_top_k: int = 5
    chunk_size: int = 400
    chunk_overlap: int = 50
    rag_low_confidence_threshold: float = 0.7


settings = Settings()
