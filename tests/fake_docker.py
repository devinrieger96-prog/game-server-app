"""A pretend Docker Engine on a unix socket, plus pretend Minecraft servers that answer the server list ping, for
trying the app without Docker. Usage: python3 tests/fake_docker.py /tmp/fake-docker.sock
Started Minecraft servers answer on 127.0.0.1:<their port> with FAKE_PLAYERS (comma list) online. Valheim and
Terraria servers write the log lines the real ones do when they're ready and when FAKE_PLAYERS join."""
import hashlib
import json
import os
import re
import socketserver
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

CONTAINERS, EXECS, LISTENERS = {}, {}, {}
IMAGES = {}
PLAYERS = [p for p in os.environ.get("FAKE_PLAYERS", "Steve_123,AlexPlays").split(",") if p]


def _varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


class SLP(socketserver.BaseRequestHandler):
    def handle(self):
        s = self.request
        s.settimeout(3)
        try:
            s.recv(1024)
            body = json.dumps({"version": {"name": "Paper 1.21.4", "protocol": 769},
                               "players": {"max": 10, "online": len(PLAYERS),
                                           "sample": [{"name": n, "id": "00000000-0000-0000-0000-00000000000%d" % (i + 1)}
                                                      for i, n in enumerate(PLAYERS)]},
                               "description": {"text": "A Minecraft Server"}}).encode()
            pkt = b"\x00" + _varint(len(body)) + body
            s.sendall(_varint(len(pkt)) + pkt)
        except OSError:
            pass


class TCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def listen(port):
    if port in LISTENERS:
        return
    srv = TCP(("127.0.0.1", port), SLP)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    LISTENERS[port] = srv


def unlisten(port):
    srv = LISTENERS.pop(port, None)
    if srv:
        srv.shutdown()
        srv.server_close()


def log(c, *lines):
    c["_log"] += [(time.time(), line) for line in lines]


def later(c, secs, *lines):
    threading.Timer(secs, lambda: c["State"]["Running"] and log(c, *lines)).start()


