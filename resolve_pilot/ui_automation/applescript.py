"""macOS UI automation for DaVinci Resolve via AppleScript / System Events.

Resolve has no native AppleScript dictionary, so we drive it through System
Events. This unlocks features the scripting API exposes weakly or not at all:
Magic Mask, Smart Reframe, Voice Isolation toggles, dialog dismissal, page
switching when scripting is disabled (Free edition).

Requires Accessibility permission for the host process (Terminal / Claude /
the MCP server). On first run macOS will prompt; user must approve.
"""
from __future__ import annotations

import re
import os
import sys
import logging
import threading
import subprocess
import time
from typing import Literal

Page = Literal["media", "cut", "edit", "fusion", "color", "fairlight", "deliver"]
RESOLVE_BUNDLE_ID = "com.blackmagic-design.DaVinciResolve"
_activation = threading.local()

_PAGE_SHORTCUTS: dict[Page, tuple[str, str]] = {
    # (key, modifiers) — Resolve default page shortcuts. User-customized keymaps
    # will need overrides; we expose them as defaults.
    "media":    ("2", "shift+command"),
    "cut":      ("3", "shift+command"),
    "edit":     ("4", "shift+command"),
    "fusion":   ("5", "shift+command"),
    "color":    ("6", "shift+command"),
    "fairlight":("7", "shift+command"),
    "deliver":  ("8", "shift+command"),
}


class UIAutomationError(RuntimeError):
    pass


class StudioOnlyFeature(UIAutomationError):
    """Resolve Free answered a menu click with its 'upgrade to Studio' dialog."""


# Resolve Free's upsell dialog, shown when a Studio-only feature is invoked.
_UPSELL_WINDOW = "Message"
_UPSELL_TEXT = "reached a limitation"
_UPSELL_DISMISS = "Not Yet"


