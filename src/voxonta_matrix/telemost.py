"""Sending a bot to a Yandex Telemost meeting someone shared in a room.

The Nextcloud app does the same for Talk (TelemostLauncher.php): a Telemost link
in a room the bot serves is a request to transcribe that meeting. The bot that
joins it runs on the Voxonta side, not here — this only asks the launch API for
one, with the installation's gateway key, so the meeting is filed under this
installation and comes back through the gateway like any other.

The launch API answers with the meeting's session id; the results are collected
by it and published into the room the link was posted in. Its status endpoint
says whether the bot got in, which is what the room is told.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)

# Loose on purpose, as in the Nextcloud app: links come with query strings, from
# mobile, out of calendar invitations. Whether it really is a meeting is the
# launch API's call — it parses the host strictly.
LINK = re.compile(r"https?://telemost(?:\.[a-z0-9-]+)*\.yandex\.[a-z]+/j/\d+[^\s<>\"')\]]*",
                  re.IGNORECASE)

# Launch outcomes, for the answer in the room.
LAUNCHED = "launched"
BUSY = "busy"            # every bot slot taken
REFUSED = "refused"      # the key or the link was not accepted
UNAVAILABLE = "unavailable"


def link_in(event: dict) -> str:
    """The first Telemost link in a plain text message, or "".

    Edits are ignored — the original was read when it arrived — and so is
    anything but m.text: notices are what bots post, this one included.
    """
    if event.get("type") != "m.room.message":
        return ""
    content = event.get("content") or {}
    if content.get("msgtype") != "m.text":
        return ""
    if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace":
        return ""
    found = LINK.search(str(content.get("body") or ""))
    # A link ending a sentence keeps its full stop out.
    return found.group(0).rstrip(".,;:!?") if found else ""


@dataclass(frozen=True)
class Launch:
    outcome: str
    session_id: str = ""


@dataclass(frozen=True)
class Status:
    state: str        # starting | joining | in_meeting | ended
    failed: bool
    reason: str


class TelemostClient:
    def __init__(self, base_url: str, token: str, session: aiohttp.ClientSession,
                 timeout_s: float = 30.0) -> None:
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)

    async def launch(self, meeting_url: str, room_id: str) -> Launch:
        try:
            async with self._session.post(
                    self._base + "/v1/launch",
                    json={"meeting_url": meeting_url, "trigger": "matrix",
                          "correlation_id": room_id},
                    headers=self._headers, timeout=self._timeout) as resp:
                if resp.status == 429:
                    return Launch(BUSY)
                if resp.status in (400, 401, 403):
                    logger.warning("the launch API refused %s: HTTP %d",
                                   meeting_url, resp.status)
                    return Launch(REFUSED)
                if resp.status not in (200, 202):
                    logger.warning("the launch API answered HTTP %d for %s",
                                   resp.status, meeting_url)
                    return Launch(UNAVAILABLE)
                body = await resp.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("could not ask for a bot for %s: %s", meeting_url, e)
            return Launch(UNAVAILABLE)
        session_id = str((body or {}).get("session_hint") or "") \
            if isinstance(body, dict) else ""
        return Launch(LAUNCHED, session_id) if session_id else Launch(UNAVAILABLE)

    async def status(self, session_id: str) -> Status | None:
        """How the launch is going, or None when it cannot be told — the
        service is unreachable, or too old to keep a journal (404)."""
        try:
            async with self._session.get(
                    f"{self._base}/v1/launch/{quote(session_id, safe='')}",
                    headers=self._headers, timeout=self._timeout) as resp:
                if resp.status != 200:
                    return None
                body = await resp.json()
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        return Status(str(body.get("state") or ""), bool(body.get("failed")),
                      str(body.get("reason") or ""))
