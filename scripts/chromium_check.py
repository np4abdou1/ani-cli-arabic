"""First-party browser requests for the hosted health checker.

Only the two explicit provider origins use Chromium. External media stays on
the bounded range reader. Browser cookies stay in an ephemeral context.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from urllib.parse import urlencode, urlsplit

from src.check_transport import BrowserSession, denial


@dataclass
class BrowserResponse:
    status_code: int
    headers: dict
    text: str
    cookies: dict = field(default_factory=dict)

    def json(self):
        return json.loads(self.text)


class ChromiumSession(BrowserSession):
    def __init__(self, page, origin):
        super().__init__(timeout=15)
        self.page = page
        self.origin = origin
        self.denied = None

    def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        if (f"{parsed.scheme}://{parsed.netloc}" != self.origin or kwargs.get("stream")
                or method not in ("GET", "POST")):
            return super().request(method, url, **kwargs)
        if self.denied is not None:
            return self.denied
        if kwargs.get("params"):
            url += ("&" if parsed.query else "?") + urlencode(kwargs["params"], doseq=True)
        headers = {k: v for k, v in (kwargs.get("headers") or {}).items()
                   if k.lower() in ("client-id", "client-secret", "accept", "content-type",
                                    "x-livewire", "x-csrf-token")}
        if method == "GET":
            # Supply API headers only for this exact navigation, never for assets.
            def navigation(route):
                if route.request.is_navigation_request() and route.request.url == url:
                    return route.continue_(headers={**route.request.headers, **headers})
                return route.continue_()

            if self.origin == "https://anslayer.com":
                self.page.route(url, navigation, times=1)
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=25000)
            if response is None:
                raise RuntimeError("No browser navigation response")
            result = BrowserResponse(response.status, response.headers, response.text())
        else:
            body = (json.dumps(kwargs["json"]) if "json" in kwargs
                    else urlencode(kwargs.get("data") or {}, doseq=True))
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            result = BrowserResponse(**self.page.evaluate("""async ({url, headers, body}) => {
                if (new URL(url).origin !== location.origin) throw Error('Unexpected origin');
                const r = await fetch(url, {method:'POST', headers, body, redirect:'error',
                                            signal:AbortSignal.timeout(15000)});
                return {status_code:r.status, headers:Object.fromEntries(r.headers), text:await r.text()};
            }""", {"url": url, "headers": headers, "body": body}))
        status = denial(result)
        print(f"Chromium {self.origin} {method} HTTP {result.status_code} {status or ''}", flush=True)
        if status:
            self.denied = result
        return result


@contextmanager
def chromium_provider(pid):
    from playwright.sync_api import sync_playwright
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
    options = {"proxy": {"server": proxy.replace("socks5h://", "socks5://")}} if proxy else {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=os.getenv("ANI_CHROMIUM_CHANNEL", "chromium"),
                                     headless=True, **options)
        try:
            print(f"{pid}: Playwright Chromium {browser.version}", flush=True)
            with browser.new_context(accept_downloads=False) as context:
                with ChromiumSession(context.new_page(), origin) as session:
                    owner._local.session = session
                    yield provider
        finally:
            browser.close()
