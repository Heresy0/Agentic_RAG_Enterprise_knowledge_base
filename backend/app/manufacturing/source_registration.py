"""Identity of the configured live ERP projection, never a synthetic fixture."""
from typing import Literal
from uuid import UUID
from .contracts import Contract, Digest, Identifier

LIVE_SOURCE_CONTRACT = 'erpnext-read-only-v1:execution-v1'
OPENMES_SOURCE_CONTRACT = 'openmes-read-only-v1:qa-v1'


class LiveSourceDescriptor(Contract):
    schema_version: Literal['erpnext-live-source-v1'] = 'erpnext-live-source-v1'
    source_kind: Literal['live'] = 'live'
    tenant_id: UUID
    source_system_id: Identifier
    source_contract: Literal['erpnext-read-only-v1:execution-v1'] = LIVE_SOURCE_CONTRACT
    configuration_sha256: Digest


class OpenMESSourceDescriptor(Contract):
    schema_version: Literal['openmes-live-source-v1'] = 'openmes-live-source-v1'
    source_kind: Literal['live'] = 'live'
    tenant_id: UUID
    source_system_id: Identifier
    source_contract: Literal['openmes-read-only-v1:qa-v1'] = OPENMES_SOURCE_CONTRACT
    configuration_sha256: Digest
