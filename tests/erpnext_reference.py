"""Frozen Python ERPNext reference for the platform regression fixtures.

The Go adapter serves requests at runtime. The reference keeps the Python
contract behavior available to existing in-process tests. An injected
MockTransport supplies every upstream response.
"""
import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import date, datetime
import hashlib
import hmac
import json
from typing import Literal
from urllib.parse import quote, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
import httpx
from pydantic import Field, SecretStr, ValidationError, model_validator

from backend.app.integrations.mes import MESError, MESContextChanged, MESNotFound, MESUnavailable, contains_credential
from backend.app.integrations.mes_contracts import WorkOrderPage
from backend.app.manufacturing.contracts import Contract, Identifier, Text, WorkOrderRecord, canonical_digest
from backend.app.manufacturing.execution_contracts import (
    ExecutionContext, ExecutionWorkOrderRecord, JobCardChoice, JobCardPage, OperationChoice, OperationPage,
)
from backend.app.manufacturing.source_registration import LIVE_SOURCE_CONTRACT, LiveSourceDescriptor


class ERPNextConfig(Contract):
    model_config = dict(extra='forbid', frozen=True, hide_input_in_errors=True)
    tenant_id: UUID
    source_system_id: Identifier
    base_url: str = Field(min_length=1, max_length=500)
    company_plants: dict[Text, Identifier] = Field(min_length=1, max_length=20)
    # 首期接入的 ERPNext 站点使用这里指定的时区。
    site_timezone: Literal['Asia/Shanghai'] = 'Asia/Shanghai'
    api_key: SecretStr = Field(repr=False)
    api_secret: SecretStr = Field(repr=False)
    read_token: SecretStr = Field(repr=False)

    @model_validator(mode='after')
    def configured_endpoint(self):
        u = urlsplit(self.base_url)
        if (u.scheme not in ('http', 'https') or not u.hostname or u.username is not None or u.password is not None or
                u.path not in ('', '/') or u.query or u.fragment or '\\' in self.base_url or
                any(c.isspace() for c in self.base_url)):
            raise ValueError('Invalid configured ERPNext endpoint.')
        _ = u.port
        if u.scheme == 'http' and u.hostname not in ('frontend', '127.0.0.1', 'localhost', '::1'):
            raise ValueError('HTTP is limited to the isolated ERPNext frontend or loopback.')
        for secret, minimum in ((self.api_key, 10), (self.api_secret, 10), (self.read_token, 32)):
            value = secret.get_secret_value()
            if not minimum <= len(value) <= 512 or any(ord(c) < 33 or ord(c) > 126 for c in value):
                raise ValueError('Invalid ERPNext source credential.')
        ZoneInfo(self.site_timezone)
        return self


def source_timestamp(value, timezone, *, allow_date=False):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Missing source timestamp.')
    if len(value) == 10:
        parsed = date.fromisoformat(value)
        if not allow_date:
            raise ValueError('Source modification time must include time.')
        return parsed.isoformat(), 'date'
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(timezone))
    return parsed.isoformat(), 'datetime'


def safe_projection(value, config):
    for secret in (config.api_key, config.api_secret, config.read_token):
        if contains_credential(value.model_dump(mode='json'), secret.get_secret_value()):
            raise MESError()
    return value


def project_work_order(raw, config, plants):
    """Use only actual_start_date; no plan/report/first-operation fallback."""
    if not isinstance(raw, dict):
        raise MESError()
    company = raw.get('company')
    plant = config.company_plants.get(company) if isinstance(company, str) else None
    if plant not in plants:
        raise MESNotFound()
    try:
        operations = raw['operations']
        if not isinstance(operations, list) or any(not isinstance(row, dict) for row in operations):
            raise ValueError('Invalid source operations.')
        operation = operations[0].get('operation') if len(operations) == 1 else None
        start = raw.get('actual_start_date')
        started, precision = source_timestamp(start, config.site_timezone, allow_date=True) if start not in (None, '') else (None, None)
        modified, _ = source_timestamp(raw['modified'], config.site_timezone)
        revision = canonical_digest(dict(name=raw['name'], company=company, production_item=raw.get('production_item'),
            operations=[dict(operation=row.get('operation')) for row in operations], actual_started_at=started,
            status=raw['status'], modified=modified, site_timezone=config.site_timezone, plant=plant))
        record = WorkOrderRecord(source_system_id=config.source_system_id, tenant_id=config.tenant_id,
            plant_code=plant, work_order_id=raw['name'], source_record_id=raw['name'],
            product_model=raw.get('production_item') or None, operation_code=operation or None,
            actual_started_at=started, actual_start_precision=precision, status=raw['status'],
            source_revision='erp-' + revision[:60], source_updated_at=modified)
    except (KeyError, TypeError, ValueError, ValidationError):
        raise MESError() from None
    return safe_projection(record, config)


