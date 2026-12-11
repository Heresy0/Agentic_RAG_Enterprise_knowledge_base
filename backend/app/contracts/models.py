from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Numeric,
    String, Text, UniqueConstraint, Uuid, select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..db.models import (
    Department, DepartmentMembership, KnowledgeBase, KnowledgeBaseDepartmentGrant,
    KnowledgeBaseUserGrant, Tenant, User,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ContractBase(DeclarativeBase):
    pass


# The contract deployment needs the existing identity and library ACL tables only.
for access_model in (Tenant, User, Department, DepartmentMembership, KnowledgeBase,
                     KnowledgeBaseDepartmentGrant, KnowledgeBaseUserGrant):
    access_model.__table__.to_metadata(ContractBase.metadata)


class Contract(ContractBase):
    __tablename__ = "contracts"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "knowledge_base_id"],
                             ["knowledge_bases.tenant_id", "knowledge_bases.id"]),
        ForeignKeyConstraint(["tenant_id", "knowledge_base_id", "id", "current_version_id"],
                             ["contract_versions.tenant_id", "contract_versions.knowledge_base_id",
                              "contract_versions.contract_id", "contract_versions.id"],
                             name="fk_contract_current_version", use_alter=True),
        UniqueConstraint("tenant_id", "knowledge_base_id", "id"),
        UniqueConstraint("tenant_id", "number"),
        Index("ix_contracts_tenant_library", "tenant_id", "knowledge_base_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(Uuid)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid)
    number: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(60))
    current_version_id: Mapped[UUID | None] = mapped_column(Uuid)
    current_version_no: Mapped[int] = mapped_column(default=0)
    latest_version_no: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ContractVersion(ContractBase):
    __tablename__ = "contract_versions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "knowledge_base_id", "contract_id"],
                             ["contracts.tenant_id", "contracts.knowledge_base_id", "contracts.id"]),
        UniqueConstraint("tenant_id", "knowledge_base_id", "contract_id", "id"),
        UniqueConstraint("tenant_id", "knowledge_base_id", "id"),
        UniqueConstraint("contract_id", "number"),
        UniqueConstraint("contract_id", "sha256"),
        Index("ix_contract_versions_tenant_party_a", "tenant_id", "party_a"),
        Index("ix_contract_versions_tenant_party_b", "tenant_id", "party_b"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    contract_id: Mapped[UUID] = mapped_column(Uuid)
    tenant_id: Mapped[UUID] = mapped_column(Uuid)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid)
    number: Mapped[int]
    filename: Mapped[str] = mapped_column(String(240))
    object_key: Mapped[str] = mapped_column(String(60), unique=True)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int]
    state: Mapped[str] = mapped_column(String(20), default="pending")
    vector_index_fingerprint: Mapped[str | None] = mapped_column(String(64))
    vector_indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    party_a: Mapped[str | None] = mapped_column(String(200))
    party_b: Mapped[str | None] = mapped_column(String(200))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    currency: Mapped[str | None] = mapped_column(String(3))
    signed_on: Mapped[date | None] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    field_evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ContractChunk(ContractBase):
    __tablename__ = "contract_chunks"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "knowledge_base_id", "version_id"],
                             ["contract_versions.tenant_id", "contract_versions.knowledge_base_id",
                              "contract_versions.id"]),
        UniqueConstraint("version_id", "ordinal"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[UUID] = mapped_column(Uuid)
    tenant_id: Mapped[UUID] = mapped_column(Uuid)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid)
    ordinal: Mapped[int]
    page: Mapped[int | None]
    text: Mapped[str] = mapped_column(Text)


def select_version_chunks(version):
    return select(ContractChunk).where(
        ContractChunk.version_id == version.id,
        ContractChunk.tenant_id == version.tenant_id,
        ContractChunk.knowledge_base_id == version.knowledge_base_id,
    ).order_by(ContractChunk.ordinal, ContractChunk.id)


class ContractTask(ContractBase):
    __tablename__ = "contract_tasks"
    __table_args__ = (Index("ix_contract_tasks_lease", "status", "lease_until"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("contract_versions.id"), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    stage: Mapped[str] = mapped_column(String(20), default="parse")
    attempts: Mapped[int] = mapped_column(default=0)
    attempt_limit: Mapped[int] = mapped_column(default=3)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    last_error: Mapped[str | None] = mapped_column(String(300))


class ContractStageRun(ContractBase):
    __tablename__ = "contract_stage_runs"

    task_id: Mapped[UUID] = mapped_column(ForeignKey("contract_tasks.id"), primary_key=True)
    attempt: Mapped[int] = mapped_column(primary_key=True)
    stage: Mapped[str] = mapped_column(String(20), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ContractOutbox(ContractBase):
    __tablename__ = "contract_outbox"
    __table_args__ = (Index("ix_contract_outbox_pending", "published_at", "available_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    task_id: Mapped[UUID] = mapped_column(ForeignKey("contract_tasks.id"))
    kind: Mapped[str] = mapped_column(String(20), default="index")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ContractAudit(ContractBase):
    __tablename__ = "contract_audit"
    __table_args__ = (Index("ix_contract_audit_scope", "tenant_id", "contract_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(Uuid)
    actor_id: Mapped[UUID] = mapped_column(Uuid)
    contract_id: Mapped[UUID] = mapped_column(ForeignKey("contracts.id"))
    version_id: Mapped[UUID | None] = mapped_column(ForeignKey("contract_versions.id"))
    action: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
