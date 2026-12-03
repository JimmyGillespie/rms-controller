"""Thin HTTP wrapper with retries. The transport can be swapped (tests use a fake RMS)."""
from __future__ import annotations

import json
import time
from typing import Callable, NamedTuple, Optional

import requests
from requests.adapters import HTTPAdapter

_TRANSPORT_OVERRIDE: Optional[Callable] = None


def set_transport_override(fn: Optional[Callable]) -> None:
    """Tests only: route every request through fn(method, url, headers, data) -> Resp."""
    global _TRANSPORT_OVERRIDE
    _TRANSPORT_OVERRIDE = fn


class Resp(NamedTuple):
    status: int
    text: str
    headers: dict

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self):
        try:
            return json.loads(self.text)
        except (ValueError, TypeError):
            return None

    def header(self, name: str) -> str:
        for k, v in (self.headers or {}).items():
            if k.lower() == name.lower():
                return v
        return ""


class Http:
    RETRY_STATUS = (429, 502, 503, 504)

    def __init__(self, verify: bool = True, transport: Optional[Callable] = None, sleep: Callable = time.sleep):
        self.verify = verify
        self._sleep = sleep
        self._transport = transport or _TRANSPORT_OVERRIDE
        self._s = None
        if self._transport is None:
            self._s = requests.Session()
            ad = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            self._s.mount("https://", ad)
            self._s.mount("http://", ad)
            if not verify:
                try:
                    import urllib3
                    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                except Exception:                                    # noqa: BLE001
                    pass

    def pause(self, seconds: float) -> None:
        self._sleep(seconds)

    def _send(self, method: str, url: str, headers: dict, data, timeout) -> Resp:
        if self._transport is not None:
            return self._transport(method, url, headers, data)
        r = self._s.request(method, url, headers=headers, data=data, timeout=timeout, verify=self.verify)
        return Resp(r.status_code, r.text, dict(r.headers))

    def request(self, method: str, url: str, key: str = "", body=None, headers: Optional[dict] = None,
                retries: int = 3, timeout=(30, 120)) -> Resp:
        h = {"Accept": "application/json"}
        if key:
            h["Authorization"] = key
        data = None
        if body is not None:
            h["Content-Type"] = "application/json"
            data = body if isinstance(body, (str, bytes)) else json.dumps(body)
            if isinstance(data, str):
                data = data.encode("utf-8")
        if headers:
            h.update(headers)
        last = ""
        for attempt in range(retries):
            try:
                resp = self._send(method, url, h, data, timeout)
                if resp.status in self.RETRY_STATUS and attempt < retries - 1:
                    self._sleep(min(2 ** (attempt + 1), 10))
                    continue
                return resp
            except requests.RequestException as exc:
                last = str(exc)
                if attempt < retries - 1:
                    self._sleep(min(2 ** (attempt + 1), 10))
        return Resp(0, f"{method} error: {last}", {})

    def get(self, url, key="", headers=None, retries=3):
        return self.request("GET", url, key, headers=headers, retries=retries)

    def post(self, url, key="", body=None, headers=None, retries=3):
        return self.request("POST", url, key, body=body if body is not None else "", headers=headers, retries=retries)

    def delete(self, url, key="", headers=None, retries=2):
        return self.request("DELETE", url, key, headers=headers, retries=retries)

    def put_raw(self, url: str, data: bytes, headers: dict, retries: int = 2, timeout=(30, 600)) -> Resp:
        """Upload to a pre-signed storage URL. No RMS Authorization header is added."""
        last = ""
        for attempt in range(retries):
            try:
                return self._send("PUT", url, dict(headers), data, timeout)
            except requests.RequestException as exc:
                last = str(exc)
                if attempt < retries - 1:
                    self._sleep(2)
        return Resp(0, f"PUT error: {last}", {})
