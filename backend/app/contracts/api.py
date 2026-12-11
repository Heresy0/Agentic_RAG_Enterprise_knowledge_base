import re
from time import monotonic
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db.dependencies import get_database_session
from ..db.models import KnowledgeBase
from ..governance.tenant_rate_limiter import RateLimiterUnavailable
from ..security.authorization import AuthorizationService, PERMISSION_LEVELS
from ..security.dependencies import get_current_principal
from ..security.principal import Principal
from .evidence import payment_excerpt
from .models import Contract, ContractAudit, ContractOutbox, ContractTask, ContractVersion
from .schemas import ContractCompare, ContractCreate, ContractEdit, ContractFields, ContractListFilters
from .search import find_evidence, is_payment_question
from .storage import InvalidContractFile, original_pdf, store_pdf
from .worker import retry_task


router = APIRouter(prefix="/api")
Database = Annotated[Session, Depends(get_database_session)]
Identity = Annotated[Principal, Depends(get_current_principal)]
_COMPARE_LIMIT = 20
_RERANK_WINDOW_SECONDS = 6.0
_SIGNED_WITH = re.compile(r"(?:与|和|跟)\s*([^，。？！、\n]{1,80}?)\s*(?:签订|签署|签了)")
_PARTY_IN_QUESTION = re.compile(r"^\s*([^，。？！、\n]{1,80}?)\s*的(?:所有)?合同")


def _permission(database, identity, library_id, required="viewer"):
    permission = AuthorizationService(database).get_permission(
        principal=identity, knowledge_base_id=library_id,
    )
    if PERMISSION_LEVELS.get(permission, 0) < PERMISSION_LEVELS[required]:
        raise HTTPException(404, "该资源不存在或无权访问。")
    return permission


def _contract(database, identity, contract_id, required="viewer", *, lock=False):
    statement = select(Contract).where(Contract.id == contract_id, Contract.tenant_id == identity.tenant_id)
    record = database.scalar(statement.with_for_update().execution_options(populate_existing=True) if lock else statement)
    if record is None:
        raise HTTPException(404, "合同不存在或无权访问。")
    _permission(database, identity, record.knowledge_base_id, required)
    return record


def _version(database, record, version_id, *, lock=False):
    statement = select(ContractVersion).where(
        ContractVersion.contract_id == record.id, ContractVersion.id == version_id,
        ContractVersion.tenant_id == record.tenant_id, ContractVersion.knowledge_base_id == record.knowledge_base_id,
    )
    result = database.scalar(statement.with_for_update() if lock else statement)
    if result is None:
        raise HTTPException(404, "版本不存在。")
    return result


def _audit(database, identity, record, action, version_id=None):
    database.add(ContractAudit(tenant_id=identity.tenant_id, actor_id=identity.user_id,
                               contract_id=record.id, version_id=version_id, action=action))


def _fields(version):
    return {
        "party_a": version.party_a if version else None,
        "party_b": version.party_b if version else None,
        "amount": str(version.amount) if version and version.amount is not None else None,
        "currency": version.currency if version else None,
        "signed_on": version.signed_on if version else None,
        "expires_on": version.expires_on if version else None,
    }


def _record_response(record, version=None):
    return {"id": record.id, "library_id": record.knowledge_base_id, "number": record.number,
            "title": record.title, "kind": record.kind, "current_version_id": record.current_version_id,
            "current_version_no": record.current_version_no, "latest_version_no": record.latest_version_no,
            **_fields(version)}


def _task_response(task):
    if task is None:
        return None
    return {"id": task.id, "version_id": task.version_id, "status": task.status,
            "stage": task.stage, "attempts": task.attempts, "last_error": task.last_error}


def _version_response(version, task):
    return {"id": version.id, "number": version.number, "filename": version.filename,
            "state": version.state, "created_at": version.created_at,
            "field_evidence": version.field_evidence, "task": _task_response(task), **_fields(version)}


def _validate_fields(fields):
    if fields["amount"] is not None and fields["currency"] is None:
        raise HTTPException(422, "请同时填写金额和币种。")
    if fields["signed_on"] and fields["expires_on"] and fields["signed_on"] > fields["expires_on"]:
        raise HTTPException(422, "到期日应在签署日当天或之后。")


