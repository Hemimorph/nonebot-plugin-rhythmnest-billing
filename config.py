from pydantic import BaseModel, Field


class ScopedConfig(BaseModel):
    api_url: str
    api_token: str | None = None
    count_stream_endpoint: str | None = None
    count_stream_cache_ttl_minutes: float = Field(default=15, ge=0)
    notification_feishu_app_id: str | None = None
    notification_feishu_chat_id: str | None = None


class Config(BaseModel):
    rhythmnest: ScopedConfig
