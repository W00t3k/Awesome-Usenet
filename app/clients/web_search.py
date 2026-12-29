"""
Web search for the local AI, via the self-hosted SearXNG instance
(Docker container "searxng" on 127.0.0.1:8888, JSON format enabled).
"""

from __future__ import annotations

import httpx

from app.config import settings

WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the web. Use it for movies or facts you are not sure about, anything "
            "released or announced recently, release dates, cast and crew, box office, "
            "ratings, reviews, or where a movie is streaming."
        ),
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Search query"}},
            "required": ["query"],
        },
    },
}

MAX_RESULTS = 6


async def web_search(query: str) -> str:
    """Return the top results as plain text for the model to read."""
    base = (settings.searxng_url or "").rstrip("/")
    if not base:
        return "[web search is not configured]"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{base}/search", params={"q": query, "format": "json"})
            r.raise_for_status()
            results = r.json().get("results", [])[:MAX_RESULTS]
    except Exception as e:  # noqa: BLE001 - reported to the model
        return f"[web search failed: {e}]"
    if not results:
        return f"[no web results for: {query}]"
    lines = []
    for i, x in enumerate(results, 1):
        snippet = " ".join((x.get("content") or "").split())[:400]
        lines.append(f"{i}. {x.get('title', '')}\n   {x.get('url', '')}\n   {snippet}")
    return "\n".join(lines)
