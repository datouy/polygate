"""上游 Provider 抽象（统一走 OpenAI 兼容协议）。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Provider:
    name: str
    base_url: str
    api_keys: list[str] = field(default_factory=list)
    timeout: float = 120.0

    @property
    def chat_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    @property
    def embeddings_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/embeddings"):
            return base
        return f"{base}/embeddings"

    @property
    def transcriptions_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/audio/transcriptions"):
            return base
        return f"{base}/audio/transcriptions"

    @property
    def responses_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/responses"):
            return base
        return f"{base}/responses"

    @property
    def images_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/images/generations"):
            return base
        return f"{base}/images/generations"

    @property
    def speech_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/audio/speech"):
            return base
        return f"{base}/audio/speech"

    @property
    def translations_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/audio/translations"):
            return base
        return f"{base}/audio/translations"

    @property
    def rerank_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/rerank"):
            return base
        return f"{base}/rerank"

    @property
    def models_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/models"

    def headers(self, api_key: str) -> dict:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers
