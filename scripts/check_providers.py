"""Check a known series, episode one and each advertised media option."""
import os
import argparse
import json
import sys
import time
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.providers import ProviderManager
from src.media import probe
from src import check_transport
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


@contextmanager
def provider_network(pid):
    """Stardima uses requests for both discovery and playback. Scope its proxy to one check."""
    proxy = os.environ.get("ANI_HEALTH_PROXY")
    if (proxy and pid in ("anime3rb", "anime_slayer")
            and os.environ.get("ANI_CHROMIUM_ROUTE") == "direct"):
        del os.environ["ANI_HEALTH_PROXY"]
        try:
            yield
        finally:
            os.environ["ANI_HEALTH_PROXY"] = proxy
        return
    if not proxy or pid not in ("stardima", "stardima_kids"):
        yield
        return
    keys = ("https_proxy", "http_proxy", "HTTPS_PROXY", "HTTP_PROXY")
    old = {key: os.environ.get(key) for key in keys}
    try:
        os.environ.update(dict.fromkeys(keys, proxy))
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_provider(config, previous):
    with provider_network(config["id"]), ExitStack() as stack:
        return _check_provider(config, previous, stack)


def _check_provider(config, previous, stack):
    start = time.monotonic()
    pid, query = config["id"], config["query"]
    result = dict(id=pid, name=config["name"], query=query,
                  category="Kids" if pid == "stardima_kids" else "Anime",
                  language=LANGUAGE.get(pid, "Arabic sub"), search_latency_ms=0,
                  stream_latency_ms=0, cdn_latency_ms=0, results_count=0,
                  servers_count=0, verified_count=0, qualities=[], checks=[],
                  stream_verified=False, tested_title="", tested_episode="",
                  is_runner_challenge=False, search_verified=False, episode_count=0)

    browser = check_transport.enabled() and pid in ("anime3rb", "anime_slayer", "hianime")
    result["route"] = "WARP" if (browser or pid.startswith("stardima")) and os.environ.get("ANI_HEALTH_PROXY") else "direct"
    result["transport"] = "curl_cffi Chrome" if browser else "provider default"

    def finish(status, message, reason=None):
        result["reason"] = reason or status
        last = previous.get("last_observation")
        if not last and previous.get("status") == "operational" and previous.get("checked_at"):
            last = {"status": previous["status"], "at": previous["checked_at"]}
        if not last and previous.get("last_success"):
            last = {"status": "operational", "at": previous["last_success"]}
        now = datetime.now(timezone.utc)
        if status != "unknown":
            last = {"status": status, "at": now.isoformat()}
        result["last_observation"] = last
        label = status.title()
        if status == "unknown":
            if result["verified_count"]:
                label = "Playback verified · partial check"
            else:
                label = "Verification unavailable"
                message += " This does not establish an outage."
        days, ratio = history(previous, status, now)
        result.update(checked_at=now.isoformat(), status=status, status_label=label, message=message,
                      diagnostic_note=message, total_latency_ms=elapsed(start),
                      history=days, uptime_30d_pct=ratio,
                      last_success=now.isoformat() if status == "operational" else previous.get("last_success"))
        return result

    try:
        if os.getenv("ANI_HEALTH_CHROMIUM") == "1" and pid in ("anime3rb", "anime_slayer"):
            from scripts.chromium_check import chromium_provider
            result["transport"] = "Playwright Chromium"
            provider = stack.enter_context(chromium_provider(pid))
        else:
            provider = ProviderManager.get_provider(pid)
        # Test a second exact series if the first search is empty or ambiguous.
        alternate = "looney tunes cartoons" if pid == "stardima_kids" else "one piece"
        result["search_attempts"] = []
        title = None
        for term in (query, alternate):
            hits = provider.search_anime(term)
            title = resolve(term, hits)
            api = getattr(provider, "api", provider)
            error = getattr(api, "search_error", None)
            if pid.startswith("stardima"):
                error = getattr(provider.client, "last_error", None)
            error = error if isinstance(error, str) and not hits else None
            result["search_attempts"].append(dict(query=term, count=len(hits), error=error))
            result.update(search_latency_ms=elapsed(start), results_count=len(hits), query=term)
            if title:
                break
            if error == "Cloudflare challenge":
                result["is_runner_challenge"] = True
                return finish("unknown", "Cloudflare challenged the monitoring request. Playback untested.", "challenge")
            if error == "HTTP 429":
                return finish("unknown", "Search rate limited (HTTP 429). Playback untested.", "rate_limited")
            if error in ("HTTP 401", "HTTP 403"):
                return finish("unknown", f"The monitoring request was denied ({error}). Playback untested.", "search_denied")
        if not title:
            if any(a["count"] for a in result["search_attempts"]):
                return finish("unknown", "Neither sample returned a unique exact match.")
            reason = error or "no matching results"
            return finish("unknown", f"Search inconclusive ({reason}). Playback untested.")
        result.update(tested_title=title.title_en, search_verified=True)
        episodes = provider.get_episodes(title.id)
        result["episode_count"] = len(episodes)
        episode = next((e for e in episodes if str(e.number) in ("1", "1.0", "01")), None)
        if not episode:
            return finish("unknown", "The checker could not locate episode 1.", "episode_missing")
        result["tested_episode"] = "Ep 1"
        t = time.monotonic()
        data = provider.get_streaming_servers(title.id, episode.number, title.type) or {}
        options = data.get("Qualities") or []
        result.update(servers_count=len(options), stream_latency_ms=elapsed(t),
                      qualities=[q.name for q in options])
        if not options:
            return finish("unknown", "The checker found no media options.", "extraction")
        t = time.monotonic()
        for q in options:
            url = q.direct_url or (data.get("CurrentEpisode") or {}).get(q.server_key)
            if browser:
                if pid == "anime3rb":
                    session = provider.api._get_session()
                elif pid == "anime_slayer":
                    session = provider._get_session()
                else:
                    session = provider.session
                state = probe(url, q.headers, session=session)
            else:
                state = probe(url, q.headers)
            result["checks"].append(dict(name=q.name, result=state))
            result["verified_count"] += int(state == "verified")
        count = result["verified_count"]
        result.update(cdn_latency_ms=elapsed(t), stream_verified=count > 0)
        states = {c["result"] for c in result["checks"]}
        uncertain = states - {"verified", "HTTP 404", "HTTP 410", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504"}
        if uncertain:
            if "HTTP 429" in states:
                reason = "rate_limited"
            elif states & {"HTTP 401", "HTTP 403"}:
                reason = "media_denied"
            elif states & {"invalid URL", "empty playlist", "unrecognized media", "playlist depth exceeded"}:
                reason = "invalid_media"
            else:
                reason = "transport"
            return finish("unknown", f"The checker verified {count}/{len(options)} media options. "
                          "It could not confirm the remaining results.", reason)
        if count == 0 and previous.get("reason") == "media_unavailable" and previous.get("status") in ("degraded", "outage") and previous.get("checks") and previous.get("verified_count") == 0:
            return finish("outage", "No verified media in consecutive checks.", "media_unavailable")
        return finish("operational" if count == len(options) else "degraded",
                      f"{count}/{len(options)} media options verified.", "media_unavailable" if not count else None)
    except Exception as exc:
        return finish("unknown", f"Check incomplete ({type(exc).__name__}).")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "status.json")
    parser.add_argument("--source", choices=["github", "local"], default="local")
    args = parser.parse_args()
    target = args.output
    previous = json.loads(target.read_text(encoding="utf8")) if target.exists() else {}
    old = {p["id"]: p for p in previous.get("providers", [])} if previous.get("schema") == 2 else {}
    results = []
    for config in PROVIDERS_TO_TEST:
        r = check_provider(config, old.get(config["id"], {}))
        print(r["id"], r["route"], r["status"], r["message"], flush=True)
        results.append(r)
        if os.getenv("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as summary:
                summary.write(f"- **{r['id']}** {r['status']} ({r['reason']}) · "
                              f"{r['verified_count']}/{r['servers_count']} verified · {r['route']}\n")
    states = {r["status"] for r in results}
    playable = sum(bool(r["stream_verified"]) for r in results)
    summary = f"Playback verified for {playable} of {len(results)} providers"
    if "unknown" in states:
        summary += " · Some checks inconclusive"
    status = ("operational" if states == {"operational"} else
              "major_outage" if "outage" in states else
              "degraded" if "degraded" in states else "unknown")
    payload = dict(schema=2, source=args.source, status=status,
                   status_headline={"operational": "All sampled streams verified",
                                    "major_outage": "Repeated media failures",
                                    "unknown": summary,
                                    "degraded": "Some checks failed or are incomplete"}[status],
                   status_description="One sample episode per provider.",
                   last_updated=datetime.now(timezone.utc).isoformat(),
                   check_interval_seconds=1800, providers_count=len(results), providers=results)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    temp.replace(target)


if __name__ == "__main__":
    main()
