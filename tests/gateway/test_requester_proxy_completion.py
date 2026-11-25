"""Requester relays release output only through their authenticated completion gate."""
import json
from unittest.mock import AsyncMock

import pytest

from hermes_requester.boundary import BoundaryDenied
from tests.gateway.test_proxy_mode import (
    _FakeSession, _FakeSSEResponse, _make_runner, _make_source, _patch_aiohttp,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["verified", "missing-proof", "http-error"])
async def test_requester_buffers_output_until_completion_gate(monkeypatch, mode):
    runner = _make_runner()
    runner._hermes_requester_runtime = object()
    runner._run_still_current_fn = lambda *a: lambda: True
    runner._thread_metadata_for_source = lambda *a: None
    runner._delivery_adapter_for = lambda source: None
    # A managed requester must never start the ordinary streaming consumer.
    runner._proxy_stream_consumer = lambda *a: pytest.fail("unverified text previewed")
    monkeypatch.setattr("hermes_requester.worker.native_proxy_route", lambda runner: "http://worker.invalid")
    monkeypatch.setattr("hermes_requester.worker.native_proxy_request",
                        lambda *a: ("http://worker.invalid", {"proof": "trusted-fixture"}, b"signed-body"))
    recall = AsyncMock()
    monkeypatch.setattr("hermes_requester.reference_topic_recall.prepare_relay_reference_context", recall)
    metadata = {"fixture": "verified"}
    chunks = ["data: " + json.dumps({"choices": [{"delta": {"content": "private partial"}}]}) + "\n"]
    if mode == "verified":
        chunks.append("data: " + json.dumps({"hermes_requester": metadata}) + "\n")
    chunks.append("data: [DONE]\n")
    session = _FakeSession(_FakeSSEResponse(status=503 if mode == "http-error" else 200,
                                          sse_chunks=chunks, error_text="private upstream error"))
    async def finalize(actual_runner, source, text, proof):
        assert actual_runner is runner
        if mode != "verified":
            assert proof is None
            raise BoundaryDenied("requester_completion_proof_missing", executed=True)
        assert text == "private partial"
        assert proof == metadata
        return "cleared answer"
    monkeypatch.setattr("hermes_requester.delivery.finalize_native_proxy", finalize)
    with _patch_aiohttp(session):
        if mode != "verified":
            with pytest.raises(BoundaryDenied, match="proof_missing"):
                await runner._run_agent_via_proxy("question", "", [], _make_source(), "owned-session")
        else:
            result = await runner._run_agent_via_proxy("question", "", [], _make_source(), "owned-session")
            assert result["final_response"] == "cleared answer"
            assert result["response_previewed"] is False
    recall.assert_awaited_once()
    assert session.captured_json is None  # requester uses the signed body, never ambient native JSON
