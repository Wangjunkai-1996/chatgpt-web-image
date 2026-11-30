"""Recovered successes and durable accounting across different writer versions."""
import copy

import pytest

from cgimg import http_accounts as store, http_managed_usage as usage


def event(seq, success=True):
    base = {"seq": seq, "at": "2026-11-29T12:30:00.000Z", "charge": "used"}
    if success:
        return base | {"outcome": "success"}
    return base | {"outcome": "failure", "stage": "generate", "code": "upscale_failed"}


def test_read_only_baseline_and_checkpoint_before_eviction():
    limit = usage.HISTORY_LIMIT
    history = [event(seq, seq % 2 == 1) for seq in range(1, limit + 1)]
    row = {"usage_revision": limit + 2, "recent_usage": history}
    baseline = copy.deepcopy(row)
    assert usage.receipt(row)["successful_images_total"] == limit // 2
    assert row == baseline
    lease = {"usage_pending": True}
    assert usage.settle(row, lease)
    assert not usage.settle(row, lease)
    assert usage.receipt(row)["successful_images_total"] == limit // 2 + 1
    assert "successful_images_through_seq" not in usage.receipt(row)
    assert all(e["seq"] != 1 for e in row["recent_usage"])


def test_rollback_writes_join_without_recounting_or_losing_checkpoint():
    row = {"recent_usage": [], "usage_revision": 0}
    for _ in range(usage.HISTORY_LIMIT + 4):
        assert usage.settle(row, {"usage_pending": True})
    recorded = row["successful_images_total"]
    # Old writers update the event window and revisions but preserve unknown fields.
    for success in (True, False):
        row["recent_usage"].append(event(usage.advance(row), success))
        del row["recent_usage"][:-usage.HISTORY_LIMIT]
    usage.advance(row)  # Only a quota refresh.
    assert usage.receipt(row)["successful_images_total"] == recorded + 1
    assert usage.settle(row, {"usage_pending": True})
    assert usage.receipt(row)["successful_images_total"] == recorded + 2
    assert row["successful_images_total"] == recorded + 2
    assert row["successful_images_through_seq"] == row["usage_revision"]


@pytest.mark.parametrize("total,through", [(2, 1), (1, 4), (False, 2), (-1, 1)])
def test_malformed_checkpoint_is_rejected(total, through):
    with pytest.raises(store.StoreUnavailable):
        usage.receipt({"usage_revision": 3, "successful_images_total": total, "successful_images_through_seq": through})
