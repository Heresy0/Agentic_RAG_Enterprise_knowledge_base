import argparse
import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from ..config import required_env
from ..db.bootstrap import bootstrap_initial_tenant
from ..db.session import create_database_engine, create_session_factory
from .broker import run_consumer, run_relay
from .config import database_url, storage_root
from .storage import recover_orphans
from .vector_backfill import backfill_vectors
from .vectors import ContractVectors
from .worker import DocumentWorker


def upgrade(engine):
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    config.set_main_option("version_table", "contract_schema_version")
    with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(721638221)"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def main():
    parser = argparse.ArgumentParser(description="合同工作区管理")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("migrate", "relay", "worker", "recover-orphans", "initialize-vectors"):
        commands.add_parser(name)
    bootstrap = commands.add_parser("bootstrap", help="绑定已配置的 Keycloak 用户")
    bootstrap.add_argument("--subject", required=True)
    bootstrap.add_argument("--tenant", default="合同演示企业")
    bootstrap.add_argument("--department", default="合同管理部")
    bootstrap.add_argument("--user", default="合同管理员")
    backfill = commands.add_parser("backfill-vectors", help="按已发布版本补建向量")
    backfill.add_argument("--apply", action="store_true", help="执行补建。默认只列入候选统计")
    backfill.add_argument("--limit", type=int, default=20, help="单次最多选择的版本")
    backfill.add_argument("--version-id", type=UUID, action="append", default=[], help="指定版本，可重复传入")
    backfill.add_argument("--verify-existing", action="store_true", help="检查已登记向量是否仍完整可见，按需补建")
    args = parser.parse_args()
    if args.command == "backfill-vectors" and args.limit < 1:
        parser.error("--limit 必须为正整数")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    if args.command == "initialize-vectors":
        vectors = ContractVectors.from_environment(milvus_access="write")
        if vectors is None:
            parser.error("向量初始化需要 CONTRACT_VECTOR_MODE=milvus")
        vectors.initialize()
        return
    engine = create_database_engine(database_url())
    try:
        if args.command == "migrate":
            upgrade(engine)
            return
        factory = create_session_factory(engine)
        if args.command == "bootstrap":
            with factory() as session:
                bootstrap_initial_tenant(session, tenant_name=args.tenant, department_name=args.department,
                                         user_name=args.user, external_subject=args.subject,
                                         company_knowledge_base_name="公司合同档案")
            return
        if args.command == "recover-orphans":
            print(recover_orphans(factory, storage_root()))
            return
        if args.command == "backfill-vectors":
            vectors = ContractVectors.from_environment(milvus_access="write")
            if vectors is None:
                parser.error("向量补建需要 CONTRACT_VECTOR_MODE=milvus")
            try:
                result = backfill_vectors(factory, vectors, apply=args.apply, limit=args.limit,
                                          version_ids=args.version_id, verify_existing=args.verify_existing)
            except Exception as error:
                logging.error("contract_vector_backfill_failed error_type=%s", type(error).__name__)
                parser.exit(1, "向量补建失败。已成功的版本可从检查点继续。\n")
            print(json.dumps(asdict(result)))
            return
        broker_url = required_env("CONTRACT_AMQP_URL")
        queue = os.getenv("CONTRACT_QUEUE_NAME", "contract.documents")
        if args.command == "relay":
            run_relay(factory, broker_url, queue_name=queue)
        else:
            vectors = ContractVectors.from_environment(milvus_access="write")
            run_consumer(DocumentWorker(factory, storage_root(), vectors), broker_url, queue_name=queue)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
