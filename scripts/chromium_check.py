"""First-party browser requests for the hosted health checker.

The browser visits the provider origin once and then performs catalogue calls
as same-origin fetches. A challenge page is only solved when a fetch itself is
challenged. External media stays on the bounded range reader. Browser cookies
stay in an ephemeral context.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
import re
import sys
import time
from urllib.parse import urlencode, urlsplit

from src.check_transport import BrowserSession, denial

CHALLENGE_MARKERS = (
    "_cf_chl_opt",
    "/cdn-cgi/challenge-platform",
    "just a moment",
)
ALLOWED_HEADERS = ("client-id", "client-secret", "accept", "content-type",
                   "x-livewire", "x-csrf-token", "x-requested-with")
EGRESS_PROFILES = {
    "AE": ("ar-AE", "Asia/Dubai"), "AR": ("es-AR", "America/Argentina/Buenos_Aires"),
    "AT": ("de-AT", "Europe/Vienna"), "AU": ("en-AU", "Australia/Sydney"),
    "BE": ("nl-BE", "Europe/Brussels"), "BR": ("pt-BR", "America/Sao_Paulo"),
    "CA": ("en-CA", "America/Toronto"), "CH": ("de-CH", "Europe/Zurich"),
    "CZ": ("cs-CZ", "Europe/Prague"), "DE": ("de-DE", "Europe/Berlin"),
    "DK": ("da-DK", "Europe/Copenhagen"), "EG": ("ar-EG", "Africa/Cairo"),
    "ES": ("es-ES", "Europe/Madrid"), "FI": ("fi-FI", "Europe/Helsinki"),
    "FR": ("fr-FR", "Europe/Paris"), "GB": ("en-GB", "Europe/London"),
    "HK": ("zh-HK", "Asia/Hong_Kong"), "ID": ("id-ID", "Asia/Jakarta"),
    "IE": ("en-IE", "Europe/Dublin"), "IL": ("he-IL", "Asia/Jerusalem"),
    "IN": ("en-IN", "Asia/Kolkata"), "IT": ("it-IT", "Europe/Rome"),
    "JP": ("ja-JP", "Asia/Tokyo"), "KR": ("ko-KR", "Asia/Seoul"),
    "MX": ("es-MX", "America/Mexico_City"), "MY": ("ms-MY", "Asia/Kuala_Lumpur"),
    "NL": ("nl-NL", "Europe/Amsterdam"), "NO": ("nb-NO", "Europe/Oslo"),
    "NZ": ("en-NZ", "Pacific/Auckland"), "PH": ("en-PH", "Asia/Manila"),
    "PL": ("pl-PL", "Europe/Warsaw"), "PT": ("pt-PT", "Europe/Lisbon"),
    "RO": ("ro-RO", "Europe/Bucharest"), "SA": ("ar-SA", "Asia/Riyadh"),
    "SE": ("sv-SE", "Europe/Stockholm"), "SG": ("en-SG", "Asia/Singapore"),
    "TH": ("th-TH", "Asia/Bangkok"), "TR": ("tr-TR", "Europe/Istanbul"),
    "US": ("en-US", "America/New_York"), "VN": ("vi-VN", "Asia/Ho_Chi_Minh"),
}
US_TIMEZONES = {
    "SJC": "America/Los_Angeles", "LAX": "America/Los_Angeles", "SEA": "America/Los_Angeles",
    "PDX": "America/Los_Angeles", "SMF": "America/Los_Angeles", "LAS": "America/Los_Angeles",
    "PHX": "America/Phoenix", "SLC": "America/Denver", "DEN": "America/Denver",
    "ORD": "America/Chicago", "DFW": "America/Chicago", "IAH": "America/Chicago",
    "MSP": "America/Chicago", "DTW": "America/Chicago", "AUS": "America/Chicago",
    "ATL": "America/New_York", "MIA": "America/New_York", "IAD": "America/New_York",
    "EWR": "America/New_York", "JFK": "America/New_York", "BOS": "America/New_York",
    "PHL": "America/New_York", "CLT": "America/New_York", "MCO": "America/New_York",
    "HNL": "Pacific/Honolulu", "ANC": "America/Anchorage",
}
_profiles = {}
STEALTH_SCRIPT = """
Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => false });
"""
FETCH_SCRIPT = """async ({method, url, headers, body}) => {
    if (new URL(url, location.href).origin !== location.origin) throw Error('Unexpected origin');
    const response = await fetch(url, {
        method, headers, body: body === null ? undefined : body,
        credentials: 'same-origin', redirect: 'follow', cache: 'no-store',
        signal: AbortSignal.timeout(20000),
    });
    return {
        status_code: response.status,
        headers: Object.fromEntries(response.headers),
        text: await response.text(),
    };
}"""


@dataclass
class BrowserResponse:
    status_code: int
    headers: dict
    text: str
    cookies: dict = field(default_factory=dict)

    def json(self):
        return json.loads(self.text)


def challenge_response(response):
    """Detect an interstitial or a fetch rejected by Cloudflare's challenge."""
    if response is None:
        return False
    headers = getattr(response, "headers", None)
    headers = headers if isinstance(headers, dict) else {}
    if str(headers.get("cf-mitigated", "")).lower() == "challenge":
        return True
    if getattr(response, "status_code", None) not in (403, 503):
        return False
    body = getattr(response, "text", "")
    if not isinstance(body, str) or not body:
        return False
    lower = body[:20000].lower()
    return any(marker in lower for marker in CHALLENGE_MARKERS)


