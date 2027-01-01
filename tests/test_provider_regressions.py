from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch

import pytest

from scripts import check_providers as health
from src import media
from src.models import AnimeResult, QualityOption
from src.providers import ProviderManager, AnimeSlayerProvider
from src.search import ranked, resolve, search_all


@pytest.mark.parametrize("query,titles,expected", [
    ("naruto", ["Boruto: Naruto Next Generations", "Naruto"], ["Naruto", "Boruto: Naruto Next Generations"]),
    ("نَـارُوتُو", ["Daigunder", "Naruto"], ["Naruto"]),
    ("death note", ["Death Parade", "Death Note", "Daigunder"], ["Death Note"]),
    ("one piece", ["Transformers One", "One Piece"], ["One Piece"]),
    ("tom and jerry", ["Bill and Tony", "Tom and Jerry Tales"], ["Tom and Jerry Tales"]),
    ("naruto", ["Looney Tunes Cartoons", "Bartok the Magnificent"], []),
])
def test_relevance(query, titles, expected):
    hits = [AnimeResult(str(i), name) for i, name in enumerate(titles)]
    assert [a.title_en for a in ranked(query, hits + hits)] == expected


def test_exact_or_no_automatic_resolution():
    hits = [AnimeResult("2107", "Boruto: Naruto Next Generations"), AnimeResult("2010", "Naruto")]
    assert resolve("naruto", hits).id == "2010"
    assert resolve("naruto", hits[:1]) is None
    assert resolve("naruto", hits + [AnimeResult("2", "Naruto")]) is None


def test_slug_fractional_and_missing_episode():
    p = AnimeSlayerProvider()
    p.search_anime = Mock(return_value=[AnimeResult("2107", "Boruto"), AnimeResult("2010", "Naruto")])
    p._api_get = Mock(return_value={"response": {"anime_name": "Naruto", "episodes": [
        {"episode_number": n} for n in ("12", "12.5", "invalid", "0")
    ]}})
    assert p.get_anime_details("naruto").id == "2010"
    assert [ep.number for ep in p.get_episodes("naruto")] == ["0", "12", "12.5"]
    p.get_episode_streams = Mock(return_value=[])
    assert p.get_streaming_servers("2010", "212") is None
    p.get_episode_streams.assert_not_called()
    p.get_streaming_servers("2010", "12.5")
    assert p.get_episode_streams.call_args.args[0].number == "12.5"


def test_empty_search_cannot_invent_success(monkeypatch):
    p = Mock()
    p.search_anime.return_value = []
    monkeypatch.setattr(ProviderManager, "get_provider", lambda pid: p)
    r = health.check_provider(health.PROVIDERS_TO_TEST[0], {"stream_verified": True})
    assert r["status"] == "unknown"
    assert not r["stream_verified"] and r["results_count"] == r["servers_count"] == 0
    assert r["uptime_30d_pct"] is None
    assert {p["id"] for p in health.PROVIDERS_TO_TEST} == {p["id"] for p in ProviderManager.list_providers()}


def test_history_uses_only_conclusive_observations():
    now = datetime.now(timezone.utc)
    old = {}
    for state in ("operational", "degraded", "unknown"):
        old["history"], ratio = health.history(old, state, now)
    assert ratio == 50
    assert health.history(old, "unknown", now + timedelta(days=30))[1] is None


def test_media_and_backup():
    assert media.identify(b"<!DOCTYPE html>") is None
    assert media.identify(b"\0\0\0 ftypisom") == "mp4"
    a, b = [QualityOption(x, direct_url="https://example.org/" + x) for x in ("dead", "backup")]
    with patch("src.media.probe", side_effect=["HTTP 404", "verified"]):
        assert media.playable(a, {"Qualities": [a, b]}).name == "backup"


def test_hls_must_reach_media():
    def reply(data):
        obj = Mock(status_code=200, url="https://example.org/main.m3u8")
        obj.iter_content.return_value = iter([data])
        obj.__enter__ = Mock(return_value=obj)
        obj.__exit__ = Mock(return_value=False)
        return obj
    with patch("src.media.requests.get", side_effect=[
            reply(b"#EXTM3U\nstream.ts\n"), reply(b"<html>login</html>")]) as get:
        assert media.probe("https://example.org/main.m3u8") == "unrecognized media"
        assert get.call_args.args[0] == "https://example.org/stream.ts"


def test_all_providers_keep_separate_ids():
    m = Mock()
    m.list_providers.return_value = [{"id": "a"}, {"id": "b"}]
    m.get_provider.return_value.search_anime.return_value = [AnimeResult("1", "Naruto")]
    hits, errors = search_all("naruto", m)
    assert [h[1] for h in hits] == ["a", "b"]
    assert not errors


def test_denied_search_is_not_an_empty_catalog(monkeypatch):
    p = Mock()
    p.api.search_error = "HTTP 403"
    p.search_anime.return_value = []
    monkeypatch.setattr(ProviderManager, "get_provider", lambda pid: p)
    result = health.check_provider(health.PROVIDERS_TO_TEST[0], {})
    assert result["status"] == "unknown" and "403" in result["message"]
    assert result["uptime_30d_pct"] is None
    p.search_anime.assert_called_once_with("naruto")
    p.get_episodes.assert_not_called()


