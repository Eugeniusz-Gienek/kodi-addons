# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""The DIAL side: what the YouTube app reads after finding Kodi on the network, and where it sends the pairing code.
Also the manifests yt-dlp's lookups write, at /manifest/<name>, for Kodi on this machine only: InputStream
Adaptive reads a manifest only over HTTP.

Answers as yt-cast-receiver's DIAL server (peer-dial, MIT License) does.
"""

import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs
from xml.sax.saxutils import escape

DEVICE_DESC = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <specVersion>
    <major>1</major>
    <minor>0</minor>
  </specVersion>
  <URLBase>{base}</URLBase>
  <device>
    <deviceType>urn:dial-multiscreen-org:device:dial:1</deviceType>
    <friendlyName>{name}</friendlyName>
    <manufacturer>{manufacturer}</manufacturer>
    <modelName>{model}</modelName>
    <UDN>uuid:{uuid}</UDN>
    <serviceList>
      <service>
        <serviceType>urn:dial-multiscreen-org:service:dial:1</serviceType>
        <serviceId>urn:dial-multiscreen-org:serviceId:dial</serviceId>
        <controlURL>/ssdp/notfound</controlURL>
        <eventSubURL>/ssdp/notfound</eventSubURL>
        <SCPDURL>/ssdp/notfound</SCPDURL>
      </service>
    </serviceList>
  </device>
</root>
"""

APP_DESC = """<?xml version="1.0" encoding="UTF-8"?>
<service xmlns="urn:dial-multiscreen-org:schemas:dial" dialVer="1.7">
  <name>YouTube</name>
  <options allowStop="false"/>
  <state>{state}</state>
{link}</service>
"""

MAX_BODY = 8192
IDLE_TIMEOUT = 60
MAX_MANIFEST = 1024 * 1024


def local(address):
    """Whether a client's address is this machine's own"""
    return address in ("127.0.0.1", "::1") or address.startswith(("127.", "::ffff:127."))


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    log = None

    def __init__(self, *args, **kwargs):
        HTTPServer.__init__(self, *args, **kwargs)
        self.open = set()  # the connections being served: closed on stop, so their threads end
        self.open_lock = threading.Lock()

    def close_connections(self):
        """Ends every connection still open (a phone's kept-alive one, waiting for its next request): Kodi
        waits for all of an add-on's threads when it stops it, and kills it after 5 s"""
        with self.open_lock:
            connections = list(self.open)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, request, client_address):
        # A phone that gave up waiting and hung up is nothing to print a traceback about
        import sys
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionError, TimeoutError)):
            if self.log:
                self.log("DIAL %s hung up (%s)" % (client_address[0], error), True)
            return
        HTTPServer.handle_error(self, request, client_address)


class DialServer(object):
    """launch(theme, pairing_code) pairs a sender (raises when it can't); running() says whether YouTube's
    side is reachable; manifest(name) gives the path of a manifest handed to Kodi, or None. Names are read when
    asked, so a change shows at once."""

    def __init__(self, port, uuid, pid, name, launch, running, log=None, manufacturer="Kodi", model="Kodi",
                 manifest=None):
        self.port = port
        self.uuid = uuid
        self.pid = pid
        self.name = name
        self.launch = launch
        self.running = running
        self.log = log or (lambda message, debug=False: None)
        self.manufacturer = manufacturer
        self.model = model
        self.manifest = manifest or (lambda name: None)  # name -> the file's path, for those handed to Kodi
        self.server = None
        self.thread = None

    def start(self):
        handler = _handler(self)
        try:
            self.server = _Server(("", self.port), handler)
        except OSError as e:
            if not self.port:
                raise
            self.log("port %d is taken (%s), using a free one" % (self.port, e))
            self.server = _Server(("", 0), handler)
        self.server.log = self.log
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(name="ytcast-dial", target=self.server.serve_forever, kwargs={"poll_interval": 0.5})
        self.thread.daemon = True
        self.thread.start()
        return self.port

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server.close_connections()
            self.server = None


def _handler(dial):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ytcast/1.0"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = IDLE_TIMEOUT  # a kept-alive connection left idle this long is closed

        def setup(self):
            BaseHTTPRequestHandler.setup(self)
            with self.server.open_lock:
                self.server.open.add(self.connection)

        def finish(self):
            with self.server.open_lock:
                self.server.open.discard(self.connection)
            try:
                BaseHTTPRequestHandler.finish(self)
            except OSError:
                pass

        def log_message(self, fmt, *args):
            dial.log("DIAL %s %s" % (self.address_string(), fmt % args), True)

        def _path(self):
            path = self.path.split("?", 1)[0]
            while "//" in path:
                path = path.replace("//", "/")
            return path.rstrip("/") or "/"

        def _base(self):
            host = self.headers.get("Host") or "%s:%d" % (self.server.server_address[0], dial.port)
            return "http://" + host

        def _reply(self, status, body=b"", headers=None):
            try:
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)
            except (ConnectionError, TimeoutError) as e:
                # The phone stopped waiting (it asks again by itself)
                self.close_connection = True
                dial.log("DIAL %s hung up before the answer (%s)" % (self.address_string(), e), True)

        def do_GET(self):
            path = self._path()
            if path == "/ssdp/device-desc.xml":
                base = self._base()
                body = DEVICE_DESC.format(base=escape(base), name=escape(dial.name()), uuid=escape(dial.uuid),
                                          manufacturer=escape(dial.manufacturer), model=escape(dial.model))
                self._reply(200, body.encode("utf-8"), {
                    "Content-Type": "application/xml",
                    "Application-URL": base + "/apps",
                })
            elif path == "/apps":
                self._reply(204)
            elif path == "/apps/YouTube":
                running = dial.running()
                link = '  <link rel="run" href="%s"/>\n' % escape(dial.pid) if running else ""
                body = APP_DESC.format(state="running" if running else "stopped", link=link)
                self._reply(200, body.encode("utf-8"), {"Content-Type": "application/xml"})
            elif path.startswith("/manifest/") and local(self.client_address[0]):
                self._manifest(path[len("/manifest/"):])
            else:
                self._reply(404)

        do_HEAD = do_GET

        def _manifest(self, name):
            found = dial.manifest(name)
            try:
                with open(found, "rb") as f:
                    body = f.read(MAX_MANIFEST)
            except (TypeError, OSError):
                self._reply(404)
                return
            self._reply(200, body, {"Content-Type": "application/dash+xml", "Cache-Control": "no-store"})

        def do_POST(self):
            path = self._path()
            if path != "/apps/YouTube":
                self._reply(404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._reply(413)
                return
            body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
            data = {k: v[0] for k, v in parse_qs(body.strip()).items() if v}
            code = data.get("pairingCode")
            theme = data.get("theme") or "cl"
            was_running = dial.running()
            if not code:
                dial.log("DIAL launch without a pairing code")
                self._reply(400)
                return
            try:
                dial.launch(theme, code)
            except Exception as e:
                dial.log("pairing failed: %s" % e)
                self._reply(503)
                return
            self._reply(200 if was_running else 201, b"", {
                "Location": "%s/apps/YouTube/%s" % (self._base(), dial.pid)})

        def do_DELETE(self):
            path = self._path()
            if path.startswith("/apps/YouTube/"):
                self._reply(405)  # allowStop="false": a sender doesn't stop the receiver
            else:
                self._reply(404)

        def do_OPTIONS(self):
            self._reply(204, b"", {"Allow": "GET, POST, DELETE, OPTIONS"})

    return Handler
