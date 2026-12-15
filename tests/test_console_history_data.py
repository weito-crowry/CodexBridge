from __future__ import annotations

from codex_bridge.console import history_data, widgets


def test_timeline_projection_reexports_identity_and_copy_text_order(tmp_path) -> None:
    image_path = str(tmp_path / "attachment.png")
    payload = {
        "items": [
            {
                "turn_id": "turn-a",
                "item": {
                    "id": "user",
                    "type": "userMessage",
                    "text": "question",
                    "images": [image_path, "relative.png", image_path],
                    "started_at_ms": 1_000,
                    "completed_at_ms": True,
                },
            },
            {
                "turn_id": "turn-a",
                "item": {"id": "answer", "type": "agentMessage", "text": "old"},
            },
            {
                "turn_id": "turn-a",
                "item": {"id": "answer", "type": "agentMessage", "text": "latest"},
            },
        ]
    }

    entries = history_data.timeline_entries(payload)

    assert widgets.TimelineEntry is history_data.TimelineEntry
    assert widgets.timeline_entries is history_data.timeline_entries
    assert widgets.format_thread_content is history_data.format_thread_content
    assert [(entry.item_id, entry.body) for entry in entries] == [
        ("answer", "latest"),
        ("user", "question"),
    ]
    assert entries[0].started_at_ms is None
    assert entries[1].started_at_ms == 1_000
    assert entries[1].completed_at_ms is None
    assert entries[1].images == (image_path,)
    assert history_data.format_thread_content(entries) == "Agent:\nlatest\n\nUser:\nquestion"


def test_timeline_projection_keeps_safe_types_and_limits() -> None:
    entries = history_data.timeline_entries(
        {
            "items": [
                {
                    "turn_id": "turn-a",
                    "item": {
                        "id": "command",
                        "type": "commandExecution",
                        "command": "x" * 20_000,
                        "status": "s" * 129,
                        "exit_code": True,
                        "duration_ms": False,
                        "started_at_ms": 253_402_300_799_999,
                        "completed_at_ms": 253_402_300_800_000,
                    },
                },
                {"turn_id": "turn-a", "item": {"id": "unknown", "type": "unknown"}},
            ]
        }
    )

    assert len(entries) == 1
    assert entries[0].item_id == "command"
    assert len(entries[0].body) == 16_384
    assert entries[0].status is None
    assert entries[0].details == ()
    assert entries[0].started_at_ms == 253_402_300_799_999
    assert entries[0].completed_at_ms is None
