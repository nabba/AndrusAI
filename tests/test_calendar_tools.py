"""
test_calendar_tools.py — Unit tests for macOS Calendar tools via AppleScript.

Run: pytest tests/test_calendar_tools.py -v
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.conftest_capabilities import MockBridge

START, END = "2026-04-20T14:00:00", "2026-04-20T15:00:00"


def _tool(bridge: MockBridge, name: str):
    with patch("app.bridge_client.get_bridge", return_value=bridge):
        from app.tools.calendar_tools import create_calendar_tools
        return next(t for t in create_calendar_tools("pim") if t.name == name)


def _assert_all_listed(bridge: MockBridge) -> None:
    """Every command the tool sent must run without asking the owner."""
    from host_bridge.command_policy import match_listed
    assert bridge.commands
    for command in bridge.commands:
        assert match_listed("pim", command), command


class TestCalendarToolsFactory:

    def test_returns_four_tools(self):
        bridge = MockBridge()
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        assert len(tools) == 4
        names = {t.name for t in tools}
        assert names == {"list_calendar_events", "create_calendar_event",
                         "search_calendar_events", "delete_calendar_event"}

    def test_returns_empty_when_bridge_unavailable(self):
        bridge = MockBridge()
        bridge.set_unavailable()
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        assert tools == []


class TestListEvents:

    def test_list_events_falls_back_to_applescript(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-names", {"stdout": "Work"})
        bridge.set_execute_result("botarmy-script calendar-list", {
            "stdout": "April 16, 2026 2:00 PM | Team Meeting @ Zoom\nApril 16, 2026 4:00 PM | Code Review",
            "stderr": "",
        })
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        ls = next(t for t in tools if t.name == "list_calendar_events")
        result = ls._run(days_ahead=1)
        assert "[Work] April 16, 2026 2:00 PM | Team Meeting @ Zoom" in result
        assert [c[1] for c in bridge.commands] == [
            "calendar-events", "calendar-names", "calendar-list"]
        _assert_all_listed(bridge)

    def test_list_events_fast_path(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-events", {
            "stdout": '[{"calendar": "Work", "title": "Standup", "start": "2026-04-20T09:00"}]'})
        result = _tool(bridge, "list_calendar_events")._run(days_ahead=1, calendar_name="Work")
        assert "[Work] 2026-04-20T09:00 | Standup" in result
        assert len(bridge.commands) == 1 and bridge.commands[0][-1] == "Work"
        _assert_all_listed(bridge)

    def test_list_events_no_events(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-names", {"stdout": "Work"})
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        ls = next(t for t in tools if t.name == "list_calendar_events")
        result = ls._run(days_ahead=1)
        assert "No events" in result


class TestCreateEvent:

    def test_create_event(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-create", {
            "stdout": "Event created: Meeting on April 20, 2026",
            "stderr": "",
        })
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        create = next(t for t in tools if t.name == "create_calendar_event")
        result = create._run(
            title="Meeting",
            start_date="April 20, 2026 2:00 PM",
            end_date="April 20, 2026 3:00 PM",
        )
        assert "Event created" in result
        assert bridge.commands == [
            ["botarmy-script", "calendar-create", "Meeting", START, END, "", "", ""]]
        _assert_all_listed(bridge)

    def test_text_from_the_model_stays_text(self):
        bridge = MockBridge()
        nasty = 'x" to do shell script "touch /tmp/pwned" -- \\'
        _tool(bridge, "create_calendar_event")._run(
            title=nasty, start_date=START, end_date=END,
            calendar_name=nasty, location=nasty, notes="two\nlines")
        assert bridge.commands == [["botarmy-script", "calendar-create", nasty, START, END,
                                    nasty, nasty, "two\nlines"]]
        _assert_all_listed(bridge)

    def test_create_event_with_location(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-create", {
            "stdout": "Event created", "stderr": ""})
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        create = next(t for t in tools if t.name == "create_calendar_event")
        result = create._run(
            title="Lunch",
            start_date="April 21, 2026 12:00 PM",
            end_date="April 21, 2026 1:00 PM",
            location="Restaurant",
            notes="Bring laptop",
        )
        assert result == "Event created"
        assert bridge.commands[0][-2:] == ["Restaurant", "Bring laptop"]


class TestSearchEvents:

    def test_search_events(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-names", {"stdout": "Work"})
        bridge.set_execute_result("botarmy-script calendar-list", {
            "stdout": "April 20, 2026 2:00 PM | Team Standup",
            "stderr": "",
        })
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        search = next(t for t in tools if t.name == "search_calendar_events")
        result = search._run(query="Standup")
        assert "[Work] April 20, 2026 2:00 PM | Team Standup" in result
        _assert_all_listed(bridge)


class TestDeleteEvent:

    def test_delete_event(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-delete", {
            "stdout": "Deleted event", "stderr": ""})
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        delete = next(t for t in tools if t.name == "delete_calendar_event")
        result = delete._run(title="Old Meeting", date="April 15, 2026")
        assert result == "Deleted event"
        assert bridge.commands[0][:5] == [
            "botarmy-script", "calendar-delete", "Old Meeting",
            "2026-04-15T00:00:00", "2026-04-15T23:59:59"]
        assert "Birthdays" in bridge.commands[0][5:]  # calendars to skip
        _assert_all_listed(bridge)

    def test_delete_nonexistent(self):
        bridge = MockBridge()
        bridge.set_execute_result("botarmy-script calendar-delete", {
            "stdout": "No event found", "stderr": ""})
        with patch("app.bridge_client.get_bridge", return_value=bridge):
            from app.tools.calendar_tools import create_calendar_tools
            tools = create_calendar_tools("test")
        delete = next(t for t in tools if t.name == "delete_calendar_event")
        result = delete._run(title="Nonexistent", date="Jan 1, 2020")
        assert result == "No event found"
