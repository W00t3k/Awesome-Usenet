#!/usr/bin/env python3
"""Daily health check for Awesome-Usenet (Majic Movie) and the services it needs.

Runs every check, writes data/health_report.json (also served at
/api/health-report), appends a line to data/health_history.log, and posts a
macOS notification (plus ntfy push if NTFY_TOPIC is set) when something is
broken, or when the set of problems changed since the last run.

Meant to run daily (e.g. from launchd or cron).
Manual run:  .venv/bin/python scripts/healthcheck.py [--quiet]
"""

from __future__ import annotations

import datetime
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import httpx

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "data" / "health_report.json"
HISTORY = ROOT / "data" / "health_history.log"
APP = "http://127.0.0.1:8443"
SAB_INI = Path.home() / "Library/Application Support/SABnzbd/sabnzbd.ini"
RADARR_XML = Path.home() / "Library/Application Support/Radarr/config.xml"
# Radarr warnings that are permanent noise, not breakage
RADARR_IGNORE = {"UpdateCheck", "AllowedHostsCheck"}
FALLBACK_WORDS = re.compile(r"fail|fallback|seed|using local|blocked|unable|error", re.I)
MIN_FREE_GB = 25

results: list[dict] = []


def env() -> dict[str, str]:
    out = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


E = env()
SECRETS = [v for k, v in E.items() if re.search(r"KEY|TOKEN|SECRET", k) and len(v) > 6]


def redact(text: str) -> str:
    text = str(text)
    for s in SECRETS:
        text = text.replace(s, "***")
    return re.sub(r"(apikey|api_key|token)=[^&\s'\"]+", r"\1=***", text, flags=re.I)


def record(area: str, name: str, status: str, detail: str) -> None:
    """status: ok | warn | fail"""
    results.append({"area": area, "name": name, "status": status, "detail": redact(detail)[:300]})


