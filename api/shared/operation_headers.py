from typing import Annotated

from fastapi import Header


IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9_-]{16,96}$")]
