"""The add API returns one closed, conservative write outcome contract."""

import pytest

from ducky.hot.add import _write_outcome


@pytest.mark.parametrize("response,expected", [
    ({"status": "ok", "action": "direct"}, "stored"),
    ({"status": "ok", "action": "gated"}, "gated"),
    ({"status": "partial"}, "partial"),
    ({"status": "ok", "action": "local_only"}, "local_only"),
    ({"status": "ok", "action": "deferred_distillation"}, "deferred"),
    ({"status": "accepted", "durable": False, "action": "coalesce_buffered"}, "deferred"),
    ({"status": "ok", "action": "direct", "distillation": "skipped_llm_error"}, "deferred"),
    ({"status": "ok", "action": "direct", "gated": [{"reason": "mixed"}]}, "partial"),
    ({"status": "accepted", "durable": False, "gated": [{"reason": "mixed"}]}, "partial"),
    ({"status": "error"}, "unknown"),
    ({"status": "ok"}, "unknown"),
    ({"status": "ok", "write_outcome": "stored"}, "stored"),
])
def test_add_write_outcome_is_explicit_and_closed(response, expected):
    assert _write_outcome(response) == expected


def test_layer1_requires_committed_evidence():
    from ducky.layer1_selfcheck import _confirmed_write

    valid = {"event": "ADD", "id": "synthetic-id"}
    assert _confirmed_write("new", {}, {"results": [valid]})
    assert _confirmed_write("updated", {"existing_id": "id"}, None)
    assert not _confirmed_write("updated", {}, None)
    for result in (None, {}, {"results": []}, {"results": [{"event": "ADD"}]},
                   {"results": [valid, {"event": "NONE"}]},
                   {"results": [valid], "status": "partial"},
                   {"results": [valid], "gated": True}):
        assert not _confirmed_write("new", {}, result)
    assert _write_outcome({"status": "ok", "action": "new"}) == "unknown"
    assert _write_outcome({"status": "ok", "write_outcome": "stored", "gated": [1]}) == "partial"
