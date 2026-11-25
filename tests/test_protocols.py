"""End-to-end coverage for Responses, image, speech, translation and rerank."""

from fastapi.testclient import TestClient

from polygate.server import create_app


def _headers():
    return {"Authorization": "Bearer change-me"}


def test_extended_openai_protocols_use_real_gateway_paths():
    with TestClient(create_app(demo=True)) as client:
        headers = _headers()

        response = client.post(
            "/v1/responses",
            headers=headers,
            json={"model": "demo-responses", "input": "Explain the gateway"},
        )
        assert response.status_code == 200
        assert response.json()["object"] == "response"
        assert response.json()["usage"]["output_tokens"] == 7

        with client.stream(
            "POST",
            "/v1/responses",
            headers=headers,
            json={"model": "demo-responses", "input": "Stream it", "stream": True},
        ) as streamed:
            stream_body = "".join(streamed.iter_text())
        assert streamed.status_code == 200
        assert "response.output_text.delta" in stream_body
        assert "response.completed" in stream_body

        images = client.post(
            "/v1/images/generations",
            headers=headers,
            json={"model": "demo-image", "prompt": "A small green square"},
        )
        assert images.status_code == 200
        assert images.json()["data"][0]["url"].startswith("data:image/svg+xml")

        speech = client.post(
            "/v1/audio/speech",
            headers=headers,
            json={"model": "demo-speech", "input": "hello", "voice": "alloy"},
        )
        assert speech.status_code == 200
        assert speech.headers["content-type"].startswith("audio/mpeg")
        assert speech.content.startswith(b"ID3")

        translation = client.post(
            "/v1/audio/translations",
            headers=headers,
            files={"file": ("sample.mp3", b"fake-audio", "audio/mpeg")},
            data={"model": "demo-translation"},
        )
        assert translation.status_code == 200
        assert "translation" in translation.json()["text"]

        rerank = client.post(
            "/v1/rerank",
            headers=headers,
            json={
                "model": "demo-rerank",
                "query": "gateway",
                "documents": ["one", "two"],
            },
        )
        assert rerank.status_code == 200
        assert rerank.json()["results"][0]["relevance_score"] == 0.98

        models = client.get("/v1/models", headers=headers, params={"kind": "responses"}).json()
        assert [item["id"] for item in models["data"]] == ["demo-responses"]
        assert models["data"][0]["polygate_kind"] == "responses"

        wrong_kind = client.post(
            "/v1/responses",
            headers=headers,
            json={"model": "demo-chat", "input": "wrong endpoint"},
        )
        assert wrong_kind.status_code == 400
        assert "does not support this endpoint" in wrong_kind.json()["error"]["message"]

        request_log = client.get("/v1/requests", headers=headers, params={"limit": 100}).json()
        endpoints = {item["endpoint"] for item in request_log}
        assert {
            "/v1/responses",
            "/v1/images/generations",
            "/v1/audio/speech",
            "/v1/audio/translations",
            "/v1/rerank",
        }.issubset(endpoints)
        response_states = set()
        for item in request_log:
            if item["endpoint"] == "/v1/responses":
                detail = client.get(f"/v1/requests/{item['req_id']}", headers=headers).json()
                state = (detail.get("response") or {}).get("terminal_state")
                if state:
                    response_states.add(state)
        assert "done" in response_states
