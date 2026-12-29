import httpx
import pytest

from harness.llm.deepseek import DeepSeekError, DeepSeekProvider
from harness.llm.provider import LlmRequest


@pytest.mark.parametrize("status", [401, 500])
async def test_provider_body_never_reaches_event_error(status: int) -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=request.headers["Authorization"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(echo)) as client:
        provider = DeepSeekProvider(api_key="test-secret", client=client, retries=0)
        with pytest.raises(DeepSeekError, match=str(status)) as failure:
            await provider.complete(LlmRequest(model="test", params={}, messages=[]))
        assert "test-secret" not in str(failure.value)


async def test_shared_provider_sees_only_the_request_tool_contract() -> None:
    import json

    seen = []

    def inspect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')

    async with httpx.AsyncClient(transport=httpx.MockTransport(inspect)) as client:
        provider = DeepSeekProvider(api_key="test", tools=["lookup", "write"], client=client)
        for label in ("first", "second"):
            schema = {"name": "lookup", "description": label, "parameters": {"type": "object"}}
            await provider.complete(LlmRequest("test", {}, [], {"lookup": schema}))
            assert seen[-1]["tools"] == [{"type": "function", "function": schema}]
        await provider.complete(LlmRequest("test", {}, [], {}))
        assert "tools" not in seen[-1]
