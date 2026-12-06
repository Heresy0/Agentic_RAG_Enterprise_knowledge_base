"""Run with the same dedicated, migrated BM25 test database used by CI."""
import importlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from uuid import uuid4

from backend.app.db.conversation_models import Conversation, ConversationTurn
from backend.app.db.business_models import BusinessScopeGrant, ConversationBusinessBinding
from backend.app.db.models import KnowledgeBase, Tenant, User
from backend.app.knowledge.answer.models import AnswerResult
from backend.app.knowledge.conversation.store import ConversationStore
from backend.app.security.principal import Principal
from backend.app.security.retrieval_scope import RetrievalScope
from tests.test_pg_bm25_integration import bm25_session, _scope  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
def isolated_migration_session(bm25_session):
    # Later QA tables depend on this migration's unique constraint. Exercise its
    # round trip on its own tables, rather than downgrading beneath newer FKs.
    schema = 'all_scope_migration_' + uuid4().hex
    url = bm25_session.get_bind().engine.url
    control = create_engine(url)
    engine = create_engine(url, connect_args={'options': f'-csearch_path={schema}'})
    try:
        with control.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        with engine.begin() as connection:
            for model in (Tenant, User, KnowledgeBase, Conversation, ConversationTurn):
                model.__table__.create(connection)
        with Session(engine, expire_on_commit=False) as session:
            yield session
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        control.dispose()


def test_postgres_migration_preserves_legacy_history_and_all_scope_tenant_fk(isolated_migration_session):
    bm25_session = isolated_migration_session
    scope, tenant = _scope(bm25_session)
    user = User(tenant_id=tenant.id, external_subject=uuid4().hex, name="Migration test")
    bm25_session.add(user)
    bm25_session.flush()
    principal = Principal(user.id, tenant.id, user.external_subject)
    # Seed legacy history directly: the current store also queries business
    # bindings, whose later FK must not exist during this migration round trip.
    conversation = Conversation(tenant_id=tenant.id, user_id=user.id, knowledge_base_id=scope.knowledge_base_id, turn_count=1)
    bm25_session.add(conversation)
    bm25_session.flush()
    cid = conversation.id
    bm25_session.add(ConversationTurn(tenant_id=tenant.id, knowledge_base_id=scope.knowledge_base_id,
        conversation_id=cid, turn_index=1, question="old question", retrieval_question="old question",
        result_json=AnswerResult(answer="old answer", answerable=False, citations=[]).model_dump(mode='json')))
    bm25_session.flush()
    migration = importlib.import_module("migrations.versions.b8d0f2a4c607_all_accessible_conversations")
    connection = bm25_session.connection()
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        migration.upgrade()
    for model in (BusinessScopeGrant, ConversationBusinessBinding):
        model.__table__.create(connection)
    store = ConversationStore(bm25_session, principal, scope)
    bm25_session.expire_all()
    assert store.get(cid).knowledge_base_id == scope.knowledge_base_id
    history = store.turns(cid)
    assert history[0].question == "old question"
    assert history[0].result_json["answer"] == "old answer"
    assert history[0].authorized_knowledge_base_ids == []
    combined = RetrievalScope(tenant.id, knowledge_base_ids={scope.knowledge_base_id})
    all_store = ConversationStore(bm25_session, principal, combined)
    all_cid = all_store.create().id
    with pytest.raises(IntegrityError):
        with bm25_session.begin_nested():
            bm25_session.add(ConversationTurn(tenant_id=uuid4(), knowledge_base_id=None,
                conversation_id=all_cid, turn_index=1, question="invalid", retrieval_question="invalid", result_json={}))
            bm25_session.flush()
    with Operations.context(MigrationContext.configure(bm25_session.connection())):
        with pytest.raises(RuntimeError, match="导出"):
            migration.downgrade()
    assert all_store.get(all_cid).knowledge_base_id is None
    assert bm25_session.scalar(select(ConversationTurn.question).where(ConversationTurn.conversation_id == cid)) == "old question"
