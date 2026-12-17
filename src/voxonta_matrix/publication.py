"""What a finished meeting looks like in its room.

The same as the widget publishes it (0.5.0): two file messages in the room's
main timeline, the summary and then the transcript, with no announcement and no
thread. They are named like the widget's files — "2026-10-27 Дейли — Саммари.md"
— and each kind is posted once: a transcript that changes after publication is
not posted again.

Until 0.5.3 the bot posted "Встреча расшифрована" with the summary's text and
hung both files in a thread under it, so a room that used both the bot and the
widget got two different shapes for the same thing.

The rest of the analysis set and the statistics are not published. They stay
on the gateway until retention takes them, as they would in Nextcloud for
anyone who did not open the folder.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import PurePosixPath

from voxonta_matrix.gateway import Artifact

SUMMARY_FILE = "01_Executive_Summary.md"
ENRICHED_TRANSCRIPT_FILE = "09_Enriched_Transcript.md"

# Kinds in the order they are posted, and how a person sees them named.
KINDS = ("summary", "transcript")
LABELS = {"summary": "Саммари", "transcript": "Расшифровка"}
# A meeting with no room name to go by (a room without one, say).
FALLBACK_NAME = "Встреча"


def basename(artifact: Artifact) -> str:
    return PurePosixPath(artifact.name).name


def choose(artifacts) -> tuple[Artifact | None, Artifact | None]:
    """(summary, transcript) out of everything the meeting produced.

    The transcript is the enriched one when the plan includes analysis — it
    is the one the Nextcloud app shares — and the plain one otherwise.
    """
    summary = next((a for a in artifacts if basename(a) == SUMMARY_FILE), None) \
        or next((a for a in artifacts if a.kind == "summary"), None)
    transcript = next((a for a in artifacts if basename(a) == ENRICHED_TRANSCRIPT_FILE), None) \
        or next((a for a in artifacts if a.kind == "transcript"), None)
    return summary, transcript


def file_name(kind: str, room_name: str, started_at: int) -> str:
    """The widget's name for a meeting's file: its date (UTC), the room, the kind."""
    date = datetime.fromtimestamp(started_at, UTC).strftime("%Y-%m-%d")
    name = re.sub(r"[\x00-\x1f\x7f/\\]", " ", room_name).strip()[:100] or FALLBACK_NAME
    return f"{date} {name} — {LABELS[kind]}.md"


def file_message(name: str, url: str, size: int, session_id: str) -> dict:
    """A file in the room's main timeline, marked with its meeting as the
    widget marks its own."""
    return {
        "msgtype": "m.file",
        "body": name,
        "filename": name,
        "url": url,
        "info": {"mimetype": "text/markdown", "size": size},
        "org.voxonta.meeting": session_id,
    }