def _matching_contracts(database, identity, filters, *, ids=None, version_id=None, party=None, scope=None):
    if filters.minimum_amount is not None and not filters.currency:
        raise HTTPException(422, "按金额筛选时需要指定币种。")
    if filters.expires_from and filters.expires_to and filters.expires_from > filters.expires_to:
        raise HTTPException(422, "到期日筛选起点应早于或等于终点。")
    if scope is None:
        scope = AuthorizationService(database).list_readable_knowledge_base_ids(principal=identity)
    conditions = [Contract.tenant_id == identity.tenant_id, Contract.knowledge_base_id.in_(scope)]
    if filters.library_id is not None:
        conditions.append(Contract.knowledge_base_id == filters.library_id)
    if ids is not None:
        conditions.append(Contract.id.in_(ids))
    if version_id is not None:
        conditions.append(ContractVersion.id == version_id)
    party = party or filters.party
    if party:
        normalized = "".join(party.split()).casefold()
        conditions.append(or_(*(func.lower(func.replace(column, " ", "")) == normalized
                                for column in (ContractVersion.party_a, ContractVersion.party_b))))
    for value, predicate in (
        (filters.minimum_amount, ContractVersion.amount >= filters.minimum_amount
         if filters.minimum_amount is not None else None),
        (filters.currency, ContractVersion.currency == filters.currency),
        (filters.expires_from, ContractVersion.expires_on >= filters.expires_from
         if filters.expires_from is not None else None),
        (filters.expires_to, ContractVersion.expires_on <= filters.expires_to
         if filters.expires_to is not None else None),
    ):
        if value is not None:
            conditions.append(predicate)
    return select(Contract, ContractVersion).outerjoin(ContractVersion, and_(
        ContractVersion.contract_id == Contract.id,
        ContractVersion.tenant_id == Contract.tenant_id,
        ContractVersion.knowledge_base_id == Contract.knowledge_base_id,
        ContractVersion.id == (version_id if version_id is not None else Contract.current_version_id),
    )).where(*conditions)


@router.get("/contract-libraries")
def libraries(database: Database, identity: Identity):
    permissions = AuthorizationService(database).list_permissions(principal=identity)
    rows = database.scalars(select(KnowledgeBase).where(
        KnowledgeBase.id.in_(permissions), KnowledgeBase.tenant_id == identity.tenant_id,
    ).order_by(KnowledgeBase.name)).all()
    return [{"id": row.id, "name": row.name, "permission": permissions[row.id]} for row in rows]


@router.get("/contracts")
def list_contracts(filters: Annotated[ContractListFilters, Query()], database: Database, identity: Identity):
    matching = _matching_contracts(database, identity, filters)
    total = database.scalar(select(func.count()).select_from(matching.subquery()))
    page = database.execute(matching.order_by(Contract.created_at.desc(), Contract.id)
                            .offset(filters.offset).limit(filters.limit)).all()
    return {"items": [_record_response(contract, version) for contract, version in page], "total": total}


@router.post("/contracts", status_code=201)
def create_contract(payload: ContractCreate, database: Database, identity: Identity):
    _permission(database, identity, payload.library_id, "editor")
    record = Contract(id=uuid4(), tenant_id=identity.tenant_id, knowledge_base_id=payload.library_id,
                      number=payload.number, title=payload.title, kind=payload.kind)
    database.add(record)
    try:
        database.flush()
        _audit(database, identity, record, "contract.created")
        database.commit()
    except IntegrityError as exc:
        database.rollback()
        raise HTTPException(409, "合同编号已存在或授权库已变化。") from exc
    return _record_response(record)


