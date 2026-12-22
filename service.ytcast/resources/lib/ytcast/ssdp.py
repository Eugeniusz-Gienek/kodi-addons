# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""SSDP: answers the YouTube app's search for DIAL devices on the network, so Kodi shows up in its cast list.

Shares port 1900 with Kodi's own UPnP (both sockets allow reuse), as TubeCast (enen92, MIT License) does.
"""

import email.utils
import platform
import socket
import threading

GROUP = "239.255.255.250"
PORT = 1900
DIAL_SERVICE = "urn:dial-multiscreen-org:service:dial:1"
DIAL_DEVICE = "urn:dial-multiscreen-org:device:dial:1"
ALIVE_EVERY = 600


def parse_request(data):
    """(method line, headers with upper-case names) of an SSDP datagram"""
    try:
        text = data.decode("utf-8", "replace")
    except AttributeError:
        text = data
    lines = text.replace("\r\n", "\n").split("\n")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().upper()] = v.strip()
    return lines[0].strip(), headers


def search_targets(uuid):
    return (DIAL_SERVICE, DIAL_DEVICE, "upnp:rootdevice", "uuid:" + uuid)


def answer_for(data, uuid):
    """The search target to answer with, or None when the datagram isn't a search for us"""
    first, headers = parse_request(data)
    if not first.upper().startswith("M-SEARCH"):
        return None
    st = headers.get("ST", "")
    if st == "ssdp:all":
        return DIAL_SERVICE
    if st in search_targets(uuid):
        return st
    return None


def local_ip_for(address):
    """Our address as seen from there (the one to put in LOCATION)"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((address, 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


class Ssdp(object):
    def __init__(self, uuid, port, log=None, boot_id=1):
        self.uuid = uuid
        self.http_port = port
        self.log = log or (lambda message, debug=False: None)
        self.boot_id = boot_id
        self.server = "%s/%s UPnP/1.1 ytcast/1.0" % (platform.system() or "Linux", platform.release() or "1")
        self.sock = None
        self.thread = None
        self.error = ""
        self._stop = threading.Event()

    def _location(self, ip):
        return "http://%s:%d/ssdp/device-desc.xml" % (ip, self.http_port)

    def reply(self, st, ip):
        return ("HTTP/1.1 200 OK\r\n"
                "CACHE-CONTROL: max-age=1800\r\n"
                "DATE: %s\r\n"
                "EXT:\r\n"
                "LOCATION: %s\r\n"
                "SERVER: %s\r\n"
                "ST: %s\r\n"
                "USN: uuid:%s::%s\r\n"
                "BOOTID.UPNP.ORG: %d\r\n"
                "CONFIGID.UPNP.ORG: 1\r\n"
                "\r\n") % (email.utils.formatdate(usegmt=True), self._location(ip), self.server, st, self.uuid, st,
                          self.boot_id)

    def notify(self, nts, nt, ip):
        lines = ["NOTIFY * HTTP/1.1", "HOST: %s:%d" % (GROUP, PORT), "NT: %s" % nt, "NTS: %s" % nts,
                 "USN: uuid:%s::%s" % (self.uuid, nt), "BOOTID.UPNP.ORG: %d" % self.boot_id,
                 "CONFIGID.UPNP.ORG: 1"]
        if nts == "ssdp:alive":
            lines[2:2] = ["CACHE-CONTROL: max-age=1800", "LOCATION: %s" % self._location(ip),
                          "SERVER: %s" % self.server]
        return "\r\n".join(lines) + "\r\n\r\n"

    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        s.bind(("", PORT))
        mreq = socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0")
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(1.0)
        self.sock = s
        self._stop.clear()
        self.thread = threading.Thread(name="ytcast-ssdp", target=self._run)
        self.thread.daemon = True
        self.thread.start()

    def stop(self):
        self._stop.set()
        if self.thread:
            self.thread.join(3)
            self.thread = None
        if self.sock:
            self._announce("ssdp:byebye")
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _announce(self, nts):
        ip = local_ip_for(GROUP)
        if not ip or not self.sock:
            return
        for nt in (DIAL_DEVICE, DIAL_SERVICE):
            try:
                self.sock.sendto(self.notify(nts, nt, ip).encode("utf-8"), (GROUP, PORT))
            except OSError as e:
                self.log("SSDP announce failed: %s" % e, True)

    def _run(self):
        self._announce("ssdp:alive")
        waited = 0.0
        while not self._stop.is_set():
            try:
                data, address = self.sock.recvfrom(4096)
            except socket.timeout:
                waited += 1.0
                if waited >= ALIVE_EVERY:
                    waited = 0.0
                    self._announce("ssdp:alive")
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            st = answer_for(data, self.uuid)
            if not st:
                continue
            ip = local_ip_for(address[0])
            if not ip:
                continue
            self.log("SSDP search from %s (%s)" % (address[0], st), True)
            try:
                self.sock.sendto(self.reply(st, ip).encode("utf-8"), address)
            except OSError as e:
                self.log("SSDP answer failed: %s" % e, True)
