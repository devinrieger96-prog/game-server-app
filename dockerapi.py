"""The Docker Engine API over /var/run/docker.sock: create, start, stop and remove the game server containers,
read their logs and run commands in them. Same connection code as the dashboard's dockerapi.py."""
import http.client
import json
import os
import re
import socket
import urllib.parse

DOCKER_HOST = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock").strip()
TIMEOUT = 20
API = "/v1.41"   # Docker 20.10 and newer (Unraid 6.10+)


class DockerError(Exception):
    pass


class NotFound(DockerError):
    pass


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def _conn(timeout):
    if DOCKER_HOST.startswith("unix://"):
        return _UnixConnection(DOCKER_HOST[len("unix://"):], timeout)
    u = urllib.parse.urlparse(DOCKER_HOST.replace("tcp://", "http://", 1))
    return http.client.HTTPConnection(u.hostname, u.port or 2375, timeout=timeout)


def available():
    if DOCKER_HOST.startswith("unix://"):
        return os.path.exists(DOCKER_HOST[len("unix://"):])
    return True


def _request(method, path, body=None, timeout=TIMEOUT, stream=False):
    headers = {"Host": "docker"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif method == "POST":
        headers["Content-Length"] = "0"
    try:
        conn = _conn(timeout)
        conn.request(method, API + path, body=data, headers=headers)
        resp = conn.getresponse()
        if stream:
            return resp.status, resp, conn
        try:
            return resp.status, resp.read(), None
        finally:
            conn.close()
    except PermissionError as e:
        raise DockerError("No permission to use the Docker socket.") from e
    except (OSError, http.client.HTTPException) as e:
        raise DockerError("Can't reach Docker (%s)" % type(e).__name__) from e


def _check(status, raw, what):
    if status == 404:
        raise NotFound("%s: not found" % what)
    if status >= 400:
        try:
            msg = json.loads(raw).get("message") or ""
        except (ValueError, AttributeError):
            msg = (raw or b"")[:200].decode("utf-8", "replace")
        raise DockerError("%s failed (%d): %s" % (what, status, msg))


def call(method, path, body=None, what="Docker", timeout=TIMEOUT):
    status, raw, _ = _request(method, path, body, timeout)
    _check(status, raw, what)
    if raw:
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return None


def inspect(name):
    """The container's details, or None if there isn't one."""
    try:
        return call("GET", "/containers/%s/json" % urllib.parse.quote(name), what="Inspect")
    except NotFound:
        return None


def containers(label=None):
    q = "/containers/json?all=1"
    if label:
        q += "&filters=" + urllib.parse.quote(json.dumps({"label": [label]}))
    return call("GET", q, what="List containers")


def create(name, spec):
    return call("POST", "/containers/create?name=%s" % urllib.parse.quote(name), spec, what="Create container")["Id"]


def start(name):
    status, raw, _ = _request("POST", "/containers/%s/start" % urllib.parse.quote(name), timeout=60)
    if status == 304:   # already running
        return
    _check(status, raw, "Start")


def stop(name, wait=60):
    """Stop gracefully: the game images save the world when they get SIGTERM. wait = seconds before a kill."""
    status, raw, _ = _request("POST", "/containers/%s/stop?t=%d" % (urllib.parse.quote(name), wait), timeout=wait + 30)
    if status in (304, 404):
        return
    _check(status, raw, "Stop")


def remove(name):
    status, raw, _ = _request("DELETE", "/containers/%s?force=1&v=0" % urllib.parse.quote(name), timeout=60)
    if status == 404:
        return
    _check(status, raw, "Remove")


def pull(image, progress=None):
    """Download an image (repo:tag). Reads Docker's progress stream to the end; raises on an error in it."""
    repo, _, tag = image.partition(":")
    status, resp, conn = _request("POST", "/images/create?fromImage=%s&tag=%s" % (
        urllib.parse.quote(repo), urllib.parse.quote(tag or "latest")), timeout=1800, stream=True)
    try:
        if status >= 400:
            _check(status, resp.read(), "Download %s" % image)
        buf = b""
        while True:
            chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("error"):
                    raise DockerError("Download %s failed: %s" % (image, msg["error"]))
                if progress and msg.get("status"):
                    progress(msg["status"])
    finally:
        conn.close()


def image_id(image):
    try:
        return call("GET", "/images/%s/json" % urllib.parse.quote(image, safe=""), what="Image")["Id"]
    except NotFound:
        return None


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")


def _demux(raw):
    """Logs of a container without a TTY come in frames with an 8-byte header; with a TTY they're plain."""
    if len(raw) >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b"\0\0\0":
        out, i = [], 0
        while i + 8 <= len(raw):
            n = int.from_bytes(raw[i + 4:i + 8], "big")
            out.append(raw[i + 8:i + 8 + n])
            i += 8 + n
        raw = b"".join(out)
    return ANSI.sub("", raw.decode("utf-8", "replace"))


def logs(name, tail=200, since=None, timestamps=False):
    """The container's log. since = a Unix time (only lines from then on); timestamps puts each line's time
    (RFC 3339, UTC) in front of it."""
    q = "stdout=1&stderr=1&tail=%d" % tail
    if since:
        q += "&since=%d" % int(since)
    if timestamps:
        q += "&timestamps=1"
    status, raw, _ = _request("GET", "/containers/%s/logs?%s" % (urllib.parse.quote(name), q))
    _check(status, raw, "Logs")
    return _demux(raw)


def exec_run(name, cmd, timeout=30):
    """Run a command in a running container and return what it printed."""
    ex = call("POST", "/containers/%s/exec" % urllib.parse.quote(name),
              {"Cmd": cmd, "AttachStdout": True, "AttachStderr": True, "Tty": False}, what="Run command")
    status, raw, _ = _request("POST", "/exec/%s/start" % ex["Id"], {"Detach": False, "Tty": False}, timeout=timeout)
    _check(status, raw, "Run command")
    return _demux(raw).strip()


def own_mount_source(dest):
    """Where a folder of this container (e.g. /servers) is on the host, so game servers can be given the same
    folder. Looks up this container by its hostname, which Docker sets to the container id."""
    me = inspect(socket.gethostname())
    for m in (me or {}).get("Mounts") or []:
        if m.get("Destination") == dest:
            return m.get("Source")
    return None