@router.post("/contracts/compare")
def compare(payload: ContractCompare, request: Request, database: Database, identity: Identity):
    if not is_payment_question(payload.question):
        raise HTTPException(422, "当前支持付款条款查询与比较。")
    if payload.version_id and (not payload.contract_ids or len(payload.contract_ids) != 1):
        raise HTTPException(422, "指定历史版本时请选择一份合同。")
    limiter = request.app.state.rate_limiter
    if limiter is not None:
        try:
            quota = limiter.consume(tenant_id=identity.tenant_id, resource="comparison", limit=30, window_seconds=60)
        except RateLimiterUnavailable as exc:
            raise HTTPException(503, "查询限流暂不可用。") from exc
        if not quota.allowed:
            raise HTTPException(429, "查询过于频繁。", headers={"Retry-After": str(quota.reset_after_seconds)})
    match = None
    if not payload.party and not payload.contract_ids:
        question = re.sub(r"^(?:请|帮我|找出|查询|比较|对比|查看|列出)+\s*", "", payload.question)
        match = _SIGNED_WITH.search(question) or _PARTY_IN_QUESTION.search(question)
    inferred_party = match.group(1).strip() if match else None
    authorization = AuthorizationService(database)
    scope = authorization.list_readable_knowledge_base_ids(principal=identity)
    matching = _matching_contracts(database, identity, payload, ids=payload.contract_ids,
                                   version_id=payload.version_id, party=inferred_party, scope=scope)
    count = database.scalar(select(func.count()).select_from(matching.subquery()))
    candidates = database.execute(matching.order_by(Contract.created_at.desc(), Contract.id)
                                  .limit(_COMPARE_LIMIT)).all()
    if payload.version_id and not candidates:
        raise HTTPException(404, "版本不存在或无权访问。")

    vectors = request.app.state.contract_vectors
    indexed = {version.id for _, version in candidates if vectors is not None and version is not None
               and vectors.is_ready(version)}
    query_vector = None
    if vectors is not None and indexed:
        from openai import OpenAIError

        try:
            query_vector = vectors.embed_query(payload.question)
        except (OpenAIError, ValueError):
            request.app.state.query_embedding_failures.inc()
    reranker = request.app.state.contract_reranker
    if reranker is not None and not scope <= authorization.list_readable_knowledge_base_ids(principal=identity):
        raise HTTPException(404, "合同访问范围已变化，请重新查询。")
    rerank_until = monotonic() + _RERANK_WINDOW_SECONDS
    rows = []
    for contract, version in candidates:
        ready = version is not None and version.state == "ready"
        evidence = []
        vector_hits = []
        if ready:
            generation = vectors.generation(version) if query_vector is not None and version.id in indexed else None
            evidence = find_evidence(
                database, version, payload.question,
                query_vector=query_vector if generation is not None else None,
                vector_store=vectors.vector_store if generation is not None else None,
                vector_generation=generation, vector_observer=vector_hits.append,
                reranker=reranker if monotonic() < rerank_until else None,
            )
        status = "evidence" if evidence else "insufficient_evidence" if ready else "not_ready"
        rows.append({"contract_id": contract.id, "title": contract.title,
                     "version_id": version.id if version else None, "version": version.number if version else None,
                     "status": status, "retrieval_mode": "hybrid" if sum(vector_hits) else "lexical" if ready else "none",
                     "evidence": evidence, "summary": payment_excerpt(evidence)})
    if not scope <= authorization.list_readable_knowledge_base_ids(principal=identity):
        raise HTTPException(404, "合同访问范围已变化，请重新查询。")
    summary = request.app.state.payment_summary
    model_results = summary.select(payload.question, rows) if summary is not None else {}
    if summary is not None and not scope <= authorization.list_readable_knowledge_base_ids(principal=identity):
        raise HTTPException(404, "合同访问范围已变化，请重新查询。")
    for row in rows:
        if row["contract_id"] in model_results:
            row["summary"] = model_results[row["contract_id"]]
    return {"count": count, "truncated": count > len(rows), "rows": rows,
            "scope": {"party": payload.party or inferred_party, "topic": "payment"},
            "analysis_mode": "model_assisted" if model_results else "extractive"}


@router.get("/contracts/{contract_id}")
def detail(contract_id: UUID, database: Database, identity: Identity):
    record = _contract(database, identity, contract_id)
    permission = _permission(database, identity, record.knowledge_base_id)
    versions = select(ContractVersion, ContractTask).outerjoin(
        ContractTask, ContractTask.version_id == ContractVersion.id,
    ).where(ContractVersion.contract_id == record.id, ContractVersion.tenant_id == record.tenant_id,
            ContractVersion.knowledge_base_id == record.knowledge_base_id,
    )
    if PERMISSION_LEVELS.get(permission, 0) < PERMISSION_LEVELS["editor"]:
        versions = versions.where(ContractVersion.state == "ready")
    rows = database.execute(versions.order_by(ContractVersion.number.desc())).all()
    current = next((version for version, _ in rows if version.id == record.current_version_id), None)
    return {**_record_response(record, current), "versions": [_version_response(*entry) for entry in rows]}


@router.patch("/contracts/{contract_id}")
def edit(contract_id: UUID, payload: ContractEdit, database: Database, identity: Identity):
    record = _contract(database, identity, contract_id, "editor", lock=True)
    record.title, record.kind = payload.title, payload.kind
    _audit(database, identity, record, "contract.edited")
    current = _version(database, record, record.current_version_id) if record.current_version_id else None
    database.commit()
    return _record_response(record, current)


