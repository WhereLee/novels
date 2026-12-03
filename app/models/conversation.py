import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    summary: Mapped[str | None] = mapped_column(Text)
    summary_until_id: Mapped[int | None] = mapped_column(BigInteger)
    summary_from_offset: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )
    context_tokens: Mapped[int] = mapped_column(
        BigInteger, server_default=text("0"), nullable=False
    )
    last_context_chars: Mapped[int] = mapped_column(
        BigInteger, server_default=text("0"), nullable=False
    )
    auto_compress: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), nullable=False
    )
    context_limit: Mapped[int | None] = mapped_column(Integer)
