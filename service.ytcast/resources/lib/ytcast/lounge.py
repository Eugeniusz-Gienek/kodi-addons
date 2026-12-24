# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""One lounge session: Kodi as a "screen" the YouTube app can talk to, through YouTube's servers.

Follows yt-cast-receiver's Session and RPCConnection (Patrick Kan, MIT License): a screen id kept between
starts, a lounge token, a session started with the full set of parameters, then one long request that
brings the senders' messages and short ones that send ours, one after another.
"""

import http.client
import json
import os
import queue
import socket
import ssl
import threading
import time
import uuid
from urllib.parse import urlencode, urlsplit

from . import protocol

TOKEN_REFRESH_FALLBACK = 13 * 24 * 3600  # yt-cast-receiver's fallback when the server doesn't say
LISTEN_TIMEOUT = 90  # the server sends something at least every half a minute or so
GOODBYE_TIMEOUT = 2
RETRY_MAX = 300


def ssl_context():
    """The system's certificates, or a bundle from one of the usual places when the system has none set"""
    context = ssl.create_default_context()
    if context.cert_store_stats().get("x509_ca", 0):
        return context
    candidates = ["/etc/ssl/cacert.pem", "/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt",
                  "/etc/pki/tls/certs/ca-bundle.crt"]
    try:
        import certifi  # Kodi's script.module.certifi, when it's there
        candidates.insert(0, certifi.where())
    except Exception:
        pass
    for path in candidates:
        if os.path.isfile(path):
            try:
                context.load_verify_locations(path)
                return context
            except Exception:
                continue
    return context


class HttpError(Exception):
    def __init__(self, message, status=None):
        super(HttpError, self).__init__(message)
        self.status = status


class Http(object):
    """Small requests over http.client; a new connection for each, so threads never share one"""

    USER_AGENT = "Mozilla/5.0 (Kodi) ytcast"

    def __init__(self, context=None):
        self.context = context

    def _connection(self, url, timeout):
        parts = urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        if parts.scheme == "https":
            if self.context is None:
                self.context = ssl_context()
            conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout,
                                               context=self.context)
        else:
            conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
        return conn, path

    def request(self, method, url, form=None, timeout=20):
        conn, path = self._connection(url, timeout)
        headers = {"User-Agent": self.USER_AGENT}
        body = None
        if form is not None:
            body = urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", "replace")
            return resp.status, data
        except (OSError, http.client.HTTPException) as e:
            raise HttpError("%s %s: %s" % (method, urlsplit(url).path, e))
        finally:
            conn.close()

    def stream(self, url, on_text, holder, timeout=LISTEN_TIMEOUT):
        """GET url and hand the text over as it comes, until the server ends it. holder.abort() ends it early.
        Returns the HTTP status."""
        conn, path = self._connection(url, timeout)
        holder.attach(conn)
        try:
            conn.request("GET", path, headers={"User-Agent": self.USER_AGENT})
            resp = conn.getresponse()
            if resp.status != 200:
                resp.read()
                return resp.status
            import codecs
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while not holder.aborted:
                data = resp.read1(65536) if hasattr(resp, "read1") else resp.read(1)
                if not data:
                    break
                on_text(decoder.decode(data))
            return 200
        except (OSError, http.client.HTTPException) as e:
            if holder.aborted:
                return 0
            raise HttpError("listening: %s" % e)
        finally:
            holder.detach()
            conn.close()


def _said(body):
    """What YouTube said with an error, short and on one line, for the log (its errors carry no secrets)"""
    text = " ".join((body or "").split())
    if not text or text.lstrip().startswith("<"):
        return ""
    return " (%s)" % (text[:160] + ("..." if len(text) > 160 else ""))


