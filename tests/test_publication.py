"""What a finished meeting looks like in its room.

The same as the widget's: two file messages in the main timeline, named by the
call's date, the room and the kind. A person who uses both sees the same thing.
"""
from __future__ import annotations

from voxonta_matrix.gateway import Artifact
from voxonta_matrix.publication import choose, file_message, file_name

T = 1_793_086_800  # 2026-10-27 06:20 UTC


def a(name, kind="analysis", sha="0" * 64):
    return Artifact(name, kind, sha)


# ── which files ───────────────────────────────────────────────────────

def test_the_enriched_transcript_is_preferred_over_the_plain_one():
    plain = a("2026-10-27 - Дейли.md", "transcript", "1" * 64)
    enriched = a("analysis/09_Enriched_Transcript.md", sha="2" * 64)
    summary = a("analysis/01_Executive_Summary.md", "summary", "3" * 64)
    rest = [a("analysis/02_Next_Steps.md"), a("stats.json", "stats")]
    assert choose([plain, *rest, enriched, summary]) == (summary, enriched)


def test_without_analysis_the_plain_transcript_is_published():
    plain = a("2026-10-27 - Дейли.md", "transcript")
    assert choose([plain]) == (None, plain)
    assert choose([]) == (None, None)


# ── what the files are called ─────────────────────────────────────────

def test_files_are_named_as_the_widget_names_them():
    assert file_name("summary", "Дейли", T) == "2026-10-27 Дейли — Саммари.md"
    assert file_name("transcript", "Дейли", T) == "2026-10-27 Дейли — Расшифровка.md"


def test_a_room_name_cannot_break_the_file_name():
    assert file_name("summary", "a/b\\c\nd", T) == "2026-10-27 a b c d — Саммари.md"
    assert file_name("summary", "x" * 300, T) == f"2026-10-27 {'x' * 100} — Саммари.md"
    assert file_name("summary", "  ", T) == "2026-10-27 Встреча — Саммари.md"


# ── the message ───────────────────────────────────────────────────────

def test_a_file_goes_to_the_main_timeline_marked_with_its_meeting():
    msg = file_message("2026-10-27 Дейли — Саммари.md", "mxc://s/f", 120, "sid-1")
    assert msg == {
        "msgtype": "m.file",
        "body": "2026-10-27 Дейли — Саммари.md",
        "filename": "2026-10-27 Дейли — Саммари.md",
        "url": "mxc://s/f",
        "info": {"mimetype": "text/markdown", "size": 120},
        "org.voxonta.meeting": "sid-1",
    }
