import queue
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Tuple

from .types import (
    ChatCompletionMessageToolCall,
    ToolExecutionMetrics,
    ToolExecutionPolicy,
    ToolExecutionTrace,
)
from .util import debug_print


class ToolExecutionTimeout(TimeoutError):
    pass


class ToolExecutionFailed(Exception):
    def __init__(self, trace: ToolExecutionTrace):
        self.trace = trace
        super().__init__(trace.error or f"Tool {trace.tool_name} failed.")


@dataclass
class ToolExecutionOutcome:
    value: object
    trace: ToolExecutionTrace


@dataclass
class WaitingTicket:
    priority: int
    sequence: int
    arrived_at: float
    aging_rate: float = 0.0

    def effective_priority(self, now: float) -> float:
        waited_s = max(0.0, now - self.arrived_at)
        return self.priority + self.aging_rate * waited_s


class PriorityConcurrencyLimiter:
    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self.sequence = 0
        self.condition = threading.Condition()
        self.waiting: list[WaitingTicket] = []

    def acquire(self, priority: int, aging_rate: float = 0.0) -> tuple[float, bool, float]:
        started_waiting_at = time.perf_counter()
        queued = False
        with self.condition:
            self.sequence += 1
            ticket = WaitingTicket(
                priority=priority,
                sequence=self.sequence,
                arrived_at=started_waiting_at,
                aging_rate=aging_rate,
            )
            self.waiting.append(ticket)

            while True:
                now = time.perf_counter()
                self.waiting.sort(
                    key=lambda item: (-item.effective_priority(now), item.sequence)
                )
                is_next = self.waiting and self.waiting[0] is ticket
                has_capacity = self.active < self.limit
                if is_next and has_capacity:
                    self.waiting.pop(0)
                    self.active += 1
                    queue_wait_ms = round((now - started_waiting_at) * 1000, 3)
                    return queue_wait_ms, queued, round(ticket.effective_priority(now), 3)
                queued = True
                self.condition.wait()

    def release(self) -> None:
        with self.condition:
            self.active -= 1
            self.condition.notify_all()


class MetricsCollector:
    def __init__(self):
        self._lock = threading.Lock()
        self._total_latency_ms = 0.0
        self._max_queue_wait_ms = 0.0
        self._metrics = ToolExecutionMetrics()

    def record(self, trace: ToolExecutionTrace) -> None:
        with self._lock:
            self._metrics.total_calls += 1
            self._metrics.total_attempts += trace.attempts
            self._total_latency_ms += trace.latency_ms
            self._max_queue_wait_ms = max(self._max_queue_wait_ms, trace.queue_wait_ms)

            if trace.status in {"success", "fallback_success"}:
                self._metrics.success_count += 1
            if trace.status == "timeout" or trace.root_status == "timeout":
                self._metrics.timeout_count += 1
            if trace.status in {"failed", "fallback_failed"} and trace.root_status != "timeout":
                self._metrics.failure_count += 1
            if trace.status == "not_found":
                self._metrics.not_found_count += 1
            if trace.fallback_used:
                self._metrics.fallback_count += 1
            self._metrics.retry_count += trace.retry_count
            if trace.queued:
                self._metrics.queued_count += 1

            if self._metrics.total_calls:
                self._metrics.avg_latency_ms = round(
                    self._total_latency_ms / self._metrics.total_calls, 3
                )
            self._metrics.max_queue_wait_ms = self._max_queue_wait_ms

    def snapshot(self) -> ToolExecutionMetrics:
        with self._lock:
            return self._metrics.model_copy(deep=True) if hasattr(self._metrics, "model_copy") else self._metrics.copy(deep=True)

    def reset(self) -> None:
        with self._lock:
            self._total_latency_ms = 0.0
            self._max_queue_wait_ms = 0.0
            self._metrics = ToolExecutionMetrics()


