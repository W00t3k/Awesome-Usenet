from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from starlette.responses import FileResponse

from app.config import settings

router = APIRouter()
logger = logging.getLogger(__name__)

_POSTERS_DIR = Path("data/posters")
# One generation at a time - FLUX is memory-hungry
_generate_lock = asyncio.Lock()
# slug -> {status, title, year, started, finished, error}
_jobs: dict[str, dict] = {}


def _slugify(title: str, year: int | None) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
    return f"{base}-{year}" if year else base


def _mflux_available() -> bool:
    return Path(settings.mflux_bin).exists()


def _set_job(slug: str, status: str, **fields) -> None:
    job = _jobs.setdefault(slug, {"slug": slug})
    job["status"] = status
    if status in ("done", "error", "cancelled") and not job.get("finished"):
        job["finished"] = time.time()
    job.update(fields)


def _job_view(slug: str, job: dict) -> dict:
    now = time.time()
    started = job.get("started")
    finished = job.get("finished")
    elapsed = None
    if started:
        elapsed = int((finished or now) - started)
    out = _POSTERS_DIR / f"{slug}.png"
    return {
        "slug": slug,
        "status": job.get("status", "unknown"),
        "title": job.get("title") or slug,
        "year": job.get("year"),
        "elapsed": elapsed,
        "started": started or 0,
        "error": (job.get("error") or "").replace("error:", "").strip() or None,
        "poster_url": f"/api/posters/file/{slug}.png" if out.exists() else None,
    }


class PosterRequest(BaseModel):
    title: str
    year: int | None = None
    genres: list[str] = []


@router.get("/api/posters/status")
async def posters_status() -> dict:
    jobs = [_job_view(s, j) for s, j in _jobs.items()]
    jobs.sort(key=lambda x: x.get("started", 0), reverse=True)
    active = sum(1 for j in jobs if j["status"] in ("generating", "queued"))
    return {"available": _mflux_available(), "active": active, "jobs": jobs}


@router.get("/api/posters/generated")
async def posters_generated() -> dict:
    """All slugs that already have a saved AI poster on disk, so the client can
    show the kept poster instead of the stock one after a refresh."""
    slugs = []
    if _POSTERS_DIR.exists():
        slugs = [p.stem for p in _POSTERS_DIR.glob("*.png")]
    return {"slugs": slugs}


@router.get("/api/posters/job/{slug}")
async def poster_job(slug: str) -> dict:
    out = _POSTERS_DIR / f"{slug}.png"
    if out.exists():
        return {"status": "done", "poster_url": f"/api/posters/file/{slug}.png"}
    job = _jobs.get(slug)
    if job:
        return _job_view(slug, job)
    return {"status": "unknown"}


@router.get("/api/posters/file/{filename}")
async def poster_file(filename: str) -> FileResponse:
    if "/" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Bad filename")
    path = _POSTERS_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Poster not found")
    return FileResponse(path, media_type="image/png")


@router.delete("/api/posters/generated/{slug}")
async def revert_generated_poster(slug: str) -> dict:
    """Stop using generated art while retaining an archived copy on disk."""
    if not slug or not re.fullmatch(r"[a-z0-9-]+", slug):
        raise HTTPException(status_code=400, detail="Bad poster slug")
    source = _POSTERS_DIR / f"{slug}.png"
    if not source.exists():
        return {"ok": True, "status": "already_reverted", "slug": slug}
    archive_dir = _POSTERS_DIR / "_reverted"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archived = archive_dir / f"{slug}-{int(time.time())}.png"
    source.replace(archived)
    _jobs.pop(slug, None)
    return {"ok": True, "status": "reverted", "slug": slug}


async def _run_generation(slug: str, prompt: str) -> None:
    out = _POSTERS_DIR / f"{slug}.png"
    async with _generate_lock:
        if out.exists():
            _set_job(slug, "done")
            return
        # Lock acquired -> this job is actually running now (was queued behind
        # any earlier generation). Reset the start clock so elapsed is real.
        _set_job(slug, "generating", started=time.time())
        try:
            proc = await asyncio.create_subprocess_exec(
                settings.mflux_bin,
                "--model", settings.mflux_model,
                "--prompt", prompt,
                "--steps", str(settings.mflux_steps),
                "-q", "8",
                "--width", "512",
                "--height", "768",
                "--output", str(out),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            # Generous timeout: first run downloads model weights (~34GB)
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=7200)
            if proc.returncode != 0 or not out.exists():
                msg = (stderr or b"").decode(errors="replace")[-300:]
                logger.warning("mflux failed for %s: %s", slug, msg)
                _set_job(slug, "error", error="generation failed")
                return
            _set_job(slug, "done")
        except asyncio.TimeoutError:
            _set_job(slug, "error", error="timed out")
        except Exception as exc:  # noqa: BLE001
            logger.warning("mflux error for %s: %s", slug, exc)
            _set_job(slug, "error", error=str(exc))


def poster_path_if_generated(title: str, year: int | None) -> str | None:
    """Return the served URL if AI art already exists for this title, else None."""
    slug = _slugify(title, year)
    if (_POSTERS_DIR / f"{slug}.png").exists():
        return f"/api/posters/file/{slug}.png"
    return None


def enqueue_generation(
    title: str,
    year: int | None,
    genres: list[str] | None,
    *,
    force: bool = False,
) -> dict:
    """Start (or reuse) an mflux generation for a title. Non-blocking.

    Returns {status, slug, poster_url?}. Safe to call repeatedly — it dedupes on
    an existing file or an in-flight job. Callable from other routers (e.g. the
    poster resolver auto-generating art for real movies with no cover).
    """
    title = (title or "").strip()
    if not title or not _mflux_available():
        return {"status": "unavailable"}
    slug = _slugify(title, year)
    out = _POSTERS_DIR / f"{slug}.png"
    reverted_dir = _POSTERS_DIR / "_reverted"
    if not force and reverted_dir.exists() and any(reverted_dir.glob(f"{slug}-*.png")):
        return {"status": "reverted", "slug": slug}
    if out.exists():
        _set_job(slug, "done", title=title, year=year)
        return {"status": "done", "slug": slug, "poster_url": f"/api/posters/file/{slug}.png"}
    if _jobs.get(slug, {}).get("status") in ("queued", "generating"):
        return {"status": _jobs[slug]["status"], "slug": slug}

    _POSTERS_DIR.mkdir(parents=True, exist_ok=True)
    gs = genres or []
    genre_text = ", ".join(gs[:3]) if gs else "drama"
    # Do NOT put the literal title in the prompt: FLUX renders those words as
    # garbled text on the poster. Describe only the genre/mood/era so the image
    # stays clean key art; the real title is shown in the UI caption.
    era_text = f", {year}s period setting" if year else ""
    prompt = (
        f"Cinematic key art for a {genre_text} film{era_text}: a dramatic "
        f"character-driven scene with moody cinematic lighting, painted "
        f"illustration style, striking film poster composition, depth and "
        f"atmosphere. No text, no words, no letters, no title, no typography."
    )
    _set_job(slug, "queued", title=title, year=year,
             started=time.time(), finished=None, error=None)
    asyncio.get_running_loop().create_task(_run_generation(slug, prompt))
    return {"status": "queued", "slug": slug}


@router.post("/api/posters/generate")
async def generate_poster(payload: PosterRequest) -> dict:
    if not _mflux_available():
        raise HTTPException(status_code=503, detail="mflux not installed")
    if not payload.title.strip():
        raise HTTPException(status_code=400, detail="Title required")
    return enqueue_generation(payload.title, payload.year, payload.genres, force=True)
