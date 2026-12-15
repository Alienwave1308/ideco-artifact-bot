"""Validated internal contracts; never construct Principal from user input.

Authentication adapters must resolve trusted identity and current membership
server-side. Freezing a contract does not make it an authorization credential.
"""

from decimal import Decimal
from enum import Enum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


class OrganizationKind(str, Enum):
    IDECO = "ideco"
    PARTNER = "partner"


class Role(str, Enum):
    USER = "user"
    PARTNER = "partner"
    MANAGER = "manager"
    ADMIN = "admin"
    METHODOLOGY_OWNER = "methodology_owner"


class Principal(Contract):
    user_id: UUID
    organization_id: UUID
    organization_kind: OrganizationKind
    roles: frozenset[Role]
    authz_version: int = Field(ge=1)
    active: bool = True

    @model_validator(mode="after")
    def check_role_boundary(self) -> "Principal":
        if self.organization_kind is OrganizationKind.PARTNER:
            if self.roles - {Role.PARTNER}:
                raise ValueError("Partner organizations cannot hold internal roles")
        elif Role.PARTNER in self.roles:
            raise ValueError("Partner role requires a partner organization")
        return self


class Channel(str, Enum):
    TELEGRAM = "telegram"
    MAX = "max"


class ChannelIdentity(Contract):
    channel: Channel
    external_user_id: int = Field(gt=0)


class Action(str, Enum):
    READ = "read"
    DOWNLOAD = "download"
    USE_AS_SOURCE = "use_as_source"
    GENERATE = "generate"
    MANAGE_ACCESS = "manage_access"
    MANAGE_BUDGET = "manage_budget"
    APPROVE_AGENT_VERSION = "approve_agent_version"


class Visibility(str, Enum):
    UNCLASSIFIED = "unclassified"
    INTERNAL_IDECO = "internal_ideco"
    APPROVED_EXTERNAL = "approved_external"
    PRIVATE_USER = "private_user"
    PRIVATE_ORGANIZATION = "private_organization"


class Lifecycle(str, Enum):
    DRAFT = "draft"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    ARCHIVED = "archived"


class MaterialKind(str, Enum):
    SOURCE = "source"
    GENERATED = "generated"


class MaterialResource(Contract):
    id: UUID
    organization_id: UUID
    organization_kind: OrganizationKind
    owner_id: UUID
    version: int = Field(default=1, ge=1)
    visibility: Visibility = Visibility.UNCLASSIFIED
    status: Lifecycle = Lifecycle.DRAFT
    kind: MaterialKind = MaterialKind.SOURCE


class ReviewVerdict(str, Enum):
    PASSED = "passed"
    FAILED = "failed"


class ReviewApproval(Contract):
    material_id: UUID
    material_version: int = Field(ge=1)
    verdict: ReviewVerdict
    blocking: bool = False

    @model_validator(mode="after")
    def check_verdict(self) -> "ReviewApproval":
        if self.verdict is ReviewVerdict.PASSED and self.blocking:
            raise ValueError("Blocking review cannot pass")
        return self


class ResourceScope(Contract):
    """One authorization decision, not a reusable bearer token or ACL cache."""

    user_id: UUID
    organization_id: UUID
    authz_version: int = Field(ge=1)
    action: Action
    resource_id: UUID | None = None
    resource_version: int | None = Field(default=None, ge=1)


class SourceMetadata(Contract):
    resource: MaterialResource
    title: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    review: ReviewApproval | None = None
    synthetic: bool = False


class SourceDocument(SourceMetadata):
    content: str


class TaskKind(str, Enum):
    GENERATE = "generate"
    REVIEW = "review"
    COBRAND = "cobrand"


class JobRequest(Contract):
    # Tenant, roles and budgets are resolved server-side, never request fields.
    task_kind: TaskKind
    brief: str = Field(min_length=1)
    source_ids: tuple[UUID, ...] = ()

    @model_validator(mode="after")
    def check_brief(self) -> "JobRequest":
        if not self.brief.strip():
            raise ValueError("Job brief cannot be blank")
        return self


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    NEEDS_INPUT = "needs_input"
    NEEDS_REVISION = "needs_revision"
    APPROVED = "approved"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobResult(Contract):
    job_id: UUID
    status: JobStatus
    material: MaterialResource | None = None

    @model_validator(mode="after")
    def check_result(self) -> "JobResult":
        if self.status is JobStatus.APPROVED and self.material is None:
            raise ValueError("Approved job requires a material version")
        return self


class ProviderCall(Contract):
    attempt_id: UUID
    job_id: UUID
    user_id: UUID
    organization_id: UUID
    model: str = Field(min_length=1)
    stage: str = Field(min_length=1)
    max_output_tokens: int = Field(gt=0)


class UsageRecord(Contract):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(ge=0)
    provider_request_id: str = Field(min_length=1)