class ToolScheduler:
    def __init__(
        self,
        tool_policies: Dict[str, ToolExecutionPolicy] | None = None,
        debug: bool = False,
    ):
        self.tool_policies = tool_policies or {}
        self.debug = debug
        self.metrics = MetricsCollector()
        self._limiters: Dict[str, PriorityConcurrencyLimiter] = {}
        self._limiters_lock = threading.Lock()

    def order_tool_calls(
        self, tool_calls: List[ChatCompletionMessageToolCall]
    ) -> List[ChatCompletionMessageToolCall]:
        ordered_calls = list(enumerate(tool_calls))
        ordered_calls.sort(
            key=lambda item: (
                -self.get_policy(item[1].function.name).priority,
                item[0],
            )
        )
        return [tool_call for _, tool_call in ordered_calls]

    def get_policy(self, tool_name: str) -> ToolExecutionPolicy:
        return self.tool_policies.get(tool_name, ToolExecutionPolicy())

    def is_managed(self, tool_name: str) -> bool:
        return tool_name in self.tool_policies

    def execute(
        self,
        tool_name: str,
        args: dict,
        function_map: dict,
        policy_override: ToolExecutionPolicy | None = None,
    ) -> ToolExecutionOutcome:
        policy = policy_override or self.get_policy(tool_name)

        if policy_override is None and not self.is_managed(tool_name):
            started_at = time.perf_counter()
            value = function_map[tool_name](**args)
            trace = ToolExecutionTrace(
                tool_name=tool_name,
                priority=policy.priority,
                attempts=1,
                status="success",
                latency_ms=self._elapsed_ms(started_at),
            )
            self.metrics.record(trace)
            return ToolExecutionOutcome(value=value, trace=trace)

        outcome = self._execute_with_policy(tool_name, args, function_map, policy)
        self.metrics.record(outcome.trace)
        return outcome

    def record_trace(self, trace: ToolExecutionTrace) -> None:
        self.metrics.record(trace)

    def snapshot_metrics(self) -> ToolExecutionMetrics:
        return self.metrics.snapshot()

    def reset_metrics(self) -> None:
        self.metrics.reset()

    def _execute_with_policy(
        self,
        tool_name: str,
        args: dict,
        function_map: dict,
        policy: ToolExecutionPolicy,
    ) -> ToolExecutionOutcome:
        limiter = self._get_limiter(policy)
        queue_wait_ms = 0.0
        queued = False
        effective_priority = float(policy.priority)
        if limiter:
            queue_wait_ms, queued, effective_priority = limiter.acquire(
                policy.priority,
                policy.aging_rate,
            )

        try:
            return self._execute_after_acquire(
                tool_name=tool_name,
                args=args,
                function_map=function_map,
                policy=policy,
                queue_wait_ms=queue_wait_ms,
                queued=queued,
                effective_priority=effective_priority,
            )
        finally:
            if limiter:
                limiter.release()

    def _execute_after_acquire(
        self,
        tool_name: str,
        args: dict,
        function_map: dict,
        policy: ToolExecutionPolicy,
        queue_wait_ms: float,
        queued: bool,
        effective_priority: float,
    ) -> ToolExecutionOutcome:
        started_at = time.perf_counter()
        attempts = 0
        last_status = "failed"
        last_error = None

        for attempt_index in range(policy.max_retries + 1):
            attempts += 1
            try:
                value = self._call_with_timeout(
                    function_map[tool_name],
                    args,
                    policy.timeout_s,
                    tool_name,
                )
                return ToolExecutionOutcome(
                    value=value,
                    trace=ToolExecutionTrace(
                        tool_name=tool_name,
                        priority=policy.priority,
                        attempts=attempts,
                        status="success",
                        retry_count=max(0, attempts - 1),
                        latency_ms=self._elapsed_ms(started_at),
                        concurrency_key=policy.concurrency_key,
                        queue_wait_ms=queue_wait_ms,
                        queued=queued,
                        effective_priority=effective_priority,
                    ),
                )
            except ToolExecutionTimeout as exc:
                last_status = "timeout"
                last_error = str(exc)
            except Exception as exc:
                last_status = "failed"
                last_error = str(exc)

            debug_print(
                self.debug,
                f"Tool {tool_name} attempt {attempt_index + 1} failed:",
                last_error,
            )
            if attempt_index < policy.max_retries:
                time.sleep(policy.backoff_s * (2**attempt_index))

        if policy.fallback_tool:
            return self._execute_fallback(
                tool_name=tool_name,
                fallback_tool=policy.fallback_tool,
                args=args,
                function_map=function_map,
                policy=policy,
                attempts=attempts,
                started_at=started_at,
                previous_error=last_error,
                queue_wait_ms=queue_wait_ms,
                queued=queued,
                effective_priority=effective_priority,
            )

        trace = ToolExecutionTrace(
            tool_name=tool_name,
            priority=policy.priority,
            attempts=attempts,
            status=last_status,
            root_status=last_status,
            retry_count=max(0, attempts - 1),
            latency_ms=self._elapsed_ms(started_at),
            concurrency_key=policy.concurrency_key,
            queue_wait_ms=queue_wait_ms,
            error=last_error,
        )
        raise ToolExecutionFailed(trace)

    def _execute_fallback(
        self,
        tool_name: str,
        fallback_tool: str,
        args: dict,
        function_map: dict,
        policy: ToolExecutionPolicy,
        attempts: int,
        started_at: float,
        previous_error: str | None,
        queue_wait_ms: float,
        queued: bool,
        effective_priority: float,
    ) -> ToolExecutionOutcome:
        if fallback_tool not in function_map:
            trace = ToolExecutionTrace(
                tool_name=tool_name,
                priority=policy.priority,
                attempts=attempts,
                status="fallback_failed",
                root_status="failed",
                retry_count=max(0, attempts - 1),
                latency_ms=self._elapsed_ms(started_at),
                concurrency_key=policy.concurrency_key,
                queue_wait_ms=queue_wait_ms,
                queued=queued,
                effective_priority=effective_priority,
                fallback_used=True,
                fallback_tool=fallback_tool,
                error=f"Fallback tool {fallback_tool} not found. Previous error: {previous_error}",
            )
            raise ToolExecutionFailed(trace)

        attempts += 1
        try:
            value = self._call_with_timeout(
                function_map[fallback_tool],
                args,
                policy.timeout_s,
                fallback_tool,
            )
            return ToolExecutionOutcome(
                value=value,
                trace=ToolExecutionTrace(
                    tool_name=tool_name,
                    priority=policy.priority,
                    attempts=attempts,
                    status="fallback_success",
                    root_status="timeout" if previous_error and "timed out" in previous_error else "failed",
                    retry_count=max(0, attempts - 2),
                    latency_ms=self._elapsed_ms(started_at),
                    concurrency_key=policy.concurrency_key,
                    queue_wait_ms=queue_wait_ms,
                    queued=queued,
                    effective_priority=effective_priority,
                    fallback_used=True,
                    fallback_tool=fallback_tool,
                    error=previous_error,
                ),
            )
        except Exception as exc:
            trace = ToolExecutionTrace(
                tool_name=tool_name,
                priority=policy.priority,
                attempts=attempts,
                status="fallback_failed",
                root_status="failed",
                retry_count=max(0, attempts - 2),
                latency_ms=self._elapsed_ms(started_at),
                concurrency_key=policy.concurrency_key,
                queue_wait_ms=queue_wait_ms,
                queued=queued,
                effective_priority=effective_priority,
                fallback_used=True,
                fallback_tool=fallback_tool,
                error=str(exc),
            )
            raise ToolExecutionFailed(trace)

    def _get_limiter(self, policy: ToolExecutionPolicy):
        if not policy.concurrency_key or not policy.concurrency_limit:
            return None

        with self._limiters_lock:
            limiter = self._limiters.get(policy.concurrency_key)
            if limiter is None:
                limiter = PriorityConcurrencyLimiter(policy.concurrency_limit)
                self._limiters[policy.concurrency_key] = limiter
            return limiter

    def _call_with_timeout(
        self,
        func,
        args: dict,
        timeout_s: float | None,
        tool_name: str,
    ):
        if timeout_s is None:
            return func(**args)

        result_queue: queue.Queue[Tuple[bool, object]] = queue.Queue(maxsize=1)

        def run_call():
            try:
                result_queue.put((True, func(**args)))
            except Exception as exc:
                result_queue.put((False, exc))

        thread = threading.Thread(target=run_call, daemon=True)
        thread.start()

        try:
            success, payload = result_queue.get(timeout=timeout_s)
        except queue.Empty as exc:
            raise ToolExecutionTimeout(
                f"Tool {tool_name} timed out after {timeout_s} seconds."
            ) from exc

        if success:
            return payload
        raise payload

    def _elapsed_ms(self, started_at: float) -> float:
        return round((time.perf_counter() - started_at) * 1000, 3)


