"""Direct ChatGPT plan inference for the local owner. No API-key fallback."""
import os
import re

from . import TurnError

API = 'https://api.openai.com/v1'
LIMITS = frozenset(('subscription_sharing_usage_limit_exceeded',
                    'subscription_sharing_usage_unavailable'))


def credential(plan):
    if any(os.getenv(k) for k in ('OPENAI_LOG', 'OPENAI_CUSTOM_HEADERS', 'OPENAI_ADMIN_KEY')):
        raise TurnError('unsafe_sdk_environment')
    token = plan.access_token()
    if (not token or not token.isascii() or not token.isprintable() or ' ' in token):
        raise TurnError('reauthorize')
    return token


def failure(status, code=None):
    if code in LIMITS or status == 429:
        return TurnError('plan_limit')
    if status in (401, 403):
        return TurnError('reauthorize')
    return TurnError('plan_request_failed')


def models(plan, *, transport=None):
    """SIWC has a different catalog shape from ordinary API key auth."""
    import httpx2
    token = credential(plan)
    try:
        with httpx2.Client(trust_env=False, follow_redirects=False,
                           transport=transport, timeout=15) as http:
            response = http.get(API + '/models', headers={'Authorization': 'Bearer ' + token})
            if response.status_code != 200:
                raise failure(response.status_code)
            rows = response.json()['models']
            choices = {}
            for row in rows:
                slug = row.get('slug')
                if (row.get('visibility') != 'list' or not isinstance(slug, str)
                        or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', slug)):
                    continue
                label = row.get('display_name') or slug
                choices[slug] = label if isinstance(label, str) and label.isprintable() else slug
            if not choices:
                raise TurnError('no_plan_models')
            return choices
    except TurnError:
        raise
    except Exception:
        raise TurnError('catalog_unavailable') from None


def chatgpt_model(model, plan, catalog, *, transport=None):
    if model not in catalog:
        raise TurnError('model_unavailable')

    async def generate(prompt, allowed):
        if allowed:
            raise TurnError('tool_denied')
        token = credential(plan)
        import httpx2
        from openai import AsyncOpenAI, APIStatusError

        async with httpx2.AsyncClient(trust_env=False, follow_redirects=False,
                                      transport=transport) as http:
            client = AsyncOpenAI(api_key=token, base_url=API, http_client=http,
                                 max_retries=0, timeout=45)
            client.organization = client.project = None
            try:
                stream = await client.responses.create(model=model, store=False, stream=True,
                    input=[{'role': 'user', 'content': prompt}])
                async with stream:
                    async for event in stream:
                        if event.type == 'response.completed':
                            response = event.response
                            items = [x for x in response.output if x.type != 'reasoning']
                            if (response.status != 'completed' or not items
                                    or any(item.type != 'message' or item.role != 'assistant'
                                           or item.status != 'completed' or not item.content
                                           or any(p.type != 'output_text' for p in item.content)
                                           for item in items)
                                    or any(item.phase != 'commentary' for item in items[:-1])
                                    or items[-1].phase not in (None, 'final_answer')
                                    or (len(items) > 1 and items[-1].phase != 'final_answer')):
                                raise TurnError('invalid_answer')
                            final = ''.join(p.text for p in items[-1].content)
                            if token in final:
                                raise TurnError('invalid_answer')
                            yield final
                            return
                        if event.type in ('response.failed', 'response.incomplete', 'error'):
                            err = getattr(getattr(event, 'response', None), 'error', None)
                            raise failure(None, getattr(err, 'code', None) or getattr(event, 'code', None))
                raise TurnError('incomplete_stream')
            except APIStatusError as exc:
                raise failure(exc.status_code, exc.code) from None
    return generate
