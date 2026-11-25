"""OpenAI Python SDK contract smoke tests against the local demo upstream."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from polygate.server import create_app

openai = pytest.importorskip("openai")


def test_openai_sdk_chat_responses_embeddings_stream_and_errors():
    app = create_app(demo=True)

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        http_client = httpx.AsyncClient(
            transport=transport,
            base_url="http://polygate.test",
        )
        sdk = openai.AsyncOpenAI(
            api_key="change-me",
            base_url="http://polygate.test/v1",
            http_client=http_client,
            max_retries=0,
        )
        try:
            chat = await sdk.chat.completions.create(
                model="demo-chat",
                messages=[{"role": "user", "content": "sdk contract"}],
            )
            assert chat.choices[0].message.content
            assert chat.usage.total_tokens > 0

            stream = await sdk.chat.completions.create(
                model="demo-chat",
                messages=[{"role": "user", "content": "stream contract"}],
                stream=True,
            )
            chunks = [chunk async for chunk in stream]
            assert chunks
            assert "".join(
                choice.delta.content or ""
                for chunk in chunks
                for choice in chunk.choices
            )

            response = await sdk.responses.create(
                model="demo-responses",
                input="responses contract",
            )
            assert response.status == "completed"
            assert response.output

            embedding = await sdk.embeddings.create(
                model="demo-embedding",
                input="embedding contract",
            )
            assert embedding.data[0].embedding

            with pytest.raises(openai.NotFoundError) as missing:
                await sdk.chat.completions.create(
                    model="missing-model",
                    messages=[{"role": "user", "content": "missing"}],
                )
            assert missing.value.response.status_code == 404
            assert missing.value.body["type"] == "not_found_error"

            with pytest.raises(openai.UnprocessableEntityError) as invalid:
                await sdk.chat.completions.create(
                    model="demo-chat",
                    messages=[],
                )
            assert invalid.value.response.status_code == 422
            assert invalid.value.body["type"] == "invalid_request_error"
        finally:
            await sdk.close()

    with TestClient(app):
        asyncio.run(exercise())
