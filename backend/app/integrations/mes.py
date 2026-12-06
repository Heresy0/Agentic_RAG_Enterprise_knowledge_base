"""Bounded asynchronous MES reads. No redirects, retries, model tools or caches."""
import asyncio
from datetime import datetime, timezone
import json
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError

from ..manufacturing.contracts import Identifier, WorkOrderContext, WorkOrderRecord
from ..manufacturing.execution_contracts import (ExecutionSelection, OperationPage, JobCardPage,
    record_from_payload, observed_context, selection_kwargs)
from ..security.business_scope import BusinessAuthorizationDenied, BusinessScope
from .mes_contracts import MESSourceConfig, WorkOrderPage


class MESError(RuntimeError):
    status_code = 502
    error_code = "mes_invalid_response"
    message = "业务来源返回的数据无法验证。"

    def __init__(self):
        super().__init__(self.message)


class MESUnavailable(MESError):
    status_code = 503
    error_code = "mes_unavailable"
    message = "业务来源暂不可用，请稍后重新查询。"


class MESNotFound(MESError):
    status_code = 404
    error_code = "work_order_unavailable"
    message = "工单不存在或不可访问。"


class MESContextChanged(MESError):
    status_code = 409
    error_code = "mes_context_changed"
    message = "工单记录已变化，请重新查询并开始新对话。"


class MESInvalidCursor(MESError):
    status_code = 422
    error_code = "mes_cursor_invalid"
    message = "分页游标无效或业务范围已变化，请重新查询。"


class MESSelectionUnavailable(MESError):
    status_code = 422
    error_code = 'execution_selection_unavailable'
    message = '当前业务来源不支持工序或作业卡选择。'


def _reject_constant(_):
    raise ValueError("non-finite JSON number")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate source JSON field")
        result[key] = value
    return result


def contains_credential(value, secret):
    if isinstance(value, str):
        return secret in value
    if isinstance(value, dict):
        return any(contains_credential(item, secret) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_credential(item, secret) for item in value)
    return False


# 主应用访问制造来源的客户端。发送已授权的工厂范围，将响应校验为统一的工单记录并封装为来源快照。
class MESConnector:
    def __init__(self, config: MESSourceConfig, *, transport=None):
        self.config = config
        self.client = httpx.AsyncClient(transport=transport or httpx.AsyncHTTPTransport(retries=0),
            follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(config.call_timeout, connect=min(config.connect_timeout, config.call_timeout)),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    async def aclose(self):
        await self.client.aclose()

    def _headers(self, scope: BusinessScope):
        if (scope.tenant_id != self.config.tenant_id or scope.source_system_id != self.config.source_system_id
                or not scope.plant_codes):
            raise BusinessAuthorizationDenied()
        # 能发送到上游的工厂范围由用户授权与连接配置共同决定。
        plants = scope.plant_codes & frozenset(self.config.allowed_plants)
        if not plants:
            raise BusinessAuthorizationDenied()
        return dict(Authorization="Bearer " + self.config.token.get_secret_value(),
            **{"X-MES-Tenant": str(scope.tenant_id), "X-MES-Plants": ",".join(sorted(plants)),
               "Accept": "application/json", "Accept-Encoding": "identity"}), plants

    async def _get(self, path, *, scope: BusinessScope, params=None):
        headers, plants = self._headers(scope)
        url = self.config.base_url.rstrip("/") + path
        try:
            async with asyncio.timeout(self.config.call_timeout):
                async with self.client.stream("GET", url, headers=headers, params=params) as response:
                    if response.status_code == 404:
                        raise MESNotFound()
                    if response.status_code in (401, 403, 429) or response.status_code >= 500:
                        raise MESUnavailable()
                    if response.status_code == 409:
                        raise MESContextChanged()
                    if response.status_code == 422 and params and params.get("cursor"):
                        raise MESInvalidCursor()
                    if response.status_code != 200:
                        raise MESError()
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if content_type != "application/json" and not content_type.endswith("+json"):
                        raise MESError()
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise MESError()
                    declared = response.headers.get("content-length")
                    if declared is not None and (not declared.isdecimal() or int(declared) > self.config.max_response_bytes):
                        raise MESError()
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > self.config.max_response_bytes:
                            raise MESError()
                        raw.extend(chunk)
                    if declared is not None and len(raw) != int(declared):
                        raise MESError()
                    payload = json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
                    return payload, plants
        except (TimeoutError, httpx.TimeoutException):
            raise MESUnavailable() from None
        except (httpx.RemoteProtocolError, httpx.DecodingError, ValueError, RecursionError):
            raise MESError() from None
        except httpx.TransportError:
            raise MESUnavailable() from None

    def _validate_record(self, raw, scope, plants):
        try:
            record = record_from_payload(raw)
        except ValidationError:
            raise MESError() from None
        if not scope.contains_record(record) or record.plant_code not in plants:
            raise MESError()
        # 上游记录通过 Schema 校验后，仍须防止服务凭据进入
        # 用户响应、快照或模型输入。
        secret = self.config.token.get_secret_value()
        if contains_credential(record.model_dump(mode='json'), secret):
            raise MESError()
        if len(record.model_dump_json(ensure_ascii=False)) > self.config.max_context_characters:
            raise MESError()
        return record

    async def read_context(self, work_order_id: str, *, scope: BusinessScope,
                           expected_source_revision=None, operation_id=None, job_card_id=None, batch_id=None, step_id=None) -> WorkOrderContext:
        TypeAdapter(Identifier).validate_python(work_order_id)
        if expected_source_revision is not None:
            TypeAdapter(Identifier).validate_python(expected_source_revision)
        selection = selection_kwargs(ExecutionSelection(operation_id=operation_id, job_card_id=job_card_id,batch_id=batch_id,step_id=step_id))
        if (operation_id is not None and not self.config.execution_selection or
                batch_id is not None and not self.config.batch_step_selection):
            raise MESSelectionUnavailable()
        suffix='qa-context' if self.config.batch_step_selection else 'context'
        payload, plants = await self._get(f"/v1/work-orders/{quote(work_order_id, safe='')}/{suffix}", scope=scope, params=selection or None)
        record = self._validate_record(payload, scope, plants)
        if self.config.batch_step_selection and record.schema_version!='openmes-work-order-v1':
            raise MESError()
        # 响应必须对应请求的完整执行层级，工单编号一致仍需比对选定实体。
        if record.work_order_id != work_order_id or selection_kwargs(record) != selection:
            raise MESError()
        if expected_source_revision is not None and record.source_revision != expected_source_revision:
            raise MESContextChanged()
        now = datetime.now(timezone.utc)
        return observed_context(record, fetched_at=now, last_verified_at=now)

    async def verify_context(self, previous: WorkOrderContext, *, scope: BusinessScope) -> WorkOrderContext:
        if not scope.contains_record(previous.record):
            raise BusinessAuthorizationDenied()
        current = await self.read_context(previous.record.work_order_id, scope=scope,
            expected_source_revision=previous.record.source_revision, **selection_kwargs(previous.record))
        # 修订号相同仍需核对投影内容，复核成功后保留首次采集时间。
        if current.payload_sha256 != previous.payload_sha256:
            raise MESError()
        return current.model_copy(update={'fetched_at': previous.fetched_at})

    async def list_operations(self, work_order_id, *, scope):
        if not self.config.execution_selection:
            raise MESSelectionUnavailable()
        TypeAdapter(Identifier).validate_python(work_order_id)
        raw, _ = await self._get(f'/v1/work-orders/{quote(work_order_id, safe="")}/operations', scope=scope)
        try:
            page = OperationPage.model_validate(raw)
        except ValidationError:
            raise MESError() from None
        if page.work_order_id != work_order_id:
            raise MESError()
        return page

    async def list_job_cards(self, work_order_id, operation_id, *, scope, cursor=None, limit=20):
        if not self.config.execution_selection:
            raise MESSelectionUnavailable()
        for value in (work_order_id, operation_id):
            TypeAdapter(Identifier).validate_python(value)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('Invalid page limit.')
        params = dict(limit=limit)
        if cursor is not None:
            params['cursor'] = cursor
        raw, _ = await self._get(f'/v1/work-orders/{quote(work_order_id, safe="")}/operations/{quote(operation_id, safe="")}/job-cards', scope=scope, params=params)
        try:
            page = JobCardPage.model_validate(raw)
        except ValidationError:
            raise MESError() from None
        if (page.work_order_id, page.operation_id) != (work_order_id, operation_id) or len(page.items) > limit:
            raise MESError()
        return page

    async def list_work_orders(self, *, scope: BusinessScope, cursor=None, limit=20) -> WorkOrderPage:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("page limit must be between 1 and 20")
        if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024):
            raise ValueError("invalid cursor")
        params = dict(limit=limit)
        if cursor is not None:
            params["cursor"] = cursor
        payload, plants = await self._get("/v1/work-orders", scope=scope, params=params)
        try:
            page = WorkOrderPage.model_validate(payload)
        except ValidationError:
            raise MESError() from None
        if len(page.items) > limit:
            raise MESError()
        for record in page.items:
            self._validate_record(record.model_dump(mode="json"), scope, plants)
        return page