def frame(text):
    b = text.encode()
    return b"\x01\0\0\0" + struct.pack(">I", len(b)) + b


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def address_string(self):
        return "unix"

    def _send(self, code, body=b"", ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def _c(self, name):
        return CONTAINERS.get(name) or next((c for c in CONTAINERS.values() if c["Id"] == name), None)

    def do_GET(self):
        p = re.sub(r"^/v[\d.]+", "", self.path)
        path = p.split("?")[0]
        if path == "/version":
            return self._send(200, {"Version": "fake"})
        if path == "/containers/json":
            return self._send(200, [{"Id": c["Id"], "Names": ["/" + c["Name"]]} for c in CONTAINERS.values()])
        m = re.match(r"^/containers/([^/]+)/json$", path)
        if m:
            c = self._c(m.group(1))
            return self._send(200, c) if c else self._send(404, {"message": "No such container"})
        m = re.match(r"^/containers/([^/]+)/logs$", path)
        if m:
            c = self._c(m.group(1))
            if not c:
                return self._send(404, {"message": "No such container"})
            from urllib.parse import parse_qs
            qs = parse_qs(p.partition("?")[2])
            since = float(qs.get("since", ["0"])[0])
            stamp = qs.get("timestamps", ["0"])[0] == "1"
            out = []
            for t, line in c["_log"]:
                if t >= since:
                    out.append((time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%09dZ " % int((t % 1) * 1e9)
                                if stamp else "") + line)
            return self._send(200, "\n".join(out).encode(), "text/plain")
        m = re.match(r"^/images/(.+)/json$", path)
        if m:
            from urllib.parse import unquote
            img = unquote(m.group(1))
            return self._send(200, {"Id": IMAGES[img]}) if img in IMAGES else self._send(404, {"message": "no image"})
        self._send(404, {"message": "unknown " + path})

    def do_POST(self):
        p = re.sub(r"^/v[\d.]+", "", self.path)
        path, _, q = p.partition("?")
        body = self._body()
        if path == "/images/create":
            from urllib.parse import parse_qs
            qs = parse_qs(q)
            img = qs["fromImage"][0] + ":" + qs.get("tag", ["latest"])[0]
            time.sleep(1)
            IMAGES[img] = "sha256:" + hashlib.sha1(img.encode()).hexdigest()
            return self._send(200, b'{"status":"Pulling"}\n{"status":"Downloaded newer image"}\n')
        if path == "/containers/create":
            name = q.split("name=")[1]
            env = dict(e.split("=", 1) for e in body["Env"])
            game = body["Labels"].get("game-server-app.game", "minecraft")
            port = int(list(body["HostConfig"]["PortBindings"].values())[0][0]["HostPort"])
            CONTAINERS[name] = {"Id": hashlib.sha1(name.encode() + str(time.time()).encode()).hexdigest(),
                                "Name": name, "Image": IMAGES.get(body["Image"], "sha256:x"),
                                "Config": {"Labels": body["Labels"], "Env": body["Env"]},
                                "State": {"Running": False, "ExitCode": 0, "Restarting": False}, "RestartCount": 0,
                                "NetworkSettings": {"Networks": {}}, "_port": port, "_game": game, "_log": []}
            if game == "minecraft":
                log(CONTAINERS[name], "[init] Running as uid=99 gid=100", "[init] Resolved type %s, version %s" % (
                    env.get("TYPE"), env.get("VERSION", "(from modpack)")))
            return self._send(201, {"Id": CONTAINERS[name]["Id"]})
        m = re.match(r"^/containers/([^/]+)/(start|stop|restart)$", path)
        if m:
            c = self._c(m.group(1))
            if not c:
                return self._send(404, {"message": "No such container"})
            if m.group(2) == "start":
                c["State"].update(Running=True, ExitCode=0,
                                  StartedAt=time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".123456789Z")
                if c["_game"] == "valheim":
                    log(c, "Valheim version: l-0.219.16 (network version 34)", "Starting server",
                        "12/16/2026 03:00:01: Load world: Midgard (Midgard)")
                    later(c, 3, "12/16/2026 03:00:04: Game server connected")
                    for i, n in enumerate(PLAYERS):
                        sid = "7656119800000000%d" % i
                        later(c, 4, "12/16/2026 03:00:09: Got handshake from client %s" % sid,
                              "12/16/2026 03:00:11: Got character ZDOID from %s : -1234%d:1" % (n, i))
                    later(c, 5, "12/16/2026 03:00:15: Connections %d ZDOS:12345  sent:0 recv:0" % len(PLAYERS))
                elif c["_game"] == "terraria":
                    log(c, "Terraria version: 1.4.4.9", "Starting server...", "Terraria Server v1.4.4.9",
                        "Resetting game objects 2%", "Loading world data: 100%")
                    later(c, 3, "Listening on port 7777", "Type 'help' for a list of commands.", ": Server started")
                    for n in PLAYERS:
                        later(c, 4, "192.168.3.20:51234 is connecting...", ": %s has joined." % n)
                else:
                    log(c, "[mc-image-helper] Downloading Paper", "[Server thread/INFO]: Starting minecraft server version 1.21.4",
                        "[Server thread/INFO]: Done (6.2s)! For help, type \"help\"")
                    port = c["_port"]
                    threading.Timer(4, lambda: c["State"]["Running"] and listen(port)).start()
            else:
                c["State"].update(Running=False, ExitCode=0)
                log(c, "[Server thread/INFO]: Stopping server", "[Server thread/INFO]: Saving worlds")
                unlisten(c["_port"])
            return self._send(204)
        m = re.match(r"^/containers/([^/]+)/exec$", path)
        if m:
            eid = hashlib.sha1(str(time.time()).encode()).hexdigest()
            EXECS[eid] = body["Cmd"]
            c = self._c(m.group(1))
            if c and body["Cmd"][0] == "inject":
                log(c, ": " + body["Cmd"][1], "Saving world data: 100%" if body["Cmd"][1] == "save" else
                    ", ".join(PLAYERS) if body["Cmd"][1] == "playing" else "")
            return self._send(201, {"Id": eid})
        m = re.match(r"^/exec/([^/]+)/start$", path)
        if m:
            cmd = EXECS.pop(m.group(1), [])
            out = " ".join(cmd[1:])
            if out.startswith("list"):
                out = "There are %d of a max of 10 players online: %s" % (len(PLAYERS), ", ".join(PLAYERS))
            elif out.startswith("whitelist add"):
                out = "Added %s to the whitelist" % out.split()[-1]
            else:
                out = ""
            return self._send(200, frame(out), "application/vnd.docker.raw-stream")
        self._send(404, {"message": "unknown " + path})

    def do_DELETE(self):
        p = re.sub(r"^/v[\d.]+", "", self.path).split("?")[0]
        m = re.match(r"^/containers/([^/]+)$", p)
        c = self._c(m.group(1)) if m else None
        if c:
            unlisten(c["_port"])
            CONTAINERS.pop(c["Name"], None)
        self._send(204)


class Unix(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


if __name__ == "__main__":
    path = sys.argv[1]
    if os.path.exists(path):
        os.remove(path)
    srv = Unix(path, H)
    print("fake docker on", path, flush=True)
    srv.serve_forever()
