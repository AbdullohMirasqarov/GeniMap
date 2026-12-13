"""Server-to-server GeniMeet transport. No tokens reach logs or browser responses."""
from __future__ import annotations

import http.client
import json
import os
import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

PAIR_KEY = re.compile(r"gml_[A-Za-z0-9_-]{16,60}\Z")
MEETING_KEY = re.compile(r"gm2_[A-Za-z0-9_-]{16,60}\Z")


class MeetingBridgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    init_data: str = Field(min_length=1, max_length=8192)
    token: str = Field(min_length=20, max_length=64)
    action: Literal["pair", "view", "arrive", "friend"]
    version: int | None = Field(default=None, ge=1, strict=True)


class MeetingBridgeView(BaseModel):
    model_config = ConfigDict(strict=True)
    title: str = Field(min_length=1, max_length=100)
    lat: float | None = Field(default=None, ge=-85, le=85, allow_inf_nan=False)
    lng: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    map_available: bool = True
    version: int = Field(ge=1)
    when: int = Field(ge=1735689600000, lt=4102444800000)
    self_arrived: bool
    partner_arrived: bool
    can_arrive: bool
    can_friend: bool
    confirmed: bool


def bridge_origin(value: str):
    if not value or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in value) or "\\" in value:
        raise ValueError("Invalid bridge origin")
    url = urlsplit(value)
    if (not url.hostname or url.username is not None or url.password is not None or url.query
            or url.fragment or "?" in value or "#" in value or url.path not in ("", "/")):
        raise ValueError("Invalid bridge origin")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}
    ):
        raise ValueError("Bridge requires HTTPS")
    return url.scheme, url.hostname, url.port


def call_genimeet(action: str, telegram_id: int, token: str, version: int | None = None) -> dict:
    """A fixed first-party HTTPS destination; never follows a redirect."""
    offline = "GeniMeet bilan aloqa o‘rnatilmadi. Birozdan keyin qayta urinib ko‘ring."
    secret = os.getenv("GENIMEET_BRIDGE_SECRET", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", secret):
        raise HTTPException(503, "Uchrashuv integratsiyasi hali sozlanmagan.")
    try:
        scheme, hostname, port = bridge_origin(os.getenv("GENIMEET_BRIDGE_URL", "").strip())
    except ValueError:
        raise HTTPException(503, "Uchrashuv integratsiyasi hali sozlanmagan.") from None
    connection_class = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = connection_class(hostname, port, timeout=4)
    payload = {"telegram_id": telegram_id, "action": action, "token": token}
    if version is not None:
        payload["version"] = version
    try:
        connection.request(
            "POST", "/api/bridge/genimap",
            body=json.dumps(payload),
            headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json",
                     "Accept": "application/json"},
        )
        response = connection.getresponse()
        if response.status not in (200, 400, 403, 404, 409, 410, 422, 429):
            raise HTTPException(503, offline)
        body = response.read(8193)
        if len(body) > 8192:
            raise ValueError("Bridge response too large")
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError("Invalid bridge response")
        if response.status != 200:
            detail = result.get("detail")
            raise HTTPException(response.status, detail if isinstance(detail, str) and 0 < len(detail) <= 280 else offline)
        return result
    except (OSError, http.client.HTTPException, ValueError):
        raise HTTPException(503, offline) from None
    finally:
        connection.close()
