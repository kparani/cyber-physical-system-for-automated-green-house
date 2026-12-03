"""
Minimal MQTT 3.1.1 broker (pure Python, no dependencies).

Fallback for machines where Mosquitto cannot be installed. Supports what the
greenhouse system uses: CONNECT, PUBLISH (QoS 0/1), SUBSCRIBE with + and #
wildcards, retained messages (kept in memory only, like Mosquitto's default
`persistence false`), UNSUBSCRIBE, PINGREQ and DISCONNECT.

Usage:  python testbed/mini_broker.py --port 1883
"""
import argparse
import asyncio
import sys


def topic_matches(filt: str, topic: str) -> bool:
    f, t = filt.split("/"), topic.split("/")
    for i, part in enumerate(f):
        if part == "#":
            return True
        if i >= len(t):
            return False
        if part != "+" and part != t[i]:
            return False
    return len(f) == len(t)


def enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def enc_str(s: bytes) -> bytes:
    return len(s).to_bytes(2, "big") + s


class Broker:
    def __init__(self, verbose=False):
        self.sessions = {}      # client_id -> Session
        self.retained = {}      # topic -> payload
        self.verbose = verbose

    def log(self, *a):
        if self.verbose:
            print("[broker]", *a, flush=True)

    def route(self, topic: str, payload: bytes, retain: bool):
        if retain:
            if payload:
                self.retained[topic] = payload
            else:
                self.retained.pop(topic, None)
        for s in list(self.sessions.values()):
            if any(topic_matches(f, topic) for f in s.subs):
                s.send_publish(topic, payload, retain=False)


class Session:
    def __init__(self, broker, reader, writer):
        self.b, self.r, self.w = broker, reader, writer
        self.client_id = None
        self.subs = set()

    def send(self, data: bytes):
        try:
            self.w.write(data)
        except Exception:
            pass

    def send_publish(self, topic: str, payload: bytes, retain: bool):
        body = enc_str(topic.encode()) + payload
        self.send(bytes([0x30 | (1 if retain else 0)]) + enc_len(len(body)) + body)

    async def read_packet(self):
        h = await self.r.readexactly(1)
        mult, n = 1, 0
        while True:
            b = (await self.r.readexactly(1))[0]
            n += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        body = await self.r.readexactly(n) if n else b""
        return h[0], body

    async def run(self):
        try:
            while True:
                h, body = await self.read_packet()
                ptype, flags = h >> 4, h & 0x0F
                if ptype == 1:      # CONNECT
                    i = 2 + int.from_bytes(body[0:2], "big")      # protocol name
                    i += 1                                         # level
                    cflags = body[i]; i += 1
                    i += 2                                         # keepalive
                    ln = int.from_bytes(body[i:i + 2], "big"); i += 2
                    cid = body[i:i + ln].decode(errors="replace") or f"anon-{id(self)}"
                    old = self.b.sessions.get(cid)
                    if old is not None and old is not self:
                        old.w.close()                              # spec: drop older session
                    self.client_id = cid
                    self.b.sessions[cid] = self
                    self.send(b"\x20\x02\x00\x00")
                    self.b.log("CONNECT", cid)
                elif ptype == 3:    # PUBLISH
                    qos, retain = (flags >> 1) & 3, flags & 1
                    tl = int.from_bytes(body[0:2], "big")
                    topic = body[2:2 + tl].decode(errors="replace")
                    i = 2 + tl
                    pid = None
                    if qos:
                        pid = body[i:i + 2]; i += 2
                    payload = body[i:]
                    if qos == 1:
                        self.send(b"\x40\x02" + pid)
                    elif qos == 2:
                        self.send(b"\x50\x02" + pid)
                    self.b.log("PUBLISH", self.client_id, topic, payload[:20])
                    self.b.route(topic, payload, bool(retain))
                elif ptype == 6:    # PUBREL
                    self.send(b"\x70\x02" + body[0:2])
                elif ptype == 8:    # SUBSCRIBE
                    pid, i, granted, new = body[0:2], 2, bytearray(), []
                    while i < len(body):
                        ln = int.from_bytes(body[i:i + 2], "big"); i += 2
                        f = body[i:i + ln].decode(errors="replace"); i += ln
                        i += 1                                     # requested qos
                        self.subs.add(f); new.append(f); granted.append(0)
                    self.send(b"\x90" + enc_len(2 + len(granted)) + pid + bytes(granted))
                    for t, p in list(self.b.retained.items()):
                        if any(topic_matches(f, t) for f in new):
                            self.send_publish(t, p, retain=True)
                elif ptype == 10:   # UNSUBSCRIBE
                    pid, i = body[0:2], 2
                    while i < len(body):
                        ln = int.from_bytes(body[i:i + 2], "big"); i += 2
                        self.subs.discard(body[i:i + ln].decode(errors="replace")); i += ln
                    self.send(b"\xB0\x02" + pid)
                elif ptype == 12:   # PINGREQ
                    self.send(b"\xD0\x00")
                elif ptype == 14:   # DISCONNECT
                    break
                await self.w.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if self.client_id and self.b.sessions.get(self.client_id) is self:
                del self.b.sessions[self.client_id]
            try:
                self.w.close()
            except Exception:
                pass


async def main(host, port, verbose):
    broker = Broker(verbose)

    async def handle(r, w):
        await Session(broker, r, w).run()

    server = await asyncio.start_server(handle, host, port)
    print(f"[mini_broker] listening on {host}:{port}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    try:
        asyncio.run(main(a.host, a.port, a.verbose))
    except KeyboardInterrupt:
        sys.exit(0)
