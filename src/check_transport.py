"""Optional HTTP transport for GitHub provider checks only."""
import os
from curl_cffi import requests


def denial(response):
    """Only publish fixed categories. Never log response bodies, cookies or URLs."""
    if getattr(response, "headers", {}).get("cf-mitigated", "").lower() == "challenge":
        return "Cloudflare challenge"
    if response.status_code in (401, 403, 429):
        return f"HTTP {response.status_code}"
    return None


def enabled():
    return os.environ.get("ANI_HEALTH_BROWSER") == "1"


class BrowserSession(requests.Session):
    """Use curl's matching default client hints, user agent and TLS profile."""
    def __init__(self, **kwargs):
        proxy = os.environ.get("ANI_HEALTH_PROXY")
        if proxy:
            kwargs["proxy"] = proxy
        super().__init__(impersonate="chrome", **kwargs)

    def request(self, method, url, **kwargs):
        headers = kwargs.get("headers") or {}
        kwargs["headers"] = {
            k: v for k, v in headers.items()
            if not k.lower().startswith(("sec-ch-ua", "sec-fetch-")) and k.lower() != "user-agent"
        }
        response = super().request(method, url, **kwargs)
        if response.status_code >= 400 or denial(response):
            category = denial(response) or f"HTTP {response.status_code}"
            mime = response.headers.get("Content-Type", "").lower()
            kind = "HTML" if "text/html" in mime else "JSON" if "json" in mime else "other"
            edge = "Cloudflare" if response.headers.get("cf-ray") else "unspecified"
            print(f"Checker response: {method} {category}, {kind}, edge={edge}", flush=True)
        return response
