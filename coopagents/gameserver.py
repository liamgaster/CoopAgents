"""Push agreed builds to a connected game server or cloud endpoint."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request


def post_json(
    url: str,
    payload: dict,
    api_key: str = "",
    timeout: float = 20.0,
    attempts: int = 3,
) -> dict:
    """POST JSON with bounded retries; never raises, returns a delivery record."""
    if not url:
        return {"ok": False, "status": 0, "url": "", "attempts": 0,
                "error": "no game server configured (set GAME_SERVER_URL / GAME_SERVER_KEY)"}
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    last: dict = {"ok": False, "status": 0, "url": url, "attempts": 0,
                  "error": "delivery never ran"}
    for attempt in range(1, max(1, attempts) + 1):
        request = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                return {
                    "ok": True,
                    "status": response.status,
                    "url": url,
                    "attempts": attempt,
                    "response": _decode(raw),
                }
        except urllib.error.HTTPError as exc:
            last = {
                "ok": False,
                "status": exc.code,
                "url": url,
                "attempts": attempt,
                "error": exc.read()[:400].decode("utf-8", "replace") or f"HTTP {exc.code}",
            }
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                break
        except (urllib.error.URLError, OSError) as exc:
            last = {"ok": False, "status": 0, "url": url, "attempts": attempt,
                    "error": str(getattr(exc, "reason", exc))}
        if attempt < attempts:
            time.sleep(min(2.0, 0.4 * attempt))
    return last


def _decode(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw[:400].decode("utf-8", "replace")


class GameServerLink:
    """The outbound side of the API: hand finished results to a game server/cloud."""

    def __init__(self, url: str = "", api_key: str = "", name: str = ""):
        self.url = (url or "").strip()
        self.api_key = api_key or ""
        self.name = name or ""

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def deliver(self, manifest: dict) -> dict:
        if not self.configured:
            return {
                "ok": False,
                "status": 0,
                "url": "",
                "attempts": 0,
                "error": "no game server configured (set GAME_SERVER_URL / GAME_SERVER_KEY)",
            }
        return post_json(self.url, manifest, api_key=self.api_key)
