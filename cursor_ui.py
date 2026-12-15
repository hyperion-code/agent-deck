"""Read Cursor's accessible sidebar and target its native voice controls."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time
from typing import Any

import comtypes
import comtypes.client


UIA = comtypes.client.GetModule("UIAutomationCore.dll")
SIDEBAR_LABELS = {
    "In progress": "active",
    "Needs attention": "wait",
    "Error": "wait",
    "Completed": "done",
    "Completed, unread": "unread",
}
VOICE_SUBMIT = {"Send message", "Queue message", "Steer message"}
VOICE_BUTTONS = VOICE_SUBMIT | {
    "Start voice input", "Send voice input", "Stop recording", "Cancel recording",
}


@contextmanager
def automation():
    # Each polling / button callback thread needs its own COM apartment.
    comtypes.CoInitialize()
    try:
        yield comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
    finally:
        comtypes.CoUninitialize()


def _find(client, hwnd, kind, names):
    condition = client.CreateFalseCondition()
    for name in names:
        condition = client.CreateOrCondition(
            condition, client.CreatePropertyCondition(UIA.UIA_NamePropertyId, name)
        )
    condition = client.CreateAndCondition(
        client.CreatePropertyCondition(UIA.UIA_ControlTypePropertyId, kind), condition
    )
    root = client.ElementFromHandle(hwnd)
    matches = root.FindAll(UIA.TreeScope_Descendants, condition)
    return [matches.GetElement(i) for i in range(matches.Length)]


def sidebar_statuses(client, windows: list[int]) -> dict[str, str]:
    """Read status icons next to chat buttons, including scrolled-off rows."""
    statuses = {}
    walker = client.ControlViewWalker
    for hwnd in windows:
        try:
            for icon in _find(client, hwnd, UIA.UIA_ImageControlTypeId, SIDEBAR_LABELS):
                button = walker.GetNextSiblingElement(icon)
                if not button or button.CurrentControlType != UIA.UIA_ButtonControlTypeId:
                    continue
                if "ui-sidebar-menu-button-trigger" not in button.CurrentClassName.split():
                    continue
                title = button.CurrentName
                status = SIDEBAR_LABELS.get(icon.CurrentName)
                if title and status:
                    # Never assign one chat's status to another with the same name.
                    statuses[title] = status if title not in statuses else None
        except comtypes.COMError:
            # A window or row was removed while enumerating.
            continue
    return {name: state for name, state in statuses.items() if state}


def voice_target(buttons: list[Any]) -> tuple[str, Any] | None:
    """Only use the generic submit button beside a live recording's Stop button."""
    visible = [
        b for b in buttons if not b.CurrentIsOffscreen and b.CurrentIsEnabled
    ]
    for button in visible:
        if button.CurrentName == "Send voice input":
            return "send", button
    for stop in visible:
        if stop.CurrentName != "Stop recording":
            continue
        bounds = stop.CurrentBoundingRectangle
        height = bounds.bottom - bounds.top
        for button in visible:
            if button.CurrentName not in VOICE_SUBMIT:
                continue
            other = button.CurrentBoundingRectangle
            if (
                abs(other.top - bounds.top) < height / 2
                and 0 <= other.left - bounds.right <= 2 * height
            ):
                return "send", button
    if any(b.CurrentName in {"Stop recording", "Cancel recording"} for b in visible):
        return "busy", None
    for button in visible:
        if button.CurrentName == "Start voice input":
            return "start", button
    return None


def find_voice_target(client, windows: list[int]):
    """A recording takes precedence over an idle mic in another window."""
    start = None
    for hwnd in windows:
        buttons = _find(client, hwnd, UIA.UIA_ButtonControlTypeId, VOICE_BUTTONS)
        target = voice_target(buttons)
        if target:
            action, button = target
            if action != "start":
                return hwnd, action, button
            if start is None:
                start = hwnd, action, button
    return start


def click_voice_button(client, hwnd: int, expected: str) -> bool:
    # Recheck after focusing. Electron's voice controls rely on pointer events.
    user32 = ctypes.windll.user32
    user32.SetThreadDpiAwarenessContext.restype = wintypes.HANDLE
    previous = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    try:
        target = find_voice_target(client, [hwnd])
        if not target or target[1] != expected or target[2] is None:
            return False
        bounds = target[2].CurrentBoundingRectangle
        if bounds.right <= bounds.left or bounds.bottom <= bounds.top:
            return False
        point = wintypes.POINT(
            (bounds.left + bounds.right) // 2, (bounds.top + bounds.bottom) // 2
        )
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        if (
            user32.GetForegroundWindow() != hwnd
            or user32.GetAncestor(user32.WindowFromPoint(point), 2) != hwnd
        ):
            return False
        if not user32.SetCursorPos(point.x, point.y):
            return False
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        return True
    finally:
        if previous:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(previous))
