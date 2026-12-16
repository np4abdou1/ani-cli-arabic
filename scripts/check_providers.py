"""Check a known series, episode one and each advertised media option."""
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.providers import ProviderManager
from src.media import probe
from src.search import resolve

LANGUAGE = {"hianime": "English", "stardima": "Arabic dub", "stardima_kids": "Arabic dub"}
PROVIDERS_TO_TEST = [
    {**meta, "query": "tom and jerry tales" if meta["id"] == "stardima_kids" else "naruto"}
    for meta in ProviderManager.list_providers()
]


def elapsed(start):
    return round(1000 * (time.monotonic() - start))


def history(previous, status, now):
    """Discard legacy synthetic entries and age out samples by UTC date."""
    today = now.date()
    cutoff = (today - timedelta(days=29)).isoformat()
    days = {d["date"]: d.copy() for d in previous.get("history", [])
            if "samples" in d and cutoff <= d["date"] <= today.isoformat()}
    day = days.setdefault(today.isoformat(), dict(date=today.isoformat(), samples=0,
                           successes=0, incidents=0, unknown=0))
    if status in ("unknown", "blocked"):
        day["unknown"] += 1
    else:
        day["samples"] += 1
        day["successes"] += int(status == "operational")
        day["incidents"] += int(status != "operational")
    day["uptime_pct"] = round(day["successes"] * 100 / day["samples"], 2) if day["samples"] else None
    day["status"] = ("degraded" if day["incidents"] else
                     "operational" if day["samples"] else "unknown")
    total = sum(d["samples"] for d in days.values())
    ratio = round(sum(d["successes"] for d in days.values()) * 100 / total, 2) if total else None
    return [days[k] for k in sorted(days)], ratio


def check_provider(config, previous):
    start = time.monotonic()
    pid, query = config["id"], config["query"]
    result = dict(id=pid, name=config["name"], query=query,
                  category="Kids" if pid == "stardima_kids" else "Anime",
                  language=LANGUAGE.get(pid, "Arabic sub"), search_latency_ms=0,
                  stream_latency_ms=0, cdn_latency_ms=0, results_count=0,
                  servers_count=0, verified_count=0, qualities=[], checks=[],
                  stream_verified=False, tested_title="", tested_episode="",
                  is_runner_challenge=False, search_verified=False, episode_count=0)

    def finish(status, message):
        now = datetime.now(timezone.utc)
        days, ratio = history(previous, status, now)
        result.update(status=status, status_label=status.title(), message=message,
                      diagnostic_note=message, total_latency_ms=elapsed(start),
                      history=days, uptime_30d_pct=ratio,
                      last_success=now.isoformat() if status == "operational" else previous.get("last_success"))
        return result

    try:
        provider = ProviderManager.get_provider(pid)
        hits = provider.search_anime(query)
        result.update(search_latency_ms=elapsed(start), results_count=len(hits))
        if not hits:
            return finish("unknown", "Search returned no results. Playback was not tested.")
        title = resolve(query, hits)
        if not title:
            return finish("degraded", "No unique exact match for the sample title.")
        result.update(tested_title=title.title_en, search_verified=True)
        episodes = provider.get_episodes(title.id)
        result["episode_count"] = len(episodes)
        episode = next((e for e in episodes if str(e.number) in ("1", "1.0", "01")), None)
        if not episode:
            return finish("degraded", "Episode 1 unavailable.")
        result["tested_episode"] = "Ep 1"
        t = time.monotonic()
        data = provider.get_streaming_servers(title.id, episode.number, title.type) or {}
        options = data.get("Qualities") or []
        result.update(servers_count=len(options), stream_latency_ms=elapsed(t),
                      qualities=[q.name for q in options])
        if not options:
            return finish("degraded", "No media options returned.")
        t = time.monotonic()
        for q in options:
            url = q.direct_url or (data.get("CurrentEpisode") or {}).get(q.server_key)
            state = probe(url, q.headers)
            result["checks"].append(dict(name=q.name, result=state))
            result["verified_count"] += int(state == "verified")
        count = result["verified_count"]
        result.update(cdn_latency_ms=elapsed(t), stream_verified=count > 0)
        if count == 0 and all(c["result"] in ("HTTP 403", "HTTP 429") for c in result["checks"]):
            return finish("blocked", "Media requests denied from this runner.")
        if count == 0 and previous.get("status") in ("degraded", "outage") and previous.get("checks") and previous.get("verified_count") == 0:
            return finish("outage", "No verified media in consecutive checks.")
        return finish("operational" if count == len(options) else "degraded",
                      f"{count}/{len(options)} media options verified.")
    except Exception as exc:
        return finish("unknown", f"Check incomplete ({type(exc).__name__}).")


def main():
    target = ROOT / "status.json"
    previous = json.loads(target.read_text(encoding="utf8")) if target.exists() else {}
    old = {p["id"]: p for p in previous.get("providers", [])} if previous.get("schema") == 2 else {}
    results = []
    for config in PROVIDERS_TO_TEST:
        r = check_provider(config, old.get(config["id"], {}))
        print(r["id"], r["status"], r["message"], flush=True)
        results.append(r)
    states = {r["status"] for r in results}
    status = ("operational" if states == {"operational"} else
              "major_outage" if "outage" in states else
              "unknown" if states <= {"unknown", "blocked"} else "degraded")
    payload = dict(schema=2, status=status,
                   status_headline={"operational": "All sampled streams verified",
                                    "major_outage": "Repeated media failures",
                                    "unknown": "Checks unavailable",
                                    "degraded": "Some checks failed or are incomplete"}[status],
                   status_description="One sample episode per provider.",
                   last_updated=datetime.now(timezone.utc).isoformat(),
                   check_interval_seconds=1800, providers_count=len(results), providers=results)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
