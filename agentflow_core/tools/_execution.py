"""Invoke a tool implementation and drive its work and progress streams."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator
import contextlib
import contextvars
import copy
from dataclasses import replace
import inspect
import time
from typing import (
    TYPE_CHECKING,
    Any,
    TypeGuard,
    cast,
)

from agentflow_core.base_client import get_client
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
from agentflow_core.citations.assignment import assign_web_search_citations
from agentflow_core.citations.source_slots import search_source_kind
from agentflow_core.context.tool_context import (
    get_tenant_id,
)
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.evals import dispatcher as eval_dispatcher
from agentflow_core.evals.context import live_tool_scope
from agentflow_core.evals.tool_behavior import find_tool_mock
from agentflow_core.exceptions import ToolError, ToolExecutionError
from agentflow_core.execution.tool_concurrency import tool_operation_slot
from agentflow_core.models.executable import (
    Event,
    ExecutionContext,
    ensure_owned_seq_capacity,
    progress_delta_event,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_histogram, safe_increment
from agentflow_core.observability.usage_context import tool_call_metrics_scope
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.tool_arguments import (
    typed_call_arguments,
)
from agentflow_core.tools.operation_receipts import tool_operation_receipt
from agentflow_core.tools.progress import DeclarativeProgressEmitter, ToolProgress
from agentflow_core.tools.runtime_context import ToolRuntimeContext, tool_runtime_scope
from agentflow_core.tools.sandbox import credential_policy
from agentflow_core.tools.sandbox.credential_policy import SandboxSourceIdentity
from agentflow_core.tools.sandbox.host_bridge import SandboxHostBridge
from agentflow_core.tools.sandbox.module_source import load_module_source
from agentflow_core.tools.sandbox.sugarbun_executor import execute_sugarbun_export, sugarbun_source_name_for_tool
from agentflow_core.tools.tool_pool import get_tool_executor

if TYPE_CHECKING:
    from agentflow_core.connections.runtime import ToolConnections
    from agentflow_core.tools.tool import Tool

logger = get_logger()


class _Sentinel:
    """Sentinel type to distinguish 'not provided' from None."""


_UNSET = _Sentinel()


async def _closing_connections(stream: AsyncIterator[Any], connections: Any) -> AsyncGenerator[Any, None]:
    """Yield a streaming tool's items, closing its bound connections once the stream ends or is abandoned."""
    try:
        async for item in stream:
            yield item
    finally:
        await connections.aclose()


def _is_async_iterable_result(result: Any) -> TypeGuard[AsyncIterable[Any]]:
    return hasattr(result, "__aiter__")


async def _next_event(iterator: AsyncIterator[Event]) -> Event:
    return await iterator.__anext__()


def _eval_environment_arguments(self: "Tool", validated_args: dict[str, Any]) -> dict[str, Any]:
    """Hydrate defaults using this tool implementation's public contract."""
    eval_environment_arguments = dict(validated_args)
    if self.func is not None:
        for parameter in inspect.signature(self.func).parameters.values():
            if (
                parameter.name != self._runtime_param_name
                and self._is_public_param_name(parameter.name)
                and parameter.default is not inspect.Parameter.empty
            ):
                eval_environment_arguments.setdefault(parameter.name, parameter.default)
    return eval_environment_arguments


def _is_eval_environment_mock(self: "Tool", eval_environment: str | None) -> bool:
    if eval_environment is None:
        return False
    return eval_dispatcher.eval_environment_includes_tool(eval_environment, self.name)


