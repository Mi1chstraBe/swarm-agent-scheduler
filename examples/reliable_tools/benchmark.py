import random
import statistics
import threading
import time
from collections import defaultdict

from swarm import ToolExecutionPolicy, ToolScheduler


REQUESTS_PER_RUN = 81
CONCURRENCY_LIMIT = 2
PRIORITY_COUNTS = {1: 27, 5: 27, 10: 27}
SEED = 42
RUNS = 5


def simulated_external_api(request_id: int):
    time.sleep(0.015 + (request_id % 5) * 0.003)
    return f"ok:{request_id}"


def percentile(values, pct):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((pct / 100) * (len(ordered) - 1))))
    return ordered[index]


def summarize(traces):
    by_priority = defaultdict(list)
    for trace in traces:
        by_priority[trace.priority].append(trace)

    rows = []
    for priority in sorted(by_priority, reverse=True):
        group = by_priority[priority]
        waits = [trace.queue_wait_ms for trace in group]
        latencies = [trace.latency_ms for trace in group]
        rows.append(
            {
                "priority": priority,
                "count": len(group),
                "avg_wait_ms": statistics.mean(waits),
                "p95_wait_ms": percentile(waits, 95),
                "avg_latency_ms": statistics.mean(latencies),
                "p95_latency_ms": percentile(latencies, 95),
            }
        )
    return rows


def run_once(seed: int):
    random.seed(seed)
    scheduler = ToolScheduler()
    function_map = {"simulated_external_api": simulated_external_api}
    start_gate = threading.Event()
    traces = []
    traces_lock = threading.Lock()

    priorities = [priority for priority, count in PRIORITY_COUNTS.items() for _ in range(count)]
    random.shuffle(priorities)

    def worker(request_id: int, priority: int):
        start_gate.wait()
        outcome = scheduler.execute(
            "simulated_external_api",
            {"request_id": request_id},
            function_map,
            ToolExecutionPolicy(
                priority=priority,
                concurrency_key="benchmark_api",
                concurrency_limit=CONCURRENCY_LIMIT,
            ),
        )
        with traces_lock:
            traces.append(outcome.trace)

    threads = []
    for request_id, priority in enumerate(priorities):
        thread = threading.Thread(target=worker, args=(request_id, priority))
        threads.append(thread)
        thread.start()

    started_at = time.perf_counter()
    start_gate.set()
    for thread in threads:
        thread.join()
    elapsed_ms = (time.perf_counter() - started_at) * 1000

    metrics = scheduler.snapshot_metrics()
    return {
        "elapsed_ms": elapsed_ms,
        "rows": summarize(traces),
        "metrics": metrics,
    }


def dump_metrics(metrics):
    return metrics.model_dump() if hasattr(metrics, "model_dump") else metrics.dict()


def mean_std(values):
    if len(values) == 1:
        return values[0], 0.0
    return statistics.mean(values), statistics.stdev(values)


def main():
    runs = [run_once(SEED + index) for index in range(RUNS)]
    per_priority = defaultdict(lambda: defaultdict(list))
    elapsed = [run["elapsed_ms"] for run in runs]

    for run in runs:
        for row in run["rows"]:
            priority = row["priority"]
            for key in ["avg_wait_ms", "p95_wait_ms", "avg_latency_ms", "p95_latency_ms"]:
                per_priority[priority][key].append(row[key])

    avg_elapsed, std_elapsed = mean_std(elapsed)
    print(
        f"runs={RUNS}, requests_per_run={REQUESTS_PER_RUN}, concurrency_limit={CONCURRENCY_LIMIT}"
    )
    print(f"elapsed_ms_mean={avg_elapsed:.3f}, elapsed_ms_std={std_elapsed:.3f}")
    print("priority | avg_wait_ms_mean | avg_wait_ms_std | p95_wait_ms_mean | p95_wait_ms_std | avg_latency_ms_mean | avg_latency_ms_std")
    print("-" * 110)
    for priority in sorted(per_priority, reverse=True):
        stats = per_priority[priority]
        avg_wait_mean, avg_wait_std = mean_std(stats["avg_wait_ms"])
        p95_wait_mean, p95_wait_std = mean_std(stats["p95_wait_ms"])
        avg_latency_mean, avg_latency_std = mean_std(stats["avg_latency_ms"])
        print(
            f"{priority:>8} | "
            f"{avg_wait_mean:>16.3f} | "
            f"{avg_wait_std:>15.3f} | "
            f"{p95_wait_mean:>16.3f} | "
            f"{p95_wait_std:>15.3f} | "
            f"{avg_latency_mean:>19.3f} | "
            f"{avg_latency_std:>18.3f}"
        )

    total_metrics = [dump_metrics(run["metrics"]) for run in runs]
    print("\nper-run metrics:")
    for index, metric in enumerate(total_metrics, start=1):
        print(f"run_{index}: {metric}")


if __name__ == "__main__":
    main()