class StreamHolder(object):
    """Lets another thread end a running stream"""

    def __init__(self):
        self.lock = threading.Lock()
        self.conn = None
        self.aborted = False

    def attach(self, conn):
        with self.lock:
            self.conn = conn
            self.aborted = False

    def detach(self):
        with self.lock:
            self.conn = None

    def abort(self):
        with self.lock:
            self.aborted = True
            conn = self.conn
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Session(object):
    """One theme's session ("cl" for the YouTube app, "m" for YouTube Music).

    on_messages(session, messages) is called from the session's own thread; on_state(session, connected) when it
    connects or loses the connection. store keeps the screen and device ids between starts.
    """

    def __init__(self, theme, screen_name, store, on_messages, on_state=None, log=None, http=None,
                 base=None, brand="Kodi", model="Kodi"):
        self.theme = theme
        self.client_name = protocol.CLIENT_NAMES.get(theme, theme)
        self.screen_name = screen_name
        self.store = store
        self.on_messages = on_messages
        self.on_state = on_state or (lambda session, connected: None)
        self.log = log or (lambda message, debug=False: None)
        self.http = http or Http()
        self.base = (base or protocol.BASE).rstrip("/")
        context = (store.get("mdx." + theme) or {}) if store else {}
        # Since December 2026 YouTube wants a screen's secret with its id; an id saved without one is no use
        self.screen_id = context.get("screenId") if context.get("screenIdSecret") else None
        self.screen_secret = context.get("screenIdSecret") if self.screen_id else None
        self.bind = protocol.BindParams(theme, context.get("deviceId") or str(uuid.uuid4()), screen_name,
                                        brand=brand, model=model)
        self.ofs = 0
        self.connected = False
        self.error = ""
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._connected_event = threading.Event()
        self._holder = StreamHolder()
        self._outbox = queue.Queue()
        self._lock = threading.Lock()
        self._token_due = None
        self._threads = []

    # Addresses (the base can be a test server)

    def _url(self, path):
        return self.base + path

    # Running

    def start(self):
        self._stop.clear()
        for name, target in (("listen", self._run), ("send", self._send_loop)):
            t = threading.Thread(name="ytcast-%s-%s" % (self.theme, name), target=target)
            t.daemon = True
            t.start()
            self._threads.append(t)

    def stop(self, timeout=3.0):
        if self._stop.is_set():
            return
        if self.connected:
            try:
                # A goodbye that takes longer doesn't keep Kodi waiting (it allows a stopping add-on 5 s)
                self._send_now([protocol.lounge_screen_disconnected()], timeout=GOODBYE_TIMEOUT)
            except Exception:
                pass
        self._stop.set()
        self._holder.abort()
        self._outbox.put(None)
        for t in self._threads:
            t.join(timeout)
        self._threads = []
        self._set_connected(False)

    def refresh(self):
        """Start over with a new token (keeps the screen id); used when sending fails"""
        self._refresh.set()
        self._holder.abort()

    def wait_connected(self, timeout):
        return self._connected_event.wait(timeout)

    def _set_connected(self, connected):
        changed = connected != self.connected
        self.connected = connected
        if connected:
            self._connected_event.set()
        else:
            self._connected_event.clear()
        if changed:
            try:
                self.on_state(self, connected)
            except Exception as e:
                self.log("%s: state callback failed: %s" % (self.client_name, e))

    def _run(self):
        delay = 5
        listen_failures = 0
        while not self._stop.is_set():
            if not self.connected or self._refresh.is_set():
                self._refresh.clear()
                self._set_connected(False)
                try:
                    self._begin()
                except Exception as e:
                    self.error = str(e)
                    self.log("%s: can't reach YouTube (%s); trying again in %d s" % (self.client_name, e, delay))
                    if self._stop.wait(delay):
                        break
                    delay = min(delay * 2, RETRY_MAX)
                    continue
                delay = 5
                listen_failures = 0
                self.error = ""
                self._set_connected(True)
            if self._token_due and time.time() >= self._token_due:
                self.log("%s: renewing the lounge token" % self.client_name, True)
                self._refresh.set()
                continue
            try:
                status = self._listen()
                if status not in (200, 0):
                    raise HttpError("status %s" % status, status)
                listen_failures = 0
            except Exception as e:
                listen_failures += 1
                self.log("%s: listening failed (%s), %d" % (self.client_name, e, listen_failures), True)
                if listen_failures >= 3 or getattr(e, "status", None) in (400, 401, 403, 404, 410):
                    # The session has gone (expired SID and the like): a new one
                    self._refresh.set()
                elif self._stop.wait(1):
                    break
        self._set_connected(False)

    def _begin(self):
        with self._lock:
            self.bind.reset()
            self.ofs = 0
            from_store = bool(self.screen_id)
            if not self.screen_id:
                self._new_screen()
            try:
                token = self._lounge_token()
            except Exception:
                if not from_store:
                    raise
                self.log("%s: the saved screen id didn't work, making a new one" % self.client_name)
                self._new_screen()
                from_store = False
                token = self._lounge_token()
            self.bind.lounge_token = token["loungeToken"]
            self.bind.screen_secret = self.screen_secret
            interval = token.get("refreshIntervalInMillis")
            self._token_due = time.time() + (float(interval) / 1000.0 if interval else TOKEN_REFRESH_FALLBACK)
            status, body = self.http.request("POST", self._url("/api/lounge/bc/bind?") + self.bind.query("init"),
                                             form={"count": "0"})
            if status != 200:
                if status in (401, 403) and from_store:
                    # YouTube no longer takes this screen: a new one next time
                    self.log("%s: YouTube refused the saved screen, making a new one" % self.client_name)
                    self.screen_id = self.screen_secret = None
                raise HttpError("starting the session: status %s%s" % (status, _said(body)), status)
            messages = protocol.parse_body(body)
            self.bind.update(messages)
            missing = self.bind.missing("rpc")
            if missing:
                raise HttpError("starting the session: no " + ", ".join(missing))
            if self.store:
                self.store.set("mdx." + self.theme, {"screenId": self.screen_id, "screenIdSecret": self.screen_secret,
                                                     "deviceId": self.bind.id})
        self.log("%s: session started" % self.client_name, True)
        rest = [m for m in messages if m.name not in ("c", "S")]
        if rest:
            self._deliver(rest)

    def _new_screen(self):
        """A new screen id and its secret (as Playlet does since YouTube's change of December 2026)"""
        status, body = self.http.request(
            "GET", self._url("/api/lounge/pairing/generate_screen_id?enable_screen_id_secret_generation=true"))
        body = body.strip()
        if status != 200 or not body:
            raise HttpError("getting a screen id: status %s%s" % (status, _said(body)), status)
        try:
            screen = json.loads(body)
        except ValueError:
            screen = None
        if isinstance(screen, dict):
            screen_id, secret = screen.get("screenId"), screen.get("screenIdSecret")
        elif len(body) <= 200 and "<" not in body:
            screen_id, secret = body, None  # the way it was before secrets
        else:
            screen_id, secret = None, None
        if not screen_id:
            raise HttpError("getting a screen id: unexpected answer")
        self.screen_id, self.screen_secret = screen_id, secret
        if not secret:
            self.log("%s: YouTube gave a screen id without a secret" % self.client_name)

    def _lounge_token(self):
        status, body = self.http.request("POST", self._url("/api/lounge/pairing/get_lounge_token_batch"),
                                         form={"screen_ids": self.screen_id})
        if status != 200:
            raise HttpError("getting a lounge token: status %s" % status, status)
        try:
            token = json.loads(body)["screens"][0]
            token["loungeToken"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise HttpError("getting a lounge token: unexpected answer")
        return token

    def _listen(self):
        parser = protocol.StreamParser()

        def on_text(text):
            messages = parser.feed(text)
            if messages:
                self.bind.update(messages)
                self._deliver(messages)

        with self._lock:
            url = self._url("/api/lounge/bc/bind?") + self.bind.query("rpc")
        return self.http.stream(url, on_text, self._holder)

    def _deliver(self, messages):
        messages = [m for m in messages if m.name not in ("noop", "c", "S")]
        if not messages:
            return
        try:
            self.on_messages(self, messages)
        except Exception as e:
            self.log("%s: handling %s failed: %s" % (self.client_name, [m.name for m in messages], e))

    # Pairing

    def register_pairing_code(self, code):
        """Pairs the sender that sent this code (by DIAL) with this screen; raises when YouTube says no"""
        if not self.wait_connected(10):
            raise HttpError("not connected to YouTube" + (" (%s)" % self.error if self.error else ""))
        form = {
            "access_type": "permanent",
            "app": self.bind.app,
            "pairing_code": code,
            "screen_id": self.screen_id,
            "screen_name": self.screen_name,
            "device_id": self.bind.id,
        }
        if self.screen_secret:
            form.update(screenId=self.screen_id, screenIdSecret=self.screen_secret,
                        enforce_screen_id_secret_validation="true")
        status, body = self.http.request("POST", self._url("/api/lounge/pairing/register_pairing_code"), form=form)
        if status != 200:
            raise HttpError("registering the pairing code: status %s%s" % (status, _said(body)), status)

    # Sending

    def send(self, messages):
        """Queues messages for the senders; they go out in order, from the session's sending thread"""
        if not isinstance(messages, (list, tuple)):
            messages = [messages]
        if messages:
            self._outbox.put(list(messages))

    def _send_loop(self):
        while not self._stop.is_set():
            messages = self._outbox.get()
            if messages is None:
                break
            if not self.connected and not self.wait_connected(10):
                self.log("%s: not connected, dropped %s" % (self.client_name, [m.name for m in messages]), True)
                continue
            try:
                self._send_now(messages)
            except Exception as e:
                self.log("%s: sending %s failed (%s), starting over" % (
                    self.client_name, [m.name for m in messages], e), True)
                self.refresh()
                time.sleep(0.5)
                if self.wait_connected(20):
                    # Old message numbers mean nothing in a new session
                    for m in messages:
                        m.aid = None
                    try:
                        self._send_now(messages)
                    except Exception as e2:
                        self.log("%s: sending failed again: %s" % (self.client_name, e2))

    def _send_now(self, messages, timeout=20):
        with self._lock:
            aid = messages[0].aid
            url = self._url("/api/lounge/bc/bind?") + self.bind.query("send", aid)
            form = protocol.send_payload(messages, self.ofs)
            self.ofs += len(messages)
        self.log("%s: sending %s" % (self.client_name, [m.name for m in messages]), True)
        status, body = self.http.request("POST", url, form=form, timeout=timeout)
        if status != 200:
            raise HttpError("status %s" % status, status)
