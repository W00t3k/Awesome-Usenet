"""
Local MLX LLM client - talks to the mlx-vlm OpenAI-compatible server
(e.g. mlx_vlm.server on 127.0.0.1:8194) that also serves the local chat page.

The model id is the model directory on disk; using the same id as the chat
page means both apps share one loaded copy of the model.
"""

from __future__ import annotations

import datetime
import json

import httpx

from app.clients.web_search import WEB_SEARCH_TOOL, web_search

MAX_WEB_ROUNDS = 3


def WEB_HINT() -> str:
    return (
        f"\n\nToday is {datetime.date.today():%B %d, %Y}. Your training has a cutoff, so for any "
        "movie or fact you are not sure about, anything recent, release dates, cast, ratings or "
        "where to stream it, call the web_search tool first instead of guessing. "
        "Don't search for things you already know well."
    )


class MLXClient:
    """Async client for a local mlx-vlm /v1/chat/completions server."""

    def __init__(self, base_url: str, model: str, timeout_seconds: float = 180.0):
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout_seconds

    @property
    def available(self) -> bool:
        return bool(self._base_url and self._model)

    @property
    def model(self) -> str:
        return self._model

    async def _complete(self, client: httpx.AsyncClient, messages: list, max_tokens: int,
                        temperature: float, tools: list | None) -> dict:
        body = {
            "model": self._model,
            "messages": messages,
            "stream": False,
            "enable_thinking": False,  # fast, direct answers
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.95,
        }
        if tools:
            body["tools"] = tools
        response = await client.post(f"{self._base_url}/v1/chat/completions", json=body)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]

    async def generate(
        self,
        prompt: str,
        system: str | None = None,
        max_tokens: int = 500,
        temperature: float = 0.7,
        raise_on_error: bool = False,
        web: bool = False,
    ) -> str:
        """Answer the prompt. With web=True the model may call web_search
        (up to MAX_WEB_ROUNDS times) before it answers."""
        messages = []
        if system:
            messages.append({"role": "system", "content": system + (WEB_HINT() if web else "")})
        messages.append({"role": "user", "content": prompt})
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                rounds = MAX_WEB_ROUNDS if web else 0
                for _ in range(rounds):
                    msg = await self._complete(client, messages, max_tokens, temperature,
                                               [WEB_SEARCH_TOOL])
                    calls = msg.get("tool_calls") or []
                    if not calls:
                        return (msg.get("content") or "").strip()
                    messages.append({"role": "assistant", "content": msg.get("content") or "",
                                     "tool_calls": calls})
                    for call in calls:
                        fn = call.get("function", {})
                        try:
                            query = json.loads(fn.get("arguments") or "{}").get("query", "")
                        except ValueError:
                            query = ""
                        result = (await web_search(query) if fn.get("name") == "web_search" and query
                                  else "[unknown tool or empty query]")
                        print(f"MLX web_search: {query!r}")
                        messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                         "name": fn.get("name"), "content": result})
                if web:  # searched the maximum: make it answer from what it found
                    messages.append({"role": "user", "content":
                                     "Stop searching. Answer my question now using the results above."})
                msg = await self._complete(client, messages, max_tokens, temperature, None)
                return (msg.get("content") or "").strip()
        except Exception as e:
            if raise_on_error:
                raise
            print(f"MLX error: {e}")
            return ""

    async def test_connection(self) -> tuple[bool, str]:
        try:
            result = await self.generate("Say 'ok' in one word.", max_tokens=10, raise_on_error=True)
            if result:
                return True, f"Connected (local MLX: {self._model.rsplit('/', 1)[-1]})"
            return False, "Empty response from local MLX server"
        except Exception as e:
            return False, f"Local MLX error: {e}"
