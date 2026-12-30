"""OpenAI Responses adapter. Replay items in memory only for this turn."""
import json
import os
import re

from . import Call, TurnError

ADD = {
    "type": "function", "name": "add_integers", "strict": True,
    "description": "Add two integers in the range -1000000000 to 1000000000.",
    "parameters": {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        "required": ["a", "b"], "additionalProperties": False,
    },
}


def openai_model(model: str, key: str, *, transport=None):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model) or not key.strip():
        raise TurnError("missing_configuration")

    async def generate(prompt, allowed):
        if os.environ.get("OPENAI_LOG"):
            raise TurnError("disable_sdk_logging")
        if os.environ.get("OPENAI_CUSTOM_HEADERS"):
            raise TurnError("disable_custom_headers")
        try:
            import httpx2
            from openai import AsyncOpenAI
        except ImportError:
            raise TurnError("missing_sdk") from None

        history = [{"role": "user", "content": prompt}]
        tools = [ADD] if "add_integers" in allowed else []
        async with httpx2.AsyncClient(trust_env=False, follow_redirects=False,
                                      transport=transport) as http:
            client = AsyncOpenAI(api_key=key, base_url="https://api.openai.com/v1",
                                 timeout=30, max_retries=0, http_client=http)
            while True:
                response = await client.responses.create(
                    model=model, input=history, tools=tools, parallel_tool_calls=False,
                    store=False, include=["reasoning.encrypted_content"], max_output_tokens=2048,
                )
                if response.status != "completed":
                    raise TurnError("incomplete")
                # Reasoning items are opaque. Preserve them on tool continuation.
                actions = [part for part in response.output if part.type != "reasoning"]
                if len(actions) != 1:
                    raise TurnError("invalid_output")
                item = actions[0]
                if item.type == "message" and item.role == "assistant":
                    if item.status != "completed" or any(p.type != "output_text" for p in item.content):
                        raise TurnError("invalid_answer")
                    yield response.output_text
                    return
                if item.type != "function_call" or item.status not in ("completed", None):
                    raise TurnError("invalid_call")
                result = yield Call(item.name, json.loads(item.arguments), item.call_id)
                history.extend(response.output)
                history.append({"type": "function_call_output", "call_id": item.call_id,
                                "output": result})
    return generate