@router.post("/contracts/{contract_id}/versions", status_code=202)
def upload(contract_id: UUID, request: Request, database: Database, identity: Identity,
           file: Annotated[UploadFile, File()], fields: Annotated[str, Form()] = "{}"):
    _contract(database, identity, contract_id, "editor")
    filename = (file.filename or "").replace("\\", "/").split("/")[-1].strip()
    if (not filename.lower().endswith(".pdf") or len(filename) > 240
            or any(ord(char) < 32 for char in filename)):
        raise HTTPException(422, "请选择受支持的 PDF 文件。")
    try:
        version_fields = ContractFields.model_validate_json(fields).model_dump()
    except ValidationError as exc:
        raise HTTPException(422, "版本字段格式有误。") from exc
    _validate_fields(version_fields)
    settings = request.app.state.settings
    try:
        key, digest, size = store_pdf(settings.storage_root, file.file, settings.max_upload_bytes)
    except InvalidContractFile as exc:
        raise HTTPException(422, str(exc)) from exc

    record = _contract(database, identity, contract_id, "editor", lock=True)
    prior = database.scalar(select(ContractVersion).where(
        ContractVersion.contract_id == record.id, ContractVersion.tenant_id == record.tenant_id,
        ContractVersion.sha256 == digest,
    ))
    if prior is not None:
        (settings.storage_root / key).unlink(missing_ok=True)
        return _version_response(prior, database.scalar(select(ContractTask).where(ContractTask.version_id == prior.id)))

    record.latest_version_no += 1
    version = ContractVersion(id=uuid4(), contract_id=record.id, tenant_id=record.tenant_id,
                              knowledge_base_id=record.knowledge_base_id, number=record.latest_version_no,
                              filename=filename, object_key=key, sha256=digest, size_bytes=size, **version_fields)
    database.add(version)
    database.flush()
    task = ContractTask(id=uuid4(), version_id=version.id)
    database.add(task)
    database.flush()
    database.add(ContractOutbox(task_id=task.id))
    _audit(database, identity, record, "contract.version_uploaded", version.id)
    database.commit()
    return _version_response(version, task)


@router.patch("/contracts/{contract_id}/versions/{version_id}/fields")
def update_fields(contract_id: UUID, version_id: UUID, payload: ContractFields, database: Database, identity: Identity):
    record = _contract(database, identity, contract_id, "editor")
    version = _version(database, record, version_id, lock=True)
    changes = payload.model_dump(exclude_unset=True)
    current = {name: getattr(version, name) for name in ContractFields.model_fields}
    _validate_fields({**current, **changes})
    for field, value in changes.items():
        setattr(version, field, value)
    _audit(database, identity, record, "contract.fields_reviewed", version.id)
    database.commit()
    return _version_response(version, database.scalar(select(ContractTask).where(ContractTask.version_id == version.id)))


@router.get("/contracts/{contract_id}/versions/{version_id}/file")
def download(contract_id: UUID, version_id: UUID, request: Request, database: Database, identity: Identity):
    record = _contract(database, identity, contract_id)
    version = _version(database, record, version_id)
    if version.state != "ready":
        _permission(database, identity, record.knowledge_base_id, "editor")
    try:
        path = original_pdf(request.app.state.settings.storage_root, version.object_key)
    except FileNotFoundError as exc:
        raise HTTPException(404, "原件不可用。") from exc
    return FileResponse(path, media_type="application/pdf", filename=version.filename,
                        content_disposition_type="inline",
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def _authorized_task(task_id, database, identity, required="viewer"):
    row = database.execute(select(ContractTask, ContractVersion).join(
        ContractVersion, ContractVersion.id == ContractTask.version_id,
    ).where(ContractTask.id == task_id, ContractVersion.tenant_id == identity.tenant_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "任务不存在或无权访问。")
    task, version = row
    record = _contract(database, identity, version.contract_id, required)
    return task, version, record


@router.get("/contract-tasks/{task_id}")
def task_detail(task_id: UUID, database: Database, identity: Identity):
    task, version, record = _authorized_task(task_id, database, identity)
    if version.state != "ready":
        _permission(database, identity, record.knowledge_base_id, "editor")
    return _task_response(task)


@router.post("/contract-tasks/{task_id}/retry", status_code=202)
def retry(task_id: UUID, database: Database, identity: Identity):
    task, version, record = _authorized_task(task_id, database, identity, "editor")
    if not retry_task(database, task.id):
        raise HTTPException(409, "只有失败任务可以重试。")
    _audit(database, identity, record, "contract.task_retried", version.id)
    database.commit()
    database.refresh(task)
    return _task_response(task)
