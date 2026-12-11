"""Check a disposable contract stack over real PostgreSQL, RabbitMQ and Milvus."""

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import requests

from scripts.contract_demo import generate

from .ci_smoke import _authenticated_fixture, _origin, _request, _upload_cases, _verify


HERE = Path(__file__).resolve().parent
DEFAULT_PROJECT = "enterprise-contracts-hybrid-ci"
MODEL_ORIGIN = "http://contract-model-fixture:8080"
COLLECTION = "contract_hybrid_smoke"
LOCAL_EMBEDDING = "http://host.docker.internal:11434/v1"

SNAPSHOT = r'''
import hashlib
import json
import sys
from uuid import UUID

from sqlalchemy import select

from backend.app.contracts.config import database_url
from backend.app.contracts.models import Contract, ContractChunk, ContractTask, ContractVersion
from backend.app.contracts.vectors import ContractVectors
from backend.app.db.session import create_database_engine, create_session_factory

version_ids = [UUID(value) for value in json.load(sys.stdin)]
factory = create_session_factory(create_database_engine(database_url()))
vectors = ContractVectors.from_environment()
with factory() as session:
    if not version_ids:
        assert session.scalar(select(ContractVersion.id).limit(1)) is None, "Smoke requires an empty test archive."
    rows = []
    for version, contract, task in session.execute(select(ContractVersion, Contract, ContractTask)
            .join(Contract, Contract.id == ContractVersion.contract_id)
            .join(ContractTask, ContractTask.version_id == ContractVersion.id)
            .where(ContractVersion.id.in_(version_ids)).order_by(ContractVersion.id)):
        chunks = session.scalars(select(ContractChunk).where(ContractChunk.version_id == version.id)
                                 .order_by(ContractChunk.ordinal)).all()
        assert chunks and version.state == "ready" and task.status == "succeeded"
        records = None
        if vectors and vectors.is_ready(version):
            expected = {"tenant_id": str(version.tenant_id), "knowledge_base_id": str(version.knowledge_base_id),
                        "document_id": str(version.id), "generation": vectors.generation(version)}
            records = vectors.vector_store.count(" and ".join(f"{key} == {json.dumps(value)}" for key, value in expected.items()))
            assert records == len(chunks), "Milvus generation is incomplete"
        rows.append({"version_id": str(version.id), "current_version_id": str(contract.current_version_id),
                     "sha256": version.sha256, "task_id": str(task.id), "attempts": task.attempts,
                     "chunks": [(chunk.id, chunk.page, hashlib.sha256(chunk.text.encode()).hexdigest()) for chunk in chunks],
                     "vector_records": records})
assert len(rows) == len(version_ids)
print(json.dumps(rows))
'''

DROP_FIXTURE_GENERATION = r'''
import json
import sys
import time
from uuid import UUID

from backend.app.contracts.config import database_url
from backend.app.contracts.models import Contract, ContractVersion
from backend.app.contracts.vectors import ContractVectors
from backend.app.db.session import create_database_engine, create_session_factory
from backend.app.security.retrieval_scope import RetrievalScope

vectors = ContractVectors.from_environment(milvus_access="write")
store = vectors.vector_store
assert store.uri == "http://contract-milvus:19530" and store.collection.startswith("contract_hybrid_")
with create_session_factory(create_database_engine(database_url()))() as session:
    version = session.get(ContractVersion, UUID(json.load(sys.stdin)))
    assert version is not None and version.number == 1 and vectors.is_ready(version)
    contract = session.get(Contract, version.contract_id)
    assert contract.number == "HT-001" and contract.current_version_id != version.id
    scope = RetrievalScope(tenant_id=version.tenant_id, knowledge_base_id=version.knowledge_base_id)
    filter_fields = {"tenant_id": str(version.tenant_id), "knowledge_base_id": str(version.knowledge_base_id),
                     "document_id": str(version.id), "generation": vectors.generation(version)}
    expression = " and ".join(f"{key} == {json.dumps(value)}" for key, value in filter_fields.items())
    assert store.count(expression) > 0
    store.delete(scope=scope, document_id=version.id, generation=vectors.generation(version))
    deadline = time.monotonic() + 8
    while store.count(expression) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert store.count(expression) == 0
'''


def _output(compose, env, *args, input=None):
    return subprocess.check_output([*compose, *args], input=input, env=env, text=True)


def _call(compose, env, *args):
    subprocess.run([*compose, *args], env=env, check=True)


def _wait_keycloak(session, keycloak):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            discovery = session.get(f"{keycloak}/realms/contracts/.well-known/openid-configuration", timeout=(3, 5))
            if discovery.ok and discovery.json().get("issuer") == f"{keycloak}/realms/contracts":
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError("Keycloak realm is not ready in the disposable stack")


