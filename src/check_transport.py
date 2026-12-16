"""Optional HTTP transport for GitHub provider checks only."""
import os
from curl_cffi import requests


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
        return super().request(method, url, **kwargs)
