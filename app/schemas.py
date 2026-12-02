from pydantic import BaseModel, Field


class RegisterRequest(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class ChatRequest(BaseModel):
    conversation_id: str | None = None
    content: str = Field(min_length=1, max_length=20000)
    model: str | None = None


class ConversationPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    model: str | None = None
    auto_compress: bool | None = None
    context_limit: int | None = Field(default=None, ge=1000, le=1000000)


class CompressRequest(BaseModel):
    keep_tokens: int | None = Field(default=None, ge=1000, le=600000)
