# Reliable Tool Scheduling

This example shows how to attach reliability policies to Swarm tool calls.
The same agent can prioritize urgent tools, retry transient failures, and fall
back to a cached tool when a live dependency times out.

It also demonstrates the stronger scheduling path: multiple calls share one
`ToolScheduler`, and tools with the same `concurrency_key` compete for a bounded
resource. Higher-priority calls are admitted first when that resource becomes
available.

## Design Boundaries

The scheduler is intentionally non-preemptive. If a low-priority tool call
already holds a resource slot, a later high-priority call waits until a slot is
released. This is a tradeoff rather than an omission: once an external API call
is in flight, preempting it usually wastes the network work already spent and may
leave partial side effects behind. For stateful operations such as inventory or
payment tools, cancellation also raises rollback and idempotency problems. This
is different from CPU scheduling, where saving and restoring a thread context is
usually much cheaper than canceling a partially completed remote operation. The
scheduler therefore improves admission order for queued work, but it does not
interrupt already-running tool calls.

Starvation is mitigated, not magically removed. By default `aging_rate=0`, so a
continuous stream of high-priority calls can starve low-priority work. When a
policy sets `aging_rate`, a queued request's effective priority increases with
wait time: `effective_priority = priority + aging_rate * waited_seconds`. This
lets old low-priority work eventually overtake newer work.

Thread safety is handled at two levels. The scheduler has a short global lock
only for creating or retrieving the limiter for a `concurrency_key`. Each
`PriorityConcurrencyLimiter` owns its own `threading.Condition`, which protects
that resource's active count and waiting queue. This keeps unrelated resources
from blocking each other while keeping each resource's queue consistent.

The implementation uses `threading` rather than `asyncio` because Swarm's
`run()` path and user tools are synchronous. Threading keeps the integration
compatible with existing sync tool functions and avoids forcing applications
into a mixed async/sync execution model. A production async variant could use the
same policies with `asyncio.Condition` and async tool adapters.

## Run

```bash
python examples/reliable_tools/run.py
```

The example uses local mock tool calls so it can be read without calling an LLM.

## Benchmark

```bash
python examples/reliable_tools/benchmark.py
```

The benchmark launches concurrent requests against one shared resource with
`concurrency_limit=2`, repeats the run five times with an equal 27/27/27 split
across priorities, and reports mean/std for average queue wait and latency by
priority. In the included runs, high-priority requests averaged about 245 ms of
queue wait, medium-priority about 698 ms, and low-priority about 1193 ms.

```bash
python examples/reliable_tools/aging_benchmark.py
```

The aging benchmark compares `aging_rate=0` against `aging_rate>0` under a stream
of high-priority requests, showing whether an old low-priority request can move
up in the queue instead of being repeatedly bypassed. In the included run,
`aging_rate=0` let 12 high-priority calls bypass the low-priority waiter and left
it waiting about 649 ms; `aging_rate=250` promoted the low-priority waiter right
after the holder released the resource, reducing its wait to about 281 ms, a
56.6% reduction.