def _egress_profile(proxy):
    key = proxy or ""
    if key in _profiles:
        return _profiles[key]
    locale, zone = "en-US", "UTC"
    try:
        from curl_cffi import requests as curl_requests
        options = {"timeout": 6, "impersonate": "chrome"}
        if proxy:
            options["proxy"] = proxy
        trace = curl_requests.get("https://www.cloudflare.com/cdn-cgi/trace", **options).text
        fields = dict(line.split("=", 1) for line in trace.splitlines() if "=" in line)
        locale, zone = EGRESS_PROFILES.get(fields.get("loc", ""), (locale, zone))
        if fields.get("loc") == "US":
            zone = US_TIMEZONES.get(fields.get("colo", ""), zone)
    except Exception:
        pass
    _profiles[key] = (locale, zone)
    return locale, zone


def _default_headless():
    if sys.platform == "darwin":
        return "0"
    if os.name == "nt":
        return "1"
    return "0" if os.getenv("DISPLAY") else "1"


class ChromiumSession(BrowserSession):
    def __init__(self, page, origin):
        super().__init__(timeout=15)
        self.page = page
        self.origin = origin
        self.denied = None
        self._open = False
        try:
            self.challenge_seconds = float(os.environ.get("ANI_CHROMIUM_CHALLENGE_SECONDS", "60"))
        except ValueError:
            self.challenge_seconds = 60.0

    def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        if (f"{parsed.scheme}://{parsed.netloc}" != self.origin and method == "GET"
                and parsed.netloc == "video.vid3rb.com" and "/player/" in parsed.path
                and not parsed.path.rstrip("/").endswith("/sources")
                and not kwargs.get("stream")):
            return self._player_request(url)
        if (f"{parsed.scheme}://{parsed.netloc}" != self.origin or kwargs.get("stream")
                or method not in ("GET", "POST")):
            return super().request(method, url, **kwargs)
        if self.denied is not None:
            return self.denied
        if kwargs.get("params"):
            url += ("&" if parsed.query else "?") + urlencode(kwargs["params"], doseq=True)
        if not self._open:
            self._open_origin()
        response = self._fetch(method, url, kwargs)
        if os.getenv("ANI_CHROMIUM_DEBUG") == "1" and response.status_code >= 400:
            print(f"Chromium {self.origin} {method} diagnostic {_diagnostic(response)}", flush=True)
        if challenge_response(response):
            response = self._retry_challenge(method, url, kwargs, response)
        category = denial(response)
        if category is None and challenge_response(response):
            category = "Cloudflare challenge"
        print(f"Chromium {self.origin} {method} HTTP {response.status_code} {category or ''}", flush=True)
        if category:
            self.denied = response
        return response

    def _player_request(self, url):
        """Load a protected player page in a real tab and capture its sources XHR."""
        debug = os.getenv("ANI_CHROMIUM_DEBUG") == "1"
        found = []
        aux = self.page.context.new_page()

        def on_response(response):
            try:
                if "/sources" in response.url and "/player/" in response.url:
                    found.append(response)
            except Exception:
                pass

        aux.on("response", on_response)
        try:
            try:
                aux.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:
                if debug:
                    print(f"Chromium player open failed ({type(exc).__name__})", flush=True)
            deadline = time.monotonic() + self.challenge_seconds
            last_click = 0.0
            inline = None
            while time.monotonic() < deadline:
                if found:
                    break
                try:
                    html = aux.content() or ""
                    if re.search(r"video_sources\s*=\s*\[\s*\{", html):
                        inline = html
                        break
                except Exception:
                    pass
                if time.monotonic() - last_click >= 4:
                    if self._click_turnstile(aux):
                        last_click = time.monotonic()
                aux.wait_for_timeout(1200)
            response = None
            for item in reversed(found):
                try:
                    text = item.text()
                except Exception:
                    continue
                if item.status == 200 and text:
                    response = BrowserResponse(200, {"content-type": "application/json"}, text)
                    break
            if debug:
                status = getattr(found[-1], "status", None) if found else None
                print(f"Chromium player sources status={status} captured={len(found)} inline={bool(inline)}", flush=True)
            if response:
                return response
            if inline:
                return BrowserResponse(200, {"content-type": "text/html"}, inline)
            try:
                fallback = aux.content() or ""
            except Exception:
                fallback = ""
            return BrowserResponse(200, {"content-type": "text/html"}, fallback) if fallback else BrowserResponse(403, {}, "")
        finally:
            try:
                aux.close()
            except Exception:
                pass

    def _open_origin(self):
        self._open = True
        try:
            response = self.page.goto(self.origin + "/", wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            print(f"Chromium {self.origin} open failed ({type(exc).__name__})", flush=True)
            return
        headers = getattr(response, "headers", None)
        headers = headers if isinstance(headers, dict) else {}
        if os.getenv("ANI_CHROMIUM_DEBUG") == "1":
            print(f"Chromium {self.origin} open status={getattr(response, 'status', None)} "
                  f"mitigated={headers.get('cf-mitigated')!r} title={self._title()!r}", flush=True)
        if str(headers.get("cf-mitigated", "")).lower() == "challenge":
            self._wait_for_page_clearance()

    def _page_is_challenge(self):
        try:
            title = (self.page.title() or "").lower()
        except Exception:
            return True
        if "just a moment" in title or "attention required" in title:
            return True
        try:
            return "_cf_chl_opt" in (self.page.content() or "")[:20000]
        except Exception:
            return True

    def _wait_for_page_clearance(self):
        deadline = time.monotonic() + self.challenge_seconds
        last_click = 0.0
        debug = os.getenv("ANI_CHROMIUM_DEBUG") == "1"
        while self._page_is_challenge() and time.monotonic() < deadline:
            clicked = False
            if time.monotonic() - last_click >= 4:
                clicked = self._click_turnstile()
                if clicked:
                    last_click = time.monotonic()
            if debug:
                print(f"Chromium {self.origin} clearance clicked={clicked} title={self._title()!r} "
                      f"frames={self._frame_hosts()}", flush=True)
            self.page.wait_for_timeout(1500)
        if debug:
            print(f"Chromium {self.origin} clearance settled={not self._page_is_challenge()} "
                  f"title={self._title()!r}", flush=True)

    def _fetch(self, method, url, kwargs):
        headers = {k: v for k, v in (kwargs.get("headers") or {}).items()
                   if k.lower() in ALLOWED_HEADERS}
        body = None
        if method == "POST":
            if "json" in kwargs:
                body = json.dumps(kwargs["json"])
                headers.setdefault("Content-Type", "application/json")
            else:
                body = urlencode(kwargs.get("data") or {}, doseq=True)
                headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        result = self.page.evaluate(FETCH_SCRIPT, {
            "method": method, "url": url, "headers": headers, "body": body,
        })
        return BrowserResponse(result["status_code"], result.get("headers") or {}, result.get("text") or "")

    def _retry_challenge(self, method, url, kwargs, response):
        deadline = time.monotonic() + self.challenge_seconds
        attempt = 0
        last_click = 0.0
        debug = os.getenv("ANI_CHROMIUM_DEBUG") == "1"
        while challenge_response(response) and time.monotonic() < deadline:
            attempt += 1
            clicked = False
            if time.monotonic() - last_click >= 4:
                clicked = self._click_turnstile()
                if clicked:
                    last_click = time.monotonic()
            if debug and (attempt <= 3 or clicked):
                print(f"Chromium {self.origin} challenge attempt {attempt} clicked={clicked} "
                      f"title={self._title()!r} frames={self._frame_hosts()}", flush=True)
                print(f"Chromium {self.origin} frame state {self._frame_state()}", flush=True)
                if attempt in (1, 3):
                    self._screenshot(f"attempt{attempt}")
            self.page.wait_for_timeout(2000)
            response = self._fetch(method, url, kwargs)
            if debug and response.status_code >= 400:
                print(f"Chromium {self.origin} challenge diagnostic {_diagnostic(response)}", flush=True)
            if clicked:
                self._screenshot(f"afterclick{attempt}")
        return response

    def _title(self):
        try:
            return (self.page.title() or "")[:80]
        except Exception:
            return "unavailable"

    def _frame_hosts(self):
        hosts = set()
        try:
            for frame in self.page.frames:
                try:
                    hosts.add(urlsplit(frame.url).netloc or "about:blank")
                except Exception:
                    hosts.add("unknown")
        except Exception:
            pass
        return sorted(hosts)

    def _frame_state(self):
        state = []
        try:
            state.append(self.page.evaluate("""() => [...document.querySelectorAll('iframe')].map(f => {
                const box = f.getBoundingClientRect();
                return [(f.src || '').slice(0, 110), Math.round(box.x), Math.round(box.y),
                        Math.round(box.width), Math.round(box.height)];
            })"""))
        except Exception as exc:
            state.append(type(exc).__name__)
        try:
            for frame in self.page.frames:
                if "challenges.cloudflare.com" in (frame.url or ""):
                    state.append(frame.evaluate("""() => ({
                        size: [innerWidth, innerHeight],
                        inputs: document.querySelectorAll('input').length,
                        text: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').slice(0, 140),
                        html: document.body ? document.body.innerHTML.replace(/\\s+/g, ' ').slice(0, 260) : '',
                    })"""))
        except Exception as exc:
            state.append(type(exc).__name__)
        return repr(state)[:700]

    def _screenshot(self, tag):
        if os.getenv("ANI_CHROMIUM_DEBUG") != "1":
            return
        try:
            host = urlsplit(self.origin).netloc
            self.page.screenshot(path=f"challenge-{host}-{tag}.png", timeout=5000)
        except Exception:
            pass

    def _click_turnstile(self, page=None):
        """Click the Turnstile checkbox inside the challenge iframe."""
        page = page or self.page
        try:
            frame = page.locator('iframe[src*="challenges.cloudflare.com"]').first
            if not frame.count():
                return False
            box = frame.bounding_box()
        except Exception:
            return False
        if not box:
            return False
        x = box["x"] + min(17.0, box["width"] / 2)
        y = box["y"] + min(30.0, box["height"] / 2)
        try:
            mouse = page.mouse
            mouse.move(x - 40, y + 12, steps=10)
            page.wait_for_timeout(250)
            mouse.move(x, y, steps=6)
            page.wait_for_timeout(150)
            mouse.click(x, y)
            return True
        except Exception:
            return False


def _diagnostic(response):
    """Short, non-sensitive classification of a rejected response for CI logs."""
    headers = response.headers if isinstance(response.headers, dict) else {}
    body = response.text if isinstance(response.text, str) else ""
    lower = body[:40000].lower()
    markers = [m for m in ("_cf_chl_opt", "challenge-platform", "cf-turnstile", "captcha",
                           "error 1020", "access denied", "blocked", "forbidden", "just a moment",
                           "verify you are human", "cloudflare") if m in lower]
    preview = " ".join(body[:160].split())
    return (f"status={response.status_code} mitigated={headers.get('cf-mitigated')!r} "
            f"type={str(headers.get('content-type', '')).split(';')[0]!r} "
            f"len={len(body)} markers={markers} preview={preview!r}")


def _launch(pw, options, channel):
    if channel:
        try:
            return pw.chromium.launch(channel=channel, **options)
        except Exception as exc:
            print(f"Browser channel {channel} unavailable ({type(exc).__name__}); "
                  "falling back to bundled Chromium", flush=True)
    return pw.chromium.launch(**options)


@contextmanager
def chromium_provider(pid):
    try:
        from patchright.sync_api import sync_playwright
        engine = "Patchright"
    except ImportError:
        from playwright.sync_api import sync_playwright
        engine = "Playwright"
    from src.api import AnimeAPI
    from src.providers import Anime3rbProvider, AnimeSlayerProvider

    if pid == "anime3rb":
        provider = Anime3rbProvider(AnimeAPI(prewarm=False))
        owner, origin = provider.api, "https://anime3rb.com"
    elif pid == "anime_slayer":
        provider = owner = AnimeSlayerProvider()
        origin = "https://anslayer.com"
    else:
        raise ValueError("Unsupported browser provider")

    proxy = os.getenv("ANI_HEALTH_PROXY")
    options = {
        "headless": os.getenv("ANI_CHROMIUM_HEADLESS", _default_headless()) == "1",
        "args": ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage",
                 "--no-first-run", "--no-default-browser-check"],
    }
    if proxy:
        options["proxy"] = {"server": proxy.replace("socks5h://", "socks5://")}
    locale, zone = _egress_profile(proxy)
    channel = os.getenv("ANI_CHROMIUM_CHANNEL", "chrome")
    with sync_playwright() as pw:
        browser = _launch(pw, options, channel)
        try:
            print(f"{pid}: {engine} {browser.version} "
                  f"({'headless' if options['headless'] else 'headful'}) {locale}/{zone}", flush=True)
            with browser.new_context(
                viewport={"width": 1440, "height": 900},
                screen={"width": 1920, "height": 1080},
                locale=locale, timezone_id=zone, color_scheme="light",
                accept_downloads=False,
            ) as context:
                if engine == "Playwright":
                    context.add_init_script(STEALTH_SCRIPT)
                with ChromiumSession(context.new_page(), origin) as session:
                    owner._local.session = session
                    yield provider
        finally:
            browser.close()
