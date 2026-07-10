# AgentScheduler-Swarm

基于 OpenAI Swarm 扩展的 Agent 工具调用可靠性调度框架，用于解决多 agent / 多请求场景下共享外部 API 时缺少统一调度、容错恢复和可观测性的问题。

## 项目背景

LLM Agent 在真实业务中经常需要调用搜索、数据库、支付、库存、航班查询等外部工具。原始 Swarm 更适合教学和轻量编排，工具调用执行层缺少优先级、并发保护、超时、重试、fallback 和可观测指标。本项目将工具调用抽象为可调度任务，用调度层补齐多 agent / 多请求共享外部 API 时的可靠性控制。

## 解决的问题

原始 Swarm 的工具调用执行模型偏顺序化，适合教学和轻量编排，但在多个 agent 或多个请求共享同一外部资源时，缺少生产系统里常见的可靠性控制：

- 优先级控制：高优先级任务无法优先获得执行机会
- 并发限制：多个 agent 同时调用同一外部 API 时缺少资源保护
- 超时截断：外部 API 卡住时无法及时失败
- 失败恢复：工具失败后缺少统一 retry / fallback 路径
- 可观测性：缺少 tool-level trace 和 metrics，难以量化成功率、重试次数、fallback 效果和排队等待时间

## 新增能力

- `ToolScheduler`：将工具调用抽象为可调度任务，并统一处理执行、排队、重试、降级和指标采集
- `ToolExecutionPolicy`：支持 per-tool 配置 `priority`、`timeout_s`、`max_retries`、`backoff_s`、`fallback_tool`、`concurrency_key`、`concurrency_limit` 和 `aging_rate`
- `aging_rate`：缓解低优先级任务在持续高优先级流量下的 starvation，使等待时间越长的任务 effective priority 越高
- `ToolExecutionTrace` / `ToolExecutionMetrics`：统计成功数、失败数、超时数、重试次数、fallback 次数、平均延迟、平均排队等待时间和最大排队等待时间
- opt-in 集成：不传 `tool_policies` 时保留原始 Swarm 行为，已有代码可以无感运行

## 使用方式

原始 Swarm 用法完全不受影响：

```python
from swarm import Swarm, Agent

client = Swarm()
response = client.run(agent=agent, messages=messages)
```

开启调度策略后，可以为不同工具配置优先级、超时、重试、fallback 和共享资源并发限制：

```python
from swarm import Swarm, Agent, ToolExecutionPolicy

client = Swarm()

response = client.run(
    agent=agent,
    messages=messages,
    tool_policies={
        "search_flights": ToolExecutionPolicy(
            priority=10,
            timeout_s=2.0,
            max_retries=2,
            backoff_s=0.1,
            fallback_tool="search_flights_cache",
            concurrency_key="flight_api",
            concurrency_limit=2,
            aging_rate=0.0,
        )
    },
)

print(response.tool_traces)
print(response.metrics)
```

也可以显式复用同一个 `ToolScheduler`，让多次调用或多个线程竞争同一组资源限制：

```python
from swarm import ToolScheduler, ToolExecutionPolicy

scheduler = ToolScheduler(
    tool_policies={
        "shared_weather_api": ToolExecutionPolicy(
            priority=5,
            concurrency_key="weather_api",
            concurrency_limit=2,
            timeout_s=1.0,
        )
    }
)

response = client.run(
    agent=agent,
    messages=messages,
    scheduler=scheduler,
)
```

## 失败恢复机制

工具调用失败时，调度器会把异常、超时、重试和 fallback 都记录到 trace 中，而不是让单个工具异常直接中断整轮任务。

- timeout：超过 `timeout_s` 后标记为 `timeout`，避免外部 API 长时间卡住 agent 响应链路
- retry：对瞬时失败按 `max_retries` 重试，可配置 `backoff_s` 控制重试间隔
- fallback：主工具失败或超时后，可通过 `fallback_tool` 切换到缓存工具、降级工具或备用 API
- trace：每次调用记录 `status`、`root_status`、`retry_count`、`fallback_used`、`latency_ms`、`queue_wait_ms` 和错误信息
- metrics：聚合成功率、失败率、超时次数、fallback 次数和等待时间，便于后续接入评测或监控