def check(area: str, name: str):
    """Decorator: run fn(); exceptions become a fail result."""
    def wrap(fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            record(area, name, "fail", f"{type(e).__name__}: {e}")
        return fn
    return wrap


client = httpx.Client(timeout=30.0, follow_redirects=True,
                      headers={"User-Agent": "majicmovie-healthcheck/1.0"})


# ── the app itself ────────────────────────────────────────────────────────────
@check("app", "Majic Movie web app")
def _():
    r = client.get(f"{APP}/")
    record("app", "Majic Movie web app", "ok" if r.status_code == 200 else "fail", f"HTTP {r.status_code}")


@check("app", "Agent swarm")
def _():
    agents = client.get(f"{APP}/api/recommendations", params={"limit": 5}, timeout=180).json()["agents"]
    bad = 0
    for a in agents:
        name, status, notes = a["agent"], a["status"], a.get("notes", "")
        if status == "skipped":
            continue  # not configured on purpose (plex, trakt)
        if status not in ("success", "cached"):  # cached = served from memory, fine
            record("agents", name, "fail", f"{status}: {notes}")
            bad += 1
        elif a.get("item_count", 0) == 0:
            record("agents", name, "warn", f"returned no movies. {notes}")
            bad += 1
        elif FALLBACK_WORDS.search(notes):
            record("agents", name, "warn", f"fell back to old data: {notes}")
            bad += 1
    ran = sum(1 for a in agents if a["status"] != "skipped")
    record("app", "Agent swarm", "ok" if not bad else "warn", f"{ran - bad}/{ran} agents healthy")


@check("app", "Release calendar")
def _():
    items = client.get(f"{APP}/api/release-calendar", timeout=180).json()["items"]
    today = datetime.date.today().isoformat()
    upcoming = sum(1 for i in items if i["release_date"] >= today)
    record("app", "Release calendar", "ok" if upcoming >= 20 else "warn", f"{upcoming} upcoming releases")


# ── AI ────────────────────────────────────────────────────────────────────────
@check("ai", "Movie AI answers")
def _():
    status = client.get(f"{APP}/api/chat/status").json()
    d = client.post(f"{APP}/api/chat", json={"message": "Reply with just the word OK."}, timeout=240).json()
    text = (d.get("response") or "").strip()
    broken = (not text) or "not found" in text.lower() or d.get("error")
    record("ai", "Movie AI answers", "fail" if broken else "ok",
           f"provider={status.get('provider')} reply={text[:60] or d.get('error')!r}")


@check("ai", "Web search (SearXNG)")
def _():
    base = E.get("SEARXNG_URL") or "http://127.0.0.1:8888"
    n = len(client.get(f"{base}/search", params={"q": "movie release dates", "format": "json"}).json().get("results", []))
    record("ai", "Web search (SearXNG)", "ok" if n else "fail", f"{n} results")


# ── keys and outside services ─────────────────────────────────────────────────
def newznab(name: str, base: str, key: str) -> None:
    if not (base and key):
        record("keys", name, "warn", "not configured")
        return
    base = base.rstrip("/")
    api = base if base.endswith("/api") else base + "/api"
    r = client.get(api, params={"t": "search", "q": "ubuntu", "limit": 5, "apikey": key})
    err = re.search(r'<error[^>]*description="([^"]+)"', r.text)
    if r.status_code != 200 or err:
        record("keys", name, "fail", err.group(1) if err else f"HTTP {r.status_code}")
    else:
        record("keys", name, "ok", f"search returned {r.text.count('<item>')} results")


@check("keys", "NZBGeek")
def _():
    newznab("NZBGeek", "https://api.nzbgeek.info", E.get("NZBGEEK_API_KEY", ""))


@check("keys", "DrunkenSlug")
def _():
    newznab("DrunkenSlug", E.get("DRUNKENSLUG_BASE_URL", ""), E.get("DRUNKENSLUG_API_KEY", ""))


@check("keys", "TMDB")
def _():
    key = E.get("TMDB_API_KEY", "")
    if key.startswith("eyJ"):
        r = client.get("https://api.themoviedb.org/3/configuration", headers={"Authorization": f"Bearer {key}"})
    else:
        r = client.get("https://api.themoviedb.org/3/configuration", params={"api_key": key})
    record("keys", "TMDB", "ok" if r.status_code == 200 else "fail", f"HTTP {r.status_code}")


@check("keys", "Groq")
def _():
    if E.get("LLM_PROVIDER") not in ("groq", "auto"):
        return  # not in use; the local model answers
    r = client.get("https://api.groq.com/openai/v1/models",
                   headers={"Authorization": f"Bearer {E.get('GROQ_API_KEY', '')}"})
    record("keys", "Groq", "ok" if r.status_code == 200 else "fail", f"HTTP {r.status_code}")


# ── downloader side ───────────────────────────────────────────────────────────
@check("downloads", "SABnzbd")
def _():
    ini = SAB_INI.read_text()
    key = re.search(r"^api_key = (\S+)", ini, re.M).group(1)
    host = re.search(r"^host = (\S+)", ini, re.M).group(1)
    port = re.search(r"^port = (\d+)", ini, re.M).group(1)
    base = f"http://{host}:{port}/api"
    st = client.get(base, params={"mode": "status", "output": "json", "apikey": key}).json()["status"]
    servers = st.get("servers", [])
    for s in servers:
        err = s.get("servererror")
        ok = s.get("serveractive") and not err
        record("downloads", f"News server {s.get('servername')}", "ok" if ok else "fail",
               err or f"active, {s.get('servertotalconn')} connections")
    if not servers:
        record("downloads", "News server", "fail", "SABnzbd has no news servers")
    hist = client.get(base, params={"mode": "history", "limit": 30, "output": "json", "apikey": key}).json()
    day_ago = datetime.datetime.now().timestamp() - 86400
    recent = [h for h in hist["history"]["slots"] if (h.get("completed") or 0) >= day_ago]
    failed = [h for h in recent if h.get("status") == "Failed"]
    record("downloads", "SABnzbd", "warn" if failed else "ok",
           f"{len(recent)} downloads in 24h, {len(failed)} failed"
           + (f": {failed[0]['name'][:60]} ({failed[0].get('fail_message', '')[:80]})" if failed else ""))


@check("downloads", "Radarr")
def _():
    key = ElementTree.parse(RADARR_XML).getroot().findtext("ApiKey")
    base = (E.get("RADARR_BASE_URL") or "http://127.0.0.1:7878").rstrip("/")
    issues = client.get(f"{base}/api/v3/health", headers={"X-Api-Key": key}).json()
    real = [i for i in issues if i.get("source") not in RADARR_IGNORE]
    worst = "fail" if any(i.get("type") == "error" for i in real) else "warn" if real else "ok"
    record("downloads", "Radarr", worst, "; ".join(i["message"] for i in real)[:300] or "no issues")


# ── machine ───────────────────────────────────────────────────────────────────
@check("system", "Disk space")
def _():
    free = shutil.disk_usage("/").free / 1e9
    record("system", "Disk space", "ok" if free >= MIN_FREE_GB else "warn", f"{free:.0f} GB free")


# ── report + alert ────────────────────────────────────────────────────────────
def notify(title: str, message: str) -> None:
    subprocess.run(["osascript", "-e", f"display notification {json.dumps(message)} "
                    f"with title {json.dumps(title)} sound name \"Basso\""], check=False)
    topic = E.get("NTFY_TOPIC")
    if topic:
        base = (E.get("NTFY_BASE_URL") or "https://ntfy.sh").rstrip("/")
        try:
            client.post(f"{base}/{topic}", content=message.encode(), headers={"Title": title})
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    quiet = "--quiet" in sys.argv
    problems = [r for r in results if r["status"] != "ok"]
    fails = [r for r in problems if r["status"] == "fail"]
    overall = "fail" if fails else "warn" if problems else "ok"
    previous = json.loads(REPORT.read_text()) if REPORT.exists() else {}
    prev_keys = {(p["area"], p["name"], p["status"]) for p in previous.get("problems", [])}
    now_keys = {(p["area"], p["name"], p["status"]) for p in problems}

    report = {"checked_at": datetime.datetime.now().isoformat(timespec="seconds"),
              "overall": overall, "problems": problems, "results": results}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=1))
    with HISTORY.open("a") as f:
        f.write(f"{report['checked_at']} {overall} "
                + ("; ".join(f"{p['name']}: {p['detail'][:80]}" for p in problems) or "all ok") + "\n")

    for r in results:
        mark = {"ok": "✓", "warn": "!", "fail": "✗"}[r["status"]]
        print(f"{mark} [{r['area']}] {r['name']}: {r['detail']}")

    if not quiet and (fails or now_keys != prev_keys):
        if problems:
            names = ", ".join(p["name"] for p in problems[:4]) + ("…" if len(problems) > 4 else "")
            notify("Majic Movie: " + ("something is broken" if fails else "needs a look"),
                   f"{len(problems)} problem(s): {names}")
        elif prev_keys:
            notify("Majic Movie: all fixed", "Every check passed.")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
