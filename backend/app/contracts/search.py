"""Version-scoped retrieval for the contract workspace."""

import re
import unicodedata
from collections.abc import Callable
from math import isfinite

from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from ..knowledge.keyword_tokenizer import tokenize_chinese
from ..knowledge.retrieval.hybrid_retriever import create_hybrid_retriever
from ..knowledge.retrieval.milvus_store import VectorStoreUnavailable
from ..knowledge.retrieval.rerank_retriever import RerankRetriever
from ..security.retrieval_scope import RetrievalScope
from .models import select_version_chunks


FETCH_LIMIT = 12
EVIDENCE_LIMIT = 4
_PAYMENT = re.compile(
    r"付款|付钱|付清|付讫|结清|打款|支付|结算|价款|货款|款项|汇款|转账|预付|尾款|首款|分期|月结|"
    r"\b(?:payment|payable|pay|remit|prepayment|installments?)\b",
    re.IGNORECASE,
)
_PAYMENT_DETAIL = re.compile(
    r"应|须|必须|需要|于|按照|之前|之后|届满|验收|发票|收到|预付|"
    r"分期|月结|银行|转账|汇款|电汇|一次性|工作日|当日|次日|日内|天内|月底|月末|[0-9]|"
    r"\b(?:within|after|before|due|shall|will|invoice|bank|transfer)\b",
    re.IGNORECASE,
)
_ABSENCE = re.compile(
    r"(?:无|没有|未(?:明确|另行)?(?:约定|列明|规定|列出|包含|涉及)?|不(?:包含|涉及|设))"
    r"\s*(?:任何|单独|相关|具体|明确的?)?\s*(?:付款|支付|结算)"
    r"(?:的)?(?:期限|时间|安排|条件|方式|条款|约定)|"
    r"\bno\s+payment\s+(?:terms?|schedule|arrangement)\b",
    re.IGNORECASE,
)
_NON_COMMITMENT = re.compile(
    r"(?:不(?:代表|表示|意味着|构成)|(?:不能|不得)(?:据此|因此)?(?:视为|推定|认定))"
    r"[^。！？；;,，\n]{0,48}(?:付款|支付|结算|付清)"
)


def is_payment_question(question: str) -> bool:
    return bool(_PAYMENT.search(unicodedata.normalize("NFKC", question)))


def _quote_body(text: str) -> str:
    lines = text.split("\n", maxsplit=3)
    if len(lines) == 4 and all(
        line.startswith(prefix)
        for line, prefix in zip(lines[:3], ("文档：", "章节：", "页码："), strict=True)
    ):
        return lines[3].strip()
    return text.strip()


def _has_payment_clause(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    for sentence in re.split(r"[。！？；;\n]|[,，]\s*(?=但|然而|不过)", normalized):
        if (_PAYMENT.search(sentence) and _PAYMENT_DETAIL.search(sentence)
                and not _ABSENCE.search(sentence) and not _NON_COMMITMENT.search(sentence)):
            return True
    return False


class _VectorCandidates(BaseRetriever):
    documents: list[Document]

    def _get_relevant_documents(self, query, *, run_manager):
        return self.documents


def _vector_candidates(vector_store, vector, version, documents, generation):
    scope = RetrievalScope(tenant_id=version.tenant_id, knowledge_base_id=version.knowledge_base_id)
    expected = {
        "tenant_id": str(version.tenant_id),
        "knowledge_base_id": str(version.knowledge_base_id),
        "document_id": str(version.id),
        "generation": generation,
    }
    try:
        matches = vector_store.search(scope=scope, generations=[generation], vector=vector, limit=FETCH_LIMIT)
    except VectorStoreUnavailable:
        return []

    ranked = []
    seen = set()
    for match in matches:
        if not isinstance(match, dict) or any(match.get(key) != value for key, value in expected.items()):
            continue
        chunk_id = match.get("chunk_id")
        score = match.get("distance")
        if (not isinstance(chunk_id, str) or chunk_id in seen or chunk_id not in documents
                or type(score) not in (int, float) or not isfinite(score)):
            continue
        ranked.append(documents[chunk_id])
        seen.add(chunk_id)
    return ranked


def find_evidence(session, version, question, *, query_vector=None, vector_store=None,
                  vector_generation=None, reranker=None, vector_observer: Callable[[int], None] | None = None):
    """Rank quotes from one already-authorized, published version."""
    if version.state != "ready":
        return []
    chunks = session.scalars(select_version_chunks(version)).all()
    documents = {}
    pages = {}
    for chunk in chunks:
        quote = _quote_body(chunk.text)
        if not _has_payment_clause(quote):
            continue
        documents[chunk.id] = Document(
            id=chunk.id,
            page_content=quote,
            metadata={"source_id": str(version.id), "chunk_content_hash": chunk.id},
        )
        pages[chunk.id] = chunk.page
    if not documents:
        return []

    vectors = []
    if vector_store is not None and query_vector is not None and vector_generation is not None:
        vectors = _vector_candidates(vector_store, query_vector, version, documents, vector_generation)
        if vector_observer is not None:
            vector_observer(len(vectors))
    retriever = create_hybrid_retriever(
        vector_retriever=_VectorCandidates(documents=vectors),
        keyword_documents=list(documents.values()),
        k=FETCH_LIMIT if reranker is not None else EVIDENCE_LIMIT,
        fetch_k=FETCH_LIMIT,
    )
    if reranker is not None:
        retriever = RerankRetriever(base_retriever=retriever, reranker=reranker, top_n=EVIDENCE_LIMIT)
    query = question if tokenize_chinese(question) else "付款 支付 结算 价款"
    return [
        {"chunk_id": match.id, "text": documents[match.id].page_content, "page": pages[match.id]}
        for match in retriever.invoke(query)
    ]
