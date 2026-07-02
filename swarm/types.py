from openai.types.chat import ChatCompletionMessage
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)
from typing import List, Callable, Union, Optional, Literal

# Third-party imports
from pydantic import BaseModel

AgentFunction = Callable[[], Union[str, "Agent", dict]]


class Agent(BaseModel):
    name: str = "Agent"
    model: str = "gpt-4o"
    instructions: Union[str, Callable[[], str]] = "You are a helpful agent."
    functions: List[AgentFunction] = []
    tool_choice: str = None
    parallel_tool_calls: bool = True


class Response(BaseModel):
    messages: List = []
    agent: Optional[Agent] = None
    context_variables: dict = {}
    tool_traces: List["ToolExecutionTrace"] = []
    metrics: Optional["ToolExecutionMetrics"] = None


class ToolExecutionPolicy(BaseModel):
    """
    Controls reliability behavior for a single tool call.

    Attributes:
        priority: Higher priority tools are executed first.
        timeout_s: Maximum seconds for a single attempt. None disables timeout.
        max_retries: Number of retries after the first failed attempt.
        backoff_s: Initial delay before retrying. Doubles after each retry.
        fallback_tool: Optional tool name to execute after retries are exhausted.
        concurrency_key: Shared resource key used for cross-run concurrency limits.
        concurrency_limit: Maximum simultaneous calls for the concurrency key.
        aging_rate: Optional priority points gained per second while queued.
    """

    priority: int = 0
    timeout_s: Optional[float] = None
    max_retries: int = 0
    backoff_s: float = 0.2
    fallback_tool: Optional[str] = None
    concurrency_key: Optional[str] = None
    concurrency_limit: Optional[int] = None
    aging_rate: float = 0.0


class ToolExecutionTrace(BaseModel):
    tool_name: str
    priority: int = 0
    attempts: int = 0
    status: Literal[
        "success",
        "failed",
        "timeout",
        "fallback_success",
        "fallback_failed",
        "not_found",
    ] = "success"
    root_status: Optional[str] = None
    retry_count: int = 0
    latency_ms: float = 0.0
    concurrency_key: Optional[str] = None
    queue_wait_ms: float = 0.0
    queued: bool = False
    effective_priority: float = 0.0
    fallback_used: bool = False
    fallback_tool: Optional[str] = None
    error: Optional[str] = None


class ToolExecutionMetrics(BaseModel):
    total_calls: int = 0
    success_count: int = 0
    failure_count: int = 0
    timeout_count: int = 0
    fallback_count: int = 0
    retry_count: int = 0
    not_found_count: int = 0
    queued_count: int = 0
    total_attempts: int = 0
    avg_latency_ms: float = 0.0
    max_queue_wait_ms: float = 0.0


class Result(BaseModel):
    """
    Encapsulates the possible return values for an agent function.

    Attributes:
        value (str): The result value as a string.
        agent (Agent): The agent instance, if applicable.
        context_variables (dict): A dictionary of context variables.
    """

    value: str = ""
    agent: Optional[Agent] = None
    context_variables: dict = {}
