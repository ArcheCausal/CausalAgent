"""P2-M MCP v2 contracts and bounded-resource behavior."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import time
from unittest.mock import patch

import pytest

from Agent.CausalAgentMCP.auth import McpAuthError, sign_invocation, verify_invocation
from Agent.CausalAgentMCP.config import McpServerConfig
from Agent.CausalAgentMCP.executor_pool import (
    BoundedProcessPool,
    ExecutionOutcome,
    PoolExecutionError,
)
from Agent.CausalAgentMCP.runner_registry import (
    RunnerRegistryError,
    _pc,
    build_default_registry,
)
from Agent.CausalAgentMCP.service import CausalMcpService, McpServiceError
from Agent.deep_agent_tools.algorithm_specs import CDFM_SPEC, OLC_SPEC, PC_SPEC
from Agent.deep_agent_tools.error_codes import SafeErrorCode
from Agent.deep_agent_tools.identity import build_result_ref
from Agent.deep_agent_tools.models import (
    AlgorithmExecutionCommand,
    AlgorithmResult,
    AlgorithmResultProvenance,
    McpInvocationContext,
    StandardizedGraph,
)
from Agent.deep_agent_tools.algorithm_executor import AlgorithmExecutionResponse
from Agent.deep_agent_tools.mcp_algorithm_executor import McpAlgorithmExecutor
from tests.support.local_algorithm_execution import LocalAlgorithmExecutor
from app.agent.worker.mcp_client_pool import (
    McpClientPool,
    McpClientPoolConfig,
    McpPoolError,
    McpTransportError,
)
from app.agent.worker.execution_guard import JobExecutionGuard, JobExecutionRevoked


def test_default_mcp_registry_does_not_expose_disabled_olc() -> None:
    registry = build_default_registry()

    assert [item[0] for item in registry.capability_summary()] == [
        "causal.backdoor_ols",
        "causal.cdfm",
        "causal.direct_lingam",
        "causal.g_formula",
        "causal.mvpc",
        "causal.pc",
        "causal.pcmci_plus",
    ]
    assert registry.resolve(
        CDFM_SPEC.capability_id,
        CDFM_SPEC.version,
        CDFM_SPEC.spec_digest,
    ).capability_id == CDFM_SPEC.capability_id
    with pytest.raises(RunnerRegistryError) as exc_info:
        registry.resolve(
            OLC_SPEC.capability_id,
            OLC_SPEC.version,
            OLC_SPEC.spec_digest,
        )
    assert exc_info.value.safe_error_code is SafeErrorCode.UNKNOWN_CAPABILITY


def _context() -> McpInvocationContext:
    issued = datetime.now(timezone.utc)
    return McpInvocationContext(
        invocation_id="00000000-0000-0000-0000-000000000001",
        job_id="00000000-0000-0000-0000-000000000002",
        session_id="00000000-0000-0000-0000-000000000003",
        user_id=7,
        attempt_count=1,
        lease_epoch=4,
        worker_id="worker-1",
        input_snapshot_digest="file-hash",
        issued_at=issued,
        expires_at=issued + timedelta(minutes=5),
        key_id="current",
    )


def _command(context: McpInvocationContext) -> AlgorithmExecutionCommand:
    return AlgorithmExecutionCommand(
        invocation_id=context.invocation_id,
        capability_id=PC_SPEC.capability_id,
        capability_version=PC_SPEC.version,
        spec_digest=PC_SPEC.spec_digest,
        provider_call_id="call-1",
        input_identity="file-hash",
        parameters={"alpha": 0.05},
    )


def _config() -> McpServerConfig:
    return McpServerConfig(
        service_token="service-token",
        signing_key_current="secret",
        signing_key_previous=None,
        signing_key_id="current",
        signing_key_previous_id="previous",
    )


def _sleep_runner(_csv_data, parameters, _artifacts):
    time.sleep(parameters["delay"])
    return {"ok": True, "delay": parameters["delay"]}


def _signaled_process_runner(_csv_data, parameters, _artifacts):
    Path(parameters["started_path"]).touch()
    release_path = Path(parameters["release_path"])
    while not release_path.exists():
        time.sleep(0.01)
    return {"ok": True}


def test_hmac_binds_command_and_rejects_expired_context() -> None:
    context = _context()
    command = _command(context)
    signature = sign_invocation(context, command, "secret")
    verify_invocation(
        context,
        command,
        signature,
        keys={"current": "secret"},
    )

    changed = command.model_copy(update={"parameters": {"alpha": 0.1}})
    with pytest.raises(McpAuthError):
        verify_invocation(context, changed, signature, keys={"current": "secret"})

    expired = context.model_copy(
        update={
            "issued_at": datetime.now(timezone.utc) - timedelta(minutes=5),
            "expires_at": datetime.now(timezone.utc) - timedelta(minutes=4),
        }
    )
    with pytest.raises(McpAuthError):
        verify_invocation(expired, command, signature, keys={"current": "secret"})


def test_service_returns_normalized_result_without_raw_runner_text() -> None:
    from tests.support.local_algorithm_execution import LocalAlgorithmExecutor

    context = _context()
    executor = LocalAlgorithmExecutor()
    response = asyncio.run(executor.execute(_command(context), context))
    result = response.result.model_dump(mode="json")

    assert result["status"] == "valid"
    assert set(result["standardized_graph"]["nodes"]) == {"x", "y"}
    assert result["standardized_graph"]["edges"]
    assert result["diagnostics"]["sample_count"] == 100
    assert result["diagnostics"]["variable_count"] == 2
    assert result["diagnostics"]["metrics"]["n_features"] == 2
    assert result["provenance"]["algorithm_runner_version"] == "causalachieve-v3"
    assert result["implementation"]["runner_version"] == "causalachieve-v3"
    assert "runner" not in result
    assert "raw_payload" not in result
    assert response.raw_payload["data"]["edges"]


def test_algorithm_execution_contract_excludes_preprocessing_parameters() -> None:
    properties = AlgorithmExecutionCommand.model_json_schema()["properties"]

    assert "preprocessing" not in properties
    assert "approval" not in properties
    assert "input_identity" in properties


def test_service_logs_job_invocation_timeline_and_slow_threshold() -> None:
    import io
    import json
    import logging

    from observability.logging_runtime import JsonLogFormatter
    from tests.support.local_algorithm_execution import LocalAlgorithmExecutor

    async def scenario():
        context = _context()
        command = _command(context)
        pool = BoundedProcessPool(process_workers=1)
        local_input = LocalAlgorithmExecutor().validated_input
        service = CausalMcpService(
            config=replace(_config(), slow_log_seconds=0.001),
            registry=build_default_registry(),
            executor_pool=pool,
            authority_reader=lambda _context: local_input,
        )
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonLogFormatter("causal-mcp", "test"))
        logger = logging.getLogger("Agent.CausalAgentMCP.service")
        previous_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        await pool.start()
        try:
            payload = await service.execute_payload({
                "command": command.model_dump(mode="json"),
                "trusted_context": context.model_dump(mode="json"),
                "signature": sign_invocation(context, command, "secret"),
            })
        finally:
            await pool.close()
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
        return payload, [json.loads(line) for line in stream.getvalue().splitlines()]

    payload, observed = asyncio.run(scenario())
    assert payload["ok"] is True
    assert payload["result"]["status"] == "valid"
    events = [item["event_code"] for item in observed]
    assert events[0] == "mcp.request.received"
    assert events[-1] == "mcp.tool.finished"
    assert events.count("mcp.request.accepted") == 1
    assert events.count("mcp.tool.slow") == 1
    # 慢调用计时包含排队，告警可以先于实际获得执行槽的 accepted 事件。
    for item in observed:
        assert item["job_id"] == _context().job_id
        assert item["invocation_id"] == _context().invocation_id
        assert item["tool"] == PC_SPEC.capability_id


def test_bounded_pool_times_out_before_returning_late_result() -> None:
    def slow_runner(_csv_data, _parameters, _artifacts):
        import time

        time.sleep(0.12)
        return {"ok": True}

    async def scenario():
        pool = BoundedProcessPool(
            process_workers=1,
            queue_capacity=0,
            enqueue_timeout_seconds=0.02,
            executor_factory=ThreadPoolExecutor,
        )
        await pool.start()
        try:
            with pytest.raises(PoolExecutionError) as error:
                await pool.execute(
                    capability_id="test",
                    runner=slow_runner,
                    csv_data="A,B\n1,2\n",
                    parameters={},
                    timeout_seconds=0.01,
                    concurrency=1,
                )
            assert error.value.safe_error_code.value == "ALGORITHM_TIMED_OUT"
            await asyncio.sleep(0.15)
            result = await pool.execute(
                capability_id="test",
                runner=slow_runner,
                csv_data="A,B\n1,2\n",
                parameters={},
                timeout_seconds=1,
                concurrency=1,
            )
            assert result.value["ok"] is True
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_bounded_pool_releases_capability_after_global_admission_timeout() -> None:
    def slow_runner(_csv_data, _parameters, _artifacts):
        import time

        time.sleep(0.08)
        return {"ok": True}

    def quick_runner(_csv_data, _parameters, _artifacts):
        return {"ok": True}

    async def scenario():
        pool = BoundedProcessPool(
            process_workers=1,
            queue_capacity=0,
            enqueue_timeout_seconds=0.01,
            executor_factory=ThreadPoolExecutor,
        )
        await pool.start()
        try:
            occupied = asyncio.create_task(
                pool.execute(
                    capability_id="capability.a",
                    runner=slow_runner,
                    csv_data="A\n1\n",
                    parameters={},
                    timeout_seconds=1,
                    concurrency=1,
                )
            )
            await asyncio.sleep(0.01)
            with pytest.raises(PoolExecutionError):
                await pool.execute(
                    capability_id="capability.b",
                    runner=quick_runner,
                    csv_data="A\n1\n",
                    parameters={},
                    timeout_seconds=1,
                    concurrency=1,
                )
            await occupied
            recovered = await pool.execute(
                capability_id="capability.b",
                runner=quick_runner,
                csv_data="A\n1\n",
                parameters={},
                timeout_seconds=1,
                concurrency=1,
            )
            assert recovered.value["ok"] is True
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_cancel_terminates_only_the_target_invocation_process(tmp_path) -> None:
    async def scenario():
        pool = BoundedProcessPool(
            process_workers=2,
            queue_capacity=1,
        )
        await pool.start()
        identity = ("job-1", 1, 1, "worker-1")
        target_started = tmp_path / "target-started"
        sibling_started = tmp_path / "sibling-started"
        sibling_release = tmp_path / "sibling-release"
        canceled = asyncio.create_task(
            pool.execute(
                capability_id="test.cancel",
                runner=_signaled_process_runner,
                csv_data="A\n1\n",
                parameters={"started_path": str(target_started), "release_path": str(tmp_path / "target-release")},
                timeout_seconds=45,
                concurrency=2,
                invocation_id="inv-cancel",
                execution_identity=identity,
            )
        )
        sibling = asyncio.create_task(
            pool.execute(
                capability_id="test.cancel",
                runner=_signaled_process_runner,
                csv_data="A\n1\n",
                parameters={"started_path": str(sibling_started), "release_path": str(sibling_release)},
                timeout_seconds=45,
                concurrency=2,
                invocation_id="inv-sibling",
                execution_identity=identity,
            )
        )
        async with asyncio.timeout(25):
            while not (target_started.exists() and sibling_started.exists()):
                await asyncio.sleep(0.01)
        cancellation = await pool.cancel(
            "inv-cancel",
            execution_identity=identity,
        )
        assert cancellation.status == "canceled"
        with pytest.raises(PoolExecutionError) as error:
            await canceled
        assert error.value.safe_error_code == SafeErrorCode.ALGORITHM_CANCELED
        assert not sibling.done()
        sibling_release.touch()
        assert (await sibling).value["ok"] is True
        assert (
            await pool.cancel("inv-cancel", execution_identity=identity)
        ).status == "already_canceled"
        assert (
            await pool.cancel(
                "inv-cancel",
                execution_identity=("job-other", 1, 1, "worker-1"),
            )
        ).status == "identity_mismatch"
        await pool.close()

    asyncio.run(scenario())


def test_authority_reader_failure_is_mapped_to_safe_transport_error() -> None:
    def broken_reader(_context):
        raise RuntimeError("driver connection details")

    async def scenario():
        context = _context()
        command = _command(context)
        pool = BoundedProcessPool(process_workers=1)
        service = CausalMcpService(
            config=_config(), registry=build_default_registry(),
            executor_pool=pool, authority_reader=broken_reader,
        )
        await pool.start()
        try:
            return await service.execute_payload({
                "command": command.model_dump(mode="json"),
                "trusted_context": context.model_dump(mode="json"),
                "signature": sign_invocation(context, command, "secret"),
            })
        finally:
            await pool.close()

    payload = asyncio.run(scenario())
    assert payload["ok"] is True
    assert payload["result"]["status"] == "execution_failed"
    assert payload["result"]["diagnostics"]["safe_error_code"] == "MCP_TRANSPORT_FAILED"
    assert "driver connection details" not in str(payload)


@pytest.mark.parametrize("revoke_on_read", [2, 3])
def test_service_rechecks_lease_before_process_start_and_after_result(revoke_on_read, caplog) -> None:
    """本地权威 reader 在执行前或完成后撤销资格；不证明 MySQL fencing。"""
    local_input = LocalAlgorithmExecutor().validated_input
    calls = 0
    caplog.set_level("INFO", logger="Agent.CausalAgentMCP.service")

    def authority_reader(_context):
        nonlocal calls
        calls += 1
        if calls == revoke_on_read:
            raise McpServiceError(SafeErrorCode.MCP_LEASE_STALE)
        return local_input

    async def scenario():
        context = _context()
        command = _command(context)
        pool = BoundedProcessPool(process_workers=1)
        service = CausalMcpService(
            config=_config(), registry=build_default_registry(),
            executor_pool=pool, authority_reader=authority_reader,
        )
        await pool.start()
        try:
            return await service.execute_payload({
                "command": command.model_dump(mode="json"),
                "trusted_context": context.model_dump(mode="json"),
                "signature": sign_invocation(context, command, "secret"),
            })
        finally:
            await pool.close()

    payload = asyncio.run(scenario())
    assert calls == revoke_on_read
    assert payload["ok"] is True
    assert payload["result"]["status"] == "execution_failed"
    assert payload["result"]["diagnostics"]["safe_error_code"] == "MCP_LEASE_STALE"
    assert payload["result"]["standardized_graph"] is None
    assert payload["result"]["raw_result_ref"] is None
    accepted = [record for record in caplog.records
                if getattr(record, "event_code", None) == "mcp.request.accepted"]
    # 第二次强读失败发生在提交进程前；第三次强读失败发生在实际执行后。
    assert len(accepted) == (1 if revoke_on_read == 3 else 0)


def test_pc_runner_forwards_spec_alpha() -> None:
    csv_data = "A,B\n" + "0,0\n0,0\n1,1\n1,1\n" * 50
    result = _pc(csv_data, {"alpha": 0.2, "test": "chisq"}, {"semantic_kinds": {"A": "binary", "B": "binary"}})
    assert result["success"] is True
    assert result["diagnostics"]["alpha"] == 0.2
    assert result["diagnostics"]["independence_test"] == "chisq"
    assert result["diagnostics"]["n_samples"] == 200


def test_service_exposes_algorithm_timeout_as_result_status() -> None:
    """真实密集 PC 工作负载超过一秒 deadline；包括子进程启动时间。"""
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(108)
    source = rng.normal(size=(1000, 1))
    frame = pd.DataFrame(
        source + 0.05 * rng.normal(size=(1000, 200)),
        columns=[f"x{index}" for index in range(200)],
    )
    local_input = LocalAlgorithmExecutor(
        frame.to_csv(index=False),
        semantic_kinds={column: "continuous" for column in frame.columns},
    ).validated_input

    async def scenario():
        context = _context()
        command = _command(context)
        pool = BoundedProcessPool(process_workers=1)
        service = CausalMcpService(
            config=replace(_config(), algorithm_deadline_seconds=1),
            registry=build_default_registry(), executor_pool=pool,
            authority_reader=lambda _context: local_input,
        )
        await pool.start()
        try:
            return await service.execute_payload({
                "command": command.model_dump(mode="json"),
                "trusted_context": context.model_dump(mode="json"),
                "signature": sign_invocation(context, command, "secret"),
            })
        finally:
            await pool.close()

    payload = asyncio.run(scenario())
    assert payload["ok"] is True
    assert payload["result"]["status"] == "timed_out"
    assert payload["result"]["diagnostics"]["safe_error_code"] == "ALGORITHM_TIMED_OUT"
    assert payload["result"]["standardized_graph"] is None
    assert payload["result"]["raw_result_ref"] is None


def test_service_cancel_is_identity_bound_and_idempotent() -> None:
    class CancelPool:
        def ready(self) -> bool:
            return True

        async def cancel(self, invocation_id, *, execution_identity):
            assert invocation_id == _context().invocation_id
            assert execution_identity == (
                _context().job_id,
                1,
                4,
                "worker-1",
            )
            return SimpleNamespace(status="canceled", invocation_id=invocation_id)

    async def scenario():
        context = _context()
        command = _command(context)
        service = CausalMcpService(
            config=_config(),
            registry=build_default_registry(),
            executor_pool=CancelPool(),
            authority_reader=lambda _context: LocalAlgorithmExecutor().validated_input,
            database_probe=lambda: True,
        )
        return await service.cancel_payload(
            {
                "command": command.model_dump(mode="json"),
                "trusted_context": context.model_dump(mode="json"),
                "signature": sign_invocation(context, command, "secret"),
            }
        )

    payload = asyncio.run(scenario())
    assert payload["ok"] is True
    assert payload["cancellation"]["status"] == "canceled"


class _FakeClient:
    def __init__(self, _transport, **_kwargs):
        self.session = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def list_tools(self):
        return SimpleNamespace(
            tools=[
                SimpleNamespace(name="execute_algorithm"),
                SimpleNamespace(name="cancel_algorithm"),
            ]
        )

    async def call_tool(self, _name, arguments):
        return SimpleNamespace(structured_content={"ok": True, "arguments": arguments})


class _FakeHttpClient:
    async def __aexit__(self, *_args):
        return None


def test_client_pool_separates_execute_and_control_lanes() -> None:
    async def scenario():
        pool = McpClientPool(
            McpClientPoolConfig(
                url="http://causal-mcp:8080/mcp",
                service_token="token",
                pool_size=2,
                max_in_flight_per_client=1,
                acquire_timeout_seconds=0.01,
                control_pool_size=1,
                control_max_in_flight_per_client=2,
                control_acquire_timeout_seconds=0.01,
                max_connections=4,
                max_keepalive_connections=4,
            ),
            http_client=_FakeHttpClient(),
            client_factory=_FakeClient,
            transport_factory=lambda *_args, **_kwargs: object(),
        )
        await pool.start()
        execute = [await pool.acquire("execute") for _ in range(2)]
        control = [await pool.acquire("control") for _ in range(2)]
        try:
            assert {lease.member.lane for lease in execute} == {"execute"}
            assert {lease.member.lane for lease in control} == {"control"}
            assert len({lease.member.member_id for lease in control}) == 1
            with pytest.raises(McpPoolError):
                await pool.acquire("execute")
            with pytest.raises(McpPoolError):
                await pool.acquire("control")
        finally:
            await asyncio.gather(*(lease.release() for lease in execute + control))
            await pool.close()

    asyncio.run(scenario())


def test_client_pool_rejects_insufficient_http_or_control_capacity() -> None:
    base = dict(
        url="http://causal-mcp:8080/mcp",
        service_token="token",
        pool_size=2,
        max_in_flight_per_client=1,
        control_pool_size=1,
        control_max_in_flight_per_client=2,
        max_connections=4,
        max_keepalive_connections=4,
    )
    with pytest.raises(ValueError, match="HTTP connection pool"):
        McpClientPoolConfig(**{**base, "max_connections": 3}).validate()
    with pytest.raises(ValueError, match="control capacity"):
        McpClientPoolConfig(
            **{**base, "control_max_in_flight_per_client": 1}
        ).validate()


def test_cancel_tool_uses_control_lane_while_execute_lane_is_full() -> None:
    async def scenario():
        pool = McpClientPool(
            McpClientPoolConfig(
                url="http://causal-mcp:8080/mcp",
                service_token="token",
                acquire_timeout_seconds=0.01,
                control_acquire_timeout_seconds=0.01,
            ),
            http_client=_FakeHttpClient(),
            client_factory=_FakeClient,
            transport_factory=lambda *_args, **_kwargs: object(),
        )
        await pool.start()
        execute = [await pool.acquire("execute") for _ in range(2)]
        try:
            response = await pool.cancel_tool({}, invocation_id="inv-control")
            assert response.structured_content["ok"] is True
            assert all(lease.member.lane == "execute" for lease in execute)
        finally:
            await asyncio.gather(*(lease.release() for lease in execute))
            await pool.close()

    asyncio.run(scenario())


def test_control_member_reconnect_preserves_lane_and_close_drains_all_members() -> None:
    async def scenario():
        pool = McpClientPool(
            McpClientPoolConfig(
                url="http://causal-mcp:8080/mcp",
                service_token="token",
            ),
            http_client=_FakeHttpClient(),
            client_factory=_FakeClient,
            transport_factory=lambda *_args, **_kwargs: object(),
        )
        await pool.start()
        control = next(member for member in pool.members if member.lane == "control")
        old_owner_tasks = [member.owner_task for member in pool.members]
        await pool.ensure_reconnected(control.member_id, control.generation)
        replacement = next(
            member for member in pool.members if member.member_id == control.member_id
        )
        assert replacement.lane == "control"
        assert replacement.generation == control.generation + 1
        replacement_owner = replacement.owner_task
        await pool.close()
        assert not pool.members
        assert all(task is not None and task.done() for task in old_owner_tasks)
        assert replacement_owner is not None and replacement_owner.done()

    asyncio.run(scenario())


def test_executor_reuses_invocation_id_for_structured_mcp_result() -> None:
    context = _context()
    command = _command(context)
    result = AlgorithmResult(
        result_ref=build_result_ref(invocation_id=context.invocation_id),
        invocation_id=context.invocation_id,
        provider_call_id=command.provider_call_id,
        capability_id=command.capability_id,
        capability_version=command.capability_version,
        status="valid",
        standardized_graph=StandardizedGraph(graph_semantics="dag"),
        provenance=AlgorithmResultProvenance(
            job_id=context.job_id,
            attempt_count=context.attempt_count,
            lease_epoch=context.lease_epoch,
            input_identity=command.input_identity,
            spec_digest=command.spec_digest,
            invocation_id=context.invocation_id,
            capability_id=command.capability_id,
            capability_version=command.capability_version,
        ),
    )

    class FakePool:
        async def call_tool(self, arguments, **_kwargs):
            assert arguments["trusted_context"]["job_id"] == context.job_id
            return SimpleNamespace(
                structured_content={"ok": True, "result": result.model_dump(mode="json")}
            )

    output = asyncio.run(
        McpAlgorithmExecutor(FakePool(), signing_key="secret").execute(
            command, context
        )
    )
    assert output.invocation_id == context.invocation_id
    assert output.result_ref == result.result_ref


def test_executor_keeps_private_runner_payload_outside_algorithm_result() -> None:
    context = _context()
    command = _command(context)
    result = AlgorithmResult(
        result_ref=build_result_ref(invocation_id=context.invocation_id),
        invocation_id=context.invocation_id,
        provider_call_id=command.provider_call_id,
        capability_id=command.capability_id,
        capability_version=command.capability_version,
        status="valid",
        standardized_graph=StandardizedGraph(graph_semantics="dag"),
        provenance=AlgorithmResultProvenance(
            job_id=context.job_id,
            attempt_count=context.attempt_count,
            lease_epoch=context.lease_epoch,
            input_identity=command.input_identity,
            spec_digest=command.spec_digest,
            invocation_id=context.invocation_id,
            capability_id=command.capability_id,
            capability_version=command.capability_version,
        ),
    )
    raw_payload = {
        "success": True,
        "raw_results": {
            "logits": [[0.0, 1.0], [2.0, 0.0]],
            "probabilities": [[0.0, 0.7], [0.8, 0.0]],
            "threshold": 0.5,
        },
    }

    class FakePool:
        async def call_tool(self, _arguments, **_kwargs):
            return SimpleNamespace(
                structured_content={
                    "ok": True,
                    "result": result.model_dump(mode="json"),
                    "raw_payload": raw_payload,
                }
            )

    output = asyncio.run(
        McpAlgorithmExecutor(FakePool(), signing_key="secret").execute(
            command, context
        )
    )
    assert isinstance(output, AlgorithmExecutionResponse)
    assert output.result.result_ref == result.result_ref
    assert output.raw_payload == raw_payload


def test_executor_checks_guard_after_remote_response_and_propagates_revocation() -> None:
    context = _context()
    command = _command(context)
    guard = JobExecutionGuard("job", "worker", 1, 1)
    calls = []

    async def ensure_active():
        calls.append("ensure")

    async def check_after_call():
        calls.append("after")
        raise JobExecutionRevoked("revoked after MCP response")

    guard.ensure_active = ensure_active
    guard.check_after_call = check_after_call

    class FakePool:
        async def call_tool(self, *_args, **_kwargs):
            return SimpleNamespace(structured_content={"ok": True, "result": {}})

    token = guard.install()
    try:
        with pytest.raises(JobExecutionRevoked):
            asyncio.run(
                McpAlgorithmExecutor(FakePool(), signing_key="secret").execute(
                    command, context
                )
            )
    finally:
        JobExecutionGuard.reset(token)
    assert calls == ["ensure", "after"]


def test_executor_maps_remote_stale_lease_to_job_execution_revoked() -> None:
    context = _context()
    command = _command(context)

    class FakePool:
        async def call_tool(self, *_args, **_kwargs):
            return SimpleNamespace(
                structured_content={
                    "ok": False,
                    "error": {"code": SafeErrorCode.MCP_LEASE_STALE.value},
                }
            )

    with pytest.raises(JobExecutionRevoked) as error:
        asyncio.run(
            McpAlgorithmExecutor(FakePool(), signing_key="secret").execute(
                command, context
            )
        )
    assert error.value.invocation_id == command.invocation_id
    assert error.value.remote_execution_status == "revoked"


def test_executor_stops_before_retry_backoff_when_guard_is_revoked() -> None:
    context = _context()
    command = _command(context)
    guard = JobExecutionGuard("job", "worker", 1, 1)
    calls = []

    async def ensure_active():
        calls.append("ensure")

    async def check_after_call():
        calls.append("after")
        raise JobExecutionRevoked("revoked before retry")

    guard.ensure_active = ensure_active
    guard.check_after_call = check_after_call

    class FakePool:
        call_count = 0

        async def call_tool(self, *_args, **_kwargs):
            self.call_count += 1
            raise McpTransportError("mcp-1", 0)

    pool = FakePool()
    token = guard.install()
    try:
        with pytest.raises(JobExecutionRevoked):
            asyncio.run(
                McpAlgorithmExecutor(
                    pool,
                    signing_key="secret",
                    retry_backoff_seconds=0,
                ).execute(command, context)
            )
    finally:
        JobExecutionGuard.reset(token)
    assert pool.call_count == 1
    assert calls == ["ensure", "after"]


def test_executor_marks_canceled_remote_call_with_same_invocation_identity() -> None:
    context = _context()
    command = _command(context)

    class FakePool:
        async def call_tool(self, *_args, **_kwargs):
            raise asyncio.CancelledError()

        async def cancel_tool(self, *_args, **_kwargs):
            return SimpleNamespace(
                structured_content={
                    "ok": True,
                    "cancellation": {
                        "status": "canceled",
                        "invocation_id": command.invocation_id,
                    },
                }
            )

    with pytest.raises(asyncio.CancelledError) as error:
        asyncio.run(
            McpAlgorithmExecutor(FakePool(), signing_key="secret").execute(
                command, context
            )
        )
    assert error.value.invocation_id == command.invocation_id
    assert error.value.remote_execution_status == "canceled"


def test_executor_guard_revocation_cancels_the_remote_invocation() -> None:
    context = _context()
    command = _command(context)
    guard = JobExecutionGuard(context.job_id, context.worker_id, 1, 4)

    async def ensure_active():
        if guard.revoked:
            raise JobExecutionRevoked("revoked")

    guard.ensure_active = ensure_active
    guard.check_after_call = ensure_active

    class FakePool:
        cancel_calls = 0

        async def call_tool(self, *_args, **_kwargs):
            await asyncio.Event().wait()

        async def cancel_tool(self, *_args, **_kwargs):
            self.cancel_calls += 1
            return SimpleNamespace(
                structured_content={
                    "ok": True,
                    "cancellation": {
                        "status": "canceled",
                        "invocation_id": command.invocation_id,
                    },
                }
            )

    async def scenario():
        pool = FakePool()
        token = guard.install()
        try:
            task = asyncio.create_task(
                McpAlgorithmExecutor(pool, signing_key="secret").execute(
                    command, context
                )
            )
            await asyncio.sleep(0.01)
            guard.mark_revoked(status="canceled", execution_state="draining")
            with pytest.raises(JobExecutionRevoked) as error:
                await task
            assert error.value.remote_execution_status == "canceled"
            assert pool.cancel_calls == 1
        finally:
            JobExecutionGuard.reset(token)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status"),
    ["canceled", "cancel_pending", "already_canceled", "already_finished", "not_found"],
)
def test_cancel_remote_preserves_server_status(status: str) -> None:
    context = _context()
    command = _command(context)

    class FakePool:
        async def cancel_tool(self, *_args, **_kwargs):
            return SimpleNamespace(
                structured_content={"cancellation": {"status": status}}
            )

    result = asyncio.run(
        McpAlgorithmExecutor(FakePool(), signing_key="secret")._cancel_remote(
            arguments={}, command=command, retry_ordinal=0
        )
    )
    assert result == status


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        (
            McpPoolError(SafeErrorCode.MCP_CAPACITY_EXHAUSTED, lane="control"),
            "control_capacity_timeout",
        ),
        (McpTransportError("mcp-control-1", 0), "transport_error"),
        (ValueError("invalid response"), "invalid_response"),
    ],
)
def test_cancel_remote_maps_failures_to_unknown(failure, expected_reason) -> None:
    context = _context()
    command = _command(context)
    observed = []

    class FakePool:
        async def cancel_tool(self, *_args, **_kwargs):
            raise failure

    with patch(
        "Agent.deep_agent_tools.mcp_algorithm_executor.log_event",
        side_effect=lambda _logger, event, **kwargs: observed.append(
            (event, kwargs.get("details"))
        ),
    ):
        result = asyncio.run(
            McpAlgorithmExecutor(FakePool(), signing_key="secret")._cancel_remote(
                arguments={}, command=command, retry_ordinal=0
            )
        )
    assert result == "unknown"
    assert observed[-1][1]["reason_code"] == expected_reason


def test_cancel_remote_response_timeout_is_unknown() -> None:
    context = _context()
    command = _command(context)
    observed = []

    class FakePool:
        async def cancel_tool(self, *_args, **_kwargs):
            await asyncio.Event().wait()

    with patch(
        "Agent.deep_agent_tools.mcp_algorithm_executor.log_event",
        side_effect=lambda _logger, event, **kwargs: observed.append(
            (event, kwargs.get("details"))
        ),
    ):
        result = asyncio.run(
            McpAlgorithmExecutor(
                FakePool(), signing_key="secret", cancel_timeout_seconds=0.01
            )._cancel_remote(arguments={}, command=command, retry_ordinal=0)
        )
    assert result == "unknown"
    assert observed[-1][1]["reason_code"] == "response_timeout"


def test_cancel_remote_propagates_outer_cancellation() -> None:
    context = _context()
    command = _command(context)

    class FakePool:
        async def cancel_tool(self, *_args, **_kwargs):
            await asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(
            McpAlgorithmExecutor(FakePool(), signing_key="secret")._cancel_remote(
                arguments={}, command=command, retry_ordinal=0
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
