import json
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.contracts.config import ContractSettings
from backend.app.contracts.main import create_app
from backend.app.contracts.models import ContractBase, ContractChunk
from backend.app.contracts.search import _has_payment_clause
from backend.app.contracts.worker import DocumentWorker, RejectedDocument
from backend.app.db.models import KnowledgeBase, KnowledgeBaseUserGrant, Tenant, User
from backend.app.db.session import create_session_factory
from backend.app.knowledge.retrieval.reranker import BaseReranker, RerankResult
from backend.app.security.oidc import OidcClaims, TokenVerificationError


def auth(subject="editor"):
    return {"Authorization": f"Bearer {subject}"}


class StubTokenVerifier:
    def verify(self, token):
        if token not in {"editor", "viewer", "outsider"}:
            raise TokenVerificationError("测试令牌无效")
        return OidcClaims(subject=token)


@dataclass
class ContractWorkspace:
    client: TestClient
    sessions: sessionmaker[Session]
    storage: Path
    library: UUID
    foreign_library: UUID
    tenant: UUID
    viewer: UUID


@pytest.fixture
def workspace(tmp_path):
    url = f"sqlite:///{(tmp_path / 'metadata.sqlite').as_posix()}"
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    ContractBase.metadata.create_all(engine)
    sessions = create_session_factory(engine)
    with sessions.begin() as session:
        home, foreign = Tenant(name="合同租户"), Tenant(name="其他租户")
        session.add_all([home, foreign])
        session.flush()
        library = KnowledgeBase(tenant_id=home.id, name="本租户合同库", visibility="restricted")
        foreign_library = KnowledgeBase(tenant_id=foreign.id, name="外租户合同库", visibility="restricted")
        editor = User(tenant_id=home.id, external_subject="editor", name="合同编辑者")
        viewer = User(tenant_id=home.id, external_subject="viewer", name="合同查阅者")
        outsider = User(tenant_id=foreign.id, external_subject="outsider", name="外租户用户")
        session.add_all([library, foreign_library, editor, viewer, outsider])
        session.flush()
        session.add_all([
            KnowledgeBaseUserGrant(tenant_id=user.tenant_id, knowledge_base_id=scope.id, user_id=user.id,
                                   permission=permission)
            for user, scope, permission in [(editor, library, "editor"), (viewer, library, "viewer"),
                                            (outsider, foreign_library, "editor")]
        ])
    storage = tmp_path / "managed"
    config = ContractSettings(url, storage, "https://issuer.example/realms/contracts",
                              "https://issuer.example/certs", "contracts", "contract-workspace")
    app = create_app(config, session_factory=sessions, token_verifier=StubTokenVerifier())
    try:
        with TestClient(app) as client:
            yield ContractWorkspace(client, sessions, storage, library.id, foreign_library.id, home.id, viewer.id)
    finally:
        engine.dispose()


def make_pdf(*pages):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({
            NameObject("/Fi"): font,
        })})
        content = DecodedStreamObject()
        content.set_data(f"BT /Fi 14 Tf 60 700 Td ({text}) Tj ET".encode("ascii"))
        page.replace_contents(content)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def create_record(workspace, number, *, subject="editor", library=None):
    response = workspace.client.post("/api/contracts", headers=auth(subject), json={
        "library_id": str(library or workspace.library), "number": number,
        "title": f"合成合同 {number}", "kind": "procurement",
    })
    assert response.status_code == 201, response.text
    return response.json()["id"]


def upload(workspace, record, payload, fields=None, filename="contract.pdf", *, subject="editor"):
    response = workspace.client.post(
        f"/api/contracts/{record}/versions", headers=auth(subject),
        files={"file": (filename, payload, "application/pdf")},
        data={"fields": json.dumps(fields or {}, ensure_ascii=False)},
    )
    assert response.status_code == 202, response.text
    return response.json()


def run_job(workspace, version, **kwargs):
    return DocumentWorker(workspace.sessions, workspace.storage, **kwargs).run(UUID(version["task"]["id"]))


def file_url(record, version):
    return f"/api/contracts/{record}/versions/{version['id']}/file"


@pytest.mark.parametrize(("clause", "expected"), (
    ("验收合格后的第二个工作日付清余款。", True),
    ("签收结算单并不意味着采购方确认本期付款期限。", False),
    ("发票送达不代表确认付款期限，但甲方须在服务验收后十日内付清合同款。", True),
))
def test_payment_recognition_separates_obligations_from_non_commitment(clause, expected):
    assert _has_payment_clause(clause) is expected


