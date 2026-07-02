import json
import threading
import time

from swarm import Swarm, ToolExecutionPolicy, ToolScheduler
from swarm.types import ChatCompletionMessageToolCall, Function


def live_weather(location: str):
    time.sleep(0.05)
    return f"live weather for {location}"


def cached_weather(location: str):
    return f"cached weather for {location}"


def flaky_inventory_lookup(sku: str):
    if not hasattr(flaky_inventory_lookup, "attempts"):
        flaky_inventory_lookup.attempts = 0
    flaky_inventory_lookup.attempts += 1
    if flaky_inventory_lookup.attempts == 1:
        raise RuntimeError("inventory service returned 503")
    return f"{sku} is in stock"


def shared_weather_api(request_id: str):
    time.sleep(0.04)
    return f"weather result for {request_id}"


def make_tool_call(tool_name: str, args: dict) -> ChatCompletionMessageToolCall:
    return ChatCompletionMessageToolCall(
        id=f"call_{tool_name}",
        type="function",
        function=Function(name=tool_name, arguments=json.dumps(args)),
    )


def dump_model(model):
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


client = Swarm(client=object())
shared_scheduler = ToolScheduler(
    tool_policies={
        "live_weather": ToolExecutionPolicy(
            priority=10,
            timeout_s=0.01,
            fallback_tool="cached_weather",
        ),
        "flaky_inventory_lookup": ToolExecutionPolicy(
            priority=5,
            max_retries=1,
            backoff_s=0,
        ),
    }
)

response = client.handle_tool_calls(
    tool_calls=[
        make_tool_call("live_weather", {"location": "Paris"}),
        make_tool_call("flaky_inventory_lookup", {"sku": "SKU-123"}),
    ],
    functions=[live_weather, cached_weather, flaky_inventory_lookup],
    context_variables={},
    debug=False,
    scheduler=shared_scheduler,
)

print("Single-run reliability demo")
print("Tool messages:")
for message in response.messages:
    print(message)

print("\nExecution traces:")
for trace in response.tool_traces:
    print(dump_model(trace))

print("\nMetrics snapshot:")
print(dump_model(response.metrics))

print("\nShared-resource competition demo")
resource_scheduler = ToolScheduler()
function_map = {"shared_weather_api": shared_weather_api}
results = []
results_lock = threading.Lock()
first_started = threading.Event()
release_first = threading.Event()


def blocking_weather_api(request_id: str):
    if request_id == "low-holder":
        first_started.set()
        release_first.wait(timeout=1)
    return shared_weather_api(request_id)


function_map = {"shared_weather_api": blocking_weather_api}


def run_competing_call(request_id: str, priority: int):
    outcome = resource_scheduler.execute(
        "shared_weather_api",
        {"request_id": request_id},
        function_map,
        ToolExecutionPolicy(
            priority=priority,
            concurrency_key="weather_api",
            concurrency_limit=1,
        ),
    )
    with results_lock:
        results.append((request_id, priority, outcome.value, dump_model(outcome.trace)))


holder = threading.Thread(target=run_competing_call, args=("low-holder", 1))
holder.start()
first_started.wait(timeout=1)

low_waiter = threading.Thread(target=run_competing_call, args=("low-waiter", 1))
high_waiter = threading.Thread(target=run_competing_call, args=("high-waiter", 10))
low_waiter.start()
time.sleep(0.01)
high_waiter.start()
time.sleep(0.02)
release_first.set()

for thread in [holder, low_waiter, high_waiter]:
    thread.join()

for item in results:
    print(item)

print("\nShared scheduler metrics:")
print(dump_model(resource_scheduler.snapshot_metrics()))
