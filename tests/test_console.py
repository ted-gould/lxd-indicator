"""Tests for the "Console" menu item: a virtual machine's screen over SPICE.

ConsoleProxy is driven with fake websockets and a mocked pylxd client, with
real local unix socket connections standing in for the SPICE client. It is
also run against the small websocket server from test_terminal, so the bytes
cross real websockets. ConsoleWindow is tested with GTK and spice-gtk mocked.
"""

import os
import socket
import stat
import threading
import time
import unittest
from unittest import mock

from test_indicator import FakeInstance, FakeServers, IndicatorTestCase, LOCAL, ind
from test_terminal import (
    FDS,
    FakeLXDWebsocketServer,
    FakeWebsocketFactory,
    OPERATION,
    make_client,
    message,
    shut_down,
)


def console_post(client):
    return client.api.instances.__getitem__.return_value.__getitem__.return_value.post


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def recv_exactly(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            break
        data += chunk
    return data


def vm(name, status="Running"):
    instance = FakeInstance(name, status)
    instance.type = ind.VM_TYPE
    return instance


class ConsoleProxyTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch("builtins.print")
        patch.start()
        self.addCleanup(patch.stop)
        self.client = make_client()
        self.client.has_api_extension.return_value = True
        self.factory = FakeWebsocketFactory()
        self.exits = []
        self.proxy = ind.ConsoleProxy(
            self.client,
            "win",
            on_exit=lambda: self.exits.append(True),
            websocket_factory=self.factory,
        )
        self.addCleanup(self.proxy.close)

    def connect_viewer(self):
        """Connects to the proxy as a SPICE channel would; returns the socket."""
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(5)
        conn.connect(self.proxy.socket_path)
        self.addCleanup(conn.close)
        return conn

    def data_websockets(self):
        return [w for w in self.factory.created if w.resource.endswith("data-secret")]

    def test_start_requests_a_vga_console_and_connects_control(self):
        self.proxy.start()
        console_post(self.client).assert_called_once_with(json={"type": "vga"})
        self.client.api.instances.__getitem__.assert_called_with("win")
        self.client.api.instances.__getitem__.return_value.__getitem__.assert_called_with(
            "console"
        )
        control = self.factory.control
        self.assertTrue(control.connected)
        self.assertEqual(
            control.resource, f"{OPERATION}/websocket?secret=control-secret"
        )
        # No data websocket until a SPICE client connects.
        self.assertEqual(self.data_websockets(), [])

    def test_socket_is_private_to_the_user(self):
        self.proxy.start()
        self.assertTrue(stat.S_ISSOCK(os.stat(self.proxy.socket_path).st_mode))
        directory = os.path.dirname(self.proxy.socket_path)
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
        self.assertEqual(self.proxy.uri, f"spice+unix://{self.proxy.socket_path}")

    def test_server_without_vga_consoles_is_refused(self):
        self.client.has_api_extension.return_value = False
        with self.assertRaisesRegex(RuntimeError, "VGA consoles"):
            self.proxy.start()
        self.client.has_api_extension.assert_called_with("console_vga_type")
        console_post(self.client).assert_not_called()

    def test_failed_console_request_raises(self):
        console_post(self.client).side_effect = ind.LXDAPIException(mock.Mock())
        with self.assertRaises(ind.LXDAPIException):
            self.proxy.start()
        self.assertEqual(self.factory.created, [])

    def test_failed_control_connection_cleans_up_and_raises(self):
        self.factory.fail["control-secret"] = OSError("refused")
        with self.assertRaisesRegex(OSError, "refused"):
            self.proxy.start()
        self.assertFalse(os.path.exists(os.path.dirname(self.proxy.socket_path)))

    def test_each_connection_gets_its_own_data_websocket(self):
        self.proxy.start()
        self.connect_viewer()
        self.connect_viewer()
        self.assertTrue(wait_for(lambda: len(self.data_websockets()) == 2))
        for ws in self.data_websockets():
            self.assertTrue(ws.connected)
            self.assertEqual(ws.resource, f"{OPERATION}/websocket?secret=data-secret")

    def test_bytes_flow_both_ways(self):
        self.proxy.start()
        conn = self.connect_viewer()
        self.assertTrue(wait_for(lambda: self.data_websockets()))
        (ws,) = self.data_websockets()

        conn.sendall(b"REDQ")
        self.assertTrue(wait_for(lambda: ws.sent))
        self.assertEqual(ws.sent, [(b"REDQ", True)])

        ws.on_message(message(bytearray(b"link reply")))
        self.assertEqual(recv_exactly(conn, 10), b"link reply")

    def test_websocket_closing_hangs_up_the_connection(self):
        self.proxy.start()
        conn = self.connect_viewer()
        self.assertTrue(wait_for(lambda: self.data_websockets()))
        (ws,) = self.data_websockets()
        ws.on_closed()
        self.assertEqual(conn.recv(10), b"")
        self.assertTrue(wait_for(lambda: ws.closed))

    def test_viewer_hanging_up_closes_its_websocket(self):
        self.proxy.start()
        conn = self.connect_viewer()
        self.assertTrue(wait_for(lambda: self.data_websockets()))
        (ws,) = self.data_websockets()
        conn.close()
        self.assertTrue(wait_for(lambda: ws.closed))

    def test_failed_data_connection_hangs_up_the_viewer(self):
        self.factory.fail["data-secret"] = OSError("refused")
        self.proxy.start()
        conn = self.connect_viewer()
        self.assertEqual(conn.recv(10), b"")

    def test_end_of_the_operation_is_reported_once_and_cleans_up(self):
        self.proxy.start()
        conn = self.connect_viewer()
        self.assertTrue(wait_for(lambda: self.data_websockets()))
        self.factory.control.on_closed()
        self.factory.control.on_closed()
        self.assertEqual(self.exits, [True])
        self.assertEqual(conn.recv(10), b"")
        self.assertTrue(self.factory.control.closed)
        self.assertFalse(os.path.exists(self.proxy.socket_path))

    def test_close_disconnects_everything(self):
        self.proxy.start()
        conn = self.connect_viewer()
        self.assertTrue(wait_for(lambda: self.data_websockets()))
        (ws,) = self.data_websockets()
        self.proxy.close()
        self.assertEqual(conn.recv(10), b"")
        self.assertTrue(ws.closed)
        self.assertTrue(self.factory.control.closed)
        self.assertFalse(os.path.exists(os.path.dirname(self.proxy.socket_path)))

    def test_close_while_starting_disconnects_once_connected(self):
        def close_on_connect(ws):
            if ws.resource.endswith("control-secret"):
                self.proxy.close()

        self.factory.on_create = close_on_connect
        self.proxy.start()
        self.assertTrue(self.factory.control.closed)
        self.assertFalse(os.path.exists(os.path.dirname(self.proxy.socket_path)))


class ConsoleProxyWebsocketTest(unittest.TestCase):
    """The proxy with the real websocket client, against a local server."""

    def test_bytes_cross_real_websockets(self):
        patch = mock.patch("builtins.print")
        patch.start()
        self.addCleanup(patch.stop)
        server = FakeLXDWebsocketServer()
        self.addCleanup(server.close)
        client = make_client(f"ws://127.0.0.1:{server.port}")
        client.has_api_extension.return_value = True
        exited = threading.Event()
        proxy = ind.ConsoleProxy(client, "win", on_exit=exited.set)
        proxy.start()
        self.addCleanup(proxy.close)
        self.addCleanup(lambda: shut_down(proxy._control, proxy._control._th))

        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(5)
        conn.connect(proxy.socket_path)
        self.addCleanup(conn.close)
        conn.sendall(b"REDQ")
        self.assertTrue(server.got_message.wait(5))
        self.assertEqual(server.received, [(b"REDQ", True)])
        control, data = server.sockets
        self.assertIn("secret=control-secret", server.requests[0][0])
        self.assertIn("secret=data-secret", server.requests[1][0])

        data.send(b"reply", binary=True)
        self.assertEqual(recv_exactly(conn, 5), b"reply")

        # LXD ends the operation by hanging up the control websocket.
        control.close()
        self.assertTrue(exited.wait(5))
        self.assertEqual(conn.recv(10), b"")


class ConsoleMenuTest(IndicatorTestCase):
    def open_items(self, instances):
        """Builds the menu; returns [(label, sensitive)] for the open items."""
        app = self.make_app(FakeServers({LOCAL: instances}))
        app._refresh_once()
        items = []

        def menu_item(label=None):
            item = mock.Mock(label=label)
            items.append(item)
            return item

        with mock.patch.object(ind.Gtk, "MenuItem", menu_item):
            app._build_or_update_menu()
        return [
            (i.label, i.set_sensitive.call_args.args[0])
            for i in items
            if i.label and ("Console" in i.label or "Terminal" in i.label)
        ]

    INSTANCES = [
        FakeInstance("a-container"),
        vm("b-run"),
        vm("c-off", "Stopped"),
        vm("d-ice", "Frozen"),
    ]

    def test_console_is_offered_for_virtual_machines_only(self):
        self.assertEqual(
            self.open_items(self.INSTANCES),
            [
                ("Terminal", True),
                ("Terminal", True),
                ("Console", True),
                ("Start & Terminal", True),
                ("Start & Console", True),
                ("Terminal", False),
                ("Console", False),
            ],
        )

    def test_console_items_are_disabled_without_spice_gtk(self):
        with mock.patch.object(ind, "SpiceClientGtk", None):
            items = self.open_items([vm("b-run"), vm("c-off", "Stopped")])
        self.assertEqual(
            [item for item in items if "Console" in item[0]],
            [("Console", False), ("Start & Console", False)],
        )

    def test_instance_type_is_listed(self):
        app = self.make_app(FakeServers({LOCAL: self.INSTANCES[:2]}))
        app._refresh_once()
        self.assertEqual(
            [i["type"] for i in app.lxd_instances_cache],
            ["container", "virtual-machine"],
        )

    def test_start_and_console_starts_then_opens_the_console(self):
        win = vm("win", "Stopped")
        app = self.make_app(FakeServers({LOCAL: [win]}))
        app._refresh_once()
        with mock.patch.object(ind.GLib, "idle_add") as idle_add:
            app._start_then_open_console(None, "win")
        self.assertEqual(win.actions, ["start"])
        idle_add.assert_called_once_with(app._on_open_console, None, "win")

    def test_open_console_uses_that_remotes_client(self):
        app = self.make_app(FakeServers({"https://zeta:8443": [vm("win")]}))
        app._refresh_once()
        with mock.patch.object(
            ind, "ConsoleWindow", side_effect=lambda *a, **k: mock.Mock()
        ) as window_class:
            app._on_open_console("zeta", "win")
        (call,) = window_class.call_args_list
        self.assertIs(call.args[0], app.remote_clients["zeta"][1])
        self.assertEqual(call.args[1:], ("zeta", "win"))
        (window,) = app._console_windows
        call.kwargs["on_destroy"](window)
        self.assertEqual(app._console_windows, set())

    def test_open_console_without_connection_reports_error(self):
        app = self.make_app(FakeServers({}, unreachable={LOCAL}))
        app._refresh_once()
        app.notifier = mock.Mock()
        with mock.patch.object(ind, "ConsoleWindow") as window_class:
            app._on_open_console("gone", "win")
        window_class.assert_not_called()
        app.notifier.action_failed.assert_called_once_with(
            "gone", "win", "Open Console", "Not connected."
        )


class FakeMainChannel:
    def __init__(self):
        self.handlers = {}


def connect_signal(obj, signal, handler):
    """GObject.Object.connect, recording handlers on the fake channels."""
    if isinstance(obj, FakeMainChannel):
        obj.handlers[signal] = handler


class FakeDisplayChannel:
    def __init__(self, channel_id=0):
        self.channel_id = channel_id

    def get_property(self, name):
        assert name == "channel-id"
        return self.channel_id


class ConsoleWindowTest(unittest.TestCase):
    """The GTK side, with GTK, GLib and spice-gtk mocked."""

    def setUp(self):
        patches = [
            mock.patch("builtins.print"),
            mock.patch.object(ind, "ConsoleProxy"),
            mock.patch.object(ind.threading, "Thread"),
            mock.patch.object(ind.GLib, "idle_add", side_effect=lambda f, *a: f(*a)),
            mock.patch.object(ind, "SpiceClientGLib"),
            mock.patch.object(ind, "SpiceClientGtk"),
            mock.patch.object(ind.GObject.Object, "connect", wraps=connect_signal),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        ind.Gtk.reset_mock()
        spice = ind.SpiceClientGLib
        spice.MainChannel = FakeMainChannel
        spice.DisplayChannel = FakeDisplayChannel
        for name in ind.ConsoleWindow._ENDED_EVENTS + ("OPENED",):
            setattr(spice.ChannelEvent, name, name)
        spice.Session.return_value.connect.return_value = True
        self.destroyed = []
        self.window = ind.ConsoleWindow(
            mock.sentinel.client, "zeta", "win", on_destroy=self.destroyed.append
        )
        self.proxy = self.window.proxy
        self.proxy.uri = "spice+unix:///tmp/x/spice.sock"
        self.gtk_window = self.window.window
        # Destroying the window runs its "destroy" handler, as GTK would.
        self.gtk_window.destroy.side_effect = lambda: self.window._on_destroy(None)

    def started(self):
        """Runs the start thread's target, as the thread would."""
        ind.threading.Thread.call_args_list[0].kwargs["target"]()

    def test_proxy_is_for_the_instance(self):
        args, _kwargs = ind.ConsoleProxy.call_args
        self.assertEqual(args, (mock.sentinel.client, "win"))
        ind.Gtk.Window.assert_called_once_with(title="zeta:win — Console — LXD")

    def test_spice_session_connects_to_the_proxy(self):
        self.started()
        self.proxy.start.assert_called_once()
        session = ind.SpiceClientGLib.Session.return_value
        session.set_property.assert_called_once_with(
            "uri", "spice+unix:///tmp/x/spice.sock"
        )
        ind.GObject.Object.connect.assert_called_once_with(
            session, "channel-new", self.window._on_channel_new
        )
        session.connect.assert_called_once_with()

    def test_display_channel_shows_the_screen(self):
        self.started()
        session = ind.SpiceClientGLib.Session.return_value
        self.window._on_channel_new(session, FakeDisplayChannel(1))
        ind.SpiceClientGtk.Display.new.assert_not_called()
        self.window._on_channel_new(session, FakeDisplayChannel(0))
        ind.SpiceClientGtk.Display.new.assert_called_once_with(session, 0)
        display = ind.SpiceClientGtk.Display.new.return_value
        display.set_property.assert_any_call("resize-guest", True)
        self.gtk_window.add.assert_called_with(display)
        display.grab_focus.assert_called_once()

    def test_closed_spice_session_closes_the_window(self):
        self.started()
        channel = FakeMainChannel()
        self.window._on_channel_new(None, channel)
        channel.handlers["channel-event"](channel, "OPENED")
        self.gtk_window.destroy.assert_not_called()
        channel.handlers["channel-event"](channel, "CLOSED")
        self.gtk_window.destroy.assert_called_once()

    def test_spice_error_is_shown(self):
        self.started()
        channel = FakeMainChannel()
        self.window._on_channel_new(None, channel)
        channel.handlers["channel-event"](channel, "ERROR_CONNECT")
        self.window.message.set_text.assert_called_with(
            "The console connection failed."
        )
        self.gtk_window.destroy.assert_not_called()

    def test_start_failure_is_shown(self):
        self.proxy.start.side_effect = RuntimeError("not a VM")
        self.started()
        self.window.message.set_text.assert_called_with(
            "Couldn't open the console: not a VM"
        )
        ind.SpiceClientGLib.Session.assert_not_called()

    def test_end_of_the_console_closes_the_window(self):
        ind.ConsoleProxy.call_args.kwargs["on_exit"]()
        self.gtk_window.destroy.assert_called_once()
        self.assertEqual(self.destroyed, [self.window])

    def test_closing_the_window_disconnects(self):
        self.started()
        self.gtk_window.destroy()
        ind.SpiceClientGLib.Session.return_value.disconnect.assert_called_once()
        close_thread = ind.threading.Thread.call_args_list[-1].kwargs
        self.assertEqual(close_thread["target"], self.proxy.close)
        # A late end of the console doesn't destroy it again.
        ind.ConsoleProxy.call_args.kwargs["on_exit"]()
        self.gtk_window.destroy.assert_called_once()

    def test_closed_before_connecting_does_not_start_spice(self):
        self.gtk_window.destroy()
        self.started()
        ind.SpiceClientGLib.Session.assert_not_called()


if __name__ == "__main__":
    unittest.main()