def test_secondary_title_must_pass_playback(monkeypatch):
    p = Mock()
    p.search_anime.side_effect = [[], [AnimeResult("22", "One Piece")]]
    p.get_episodes.return_value = [Mock(number="1")]
    p.get_streaming_servers.return_value = {"Qualities": [QualityOption("Auto", direct_url="https://example.org/v")]}
    monkeypatch.setattr(ProviderManager, "get_provider", lambda pid: p)
    monkeypatch.setattr(health, "probe", lambda url, headers: "verified")
    result = health.check_provider(health.PROVIDERS_TO_TEST[0], {})
    assert result["status"] == "operational"
    assert result["tested_title"] == "One Piece"
    assert len(result["search_attempts"]) == 2
    p.get_episodes.assert_called_once_with("22")


def test_denial_requires_challenge_signal():
    from src.check_transport import denial
    assert denial(Mock(status_code=403, headers={"cf-ray": "abc"})) == "HTTP 403"
    assert denial(Mock(status_code=403, headers={"cf-mitigated": "challenge"})) == "Cloudflare challenge"


def test_proxy_scope_restored(monkeypatch):
    import os
    monkeypatch.setenv("ANI_HEALTH_PROXY", "socks5h://127.0.0.1:40000")
    monkeypatch.setenv("HTTPS_PROXY", "original")
    with health.provider_network("stardima"):
        assert os.environ["HTTPS_PROXY"] == os.environ["ANI_HEALTH_PROXY"]
    assert os.environ["HTTPS_PROXY"] == "original"


class FakeLocator:
    def __init__(self, box):
        self.first = self
        self._box = box

    def count(self):
        return 1 if self._box else 0

    def bounding_box(self):
        return self._box


class FakeMouse:
    def __init__(self):
        self.moves = []
        self.clicks = []

    def move(self, x, y, steps=1):
        self.moves.append((x, y, steps))

    def click(self, x, y):
        self.clicks.append((x, y))


class FakePage:
    def __init__(self, fetch_results=None, box=None):
        self.goto_calls = []
        self.fetch_calls = []
        self.fetch_results = list(fetch_results or [])
        self.wait_calls = 0
        self.frames = []
        self.mouse = FakeMouse()
        self.box = box
        self.goto_response = None
        self.titles = []

    def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        return self.goto_response

    def locator(self, selector):
        return FakeLocator(self.box)

    def title(self):
        return self.titles.pop(0) if self.titles else "Anime3rb"

    def content(self):
        return "<html>real page</html>"

    def evaluate(self, script, arg):
        self.fetch_calls.append(arg)
        if self.fetch_results:
            return self.fetch_results.pop(0)
        return {"status_code": 200, "headers": {"content-type": "application/json"},
                "text": '{"response":[]}'}

    def wait_for_timeout(self, milliseconds):
        self.wait_calls += 1


def test_chromium_uses_original_denial_and_stops(monkeypatch):
    from scripts.chromium_check import ChromiumSession
    monkeypatch.setenv("ANI_CHROMIUM_CHALLENGE_SECONDS", "0")
    challenge = {"status_code": 403, "headers": {"cf-mitigated": "challenge"},
                 "text": "Just a moment... _cf_chl_opt"}
    page = FakePage(fetch_results=[dict(challenge), dict(challenge)])
    with ChromiumSession(page, "https://anime3rb.com") as client:
        response = client.get("https://anime3rb.com/")
        assert response.status_code == 403
        assert client.get("https://anime3rb.com/titles") is response
    assert page.goto_calls == ["https://anime3rb.com/"]
    assert len(page.fetch_calls) == 1
    assert page.wait_calls == 0


def test_chromium_scopes_catalog_requests_and_encodes_parameters():
    from scripts.chromium_check import ChromiumSession
    page = FakePage()
    with ChromiumSession(page, "https://anslayer.com") as client:
        result = client.get("https://anslayer.com/catalog", params={"q": "a & b"})
        assert page.goto_calls == ["https://anslayer.com/"]
        assert page.fetch_calls[0]["url"] == "https://anslayer.com/catalog?q=a+%26+b"
        assert result.json() == {"response": []}
        with patch("src.check_transport.BrowserSession.request") as other:
            client.get("https://example.org/video")
            other.assert_called_once()
    assert len(page.fetch_calls) == 1


def test_chromium_waits_for_challenge_to_clear(monkeypatch):
    from scripts.chromium_check import ChromiumSession
    monkeypatch.setenv("ANI_CHROMIUM_CHALLENGE_SECONDS", "5")
    challenge = {"status_code": 403, "headers": {},
                 "text": "<title>Just a moment...</title> _cf_chl_opt"}
    verified = {"status_code": 200, "headers": {"content-type": "application/json"}, "text": '{"ok":true}'}
    page = FakePage(fetch_results=[dict(challenge), dict(challenge), verified])
    with ChromiumSession(page, "https://anime3rb.com") as client:
        response = client.get("https://anime3rb.com/titles", params={"q": "naruto"})
        assert response.status_code == 200 and response.json() == {"ok": True}
    assert page.wait_calls == 2
    assert len(page.fetch_calls) == 3
    assert page.fetch_calls[0]["url"] == "https://anime3rb.com/titles?q=naruto"