这个机制的目标不是掩盖失败，而是把失败变成可恢复、可观测、可量化的工程事件。

## 设计决策

### 非抢占式调度

外部 API 调用一旦发出，通常无法安全中断。取消一个进行中的网络请求可能已经浪费了网络开销，更麻烦的是可能产生部分副作用，例如库存扣减、订单提交、支付请求等状态变更。因此，已占用资源槽的低优先级任务不会被高优先级任务强行抢占。

高优先级任务的作用点是排队阶段：当资源槽释放后，等待队列中的高优先级任务会优先获得执行机会。这是有意的工程权衡，而不是未完成的功能。

### Starvation 与 aging

如果高优先级任务持续涌入，低优先级任务可能长期排不上。为缓解 starvation，`ToolExecutionPolicy` 支持 `aging_rate`：

```text
effective_priority = priority + aging_rate * waited_seconds
```

等待越久的任务 effective priority 越高，最终可以超过新来的高优先级任务并获得执行机会。

### 线程安全

- `_limiters_lock`：短粒度全局锁，仅保护 `concurrency_key -> limiter` 的创建和查找
- 每个 limiter 内部使用独立 `threading.Condition`，保护 active 计数和 waiting 队列
- 不同 `concurrency_key` 之间不共用锁，无关外部资源互不阻塞
- 工具函数在锁外执行，避免长时间持锁拖慢其他请求

### 为什么使用 threading 而不是 asyncio

Swarm 的 `run()` 路径和用户工具函数都是同步模型。这里选择 `threading` 是为了保持与宿主框架执行模型一致，避免引入混合 async/sync 并发模型，让已有同步工具函数无需改造即可接入调度层。

### 向后兼容

调度能力以 opt-in 方式接入：

- 不传 `tool_policies` / `scheduler` 时，行为与原始 Swarm 保持一致
- 只给部分工具配置 policy 时，未配置工具使用默认策略
- 原始 `client.run()`、agent handoff、context variables、streaming 等能力继续保留

## Benchmark 结果

### 优先级调度效果

5 次重复实验，每次 81 个请求，`concurrency_limit=2`，高/中/低优先级 27/27/27 均衡分布。

| Priority | avg_wait_ms | std_ms |
|----------|-------------|--------|
| 10       | 224         | 5.7    |
| 5        | 679         | 36.9   |
| 1        | 1114        | 69.6   |

高优先级任务平均等待时间比低优先级低约 80%。这说明优先级不是只在同一次 LLM 响应内排序 tool calls，而是在共享 `concurrency_key` 的资源竞争场景中真正影响排队顺序。

### Aging 效果

持续高优先级流量压制场景下，对比 `aging_rate=0` 和 `aging_rate=250`：

| aging_rate | high_before_low | low_wait_ms |
|------------|-----------------|-------------|
| 0          | 12              | 653         |
| 250        | 0               | 280         |

开启 aging 后，低优先级任务等待时间降低 57.1%，并且不再被持续高优先级流量完全压住。

## 运行与测试

运行可靠工具调用示例：

```bash
python examples/reliable_tools/run.py
```

运行优先级调度 benchmark：

```bash
python examples/reliable_tools/benchmark.py
```

运行 aging benchmark：

```bash
python examples/reliable_tools/aging_benchmark.py
```

运行测试：

```bash
pytest tests/ -q
# 14 passed
```

## 与 OpenAI Agents SDK 的关系

