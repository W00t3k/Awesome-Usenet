from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from app.agents.base import MovieAgent
from app.clients.releases_client import ReleasesClient
from app.models import AgentContext, MovieCandidate, SourcePayload


class ReleasesAgent(MovieAgent):
    name = "releases"

    # How far ahead the calendar looks, and how far back (recent releases)
    DAYS_AHEAD = 180
    DAYS_BACK = 14

    def __init__(self, releases_url: str | None, timeout_seconds: float, fallback_dataset_path: Path,
                 tmdb_api_key: str | None = None):
        self._releases_url = releases_url
        self._tmdb = None
        if tmdb_api_key:
            from app.clients.tmdb_client import TMDBClient
            self._tmdb = TMDBClient(api_key=tmdb_api_key, timeout_seconds=timeout_seconds)
        self._client = ReleasesClient(timeout_seconds=timeout_seconds)
        self._fallback_dataset_path = fallback_dataset_path

    async def collect(self, context: AgentContext) -> SourcePayload:
        # 1. TMDB API: reliable, no scraping (the Releases.com page is behind Cloudflare)
        tmdb_error = None
        if self._tmdb:
            try:
                today = date.today()
                rows = await self._tmdb.upcoming_releases(
                    (today - timedelta(days=self.DAYS_BACK)).isoformat(),
                    (today + timedelta(days=self.DAYS_AHEAD)).isoformat(),
                )
                movies = [self._from_tmdb(row) for row in rows if row.get("release_date")]
                if movies:
                    return SourcePayload(
                        movies=movies,
                        metadata={"notes": f"Fetched {len(movies)} US releases from TMDB "
                                           f"(next {self.DAYS_AHEAD} days)"},
                    )
                tmdb_error = "TMDB returned no releases"
            except Exception as exc:  # noqa: BLE001
                tmdb_error = f"TMDB failed: {exc}"

        # 2. Releases.com scrape, then 3. the local seed list
        if self._releases_url:
            try:
                rows = await self._client.upcoming_movies(self._releases_url)
                movies = [self._to_candidate(row, prefix="releases") for row in rows]
                return SourcePayload(
                    movies=movies,
                    metadata={"notes": f"Fetched {len(movies)} Releases.com entries"},
                )
            except Exception as exc:  # noqa: BLE001
                if self._fallback_dataset_path.exists():
                    rows = json.loads(self._fallback_dataset_path.read_text())
                    movies = [self._to_candidate(row, prefix="releases_seed") for row in rows]
                    return SourcePayload(
                        movies=movies,
                        metadata={
                            "notes": (
                                f"{(tmdb_error + '; ') if tmdb_error else ''}"
                                "Releases.com live fetch failed; "
                                f"using local seed dataset ({exc})"
                            )
                        },
                    )
                return SourcePayload(metadata={"notes": f"Releases.com fetch failed: {exc}"})

        if self._fallback_dataset_path.exists():
            rows = json.loads(self._fallback_dataset_path.read_text())
            movies = [self._to_candidate(row, prefix="releases_seed") for row in rows]
            return SourcePayload(
                movies=movies,
                metadata={"notes": "Releases.com URL missing, using local seed dataset"},
            )

        return SourcePayload(metadata={"notes": "No Releases.com URL and no local dataset"})

    @staticmethod
    def _from_tmdb(row: dict) -> MovieCandidate:
        release_date = row.get("release_date")
        poster = row.get("poster_path")
        return MovieCandidate(
            movie_id=f"tmdb:{row.get('id')}",
            title=row.get("title") or row.get("original_title") or "Unknown",
            year=int(release_date[:4]) if release_date else None,
            release_date=release_date,
            poster_url=f"https://image.tmdb.org/t/p/w500{poster}" if poster else None,
            overview=row.get("overview"),
            source_tags=["releases"],
            evidence=[f"US release date (TMDB): {release_date}"],
        )

    @staticmethod
    def _to_candidate(row: dict, prefix: str) -> MovieCandidate:
        title = row.get("title", "Unknown")
        slug = (
            row.get("url", "")
            .rstrip("/")
            .split("/")[-1]
            .replace(" ", "_")
            .lower()
            or title.lower().replace(" ", "_")
        )
        release_date = row.get("release_date")
        evidence = ["Listed on Releases.com"]
        if release_date:
            evidence = [f"Releases.com upcoming date: {release_date}"]

        return MovieCandidate(
            movie_id=f"{prefix}:{slug}",
            title=title,
            year=row.get("year"),
            release_date=release_date,
            poster_url=row.get("poster_url") or row.get("image"),
            overview=row.get("overview"),
            source_tags=["releases"],
            evidence=evidence,
        )
