"""Local fake HLS origin used by the checker tests.

Every route mirrors a failure mode seen in the real playlists, so the tests
assert behaviour instead of network luck. Standard library only.
"""
from __future__ import annotations

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 同一个 404/占位响应体；真正的媒体分片按路径派生，避免不同频道被误判成同一路流。
PAYLOAD = b"G" * 4096
GUARDED = {"/g0.ts", "/g1.ts"}


def body_for(path: str) -> bytes:
    """每个路径一个稳定的独立内容：指纹区分得开『同一路流』与『不同源』。"""
    seed = hashlib.sha256(path.encode()).digest()
    return (seed * 128)[:4096]


def media(segments, key=None, init=None, endlist=True):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10"]
    if not endlist:  # 直播清单带序号，扇出判据要用它
        lines.append("#EXT-X-MEDIA-SEQUENCE:1000")
    if init:
        lines.append(f'#EXT-X-MAP:URI="{init}"')
    if key:
        lines.append(f'#EXT-X-KEY:METHOD={key[0]},URI="{key[1]}"')
    for name in segments:
        lines += ["#EXTINF:10.0,", name]
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


# 低档全是失效分片，高档正常
MASTER_LOW_DEAD = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=41457,CODECS="mp4a.40.2"
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1927833,CODECS="mp4a.40.2, avc1.4d401f"
high/index.m3u8
"""

# 最高档的清单本身就是 404，必须回落到次高档（次高档用独立分片，避免和 /master.m3u8 撞指纹）
MASTER_TOP_DEAD = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1927833
dead-high/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=232370
high2/index.m3u8
"""

MASTER_ALL_DEAD = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=991714
dead-high/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=649879
dead-high/index.m3u8
"""


def build_routes():
    hls = "application/vnd.apple.mpegurl"
    routes = {
        "/master.m3u8": (200, hls, MASTER_LOW_DEAD),
        "/master-top-dead.m3u8": (200, hls, MASTER_TOP_DEAD),
        "/master-dead.m3u8": (200, hls, MASTER_ALL_DEAD),
        "/low/index.m3u8": (200, hls, media(["low0.ts", "low1.ts"], endlist=False)),
        "/high/index.m3u8": (200, hls, media(["high0.ts", "high1.ts"], endlist=False)),
        "/high2/index.m3u8": (200, hls, media(["h20.ts", "h21.ts"], endlist=False)),
        # 直播滑窗：最早的 s0 已滚出窗口（独占一路流，便于断言 PASS）
        "/slider-solo.m3u8": (200, hls, media(["t0.ts", "t1.ts", "t2.ts", "t3.ts"], endlist=False)),
        "/slider.m3u8": (200, hls, media(["s0.ts", "s1.ts", "s2.ts", "s3.ts"], endlist=False)),
        # 两个不同频道名共用的同一路流：链路全通，但内容不可信
        "/dup.m3u8": (200, hls, media(["d0.ts", "d1.ts"], endlist=False)),
        "/enc.m3u8": (200, hls, media(["e0.ts", "e1.ts"], key=("AES-128", "key.bin"))),
        "/enc-missing-key.m3u8": (200, hls,
                                  media(["e2.ts", "e3.ts"], key=("AES-128", "gone.bin"))),
        "/cmaf.m3u8": (200, hls, media(["c0.m4s", "c1.m4s"], init="init.mp4", endlist=False)),
        "/cmaf-missing-init.m3u8": (200, hls,
                                    media(["c2.m4s", "c3.m4s"], init="no-init.mp4")),
        "/guarded.m3u8": (200, hls, media(["g0.ts", "g1.ts"], endlist=False)),
        "/direct.ts": (200, "video/mp2t", PAYLOAD),
        "/page.html": (200, "text/html; charset=utf-8",
                       "<html><body>403 hotlink protected</body></html>"),
        "/empty.m3u8": (200, hls, ""),
        "/missing.m3u8": (404, "text/plain", "not found"),
        "/key.bin": (200, "application/octet-stream", b"K" * 16),
    }
    for path in ("high/high0.ts", "high/high1.ts", "high2/h20.ts", "high2/h21.ts",
                 "s1.ts", "s2.ts", "s3.ts", "t1.ts", "t2.ts", "t3.ts", "d0.ts", "d1.ts",
                 "e0.ts", "e1.ts", "e2.ts", "e3.ts", "c0.m4s", "c1.m4s",
                 "c2.m4s", "c3.m4s", "init.mp4", "g0.ts", "g1.ts"):
        routes["/" + path] = (200, "video/MP2T", PAYLOAD)
    for path in ("low/low0.ts", "low/low1.ts", "s0.ts", "t0.ts", "gone.bin", "no-init.mp4",
                 "dead-high/index.m3u8"):
        routes[path] = (404, "text/plain", "gone")
    return routes


class _Handler(BaseHTTPRequestHandler):
    routes = build_routes()
    hits = 0

    def do_GET(self):  # noqa: N802 - stdlib naming
        _Handler.hits += 1
        path = self.path.split("?")[0]
        if path in GUARDED and self.headers.get("Referer") != "https://example.test/":
            self._send(403, "text/plain", b"referer required")
            return
        code, ctype, body = _Handler.routes.get(path, (404, "text/plain", "not found"))
        if body is PAYLOAD:  # 分片内容按路径派生，同一路径（=同一路流）才撞指纹
            body = body_for(path)
        self._send(code, ctype, body.encode() if isinstance(body, str) else body)

    def _send(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # keep test output clean
        pass


class FixtureServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    with FixtureServer() as srv:
        print(srv.base)
        input("回车退出…")
