from pydantic import BaseModel, Field


class ConversationPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    model: str | None = None
    auto_compress: bool | None = None
    context_limit: int | None = Field(default=None, ge=1000, le=1000000)


class CompressRequest(BaseModel):
    keep_tokens: int | None = Field(default=None, ge=1000, le=600000)
