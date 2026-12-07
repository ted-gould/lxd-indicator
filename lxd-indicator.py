#!/usr/bin/env python3
"""System tray indicator showing the state of local and remote LXD instances."""

import concurrent.futures
import functools
import hashlib
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlparse

import gi

gi.require_version("Gtk", "3.0")
try:
    # Ubuntu 24.04+ ships the Ayatana fork; the old libappindicator is gone.
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except (ValueError, ImportError):
    gi.require_version("AppIndicator3", "0.1")
    from gi.repository import AppIndicator3
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk

try:
    # The terminal widget behind GNOME Terminal; optional, for "Terminal".
    gi.require_version("Vte", "2.91")
    from gi.repository import Vte
except (ValueError, ImportError):
    Vte = None

try:
    # SPICE client widgets (spice-gtk); optional, for a VM's "Console".
    gi.require_version("SpiceClientGLib", "2.0")
    gi.require_version("SpiceClientGtk", "3.0")
    from gi.repository import SpiceClientGLib, SpiceClientGtk
except (ValueError, ImportError):
    SpiceClientGLib = SpiceClientGtk = None

import requests.certs
import yaml
from pylxd import Client
from pylxd.client import EventType
from pylxd.exceptions import ClientConnectionFailed, LXDAPIException, NotFound
from ws4py.client import WebSocketBaseClient
from ws4py.client.threadedclient import WebSocketClient
from ws4py.exc import HandshakeError

APPINDICATOR_ID = "lxd-status-indicator"
APP_NAME = "lxd-indicator"
REFRESH_INTERVAL = 10  # seconds
REMOTE_TIMEOUT = 5  # seconds; keeps an unreachable remote from stalling refreshes
EVENT_RETRY_INTERVAL = 5  # seconds between attempts to reopen the LXD event stream
# Changes seen this soon after launch only set the baseline: no notifications
# for everything that "appears" or settles while the indicator starts up.
STARTUP_QUIET_PERIOD = 15  # seconds
# Changes to the same instance this close together update one notification
# (e.g. "New Machine: foo" becomes "Created and started") instead of stacking.
NOTIFICATION_MERGE_WINDOW = 30  # seconds

# Freedesktop notification service (allowed by the snap's `desktop` plug).
NOTIFY_BUS_NAME = "org.freedesktop.Notifications"
NOTIFY_OBJECT_PATH = "/org/freedesktop/Notifications"
NOTIFY_IFACE = "org.freedesktop.Notifications"
# snapd installs the launcher as <snap>_<app>.desktop.
DESKTOP_ENTRY = (
    f"{os.environ['SNAP_NAME']}_{APP_NAME}" if os.environ.get("SNAP_NAME") else APP_NAME
)

SNAP_DIR = os.environ.get("SNAP")
# Snap plugs the indicator can't work without; checked at startup. Each is
# connected to the slot of the same name (lxd-indicator:lxd -> lxd:lxd).
REQUIRED_PLUGS = ("lxd",)
# Dialog response for the missing-plugs dialog's "Open App Center" button.
RESPONSE_APP_CENTER = 1
# In the snap the icons sit at $SNAP; in a source checkout, next to this file.
ICON_DIR = SNAP_DIR or os.path.dirname(os.path.abspath(__file__))
# Panel icon: a symbolic icon the panel recolors to match its own text, so it
# stays visible on light and dark panels alike. The snap build turns
# ICON_THEME_DIR/hicolor into a real icon theme (index.theme and cache), and the
# icon is passed by name with that directory as the theme path; the panel only
# searches a theme path that holds an index.theme. A source checkout has no
# index.theme, so there the file path is passed instead.
ICON_THEME_DIR = os.path.join(ICON_DIR, "icons")
ICON_NORMAL_NAME = "lxd-indicator-symbolic"
ICON_NORMAL_FILE = os.path.join(
    ICON_THEME_DIR, "hicolor", "scalable", "apps", f"{ICON_NORMAL_NAME}.svg"
)
ICON_THEME_INDEX = os.path.join(ICON_THEME_DIR, "hicolor", "index.theme")
ICON_ALERT = os.path.join(ICON_DIR, "lxd_logo.svg")  # orange, full color

# Candidate LXD unix sockets, in order of preference. Inside a strict snap the
# `lxd` interface only grants access to the LXD snap's socket.
LXD_SOCKET_CANDIDATES = [
    "/var/snap/lxd/common/lxd/unix.socket",
    "/var/lib/lxd/unix.socket",
]

# The lxc client's configuration directory, which lists the remotes along with
# the client certificate and pinned server certificates, relative to the real
# home directory (inside a snap $HOME points at the snap's private data). The
# snap's `lxc-config` personal-files plug grants read access to these.
REAL_HOME = os.environ.get("SNAP_REAL_HOME") or os.path.expanduser("~")
LXC_CONFIG_CANDIDATES = [
    os.path.join(REAL_HOME, "snap", "lxd", "common", "config"),
    os.path.join(REAL_HOME, ".config", "lxc"),
]

AUTOSTART_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "autostart"
)
AUTOSTART_FILE = os.path.join(AUTOSTART_DIR, f"{APP_NAME}.desktop")

# The shell started by "Terminal": a login shell for root, as `lxc shell`
# starts (its alias is `exec @ARGS@ -- su -l`); su keeps TERM. Images
# without su get a plain login sh instead.
TERMINAL_COMMAND = [
    "sh",
    "-c",
    "if command -v su >/dev/null 2>&1; then exec su -l; fi; exec sh -l",
]
TERMINAL_TERM = "xterm-256color"  # what VTE emulates
TERMINAL_SCROLLBACK = 10000  # lines
SIGHUP = int(signal.SIGHUP)

# "Console" shows a virtual machine's screen: LXD exports it over SPICE, as
# `lxc console --type=vga` uses it. Containers have no screen.
VM_TYPE = "virtual-machine"
CONSOLE_EXTENSION = "console_vga_type"  # LXD API extension for VGA consoles
CONSOLE_BUFFER = 65536  # bytes read at a time from a SPICE connection

# Freedesktop icon names for instance states; others (transitional or
# unknown) get ICON_PENDING.
STATUS_ICONS = {
    "running": "media-playback-start-symbolic",
    "stopped": "media-playback-stop-symbolic",
    "frozen": "media-playback-pause-symbolic",
}
ICON_PENDING = "view-refresh-symbolic"
# Longest server-supplied error shown in a notification.
MAX_ERROR_LENGTH = 300


def _normal_icon():
    """The panel icon: its theme name when the icon theme is built, else a path."""
    return ICON_NORMAL_NAME if os.path.isfile(ICON_THEME_INDEX) else ICON_NORMAL_FILE


def _lxd_socket_path():
    if "LXD_DIR" in os.environ:
        return os.path.join(os.environ["LXD_DIR"], "unix.socket")
    for path in LXD_SOCKET_CANDIDATES:
        if os.path.exists(path):
            return path
    return LXD_SOCKET_CANDIDATES[0]


