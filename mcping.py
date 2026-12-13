"""Ask a Minecraft (Java) server who's online, the way the game's server list does (Server List Ping)."""
import json
import socket
import struct
import time


def _varint(n):
    out = b""
    n &= 0xFFFFFFFF
    while True:
        b = n & 0x7F
        n >>= 7
        out += struct.pack("B", b | (0x80 if n else 0))
        if not n:
            return out


def _read_varint(sock):
    n = 0
    for i in range(5):
        b = sock.recv(1)
        if not b:
            raise OSError("connection closed")
        n |= (b[0] & 0x7F) << (7 * i)
        if not b[0] & 0x80:
            return n
    raise OSError("bad varint")


def _packet(data):
    return _varint(len(data)) + data


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("connection closed")
        buf += chunk
    return buf


def _text(desc):
    """The MOTD can be a string or chat components."""
    if isinstance(desc, str):
        return desc
    if isinstance(desc, dict):
        return (desc.get("text") or "") + "".join(_text(x) for x in desc.get("extra") or [])
    if isinstance(desc, list):
        return "".join(_text(x) for x in desc)
    return ""


def ping(host, port, timeout=3.0):
    """{"online", "max", "names", "version", "motd", "ms"} or None if nothing answered."""
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            h = host.encode()
            s.sendall(_packet(b"\x00" + _varint(767) + _varint(len(h)) + h + struct.pack(">H", port) + _varint(1)))
            s.sendall(_packet(b"\x00"))
            _read_varint(s)                 # packet length
            if _read_varint(s) != 0:
                return None
            n = _read_varint(s)
            if n > 1_000_000:
                return None
            data = json.loads(_recv_exact(s, n).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    players = data.get("players") or {}
    names = sorted({p.get("name") for p in players.get("sample") or [] if p.get("name")
                    and p.get("id") != "00000000-0000-0000-0000-000000000000"}, key=str.lower)
    return {"online": int(players.get("online") or 0), "max": int(players.get("max") or 0), "names": names,
            "version": (data.get("version") or {}).get("name") or "", "motd": _text(data.get("description")).strip(),
            "ms": int((time.time() - t0) * 1000)}
