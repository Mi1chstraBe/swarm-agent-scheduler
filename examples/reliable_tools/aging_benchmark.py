import threading
import time

from swarm import ToolExecutionPolicy, ToolScheduler


HIGH_PRIORITY_REQUESTS = 12
HIGH_PRIORITY_INTERVAL_S = 0.006
RESOURCE_TIME_S = 0.025


def simulated_api(request_id: str):
    time.sleep(RESOURCE_TIME_S)
    return f"ok:{request_id}"


def run_case(aging_rate: float):
    scheduler = ToolScheduler()
    function_map = {"simulated_api": simulated_api}
    holder_started = threading.Event()
    release_holder = threading.Event()
    completion_order = []
    traces = {}
    lock = threading.Lock()

    def blocking_api(request_id: str):
        if request_id == "holder":
            holder_started.set()
            release_holder.wait(timeout=2)
        return simulated_api(request_id)

    function_map["simulated_api"] = blocking_api

    def call(request_id: str, priority: int, aging: float = 0.0):
        outcome = scheduler.execute(
            "simulated_api",
            {"request_id": request_id},
            function_map,
            ToolExecutionPolicy(
                priority=priority,
                concurrency_key="aging_demo_api",
                concurrency_limit=1,
                aging_rate=aging,
            ),
        )
        with lock:
            completion_order.append(request_id)
            traces[request_id] = outcome.trace

    holder = threading.Thread(target=call, args=("holder", 1, 0.0))
    holder.start()
    holder_started.wait(timeout=2)

    low = threading.Thread(target=call, args=("low-waiter", 1, aging_rate))
    low.start()
    time.sleep(0.05)

    high_threads = []
    for index in range(HIGH_PRIORITY_REQUESTS):
        thread = threading.Thread(target=call, args=(f"high-{index}", 10, 0.0))
        high_threads.append(thread)
        thread.start()
        time.sleep(HIGH_PRIORITY_INTERVAL_S)

    release_holder.set()
    holder.join()
    low.join()
    for thread in high_threads:
        thread.join()

    low_rank = completion_order.index("low-waiter")
    high_before_low = sum(
        1 for item in completion_order[:low_rank] if item.startswith("high-")
    )
    low_trace = traces["low-waiter"]
    return {
        "aging_rate": aging_rate,
        "low_rank": low_rank,
        "high_before_low": high_before_low,
        "low_queue_wait_ms": low_trace.queue_wait_ms,
        "low_effective_priority": low_trace.effective_priority,
        "completion_order": completion_order,
        "metrics": scheduler.snapshot_metrics(),
    }


def dump_metrics(metrics):
    return metrics.model_dump() if hasattr(metrics, "model_dump") else metrics.dict()


def main():
    no_aging = run_case(aging_rate=0.0)
    with_aging = run_case(aging_rate=250.0)

    print("starvation-focused aging benchmark")
    for result in [no_aging, with_aging]:
        print(f"aging_rate={result['aging_rate']}")
        print(f"low_rank={result['low_rank']}")
        print(f"high_before_low={result['high_before_low']}")
        print(f"low_queue_wait_ms={result['low_queue_wait_ms']:.3f}")
        print(f"low_effective_priority={result['low_effective_priority']:.3f}")
        print(f"completion_order={result['completion_order']}")
        print(f"metrics={dump_metrics(result['metrics'])}")
        print()

    improvement = (
        no_aging["low_queue_wait_ms"] - with_aging["low_queue_wait_ms"]
    ) / no_aging["low_queue_wait_ms"] * 100
    print(f"low_priority_wait_reduction={improvement:.1f}%")


if __name__ == "__main__":
    main()