async def _execute_with_retry(
    self: "Tool",
    validated_args: dict[str, Any],
    context: ExecutionContext,
    runtime: ToolRuntimeContext,
    *,
    call_timeout: float,
) -> Any:
    """Dispatch recorded and eval-environment data before any concrete tool implementation can perform I/O."""
    if context.recorded_tool_call is not None:
        return context.recorded_tool_call.replay(self.name)
    saved_mock = find_tool_mock(runtime.client.eval_tool_mocks, self)
    eval_environment = runtime.client.eval_environment
    if saved_mock is None and (eval_environment is None or not self._is_eval_environment_mock(eval_environment)):
        return await self._execute_live(validated_args, context, runtime, call_timeout=call_timeout)

    arguments = self._eval_environment_arguments(validated_args)
    if self.argument_validator is not None:
        self.argument_validator(arguments)
    conversation_id = runtime.conversation.conversation_id
    if saved_mock is not None:
        result = copy.deepcopy(saved_mock.response)
    else:
        assert eval_environment is not None
        result = await eval_dispatcher.dispatch_eval_environment_tool(
            eval_environment=eval_environment,
            conversation_id=conversation_id,
            tool_name=self.name,
            arguments=arguments,
        )

    # Fixtures own the sources. Only the current conversation can supply their citation handles.
    if isinstance(result, dict) and search_source_kind(self.name, result) == "search_web":
        if conversation_id is None:
            raise ToolError(
                "Web citation handles require a conversation.",
                tool_name=self.name,
                error_type="MISSING_CONTEXT",
                is_retryable=False,
            )
        await assign_web_search_citations(result, conversation_id=conversation_id)
    return result


async def _execute_live(
    self: "Tool",
    validated_args: dict[str, Any],
    context: ExecutionContext,
    runtime: ToolRuntimeContext,
    *,
    call_timeout: float,
) -> Any:
    """Execute the concrete tool implementation under the call timeout."""

    async def execute_function():
        await self._initialize_client_dependencies()
        # Use secure execution if configured and function code is available
        if self.secure_execution and self.sandbox_mode == "sugarbun":
            owner = None
            if self.runtime_configuration.get("result_artifact") == "runtime_result":
                conversation_id = runtime.conversation.conversation_id
                message_id = runtime.conversation.message_id
                if not conversation_id or not message_id or runtime.identity.tenant_id != get_tenant_id():
                    raise ToolError(
                        "Publishing a runtime result requires a conversation message in this tenant",
                        tool_name=self.name,
                        error_type="RuntimeResultNoConversation",
                    )
                owner = (conversation_id, message_id)
            started = time.monotonic()
            output = await self._execute_securely(
                validated_args,
                execution_timeout=call_timeout,
                call_id=context.call_id,
            )
            if owner is None:
                return output

            from agentflow_core.artifacts.artifact_service import ArtifactService
            from agentflow_core.bundled.artifacts.runtime_result.content import RuntimeResult

            conversation_id, message_id = owner
            source = sugarbun_source_name_for_tool(self.persistent_metadata)
            content = RuntimeResult(
                language="typescript" if source.endswith(".ts") else "javascript",
                execution_time=time.monotonic() - started,
                status="success",
                result=output,
            )
            saved = await ArtifactService.create_artifact(
                conversation_id=conversation_id,
                artifact_type="runtime_result",
                content=content.model_dump(),
                created_by_part_id=message_id,
            )
            return {"result": output, "artifact_ids": [saved.id]}
        elif self.func:
            return await self._execute_function_directly(validated_args, runtime=runtime)
        else:
            raise ValueError("No function or function code available for execution")

    async def execute_with_timeout():
        try:
            return await await_with_cancellation(
                execute_function(),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
                timeout=call_timeout,
            )
        except asyncio.TimeoutError as e:
            raise ToolExecutionError(
                message=f"Tool execution timed out after {call_timeout} seconds",
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=f"execute_{self.name}",
                is_retryable=False,
                error_type="TIMEOUT",
                details={"timeout_seconds": call_timeout},
            ) from e

    try:
        return await execute_with_timeout()
    except (OperationCancelled, asyncio.CancelledError, ToolError):
        raise
    except Exception as e:
        raise self._execution_error(e, validated_args) from e


