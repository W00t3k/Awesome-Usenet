from __future__ import annotations

import json
import logging
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi import APIRouter, Query

logger = logging.getLogger(__name__)
router = APIRouter()

_project_root = Path(__file__).resolve().parent.parent.parent
_FEEDS_PATH = _project_root / "data" / "news_rss_feeds.json"


def _load_feeds() -> dict:
    try:
        return json.loads(_FEEDS_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load news feeds config: %s", exc)
        return {}


def _find_url(group: str, key: str) -> str | None:
    feeds = _load_feeds()
    entry = feeds.get(group, {}).get(key)
    return entry.get("url") if entry else None


@router.get("/api/news/feeds")
async def list_feeds() -> dict:
    """The configured news RSS feeds, grouped (Hacker News / WIRED / NPR / The Verge)."""
    feeds = _load_feeds()
    total = sum(len(v) for v in feeds.values())
    return {"ok": True, "groups": feeds, "total": total}


@router.get("/api/news/feed")
async def fetch_feed(
    group: str = Query(...),
    key: str = Query(...),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    """Fetch and parse one configured feed into recent items."""
    url = _find_url(group, key)
    if not url:
        return {"ok": False, "error": "unknown feed"}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Majic/1.0 (+news)"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
        root = ET.fromstring(raw)
        items = []
        # RSS <item> and Atom <entry> both handled.
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for it in root.iter():
            tag = it.tag.rsplit("}", 1)[-1]
            if tag not in ("item", "entry"):
                continue
            def _text(names: tuple[str, ...]) -> str:
                for child in it:
                    if child.tag.rsplit("}", 1)[-1] in names and (child.text or "").strip():
                        return child.text.strip()
                return ""
            link = _text(("link",))
            if not link:  # Atom links are attributes
                for child in it:
                    if child.tag.rsplit("}", 1)[-1] == "link" and child.get("href"):
                        link = child.get("href")
                        break
            items.append({
                "title": _text(("title",)),
                "link": link,
                "published": _text(("pubDate", "published", "updated")),
                "summary": _text(("description", "summary"))[:500],
            })
            if len(items) >= limit:
                break
        return {"ok": True, "group": group, "key": key, "url": url, "count": len(items), "items": items}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "url": url}