def operation_choices(raw):
    try:
        result = []
        for row in raw['operations']:
            start = row.get('actual_start_time')
            value, precision = source_timestamp(start, 'Asia/Shanghai', allow_date=True) if start not in (None, '') else (None, None)
            result.append(OperationChoice(operation_id=row['name'], operation_code=row['operation'], status=row['status'],
                actual_started_at=value, actual_start_precision=precision))
        return tuple(result)
    except (KeyError, TypeError, ValueError):
        raise MESError() from None


def selected_operation(raw, operation_id):
    # 同一道工序可能重复出现，按子行 ID 区分具体记录。
    choices = operation_choices(raw)
    matches = [row for row in choices if row.operation_id == operation_id]
    if len(matches) != 1:
        raise MESNotFound()
    return matches[0]


def job_card_choice(raw, work_order, operation, config):
    if not isinstance(raw, dict):
        raise MESError()
    if (raw.get('work_order'), raw.get('operation_id'), raw.get('operation'), raw.get('company'), raw.get('production_item')) != (
            work_order['name'], operation.operation_id, operation.operation_code, work_order['company'], work_order.get('production_item')):
        raise MESNotFound()
    if type(raw.get('docstatus')) is not int or raw.get('docstatus') not in (0, 1) or raw.get('status') == 'Cancelled':
        raise MESNotFound()
    try:
        start = raw.get('actual_start_date')
        value, precision = source_timestamp(start, config.site_timezone, allow_date=True) if start not in (None, '') else (None, None)
        modified, _ = source_timestamp(raw['modified'], config.site_timezone)
        return safe_projection(JobCardChoice(job_card_id=raw['name'], work_order_id=raw['work_order'], operation_id=raw['operation_id'],
            operation_code=raw['operation'], status=raw['status'], actual_started_at=value, actual_start_precision=precision,
            source_updated_at=modified), config)
    except (KeyError, TypeError, ValueError):
        raise MESError() from None


def execution_record(base, operation, card=None):
    # 工序和作业卡的实际值留在各自字段，来源修订覆盖本次选定的完整层级。
    execution = ExecutionContext(operation_id=operation.operation_id,
        operation_actual_started_at=operation.actual_started_at, operation_start_precision=operation.actual_start_precision,
        operation_status=operation.status, **(dict(job_card_id=card.job_card_id, job_card_actual_started_at=card.actual_started_at,
        job_card_start_precision=card.actual_start_precision, job_card_status=card.status, job_card_updated_at=card.source_updated_at) if card else {}))
    revision = canonical_digest(dict(work_order_revision=base.source_revision, operation=operation.model_dump(mode='json'),
        job_card=card.model_dump(mode='json') if card else None))
    values = base.model_dump(exclude={'schema_version'})
    values.update(operation_code=operation.operation_code, execution=execution, source_revision='erp-' + revision[:60],
        source_updated_at=max(base.source_updated_at, card.source_updated_at) if card else base.source_updated_at)
    return ExecutionWorkOrderRecord(**values)