def osascript(script: str, timeout: float = 15.0, on_stdin: bool = False) -> str:
    """Run an AppleScript and return its stdout. Raises on non-zero exit.

    `on_stdin` hands the script over on standard input instead of the command line,
    whose length the system limits; for scripts that carry a lot of text.
    """
    try:
        proc = subprocess.run(
            ["osascript", "-"] if on_stdin else ["osascript", "-e", script],
            input=script if on_stdin else None,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise UIAutomationError(f"osascript timed out after {timeout}s") from e
    if proc.returncode != 0:
        raise UIAutomationError(
            f"osascript failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def resolve_pid(*, fallback_pgrep: bool = True) -> int | None:
    """PID of DaVinci Resolve on macOS without System Events TCC prompts, or None if closed."""
    try:
        proc = subprocess.run(
            ["lsappinfo", "info", "-only", "pid", "-app", RESOLVE_BUNDLE_ID],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        if proc.returncode == 0:
            match = re.search(r'(?:"pid"|\bpid)\s*=\s*(\d+)', proc.stdout)
            return int(match.group(1)) if match else None
        err = proc.stderr.strip() or f"lsappinfo exited with {proc.returncode}"
    except (OSError, subprocess.TimeoutExpired) as e:
        err = str(e)
    if not fallback_pgrep:
        return None
    try:
        pg = subprocess.run(
            ["pgrep", "-x", "Resolve"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UIAutomationError(f"Could not check whether Resolve is running ({err}; pgrep: {e})") from e
    if pg.returncode == 0:
        for line in pg.stdout.splitlines():
            if line.strip().isdigit():
                return int(line.strip())
        return None
    if pg.returncode == 1:
        return None
    raise UIAutomationError(
        f"Could not check whether Resolve is running ({err}; pgrep exit {pg.returncode}: {pg.stderr.strip()})"
    )


def is_resolve_running() -> bool:
    return resolve_pid() is not None


def frontmost_bundle_id() -> str | None:
    """Bundle identifier of the frontmost application, or None if it cannot be read."""
    try:
        front = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True,
                               timeout=1.0, check=False)
        if front.returncode != 0:
            return None
        asn = re.search(r"(ASN:\S+)", front.stdout)
        if asn is None:
            return None
        info = subprocess.run(["lsappinfo", "info", "-only", "bundleid", asn.group(1)],
                              capture_output=True, text=True, timeout=1.0, check=False)
        if info.returncode != 0:
            return None
        bundle = re.search(r'(?:"CFBundleIdentifier"|\bbundleID)\s*=\s*"([^"]+)"', info.stdout)
        return bundle.group(1) if bundle else None
    except (OSError, subprocess.TimeoutExpired):
        return None


_last_activate_error: str | None = None


def focus_resolve(wait: bool = True, timeout: float = 3.0, poll: float = 0.1) -> bool:
    """Bring DaVinci Resolve to the front; return whether it actually is frontmost.

    Keystrokes and menu clicks go to whatever app is frontmost, so callers must not
    send them when this returns False (another app would receive them blind).
    """
    global _last_activate_error
    _last_activate_error = None
    try:
        osascript(f'tell application id {_as_quoted(RESOLVE_BUNDLE_ID)} to activate')
        _activation.result = "AppleScript activation returned successfully"
    except UIAutomationError as exc:
        _last_activate_error = str(exc)
        _activation.result = f"AppleScript activation failed: {exc}"
        return False
    deadline = time.monotonic() + (max(0.0, timeout) if wait else 0.0)
    while True:
        if frontmost_bundle_id() == RESOLVE_BUNDLE_ID:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.0, poll))


def _as_quoted(value: str) -> str:
    """``value`` as an AppleScript string literal (quotes and backslashes escaped)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mods_to_using(mods: str) -> str:
    """Convert 'shift+command' style into AppleScript 'using' clause."""
    parts = [m.strip().lower() for m in mods.split("+") if m.strip()]
    mapping = {
        "command": "command down",
        "cmd": "command down",
        "shift": "shift down",
        "option": "option down",
        "opt": "option down",
        "alt": "option down",
        "control": "control down",
        "ctrl": "control down",
        "ctl": "control down",
    }
    unknown = [p for p in parts if p not in mapping]
    if unknown:
        raise UIAutomationError(
            f"Unknown modifier(s): {', '.join(unknown)}. Use command, shift, option or control.")
    pieces = [mapping[p] for p in parts]
    if not pieces:
        return ""
    return "using {" + ", ".join(pieces) + "}"


_KEY_CODES = {
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}



def _diagnostics(method: str, result: str, before: str | None) -> str:
    from . import ax
    return (f"executable={sys.executable}; realpath={os.path.realpath(sys.executable)}; "
            f"AXIsProcessTrusted={ax.available()}; frontmost before={before}; "
            f"frontmost after={frontmost_bundle_id()}; Resolve pids={_resolve_pids()}; "
            f"method={method}; result={result}")


def _resolve_pids() -> list[int]:
    try:
        import AppKit
        return [int(app.processIdentifier()) for app in
                AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(RESOLVE_BUNDLE_ID)]
    except (ImportError, AttributeError, OSError):
        try:
            out = subprocess.run(["pgrep", "-x", "Resolve"], capture_output=True,
                                 text=True, timeout=1, check=False)
            return [int(pid) for pid in out.stdout.split() if pid.isdigit()]
        except (OSError, subprocess.SubprocessError):
            return []


def _background_menu(path: list[str], pid: int) -> None:
    """Walk AX children without opening menus or activating the application."""
    from . import ax
    current = ax.application(pid).get("AXMenuBar")
    if current is None:
        raise UIAutomationError("Resolve has no accessible menu bar")
    for label in path:
        wanted = _normalize_menu_label(label)
        # Menu containers can be nested between named menu items.
        pending = list(current.get("AXChildren") or [])
        found = None
        while pending:
            item = pending.pop(0)
            if item.get("AXTitle") == wanted:
                found = item
                break
            if item.get("AXRole") in ("AXMenu", "AXMenuBar"):
                pending.extend(item.get("AXChildren") or [])
        if found is None:
            raise UIAutomationError(f"Menu item not accessible: {wanted}")
        current = found
    if current.get("AXEnabled") is False:
        raise UIAutomationError("Menu item is disabled")
    # Once the final press is attempted its outcome may be ambiguous; never repeat it.
    try:
        current.perform("AXPress")
    except Exception as exc:
        raise _AmbiguousPress(str(exc)) from exc


class _AmbiguousPress(UIAutomationError):
    pass


def _background_key(key: str, modifiers: str, pid: int) -> bool:
    """Post a key pair; success means posted, not that Resolve acted on it."""
    try:
        import Quartz
    except ImportError:
        return False
    codes = {"a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6,
             "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
             "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20,
             "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28,
             "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37,
             "j": 38, "k": 40, "n": 45, "m": 46}
    code = _KEY_CODES.get(key.lower()) if len(key) != 1 else codes.get(key.lower())
    if code is None or not pid:
        return False
    flags = 0
    for mod in modifiers.lower().split("+"):
        mod = mod.strip()
        if mod in ("command", "cmd"):
            flags |= Quartz.kCGEventFlagMaskCommand
        elif mod == "shift":
            flags |= Quartz.kCGEventFlagMaskShift
        elif mod in ("option", "opt", "alt"):
            flags |= Quartz.kCGEventFlagMaskAlternate
        elif mod in ("control", "ctrl", "ctl"):
            flags |= Quartz.kCGEventFlagMaskControl
    if len(key) == 1 and key.isupper():
        flags |= Quartz.kCGEventFlagMaskShift
    events = [Quartz.CGEventCreateKeyboardEvent(None, code, down) for down in (True, False)]
    if not all(events):
        return False
    for event in events:
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPostToPid(pid, event)
    return True


def _failure(action: str, before: str | None, direct: str) -> UIAutomationError:
    extra = (f" ({_last_activate_error})"
             if _last_activate_error and ("-1743" in _last_activate_error or "apple events" in _last_activate_error.lower())
             else "")
    return UIAutomationError(
        f"DaVinci Resolve did not become frontmost; {action} not sent.{extra} "
        + _diagnostics("AX/CGEventPostToPid; AppleScript activate by bundle id",
                       direct + "; " + getattr(_activation, "result", "activation result unavailable")
                       + "; activation did not reach front", before))

def send_keystroke(key: str, modifiers: str = "") -> None:
    """Send a single keystroke (with optional modifiers) to Resolve.

    Raises UIAutomationError, without typing anything, if Resolve cannot be made
    frontmost or a modifier name is unknown.

    `key` is a single character or a special key name like 'tab', 'space',
    'return', 'escape', 'left'/'right'/'up'/'down', 'f1'..'f12'.
    """
    using = _mods_to_using(modifiers)
    if len(key) == 1:
        cmd = f"keystroke {_as_quoted(key)}"
    else:
        code = _KEY_CODES.get(key.lower())
        if code is None:
            raise UIAutomationError(f"Unknown key name: {key}")
        cmd = f"key code {code}"
    before = frontmost_bundle_id()
    pids = _resolve_pids()
    if pids and _background_key(key, modifiers, pids[0]):
        logging.getLogger(__name__).info("keystroke posted to Resolve pid %s; acceptance unknown", pids[0])
        return
    if not focus_resolve():
        raise _failure("keystroke", before, "CGEvent unavailable or unsupported key")
    # Scoped to Resolve's process so the keystroke cannot land in another app.
    script = f'''
tell application "System Events"
    tell process "Resolve"
        set frontmost to true
        {cmd} {using}
    end tell
end tell
'''
    try:
        osascript(script)
    except UIAutomationError as exc:
        raise UIAutomationError(str(exc) + "; " + _diagnostics(
            "AppleScript activation and System Events keystroke", str(exc), before)) from exc


def open_page(page: Page) -> None:
    """Switch Resolve to the named page (works in Free edition)."""
    if page not in _PAGE_SHORTCUTS:
        raise UIAutomationError(f"Unknown page: {page}")
    key, mods = _PAGE_SHORTCUTS[page]
    send_keystroke(key, mods)


def _normalize_menu_label(label: str) -> str:
    """Resolve labels end in a single '…' character; accept '...' as well."""
    if label.endswith("..."):
        return label[:-3] + "…"
    return label


def menu_pick(menu_path: list[str]) -> None:
    """Click a menu item by path, e.g. ['File', 'Import', 'Timeline...'].

    A trailing '...' is matched against Resolve's '…'. Uses System Events
    accessibility. Requires Accessibility permission.

    Raises StudioOnlyFeature (after dismissing the dialog) when Resolve Free
    responds with its upgrade-to-Studio message.
    """
    if not menu_path:
        raise UIAutomationError("Empty menu path")
    before = frontmost_bundle_id()
    pids = _resolve_pids()
    direct = "no Resolve process"
    if pids:
        try:
            _background_menu(menu_path, pids[0])
            logging.getLogger(__name__).info("menu AXPress sent to Resolve pid %s", pids[0])
            return
        except _AmbiguousPress as exc:
            raise UIAutomationError("Menu press outcome unknown; not retried. " +
                                    _diagnostics("AXPress", str(exc), before)) from exc
        except Exception as exc:
            direct = f"AX menu lookup failed: {exc}"
    if not focus_resolve():
        raise _failure("menu click", before, direct)
    path_quoted = [_as_quoted(_normalize_menu_label(m)) for m in menu_path]
    parts = [f'click menu bar item {path_quoted[0]} of menu bar 1']
    cur = f'menu bar item {path_quoted[0]} of menu bar 1'
    last = len(path_quoted) - 1
    for i, m in enumerate(path_quoted[1:], start=1):
        parts.append(f'click menu item {m} of menu 1 of {cur}')
        if i < last:
            cur = f'menu item {m} of menu 1 of {cur}'
    body = "\n            ".join(parts)
    script = f'''
tell application "System Events"
    tell process "Resolve"
        set frontmost to true
        {body}
        repeat 8 times
            delay 0.15
            try
                set msg to (value of static texts of window "{_UPSELL_WINDOW}") as text
                if msg contains "{_UPSELL_TEXT}" then
                    click button "{_UPSELL_DISMISS}" of window "{_UPSELL_WINDOW}"
                    return "STUDIO_ONLY"
                end if
            end try
        end repeat
    end tell
end tell
'''
    try:
        result = osascript(script)
    except UIAutomationError as exc:
        raise UIAutomationError(str(exc) + "; " + _diagnostics(
            "AX menu; AppleScript activation and System Events", direct + "; " + str(exc), before)) from exc
    if result == "STUDIO_ONLY":
        raise StudioOnlyFeature(
            f"'{' > '.join(menu_path)}' is a Studio-only feature: Resolve Free "
            f"showed its upgrade dialog (dismissed with '{_UPSELL_DISMISS}')."
        )
