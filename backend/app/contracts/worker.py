from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from sqlalchemy import select, update

from ..documents.pdf_splitter import extract_pdf_pages
from .evidence import field_clues
from .models import (
    Contract,
    ContractChunk,
    ContractOutbox,
    ContractStageRun,
    ContractTask,
    ContractVersion,
    select_version_chunks,
    utcnow,
)
from .storage import original_pdf

logger = logging.getLogger(__name__)

_TEXT_SPLITTER = RecursiveCharacterTextSplitter(
    separators=["\n\n", "\n", "。", "；", " ", ""], chunk_size=450, chunk_overlap=60,
)


class RejectedDocument(ValueError):
    """A stored file cannot be published by the text PDF pipeline."""


def _reject_ocr(_path: Path, _page: int) -> str:
    raise RejectedDocument("该文件包含需要 OCR 的页面，请上传文本型 PDF。")


def parse_contract_pdf(path: Path) -> list[Document]:
    try:
        reader = PdfReader(path)
        if reader.is_encrypted or len(reader.pages) > 300:
            raise RejectedDocument("请上传未加密且不超过 300 页的文本型 PDF。")
        pages = extract_pdf_pages(path, ocr_page=_reject_ocr)
    except PyPdfError as exc:
        raise RejectedDocument("PDF 无法解析。") from exc
    documents = []
    for page in pages:
        text = "\n".join([page.text, *("\n".join(table) for table in page.tables)])
        documents.extend(
            Document(page_content=part, metadata={"page": page.number})
            for part in _TEXT_SPLITTER.split_text(text)
        )
    if not documents:
        raise RejectedDocument("PDF 未提取到可检索的正文。")
    return documents


def retry_task(session, task_id: UUID) -> bool:
    """Schedule an authorized, failed task with its original checkpoints."""
    task = session.scalar(
        select(ContractTask).where(ContractTask.id == task_id, ContractTask.status == "failed")
        .with_for_update().execution_options(populate_existing=True)
    )
    if task is None:
        return False
    now = utcnow()
    task.attempt_limit = max(task.attempt_limit, task.attempts + 3)
    task.status = "queued"
    task.available_at = now
    task.last_error = None
    session.get(ContractVersion, task.version_id).state = "pending"
    session.add(ContractOutbox(task_id=task.id, kind="index", available_at=now))
    return True


