"""Unit tests for ripple_delete_range, blade_at, apply_transitions, and transcribe words_with_times."""
from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from resolve_pilot import bridge, control, mcp_server, ui_automation
from resolve_pilot.lua_snippets import library as lua
from resolve_pilot.transcribe import store as transcripts
from resolve_pilot.transcribe import whisper
from resolve_pilot.ui_automation import applescript
from tests.conftest import needs_luajit


def test_ripple_delete_range_validation(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    with pytest.raises(ValueError, match="Give either"):
        mcp_server.ripple_delete_range()
    with pytest.raises(ValueError, match="not both"):
        mcp_server.ripple_delete_range(
            in_seconds=1.0, out_seconds=2.0,
            ranges=[mcp_server.RippleRange(in_seconds=1.0, out_seconds=2.0)],
        )
    with pytest.raises(ValueError, match="greater than"):
        mcp_server.ripple_delete_range(in_seconds=5.0, out_seconds=5.0)
    with pytest.raises(ValueError, match="overlap"):
        mcp_server.ripple_delete_range(
            ranges=[
                mcp_server.RippleRange(in_seconds=10.0, out_seconds=15.0),
                mcp_server.RippleRange(in_seconds=14.0, out_seconds=18.0),
            ]
        )


def test_ripple_delete_range_dry_run_sorts_last_to_first(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    captured: dict[str, Any] = {}

    def fake_perform(code, studio_fn=None, channel="auto", **kw):
        captured["code"] = code
        captured["read_only"] = control.READ_ONLY_REQUEST.get()
        return {
            "ok": True,
            "timeline": "Timeline 1",
            "fps": 24.0,
            "start_frame": 86400,
            "end_frame": 88800,
            "duration_frames": 2400,
            "affected_tracks": ["video:1", "audio:1"],
            "locked_tracks": ["audio:2"],
            "temp_lock_tracks": [],
            "ranges": [
                {"in_seconds": 30.0, "out_seconds": 32.0, "in_frame": 87120, "mark_out": 87167, "expected_frames": 48},
                {"in_seconds": 10.0, "out_seconds": 12.0, "in_frame": 86640, "mark_out": 86687, "expected_frames": 48},
            ],
        }

    monkeypatch.setattr(control, "perform", fake_perform)
    out = mcp_server.ripple_delete_range(
        ranges=[
            mcp_server.RippleRange(in_seconds=10.0, out_seconds=12.0),
            mcp_server.RippleRange(in_seconds=30.0, out_seconds=32.0),
        ]
    )
    assert captured["read_only"] is True
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["order"] == "last_to_first"
    assert [r["in_seconds"] for r in out["ranges"]] == [30.0, 10.0]
    assert out["locked_tracks"] == ["audio:2"]
    # Verify Lua snippet received ranges sorted last-to-first.
    assert "{{30.0, 32.0}, {10.0, 12.0}}" in captured["code"]


def test_ripple_delete_range_confirm_checkpoints_marks_picks_and_verifies(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    calls: list[str] = []
    menu_paths: list[list[str]] = []
    timeline_end = 88800
    range_frames = [48, 72]  # 30-32s (48f), then 10-13s (72f)
    step_idx = 0

    def fake_perform(code, studio_fn=None, channel="auto", **kw):
        nonlocal timeline_end, step_idx
        header = code.splitlines()[0]
        calls.append(header)
        if "ripple_delete_plan" in header:
            return {
                "ok": True,
                "timeline": "Timeline 1",
                "fps": 24.0,
                "start_frame": 86400,
                "end_frame": timeline_end,
                "duration_frames": 2400,
                "affected_tracks": ["video:1", "audio:1"],
                "locked_tracks": ["audio:2"],
                "temp_lock_tracks": [["audio", 3]],
                "ranges": [
                    {"in_seconds": 30.0, "out_seconds": 32.0, "in_frame": 87120, "mark_out": 87167, "expected_frames": 48},
                    {"in_seconds": 10.0, "out_seconds": 13.0, "in_frame": 86640, "mark_out": 86711, "expected_frames": 72},
                ],
            }
        if "ripple_delete_prepare" in header:
            return {"ok": True, "checkpoint": "Timeline 1 · checkpoint before ripple_delete_range"}
        if "ripple_delete_mark" in header:
            return {"ok": True, "before_start": 86400, "before_end": timeline_end}
        if "ripple_delete_verify" in header:
            timeline_end -= range_frames[step_idx]
            step_idx += 1
            return {"ok": True, "after_start": 86400, "after_end": timeline_end}
        if "restore_track_locks" in header:
            return {"ok": True}
        raise AssertionError(f"Unexpected snippet: {header}")

    def fake_menu_pick(path: list[str]) -> None:
        menu_paths.append(path)

    monkeypatch.setattr(control, "perform", fake_perform)
    monkeypatch.setattr(ui_automation, "menu_pick", fake_menu_pick)

    out = mcp_server.ripple_delete_range(
        ranges=[
            mcp_server.RippleRange(in_seconds=10.0, out_seconds=13.0),
            mcp_server.RippleRange(in_seconds=30.0, out_seconds=32.0),
        ],
        tracks=["V1", "A1"],
        confirm=True,
    )
    assert out["ok"] is True
    assert out["dry_run"] is False
    assert "checkpoint" in out["checkpoint"]
    assert menu_paths == [["Edit", "Ripple Delete"], ["Edit", "Ripple Delete"]]
    assert out["total_expected_frames"] == 120
    assert out["total_frames_removed"] == 120
    assert all(r["verified"] for r in out["ranges"])
    assert "-- resolve-pilot: restore_track_locks" in calls[-1]


def test_ripple_delete_range_restores_locks_when_menu_pick_fails(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    calls: list[str] = []

    def fake_perform(code, studio_fn=None, channel="auto", **kw):
        header = code.splitlines()[0]
        calls.append(header)
        if "ripple_delete_plan" in header:
            return {
                "ok": True, "timeline": "Timeline 1", "fps": 24.0,
                "start_frame": 86400, "end_frame": 88800, "duration_frames": 2400,
                "affected_tracks": ["video:1"], "locked_tracks": [],
                "temp_lock_tracks": [["audio", 1]],
                "ranges": [{"in_seconds": 10.0, "out_seconds": 12.0, "in_frame": 86640, "mark_out": 86687, "expected_frames": 48}],
            }
        if "ripple_delete_prepare" in header:
            return {"ok": True, "checkpoint": "Timeline 1 · checkpoint test"}
        if "ripple_delete_mark" in header:
            return {"ok": True, "before_start": 86400, "before_end": 88800}
        if "restore_track_locks" in header:
            return {"ok": True}
        raise AssertionError(header)

    def boom(_path):
        raise applescript.UIAutomationError("DaVinci Resolve did not become frontmost")

    monkeypatch.setattr(control, "perform", fake_perform)
    monkeypatch.setattr(ui_automation, "menu_pick", boom)

    out = mcp_server.ripple_delete_range(in_seconds=10.0, out_seconds=12.0, tracks=["V1"], confirm=True)
    assert out["ok"] is False
    assert "frontmost" in out["error"]
    assert "-- resolve-pilot: restore_track_locks" in calls[-1]


@needs_luajit
def test_ripple_delete_lua_snippets_on_mock_resolve(live_bridge):
    bridge.exec_lua("""
      local tl = mock.project:GetCurrentTimeline()
      tl:AddTrack("audio")
      tl:SetTrackLock("audio", 2, true)
    """)
    plan = bridge.exec_lua(lua.snippet_ripple_delete_plan([(30.0, 32.0), (10.0, 12.0)], "auto")).result
    assert plan["ok"] is True
    assert plan["locked_tracks"] == ["audio:2"]
    assert "video:1" in plan["affected_tracks"]
    assert plan["ranges"][0]["in_frame"] == 86400 + 30 * 24
    assert plan["ranges"][0]["mark_out"] == 86400 + 32 * 24 - 1
    assert plan["ranges"][0]["expected_frames"] == 48

    # Explicit locked track is refused
    bad = bridge.exec_lua(lua.snippet_ripple_delete_plan([(10.0, 12.0)], ["audio:2"])).result
    assert bad["ok"] is False and "locked" in bad["error"]

    # Prepare creates checkpoint; mark sets In/Out; verify clears marks
    prep = bridge.exec_lua(lua.snippet_ripple_delete_prepare("before ripple", [])).result
    assert prep["ok"] is True and "checkpoint" in prep["checkpoint"]
    mark = bridge.exec_lua(lua.snippet_ripple_delete_mark(86640, 86687)).result
    assert mark["ok"] is True
    marks = bridge.exec_lua("return mock.project:GetCurrentTimeline():GetMarkInOut()").result
    assert marks["video"]["in"] == 86640 and marks["video"]["out"] == 86687
    ver = bridge.exec_lua(lua.snippet_ripple_delete_verify()).result
    assert ver["ok"] is True


def test_blade_at_moves_playhead_picks_razor_and_verifies(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    menu_paths: list[list[str]] = []

    def fake_perform(code, studio_fn=None, channel="auto", **kw):
        header = code.splitlines()[0]
        if "blade_prepare" in header:
            return {
                "ok": True,
                "frame": 86640,
                "timecode": "01:00:10:00",
                "affected_tracks": ["video:1"],
                "affected_specs": [["video", 1]],
                "locked_tracks": ["audio:2"],
                "temp_lock_tracks": [["audio", 1]],
                "clips_before": 2,
            }
        if "blade_verify" in header:
            return {"ok": True, "clips_after": 3}
        raise AssertionError(header)

    monkeypatch.setattr(control, "perform", fake_perform)
    monkeypatch.setattr(ui_automation, "menu_pick", lambda p: menu_paths.append(p))

    out = mcp_server.blade_at(10.0, tracks=["V1"])
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["clips_before"] == 2 and out["clips_after"] == 3 and out["clips_added"] == 1
    assert menu_paths == [["Timeline", "Razor"]]


def test_blade_at_reports_failure_when_clip_count_unchanged(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)

    def fake_perform(code, studio_fn=None, channel="auto", **kw):
        header = code.splitlines()[0]
        if "blade_prepare" in header:
            return {
                "ok": True, "frame": 86640, "timecode": "01:00:10:00",
                "affected_tracks": ["video:1"], "affected_specs": [["video", 1]],
                "locked_tracks": [], "temp_lock_tracks": [], "clips_before": 2,
            }
        if "blade_verify" in header:
            return {"ok": True, "clips_after": 2}
        raise AssertionError(header)

    monkeypatch.setattr(control, "perform", fake_perform)
    monkeypatch.setattr(ui_automation, "menu_pick", lambda _p: None)

    out = mcp_server.blade_at(10.0)
    assert out["ok"] is False
    assert out["verified"] is False
    assert out["clips_added"] == 0
    assert "gap" in out["hint"]


@needs_luajit
def test_blade_lua_snippets_on_mock_resolve(live_bridge):
    prep = bridge.exec_lua(lua.snippet_blade_prepare(10.0, ["V1"])).result
    assert prep["ok"] is True
    assert prep["frame"] == 86400 + 240
    assert prep["timecode"] == "01:00:10:00"
    assert prep["clips_before"] == 2
    tc = bridge.exec_lua("return mock.project:GetCurrentTimeline():GetCurrentTimecode()").result
    assert tc == "01:00:10:00"
    ver = bridge.exec_lua(lua.snippet_blade_verify(prep["affected_specs"], prep["temp_lock_tracks"])).result
    assert ver["ok"] is True and ver["clips_after"] == 2


def test_apply_transitions_sends_cmd_t_and_marks_needs_live_test(monkeypatch):
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    keys: list[tuple[str, str]] = []

    def fake_perform(code, studio_fn=None, channel="auto", **kw):
        header = code.splitlines()[0]
        if "apply_transitions_prepare" in header:
            return {
                "ok": True,
                "track": "video:1",
                "selected_clips": [
                    {"index": 0, "name": "Clip A", "start_frame": 86400, "end_frame": 86448, "start_seconds": 0.0, "end_seconds": 2.0},
                    {"index": 1, "name": "Clip B", "start_frame": 86448, "end_frame": 86496, "start_seconds": 2.0, "end_seconds": 4.0},
                ],
                "selection_method": "playhead_at_edit",
                "positions": ["01:00:02:00", "01:00:04:00"],
                "transitions_before": 0,
            }
        if "set_playhead_tc" in header:
            return {"ok": True}
        if "apply_transitions_verify" in header:
            return {"ok": True, "transitions_after": 2}
        raise AssertionError(header)

    monkeypatch.setattr(control, "perform", fake_perform)
    monkeypatch.setattr(ui_automation, "send_keystroke", lambda k, m="": keys.append((k, m)))

    out = mcp_server.apply_transitions("V1", [0, 1])
    assert out["ok"] is True
    assert out["needs_live_test"] is True
    assert len(out["selected_clips"]) == 2
    assert keys == [("t", "command"), ("t", "command")]
    assert out["transitions_added"] == 2


@needs_luajit
def test_apply_transitions_lua_prepare_on_mock_resolve(live_bridge):
    prep = bridge.exec_lua(lua.snippet_apply_transitions_prepare("V1", [0, 1])).result
    assert prep["ok"] is True
    assert prep["track"] == "video:1"
    assert prep["selection_method"] == "playhead_at_edit"
    assert len(prep["selected_clips"]) == 2
    assert len(prep["positions"]) == 2

    bad = bridge.exec_lua(lua.snippet_apply_transitions_prepare("V1", [99])).result
    assert bad["ok"] is False and "out of range" in bad["error"]


def test_transcribe_extra_is_default_on_apple_silicon_and_error_message_names_uv_tool(monkeypatch):
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert any("mlx-whisper" in d and "sys_platform == 'darwin'" in d and "platform_machine == 'arm64'" in d for d in deps)

    monkeypatch.setattr(whisper, "available_engines", lambda: [])
    with pytest.raises(RuntimeError, match=r'uv tool install "\.\[transcribe,ui\]"'):
        whisper.resolve_engine("auto")


def test_transcribe_audio_detail_words_with_times(monkeypatch):
    monkeypatch.setattr(transcripts, "get_or_start", lambda *a, **k: {
        "status": "done",
        "cached": True,
        "transcript_id": "t-1234",
        "source_path": "/tmp/clip.mp4",
        "language": "en",
        "engine": "mlx",
        "model": "tiny",
        "segments": [
            {
                "start": 0.0,
                "end": 1.5,
                "text": "Hello world",
                "words": [
                    {"start": 0.1, "end": 0.6, "text": "Hello"},
                    {"start": 0.7, "end": 1.4, "text": "world"},
                ],
            },
            {
                "start": 2.0,
                "end": 3.0,
                "text": "Again",
                "words": [
                    {"start": 2.1, "end": 2.9, "text": "Again"},
                ],
            },
        ],
    })
    monkeypatch.setattr(transcripts, "transcript_levels", lambda _res: None)

    out = mcp_server.transcribe_audio("/tmp/clip.mp4", detail="words_with_times", offset=0, limit=1)
    assert out["status"] == "done"
    assert out["next_offset"] == 1
    assert out["segments"] == [
        {
            "index": 0,
            "start": 0.0,
            "end": 1.5,
            "text": "Hello world",
            "words": [
                {"index": 0, "start": 0.1, "end": 0.6, "text": "Hello"},
                {"index": 1, "start": 0.7, "end": 1.4, "text": "world"},
            ],
        }
    ]


@pytest.mark.parametrize("tool_name", ["move_clips", "ripple_shift", "ripple_delete_range", "checkpoint"])
def test_automatic_checkpoint_labels_are_safe(monkeypatch, tool_name):
    labels = []
    monkeypatch.setattr(mcp_server, "_platform_supports_ui", lambda: True)
    original = mcp_server._checkpoint_label

    def capture(action=""):
        label = original(action)
        labels.append(label)
        return label

    monkeypatch.setattr(mcp_server, "_checkpoint_label", capture)
    monkeypatch.setattr(control, "perform", lambda *args, **kwargs: {"ok": False})
    if tool_name == "move_clips":
        mcp_server.move_clips([0], by_seconds=1, confirm=True)
    elif tool_name == "ripple_shift":
        mcp_server.ripple_shift(1, 1, confirm=True)
    elif tool_name == "checkpoint":
        mcp_server.checkpoint("save")
    else:
        calls = iter([{"ok": True, "ranges": []}, {"ok": False}])
        monkeypatch.setattr(control, "perform", lambda *args, **kwargs: next(calls))
        mcp_server.ripple_delete_range(10, 12, confirm=True)
    assert len(labels) == 1
    assert ":" not in labels[0]
    assert "." in labels[0]
