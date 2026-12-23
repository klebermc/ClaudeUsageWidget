#!/usr/bin/env python3
"""Tray progress bar showing how much of the current Claude session (5-hour window) is used.

The bar fills as the session is used; the label next to it shows the percentage
used and the time until the window resets. Clicking it opens a menu with details.

Talks to the tray directly over D-Bus (StatusNotifierItem + dbusmenu), so it needs
only python3-gi and python3-cairo, which ship with Ubuntu's desktop.
"""

import argparse
import copy
import datetime as dt
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import cairo
from gi.repository import Gio, GLib

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_PAGE = "https://claude.ai/settings/usage"
# The usage endpoint is the one Claude Code's /usage uses; it requires this beta header.
OAUTH_BETA = "oauth-2025-04-20"

# Polling more often gains nothing (the server value moves slowly) and risks rate limits.
DEFAULT_POLL_S = 120
# The countdown is recomputed locally between polls so the label never looks frozen.
TICK_S = 30

# Fallback colour thresholds (% used); the server sends its own in "meter".
WARN_PCT = 75.0
CRIT_PCT = 90.0


def credentials_path():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(base, ".credentials.json")


def read_token():
    """Return (token, error). Re-read on every poll: Claude Code refreshes the token in place."""
    path = credentials_path()
    try:
        with open(path) as f:
            oauth = json.load(f).get("claudeAiOauth") or {}
    except FileNotFoundError:
        return None, "No Claude Code login found (run `claude` and log in)"
    except (OSError, ValueError):
        return None, "Could not read Claude Code credentials"
    token = oauth.get("accessToken")
    if not token:
        return None, "No Claude Code login found (run `claude` and log in)"
    expires_ms = oauth.get("expiresAt")
    if isinstance(expires_ms, (int, float)) and expires_ms / 1000 < dt.datetime.now().timestamp():
        # Refreshing here would rotate Claude Code's refresh token behind its back.
        return None, "Login token expired: open Claude Code to refresh it"
    return token, None