def _snap_plug_connected(plug):
    """Returns True/False for a snap plug's connection state, None if unknown."""
    if not SNAP_DIR:
        return None
    try:
        result = subprocess.run(
            ["snapctl", "is-connected", plug], capture_output=True, timeout=5
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def _connect_command(plug, slot=""):
    """The command that connects one of this snap's plugs."""
    snap = os.environ.get("SNAP_INSTANCE_NAME") or "lxd-indicator"
    return f"sudo snap connect {snap}:{plug} {slot}".rstrip()


def _missing_required_plugs():
    """The REQUIRED_PLUGS known to be disconnected (none outside the snap)."""
    return [plug for plug in REQUIRED_PLUGS if _snap_plug_connected(plug) is False]


def _open_app_center():
    """Opens the snap's App Center page, where its permissions can be changed."""
    snap = os.environ.get("SNAP_NAME") or "lxd-indicator"
    try:
        # In the snap this goes through snapd's launcher, which allows snap://.
        Gio.AppInfo.launch_default_for_uri(f"snap://{snap}", None)
    except GLib.Error as e:
        print(f"Failed to open App Center: {e.message}")


def _required_plugs_dialog(missing):
    dialog = Gtk.MessageDialog(
        message_type=Gtk.MessageType.ERROR,
        buttons=Gtk.ButtonsType.NONE,
        text="LXD Indicator can't access LXD",
    )
    dialog.set_title("LXD Indicator")
    dialog.format_secondary_text(
        "The snap's lxd interface isn't connected. Connect it by running "
        "this in a terminal, or in App Center, then choose Check Again:"
    )
    commands = Gtk.Label(
        label="\n".join(_connect_command(plug, plug) for plug in missing)
    )
    commands.set_selectable(True)
    commands.get_style_context().add_class("monospace")
    dialog.get_message_area().pack_start(commands, False, False, 0)
    commands.show()
    dialog.add_button("_Quit", Gtk.ResponseType.CLOSE)
    dialog.add_button("Open _App Center", RESPONSE_APP_CENTER)
    dialog.add_button("_Check Again", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    return dialog


def ensure_required_plugs():
    """Returns True once the required plugs are connected.

    While any is known to be disconnected, a dialog says how to connect it,
    offering App Center and a re-check; False if the user gives up. snapd
    has no way for a snap to ask for its own connection (snapctl can only
    query), so the user has to make it.
    """
    missing = _missing_required_plugs()
    while missing:
        print(f"Error: required interfaces not connected: {', '.join(missing)}")
        dialog = _required_plugs_dialog(missing)
        response = dialog.run()
        while response == RESPONSE_APP_CENTER:
            _open_app_center()
            response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return False
        missing = _missing_required_plugs()
    return True


def _diagnose_connection_failure(socket_path, error):
    """Turns a low-level connection failure into an actionable message."""
    if _snap_plug_connected("lxd") is False:
        return "LXD interface not connected. Run: " + _connect_command("lxd", "lxd")
    if not os.path.exists(socket_path):
        return f"LXD socket not found at {socket_path}. Is LXD installed and running?"
    if "Permission denied" in str(error) or not os.access(
        socket_path, os.R_OK | os.W_OK
    ):
        return (
            "Permission denied on the LXD socket. Add yourself to the 'lxd' group "
            "(sudo usermod -aG lxd $USER) and log out and back in."
        )
    return f"LXD connection failed: {error}"


def _lxc_config_dir():
    if "LXD_CONF" in os.environ:
        return os.environ["LXD_CONF"]
    for path in LXC_CONFIG_CANDIDATES:
        if os.path.exists(os.path.join(path, "config.yml")):
            return path
    return None


def _load_remotes():
    """Returns (config_dir, {name: remote}) for remotes that can host instances.

    Raises OSError or yaml.YAMLError if the config exists but can't be read.
    """
    config_dir = _lxc_config_dir()
    if not config_dir:
        return None, {}
    config_file = os.path.join(config_dir, "config.yml")
    if not os.path.exists(config_file):
        return config_dir, {}
    with open(config_file) as f:
        config = yaml.safe_load(f) or {}

    remotes = {}
    for name, remote in (config.get("remotes") or {}).items():
        if not isinstance(remote, dict) or name == "local":
            continue
        addr = remote.get("addr") or ""
        # Image servers (simplestreams, public remotes) have no instances, and
        # unix:// remotes are the local daemon, which is listed already.
        if (
            remote.get("protocol", "lxd") != "lxd"
            or remote.get("public")
            or not addr.startswith("https://")
        ):
            continue
        if remote.get("auth_type") == "oidc":
            print(f"Skipping remote {name}: OIDC authentication is not supported.")
            continue
        remotes[name] = remote
    return config_dir, remotes


def _instance_dicts(remote, client):
    return [
        {
            "remote": remote,
            "name": item.name,
            "status": item.status.lower(),
            "type": getattr(item, "type", None) or "container",
        }
        for item in client.instances.all()
    ]


def _instance_label(remote, name):
    return name if remote is None else f"{remote}:{name}"


def _sort_key(info):
    # Local instances first, then each remote in alphabetical order.
    return (info["remote"] is not None, info["remote"] or "", info["name"])


def _instance_changes(previous, current):
    """Returns [(name, [change, ...])] between two {name: status} snapshots.

    Changes are "created", "started", "stopped", "frozen", "thawed" and
    "deleted". Thawing a frozen instance is "thawed", not "started".
    """
    changes = []
    for name in sorted(set(previous) | set(current)):
        old, status = previous.get(name), current.get(name)
        found = []
        if status is None:
            found.append("deleted")
        elif old is None:
            found.append("created")
        if status == "running" and old == "frozen":
            found.append("thawed")
        elif status == "running" and old != "running":
            found.append("started")
        elif status == "stopped" and old not in (None, "stopped"):
            found.append("stopped")
        elif status == "frozen" and old not in (None, "frozen"):
            found.append("frozen")
        if found:
            changes.append((name, found))
    return changes


# Instance actions in the menu: (pylxd method, menu label, statuses it's for).
INSTANCE_ACTIONS = [
    ("start", "Start", lambda status: status not in ("running", "frozen")),
    ("stop", "Stop", lambda status: status in ("running", "frozen")),
    ("freeze", "Freeze", lambda status: status == "running"),
    ("unfreeze", "Thaw", lambda status: status == "frozen"),
]
_ACTION_TITLES = {action: label for action, label, _ in INSTANCE_ACTIONS}


def _notification_text(label, changes):
    """Returns (summary, body) describing an instance's recent changes.

    The summary says where the instance ended up ("New Machine" while it
    exists after being created); the body lists the changes when there were
    several.
    """
    last = changes[-1]
    if last != "deleted" and "created" in changes:
        summary = f"New Machine: {label}"
    else:
        summary = f"{last.capitalize()}: {label}"
    if len(changes) == 1:
        return summary, ""
    words = [changes[0].capitalize()] + changes[1:]
    if changes[0] == "created":
        return summary, ", ".join(words[:-1]) + " and " + words[-1]
    return summary, ", then ".join(words)


class Notifier:
    """Desktop notifications that are updated in place while events keep coming.

    Each instance (and each failed action) keeps the ID the notification server
    gave its notification, so later changes replace that notification rather
    than adding another. Runs on the GTK main thread.
    """

    def __init__(self):
        self._proxy = None
        self._body_markup = False
        # key -> {"id", "changes", "time", "summary", "body", "busy", "dirty"}
        self._entries = {}
        try:
            self._proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION,
                Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
                None,
                NOTIFY_BUS_NAME,
                NOTIFY_OBJECT_PATH,
                NOTIFY_IFACE,
                None,
            )
            self._proxy.connect("g-signal", self._on_signal)
            # Servers with body-markup parse the body as markup, so text from
            # LXD servers must be escaped for them (and only for them).
            capabilities = self._proxy.call_sync(
                "GetCapabilities", None, Gio.DBusCallFlags.NONE, 5000, None
            ).unpack()[0]
            self._body_markup = "body-markup" in capabilities
        except GLib.Error as e:
            print(f"Notification service unavailable: {e.message}")

    def instance_changes(self, remote, name, changes):
        key = ("instance", remote, name)
        entry = self._entry(key)
        for change in changes:
            if not entry["changes"] or entry["changes"][-1] != change:
                entry["changes"].append(change)
        summary, body = _notification_text(
            _instance_label(remote, name), entry["changes"]
        )
        self._show(key, summary, body)

    def action_failed(self, remote, name, title, error):
        """Reports that title ("Start", "Open Terminal", ...) failed."""
        key = ("failure", remote, name, title)
        self._entry(key)
        if len(error) > MAX_ERROR_LENGTH:
            error = error[: MAX_ERROR_LENGTH - 1] + "…"
        self._show(
            key, f"Failed to {title}", f"{_instance_label(remote, name)}: {error}"
        )

    def _entry(self, key):
        """Returns the key's entry, starting afresh once its last update is old."""
        now = time.monotonic()
        for old_key, old in list(self._entries.items()):
            if now - old["time"] > NOTIFICATION_MERGE_WINDOW and not old["busy"]:
                del self._entries[old_key]
        entry = self._entries.setdefault(
            key, {"id": 0, "changes": [], "busy": False, "dirty": False}
        )
        entry["time"] = now
        return entry

    def _show(self, key, summary, body):
        entry = self._entries[key]
        entry["summary"], entry["body"] = summary, body
        print(f"Notification: {summary}" + (f" ({body})" if body else ""))
        if entry["busy"]:
            # The server hasn't told us the ID yet; resend once it has.
            entry["dirty"] = True
            return
        entry["busy"] = True
        if self._body_markup:
            body = GLib.markup_escape_text(body)
        self._dbus_notify(
            entry["id"], summary, body, functools.partial(self._on_notified, key)
        )

    def _on_notified(self, key, notification_id):
        # Busy entries are never dropped, so the key is still there.
        entry = self._entries[key]
        entry["busy"] = False
        if notification_id:
            entry["id"] = notification_id
        if entry["dirty"]:
            entry["dirty"] = False
            self._show(key, entry["summary"], entry["body"])

    def _dbus_notify(self, replaces_id, summary, body, done):
        """Calls Notify; done(id) runs with the new ID, or 0 if it failed."""
        if self._proxy is None:
            done(0)
            return

        def finish(proxy, result):
            try:
                done(proxy.call_finish(result).unpack()[0])
            except GLib.Error as e:
                print(f"Failed to show notification: {e.message}")
                done(0)

        hints = {"desktop-entry": GLib.Variant("s", DESKTOP_ENTRY)}
        self._proxy.call(
            "Notify",
            GLib.Variant(
                "(susssasa{sv}i)",
                (APP_NAME, replaces_id, ICON_ALERT, summary, body, [], hints, -1),
            ),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            finish,
        )

    def _on_signal(self, _proxy, _sender, signal_name, parameters):
        if signal_name != "NotificationClosed":
            return
        closed_id = parameters.unpack()[0]
        # Once dismissed, the next change gets a fresh notification.
        for key, entry in list(self._entries.items()):
            if entry["id"] == closed_id and not entry["busy"]:
                del self._entries[key]


class _LifecycleEventClient(WebSocketBaseClient):
    """Websocket client for LXD's /1.0/events that hands each event to a callback."""

    on_event = None  # set before connecting

    def __init__(self, url, **kwargs):
        # LXD rejects ws4py's made-up Origin header on unix sockets.
        super().__init__(url, exclude_headers=["origin"], **kwargs)

    def received_message(self, message):
        try:
            event = json.loads(message.data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        self.on_event(event)


def _pinned_fingerprint(path):
    """Returns the SHA-256 fingerprint of the PEM certificate at path."""
    with open(path) as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return hashlib.sha256(der).hexdigest()


def _websocket_security(client):
    """Returns (ssl_options, pinned fingerprint or None) for client's websockets.

    The websockets must be as trusted as the client's HTTPS connection: the
    same client certificate, and the server checked against the certificate
    lxc pinned for the remote, or else against the system CAs.
    """
    if not client.websocket_url.startswith("wss:"):
        return {}, None
    options = {}
    if client.cert:
        options["certfile"], options["keyfile"] = client.cert
    verify = client.api.session.verify
    if isinstance(verify, str):
        # Pinned certificates are self-signed and seldom name the address
        # used, so they're compared by fingerprint once connected instead.
        return options, _pinned_fingerprint(verify)
    if verify is not False:
        options["ca_certs"] = requests.certs.where()
        options["cert_reqs"] = ssl.CERT_REQUIRED
    return options, None


class _ExecWebsocket(WebSocketClient):
    """One websocket of an exec operation, reporting to callbacks."""

    def __init__(self, url, resource, on_message, on_closed, ssl_options, pinned):
        # Like pylxd: LXD rejects the Origin ws4py makes up for unix sockets.
        super().__init__(url, ssl_options=ssl_options, exclude_headers=["origin"])
        self.resource = resource
        self._on_message = on_message
        self._on_closed = on_closed
        self._pinned = pinned

    @property
    def handshake_request(self):
        # Built once TLS is up and before anything, the secret included, is
        # sent: the place to check the server against the pinned certificate.
        if self._pinned is not None:
            der = self.sock.getpeercert(binary_form=True)
            if der is None or hashlib.sha256(der).hexdigest() != self._pinned:
                self.close_connection()
                raise HandshakeError("server certificate does not match lxc's")
        return super().handshake_request

    def received_message(self, message):
        self._on_message(message)

    def closed(self, code, reason=None):
        self._on_closed()


def _operation_websockets(client, response):
    """Returns (operation id, {fd: websocket resource}) for a websocket operation.

    response is LXD's answer to a request that started one (exec, console);
    each resource is the websocket path with that fd's secret.
    """
    body = response.json()
    fds = body["metadata"]["metadata"]["fds"]
    operation_id = body["operation"].split("/")[-1].split("?")[0]
    endpoint = client.api.operations[operation_id].websocket._api_endpoint
    path = urlparse(endpoint).path
    return operation_id, {fd: f"{path}?secret={secret}" for fd, secret in fds.items()}


def _close_quietly(ws):
    if ws is not None:
        try:
            ws.close()
        except Exception:  # already gone
            pass


class TerminalSession:
    """An interactive shell in an instance, like `lxc shell <instance>`.

    Runs the command through the LXD exec API, so it needs only the LXD
    connection the indicator already has. The terminal's input goes in with
    send_input() and resize(); output comes back through on_output(bytes).
    Once the shell exits or the connection drops, on_exit(exit code or None)
    is called, once. Callbacks run on the websocket threads, or on the thread
    in wait().
    """

    def __init__(
        self,
        client,
        instance_name,
        on_output,
        on_exit,
        columns=80,
        rows=24,
        command=None,
        websocket_factory=_ExecWebsocket,
    ):
        self.client = client
        self.instance_name = instance_name
        self.on_output = on_output
        self.on_exit = on_exit
        self.command = command or TERMINAL_COMMAND
        self.websocket_factory = websocket_factory
        self.operation_id = None
        self._size = (columns, rows)
        self._sent_size = None  # the size LXD was last told
        self._data = None
        self._control = None
        self._pending = []  # input typed before the session is connected
        self._closing = False
        self._exited = False
        self._lock = threading.Lock()

    def start(self):
        """Starts the shell and connects to it. Blocks; raises on failure."""
        api = self.client.api
        with self._lock:
            columns, rows = self._sent_size = self._size
        response = api.instances[self.instance_name]["exec"].post(
            json={
                "command": self.command,
                "environment": {"TERM": TERMINAL_TERM},
                "interactive": True,
                "wait-for-websocket": True,
                "width": columns,
                "height": rows,
            }
        )
        self.operation_id, resources = _operation_websockets(self.client, response)
        url = self.client.websocket_url
        ssl_options, pinned = _websocket_security(self.client)

        def connect(fd, on_message, on_closed):
            ws = self.websocket_factory(
                url,
                resources[fd],
                on_message,
                on_closed,
                ssl_options,
                pinned,
            )
            ws.connect()
            return ws

        try:
            control = connect("control", lambda _message: None, self._on_ws_closed)
            with self._lock:
                self._control = control
            # LXD starts the command once every websocket is connected.
            data = connect("0", self._on_data, self._on_ws_closed)
        except Exception:
            self.close()
            raise
        with self._lock:
            self._data = data
            pending, self._pending = self._pending, []
            closing = self._closing
        if closing:  # the window went away while connecting
            self.close()
            return
        for chunk in pending:
            self._send(data, chunk, binary=True)
        self._send_size()

    def wait(self):
        """Blocks until the shell exits, then reports it. Call after start().

        LXD doesn't hang up the data websocket when the shell exits (`lxc`
        waits for the exec operation instead), so this is how a logout
        (Ctrl+D, `exit`) is noticed. If waiting fails, the websockets
        closing is still reported.
        """
        if self._closing or self.operation_id is None:
            return
        try:
            # No timeout: remote clients have one, but the shell may run on.
            response = self.client.api.operations[self.operation_id].wait.get(
                params={"timeout": -1}, timeout=None
            )
        except Exception as e:
            if not self._closing:
                print(f"Terminal: can't wait for {self.instance_name}: {e}")
            return
        try:
            code = response.json()["metadata"]["metadata"]["return"]
        except (ValueError, KeyError, TypeError):
            code = None  # the operation ended without an exit status
        self._exit(lambda: code)

    def send_input(self, data):
        """Sends keystrokes (bytes) to the shell."""
        with self._lock:
            data_ws = self._data
            if data_ws is None:
                if not self._closing:
                    self._pending.append(data)
                return
        self._send(data_ws, data, binary=True)

    def resize(self, columns, rows):
        """Tells the shell the terminal is now columns x rows."""
        with self._lock:
            self._size = (columns, rows)
        self._send_size()

    def close(self):
        """Hangs up the shell and disconnects."""
        with self._lock:
            self._closing = True
            control, data = self._control, self._data
            exited = self._exited
        if control is not None and not exited:  # else there's no one to hang up
            self._send(control, json.dumps({"command": "signal", "signal": SIGHUP}))
        _close_quietly(data)
        _close_quietly(control)

    def _send_size(self):
        with self._lock:
            control = self._control if self._data is not None else None
            if control is None or self._size == self._sent_size:
                return
            columns, rows = self._sent_size = self._size
        args = {"width": str(columns), "height": str(rows)}
        self._send(control, json.dumps({"command": "window-resize", "args": args}))

    @staticmethod
    def _send(ws, payload, binary=False):
        try:
            ws.send(payload, binary=binary)
        except Exception as e:  # the connection is going; closed() follows
            print(f"Terminal: failed to send: {e}")

    def _on_data(self, message):
        if message.data:
            self.on_output(bytes(message.data))

    def _on_ws_closed(self):
        with self._lock:
            if self._data is None:  # still connecting: start() handles it
                return
        self._exit(self._exit_code)

    def _exit(self, exit_code):
        """Reports the end of the shell, once: on_exit(exit_code())."""
        with self._lock:
            if self._exited:
                return
            self._exited = True
            control, data = self._control, self._data
        _close_quietly(data)
        _close_quietly(control)
        self.on_exit(exit_code())

    def _exit_code(self):
        """The shell's exit status, or None if it's unknown (connection lost)."""
        if self.operation_id is None:
            return None
        try:
            # The command has ended by now, or is about to: wait briefly.
            response = self.client.api.operations[self.operation_id].wait.get(
                params={"timeout": 3}
            )
            return response.json()["metadata"]["metadata"]["return"]
        except Exception as e:
            print(f"Terminal: no exit status for {self.instance_name}: {e}")
            return None


class TerminalWindow:
    """A window with a terminal running a shell in an instance."""

    def __init__(self, client, remote, instance_name, on_destroy=None):
        self.label = _instance_label(remote, instance_name)
        self._on_destroy_callback = on_destroy
        self._destroyed = False

        self.window = Gtk.Window(title=f"{self.label} — LXD")
        self.window.set_default_size(800, 500)
        self.terminal = Vte.Terminal()
        self.terminal.set_scrollback_lines(TERMINAL_SCROLLBACK)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.add(self.terminal)
        self.window.add(scrolled)

        self.session = TerminalSession(
            client,
            instance_name,
            on_output=lambda data: GLib.idle_add(self._feed, data),
            on_exit=lambda code: GLib.idle_add(self._on_exit, code),
            columns=self.terminal.get_column_count(),
            rows=self.terminal.get_row_count(),
        )
        self.terminal.connect("commit", self._on_commit)
        self.terminal.connect("size-allocate", self._on_size_allocate)
        self.terminal.connect("key-press-event", self._on_key_press)
        self.terminal.connect("button-press-event", self._on_button_press)
        self._context_menu = None  # kept alive while it is shown
        self.window.connect("destroy", self._on_destroy)
        self.window.show_all()
        self.terminal.grab_focus()

        threading.Thread(target=self._start, daemon=True).start()

    def _start(self):
        try:
            self.session.start()
        except Exception as e:
            print(f"Terminal for {self.label} failed: {e}")
            GLib.idle_add(self._show_message, f"Couldn't start a shell: {e}")
            return
        self.session.wait()

    def _feed(self, data):
        if not self._destroyed:
            self.terminal.feed(data)
        return False

    def _show_message(self, text):
        self._feed(f"\r\n[{text}]\r\n".encode())
        return False

    def _on_exit(self, code):
        # Like a terminal app, close once the shell is gone: whether it was
        # logged out of (Ctrl+D, `exit`), failed or the connection dropped.
        if self._destroyed:
            return False
        if code is None:
            print(f"Terminal for {self.label}: connection closed")
        elif code != 0:
            print(f"Terminal for {self.label}: shell exited with status {code}")
        self.window.destroy()
        return False

    def _on_commit(self, _terminal, text, _size):
        self.session.send_input(text.encode("utf-8", "surrogateescape"))

    def _on_size_allocate(self, terminal, _allocation):
        self.session.resize(terminal.get_column_count(), terminal.get_row_count())

    def copy(self, *_args):
        """Copies the selection, if any, to the clipboard."""
        if self.terminal.get_has_selection():
            self.terminal.copy_clipboard_format(Vte.Format.TEXT)

    def paste(self, *_args):
        """Pastes the clipboard into the shell (it comes back via "commit")."""
        self.terminal.paste_clipboard()

    def select_all(self, *_args):
        self.terminal.select_all()

    def _on_key_press(self, _terminal, event):
        # Ctrl+Shift+C/V as in GNOME Terminal: plain Ctrl+C/V go to the shell.
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        if modifiers != Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK:
            return False
        key = Gdk.keyval_to_lower(event.keyval)
        if key == Gdk.KEY_c:
            self.copy()
        elif key == Gdk.KEY_v:
            self.paste()
        elif key == Gdk.KEY_a:
            self.select_all()
        else:
            return False
        return True

    def _on_button_press(self, _terminal, event):
        if (
            event.type != Gdk.EventType.BUTTON_PRESS
            or event.button != Gdk.BUTTON_SECONDARY
        ):
            return False
        menu = Gtk.Menu()
        for label, action, sensitive in (
            ("Copy", self.copy, self.terminal.get_has_selection()),
            ("Paste", self.paste, True),
            ("Select All", self.select_all, True),
        ):
            item = Gtk.MenuItem(label=label)
            item.set_sensitive(sensitive)
            item.connect("activate", action)
            menu.append(item)
        menu.show_all()
        menu.attach_to_widget(self.terminal, None)
        menu.popup_at_pointer(event)
        self._context_menu = menu
        return True

    def _on_destroy(self, _window):
        self._destroyed = True
        threading.Thread(target=self.session.close, daemon=True).start()
        if self._on_destroy_callback:
            self._on_destroy_callback(self)


def _shut_down_socket(sock):
    """Wakes up anything blocked on sock: it reads end-of-file from then on."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:  # not connected any more
        pass


class ConsoleProxy:
    """A virtual machine's screen, like `lxc console --type=vga <instance>`.

    LXD hands out the VM's SPICE server through a console operation: each
    connection to its data websocket is a new connection to the SPICE
    server, and SPICE opens one per channel (display, inputs, cursor...).
    The proxy listens on a unix socket of its own, at uri, and connects each
    connection made there to a new data websocket. LXD ends the operation,
    hanging up the control websocket, once any of those connections ends;
    on_exit() is then called, once, on a websocket thread.
    """

    def __init__(
        self, client, instance_name, on_exit, websocket_factory=_ExecWebsocket
    ):
        self.client = client
        self.instance_name = instance_name
        self.on_exit = on_exit
        self.websocket_factory = websocket_factory
        self.socket_path = None
        self._directory = None
        self._listener = None
        self._control = None
        self._data_resource = None
        self._connections = {}  # local socket -> its data websocket, or None
        self._closing = False
        self._exited = False
        self._lock = threading.Lock()

    @property
    def uri(self):
        """Where a SPICE client connects to the console."""
        return f"spice+unix://{self.socket_path}"

    def start(self):
        """Asks LXD for the console and starts listening. Blocks; raises on failure."""
        if not self.client.has_api_extension(CONSOLE_EXTENSION):
            raise RuntimeError("the LXD server doesn't support VGA consoles")
        response = self.client.api.instances[self.instance_name]["console"].post(
            json={"type": "vga"}
        )
        _operation_id, resources = _operation_websockets(self.client, response)
        self._data_resource = resources["0"]
        try:
            # Private to this user: whoever connects gets the VM's screen.
            self._directory = tempfile.mkdtemp(prefix="lxd-console-")
            self.socket_path = os.path.join(self._directory, "spice.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(self.socket_path)
            listener.listen(16)
            self._listener = listener
            control = self._connect(
                resources["control"], lambda _message: None, self._on_control_closed
            )
        except Exception:
            self.close()
            raise
        with self._lock:
            self._control = control
            closing = self._closing
        if closing:  # closed while starting
            self.close()
            return
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def close(self):
        """Stops listening and disconnects every connection."""
        with self._lock:
            self._closing = True
            listener, self._listener = self._listener, None
            control = self._control
            connections = list(self._connections.items())
        if listener is not None:
            _shut_down_socket(listener)  # wakes up accept()
            listener.close()
        for conn, ws in connections:
            _shut_down_socket(conn)
            _close_quietly(ws)
        _close_quietly(control)
        if self._directory is not None:
            shutil.rmtree(self._directory, ignore_errors=True)

    def _connect(self, resource, on_message, on_closed):
        ssl_options, pinned = _websocket_security(self.client)
        ws = self.websocket_factory(
            self.client.websocket_url,
            resource,
            on_message,
            on_closed,
            ssl_options,
            pinned,
        )
        ws.connect()
        return ws

    def _accept_loop(self):
        while True:
            with self._lock:
                listener = self._listener
            if listener is None:
                return
            try:
                conn, _address = listener.accept()
            except OSError:  # closed
                return
            threading.Thread(target=self._bridge, args=(conn,), daemon=True).start()

    def _bridge(self, conn):
        """Copies one SPICE connection to and from its own data websocket."""
        with self._lock:
            if self._closing:
                conn.close()
                return
            self._connections[conn] = None

        def to_local(message):
            try:
                conn.sendall(bytes(message.data))
            except OSError:  # the client went away; the read below sees it
                _shut_down_socket(conn)

        ws = None
        try:
            ws = self._connect(
                self._data_resource, to_local, lambda: _shut_down_socket(conn)
            )
            with self._lock:
                self._connections[conn] = ws
                closing = self._closing
            while not closing:
                try:
                    data = conn.recv(CONSOLE_BUFFER)
                except OSError:
                    break
                if not data:
                    break
                ws.send(data, binary=True)
        except Exception as e:
            if not self._closing:
                print(f"Console: connection to {self.instance_name} failed: {e}")
        finally:
            with self._lock:
                self._connections.pop(conn, None)
            _close_quietly(ws)
            conn.close()

    def _on_control_closed(self):
        with self._lock:
            if self._exited:
                return
            self._exited = True
        self.close()
        self.on_exit()


class ConsoleWindow:
    """A window showing a virtual machine's screen through SPICE."""

    # Channel events after which the SPICE session is over.
    _ENDED_EVENTS = (
        "CLOSED",
        "ERROR_CONNECT",
        "ERROR_TLS",
        "ERROR_LINK",
        "ERROR_AUTH",
        "ERROR_IO",
    )

    def __init__(self, client, remote, instance_name, on_destroy=None):
        self.label = _instance_label(remote, instance_name)
        self._on_destroy_callback = on_destroy
        self._destroyed = False
        self.session = None
        self.display = None

        self.window = Gtk.Window(title=f"{self.label} — Console — LXD")
        self.window.set_default_size(1024, 768)
        self.message = Gtk.Label(label=f"Connecting to {self.label}…")
        self.window.add(self.message)

        self.proxy = ConsoleProxy(
            client, instance_name, on_exit=lambda: GLib.idle_add(self._on_exit)
        )
        self.window.connect("destroy", self._on_destroy)
        self.window.show_all()

        threading.Thread(target=self._start, daemon=True).start()

    def _start(self):
        try:
            self.proxy.start()
        except Exception as e:
            print(f"Console for {self.label} failed: {e}")
            GLib.idle_add(self._show_message, f"Couldn't open the console: {e}")
            return
        GLib.idle_add(self._connect_spice)

    def _connect_spice(self):
        if self._destroyed:
            return False
        session = SpiceClientGLib.Session()
        session.set_property("uri", self.proxy.uri)
        # Spice sessions and channels have connect() methods of their own,
        # which hide GObject's: signals are connected through GObject.
        GObject.Object.connect(session, "channel-new", self._on_channel_new)
        self.session = session
        if not session.connect():
            self._show_message("Couldn't connect to the console.")
        return False

    def _on_channel_new(self, session, channel):
        if isinstance(channel, SpiceClientGLib.MainChannel):
            GObject.Object.connect(channel, "channel-event", self._on_channel_event)
        elif (
            isinstance(channel, SpiceClientGLib.DisplayChannel)
            and channel.get_property("channel-id") == 0
            and self.display is None
            and not self._destroyed
        ):
            display = SpiceClientGtk.Display.new(session, 0)
            # Ask the guest (its spice-vdagent) to follow the window's size.
            display.set_property("resize-guest", True)
            display.set_property("scaling", True)
            self.window.remove(self.window.get_child())
            self.window.add(display)
            display.show()
            display.grab_focus()
            self.display = display

    def _on_channel_event(self, _channel, event):
        ended = [getattr(SpiceClientGLib.ChannelEvent, n) for n in self._ENDED_EVENTS]
        if event not in ended:
            return
        if event == SpiceClientGLib.ChannelEvent.CLOSED:
            self._on_exit()
        else:
            print(f"Console for {self.label}: SPICE connection failed ({event})")
            self._show_message("The console connection failed.")

    def _show_message(self, text):
        if self._destroyed:
            return False
        if self.display is not None:
            self.window.remove(self.display)
            self.display = None
            self.window.add(self.message)
        self.message.set_text(text)
        self.message.show()
        return False

    def _on_exit(self):
        # The console is gone: the VM stopped, or the connection dropped.
        if not self._destroyed:
            print(f"Console for {self.label}: connection closed")
            self.window.destroy()
        return False

    def _on_destroy(self, _window):
        self._destroyed = True
        if self.session is not None:
            self.session.disconnect()
        threading.Thread(target=self.proxy.close, daemon=True).start()
        if self._on_destroy_callback:
            self._on_destroy_callback(self)


class LXDIndicatorApp:
    def __init__(self):
        self.lxd_client = None
        self.lxd_error_message = None
        # Remote name -> (connection settings, pylxd Client) for lxc remotes.
        self.remote_clients = {}
        # Remote name -> error message for remotes that failed this refresh.
        self.remote_errors = {}
        self.lxd_instances_cache = []
        self._refresh_event = threading.Event()
        # Source (None for local, else remote name) -> {instance name: status}
        # from its last successful listing, to spot changes for notifications.
        self._known_instances = {}
        self._quiet_until = time.monotonic() + STARTUP_QUIET_PERIOD
        self._terminal_windows = set()  # open TerminalWindows, kept alive
        self._console_windows = set()  # open ConsoleWindows, kept alive

        self._current_icon = None
        self._icon_normal = _normal_icon()

        self.indicator = AppIndicator3.Indicator.new(
            APPINDICATOR_ID,
            self._icon_normal,
            AppIndicator3.IndicatorCategory.SYSTEM_SERVICES,
        )
        if self._icon_normal == ICON_NORMAL_NAME:
            # The panel, not this process, loads the icon: tell it where to look.
            self.indicator.set_icon_theme_path(ICON_THEME_DIR)
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title("LXD Indicator")

        self.menu = Gtk.Menu()
        self.indicator.set_menu(self.menu)
        self._build_or_update_menu()
        self.notifier = Notifier()

        threading.Thread(target=self._refresh_loop, daemon=True).start()
        threading.Thread(target=self._event_loop, daemon=True).start()

    # ---- LXD access (worker threads) ------------------------------------
    # The refresh thread alone writes the client, instance and error state;
    # action threads only read the clients.

    def _connect_lxd(self):
        socket_path = _lxd_socket_path()
        try:
            self.lxd_client = Client(
                endpoint=f"http+unix://{quote(socket_path, safe='')}"
            )
            self.lxd_error_message = None
            print(f"Successfully connected to LXD at {socket_path}.")
        except ClientConnectionFailed as e:
            self.lxd_client = None
            self.lxd_error_message = _diagnose_connection_failure(socket_path, e)
            print(f"Error: {self.lxd_error_message} ({e})")
        except LXDAPIException as e:
            self.lxd_client = None
            self.lxd_error_message = f"LXD API error during connection: {e}"
            print(f"Error: {self.lxd_error_message}")

    def _fetch_instances(self):
        """Returns a list of instance dicts; sets lxd_error_message on failure."""
        if not self.lxd_client:
            self._connect_lxd()
            if not self.lxd_client:
                return []
        try:
            instances = _instance_dicts(None, self.lxd_client)
            self.lxd_error_message = None
            return instances
        except LXDAPIException as e:
            self.lxd_error_message = f"LXD API error: {e}"
        except Exception as e:  # requests ConnectionError etc. — reconnect next time
            self.lxd_client = None
            self.lxd_error_message = f"Lost connection to LXD: {e}"
        print(f"Error during fetch: {self.lxd_error_message}")
        return []

    def _remote_client(self, config_dir, name, remote):
        """Returns a connected client for an lxc remote, reusing a cached one."""
        settings = (config_dir, remote.get("addr"), remote.get("project"))
        cached = self.remote_clients.get(name)
        if cached and cached[0] == settings:
            return cached[1]

        cert = (
            os.path.join(config_dir, "client.crt"),
            os.path.join(config_dir, "client.key"),
        )
        if not all(os.path.exists(path) for path in cert):
            cert = None
        # lxc pins each remote's certificate here when the remote is added;
        # pylxd checks the server against that fingerprint when given a path.
        server_cert = os.path.join(config_dir, "servercerts", f"{name}.crt")
        verify = server_cert if os.path.exists(server_cert) else True

        client = Client(
            endpoint=remote["addr"],
            cert=cert,
            verify=verify,
            timeout=REMOTE_TIMEOUT,
            project=remote.get("project"),
        )
        self.remote_clients[name] = (settings, client)
        print(f"Successfully connected to remote {name} at {remote['addr']}.")
        return client

    def _fetch_remote_instances(self, config_dir, name, remote):
        """Returns (instances, error message or None) for one lxc remote."""
        try:
            client = self._remote_client(config_dir, name, remote)
            return _instance_dicts(name, client), None
        except LXDAPIException as e:
            error = f"LXD API error: {e}"
        except Exception as e:  # ClientConnectionFailed, requests errors etc.
            error = f"Connection failed: {e}" if str(e) else "Connection failed"
        # Reconnect from scratch next time.
        self.remote_clients.pop(name, None)
        print(f"Error fetching instances from remote {name}: {error}")
        return [], error

    def _fetch_all_remote_instances(self):
        """Returns (instances, {remote: error}, configured remote names)."""
        try:
            config_dir, remotes = _load_remotes()
        except (OSError, yaml.YAMLError) as e:
            if _snap_plug_connected("lxc-config") is False:
                message = "Can't read the lxc config. Run: " + _connect_command(
                    "lxc-config"
                )
            else:
                message = f"Can't read the lxc config: {e}"
            print(f"Error: {message}")
            # The remotes are unknown, not removed: keep what's known of them.
            return [], {"remotes": message}, None

        # Forget clients for remotes that were removed from the config.
        for name in set(self.remote_clients) - set(remotes):
            del self.remote_clients[name]
        if not remotes:
            return [], {}, set()

        instances, errors = [], {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(remotes)) as pool:
            futures = {
                name: pool.submit(
                    self._fetch_remote_instances, config_dir, name, remote
                )
                for name, remote in remotes.items()
            }
            for name, future in futures.items():
                remote_instances, error = future.result()
                instances.extend(remote_instances)
                if error:
                    errors[name] = error
        return instances, errors, set(remotes)

    def _refresh_once(self):
        def state():
            return self.lxd_instances_cache, self.lxd_error_message, self.remote_errors

        previous = state()
        local_instances = self._fetch_instances()
        local_ok = self.lxd_error_message is None
        remote_instances, self.remote_errors, remote_names = (
            self._fetch_all_remote_instances()
        )
        self.lxd_instances_cache = sorted(
            local_instances + remote_instances, key=_sort_key
        )
        if state() != previous:
            GLib.idle_add(self._build_or_update_menu)

        listed = set(remote_names or ()) - set(self.remote_errors)
        if local_ok:
            listed.add(None)
        self._track_changes(listed, remote_names)

    def _track_changes(self, listed, remote_names):
        """Notifies about instance changes in the sources listed this refresh.

        A source's first successful listing only records a baseline, as does
        everything during the startup quiet period. Sources that failed keep
        their old baseline, so changes made while unreachable are still
        reported once they're back.
        """
        if remote_names is not None:
            for source in list(self._known_instances):
                if source is not None and source not in remote_names:
                    del self._known_instances[source]
        quiet = time.monotonic() < self._quiet_until
        for source in listed:
            snapshot = {
                info["name"]: info["status"]
                for info in self.lxd_instances_cache
                if info["remote"] == source
            }
            previous = self._known_instances.get(source)
            self._known_instances[source] = snapshot
            if previous is None or quiet:
                continue
            for name, changes in _instance_changes(previous, snapshot):
                GLib.idle_add(self.notifier.instance_changes, source, name, changes)

    def _refresh_loop(self):
        while True:
            # Clear first, so a request made during the refresh isn't lost.
            self._refresh_event.clear()
            self._refresh_once()
            self._refresh_event.wait(REFRESH_INTERVAL)

    def _on_lxd_event(self, event):
        action = (event.get("metadata") or {}).get("action") or ""
        if action.startswith("instance-"):
            print(f"LXD event: {action}")
            self._refresh_event.set()

    def _watch_events_once(self):
        """Follows the local daemon's lifecycle events until the stream drops."""
        client = self.lxd_client
        if client is None:
            return
        ws = client.events(
            websocket_client=_LifecycleEventClient,
            event_types={EventType.Lifecycle},
        )
        ws.on_event = self._on_lxd_event
        ws.connect()
        print("Watching LXD events.")
        # Catch anything that changed while the stream was down.
        self._refresh_event.set()
        ws.run()  # closes the socket when it returns

    def _event_loop(self):
        # Instances started, stopped or created by `lxc` or anything else show
        # up as lifecycle events; each one triggers an immediate refresh, and
        # the refresh works out what to notify about.
        while True:
            try:
                self._watch_events_once()
            except Exception as e:
                print(f"LXD event stream unavailable: {e}")
            time.sleep(EVENT_RETRY_INTERVAL)

    def _client_for(self, remote):
        """The connected client for remote (None for local), or None."""
        if remote is None:
            return self.lxd_client
        return self.remote_clients.get(remote, (None, None))[1]

    def _run_action(self, remote, instance_name, action):
        """Runs action on the instance; returns whether it succeeded.

        Failures are reported with a notification.
        """
        label = _instance_label(remote, instance_name)
        try:
            client = self._client_for(remote)
            if not client:
                raise RuntimeError("Not connected.")
            instance = client.instances.get(instance_name)
            getattr(instance, action)(wait=True, timeout=30)
        except NotFound:
            error = "Instance not found."
        except Exception as e:
            error = str(e) or type(e).__name__
        else:
            print(f"{action} completed on {label}.")
            # Refresh right away so the new state shows up.
            self._refresh_event.set()
            return True
        print(f"Error: {action} on {label} failed: {error}")
        GLib.idle_add(
            self.notifier.action_failed,
            remote,
            instance_name,
            _ACTION_TITLES[action],
            error,
        )
        return False

    def _start_then_open_terminal(self, remote, instance_name):
        """Starts the instance, waits for it, then opens a terminal on it."""
        if self._run_action(remote, instance_name, "start"):
            GLib.idle_add(self._on_open_terminal, remote, instance_name)

    def _start_then_open_console(self, remote, instance_name):
        """Starts the VM, waits for it, then opens its console."""
        if self._run_action(remote, instance_name, "start"):
            GLib.idle_add(self._on_open_console, remote, instance_name)

    # ---- UI (GTK main thread) -------------------------------------------

    def _update_icon(self):
        # Alert when LXD can't be reached: no client and a reason to show.
        if self.lxd_client is None and self.lxd_error_message:
            icon, description = ICON_ALERT, "LXD unavailable"
        else:
            icon, description = self._icon_normal, "LXD"
        if icon != self._current_icon:
            self._current_icon = icon
            self.indicator.set_icon_full(icon, description)

    def _build_or_update_menu(self):
        self._update_icon()

        for item in self.menu.get_children():
            self.menu.remove(item)

        errors = [self.lxd_error_message] if self.lxd_error_message else []
        errors += [
            f"{remote}: {message}"
            for remote, message in sorted(self.remote_errors.items())
        ]
        for message in errors:
            error_item = Gtk.MenuItem(label=message)
            error_item.set_sensitive(False)
            self.menu.append(error_item)
        if errors:
            self.menu.append(Gtk.SeparatorMenuItem())

        instances = list(self.lxd_instances_cache)
        for info in instances:
            remote, name, status = info["remote"], info["name"], info["status"]

            item = Gtk.MenuItem()
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            icon_name = STATUS_ICONS.get(status, ICON_PENDING)
            box.pack_start(
                Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU),
                False,
                False,
                0,
            )
            box.pack_start(
                Gtk.Label(label=_instance_label(remote, name), xalign=0), True, True, 0
            )
            item.add(box)

            submenu = Gtk.Menu()
            for action, action_label, applies in INSTANCE_ACTIONS:
                action_item = Gtk.MenuItem(label=action_label)
                action_item.connect(
                    "activate",
                    self._in_background(self._run_action, remote, name, action),
                )
                action_item.set_sensitive(applies(status))
                submenu.append(action_item)
            submenu.append(Gtk.SeparatorMenuItem())
            submenu.append(
                self._open_item(
                    remote,
                    name,
                    status,
                    "Terminal",
                    self._on_open_terminal,
                    self._start_then_open_terminal,
                    None if Vte else "Needs the VTE terminal widget (gir1.2-vte-2.91)",
                )
            )
            if info["type"] == VM_TYPE:
                submenu.append(
                    self._open_item(
                        remote,
                        name,
                        status,
                        "Console",
                        self._on_open_console,
                        self._start_then_open_console,
                        (
                            None
                            if SpiceClientGtk
                            else "Needs the SPICE client widget "
                            "(gir1.2-spiceclientgtk-3.0)"
                        ),
                    )
                )
            item.set_submenu(submenu)
            self.menu.append(item)

        if instances:
            self.menu.append(Gtk.SeparatorMenuItem())

        remove_item = Gtk.MenuItem(label="Remove")
        remove_item.connect("activate", self._on_remove)
        self.menu.append(remove_item)

        self.menu.show_all()
        return False  # one-shot when used with GLib.idle_add

    def _open_item(self, remote, name, status, label, open_, start_then_open, missing):
        """A menu item that opens a window on the instance ("Terminal", ...).

        A stopped instance is started first ("Start & Terminal"); others need
        to be running. missing, if set, says what's needed for it to work.
        """
        if status == "stopped":
            item = Gtk.MenuItem(label=f"Start & {label}")
            item.connect("activate", self._in_background(start_then_open, remote, name))
        else:
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _w: open_(remote, name))
        item.set_sensitive(missing is None and status in ("running", "stopped"))
        if missing:
            item.set_tooltip_text(missing)
        return item

    @staticmethod
    def _in_background(target, *args):
        """A menu "activate" handler that runs target(*args) on a new thread."""

        def handler(_widget):
            threading.Thread(target=target, args=args, daemon=True).start()

        return handler

    def _on_open_terminal(self, remote, instance_name):
        client = self._client_for(remote)
        if client is None:
            self.notifier.action_failed(
                remote, instance_name, "Open Terminal", "Not connected."
            )
            return
        print(f"Opening a terminal on {_instance_label(remote, instance_name)}")
        window = TerminalWindow(
            client, remote, instance_name, on_destroy=self._terminal_windows.discard
        )
        self._terminal_windows.add(window)

    def _on_open_console(self, remote, instance_name):
        client = self._client_for(remote)
        if client is None:
            self.notifier.action_failed(
                remote, instance_name, "Open Console", "Not connected."
            )
            return
        print(f"Opening the console of {_instance_label(remote, instance_name)}")
        window = ConsoleWindow(
            client, remote, instance_name, on_destroy=self._console_windows.discard
        )
        self._console_windows.add(window)

    def _on_remove(self, _widget):
        # "Remove" is the way to say "don't start me any more": logging out
        # with the indicator running leaves it to start again at login.
        disable_autostart()
        Gtk.main_quit()


# snapd's `autostart:` support launches the app at login when this file
# exists in $SNAP_USER_DATA/.config/autostart. Both are no-ops outside the
# snap, whose launcher is the one copied.
def enable_autostart():
    if not SNAP_DIR or os.path.exists(AUTOSTART_FILE):
        return
    try:
        os.makedirs(AUTOSTART_DIR, exist_ok=True)
        shutil.copyfile(
            os.path.join(SNAP_DIR, "meta", "gui", f"{APP_NAME}.desktop"),
            AUTOSTART_FILE,
        )
    except OSError as e:
        print(f"Failed to enable autostart: {e}")


def disable_autostart():
    if not SNAP_DIR:
        return
    try:
        os.remove(AUTOSTART_FILE)
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"Failed to disable autostart: {e}")


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if not ensure_required_plugs():
        print("Exiting: the lxd interface is not connected.")
        return 1
    for icon_path in (ICON_NORMAL_FILE, ICON_ALERT):
        if not os.path.exists(icon_path):
            print(f"Warning: icon not found at {icon_path}")
    if Vte is None:
        print("VTE not available: the Terminal menu items are disabled.")
    else:
        version = f"{Vte.get_major_version()}.{Vte.get_minor_version()}"
        print(f"Terminal support enabled (VTE {version}).")
    if SpiceClientGtk is None:
        print("SPICE client not available: the Console menu items are disabled.")
    else:
        print("Console support enabled (spice-gtk).")
    enable_autostart()
    app = LXDIndicatorApp()  # noqa: F841 -- kept alive while GTK runs
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
