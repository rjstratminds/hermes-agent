"""Actual canonical FIFO claims retain live requester proof and native worker ownership."""
import asyncio
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Event
from types import SimpleNamespace as NS

import pytest

from gateway.session_api_turn import admit_api_turn
from gateway.session_ingress import execute_admission
from gateway.platforms.api_server_runs import api_worker_live_count
from tests.gateway.session_claims import claim as claim_row
from hermes_requester import api as requester_api, fifo
from hermes_requester.boundary import BoundaryDenied, ExecutionBoundary, current_admission
from hermes_requester.gateway import _HANDLER, _Handler


@dataclass(frozen=True)
class Identity:
    principal: str


@pytest.fixture
def ingress(api, owner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tmp_path.chmod(0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    api.config.extra["requester_worker"] = True
    runtime = NS()
    owner.runner._hermes_requester_runtime = runtime
    owner.runner._handle_message = lambda event: pytest.fail("unbound native execution")
    boundary = ExecutionBoundary(request_context_type=Identity, registry_provider=lambda: None,
                                 current=lambda admission: True, authorize=lambda *a: True)
    monkeypatch.setattr(api, "_finish_turn_result", lambda agent, result, *a, **kw: (result, {}))
    monkeypatch.setattr(api, "_record_api_metrics", lambda *a: None)
    monkeypatch.setattr(api._memory_sessions, "checkin", lambda agent: None)
    with boundary.admit(None, source_key=("telegram", "public", "chat", "root", "message", "profile"),
                        execution_venue="container", connections=frozenset()) as admission:
        with ExitStack() as stack:
            handler = _Handler(runtime, None, None, stack, admitted=True)
            state = requester_api._Request(api, admission)
            handler_token = _HANDLER.set(handler)
            request_token = requester_api._REQUEST.set(state)
            try:
                yield admission
            finally:
                requester_api._REQUEST.reset(request_token)
                _HANDLER.reset(handler_token)


def admitted_claim(api, owner, session="owned"):
    args = dict(user_message="question", conversation_history=[], session_id=session)
    admitted = admit_api_turn(api, **args)
    capability = fifo.register_api(api, admitted, args)
    return capability, admitted[1], claim_row(owner, admitted[1], admitted[2])


@pytest.mark.asyncio
async def test_canonical_claim_runs_exact_worker_without_foreign_context(api, owner, ingress, monkeypatch):
    foreign = ContextVar("foreign_request", default=None)
    token = foreign.set("different-caller")
    try:
        def run(**kwargs):
            assert current_admission() is ingress
            assert foreign.get() is None
            assert api_worker_live_count() >= 1
            return {"final_response": "cleared", "completed": True}
        agent = NS(run_conversation=run, session_id="owned")
        monkeypatch.setattr(api, "_create_agent", lambda **kw: agent)
        capability, ref, row = admitted_claim(api, owner)
        task = asyncio.create_task(execute_admission(owner, ref, row),
                                   context=fifo.scheduling_context(owner.runner))
        assert await task == "cleared"
        assert owner.pending_results[row["admission_id"]]["result"]["final_response"] == "cleared"
        assert owner.adopted[ref.session_id] == (row["generation"], agent)
        assert capability.done.is_set()
        assert api_worker_live_count() == 0
    finally:
        foreign.reset(token)


@pytest.mark.asyncio
async def test_cancel_revokes_and_waits_for_exact_canonical_worker(api, owner, ingress, monkeypatch):
    loop = asyncio.get_running_loop()
    started, interrupted = asyncio.Event(), asyncio.Event()
    release = Event()
    seen = []
    def run(**kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        with pytest.raises(BoundaryDenied):
            current_admission()
        seen.append("revoked-before-cleanup")
        return {"final_response": "withheld"}
    agent = NS(run_conversation=run, session_id="owned")
    monkeypatch.setattr(api, "_create_agent", lambda **kw: agent)
    monkeypatch.setattr("agent.interrupt_compat.request_hard_interrupt", lambda target, *a: interrupted.set() if target is agent else pytest.fail("foreign agent interrupted"))
    capability, ref, row = admitted_claim(api, owner)
    task = asyncio.create_task(execute_admission(owner, ref, row), context=fifo.scheduling_context(owner.runner))
    await asyncio.wait_for(started.wait(), 2)
    closer = asyncio.create_task(fifo.close_api(capability, revoke=True))
    try:
        await asyncio.wait_for(interrupted.wait(), 2)
        assert not ingress._lease.active
        assert not closer.done()
        assert api_worker_live_count() == 1
    finally:
        release.set()
    await asyncio.wait_for(closer, 2)
    with pytest.raises(BoundaryDenied):
        await task
    assert seen == ["revoked-before-cleanup"]
    assert api_worker_live_count() == 0
    assert api._inflight_agent_runs == 0


@pytest.mark.asyncio
async def test_recovered_claim_without_live_capability_refuses_before_agent_reads(api, owner, ingress, monkeypatch):
    admitted = admit_api_turn(api, user_message="recovered", conversation_history=[], session_id="recovered")
    monkeypatch.setattr(api, "_create_agent", lambda **kw: pytest.fail("recovered without source proof"))
    with pytest.raises(BoundaryDenied, match="live_capability_missing"):
        await execute_admission(owner, admitted[1], claim_row(owner, admitted[1], admitted[2]))


@pytest.mark.asyncio
async def test_real_native_receipt_registers_live_capability_before_schedule(owner, tmp_path, monkeypatch):
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from hermes_requester.gateway import source_key
    owner.runner.config = GatewayConfig()
    owner.runner._adapter_flag = lambda *a, **kw: False
    adapter = NS()
    owner.runner._adapter_for_source = lambda source: adapter
    owner.runner._adapter_profile_for_source = lambda source: None
    owner.runner._is_user_authorized_for_source = lambda *a, **kw: True
    owner.runner._hermes_requester_runtime = runtime = NS()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", user_id="sender")
    event = MessageEvent(text="native question", source=source, message_id="native-message")
    guard = ExecutionBoundary(request_context_type=Identity, registry_provider=lambda: None,
                              current=lambda admission: True, authorize=lambda *a: True)
    runtime.boundary = guard
    scheduled = []
    monkeypatch.setattr(owner, "_schedule", lambda ref: scheduled.append(ref))
    with guard.admit(None, source_key=source_key(event, source), execution_venue="container",
                     connections=frozenset()) as admission, ExitStack() as stack:
        handler = _Handler(runtime, owner.runner, event, stack, admitted=True)
        handler.reference_source_key = admission.source_key
        token = _HANDLER.set(handler)
        try:
            receipt = await owner.admit_native(event)
            assert scheduled == [receipt.ref]
            capability = owner._requester_live_claims[receipt.admission_id]
            assert capability.event is event
            row = owner.persistence.admissions.get(admission_id=receipt.admission_id)
            from gateway.session_authority import admission_row
            assert fifo.event_for_claim(owner, admission_row(row), event) is event
        finally:
            _HANDLER.reset(token)
