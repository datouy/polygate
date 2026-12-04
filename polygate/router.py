"""模型路由：按权重选 Provider、多 Key 轮询、生成故障切换候选序列。"""

from __future__ import annotations

import random
import threading
from dataclasses import dataclass, field

from .providers import Provider


@dataclass
class Route:
    provider: str
    model: str
    weight: float = 1.0
    capabilities: frozenset[str] = frozenset()
    pricing: dict = field(default_factory=dict)


@dataclass
class Candidate:
    provider_name: str
    provider: Provider
    api_key: str
    upstream_model: str
    route_pricing: dict = field(default_factory=dict)


class Router:
    def __init__(
        self,
        providers: dict[str, Provider],
        models: dict[str, list[Route]],
        model_kinds: dict[str, str] | None = None,
        capability_mode: str = "strict",
    ):
        self.providers = providers
        self.models = models
        self.model_kinds = model_kinds or {name: "chat" for name in models}
        if capability_mode not in {"strict", "permissive"}:
            raise ValueError("capability_mode must be 'strict' or 'permissive'")
        self.capability_mode = capability_mode
        self._offsets: dict[str, int] = {}
        self._lock = threading.Lock()

    def routes_for(self, model: str) -> list[Route]:
        return self.models.get(model, [])

    def candidates(self, model: str, required_capabilities: set[str] | None = None) -> list[Candidate]:
        """返回按优先级排序的候选列表：优先命中权重选中的 Provider，其余作为故障切换备选。"""
        routes = self.models.get(model)
        if not routes:
            return []

        required = {str(x).strip().lower() for x in (required_capabilities or set()) if str(x).strip()}
        if required:
            if self.capability_mode == "permissive":
                routes = [
                    route for route in routes
                    if not route.capabilities or required.issubset(route.capabilities)
                ]
            else:
                routes = [
                    route for route in routes
                    if required.issubset(self._effective_capabilities(model, route))
                ]
        if not routes:
            return []

        picked = self._weighted_pick(routes)
        ordered = [picked] + [r for r in routes if r is not picked]

        out: list[Candidate] = []
        for route in ordered:
            prov = self.providers.get(route.provider)
            if prov is None or not prov.api_keys:
                continue
            offset = self._next_offset(prov.name, len(prov.api_keys))
            for i in range(len(prov.api_keys)):
                key = prov.api_keys[(offset + i) % len(prov.api_keys)]
                out.append(
                    Candidate(
                        prov.name,
                        prov,
                        key,
                        route.model,
                        route_pricing=dict(route.pricing),
                    )
                )
        return out

    def _effective_capabilities(self, model: str, route: Route) -> frozenset[str]:
        """Apply only protocol-safe defaults to undeclared routes.

        A missing capability list says nothing about tools, JSON schemas or
        image input.  Those must be declared explicitly.  ``stream`` is a safe
        property of chat/responses endpoints and remains usable for legacy
        routes that predate capability declarations.
        """
        if route.capabilities:
            return route.capabilities
        kind = self.model_kinds.get(model, "chat")
        if kind in {"chat", "responses"}:
            return frozenset({"stream"})
        return frozenset()

    def _weighted_pick(self, routes: list[Route]) -> Route:
        total = sum(r.weight for r in routes) or float(len(routes))
        r = random.uniform(0.0, total)
        acc = 0.0
        for route in routes:
            acc += route.weight
            if r <= acc:
                return route
        return routes[-1]

    def _next_offset(self, provider: str, n: int) -> int:
        with self._lock:
            cur = self._offsets.get(provider, 0)
            self._offsets[provider] = cur + 1
            return cur % n
