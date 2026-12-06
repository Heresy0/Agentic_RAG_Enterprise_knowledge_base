from unittest.mock import Mock

import pytest
from prometheus_client.parser import text_string_to_metric_families
from redis.exceptions import TimeoutError as RedisTimeout

from backend.app.documents.document_list_cache import DocumentListCache
from backend.app.monitoring.metrics import render_metrics


def _cache_read_counts():
    metrics, _ = render_metrics()
    return {
        sample.labels["result"]: sample.value
        for family in text_string_to_metric_families(metrics.decode("utf-8"))
        for sample in family.samples
        if sample.name == "enterprise_document_list_cache_reads_total"
    }


@pytest.mark.parametrize(("outcome", "payload"), [
    ("hit", b'{"items":[]}'),
    ("miss", None),
    ("invalid", b"not-json"),
    ("redis_error", RedisTimeout("simulated timeout")),
])
def test_document_list_cache_read_is_exported_under_the_matching_outcome(outcome, payload):
    redis = Mock()
    cache = DocumentListCache(redis, namespace="test")
    before = _cache_read_counts()

    if isinstance(payload, RedisTimeout):
        redis.get.side_effect = payload
        with pytest.raises(RedisTimeout):
            cache.get("key")
    else:
        redis.get.return_value = payload
        response = cache.get("key")
        if outcome == "hit":
            assert response is not None and response.items == []
        else:
            assert response is None

    after = _cache_read_counts()
    assert after.get(outcome, 0) == before.get(outcome, 0) + 1
    for other_outcome in (before.keys() | after.keys()) - {outcome}:
        assert after.get(other_outcome, 0) == before.get(other_outcome, 0)