class DocumentWorker:
    """Execute the durable task directly or after delivery from RabbitMQ."""

    def __init__(
        self, session_factory, storage_root, vector_index=None, *, parser=None,
        lease_seconds=600, retry_delay_seconds=10,
    ):
        self._sessions = session_factory
        self._storage_root = Path(storage_root).resolve()
        self._vector_index = vector_index
        self._parse = parser or parse_contract_pdf
        self._lease = timedelta(seconds=lease_seconds)
        self._retry_delay = retry_delay_seconds

    def _claim(self, task_id):
        now = utcnow()
        token = uuid4()
        with self._sessions.begin() as session:
            row = session.execute(
                update(ContractTask)
                .where(
                    ContractTask.id == task_id,
                    ContractTask.status == "queued",
                    ContractTask.available_at <= now,
                )
                .values(
                    status="running", attempts=ContractTask.attempts + 1,
                    lease_until=now + self._lease, lease_token=token,
                )
                .returning(ContractTask.version_id, ContractTask.attempts, ContractTask.stage)
            ).one_or_none()
            if row is not None:
                session.add(ContractStageRun(
                    task_id=task_id, attempt=row.attempts, stage=row.stage,
                    status="running", started_at=now,
                ))
                return row.version_id, row.stage, token
        return None

    def _locked_task(self, session, task_id, token):
        return session.scalar(
            select(ContractTask).where(
                ContractTask.id == task_id, ContractTask.status == "running",
                ContractTask.lease_token == token, ContractTask.lease_until > utcnow(),
            ).with_for_update()
        )

    @staticmethod
    def _close_stage(session, task, status, now):
        session.execute(
            update(ContractStageRun).where(
                ContractStageRun.task_id == task.id, ContractStageRun.attempt == task.attempts,
                ContractStageRun.stage == task.stage, ContractStageRun.status == "running",
            ).values(status=status, finished_at=now)
        )

    def _parse_version(self, version):
        try:
            path = original_pdf(self._storage_root, version.object_key)
        except FileNotFoundError as exc:
            raise RejectedDocument("原件不存在或无法读取。") from exc
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != version.sha256:
            raise RejectedDocument("原件校验失败。")
        chunks = []
        for ordinal, document in enumerate(self._parse(path), 1):
            text = document.page_content.strip()
            if text:
                chunks.append(ContractChunk(
                    id=hashlib.sha256(f"{version.id}:{ordinal}".encode()).hexdigest(),
                    version_id=version.id, tenant_id=version.tenant_id,
                    knowledge_base_id=version.knowledge_base_id, ordinal=ordinal,
                    page=document.metadata.get("page", document.metadata.get("page_start")), text=text,
                ))
        if not chunks:
            raise RejectedDocument("PDF 未提取到可检索的正文。")
        return chunks

    def _save_parse(self, task_id, token, chunks):
        with self._sessions.begin() as session:
            task = self._locked_task(session, task_id, token)
            if task is None:
                return False
            now = utcnow()
            session.add_all(chunks)
            session.get(ContractVersion, task.version_id).field_evidence = field_clues(chunks)
            self._close_stage(session, task, "succeeded", now)
            task.stage = "index"
            task.lease_until = now + self._lease
            session.add(ContractStageRun(
                task_id=task.id, attempt=task.attempts, stage="index",
                status="running", started_at=now,
            ))
            return True

    def _load_chunks(self, version):
        with self._sessions() as session:
            return session.scalars(select_version_chunks(version)).all()

    def _publish(self, task_id, token, version, fingerprint=None):
        with self._sessions.begin() as session:
            task = self._locked_task(session, task_id, token)
            if task is None:
                return False
            now = utcnow()
            self._close_stage(session, task, "succeeded", now)
            session.execute(update(Contract).where(
                Contract.id == version.contract_id,
                Contract.tenant_id == version.tenant_id,
                Contract.knowledge_base_id == version.knowledge_base_id,
                Contract.current_version_no < version.number,
            ).values(current_version_id=version.id, current_version_no=version.number))
            session.execute(update(ContractVersion).where(
                ContractVersion.id == version.id,
                ContractVersion.tenant_id == version.tenant_id,
            ).values(state="ready", vector_index_fingerprint=fingerprint,
                     vector_indexed_at=now if fingerprint else None))
            task.status = "succeeded"
            task.stage = "ready"
            task.last_error = None
            task.lease_until = task.lease_token = None
            return True

    def _record_failure(self, session, task, *, retryable, message, now):
        self._close_stage(session, task, "failed", now)
        task.last_error = message
        task.lease_until = task.lease_token = None
        if retryable and task.attempts < task.attempt_limit:
            task.status = "queued"
            delay = min(300, self._retry_delay * 2 ** min(task.attempts - 1, 5))
            task.available_at = now + timedelta(seconds=delay)
            session.add(ContractOutbox(task_id=task.id, kind="index", available_at=task.available_at))
        else:
            task.status = "failed"
            session.get(ContractVersion, task.version_id).state = "failed"
            session.add(ContractOutbox(task_id=task.id, kind="failed", available_at=now))
        return task.status

    def recover_expired(self) -> int:
        now = utcnow()
        with self._sessions.begin() as session:
            expired = session.scalars(select(ContractTask).where(
                ContractTask.status == "running", ContractTask.lease_until <= now,
            ).order_by(ContractTask.lease_until).limit(50).with_for_update(skip_locked=True)).all()
            for task in expired:
                self._record_failure(
                    session, task, retryable=True, message="Worker 租约过期，可恢复任务。", now=now,
                )
            return len(expired)

    def run(self, task_id: UUID) -> str:
        claim = self._claim(task_id)
        if claim is None:
            return "skipped"
        version_id, stage, token = claim
        try:
            with self._sessions() as session:
                version = session.get(ContractVersion, version_id)
            if stage == "parse":
                if not self._save_parse(task_id, token, self._parse_version(version)):
                    return "skipped"
            chunks = self._load_chunks(version)
            if not chunks:
                raise RejectedDocument("解析检查点没有可检索的分块。")
            fingerprint = self._vector_index.index(version, chunks) if self._vector_index is not None else None
            return "succeeded" if self._publish(task_id, token, version, fingerprint) else "skipped"
        except Exception as error:
            permanent = isinstance(error, RejectedDocument)
            message = str(error) if permanent else "处理失败，请查看任务日志或稍后重试。"
            logger.warning("contract_task_failure task_id=%s error_type=%s", task_id, type(error).__name__)
            with self._sessions.begin() as session:
                task = self._locked_task(session, task_id, token)
                if task is None:
                    return "skipped"
                return self._record_failure(session, task, retryable=not permanent, message=message, now=utcnow())