# 供 ERPNext 适配服务调用，只读获取 Work Order、工序子表和 Job Card，并转换成平台字段。
class ERPNextClient:
    def __init__(self, config, *, transport):
        self.config = config
        self.client = httpx.AsyncClient(base_url=config.base_url.rstrip('/'),
            headers={'Authorization': 'token ' + config.api_key.get_secret_value() + ':' + config.api_secret.get_secret_value(),
                     'Accept': 'application/json', 'Accept-Encoding': 'identity'},
            timeout=httpx.Timeout(3, connect=2), follow_redirects=False, trust_env=False,
            transport=transport)

    async def aclose(self):
        await self.client.aclose()

    async def _get(self, path, params=None):
        try:
            async with self.client.stream('GET', path, params=params) as response:
                if response.status_code in (403, 404):
                    raise MESNotFound()
                if response.status_code == 401 or response.status_code == 429 or response.status_code >= 500:
                    raise MESUnavailable()
                if response.status_code != 200 or 'application/json' not in response.headers.get('content-type', ''):
                    raise MESError()
                raw = bytearray()
                async for part in response.aiter_bytes():
                    if len(raw) + len(part) > 262144:
                        raise MESError()
                    raw.extend(part)
                payload = json.loads(raw)
                if not isinstance(payload, dict) or 'data' not in payload:
                    raise MESError()
                return payload['data']
        except httpx.TransportError:
            raise MESUnavailable() from None
        except (ValueError, RecursionError):
            raise MESError() from None

    async def _work_order(self, work_order_id, plants):
        data = await self._get('/api/resource/Work%20Order/' + quote(work_order_id, safe=''))
        record = project_work_order(data, self.config, plants)
        if record.work_order_id != work_order_id:
            raise MESError()
        return data, record

    # 按选中的最深层级返回工单及所选子记录的字段。选择工序时用子表行 ID，工序编码用于规则匹配。
    async def read(self, work_order_id, plants, *, operation_id=None, job_card_id=None):
        data, base = await self._work_order(work_order_id, plants)
        if operation_id is None:
            if job_card_id is not None:
                raise MESError()
            return base
        operation = selected_operation(data, operation_id)
        if job_card_id is None:
            return safe_projection(execution_record(base, operation), self.config)
        raw = await self._get('/api/resource/Job%20Card/' + quote(job_card_id, safe=''))
        card = job_card_choice(raw, data, operation, self.config)
        if card.job_card_id != job_card_id:
            raise MESError()
        # 父记录和子记录通过 REST 分别读取，返回组合后的来源修订前，
        # 只复查一次父记录，复查失败时直接结束。
        fresh, current = await self._work_order(work_order_id, plants)
        if execution_record(base, operation).payload_sha256 != execution_record(current, selected_operation(fresh, operation_id)).payload_sha256:
            raise MESContextChanged()
        return safe_projection(execution_record(base, operation, card), self.config)

    async def operations(self, work_order_id, plants):
        data, base = await self._work_order(work_order_id, plants)
        try:
            return safe_projection(OperationPage(work_order_id=work_order_id, source_revision=base.source_revision, items=operation_choices(data)), self.config)
        except ValidationError:
            raise MESError() from None

    async def job_cards(self, work_order_id, operation_id, plants, *, after='', limit=20, parent_revision=None):
        data, base = await self._work_order(work_order_id, plants)
        operation = selected_operation(data, operation_id)
        revision = execution_record(base, operation).source_revision
        # 翻页沿用先前的工序修订，避免将两次读取的不同工序状态混到一份列表。
        if parent_revision is not None and parent_revision != revision:
            raise MESContextChanged()
        fields = ['name','work_order','operation_id','operation','company','production_item','actual_start_date','status','modified','docstatus']
        filters = [['work_order','=',work_order_id],['operation_id','=',operation_id],['docstatus','<',2],['name','>',after]]
        raw = await self._get('/api/resource/Job%20Card', dict(fields=json.dumps(fields), filters=json.dumps(filters),
            order_by='name asc', limit_page_length=limit + 1))
        if not isinstance(raw, list) or len(raw) > limit + 1:
            raise MESError()
        cards = [job_card_choice(row, data, operation, self.config) for row in raw]
        if len({row.job_card_id for row in cards}) != len(cards) or any(row.job_card_id == after for row in cards):
            raise MESError()
        return cards[:limit], cards[limit-1].job_card_id if len(cards) > limit else None, revision

    async def page(self, plants, *, after, limit):
        companies = sorted(company for company, plant in self.config.company_plants.items() if plant in plants)
        filters = [['company', 'in', companies], ['name', '>', after]]
        data = await self._get('/api/resource/Work%20Order', dict(fields=json.dumps(['name']), filters=json.dumps(filters),
            order_by='name asc', limit_page_length=limit + 1))
        if not isinstance(data, list) or len(data) > limit + 1:
            raise MESError()
        try:
            names = [row['name'] for row in data]
            # 排序和筛选遵循 ERPNext 数据库的排序规则。
            # 用 Python 区分大小写的规则复查顺序，可能误拒有效的混合大小写名称。
            if len(names) != len(set(names)) or after in names:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise MESError() from None
        from pydantic import TypeAdapter
        try:
            names = TypeAdapter(list[Identifier]).validate_python(names)
        except ValidationError:
            raise MESError() from None
        records = [await self.read(name, plants) for name in names[:limit]]
        return records, names[limit - 1] if len(names) > limit else None


def erpnext_source_descriptor(config):
    return LiveSourceDescriptor(tenant_id=config.tenant_id, source_system_id=config.source_system_id,
        configuration_sha256=canonical_digest(dict(endpoint=config.base_url.rstrip('/'),
            company_plants=config.company_plants, timezone=config.site_timezone, contract=LIVE_SOURCE_CONTRACT)))