def test_upload_deduplicates_and_comparison_pins_the_exact_version_and_page(workspace):
    client = workspace.client
    record = create_record(workspace, "PO-001")
    original = make_pdf("Scope and parties", "Payment shall be due within 30 days after invoice.")
    fields = {"party_a": "A 公司", "party_b": "B 公司", "amount": "150.55", "currency": "CNY",
              "signed_on": "2026-01-01", "expires_on": "2027-01-01"}
    first = upload(workspace, record, original, fields)
    duplicate = upload(workspace, record, original, fields, filename="duplicate.pdf")
    assert first["id"] == duplicate["id"]
    assert first["task"]["id"] == duplicate["task"]["id"]
    assert len(list(workspace.storage.glob("*.pdf"))) == 1
    task_path = f"/api/contract-tasks/{first['task']['id']}"
    assert client.get(task_path, headers=auth()).json()["status"] == "queued"
    assert client.get(file_url(record, first), headers=auth("viewer")).status_code == 404
    assert run_job(workspace, first) == "succeeded"
    assert client.get(task_path, headers=auth()).json()["stage"] == "ready"

    revised = make_pdf("Payment shall be due within 15 days after invoice.")
    second = upload(workspace, record, revised, fields)
    assert second["number"] == 2
    assert run_job(workspace, second) == "succeeded"
    detail = client.get(f"/api/contracts/{record}", headers=auth("viewer")).json()
    assert detail["current_version_id"] == second["id"]
    assert [item["id"] for item in detail["versions"]] == [second["id"], first["id"]]

    result = client.post("/api/contracts/compare", headers=auth("viewer"), json={
        "question": "比较与 A 公司签订的合同付款期限",
    })
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["count"] == 1, body
    row = body["rows"][0]
    assert row["version_id"] == second["id"]
    assert row["status"] == "evidence"
    assert row["evidence"][0]["page"] == 1 and "15 days" in row["evidence"][0]["text"]

    historical = client.post("/api/contracts/compare", headers=auth("viewer"), json={
        "question": "付款期限", "contract_ids": [record], "version_id": first["id"],
    }).json()["rows"][0]
    assert historical["version_id"] == first["id"]
    assert historical["evidence"][0]["page"] == 2 and "30 days" in historical["evidence"][0]["text"]
    pdf = client.get(file_url(record, first), headers=auth("viewer"))
    assert pdf.status_code == 200 and pdf.content == original
    assert pdf.headers["content-type"] == "application/pdf"
    assert "no-store" in pdf.headers["cache-control"]

    filtered = client.get("/api/contracts", headers=auth("viewer"), params={
        "party": "A公司", "minimum_amount": "150.55", "currency": "CNY",
        "expires_from": "2027-01-01", "expires_to": "2027-01-01",
    }).json()
    assert [item["id"] for item in filtered["items"]] == [record]
    assert client.get("/api/contracts", headers=auth(), params={"minimum_amount": 1}).status_code == 422
    assert client.get("/api/contracts", headers=auth(), params={"currency": "USD"}).json()["total"] == 0


def test_route_uses_only_verified_index_generations_and_reports_actual_fusion(workspace):
    record = create_record(workspace, "HYBRID")
    previous = upload(workspace, record, make_pdf("Payment is due within 30 days after invoice."))
    current = upload(workspace, record, make_pdf("Payment is due within 45 days after invoice."))
    for version in (previous, current):
        assert run_job(workspace, version) == "succeeded"

    version_id = UUID(previous["id"])
    generation = "a" * 32
    with workspace.sessions() as db:
        chunk_id = db.scalar(select(ContractChunk.id).where(ContractChunk.version_id == version_id))
    row = {"chunk_id": chunk_id, "tenant_id": str(workspace.tenant),
           "knowledge_base_id": str(workspace.library), "generation": generation,
           "document_id": str(version_id), "distance": 0.9}
    calls, rank_calls = [], []

    class VectorService:
        vector_store = None
        hits = [row]

        def is_ready(self, version):
            return version.id == version_id

        def generation(self, version):
            assert version.id == version_id
            return generation

        def embed_query(self, question):
            calls.append("embed")
            return [1.0] + [0.0] * 1023

        def search(self, *, scope, generations, vector, limit):
            calls.append("search")
            assert scope.tenant_id == workspace.tenant and generations == [generation]
            return self.hits

    class Reranker(BaseReranker):
        def rerank(self, *, query, documents, top_n):
            rank_calls.extend(documents)
            return [RerankResult(0, 1.0)]

    service = VectorService()
    service.vector_store = service
    workspace.client.app.state.contract_vectors = service
    workspace.client.app.state.contract_reranker = Reranker()
    query = {"question": "付款期限", "contract_ids": [record]}
    current_row = workspace.client.post("/api/contracts/compare", headers=auth("viewer"), json=query).json()["rows"][0]
    assert current_row["retrieval_mode"] == "lexical" and calls == []
    assert current_row["version_id"] == current["id"] and any("45 days" in text for text in rank_calls)

    query["version_id"] = previous["id"]
    historical = workspace.client.post("/api/contracts/compare", headers=auth("viewer"), json=query).json()["rows"][0]
    assert historical["retrieval_mode"] == "hybrid" and calls == ["embed", "search"]
    assert "30 days" in historical["evidence"][0]["text"]

    service.hits = [{**row, "knowledge_base_id": str(workspace.foreign_library)}]
    rejected_hit = workspace.client.post("/api/contracts/compare", headers=auth("viewer"), json=query).json()["rows"][0]
    assert rejected_hit["retrieval_mode"] == "lexical"
    assert "30 days" in rejected_hit["evidence"][0]["text"]


