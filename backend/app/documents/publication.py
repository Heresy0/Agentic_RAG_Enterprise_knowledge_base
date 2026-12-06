# 索引状态说明分块是否就绪，发布状态决定该版本能否参与检索和引用预览。
"""Explicit source publication, independent of asynchronous indexing status."""
from datetime import datetime, timezone

from sqlalchemy import or_

from ..db.models import KnowledgeDocument


def publication(document):
    value = (document.metadata_json or {}).get("publication")
    # 早于审核流程的文档没有 publication 字段，沿用历史发布状态。
    if value is None:
        return {"state": "legacy_published", "revision": 0}
    return value if isinstance(value, dict) else {"state": "draft", "revision": 0}


def is_published(document):
    return publication(document).get("state") in ("published", "legacy_published")


# 为 SQL 查询提供统一的发布条件，与 is_published 对单条记录的可见性约定对应。
def published_predicate():
    metadata = KnowledgeDocument.metadata_json
    return or_(metadata["publication"].as_string().is_(None),
               metadata["publication"]["state"].as_string() == "published")


def pending_publication(previous=None):
    return {"state": "draft", "revision": (previous or {}).get("revision", 0) + 1}


def require_review(document):
    # 新索引切换时递增审核修订号并恢复草稿状态，旧版的审核结果只对应旧内容。
    document.metadata_json = {**dict(document.metadata_json or {}),
                             "publication": pending_publication(publication(document))}


def reviewed_publication(document, *, state, actor_id, note, acknowledge_ocr):
    return {"state": state, "revision": publication(document).get("revision", 0) + 1,
            "document_version": document.version, "content_hash": document.content_hash,
            "chunking_version": (document.metadata_json or {}).get("chunking_version"),
            "reviewed_by": str(actor_id), "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "review_note": note, "ocr_limitation_acknowledged": acknowledge_ocr}
