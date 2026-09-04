from decimal import Decimal

from pydantic import BaseModel, Field


class ScopedConfig(BaseModel):
    api_url: str
    api_token: str | None = None
    count_stream_endpoint: str | None = None
    count_stream_cache_ttl_minutes: float = Field(default=15, ge=0)
    unlock_balance_threshold: Decimal | None = Field(
        default=None,
        ge=0,
        decimal_places=2,
    )
    unlock_endpoint: str | None = None
    notification_feishu_app_id: str | None = None
    notification_feishu_chat_id: str | None = None


class Config(BaseModel):
    rhythmnest: ScopedConfig
