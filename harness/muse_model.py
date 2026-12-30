"""Single text turn via the Meta Model API's OpenAI-compatible Responses endpoint."""
import os

from . import TurnError

MODEL = "muse-spark-1.3"


def muse_model(model: str, key: str, *, transport=None):
    if model != MODEL:
        raise TurnError("unsupported_model")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise TurnError("missing_configuration")

    async def generate(prompt, allowed):
        if allowed:
            raise TurnError("tool_denied")
        if os.environ.get("OPENAI_LOG"):
            raise TurnError("disable_sdk_logging")
        # This SDK merges ambient custom headers even with an explicit API key.
        if os.environ.get("OPENAI_CUSTOM_HEADERS"):
            raise TurnError("disable_custom_headers")
        try:
            import httpx2
            from openai import AsyncOpenAI
        except ImportError:
            raise TurnError("missing_sdk") from None

        async with httpx2.AsyncClient(trust_env=False, follow_redirects=False,
                                      transport=transport) as http:
            client = AsyncOpenAI(api_key=key, base_url="https://api.meta.ai/v1",
                                 timeout=30, max_retries=0, http_client=http)
            # Never forward OpenAI account metadata to another provider.
            client.organization = client.project = None
            response = await client.responses.create(
                model=model, input=prompt, store=False, max_output_tokens=2048,
            )
            if response.status != "completed":
                raise TurnError("incomplete")
            items = [item for item in response.output if item.type != "reasoning"]
            if (len(items) != 1 or items[0].type != "message"
                    or items[0].role != "assistant" or items[0].status != "completed"):
                raise TurnError("invalid_output")
            if not items[0].content or any(p.type != "output_text" for p in items[0].content):
                raise TurnError("invalid_answer")
            yield response.output_text

    return generate