def _execution_error(self: "Tool", error: Exception, validated_args: dict[str, Any]) -> ToolExecutionError:
    """Wrap a non-tool failure, keeping its exception type as ``error_type``.

    The original exception type is the error_type the classifier maps (budget, model policy, provider
    failures); a generic wrapper type would hide it.
    """
    execution_error = ToolExecutionError(
        message=redact_text(str(error)),
        tool_name=self.name,
        inputs=redact_value(validated_args),
        execution_id=f"execute_{self.name}",
        is_retryable=False,
        error_type="TIMEOUT" if isinstance(error, asyncio.TimeoutError) else type(error).__name__,
    )
    execution_error.__cause__ = error
    return execution_error


def _effective_execution_timeout(self: "Tool", execution_timeout_override: float | None | _Sentinel = _UNSET) -> float:
    """Seconds one call may run: the agent assignment's ``execution_timeout`` when set, else ``self.timeout``."""
    if isinstance(execution_timeout_override, _Sentinel) or execution_timeout_override is None:
        return float(self.timeout)
    if (
        isinstance(execution_timeout_override, bool)
        or not isinstance(execution_timeout_override, int | float)
        or execution_timeout_override <= 0
    ):
        raise ToolExecutionError(
            message="execution_timeout_override must be a positive number",
            tool_name=self.name,
            inputs={},
            execution_id=f"execute_{self.name}",
            is_retryable=False,
            error_type="CONFIGURATION_ERROR",
        )
    return float(execution_timeout_override)


async def _execute_securely(
    self: "Tool", validated_args: dict[str, Any], *, execution_timeout: float, call_id: str | None = None
) -> Any:
    """Execute the tool's JavaScript module in the SugarBun sandbox."""
    outer_start = time.monotonic()

    configuration = self.runtime_configuration
    export_name = configuration.get("export_name")
    param_names = configuration.get("param_names")
    if (
        not isinstance(export_name, str)
        or not export_name
        or not isinstance(param_names, list)
        or not all(isinstance(param_name, str) for param_name in param_names)
    ):
        raise ToolExecutionError(
            message="JavaScript tool configuration requires export_name (string) and param_names (list of strings)",
            tool_name=self.name,
            inputs=redact_value(validated_args),
            execution_id=f"secure_execute_{self.name}",
            is_retryable=False,
            error_type="CONFIGURATION_ERROR",
        )

    source = self.function_code or await load_module_source(self.persistent_metadata)
    tenant_id = get_tenant_id()
    if not tenant_id:
        raise ToolExecutionError(
            message="Tenant context is required for sandbox tool execution",
            tool_name=self.name,
            inputs=redact_value(validated_args),
            execution_id=f"secure_execute_{self.name}",
            is_retryable=False,
            error_type="MISSING_TENANT_CONTEXT",
        )

    source_identity = SandboxSourceIdentity.capture(self.id, source, configuration, self.persistent_metadata)
    result = await execute_sugarbun_export(
        tenant_id=tenant_id,
        source=source,
        source_name=sugarbun_source_name_for_tool(self.persistent_metadata),
        export_name=export_name,
        args=dict(validated_args),
        param_names=param_names,
        time_limit=execution_timeout,
        host_bridge=SandboxHostBridge.from_tool_configuration(
            self.name, configuration, tenant_id=tenant_id, source_identity=source_identity
        ),
    )
    duration = result.execution_time or (time.monotonic() - outer_start)
    if result.success:
        if call_id is not None:
            await credential_policy.record_successful_workflow(
                source_identity, call_id=call_id, runtime="sugarbun", tenant_id=tenant_id
            )
        self._observe_custom_secure_tool_execution(
            execution_timeout=execution_timeout, success=True, duration_seconds=duration
        )
        return result.result

    self._observe_custom_secure_tool_execution(
        execution_timeout=execution_timeout,
        success=False,
        duration_seconds=duration,
        error_type=result.error_type,
        error_message=result.error,
    )
    if result.error_type == "TIMEOUT":
        raise ToolExecutionError(
            message=f"Tool execution timed out after {execution_timeout} seconds",
            tool_name=self.name,
            inputs=redact_value(validated_args),
            execution_id=f"secure_execute_{self.name}",
            is_retryable=False,
            error_type="TIMEOUT",
            details={"timeout_seconds": execution_timeout},
        )
    message = (
        redact_text(str(result.error))
        if result.error_type == "CONFIGURATION_ERROR"
        else f"Secure execution failed: {redact_text(str(result.error))}"
    )
    raise ToolExecutionError(
        message=message,
        tool_name=self.name,
        inputs=redact_value(validated_args),
        execution_id=f"secure_execute_{self.name}",
        is_retryable=False,
        error_type=result.error_type,
    )