def _inside_api(compose, env, program, input=None):
    output = _output(compose, env, "exec", "-T", "api", "python", "-c", program, input=input)
    return json.loads(output.strip().splitlines()[-1])


def _model_counts(compose, env):
    return _inside_api(compose, env,
                       "from urllib.request import urlopen; "
                       f"print(urlopen('{MODEL_ORIGIN}/counts', timeout=5).read().decode())")


def _snapshot(compose, env, versions):
    return _inside_api(compose, env, SNAPSHOT, input=json.dumps(list(versions.values())))


def _compare_modes(compared, historical, mode):
    evidence = [row for row in compared["rows"] if row["status"] == "evidence"] + historical["rows"]
    assert len(evidence) == 3 and all(row["retrieval_mode"] == mode for row in evidence), (
        "Unexpected online retrieval mode", [row.get("retrieval_mode") for row in evidence], mode,
    )


def run(project, env_file, skip_build, *, embedding_url, embedding_model, collection):
    if not re.fullmatch(r"enterprise-contracts-hybrid-ci|contracts-hybrid-[a-z0-9][a-z0-9-]{0,40}", project):
        raise ValueError("Choose a disposable contract hybrid project name")
    if embedding_url not in (f"{MODEL_ORIGIN}/v1", LOCAL_EMBEDDING) or not embedding_model:
        raise ValueError("Choose the isolated embedding fixture or the host's local Ollama endpoint")
    if (not re.fullmatch(r"[a-z][a-z0-9_]{1,60}", collection)
            or not collection.startswith("contract_hybrid_")):
        raise ValueError("Choose a dedicated contract_hybrid_ collection")
    compose = ["docker", "compose", "--project-name", project, "--env-file", str(env_file.resolve()),
               "-f", str(HERE / "compose.yaml"), "-f", str(HERE / "compose.hybrid.yaml"),
               "--profile", "local-oidc"]
    lexical = os.environ | {"CONTRACT_VECTOR_MODE": "lexical", "CONTRACT_RERANK_URL": "",
                            "CONTRACT_RERANK_API_KEY": "", "CONTRACT_RERANK_MODEL": "",
                            "CONTRACT_SUMMARY_BASE_URL": "", "CONTRACT_SUMMARY_API_KEY": "", "CONTRACT_SUMMARY_MODEL": ""}
    hybrid = lexical | {"CONTRACT_VECTOR_MODE": "milvus", "CONTRACT_MILVUS_URI": "http://contract-milvus:19530",
                        "CONTRACT_MILVUS_COLLECTION": collection, "CONTRACT_MILVUS_TOKEN_FILE": "",
                        "CONTRACT_MILVUS_WRITE_TOKEN_FILE": "", "CONTRACT_EMBEDDING_BASE_URL": embedding_url,
                        "CONTRACT_EMBEDDING_API_KEY": "fixture", "CONTRACT_EMBEDDING_MODEL": embedding_model,
                        "CONTRACT_RERANK_URL": f"{MODEL_ORIGIN}/rerank", "CONTRACT_RERANK_API_KEY": "fixture",
                        "CONTRACT_RERANK_MODEL": "fixture-rerank", "CONTRACT_SUMMARY_BASE_URL": f"{MODEL_ORIGIN}/v1",
                        "CONTRACT_SUMMARY_API_KEY": "fixture", "CONTRACT_SUMMARY_MODEL": "fixture-summary"}
    configured = json.loads(_output(compose, lexical, "config", "--format", "json"))
    auth = configured["services"]["keycloak"]["environment"]
    assert auth["KC_BOOTSTRAP_ADMIN_PASSWORD"], "Set the isolated Keycloak test administrator password"
    if not skip_build:
        _call(compose, lexical, "build", "api")
    _call(compose, lexical, "up", "--no-build", "--wait", "--wait-timeout", "180")
    _snapshot(compose, lexical, {})
    api = f"{_origin('api', '8000', compose)}/api"
    keycloak = _origin("keycloak", "8080", compose)

    with requests.Session() as session, tempfile.TemporaryDirectory(prefix="contract-hybrid-") as directory:
        session.trust_env = False
        _wait_keycloak(session, keycloak)
        with _authenticated_fixture(session, api, keycloak, compose, auth["KC_BOOTSTRAP_ADMIN_USERNAME"],
                                    auth["KC_BOOTSTRAP_ADMIN_PASSWORD"]) as authenticate:
            workspace = Path(directory)
            generate(workspace)
            cases = json.loads((workspace / "manifest.json").read_text(encoding="utf-8"))
            contracts, versions = _upload_cases(session, api, workspace, cases)
            before = _snapshot(compose, lexical, versions)
            _compare_modes(*_verify(session, api, workspace, contracts, versions), "lexical")

            _call(compose, hybrid, "--profile", "hybrid-fixture", "up", "--no-build", "--wait", "--wait-timeout", "210",
                  "contract-milvus", "contract-model-fixture")
            _call(compose, hybrid, "run", "--rm", "--no-deps", "document-worker",
                  "python", "-m", "backend.app.contracts", "initialize-vectors")
            _call(compose, hybrid, "up", "--no-build", "--no-deps", "--wait", "--wait-timeout", "120", "api", "document-worker")
            authenticate()
            _compare_modes(*_verify(session, api, workspace, contracts, versions), "lexical")

            command = ("exec", "-T", "document-worker", "python", "-m", "backend.app.contracts", "backfill-vectors", "--apply")
            indexed = json.loads(_output(compose, hybrid, *command).strip().splitlines()[-1])
            assert indexed["indexed"] == len(versions), indexed
            after = _snapshot(compose, hybrid, versions)
            assert all(row["vector_records"] for row in after)
            assert [{**row, "vector_records": None} for row in after] == before, "Backfill changed published business data"
            counts = _model_counts(compose, hybrid)
            repeat = json.loads(_output(compose, hybrid, *command).strip().splitlines()[-1])
            assert repeat["indexed"] == 0 and _model_counts(compose, hybrid) == counts, "Repeat backfill spent embedding requests"

            authenticate()
            compared, historical = _verify(session, api, workspace, contracts, versions)
            _compare_modes(compared, historical, "hybrid")
            assert compared["analysis_mode"] == historical["analysis_mode"] == "model_assisted"
            for name, count in _model_counts(compose, hybrid).items():
                if name == "embeddings" and embedding_url == LOCAL_EMBEDDING:
                    continue
                assert count > counts[name], f"Missing live API {name} request"

            # Simulate loss of just the disposable HT-001 V1 vector generation.
            historical_id = versions[("HT-001", 1)]
            _output(compose, hybrid, "exec", "-T", "document-worker", "python", "-c", DROP_FIXTURE_GENERATION,
                    input=json.dumps(historical_id))
            repaired = json.loads(_output(compose, hybrid, *command, "--verify-existing", "--version-id", historical_id)
                                  .strip().splitlines()[-1])
            assert repaired["indexed"] == 1, repaired
            assert _snapshot(compose, hybrid, versions) == after, "Vector recovery changed persisted business data"
            _compare_modes(*_verify(session, api, workspace, contracts, versions), "hybrid")

            # Filter to one contract with the expected tenant/permission scope even after indexing all versions.
            filtered = _request(session, "POST", f"{api}/contracts/compare", json={
                "question": "查询付款期限", "contract_ids": [contracts["HT-002"]],
            }).json()
            assert [row["contract_id"] for row in filtered["rows"]] == [contracts["HT-002"]]

            with requests.Session() as outsider:
                outsider.trust_env = False
                with _authenticated_fixture(outsider, api, keycloak, compose, auth["KC_BOOTSTRAP_ADMIN_USERNAME"],
                                            auth["KC_BOOTSTRAP_ADMIN_PASSWORD"]):
                    protected_contract, protected_version = contracts["HT-001"], versions["HT-001", 1]
                    _request(outsider, "GET", f"{api}/contracts/{protected_contract}/versions/{protected_version}/file", expected=404)
                    denied = _request(outsider, "POST", f"{api}/contracts/compare", json={
                        "question": "查询付款期限", "contract_ids": [protected_contract],
                    }).json()
                    assert denied["count"] == 0 and not denied["rows"]
    backend = "local Ollama" if embedding_url == LOCAL_EMBEDDING else "deterministic embedding fixture"
    print(f"Verified {len(after)} existing versions, {sum(row['vector_records'] for row in after)} scoped Milvus vectors ({backend}), "
          "repeat backfill, scoped vector loss recovery, online RRF/rerank and model-selected evidence, "
          "unchanged current versions and original PDF bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--env-file", type=Path, default=HERE / ".env.example")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--embedding-url", default=f"{MODEL_ORIGIN}/v1", choices=[f"{MODEL_ORIGIN}/v1", LOCAL_EMBEDDING])
    parser.add_argument("--embedding-model", default="fixture-embedding")
    parser.add_argument("--collection", default=COLLECTION)
    args = parser.parse_args()
    run(args.project, args.env_file, args.skip_build, embedding_url=args.embedding_url,
        embedding_model=args.embedding_model, collection=args.collection)