> [!IMPORTANT]
> Swarm is now replaced by the [OpenAI Agents SDK](https://github.com/openai/openai-agents-python), which is a production-ready evolution of Swarm. The Agents SDK features key improvements and will be actively maintained by the OpenAI team.
>
> We recommend migrating to the Agents SDK for all production use cases.

OpenAI 已将 Swarm 标注为实验性/教育性框架，并推荐生产场景迁移至 Agents SDK。本项目仍选择 Swarm，是因为它代码量小、执行链路清晰，适合在工具调用执行层上验证调度、容错和可观测性设计。

因此，本项目目标不是宣称 Swarm 适合生产部署，而是用一个轻量、可读的 agent 框架展示：如何把分布式系统里的优先级调度、并发限制、超时、重试、降级和 metrics 思路迁移到 agent tool-calling 场景。

## Original Swarm Documentation

以下内容为原始 OpenAI Swarm 文档，保留用于理解 Swarm 的基础 agent / handoff / function calling 设计。

## Install

Requires Python 3.10+

```shell
pip install git+ssh://git@github.com/openai/swarm.git
```

or

```shell
pip install git+https://github.com/openai/swarm.git
```

## Usage

```python
from swarm import Swarm, Agent

client = Swarm()

def transfer_to_agent_b():
    return agent_b


agent_a = Agent(
    name="Agent A",
    instructions="You are a helpful agent.",
    functions=[transfer_to_agent_b],
)

agent_b = Agent(
    name="Agent B",
    instructions="Only speak in Haikus.",
)

response = client.run(
    agent=agent_a,
    messages=[{"role": "user", "content": "I want to talk to agent B."}],
)

print(response.messages[-1]["content"])
```

```
Hope glimmers brightly,
New paths converge gracefully,
What can I assist?
```

## Table of Contents

- [Overview](#overview)
- [Examples](#examples)
- [Documentation](#documentation)
  - [Running Swarm](#running-swarm)
  - [Agents](#agents)
  - [Functions](#functions)
  - [Streaming](#streaming)
- [Evaluations](#evaluations)
- [Utils](#utils)

# Overview

Swarm focuses on making agent **coordination** and **execution** lightweight, highly controllable, and easily testable.

It accomplishes this through two primitive abstractions: `Agent`s and **handoffs**. An `Agent` encompasses `instructions` and `tools`, and can at any point choose to hand off a conversation to another `Agent`.

These primitives are powerful enough to express rich dynamics between tools and networks of agents, allowing you to build scalable, real-world solutions while avoiding a steep learning curve.

> [!NOTE]
> Swarm Agents are not related to Assistants in the Assistants API. They are named similarly for convenience, but are otherwise completely unrelated. Swarm is entirely powered by the Chat Completions API and is hence stateless between calls.

## Why Swarm

Swarm explores patterns that are lightweight, scalable, and highly customizable by design. Approaches similar to Swarm are best suited for situations dealing with a large number of independent capabilities and instructions that are difficult to encode into a single prompt.

The Assistants API is a great option for developers looking for fully-hosted threads and built in memory management and retrieval. However, Swarm is an educational resource for developers curious to learn about multi-agent orchestration. Swarm runs (almost) entirely on the client and, much like the Chat Completions API, does not store state between calls.

# Examples

Check out `/examples` for inspiration! Learn more about each one in its README.

- [`basic`](examples/basic): Simple examples of fundamentals like setup, function calling, handoffs, and context variables
- [`triage_agent`](examples/triage_agent): Simple example of setting up a basic triage step to hand off to the right agent
- [`weather_agent`](examples/weather_agent): Simple example of function calling
- [`airline`](examples/airline): A multi-agent setup for handling different customer service requests in an airline context.
- [`support_bot`](examples/support_bot): A customer service bot which includes a user interface agent and a help center agent with several tools
- [`personal_shopper`](examples/personal_shopper): A personal shopping agent that can help with making sales and refunding orders

# Documentation

![Swarm Diagram](assets/swarm_diagram.png)

## Running Swarm

Start by instantiating a Swarm client (which internally just instantiates an `OpenAI` client).

```python
from swarm import Swarm

client = Swarm()
```

### `client.run()`

Swarm's `run()` function is analogous to the `chat.completions.create()` function in the Chat Completions API – it takes `messages` and returns `messages` and saves no state between calls. Importantly, however, it also handles Agent function execution, hand-offs, context variable references, and can take multiple turns before returning to the user.

At its core, Swarm's `client.run()` implements the following loop:

1. Get a completion from the current Agent
2. Execute tool calls and append results
3. Switch Agent if necessary
4. Update context variables, if necessary
5. If no new function calls, return

#### Arguments

| Argument              | Type    | Description                                                                                                                                            | Default        |
| --------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------- |
| **agent**             | `Agent` | The (initial) agent to be called.                                                                                                                      | (required)     |
| **messages**          | `List`  | A list of message objects, identical to [Chat Completions `messages`](https://platform.openai.com/docs/api-reference/chat/create#chat-create-messages) | (required)     |
| **context_variables** | `dict`  | A dictionary of additional context variables, available to functions and Agent instructions                                                            | `{}`           |
| **max_turns**         | `int`   | The maximum number of conversational turns allowed                                                                                                     | `float("inf")` |
| **model_override**    | `str`   | An optional string to override the model being used by an Agent                                                                                        | `None`         |
| **execute_tools**     | `bool`  | If `False`, interrupt execution and immediately returns `tool_calls` message when an Agent tries to call a function                                    | `True`         |
| **stream**            | `bool`  | If `True`, enables streaming responses                                                                                                                 | `False`        |
| **debug**             | `bool`  | If `True`, enables debug logging                                                                                                                       | `False`        |

Once `client.run()` is finished (after potentially multiple calls to agents and tools) it will return a `Response` containing all the relevant updated state. Specifically, the new `messages`, the last `Agent` to be called, and the most up-to-date `context_variables`. You can pass these values (plus new user messages) in to your next execution of `client.run()` to continue the interaction where it left off – much like `chat.completions.create()`. (The `run_demo_loop` function implements an example of a full execution loop in `/swarm/repl/repl.py`.)

#### `Response` Fields

| Field                 | Type    | Description                                                                                                                                                                                                                                                                  |
| --------------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **messages**          | `List`  | A list of message objects generated during the conversation. Very similar to [Chat Completions `messages`](https://platform.openai.com/docs/api-reference/chat/create#chat-create-messages), but with a `sender` field indicating which `Agent` the message originated from. |
| **agent**             | `Agent` | The last agent to handle a message.                                                                                                                                                                                                                                          |
| **context_variables** | `dict`  | The same as the input variables, plus any changes.                                                                                                                                                                                                                           |

## Agents

An `Agent` simply encapsulates a set of `instructions` with a set of `functions` (plus some additional settings below), and has the capability to hand off execution to another `Agent`.

While it's tempting to personify an `Agent` as "someone who does X", it can also be used to represent a very specific workflow or step defined by a set of `instructions` and `functions` (e.g. a set of steps, a complex retrieval, single step of data transformation, etc). This allows `Agent`s to be composed into a network of "agents", "workflows", and "tasks", all represented by the same primitive.

## `Agent` Fields

| Field            | Type                     | Description                                                                   | Default                      |
| ---------------- | ------------------------ | ----------------------------------------------------------------------------- | ---------------------------- |
| **name**         | `str`                    | The name of the agent.                                                        | `"Agent"`                    |
| **model**        | `str`                    | The model to be used by the agent.                                            | `"gpt-4o"`                   |
| **instructions** | `str` or `func() -> str` | Instructions for the agent, can be a string or a callable returning a string. | `"You are a helpful agent."` |
| **functions**    | `List`                   | A list of functions that the agent can call.                                  | `[]`                         |
| **tool_choice**  | `str`                    | The tool choice for the agent, if any.                                        | `None`                       |

### Instructions

`Agent` `instructions` are directly converted into the `system` prompt of a conversation (as the first message). Only the `instructions` of the active `Agent` will be present at any given time (e.g. if there is an `Agent` handoff, the `system` prompt will change, but the chat history will not.)

```python
agent = Agent(
   instructions="You are a helpful agent."
)
```

The `instructions` can either be a regular `str`, or a function that returns a `str`. The function can optionally receive a `context_variables` parameter, which will be populated by the `context_variables` passed into `client.run()`.

```python
def instructions(context_variables):
   user_name = context_variables["user_name"]
   return f"Help the user, {user_name}, do whatever they want."

agent = Agent(
   instructions=instructions
)
response = client.run(
   agent=agent,
   messages=[{"role":"user", "content": "Hi!"}],
   context_variables={"user_name":"John"}
)
print(response.messages[-1]["content"])
```

```
Hi John, how can I assist you today?
```

## Functions

- Swarm `Agent`s can call python functions directly.
- Function should usually return a `str` (values will be attempted to be cast as a `str`).
- If a function returns an `Agent`, execution will be transferred to that `Agent`.
- If a function defines a `context_variables` parameter, it will be populated by the `context_variables` passed into `client.run()`.

```python
def greet(context_variables, language):
   user_name = context_variables["user_name"]
   greeting = "Hola" if language.lower() == "spanish" else "Hello"
   print(f"{greeting}, {user_name}!")
   return "Done"

agent = Agent(
   functions=[greet]
)

client.run(
   agent=agent,
   messages=[{"role": "user", "content": "Usa greet() por favor."}],
   context_variables={"user_name": "John"}
)
```

```
Hola, John!
```

- If an `Agent` function call has an error (missing function, wrong argument, error) an error response will be appended to the chat so the `Agent` can recover gracefully.
- If multiple functions are called by the `Agent`, they will be executed in that order.

### Handoffs and Updating Context Variables

An `Agent` can hand off to another `Agent` by returning it in a `function`.

```python
sales_agent = Agent(name="Sales Agent")

def transfer_to_sales():
   return sales_agent

agent = Agent(functions=[transfer_to_sales])

response = client.run(agent, [{"role":"user", "content":"Transfer me to sales."}])
print(response.agent.name)
```

```
Sales Agent
```

It can also update the `context_variables` by returning a more complete `Result` object. This can also contain a `value` and an `agent`, in case you want a single function to return a value, update the agent, and update the context variables (or any subset of the three).

```python
sales_agent = Agent(name="Sales Agent")

def talk_to_sales():
   print("Hello, World!")
   return Result(
       value="Done",
       agent=sales_agent,
       context_variables={"department": "sales"}
   )

agent = Agent(functions=[talk_to_sales])

response = client.run(
   agent=agent,
   messages=[{"role": "user", "content": "Transfer me to sales"}],
   context_variables={"user_name": "John"}
)
print(response.agent.name)
print(response.context_variables)
```

```
Sales Agent
{'department': 'sales', 'user_name': 'John'}
```

> [!NOTE]
> If an `Agent` calls multiple functions to hand-off to an `Agent`, only the last handoff function will be used.

### Function Schemas

Swarm automatically converts functions into a JSON Schema that is passed into Chat Completions `tools`.

- Docstrings are turned into the function `description`.
- Parameters without default values are set to `required`.
- Type hints are mapped to the parameter's `type` (and default to `string`).
- Per-parameter descriptions are not explicitly supported, but should work similarly if just added in the docstring. (In the future docstring argument parsing may be added.)

```python
def greet(name, age: int, location: str = "New York"):
   """Greets the user. Make sure to get their name and age before calling.

   Args:
      name: Name of the user.
      age: Age of the user.
      location: Best place on earth.
   """
   print(f"Hello {name}, glad you are {age} in {location}!")
```

```javascript
{
   "type": "function",
   "function": {
      "name": "greet",
      "description": "Greets the user. Make sure to get their name and age before calling.\n\nArgs:\n   name: Name of the user.\n   age: Age of the user.\n   location: Best place on earth.",
      "parameters": {
         "type": "object",
         "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer"},
            "location": {"type": "string"}
         },
         "required": ["name", "age"]
      }
   }
}
```

## Streaming

```python
stream = client.run(agent, messages, stream=True)
for chunk in stream:
   print(chunk)
```

Uses the same events as [Chat Completions API streaming](https://platform.openai.com/docs/api-reference/streaming). See `process_and_print_streaming_response` in `/swarm/repl/repl.py` as an example.

Two new event types have been added:

- `{"delim":"start"}` and `{"delim":"end"}`, to signal each time an `Agent` handles a single message (response or function call). This helps identify switches between `Agent`s.
- `{"response": Response}` will return a `Response` object at the end of a stream with the aggregated (complete) response, for convenience.

# Evaluations

Evaluations are crucial to any project, and we encourage developers to bring their own eval suites to test the performance of their swarms. For reference, we have some examples for how to eval swarm in the `airline`, `weather_agent` and `triage_agent` quickstart examples. See the READMEs for more details.

# Utils

Use the `run_demo_loop` to test out your swarm! This will run a REPL on your command line. Supports streaming.

```python
from swarm.repl import run_demo_loop
...
run_demo_loop(agent, stream=True)
```