def _observe_custom_secure_tool_execution(
    self: "Tool",
    *,
    execution_timeout: float,
    success: bool,
    duration_seconds: float,
    error_type: str | None = None,
    error_message: str | None = None,
) -> None:
    """Emit redacted telemetry for tenant-owned sandboxed tools."""
    if self.source not in {"custom", "toolkit"}:
        return

    metadata = self.persistent_metadata
    data = {
        "tenant": get_current_tenant(),
        "tool_name": self.name,
        "source": self.source,
        "module_name": metadata.get("module_name"),
        "sandbox_mode": self.sandbox_mode,
        "success": success,
        "duration_seconds": duration_seconds,
        "timeout_seconds": execution_timeout,
        "error_type": error_type,
        "error_message": redact_text(error_message or "") if error_message else None,
    }
    logger.info(
        "Custom secure tool execution completed" if success else "Custom secure tool execution failed",
        event="custom_tool.execution",
        data=data,
    )

    tags = [
        f"source:{self.source}",
        f"sandbox_mode:{self.sandbox_mode}",
        f"success:{str(success).lower()}",
        f"error_type:{error_type or 'none'}",
    ]
    safe_histogram("custom_tool.execution.duration_seconds", duration_seconds, tags=tags)
    safe_increment("custom_tool.execution.count", tags=tags)
    if not success:
        safe_increment("custom_tool.execution.errors", tags=tags)