def test_comparison_reports_missing_evidence_and_preserves_authorization_after_revocation(workspace):
    client = workspace.client
    assert client.get("/api/contracts").status_code == 401
    assert client.get("/api/contracts", headers=auth("invalid")).status_code == 401
    assert client.post("/api/contracts", headers=auth("viewer"), json={
        "library_id": str(workspace.library), "title": "No rights", "number": "DENIED", "kind": "service",
    }).status_code == 404
    no_evidence = create_record(workspace, "EMPTY")
    version = upload(workspace, no_evidence, make_pdf("This contract describes service scope only."))
    assert run_job(workspace, version) == "succeeded"
    pending = create_record(workspace, "PENDING")
    foreign = create_record(workspace, "EMPTY", subject="outsider", library=workspace.foreign_library)

    comparison = {"question": "付款条件", "contract_ids": [pending, foreign, no_evidence]}
    result = client.post("/api/contracts/compare", headers=auth("viewer"), json=comparison).json()
    assert result["count"] == 2
    assert {row["contract_id"]: row["status"] for row in result["rows"]} == {
        no_evidence: "insufficient_evidence", pending: "not_ready",
    }
    assert client.get(f"/api/contracts/{no_evidence}", headers=auth("outsider")).status_code == 404
    assert client.get(file_url(no_evidence, version), headers=auth("outsider")).status_code == 404
    task_path = f"/api/contract-tasks/{version['task']['id']}"
    assert client.get(task_path, headers=auth("outsider")).status_code == 404

    with workspace.sessions.begin() as session:
        grant = session.get(KnowledgeBaseUserGrant, (workspace.tenant, workspace.library, workspace.viewer))
        session.delete(grant)
    assert client.get(f"/api/contracts/{no_evidence}", headers=auth("viewer")).status_code == 404
    assert client.get(file_url(no_evidence, version), headers=auth("viewer")).status_code == 404
    assert client.get(task_path, headers=auth("viewer")).status_code == 404
    assert client.get("/api/contracts", headers=auth("viewer")).json()["total"] == 0
    assert client.post("/api/contracts/compare", headers=auth("viewer"), json=comparison).json()["count"] == 0


def test_failed_version_retains_current_and_can_be_retried_by_editor(workspace):
    client = workspace.client
    record = create_record(workspace, "RETRY")
    previous = upload(workspace, record, make_pdf("Payment due after 20 days."))
    assert run_job(workspace, previous) == "succeeded"
    latest = upload(workspace, record, make_pdf("Payment due after 10 days."))

    def fail(_path):
        raise RejectedDocument("测试失败")

    assert run_job(workspace, latest, parser=fail) == "failed"
    assert client.get(f"/api/contracts/{record}", headers=auth()).json()["current_version_id"] == previous["id"]
    retry_url = f"/api/contract-tasks/{latest['task']['id']}/retry"
    assert client.post(retry_url, headers=auth("viewer")).status_code == 404
    retry = client.post(retry_url, headers=auth())
    assert retry.status_code == 202 and retry.json()["status"] == "queued"
    assert client.post(retry_url, headers=auth()).status_code == 409
    assert run_job(workspace, latest) == "succeeded"
    assert client.get(f"/api/contracts/{record}", headers=auth()).json()["current_version_id"] == latest["id"]
