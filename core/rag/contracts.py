from uuid import UUID
from pydantic import Field
from core.contracts import Contract


class Chunk(Contract):
    id: UUID
    source_id: UUID
    version: int = Field(ge=1)
    source_hash: str = Field(pattern="^[0-9a-f]{64}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=2000)
    title: str
    synthetic: bool = False


class Snapshot(Contract):
    user_id: UUID
    organization_id: UUID
    authz_version: int = Field(ge=1)
    query: str = Field(max_length=21000)
    chunks: tuple[Chunk, ...] = Field(max_length=12)
    quarantined: tuple[UUID, ...] = ()
    product: str = Field(default="", max_length=150)
    product_release: str = Field(default="", max_length=100)
