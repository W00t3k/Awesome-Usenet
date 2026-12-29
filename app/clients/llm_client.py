"""
Unified LLM client - supports Groq (cloud) and Ollama (local).

Groq: Fast cloud inference, free tier available
Ollama: Local inference, no API costs
"""

from __future__ import annotations

from typing import Protocol


class LLMClient(Protocol):
    """Protocol for LLM clients."""

    async def generate(self, prompt: str, system: str | None = None) -> str: ...


class UnifiedLLMClient:
    """LLM client supporting Groq (cloud) and Ollama (local)."""

    def __init__(
        self,
        groq_api_key: str | None = None,
        groq_model: str = "llama-3.3-70b-versatile",
        ollama_base_url: str | None = None,
        ollama_model: str = "qwen38-uncensored:latest",
        prefer_provider: str | None = None,  # "mlx", "groq", "ollama", or None (auto)
        mlx_base_url: str | None = None,
        mlx_model: str | None = None,
    ):
        self._mlx_client = None
        self._groq_client = None
        self._ollama_client = None
        self._active_client: str = "none"
        self._prefer_provider = prefer_provider

        # Initialize local MLX client (defaults come from settings so every
        # call site picks it up without changes)
        if mlx_base_url is None or mlx_model is None:
            try:
                from app.config import settings
                mlx_base_url = mlx_base_url or settings.mlx_base_url
                mlx_model = mlx_model or settings.mlx_model
            except Exception:
                pass
        if mlx_base_url and mlx_model:
            from app.clients.mlx_client import MLXClient
            self._mlx_client = MLXClient(base_url=mlx_base_url, model=mlx_model)

        # Initialize Groq client
        if groq_api_key:
            try:
                from app.clients.groq_client import GroqClient
                self._groq_client = GroqClient(api_key=groq_api_key, model=groq_model)
            except Exception:
                pass

        # Initialize Ollama client
        if ollama_base_url:
            try:
                from app.clients.ollama_client import OllamaClient
                self._ollama_client = OllamaClient(
                    base_url=ollama_base_url,
                    model=ollama_model,
                    timeout_seconds=120.0,
                )
            except Exception:
                pass

        # Set active client based on preference
        self._active_client = self._determine_active_client()

    def _determine_active_client(self) -> str:
        pref = self._prefer_provider
        if pref == "mlx" and self._mlx_client:
            return "mlx"
        if pref == "ollama" and self._ollama_client:
            return "ollama"
        elif pref == "groq" and self._groq_client:
            return "groq"
        elif self._mlx_client:
            return "mlx"
        elif self._groq_client:
            return "groq"
        elif self._ollama_client:
            return "ollama"
        return "none"

    @property
    def available(self) -> bool:
        return any((self._mlx_client, self._groq_client, self._ollama_client))

    @property
    def provider(self) -> str:
        return self._active_client

    async def generate_stream(self, prompt: str, system: str | None = None, web: bool = False):
        """Stream when the active provider supports it, else yield one chunk."""
        client = (
            self._mlx_client if self._active_client == "mlx"
            else self._ollama_client if self._active_client == "ollama"
            else self._groq_client if self._active_client == "groq"
            else None
        )
        if client is None:
            return
        streamer = getattr(client, "generate_stream", None)
        if streamer is None:
            yield await self.generate(prompt=prompt, system=system, web=web)
            return
        async for piece in streamer(prompt=prompt, system=system):
            yield piece

    @property
    def model(self) -> str:
        """Name of the model actually serving requests."""
        if self._active_client == "mlx" and self._mlx_client:
            return self._mlx_client.model.rsplit("/", 1)[-1]
        if self._active_client == "ollama" and self._ollama_client:
            return getattr(self._ollama_client, "_model", "")
        if self._active_client == "groq" and self._groq_client:
            return getattr(self._groq_client, "_model", "")
        return ""

    @property
    def groq_available(self) -> bool:
        return self._groq_client is not None

    @property
    def ollama_available(self) -> bool:
        return self._ollama_client is not None

    def get_available_providers(self) -> list[str]:
        providers = []
        if self._mlx_client:
            providers.append("mlx")
        if self._groq_client:
            providers.append("groq")
        if self._ollama_client:
            providers.append("ollama")
        return providers

    async def generate(
        self,
        prompt: str,
        system: str | None = None,
        max_tokens: int = 500,
        web: bool = False,
    ) -> str:
        """Generate text using the preferred LLM provider.

        web=True lets the local MLX model search the web when it is unsure
        (other providers ignore it)."""
        pref = self._prefer_provider

        if pref == "ollama":
            order = ["ollama", "mlx", "groq"]
        elif pref == "groq":
            order = ["groq", "mlx", "ollama"]
        else:  # "mlx" or auto: local model first
            order = ["mlx", "groq", "ollama"]
        by_name = {"mlx": self._mlx_client, "groq": self._groq_client, "ollama": self._ollama_client}
        clients = [(name, by_name[name]) for name in order]

        for name, client in clients:
            if not client:
                continue
            try:
                if name == "ollama":
                    result = await client.generate(prompt=prompt, system=system)
                elif name == "mlx":
                    result = await client.generate(
                        prompt=prompt, system=system, max_tokens=max_tokens, web=web
                    )
                else:
                    result = await client.generate(
                        prompt=prompt, system=system, max_tokens=max_tokens
                    )
                if result:
                    return result
            except Exception:
                continue

        return ""
