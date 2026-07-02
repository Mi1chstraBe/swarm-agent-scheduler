import pytest
from swarm import Swarm, Agent, ToolExecutionPolicy, ToolScheduler
from tests.mock_client import MockOpenAIClient, create_mock_response
from unittest.mock import Mock
import json
import time
import threading

DEFAULT_RESPONSE_CONTENT = "sample response content"


@pytest.fixture
def mock_openai_client():
    m = MockOpenAIClient()
    m.set_response(
        create_mock_response({"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT})
    )
    return m


def test_run_with_simple_message(mock_openai_client: MockOpenAIClient):
    agent = Agent()
    # set up client and run
    client = Swarm(client=mock_openai_client)
    messages = [{"role": "user", "content": "Hello, how are you?"}]
    response = client.run(agent=agent, messages=messages)

    # assert response content
    assert response.messages[-1]["role"] == "assistant"
    assert response.messages[-1]["content"] == DEFAULT_RESPONSE_CONTENT


def test_tool_call(mock_openai_client: MockOpenAIClient):
    expected_location = "San Francisco"

    # set up mock to record function calls
    get_weather_mock = Mock()

    def get_weather(location):
        get_weather_mock(location=location)
        return "It's sunny today."

    agent = Agent(name="Test Agent", functions=[get_weather])
    messages = [
        {"role": "user", "content": "What's the weather like in San Francisco?"}
    ]

    # set mock to return a response that triggers function call
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[
                    {"name": "get_weather", "args": {"location": expected_location}}
                ],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    # set up client and run
    client = Swarm(client=mock_openai_client)
    response = client.run(agent=agent, messages=messages)

    get_weather_mock.assert_called_once_with(location=expected_location)
    assert response.messages[-1]["role"] == "assistant"
    assert response.messages[-1]["content"] == DEFAULT_RESPONSE_CONTENT


def test_execute_tools_false(mock_openai_client: MockOpenAIClient):
    expected_location = "San Francisco"

    # set up mock to record function calls
    get_weather_mock = Mock()

    def get_weather(location):
        get_weather_mock(location=location)
        return "It's sunny today."

    agent = Agent(name="Test Agent", functions=[get_weather])
    messages = [
        {"role": "user", "content": "What's the weather like in San Francisco?"}
    ]

    # set mock to return a response that triggers function call
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[
                    {"name": "get_weather", "args": {"location": expected_location}}
                ],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    # set up client and run
    client = Swarm(client=mock_openai_client)
    response = client.run(agent=agent, messages=messages, execute_tools=False)
    print(response)

    # assert function not called
    get_weather_mock.assert_not_called()

    # assert tool call is present in last response
    tool_calls = response.messages[-1].get("tool_calls")
    assert tool_calls is not None and len(tool_calls) == 1
    tool_call = tool_calls[0]
    assert tool_call["function"]["name"] == "get_weather"
    assert json.loads(tool_call["function"]["arguments"]) == {
        "location": expected_location
    }


def test_handoff(mock_openai_client: MockOpenAIClient):
    def transfer_to_agent2():
        return agent2

    agent1 = Agent(name="Test Agent 1", functions=[transfer_to_agent2])
    agent2 = Agent(name="Test Agent 2")

    # set mock to return a response that triggers the handoff
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[{"name": "transfer_to_agent2"}],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    # set up client and run
    client = Swarm(client=mock_openai_client)
    messages = [{"role": "user", "content": "I want to talk to agent 2"}]
    response = client.run(agent=agent1, messages=messages)

    assert response.agent == agent2
    assert response.messages[-1]["role"] == "assistant"
    assert response.messages[-1]["content"] == DEFAULT_RESPONSE_CONTENT



def test_tool_policies_execute_higher_priority_first(mock_openai_client: MockOpenAIClient):
    call_order = []

    def low_priority_tool():
        call_order.append("low")
        return "low result"

    def high_priority_tool():
        call_order.append("high")
        return "high result"

    agent = Agent(functions=[low_priority_tool, high_priority_tool])
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[
                    {"name": "low_priority_tool"},
                    {"name": "high_priority_tool"},
                ],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    client = Swarm(client=mock_openai_client)
    response = client.run(
        agent=agent,
        messages=[{"role": "user", "content": "Run both tools"}],
        tool_policies={
            "low_priority_tool": ToolExecutionPolicy(priority=1),
            "high_priority_tool": ToolExecutionPolicy(priority=10),
        },
    )

    assert call_order == ["high", "low"]
    assert [trace.tool_name for trace in response.tool_traces] == [
        "high_priority_tool",
        "low_priority_tool",
    ]


def test_tool_policy_retries_failed_tool(mock_openai_client: MockOpenAIClient):
    attempts = {"count": 0}

    def flaky_tool():
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("temporary outage")
        return "recovered"

    agent = Agent(functions=[flaky_tool])
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[{"name": "flaky_tool"}],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    client = Swarm(client=mock_openai_client)
    response = client.run(
        agent=agent,
        messages=[{"role": "user", "content": "Run flaky tool"}],
        tool_policies={
            "flaky_tool": ToolExecutionPolicy(max_retries=1, backoff_s=0),
        },
    )

    assert attempts["count"] == 2
    assert response.tool_traces[0].status == "success"
    assert response.tool_traces[0].attempts == 2
    assert response.messages[1]["content"] == "recovered"


def test_tool_policy_timeout_uses_fallback(mock_openai_client: MockOpenAIClient):
    def slow_tool(location):
        time.sleep(0.05)
        return f"live weather for {location}"

    def cached_weather(location):
        return f"cached weather for {location}"

    agent = Agent(functions=[slow_tool, cached_weather])
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[
                    {"name": "slow_tool", "args": {"location": "Paris"}}
                ],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    client = Swarm(client=mock_openai_client)
    response = client.run(
        agent=agent,
        messages=[{"role": "user", "content": "Get weather"}],
        tool_policies={
            "slow_tool": ToolExecutionPolicy(
                timeout_s=0.01,
                max_retries=0,
                fallback_tool="cached_weather",
            ),
        },
    )

    trace = response.tool_traces[0]
    assert trace.status == "fallback_success"
    assert trace.fallback_used is True
    assert trace.fallback_tool == "cached_weather"
    assert trace.attempts == 2
    assert response.messages[1]["content"] == "cached weather for Paris"


def test_tool_policy_failure_is_reported_as_tool_message(mock_openai_client: MockOpenAIClient):
    def broken_tool():
        raise RuntimeError("permanent outage")

    agent = Agent(functions=[broken_tool])
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[{"name": "broken_tool"}],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    client = Swarm(client=mock_openai_client)
    response = client.run(
        agent=agent,
        messages=[{"role": "user", "content": "Run broken tool"}],
        tool_policies={
            "broken_tool": ToolExecutionPolicy(max_retries=1, backoff_s=0),
        },
    )

    trace = response.tool_traces[0]
    assert trace.status == "failed"
    assert trace.attempts == 2
    assert trace.error == "permanent outage"
    assert response.messages[1]["content"] == "Error: permanent outage"


def test_tool_call_default_behavior_still_runs_in_model_order(mock_openai_client: MockOpenAIClient):
    call_order = []

    def first_tool():
        call_order.append("first")
        return "first result"

    def second_tool():
        call_order.append("second")
        return "second result"

    agent = Agent(functions=[first_tool, second_tool])
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[
                    {"name": "first_tool"},
                    {"name": "second_tool"},
                ],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    client = Swarm(client=mock_openai_client)
    response = client.run(
        agent=agent,
        messages=[{"role": "user", "content": "Run both tools"}],
    )

    assert call_order == ["first", "second"]
    assert [trace.tool_name for trace in response.tool_traces] == [
        "first_tool",
        "second_tool",
    ]



def test_shared_scheduler_prioritizes_waiting_tools_for_same_concurrency_key():
    events = []
    first_started = threading.Event()
    release_first = threading.Event()
    events_lock = threading.Lock()

    def limited_tool(name):
        with events_lock:
            events.append(f"start:{name}")
        if name == "first_low":
            first_started.set()
            release_first.wait(timeout=1)
        time.sleep(0.01)
        with events_lock:
            events.append(f"end:{name}")
        return f"done:{name}"

    scheduler = ToolScheduler()
    function_map = {"limited_tool": limited_tool}

    def call_tool(name, priority):
        return scheduler.execute(
            "limited_tool",
            {"name": name},
            function_map,
            ToolExecutionPolicy(
                priority=priority,
                concurrency_key="shared_api",
                concurrency_limit=1,
            ),
        ).trace

    first_thread = threading.Thread(target=call_tool, args=("first_low", 1))
    first_thread.start()
    assert first_started.wait(timeout=1)

    traces = {}

    def store_trace(key, name, priority):
        traces[key] = call_tool(name, priority)

    second_low = threading.Thread(target=store_trace, args=("second_low", "second_low", 1))
    high = threading.Thread(target=store_trace, args=("high", "high", 10))
    second_low.start()
    time.sleep(0.01)
    high.start()
    time.sleep(0.02)
    release_first.set()

    first_thread.join(timeout=1)
    second_low.join(timeout=1)
    high.join(timeout=1)

    assert events.index("start:high") < events.index("start:second_low")
    assert traces["high"].queue_wait_ms > 0
    assert traces["second_low"].queue_wait_ms > 0

    metrics = scheduler.snapshot_metrics()
    assert metrics.total_calls == 3
    assert metrics.success_count == 3
    assert metrics.queued_count >= 2
    assert metrics.max_queue_wait_ms >= traces["high"].queue_wait_ms

def test_response_includes_metrics_for_local_scheduler(mock_openai_client: MockOpenAIClient):
    def useful_tool():
        return "ok"

    agent = Agent(functions=[useful_tool])
    mock_openai_client.set_sequential_responses(
        [
            create_mock_response(
                message={"role": "assistant", "content": ""},
                function_calls=[{"name": "useful_tool"}],
            ),
            create_mock_response(
                {"role": "assistant", "content": DEFAULT_RESPONSE_CONTENT}
            ),
        ]
    )

    client = Swarm(client=mock_openai_client)
    response = client.run(
        agent=agent,
        messages=[{"role": "user", "content": "Run useful tool"}],
        tool_policies={"useful_tool": ToolExecutionPolicy(priority=3)},
    )

    assert response.metrics is not None
    assert response.metrics.total_calls == 1
    assert response.metrics.success_count == 1
    assert response.metrics.total_attempts == 1



def test_scheduler_aging_can_promote_long_waiting_low_priority_tasks():
    events = []
    first_started = threading.Event()
    release_first = threading.Event()
    events_lock = threading.Lock()

    def limited_tool(name):
        with events_lock:
            events.append(f"start:{name}")
        if name == "holder":
            first_started.set()
            release_first.wait(timeout=1)
        time.sleep(0.005)
        with events_lock:
            events.append(f"end:{name}")
        return f"done:{name}"

    scheduler = ToolScheduler()
    function_map = {"limited_tool": limited_tool}

    def call_tool(name, priority, aging_rate=0.0):
        return scheduler.execute(
            "limited_tool",
            {"name": name},
            function_map,
            ToolExecutionPolicy(
                priority=priority,
                concurrency_key="aging_api",
                concurrency_limit=1,
                aging_rate=aging_rate,
            ),
        ).trace

    holder = threading.Thread(target=call_tool, args=("holder", 1, 0.0))
    holder.start()
    assert first_started.wait(timeout=1)

    traces = {}

    def store_trace(key, name, priority, aging_rate):
        traces[key] = call_tool(name, priority, aging_rate)

    low = threading.Thread(target=store_trace, args=("low", "aged_low", 1, 500.0))
    low.start()
    time.sleep(0.05)
    high = threading.Thread(target=store_trace, args=("high", "new_high", 10, 0.0))
    high.start()
    time.sleep(0.01)
    release_first.set()

    for thread in [holder, low, high]:
        thread.join(timeout=1)

    assert events.index("start:aged_low") < events.index("start:new_high")
    assert traces["low"].effective_priority > traces["high"].effective_priority