def fetch_usage(token, timeout=15):
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": "Bearer " + token,
            "anthropic-beta": OAUTH_BETA,
            "User-Agent": "claude-usage-widget",
        },
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        data = json.load(resp)
    if not isinstance(data, dict):
        raise ValueError("unexpected response")
    return data


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib keeps the Authorization header across redirects, even to other hosts.
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def as_pct(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse_time(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


class Snapshot:
    """What the widget shows; built from one API answer or one error."""

    def __init__(self, data=None, error=None):
        self.error = error
        self.fetched = dt.datetime.now(dt.timezone.utc)
        self.session_pct = self.session_reset = None
        self.week_pct = self.week_reset = None
        self.warn, self.crit = WARN_PCT, CRIT_PCT
        if data:
            five = data.get("five_hour") if isinstance(data.get("five_hour"), dict) else {}
            week = data.get("seven_day") if isinstance(data.get("seven_day"), dict) else {}
            meter = data.get("meter") if isinstance(data.get("meter"), dict) else {}
            self.session_pct = as_pct(five.get("utilization"))
            self.session_reset = parse_time(five.get("resets_at"))
            self.week_pct = as_pct(week.get("utilization"))
            self.week_reset = parse_time(week.get("resets_at"))
            self.warn = as_pct(meter.get("warning")) or WARN_PCT
            self.crit = as_pct(meter.get("critical")) or CRIT_PCT
            if self.session_pct is None:
                self.error = "Unexpected response from the usage service"

    @property
    def ok(self):
        return self.session_pct is not None


def fmt_left(reset, now=None):
    if reset is None:
        return "–"
    now = now or dt.datetime.now(dt.timezone.utc)
    mins = max(0, int((reset - now).total_seconds() // 60))
    if mins >= 24 * 60:
        return f"{mins // 1440}d {mins % 1440 // 60}h"
    if mins >= 60:
        return f"{mins // 60}h{mins % 60:02d}m"
    return f"{mins}m"


def fmt_clock(reset):
    if reset is None:
        return ""
    local = reset.astimezone()
    today = dt.datetime.now().astimezone().date()
    return local.strftime("%H:%M") if local.date() == today else local.strftime("%a %H:%M")


def summary_lines(snap):
    """Text used by the menu and by --once."""
    lines = []
    if snap.ok:
        lines.append(f"Session: {snap.session_pct:.0f}% used, {100 - snap.session_pct:.0f}% left")
        if snap.session_reset is None:
            lines.append("No session running: the 5-hour window starts with your next message")
        else:
            lines.append(f"Resets in {fmt_left(snap.session_reset)} (at {fmt_clock(snap.session_reset)})")
        if snap.week_pct is not None:
            lines.append(f"Week: {snap.week_pct:.0f}% used, resets {fmt_clock(snap.week_reset)}")
    if snap.error:
        lines.append(snap.error)
    lines.append("Updated " + snap.fetched.astimezone().strftime("%H:%M"))
    return lines


def label_text(snap):
    if not snap.ok:
        return "Claude –"
    # Between windows the server sends no reset time: the next window starts on first use.
    left = "idle" if snap.session_reset is None else fmt_left(snap.session_reset)
    return f"{snap.session_pct:.0f}% · {left}"


# ---------------------------------------------------------------- icon drawing

def level_colour(snap):
    if not snap.ok:
        return (0.6, 0.6, 0.6)
    if snap.session_pct >= snap.crit:
        return (0.89, 0.26, 0.20)
    if snap.session_pct >= snap.warn:
        return (0.95, 0.65, 0.15)
    return (0.30, 0.78, 0.40)


def draw_bar(size, snap):
    """Return (w, h, ARGB32 bytes in network order) as StatusNotifierItem expects.

    A progress bar that fills left to right as the session is used, matching the % label.
    """
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surf)
    s = size / 22.0  # drawn on a 22 px grid, scaled for HiDPI sizes
    line = max(1.0, 1.4 * s)
    x, y, w, h = 1 * s, 6.5 * s, 20 * s, 9 * s

    # Dark track so the unused part reads as empty on both light and dark panels.
    cr.set_source_rgba(0, 0, 0, 0.35)
    cr.rectangle(x, y, w, h)
    cr.fill()

    pad = line / 2 + 1.0 * s
    inner_w, inner_h = w - 2 * pad, h - 2 * pad
    if snap.ok:
        used = max(0.0, min(100.0, snap.session_pct)) / 100.0
        if used > 0:
            cr.set_source_rgb(*level_colour(snap))
            # At least one pixel, so 1% doesn't look the same as idle.
            cr.rectangle(x + pad, y + pad, max(inner_w * used, 1.0), inner_h)
            cr.fill()

    cr.set_source_rgb(*((0.92, 0.92, 0.92) if snap.ok else (0.6, 0.6, 0.6)))
    cr.set_line_width(line)
    if not snap.ok:
        cr.set_dash([2 * s, 1.5 * s])  # dashed outline = no data
    cr.rectangle(x + line / 2, y + line / 2, w - line, h - line)
    cr.stroke()

    surf.flush()
    stride, raw = surf.get_stride(), bytes(surf.get_data())
    out = bytearray(size * size * 4)
    o = 0
    for row in range(size):
        base = row * stride
        for col in range(size):
            # Cairo stores premultiplied native-endian (BGRA on little-endian) pixels.
            b, g, r, a = raw[base + 4 * col: base + 4 * col + 4]
            if sys.byteorder == "big":
                a, r, g, b = b, g, r, a
            if 0 < a < 255:
                r, g, b = (min(255, c * 255 // a) for c in (r, g, b))
            out[o:o + 4] = bytes((a, r, g, b))
            o += 4
    return size, size, bytes(out)


# ---------------------------------------------------------------- D-Bus tray

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="XAyatanaLabel" type="s" access="read"/>
    <property name="XAyatanaLabelGuide" type="s" access="read"/>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewTitle"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg type="s"/></signal>
    <signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
  </interface>
</node>
"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/>
      <arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
    <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
  </interface>
</node>
"""

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
WATCHER = "org.kde.StatusNotifierWatcher"

# Menu item ids; info lines get ids from INFO_BASE upwards.
ID_REFRESH, ID_OPEN, ID_QUIT, ID_SEP1, ID_SEP2, INFO_BASE = 1, 2, 3, 4, 5, 100


class Tray:
    def __init__(self, poll_s):
        self.poll_s = poll_s
        self.snap = Snapshot(error="Loading…")
        self.revision = 1
        self.fetching = False
        self.last_manual = 0.0
        self.loop = GLib.MainLoop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

        sni = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self.bus.register_object(SNI_PATH, sni, self.on_sni_call, self.on_sni_prop, None)
        self.bus.register_object(MENU_PATH, menu, self.on_menu_call, self.on_menu_prop, None)
        Gio.bus_own_name_on_connection(self.bus, self.bus_name, Gio.BusNameOwnerFlags.NONE, None, None)
        # Re-register whenever the tray host (re)appears, e.g. after a GNOME Shell restart on X11.
        Gio.bus_watch_name_on_connection(
            self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE, self.on_watcher_up, None)

    # -- tray registration
    def on_watcher_up(self, conn, name, owner):
        conn.call(WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                  GLib.Variant("(s)", (self.bus_name,)), None,
                  Gio.DBusCallFlags.NONE, -1, None, None)

    # -- StatusNotifierItem
    def on_sni_prop(self, conn, sender, path, iface, prop):
        if prop == "IconPixmap":
            return GLib.Variant("a(iiay)", [draw_bar(n, self.snap) for n in (22, 32, 44)])
        if prop == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", ("", [], "Claude usage", "\n".join(summary_lines(self.snap))))
        simple = {
            "Category": ("s", "SystemServices"),
            "Id": ("s", "claude-usage-widget"),
            "Title": ("s", "Claude usage"),
            "Status": ("s", "NeedsAttention" if self.snap.ok and self.snap.session_pct >= self.snap.crit else "Active"),
            "IconName": ("s", ""),
            "ItemIsMenu": ("b", True),
            "Menu": ("o", MENU_PATH),
            "XAyatanaLabel": ("s", label_text(self.snap)),
            "XAyatanaLabelGuide": ("s", "100% · 4h59m"),
        }
        if prop in simple:
            return GLib.Variant(*simple[prop])
        return None

    def on_sni_call(self, conn, sender, path, iface, method, params, invocation):
        if method in ("Activate", "SecondaryActivate"):
            self.manual_refresh()
        invocation.return_value(None)

    # -- dbusmenu
    def menu_items(self):
        items = [(INFO_BASE + i, {"label": GLib.Variant("s", t), "enabled": GLib.Variant("b", False)})
                 for i, t in enumerate(summary_lines(self.snap))]
        items += [
            (ID_SEP1, {"type": GLib.Variant("s", "separator")}),
            (ID_REFRESH, {"label": GLib.Variant("s", "Refresh now")}),
            (ID_OPEN, {"label": GLib.Variant("s", "Open usage page")}),
            (ID_SEP2, {"type": GLib.Variant("s", "separator")}),
            (ID_QUIT, {"label": GLib.Variant("s", "Quit")}),
        ]
        return items

    def layout(self):
        children = [GLib.Variant("(ia{sv}av)", (i, props, [])) for i, props in self.menu_items()]
        root = (0, {"children-display": GLib.Variant("s", "submenu")}, children)
        return GLib.Variant("(u(ia{sv}av))", (self.revision, root))

    def on_menu_prop(self, conn, sender, path, iface, prop):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(prop)

    def on_menu_call(self, conn, sender, path, iface, method, params, invocation):
        if method == "GetLayout":
            invocation.return_value(self.layout())
        elif method == "GetGroupProperties":
            ids = set(params.unpack()[0])
            props = [(i, p) for i, p in self.menu_items() if not ids or i in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (props,)))
        elif method == "GetProperty":
            item_id, name = params.unpack()
            props = dict(self.menu_items()).get(item_id, {})
            invocation.return_value(GLib.Variant("(v)", (props.get(name, GLib.Variant("s", "")),)))
        elif method == "Event":
            item_id, event = params.unpack()[:2]
            invocation.return_value(None)
            if event == "clicked":
                self.on_click(item_id)
        elif method == "EventGroup":
            for item_id, event, _data, _ts in params.unpack()[0]:
                if event == "clicked":
                    self.on_click(item_id)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_value(None)

    def on_click(self, item_id):
        if item_id == ID_REFRESH:
            self.manual_refresh()
        elif item_id == ID_OPEN:
            subprocess.Popen(["xdg-open", USAGE_PAGE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif item_id == ID_QUIT:
            self.loop.quit()

    # -- updates
    def emit(self, signal, params=None):
        self.bus.emit_signal(None, SNI_PATH, "org.kde.StatusNotifierItem", signal, params)

    def redraw(self):
        self.revision += 1
        self.emit("NewIcon")
        self.emit("NewToolTip")
        self.emit("XAyatanaNewLabel", GLib.Variant("(ss)", (label_text(self.snap), "100% · 4h59m")))
        self.emit("NewStatus", GLib.Variant("(s)", (self.on_sni_prop(None, None, None, None, "Status").unpack(),)))
        self.bus.emit_signal(None, MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                             GLib.Variant("(ui)", (self.revision, 0)))

    def manual_refresh(self):
        # Any process on the session bus can click; don't let it hammer the server.
        now = GLib.get_monotonic_time() / 1e6
        if now - self.last_manual >= 10:
            self.last_manual = now
            self.refresh()

    def refresh(self):
        # Network I/O in a thread so a slow request never freezes the tray item.
        if self.fetching:
            return True
        self.fetching = True
        threading.Thread(target=self._fetch, daemon=True).start()
        return True

    def _fetch(self):
        try:
            snap = poll_once(self.snap)
        except Exception:  # never leave self.fetching stuck: the widget would stop polling
            snap = Snapshot(error="Unexpected error while updating")
        GLib.idle_add(self._apply, snap)

    def _apply(self, snap):
        self.fetching = False
        self.snap = snap
        self.redraw()
        return False

    def tick(self):
        self.redraw()
        return True

    def run(self):
        self.refresh()
        GLib.timeout_add_seconds(self.poll_s, self.refresh)
        GLib.timeout_add_seconds(TICK_S, self.tick)
        self.loop.run()


def poll_once(previous=None):
    """Fetch a fresh snapshot; on a transient failure keep the last numbers and add the error."""
    token, err = read_token()
    if token:
        try:
            return Snapshot(fetch_usage(token))
        except urllib.error.HTTPError as e:
            err = ("Login rejected: open Claude Code to refresh it" if e.code in (401, 403)
                   else f"Usage service error (HTTP {e.code})")
        except (urllib.error.URLError, OSError, ValueError):
            err = "Offline: showing last known values"
    if previous is not None and previous.ok:
        stale = copy.copy(previous)  # the main loop is still drawing from `previous`
        stale.error = err
        return stale
    return Snapshot(error=err)


def env_poll():
    v = os.environ.get("CLAUDE_USAGE_POLL", "")
    return int(v) if v.isdigit() else DEFAULT_POLL_S


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="print the current usage and exit (no tray)")
    ap.add_argument("--poll", type=int, default=env_poll(),
                    help=f"seconds between server polls (default {DEFAULT_POLL_S}, minimum 60)")
    args = ap.parse_args()
    if args.once:
        snap = poll_once()
        print(label_text(snap))
        print("\n".join(summary_lines(snap)))
        return 0 if snap.ok else 1
    Tray(max(60, args.poll)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