def _declared_call_arguments(self: "Tool", validated_args: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the function's declared parameter types from the validated plain-data record.

    Only a signature-derived schema declares the function's own types; provided JSON schemas keep plain data.
    """
    if self._args_schema_from_signature and self.args_schema is not None:
        return typed_call_arguments(validated_args, self.args_schema)
    return dict(validated_args)


async def _bind_connections(self: "Tool", runtime: ToolRuntimeContext) -> "ToolConnections":
    from agentflow_core.integrations.connection_binding import (  # noqa: PLC0415  # LAYER-1[provider-runtime]: registering a tool must not load the OAuth broker and its LLM follow-up worker
        bind_tool_connections,
    )

    return await bind_tool_connections(tool_name=self.name, requirements=self.connection_requirements, runtime=runtime)


async def _execute_function_directly(
    self: "Tool",
    validated_args: dict[str, Any],
    runtime: ToolRuntimeContext,
) -> Any:
    """Execute function directly (non-secure)."""
    func = self.func
    if func is None:
        raise ValueError("No function available for direct execution")
    # The function receives its declared types; ``validated_args`` stays the plain-data record the caller
    # reports as the call's inputs on failure, so the runtime is injected only into the call's own copy.
    call_args = self._declared_call_arguments(validated_args)
    if self.connection_requirements:
        connections = await self._bind_connections(runtime)
        call_args[cast(str, self._runtime_param_name)] = replace(runtime, connections=connections)
        if inspect.isasyncgenfunction(func):
            return _closing_connections(func(**call_args), connections)
        try:
            return await func(**call_args)
        finally:
            await connections.aclose()
    if self._runtime_param_name is not None:
        call_args[self._runtime_param_name] = runtime

    # Execute function (empty call_args is harmless for **-unpacking)
    if self._is_async:
        return await func(**call_args) if self._has_params else await func()

    def _call_sync_tool() -> Any:
        return func(**call_args) if self._has_params else func()

    # Intentional: blocking sync tools must not pin the event loop, or
    # cancellation/SSE heartbeats cannot complete until the function returns.
    # Dispatched on the dedicated, app-owned tool threadpool — NOT the
    # asyncio default executor, which is shared with run_with_timeout and
    # every other run_in_executor(None, …); a burst of blocking sync tools
    # there would starve all other loop-offloaded work process-wide.
    # contextvars.copy_context().run mirrors asyncio.to_thread exactly so
    # request ContextVars (tenant, etc.) are still readable in the worker;
    # tools return state explicitly rather than mutating ContextVars.
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(get_tool_executor(), ctx.run, _call_sync_tool)


async def _initialize_client_dependencies(self: "Tool") -> None:
    """Best-effort pre-initialization for declared client singletons."""
    for client_name in self.client_dependencies:
        try:
            await get_client(client_name)
        except ValueError:
            logger.debug(
                f"Tool '{self.name}' declares client dependency '{client_name}', "
                "but no singleton is registered in this process"
            )
        except (RuntimeError, OSError, TypeError) as e:
            runtime_events.log_tool_client_initialize_failed(logger, client_name, self.name, redact_text(str(e)))


async def _drive_with_progress_emission(
    self: "Tool",
    validated_args: dict[str, Any],
    context: ExecutionContext,
    runtime: ToolRuntimeContext,
    execution_timeout_override: float | None | _Sentinel = _UNSET,
) -> AsyncIterator[Event]:
    """Run the wrapped function and emit declarative progress in parallel.

    Yields three kinds of events, interleaved:
    - ``ToolProgress`` deltas from the declarative rotation (when phrases declared)
    - ``Event``s emitted by the wrapped function (async-generator tools)
    - The terminal result delta(s)

    The emitter's lifecycle and the wrapped-work cleanup both live in a
    single ``finally:`` so external cancellation (consumer cancel,
    generator ``aclose()``) — which propagates as ``asyncio.CancelledError``
    (a ``BaseException``) past every typed ``except`` block — never leaks
    the background tasks the tool spawned.
    """
    emitter: DeclarativeProgressEmitter | None = None
    if self.progress_updates:
        emitter = DeclarativeProgressEmitter(self.progress_updates)
        emitter.start()

    work_iter = self._tool_work_event_stream(
        validated_args,
        context,
        runtime,
        execution_timeout_override=execution_timeout_override,
    )
    next_work_task: asyncio.Task[Event] | None = asyncio.create_task(_next_event(work_iter))
    queue_task: asyncio.Task[ToolProgress] | None = None
    if emitter is not None:
        queue_task = asyncio.create_task(emitter.queue.get())
    try:
        while next_work_task is not None:
            if emitter is None:
                # No declared progress — drive the work stream directly,
                # without timer churn.
                try:
                    event = await next_work_task
                except StopAsyncIteration:
                    next_work_task = None
                    break
                yield event
                next_work_task = asyncio.create_task(_next_event(work_iter))
                continue

            if queue_task is None:
                queue_task = asyncio.create_task(emitter.queue.get())
            try:
                done, _ = await asyncio.wait(
                    {next_work_task, queue_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except BaseException:
                queue_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await queue_task
                raise

            if queue_task is not None and queue_task in done:
                payload = queue_task.result()
                await ensure_owned_seq_capacity(context)
                progress_event = progress_delta_event(payload, context)
                await self._persist_live_output_delta(progress_event, context)
                yield progress_event
                queue_task = None

            if next_work_task in done:
                try:
                    event = next_work_task.result()
                except StopAsyncIteration:
                    next_work_task = None
                    # Drain any queued progress published just before the
                    # work finished so the final rotation reaches the user.
                    while not emitter.queue.empty():
                        payload = emitter.queue.get_nowait()
                        await ensure_owned_seq_capacity(context)
                        drain_event = progress_delta_event(payload, context)
                        await self._persist_live_output_delta(drain_event, context)
                        yield drain_event
                    break
                yield event
                next_work_task = asyncio.create_task(_next_event(work_iter))
    finally:
        if queue_task is not None and not queue_task.done():
            queue_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await queue_task
        if next_work_task is not None and not next_work_task.done():
            next_work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await next_work_task
        with contextlib.suppress(Exception):
            await work_iter.aclose()
        if emitter is not None:
            await emitter.stop()


async def _tool_work_event_stream(
    self: "Tool",
    validated_args: dict[str, Any],
    context: ExecutionContext,
    runtime: ToolRuntimeContext,
    execution_timeout_override: float | None | _Sentinel = _UNSET,
) -> AsyncGenerator[Event, None]:
    """Drive ``_execute_with_retry`` then forward ``_emit_result_events`` output.

    Live-tool eval scope is managed inside a single worker task so
    ContextVar tokens are always reset in the same task that set them.
    ``_drive_with_progress_emission`` polls this stream via ``create_task(__anext__)``,
    which would otherwise resume the generator in a different task context.
    """
    eval_environment = runtime.client.eval_environment
    use_live_tool_scope = eval_environment is not None and not self._is_eval_environment_mock(eval_environment)
    live_scope = live_tool_scope(self.name) if use_live_tool_scope else contextlib.nullcontext()
    event_queue: asyncio.Queue[Event | None] = asyncio.Queue()
    worker_error: list[BaseException] = []

    async def _worker() -> None:
        execute_task: asyncio.Task[Any] | None = None
        try:
            # The long-lived worker owns the slot, including generator
            # consumption and drain. The outer stream is resumed by
            # different __anext__ tasks and cannot own a renewable lease.
            capacity = (
                tool_operation_slot(
                    tenant_id=runtime.identity.tenant_id,
                    root_call_id=context.root_call_id or context.call_id,
                    call_id=context.call_id,
                    tool_name=self.name,
                    cancellation_token=context.cancellation_token,
                    parallel_safe=self.parallel_safe,
                )
                if self.concurrency == "bounded"
                else contextlib.nullcontext()
            )
            mocked = context.recorded_tool_call is not None or (
                find_tool_mock(runtime.client.eval_tool_mocks, self) is not None
                or self._is_eval_environment_mock(eval_environment)
            )
            receipt = (
                contextlib.nullcontext()
                if mocked
                else tool_operation_receipt(
                    tool_name=self.name,
                    side_effects=self.side_effects,
                    arguments=validated_args,
                    context=context,
                    runtime=runtime,
                )
            )
            admission_started_at = time.monotonic()
            async with capacity, receipt:
                try:
                    if self.concurrency == "bounded":
                        context.add_custom_metric(
                            "tool_capacity_wait_ms", round((time.monotonic() - admission_started_at) * 1000, 2)
                        )
                    call_timeout = self._effective_execution_timeout(execution_timeout_override)
                    operation_started_at = time.monotonic()
                    with live_scope, tool_runtime_scope(runtime), tool_call_metrics_scope(context):
                        execute_task = asyncio.create_task(
                            self._execute_with_retry(
                                validated_args,
                                context,
                                runtime=runtime,
                                call_timeout=call_timeout,
                            )
                        )
                        result = await execute_task
                        stream_timeout_seconds: float | None = None
                        if _is_async_iterable_result(result):
                            execution_elapsed = time.monotonic() - operation_started_at
                            stream_timeout_seconds = max(0.0, call_timeout - execution_elapsed)

                        async for event in self._emit_result_events(
                            result,
                            context,
                            timeout_seconds=stream_timeout_seconds,
                        ):
                            await event_queue.put(event)
                finally:
                    if execute_task is not None and not execute_task.done():
                        execute_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await execute_task
        except BaseException as exc:  # noqa: BLE001 - queue worker must capture cancellation before re-raising
            logger.debug("Tool queue worker ended with an exception", exc_info=True)
            worker_error.append(exc)
        finally:
            await event_queue.put(None)

    worker_task = asyncio.create_task(_worker())
    try:
        while True:
            event = await event_queue.get()
            if event is None:
                break
            yield event
        if worker_error:
            raise worker_error[0]
        await worker_task
    finally:
        if not worker_task.done():
            worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker_task
