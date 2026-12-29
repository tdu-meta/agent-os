"""One turn per invocation. The Host owns routing, persistence and retries."""
import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass


class TurnError(Exception):
    """Only stable, non-sensitive reason codes may cross the process boundary."""


@dataclass(frozen=True)
class Call:
    name: str
    arguments: dict
    call_id: str


# Each provider owns its wire format and any temporary model state. The harness
# alone authorizes tools and decides whether another model call is allowed.
Provider = Callable[[str, frozenset[str]], AsyncGenerator[str | Call, str | None]]


def _execute(call: Call, allowed: frozenset[str]) -> str:
    if call.name != "add_integers" or call.name not in allowed:
        raise TurnError("tool_denied")
    args = call.arguments
    if (type(args) is not dict or set(args) != {"a", "b"}
            or any(type(n) is not int or abs(n) > 10**9 for n in args.values())):
        raise TurnError("bad_arguments")
    return str(args["a"] + args["b"])


def _valid(text: str) -> bool:
    return isinstance(text, str) and bool(text.strip()) and len(text.encode()) <= 16384


async def run_turn(provider: Provider, prompt: str, *, allowed=frozenset(),
                   max_steps=4, timeout=45) -> str:
    """Return one complete answer or raise. Cancel the asyncio task to stop."""
    try:
        allowed = frozenset(allowed)
        if (not _valid(prompt) or not allowed <= {"add_integers"}
                or type(max_steps) is not int or not 1 <= max_steps <= 8
                or not 0 < timeout <= 120):
            raise TurnError("invalid_turn")
        seen = set()
        result = None
        async with asyncio.timeout(timeout), aclosing(provider(prompt, allowed)) as stream:
            for step in range(max_steps):
                reply = await stream.asend(result)
                if isinstance(reply, str):
                    if not _valid(reply):
                        raise TurnError("invalid_answer")
                    return reply.strip()
                if not isinstance(reply, Call) or not _valid(reply.call_id):
                    raise TurnError("invalid_call")
                if reply.call_id in seen:
                    raise TurnError("duplicate_call")
                if step + 1 == max_steps:
                    raise TurnError("step_limit")
                seen.add(reply.call_id)
                result = _execute(reply, allowed)
    except TurnError:
        raise
    except TimeoutError:
        raise TurnError("timeout") from None
    except Exception:
        raise TurnError("provider_error") from None