def test_chromium_clicks_turnstile_checkbox(monkeypatch):
    from scripts.chromium_check import ChromiumSession
    monkeypatch.setenv("ANI_CHROMIUM_CHALLENGE_SECONDS", "5")
    challenge = {"status_code": 403, "headers": {"cf-mitigated": "challenge"}, "text": ""}
    verified = {"status_code": 200, "headers": {}, "text": "ok"}
    page = FakePage(fetch_results=[dict(challenge), verified],
                    box={"x": 272, "y": 304, "width": 300, "height": 65})
    with ChromiumSession(page, "https://anime3rb.com") as client:
        assert client.get("https://anime3rb.com/titles").status_code == 200
    assert page.mouse.clicks == [(289.0, 334.0)]


def test_chromium_clears_homepage_challenge_before_requests(monkeypatch):
    from scripts.chromium_check import ChromiumSession
    monkeypatch.setenv("ANI_CHROMIUM_CHALLENGE_SECONDS", "5")
    page = FakePage(fetch_results=[{"status_code": 200, "headers": {}, "text": "ok"}],
                    box={"x": 272, "y": 304, "width": 300, "height": 65})
    page.goto_response = Mock(status=403, headers={"cf-mitigated": "challenge"})
    page.titles = ["Just a moment...", "Just a moment...", "Anime3rb"]
    with ChromiumSession(page, "https://anime3rb.com") as client:
        assert client.get("https://anime3rb.com/titles").status_code == 200
    assert len(page.mouse.clicks) >= 1
    assert page.wait_calls >= 3
    assert page.fetch_calls[0]["url"] == "https://anime3rb.com/titles"


def test_chromium_direct_comparison_keeps_other_providers_on_warp(monkeypatch):
    import os
    proxy = "socks5h://127.0.0.1:40000"
    monkeypatch.setenv("ANI_HEALTH_PROXY", proxy)
    monkeypatch.setenv("ANI_CHROMIUM_ROUTE", "direct")
    for pid in ("anime3rb", "anime_slayer"):
        with health.provider_network(pid):
            assert "ANI_HEALTH_PROXY" not in os.environ
    with health.provider_network("hianime"):
        assert os.environ["ANI_HEALTH_PROXY"] == proxy


@pytest.mark.parametrize("error,reason", [
    ("HTTP 429", "rate_limited"), ("HTTP 403", "search_denied"), ("Cloudflare challenge", "challenge")
])
def test_denial_category_is_inconclusive(monkeypatch, error, reason):
    provider = Mock()
    provider.api.search_error = error
    provider.search_anime.return_value = []
    monkeypatch.setattr(ProviderManager, "get_provider", lambda pid: provider)
    result = health.check_provider(health.PROVIDERS_TO_TEST[0], {})
    assert result["reason"] == reason
    assert result["status"] == "unknown"
    assert result["status_label"] == "Verification unavailable"
    assert result["uptime_30d_pct"] is None
    assert not result["stream_verified"]

def test_denial_preserves_verified_observation(monkeypatch):
    provider = Mock()
    provider.api.search_error = "HTTP 403"
    provider.search_anime.return_value = []
    monkeypatch.setattr(ProviderManager, "get_provider", lambda pid: provider)
    previous = {"status": "operational", "stream_verified": True, "checked_at": "2026-12-01T12:00:00Z"}
    for _ in range(2):
        previous = health.check_provider(health.PROVIDERS_TO_TEST[0], previous)
        assert previous["status"] == "unknown"
        assert previous["last_observation"] == {"status": "operational", "at": "2026-12-01T12:00:00Z"}
        assert previous["uptime_30d_pct"] is None


@pytest.mark.parametrize("state", ["HTTP 403", "HTTP 429", "ReadTimeout", "unrecognized media"])
def test_inconclusive_media_is_not_downtime(monkeypatch, state):
    provider = Mock()
    provider.search_anime.return_value = [AnimeResult("42", "Naruto")]
    provider.get_episodes.return_value = [Mock(number="1")]
    provider.get_streaming_servers.return_value = {"Qualities": [
        QualityOption("HD", direct_url="https://example.invalid/1"),
        QualityOption("SD", direct_url="https://example.invalid/2"),
    ]}
    monkeypatch.setattr(ProviderManager, "get_provider", lambda pid: provider)
    monkeypatch.setattr(health, "probe", Mock(side_effect=["verified", state]))
    result = health.check_provider(health.PROVIDERS_TO_TEST[0], {})
    assert result["status"] == "unknown"
    assert result["verified_count"] == 1
    assert result["uptime_30d_pct"] is None