def create_app(config, *, transport):
    if not isinstance(transport, httpx.MockTransport):
        raise TypeError("The ERPNext Python reference requires a mock upstream transport.")
    client = ERPNextClient(config, transport=transport)

    @asynccontextmanager
    async def lifespan(_):
        yield
        await client.aclose()

    app = FastAPI(title='ERPNext只读工单适配', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.erpnext_client = client

    def authorized(authorization: str | None = Header(None), tenant: str | None = Header(None, alias='X-MES-Tenant'),
                   plants: str | None = Header(None, alias='X-MES-Plants')):
        supplied = authorization[7:] if authorization and authorization.startswith('Bearer ') else ''
        if not supplied.isascii() or len(supplied) > 512 or not hmac.compare_digest(supplied, config.read_token.get_secret_value()):
            raise HTTPException(401, '源调用身份无效。')
        try:
            requested = frozenset(plants.split(',')) if plants and len(plants) <= 6500 else frozenset()
            if UUID(tenant or '') != config.tenant_id or not requested or not requested <= set(config.company_plants.values()):
                raise ValueError()
        except ValueError:
            raise HTTPException(404, '业务范围不存在或不可访问。') from None
        return requested

    async def bounded(call):
        try:
            async with asyncio.timeout(4):
                return await call
        except TimeoutError:
            raise HTTPException(503, 'ERPNext来源暂不可用。') from None
        except MESError as exc:
            raise HTTPException(exc.status_code, exc.message) from None

    @app.get('/health')
    def health():
        return dict(status='ok', mode='erpnext_read_only')

    @app.get('/v1/source')
    def source(response: Response, plants=Depends(authorized)):
        response.headers['Cache-Control'] = 'no-store'
        return erpnext_source_descriptor(config)

    def cursor_binding(plants, limit, **selection):
        return canonical_digest(dict(tenant=str(config.tenant_id), source=config.source_system_id,
            endpoint=config.base_url, companies=config.company_plants, timezone=config.site_timezone,
            plants=sorted(plants), limit=limit, **selection))

    def decode_cursor(cursor, binding):
        if cursor is None:
            return '', None
        try:
            payload, signature = cursor.split('.')
            expected = hmac.new(config.read_token.get_secret_value().encode(), payload.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError()
            row = json.loads(base64.b64decode(payload + '=' * (-len(payload) % 4), altchars=b'-_', validate=True))
            if row['binding'] != binding or not isinstance(row['last'], str):
                raise ValueError()
            return row['last'], row.get('parent_revision')
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise HTTPException(422, '分页游标无效或业务范围已变化。') from None

    def encode_cursor(last, binding, parent_revision=None):
        if last is None:
            return None
        data = dict(binding=binding, last=last)
        if parent_revision is not None:
            data['parent_revision'] = parent_revision
        payload = base64.urlsafe_b64encode(json.dumps(data, sort_keys=True).encode()).decode().rstrip('=')
        return payload + '.' + hmac.new(config.read_token.get_secret_value().encode(), payload.encode(), hashlib.sha256).hexdigest()

    @app.get('/v1/work-orders', response_model=WorkOrderPage)
    async def page(response: Response, plants=Depends(authorized), limit: int = Query(20, ge=1, le=20),
                   cursor: str | None = Query(None, min_length=1, max_length=1024)):
        response.headers['Cache-Control'] = 'no-store'
        binding = cursor_binding(plants, limit)
        after, _ = decode_cursor(cursor, binding)
        records, last = await bounded(client.page(plants, after=after, limit=limit))
        return WorkOrderPage(items=tuple(records), next_cursor=encode_cursor(last, binding))

    @app.get('/v1/work-orders/{work_order_id}/operations')
    async def operations(work_order_id: Identifier, response: Response, plants=Depends(authorized)):
        response.headers['Cache-Control'] = 'no-store'
        return await bounded(client.operations(work_order_id, plants))

    @app.get('/v1/work-orders/{work_order_id}/operations/{operation_id}/job-cards', response_model=JobCardPage)
    async def job_cards(work_order_id: Identifier, operation_id: Identifier, response: Response, plants=Depends(authorized),
                        limit: int = Query(20, ge=1, le=20), cursor: str | None = Query(None, min_length=1, max_length=1024)):
        response.headers['Cache-Control'] = 'no-store'
        binding = cursor_binding(plants, limit, kind='job-cards', work_order_id=work_order_id, operation_id=operation_id)
        after, revision = decode_cursor(cursor, binding)
        cards, last, current = await bounded(client.job_cards(work_order_id, operation_id, plants, after=after, limit=limit, parent_revision=revision))
        return JobCardPage(work_order_id=work_order_id, operation_id=operation_id, source_revision=current,
            items=tuple(cards), next_cursor=encode_cursor(last, binding, current))

    @app.get('/v1/work-orders/{work_order_id}/context')
    async def context(work_order_id: Identifier, response: Response, plants=Depends(authorized),
                      operation_id: Identifier | None = None, job_card_id: Identifier | None = None):
        response.headers['Cache-Control'] = 'no-store'
        if job_card_id is not None and operation_id is None:
            raise HTTPException(422, '选择作业卡时必须指定所属工序。')
        return await bounded(client.read(work_order_id, plants, operation_id=operation_id, job_card_id=job_card_id))

    return app
