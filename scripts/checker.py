#!/usr/bin/env python3
"""CatTV stream checker (single implementation).

This replaces check_live.py / check_v3.py / check_v3_1.py / check_v3_1_1.py.
Standard library only, so it runs on a bare GitHub runner without pip install.

Design rules
------------
* PASS  = 播放器起播所需的每一步都可从当前网络取到：
          master -> 选中的 variant -> (EXT-X-KEY) -> (EXT-X-MAP) -> 最新的媒体分片。
* PARTIAL = 主清单可达，但某一步没验证成功（内部脆弱的证据保留在 detail 里）。
* FAIL  = 清单本身取不到或没有任何媒体 URI。

Usage
-----
    python scripts/checker.py live/live.m3u --outdir reports
    python scripts/checker.py live/live.m3u --limit 5          # 冒烟测试
    python scripts/checker.py live/live.m3u --retest-from reports/status.csv
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MAX_PLAYLIST_BYTES = 1024 * 1024
MAX_SEGMENT_BYTES = 512 * 1024
MAX_INIT_BYTES = 512 * 1024
RETRYABLE = {
    "TIMEOUT", "CONNECTION_RESET", "CONNECTION_REFUSED", "DNS_ERROR",
    "HTTP_429", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504",
}
FIELDS = [
    "name", "tvg_id", "channel_key", "group", "status", "scheme", "http_status", "playlist_type",
    "variant_bw", "variants_tried", "segments_in_playlist", "segments_tested",
    "segment_http", "newest_segment_ok", "key_method", "key_ok", "map_ok",
    "content_type", "redirect_host", "seg_prefixes", "discontinuities",
    "media_seq", "seq_delta", "stream_switch",
    "requests", "elapsed_ms", "detail",
    "endpoint_key", "url_fingerprint", "fingerprint", "fp_shared_count",
    "fp_suspect", "unreliable_reason", "url",
    "excluded", "exclude_reason", "suspect_state", "suspect_count",
    "suspect_first_seen", "suspect_last_seen", "cross_channel",
    "channel_switch", "kept_manual",
]

# 判「不可信」时，组内 media sequence 相差不超过这么多，说明是同一路流在扇出。
FANOUT_SEQ_SPREAD = 5

# 单次检测先记录 SUSPECT；同一 URL 指纹在连续两轮仍命中，才降级为 UNRELIABLE。
SUSPECT_REQUIRED_RUNS = 2
SUSPECT_STATE_VERSION = 1

# 订阅清单的分组顺序：播放器按 group-title 分段显示，这里定死顺序，
# 免得新加的源插到哪算哪、同一个分组被拆成好几段。
GROUP_ORDER = ["央视", "卫视", "地方", "港澳台", "影视", "体育", "纪录", "其他"]

# 历史遗留 / 手写的组名，统一并到 GROUP_ORDER 里的名字上。
GROUP_ALIASES = {
    "香港-综合": "港澳台",
    "香港": "港澳台",
    "澳门": "港澳台",
    "台湾": "港澳台",
    "港澳": "港澳台",
    "其它": "其他",
    "未分组": "其他",
}


def canonical_group(name: str) -> str:
    """把任意组名收敛到 GROUP_ORDER 里的一个，认不出来的归「其他」。"""
    g = (name or "").strip()
    g = GROUP_ALIASES.get(g, g)
    return g if g in GROUP_ORDER else "其他"


def group_sort_key(name: str) -> int:
    """分组排序键：GROUP_ORDER 的先后即列表里的先后。"""
    return GROUP_ORDER.index(canonical_group(name))


def set_group_title(attrs: str, group: str) -> str:
    """把 #EXTINF 属性串里的 group-title 改成规定的组名，缺了就在末尾补上。"""
    if 'group-title="' in attrs:
        return re.sub(r'group-title="[^"]*"', f'group-title="{group}"', attrs, count=1)
    return f'{attrs} group-title="{group}"'.strip()


# --------------------------------------------------------------------------- #
# m3u parsing
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    extinf: str
    url: str
    name: str
    group: str
    opts: list[str] = field(default_factory=list)

    def headers(self) -> dict[str, str]:
        headers = {"User-Agent": DEFAULT_UA}
        for opt in self.opts:
            low = opt.lower()
            if low.startswith("#extvlcopt:http-referrer="):
                headers["Referer"] = opt.split("=", 1)[1]
            elif low.startswith("#extvlcopt:http-user-agent="):
                headers["User-Agent"] = opt.split("=", 1)[1]
        return headers


def split_extinf(line: str) -> tuple[str, str]:
    """Split '#EXTINF:<dur> <attrs>,<Name>' at the first comma outside quotes."""
    body = line[len("#EXTINF"):].lstrip(":")
    in_quote = False
    for i, ch in enumerate(body):
        if ch == '"':
            in_quote = not in_quote
        elif ch == "," and not in_quote:
            return body[:i].strip(), body[i + 1:].strip()
    return body.strip(), ""


def parse_attributes(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r'([A-Za-z0-9_-]+)=("[^"]*"|[^,]*)', text):
        out[m.group(1).upper()] = m.group(2).strip('"')
    return out


def parse_playlist(path: Path) -> list[Entry]:
    if not path.exists():
        raise SystemExit(f"找不到输入文件：{path}")
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    entries: list[Entry] = []
    extinf: str | None = None
    opts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            extinf, opts = line, []
        elif line.upper().startswith("#EXTVLCOPT"):
            opts.append(line)
        elif line.startswith("#"):
            continue
        elif re.match(r"^https?://", line, re.I):
            _, name = split_extinf(extinf) if extinf else ("", "")
            attrs = parse_attributes(extinf) if extinf else {}
            entries.append(
                Entry(extinf or "#EXTINF:-1,", line, name or "未命名频道",
                      attrs.get("GROUP-TITLE", ""), opts)
            )
            extinf, opts = None, []
    return entries


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #
class HttpStatusError(Exception):
    def __init__(self, code: int, reason: object):
        self.code = code
        self.reason = str(reason)
        super().__init__(f"HTTP {code} {self.reason}")


def _code_for_type(exc_type: type) -> str:
    """ConnectionResetError -> CONNECTION_RESET, socket.gaierror -> GAIERROR."""
    name = exc_type.__name__
    if name.endswith("Error"):
        name = name[:-5]
    name = re.sub(r"(?<!^)(?=[A-Z])", "_", name)
    return name.upper() or "ERROR"


def classify_error(exc: Exception) -> str:
    if isinstance(exc, HttpStatusError):
        return f"HTTP_{exc.code}"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP_{exc.code}"
    if isinstance(exc, socket.gaierror):
        return "DNS_ERROR"
    if isinstance(exc, ssl.SSLError):
        return "SSL_ERROR"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "TIMEOUT"
    if isinstance(exc, ConnectionResetError):
        return "CONNECTION_RESET"
    if isinstance(exc, ConnectionRefusedError):
        return "CONNECTION_REFUSED"
    reason = getattr(exc, "reason", None)
    if isinstance(reason, BaseException):
        if isinstance(reason, socket.gaierror):
            return "DNS_ERROR"
        if isinstance(reason, ssl.SSLError):
            return "SSL_ERROR"
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return "TIMEOUT"
        return _code_for_type(type(reason))
    return _code_for_type(type(exc))


@dataclass
class Fetched:
    ok: bool
    status: str
    content_type: str
    body: bytes
    final_url: str
    error: str
    elapsed_ms: int


def fetch_once(url: str, timeout: float, limit: int, headers: dict[str, str]) -> Fetched:
    started = time.monotonic()
    req = urllib.request.Request(
        url, headers={**headers, "Accept": "*/*", "Connection": "close"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(limit)
            return Fetched(
                200 <= resp.status < 300, str(resp.status),
                resp.headers.get("Content-Type", "") or "", body,
                resp.geturl(), "", int((time.monotonic() - started) * 1000),
            )
    except urllib.error.HTTPError as exc:
        return Fetched(
            False, str(exc.code),
            (exc.headers.get("Content-Type", "") if exc.headers else "") or "",
            b"", exc.geturl() or url, f"HTTP_{exc.code}",
            int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:  # noqa: BLE001 - every failure is reported, never raised
        return Fetched(
            False, "ERR", "", b"", url, classify_error(exc),
            int((time.monotonic() - started) * 1000),
        )


def fetch(url: str, timeout: float, limit: int, headers: dict[str, str],
          retries: int = 0) -> Fetched:
    """GET with a small retry budget for transient failures only."""
    attempt = 0
    while True:
        got = fetch_once(url, timeout, limit, headers)
        if got.ok or attempt >= retries or got.error not in RETRYABLE:
            return got
        attempt += 1
        time.sleep(0.5 * attempt)


# --------------------------------------------------------------------------- #
# hls parsing
# --------------------------------------------------------------------------- #
def parse_hls(text: str, base_url: str) -> dict:
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    info: dict = {
        "is_hls": any(x.upper().startswith("#EXTM3U") for x in lines[:3]),
        "variants": [], "segments": [], "keys": [], "maps": [],
        "endlist": any(x.upper().startswith("#EXT-X-ENDLIST") for x in lines),
    }
    if not info["is_hls"]:
        return info
    bandwidth = 0
    expect_variant = False
    for line in lines:
        upper = line.upper()
        if upper.startswith("#EXT-X-STREAM-INF"):
            payload = line.split(":", 1)[1] if ":" in line else ""
            try:
                bandwidth = int(parse_attributes(payload).get("BANDWIDTH", "0"))
            except ValueError:
                bandwidth = 0
            expect_variant = True
        elif upper.startswith("#EXT-X-KEY"):
            payload = line.split(":", 1)[1] if ":" in line else ""
            attrs = parse_attributes(payload)
            method = attrs.get("METHOD", "").upper()
            uri = attrs.get("URI")
            info["keys"].append(
                (method, urllib.parse.urljoin(base_url, uri) if uri else "")
            )
        elif upper.startswith("#EXT-X-MAP"):
            payload = line.split(":", 1)[1] if ":" in line else ""
            uri = parse_attributes(payload).get("URI")
            if uri:
                info["maps"].append(urllib.parse.urljoin(base_url, uri))
        elif line.startswith("#"):
            continue
        else:
            absolute = urllib.parse.urljoin(base_url, line)
            if expect_variant:
                info["variants"].append((bandwidth, absolute))
                expect_variant = False
            else:
                info["segments"].append(absolute)
    return info


# --------------------------------------------------------------------------- #
# per-channel check
# --------------------------------------------------------------------------- #
def redact(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))
    except ValueError:
        return url.split("?", 1)[0]


def endpoint_key(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, "", ""))
    except ValueError:
        return redact(url)


def scheme_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        return ""


RE_BACKUP_SUFFIX = re.compile(
    r"[\s\-_]*[（(【\[]\s*(备用|備用|backup|备线|线路\s*\d+)\s*[)）】\]]\s*$",
    re.IGNORECASE,
)
RE_BACKUP_TAIL = re.compile(r"[\s\-_]+(备用|備用|backup|备线)$", re.IGNORECASE)


def channel_key(name: str, aliases: dict | None = None) -> str:
    """把同一频道的多个源归到一起：'CCTV-3 综艺（备用）' -> 'CCTV-3 综艺'。

    只去掉结尾的『（备用）』这类标记，不动频道名本体——不同频道名绝不能合并，
    否则会把一路错流包装成正常频道。显式别名（如 CGTN 1080p 与 CGTN）在
    aliases 里精确映射，不做模糊猜测。
    """
    out = (name or "").strip()
    prev = None
    while out and out != prev:
        prev = out
        out = RE_BACKUP_TAIL.sub("", RE_BACKUP_SUFFIX.sub("", out)).strip()
    if aliases:
        out = aliases.get(out, out)
    return out or (name or "").strip()


def _strip_inline_comment(line: str) -> str:
    """去掉行尾的『  # 注释』（要求 # 前有空白，避免误伤 URL 里的 fragment）。"""
    return re.sub(r"\s+#.*$", "", line).strip()


def load_name_map(path: Path | None) -> dict[str, str]:
    """读『别名=规范名』映射。# 开头为注释，空行忽略；只做精确匹配。"""
    mapping: dict[str, str] = {}
    if not path or not path.exists():
        return mapping
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = _strip_inline_comment(raw)
        if not line or line.startswith("#") or "=" not in line:
            continue
        alias, canonical = line.split("=", 1)
        alias, canonical = alias.strip(), canonical.strip()
        if alias and canonical:
            mapping[alias] = canonical
    return mapping


@dataclass
class ExclusionRules:
    """手动排除规则：仍检测、仍写 status.csv，但不进订阅清单。

    host: 按 netloc（含端口）匹配；url: 按 scheme+host+path 匹配（忽略 query）；
    name: 按归并后的频道名匹配（用于人工暂停）。
    """

    hosts: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)

    def match(self, url: str, keys: list[str]) -> str:
        try:
            p = urllib.parse.urlsplit(url or "")
        except ValueError:
            return ""
        netloc = p.netloc.lower()
        if netloc and netloc in self.hosts:
            return f"host:{netloc}"
        base = f"{p.scheme.lower()}://{netloc}{p.path}"
        if base in self.urls:
            return f"url:{base}"
        for key in keys:
            if key and key in self.names:
                return f"name:{key}"
        return ""

    def merge(self, other: "ExclusionRules") -> "ExclusionRules":
        return ExclusionRules(
            self.hosts | other.hosts, self.urls | other.urls, self.names | other.names)


def load_exclusions(path: Path | None) -> ExclusionRules:
    """读黑名单/暂停名单。

    每行可写 `host:xxx`、`url:xxx`、`name:xxx`；也支持裸写：
    http(s):// 开头按 url，含点且无斜杠按 host，其余按 name。
    """
    rules = ExclusionRules()
    if not path or not path.exists():
        return rules
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = _strip_inline_comment(raw)
        if not line or line.startswith("#"):
            continue
        kind, value = "", line
        if ":" in line:
            prefix, rest = line.split(":", 1)
            if prefix.strip().lower() in ("host", "url", "name"):
                kind, value = prefix.strip().lower(), rest.strip()
        if not value:
            continue
        if kind == "host" or (not kind and "://" not in value and "/" not in value
                              and " " not in value and "." in value):
            rules.hosts.add(value.lower().rstrip("."))
        elif kind == "url" or value.lower().startswith(("http://", "https://")):
            try:
                p = urllib.parse.urlsplit(value)
                rules.urls.add(
                    f"{p.scheme.lower()}://{p.netloc.lower()}{p.path}")
            except ValueError:
                rules.urls.add(value)
        else:
            rules.names.add(value)
    return rules


def apply_exclusions(results: list[dict], entries: list[Entry],
                     rules: ExclusionRules, aliases: dict | None = None) -> None:
    """给命中规则的结果打 excluded 标记（原地修改）。"""
    for r in results:
        idx = r.get("_index")
        entry = entries[idx] if isinstance(idx, int) and 0 <= idx < len(entries) else None
        url = (entry.url if entry else r.get("url", "")) or ""
        raw_name = (entry.name if entry else r.get("name", "")) or ""
        key = r.get("channel_key") or channel_key(raw_name, aliases)
        reason = rules.match(url, [key, raw_name])
        if reason:
            r["excluded"] = "yes"
            r["exclude_reason"] = reason
        else:
            r["excluded"] = ""
            r["exclude_reason"] = ""


def seg_prefix(url: str) -> str:
    """分片的『同一路流』前缀：主机 + 目录。换主机或换目录往往意味着换了上游。"""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    directory = p.path.rsplit("/", 1)[0]
    return f"{p.netloc.lower()}{directory}"


def media_sequence_of(text: str) -> int | None:
    m = re.search(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", text or "", re.IGNORECASE)
    return int(m.group(1)) if m else None


def check_channel(index: int, entry: Entry, args: argparse.Namespace) -> dict:
    started = time.monotonic()
    requests_made = 0
    headers = entry.headers()

    def get(url: str, limit: int) -> Fetched:
        nonlocal requests_made
        requests_made += 1
        return fetch(url, args.timeout, limit, headers, args.retries)

    row = {k: "" for k in FIELDS}
    row.update({
        "name": entry.name, "channel_key": channel_key(entry.name, getattr(args, "aliases", None)),
        "tvg_id": (parse_attributes(entry.extinf).get("TVG-ID")
                   or parse_attributes(entry.extinf).get("TVG_ID") or "").strip(),
        "group": entry.group, "status": "FAIL",
        "scheme": scheme_of(entry.url),
        "variants_tried": 0, "segments_tested": 0, "requests": 0,
        "newest_segment_ok": False, "key_ok": "", "map_ok": "",
        "endpoint_key": endpoint_key(entry.url),
        "url_fingerprint": hashlib.sha256(entry.url.encode()).hexdigest()[:16],
        "url": redact(entry.url), "_index": index,
    })

    def finish(detail: str) -> dict:
        row["detail"] = detail
        row["requests"] = requests_made
        row["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return row

    first = get(entry.url, MAX_PLAYLIST_BYTES)
    row["http_status"] = first.status
    row["content_type"] = first.content_type
    row["redirect_host"] = urllib.parse.urlsplit(first.final_url).hostname or ""
    if not first.ok:
        return finish(first.error or "请求失败")
    if not first.body:
        return finish("EMPTY_RESPONSE")

    text = first.body.decode("utf-8-sig", errors="replace")
    info = parse_hls(text, first.final_url)

    if not info["is_hls"]:
        ctype = first.content_type.lower()
        if ctype.startswith(("video/", "audio/")) or ctype in (
            "application/octet-stream", "binary/octet-stream",
        ):
            row.update({"status": "PASS", "playlist_type": "direct_media",
                        "newest_segment_ok": True, "segments_tested": 1,
                        "segment_http": first.status,
                        "fingerprint": hashlib.sha256(first.body[:65536]).hexdigest()[:16]})
            return finish("裸媒体流（非 HLS），可下载；播放与频道身份未验证")
        row.update({"playlist_type": "non_hls", "status": "PARTIAL"})
        return finish(f"HTTP 200 但不是 HLS（Content-Type={first.content_type or '空'}）")

    row["playlist_type"] = "master" if info["variants"] else "media"

    # ---- master playlist: try variants from the highest bitrate down ----------
    media = info
    media_url = first.final_url
    media_text = text
    if info["variants"]:
        ordered = sorted(info["variants"], key=lambda x: x[0], reverse=True)
        last_error = ""
        chosen = None
        for bw, variant_url in ordered[:max(1, args.variant_tries)]:
            row["variants_tried"] = int(row["variants_tried"] or 0) + 1
            got = get(variant_url, MAX_PLAYLIST_BYTES)
            if not got.ok:
                last_error = got.error or "请求失败"
                continue
            child_text = got.body.decode("utf-8-sig", errors="replace")
            child = parse_hls(child_text, got.final_url)
            if not child["is_hls"]:
                last_error = "VARIANT_NOT_HLS"
                continue
            chosen, media, media_url = bw, child, got.final_url
            media_text = child_text
            row["redirect_host"] = (
                urllib.parse.urlsplit(got.final_url).hostname or row["redirect_host"]
            )
            break
        if chosen is None:
            row["status"] = "FAIL"
            return finish(f"所有已试档位都不可用：{last_error}")
        row["variant_bw"] = chosen
        for method, uri in media["keys"]:
            if method and method != "NONE":
                info["keys"].append((method, uri))
        for uri in media["maps"]:
            if uri not in info["maps"]:
                info["maps"].append(uri)

    segments = media["segments"]
    row["segments_in_playlist"] = len(segments)

    # ---- EXT-X-KEY: 加密流必须能取到 key，否则播放器黑屏 ---------------------
    key_problem = ""
    for method, uri in info["keys"]:
        if not method or method == "NONE":
            continue
        row["key_method"] = method
        if method not in ("AES-128",):
            key_problem = f"{method} 加密未验证（本工具只认 AES-128）"
            row["key_ok"] = False
            break
        if not uri:
            key_problem, row["key_ok"] = "EXT-X-KEY 缺少 URI", False
            break
        got = get(uri, 64)
        row["key_ok"] = bool(got.ok and len(got.body) >= 16)
        if not row["key_ok"]:
            key_problem = f"key 取不到（{got.error or 'body<16B'}）"
        break

    # ---- EXT-X-MAP: fMP4 的初始化片 ----------------------------------------
    map_problem = ""
    for uri in info["maps"]:
        got = get(uri, MAX_INIT_BYTES)
        row["map_ok"] = bool(got.ok and got.body)
        if not row["map_ok"]:
            map_problem = f"初始化片取不到（{got.error or '空响应'}）"
        break

    if not segments:
        row["status"] = "PARTIAL"
        return finish("清单可达，但没有任何媒体分片 URI")

    # ---- 采样：VOD 取头部，直播取尾部（窗口里最先过期的是头部）------------
    count = max(1, args.segments)
    sample = segments[:count] if media["endlist"] else segments[-count:]
    codes: list[str] = []
    good = 0
    fingerprint = ""
    for seg_url in sample:
        got = get(seg_url, MAX_SEGMENT_BYTES)
        codes.append(got.status)
        if got.ok and got.body:
            good += 1
            if not fingerprint:
                fingerprint = hashlib.sha256(got.body[:65536]).hexdigest()[:16]
    row["segments_tested"] = len(codes)
    row["segment_http"] = ";".join(codes)
    row["newest_segment_ok"] = bool(codes) and codes[-1].startswith("2")
    row["fingerprint"] = fingerprint
    row["seg_prefixes"] = len({seg_prefix(u) for u in sample})
    row["discontinuities"] = len(re.findall(r"#EXT-X-DISCONTINUITY\b", media_text, re.IGNORECASE))
    seq_before = media_sequence_of(media_text)
    row["media_seq"] = "" if seq_before is None else seq_before
    # 留给第二遍（--continuity-gap）用：一次性等待，只复取 PASS 的直播源
    row["_media_url"] = media_url
    row["_seq"] = seq_before
    row["_prefixes"] = {seg_prefix(u) for u in segments}
    row["_live"] = not media["endlist"]

    if good == len(codes) and codes:
        if key_problem:
            row["status"] = "PARTIAL"
            return finish(f"分片可取，但 {key_problem}")
        if map_problem:
            row["status"] = "PARTIAL"
            return finish(f"分片可取，但 {map_problem}")
        row["status"] = "PASS"
        note = "直播窗口" if not media["endlist"] else "VOD"
        return finish(
            f"清单+{good} 个{note}分片均返回 2xx；播放与频道身份未验证"
        )
    if row["newest_segment_ok"]:
        row["status"] = "PARTIAL"
        return finish(f"最新分片可取，但较早分片失败（{row['segment_http']}，可能已滚出窗口）")
    row["status"] = "FAIL"
    return finish(f"采样的分片全部失败（{row['segment_http']}）")


# --------------------------------------------------------------------------- #
# reporting
# --------------------------------------------------------------------------- #
def run_continuity_pass(results: list[dict], entries: list[Entry],
                        args: argparse.Namespace) -> None:
    """等 gap 秒后，对 PASS 的直播源再取一次清单，看这路流有没有换掉。

    只在最后统一等一次、并发复取，而不是每个源各睡 gap 秒——后者会让总时长
    变成「批次数 × gap」（131 条源实测 1 分钟变 9 分钟），前者只多一个 gap。
    """
    candidates = [r for r in results
                  if r.get("status") == "PASS" and r.get("_live")
                  and r.get("_media_url") and r.get("_seq") is not None
                  and r.get("_prefixes")]
    if not candidates:
        return

    print(f"等待 {args.continuity_gap:.0f}s 后复取 {len(candidates)} 条直播清单…")

    def probe(row: dict) -> None:
        idx = row.get("_index")
        headers = entries[idx].headers() if isinstance(idx, int) else {}
        got = fetch(row["_media_url"], args.timeout, MAX_PLAYLIST_BYTES, headers, args.retries)
        row["requests"] = int(row.get("requests") or 0) + 1
        if not (got.ok and got.body):
            return
        text = got.body.decode("utf-8-sig", errors="replace")
        seq_after = media_sequence_of(text)
        before = row.get("_seq")
        if before is not None and seq_after is not None:
            row["seq_delta"] = seq_after - before
        again = parse_hls(text, got.final_url)
        if not again["segments"]:
            return
        backwards = (before is not None and seq_after is not None and seq_after < before)
        if {seg_prefix(u) for u in again["segments"]} != row["_prefixes"] or backwards:
            row["stream_switch"] = "yes"

    time.sleep(args.continuity_gap)
    workers = max(1, min(args.workers, 16))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(probe, candidates))


def read_retest_filter(csv_path: Path, statuses: set[str]) -> set[str]:
    if not csv_path.exists():
        raise SystemExit(f"--retest-from 指定的报告不存在：{csv_path}")
    keep: set[str] = set()
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("status") or "").upper() in statuses:
                fp = row.get("url_fingerprint") or ""
                if fp:
                    keep.add(fp)
    return keep


def base_channel(name: str) -> str:
    """'辽宁卫视（备用）' -> '辽宁卫视'，用来分辨『同频道主备』和『不同频道同一路流』。"""
    return re.sub(r"\s*[（(]\s*备用\s*[)）]\s*$", "", (name or "").strip())


def channel_identity(name: str) -> str:
    """只用来判断『是不是同一个频道』：比 channel_key 再宽松一点（忽略空格/大小写）。

    只影响串流判断，不参与输出名字——判重不能把两个不同频道当成一个。
    """
    return re.sub(r"\s+", "", channel_key(name)).lower()


def identity_of(row: dict) -> str:
    """频道的身份：优先用 tvg-id（同一频道的中英文名会共用它），没有才用名字。"""
    tid = (row.get("tvg_id") or "").strip().lower()
    return f"tvg:{tid}" if tid else f"name:{channel_identity(row.get('name') or '')}"


def host_of_endpoint(row: dict) -> str:
    for key in ("endpoint_key", "url", "_url"):
        value = row.get(key) or ""
        if not value:
            continue
        try:
            host = urllib.parse.urlsplit(value).hostname
        except ValueError:
            continue
        if host:
            return host.lower()
    return ""


def annotate_fingerprints(results: list[dict]) -> tuple[dict[str, list[str]], set[str]]:
    """给每条 PASS 结果打『这一路流被多少频道共用』的标记。

    返回 (共用组 {指纹: 频道名列表}, 疑似串流的指纹集合)。
    疑似串流 = 同一段内容被『不同频道』取到——正常的主频道+备用频道不算，
    同一个频道的中英文名（tvg-id 相同）也不算。
    """
    groups: dict[str, list[dict]] = {}
    for r in results:
        r.setdefault("fp_shared_count", "")
        r.setdefault("fp_suspect", "")
        r.setdefault("_fp_seq_spread", None)
        r.setdefault("_fp_same_host_conflict", False)
        fp = r.get("fingerprint") or ""
        if r.get("status") == "PASS" and fp:
            groups.setdefault(fp, []).append(r)

    collisions = {fp: sorted({r.get("name") or "" for r in rows})
                  for fp, rows in groups.items() if len(rows) > 1}
    suspect: set[str] = set()
    for fp, rows in groups.items():
        if len({identity_of(r) for r in rows}) > 1:
            suspect.add(fp)

    for fp, rows in groups.items():
        names = {r.get("name") or "" for r in rows}
        seq_values = []
        for r in rows:
            try:
                seq_values.append(int(r.get("media_seq")))
            except (TypeError, ValueError):
                pass
        spread = (max(seq_values) - min(seq_values)) if len(seq_values) > 1 else None
        for r in rows:
            me_id, me_host = identity_of(r), host_of_endpoint(r)
            same_host_conflict = any(
                other is not r
                and identity_of(other) != me_id
                and me_host
                and host_of_endpoint(other) == me_host
                for other in rows
            )
            r["fp_shared_count"] = len(names) if len(names) > 1 else ""
            r["fp_suspect"] = "yes" if fp in suspect else ""
            r["_fp_seq_spread"] = spread
            r["_fp_same_host_conflict"] = same_host_conflict
    return collisions, suspect


def suspect_reasons(row: dict) -> tuple[list[str], bool, bool]:
    """返回本轮可复核的串台/跳台线索，以及两个硬证据标记。"""
    reasons: list[str] = []
    cross_channel = False
    channel_switch = False
    if row.get("fp_suspect") == "yes" and row.get("_fp_same_host_conflict"):
        spread = row.get("_fp_seq_spread")
        if isinstance(spread, int) and 0 <= spread <= FANOUT_SEQ_SPREAD:
            cross_channel = True
            reasons.append(
                f"同一主机把同一路流喂给多个频道名（首片相同、序号差 {spread}）")
    if row.get("stream_switch") == "yes":
        try:
            delta_val = int(row.get("seq_delta")) if row.get("seq_delta") not in (None, "") else None
        except (TypeError, ValueError):
            delta_val = None
        # 只有序号倒退才算「换了一路上游」：分片目录按小时轮换、序号正常往前走的
        # 情况会误伤好源，那种只留 stream_switch=yes 当线索，不降级。
        if delta_val is not None and delta_val < 0:
            channel_switch = True
            reasons.append(f"间隔采样发现上游切换（序号倒退 {delta_val}），播放中会跳台")
    return reasons, cross_channel, channel_switch


def load_suspect_state(path: Path | None) -> dict:
    """读取跨天 SUSPECT 累计状态；文件损坏时从空状态开始，不阻断检测。"""
    if not path or not path.exists():
        return {"version": SUSPECT_STATE_VERSION, "sources": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": SUSPECT_STATE_VERSION, "sources": {}}
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        return {"version": SUSPECT_STATE_VERSION, "sources": {}}
    data["version"] = SUSPECT_STATE_VERSION
    return data


def save_suspect_state(path: Path | None, state: dict) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def update_suspect_state(results: list[dict], state: dict, today: str) -> dict:
    """按 URL 指纹累计连续命中轮次；本轮未命中的旧记录清零。

    只有 PASS 且命中硬证据的源才进入累计。FAIL/PARTIAL 不代表串台消失，
    因此不在这里清除历史；只有重新 PASS 且无嫌疑时才重置。
    """
    sources = state.setdefault("sources", {})
    for r in results:
        fp = r.get("url_fingerprint") or ""
        if not fp or r.get("status") != "PASS":
            continue
        reasons, cross, switch = suspect_reasons(r)
        if not reasons:
            sources.pop(fp, None)
            continue
        old = sources.get(fp) if isinstance(sources.get(fp), dict) else {}
        # 同一天重跑只覆盖当天记录，不重复累计；跨天再次命中才 +1。
        if old.get("last_seen") == today:
            count = int(old.get("count") or 1)
        else:
            count = int(old.get("count") or 0) + 1
        first_seen = old.get("first_seen") or today
        sources[fp] = {
            "count": count,
            "first_seen": first_seen,
            "last_seen": today,
            "channel_key": r.get("channel_key") or r.get("name") or "",
            "name": r.get("name") or "",
            "cross_channel": bool(old.get("cross_channel")) or cross,
            "channel_switch": bool(old.get("channel_switch")) or switch,
            "reasons": reasons,
        }
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    return state


def mark_unreliable(results: list[dict], keep: set[str] | None = None,
                    state: dict | None = None) -> int:
    """PASS 只证明『当前网络取得到』，不证明『这就是这个频道』。

    单次命中先标 SUSPECT；同一 URL 指纹连续达到阈值后才降级为 UNRELIABLE。
    这样可以避免把源站短暂扇出、采样窗口错位或目录轮换误判成永久错台。

    UNRELIABLE 不进 live.checked.m3u / live.channels.m3u / live.lines.txt，
    也不计入 PASS 数，避免把「能下载」错当成「能看」。

    keep 是人工确认保留的频道（live/keep.txt）：命中判据仍记账到 unreliable_reason，
    但不降级、照常发布——留给「源站会轮换上游，但人工实测画面台标都对」的误判场景。
    注意只覆盖 UNRELIABLE，连不上的 FAIL 依然不发布。
    """
    keep = keep or set()
    state = state or {"sources": {}}
    sources = state.setdefault("sources", {})
    marked = 0
    for r in results:
        r.setdefault("unreliable_reason", "")
        r.setdefault("suspect_state", "")
        r.setdefault("suspect_count", "")
        r.setdefault("suspect_first_seen", "")
        r.setdefault("suspect_last_seen", "")
        r.setdefault("cross_channel", "")
        r.setdefault("channel_switch", "")
        r.setdefault("kept_manual", "")
        if r.get("status") != "PASS":
            continue
        reasons, cross, switch = suspect_reasons(r)
        if not reasons:
            continue
        fp = r.get("url_fingerprint") or ""
        # 计数由 update_suspect_state() 写入。直接调用 mark_unreliable()
        # 且没有历史状态时，只按首次命中处理。
        entry = sources.get(fp) if isinstance(sources.get(fp), dict) else {}
        count = int(entry.get("count") or 0)
        if count == 0:
            count = 1
        r["suspect_state"] = "UNRELIABLE" if count >= SUSPECT_REQUIRED_RUNS else "SUSPECT"
        r["suspect_count"] = str(count)
        r["suspect_first_seen"] = entry.get("first_seen") or ""
        r["suspect_last_seen"] = entry.get("last_seen") or ""
        r["cross_channel"] = "yes" if cross else ""
        r["channel_switch"] = "yes" if switch else ""
        reason = "；".join(reasons)
        key = (r.get("channel_key") or r.get("name") or "").strip()
        if key in keep:
            # 人工白名单：判据留着，但不剔除，照常发布。
            r["kept_manual"] = "yes"
            r["unreliable_reason"] = f"人工保留（{reason}）"
            continue
        if count < SUSPECT_REQUIRED_RUNS:
            r["unreliable_reason"] = (
                f"疑似串台/跳台，连续第 {count} 轮命中，暂不发布为 PASS；"
                f"达到 {SUSPECT_REQUIRED_RUNS} 轮后隔离：{reason}"
            )
            r["status"] = "SUSPECT"
            continue
        r["status"] = "UNRELIABLE"
        r["unreliable_reason"] = reason
        marked += 1
    return marked


def rank_source(row: dict) -> tuple:
    """同频道多个源时选主用源：https 优先，其次响应更快。"""
    return (0 if (row.get("scheme") or "") == "https" else 1,
            int(row.get("elapsed_ms") or 0))


def merge_channels(results: list[dict], entries: list[Entry]) -> tuple[list[str], list[str], int]:
    """把『同一频道的主用源 + 备用源』并成一条频道，返回 (m3u 行, TVBox txt 行, 频道数)。

    m3u 每个频道只留最好的一条源，谁都能播；txt 用 `频道名,url1#url2` 让 TVBox
    系客户端能在一个频道里切线路。判定完全不变，只是输出形态不同。
    """
    order: list[str] = []
    buckets: dict[str, list[dict]] = {}
    for r in results:
        ck = (r.get("channel_key") or r.get("name") or "").strip()
        if ck not in buckets:
            buckets[ck] = []
            order.append(ck)
        buckets[ck].append(r)

    blocks: list[tuple[int, int, list[str]]] = []   # (分组序号, 原顺序, m3u 行)
    per_group: dict[str, list[str]] = {}
    channel_count = 0

    for ck in order:
        passing = [r for r in buckets[ck]
                   if r.get("status") == "PASS" and r.get("excluded") != "yes"]
        if not passing:
            continue
        passing.sort(key=rank_source)
        best = passing[0]
        idx = best.get("_index")
        if not isinstance(idx, int) or not (0 <= idx < len(entries)):
            continue
        channel_count += 1

        entry = entries[idx]
        attrs, _ = split_extinf(entry.extinf)
        group = canonical_group(entry.group)
        blocks.append((group_sort_key(group), channel_count,
                       [f"#EXTINF:{set_group_title(attrs, group)},{ck}",
                        *entry.opts, entry.url]))

        urls = [entries[r["_index"]].url for r in passing
                if isinstance(r.get("_index"), int) and 0 <= r["_index"] < len(entries)]
        per_group.setdefault(group, []).append(f"{ck},{'#'.join(urls)}")

    # 分组按 GROUP_ORDER 排，组内保持清单里的原有先后（稳定排序）。
    m3u: list[str] = [line for _, _, block in sorted(blocks, key=lambda b: (b[0], b[1]))
                      for line in block]

    txt: list[str] = []
    for group in sorted(per_group, key=group_sort_key):
        txt.append(f"{group},#genre#")
        txt.extend(per_group[group])
    return m3u, txt, channel_count


def write_reports(results: list[dict], entries: list[Entry], outdir: Path,
                  args: argparse.Namespace) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    collisions, suspect = annotate_fingerprints(results)
    state = getattr(args, "suspect_state", None) or {"sources": {}}
    today = getattr(args, "today", time.strftime("%Y-%m-%d"))
    update_suspect_state(results, state, today)
    unreliable = mark_unreliable(results, getattr(args, "keep_keys", None), state)
    save_suspect_state(getattr(args, "suspect_state_path", None), state)
    with (outdir / "status.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)

    counts = {s: sum(1 for r in results if r["status"] == s)
              for s in ("PASS", "SUSPECT", "UNRELIABLE", "PARTIAL", "FAIL")}
    excluded = [r for r in results if r.get("excluded") == "yes"]

    m3u_lines, txt_lines, channel_count = merge_channels(results, entries)
    (outdir / "live.channels.m3u").write_text(
        "#EXTM3U\n" + "\n".join(m3u_lines) + "\n", encoding="utf-8", newline="\n")
    (outdir / "live.lines.txt").write_text(
        "\n".join(txt_lines) + "\n", encoding="utf-8", newline="\n")

    groups: dict[str, dict[str, int]] = {}
    for r in results:
        bucket = groups.setdefault(
            r["group"] or "(未分组)",
            {"PASS": 0, "SUSPECT": 0, "UNRELIABLE": 0, "PARTIAL": 0, "FAIL": 0})
        bucket[r["status"]] += 1

    lines = [
        f"输入清单：{args.playlist}",
        f"总条目：{len(results)}",
        f"PASS（起播链路完整）：{counts['PASS']}",
        f"SUSPECT（单次命中串台/跳台线索，待连续复现）：{counts['SUSPECT']}",
        f"UNRELIABLE（连续复现或人工确认，不进订阅清单）：{counts['UNRELIABLE']}",
        f"PARTIAL（清单可达但有一步没验证成功）：{counts['PARTIAL']}",
        f"FAIL（清单本身取不到）：{counts['FAIL']}",
        f"手动排除（仍检测、不进订阅）：{len(excluded)}",
        f"频道数（按名归并『（备用）』及显式别名后）：{channel_count}",
        "",
    ]
    schemes: dict[str, dict[str, int]] = {}
    for r in results:
        bucket = schemes.setdefault(
            r["scheme"] or "(未知)",
            {"PASS": 0, "SUSPECT": 0, "UNRELIABLE": 0, "PARTIAL": 0, "FAIL": 0})
        bucket[r["status"]] += 1
    lines.append("按协议：")
    for scheme in sorted(schemes):
        c = schemes[scheme]
        lines.append(f"  {scheme}: PASS={c['PASS']} UNRELIABLE={c['UNRELIABLE']} "
                     f"PARTIAL={c['PARTIAL']} FAIL={c['FAIL']}")
    if schemes.get("http"):
        lines.append("  注意：http 为明文传输，部分播放器/浏览器会拦；http 与 https 混排时后者更稳。")
    lines += ["", "按分组："]
    for name in sorted(groups):
        c = groups[name]
        lines.append(f"  {name}: PASS={c['PASS']} UNRELIABLE={c['UNRELIABLE']} "
                     f"PARTIAL={c['PARTIAL']} FAIL={c['FAIL']}")
    lines += [
        "",
        f"不同频道共用同一首片指纹的组合数：{len(collisions)}"
        + (f"（其中 {len(suspect)} 组是不同频道名命中同一段内容，见 fp_suspect 列）"
           if suspect else ""),
    ]
    for fp, names in collisions.items():
        tag = "  ⚠ 不同频道名却吐同一段内容" if fp in suspect else "  （同频道主+备用，属正常）"
        lines.append(f"  {fp} : {' | '.join(names)}{tag}")
    if unreliable:
        lines += ["", f"被判 UNRELIABLE 的源（{unreliable} 条，不进订阅清单）："]
        for r in results:
            if r["status"] == "UNRELIABLE":
                lines.append(f"  {r['name']} : {r.get('unreliable_reason', '')}  [{r.get('url', '')}]")
    if excluded:
        lines += ["", f"手动排除（{len(excluded)} 条，仍检测但不进订阅）："]
        for r in excluded:
            lines.append(f"  {r['name']} : {r.get('exclude_reason', '')}  [{r.get('url', '')}]")
    lines += [
        "",
        "解读提示：",
        "* PASS 只证明『当前网络能取到清单与分片』，不代表画质、稳定性、地区可用性或频道身份。",
        "* SUSPECT 是单次命中串台/跳台线索；同一 URL 指纹连续两轮复现后才隔离为 UNRELIABLE。",
        "* UNRELIABLE 是『取得到但不能信』：不同频道扇出同一路流，或采样期间上游换掉。",
        "  这类源不会写进 live.checked.m3u / live.channels.m3u / live.lines.txt。",
        "* 手动排除（黑名单/暂停）仍会检测并留在 status.csv，只是不进订阅；恢复后删对应规则即可。",
        "* GitHub runner 不在中国大陆，也不在你的家庭网络；FAIL 可能是地区限制、防盗链、",
        "  临时故障或 token 过期，不要仅凭 FAIL 删除频道。",
        "* 加密流的 key、fMP4 的初始化片都已单独验证（key_ok / map_ok 列）。",
        "* fp_shared_count>1 表示首片内容与别的频道完全相同；fp_suspect=yes 表示是",
        "  不同频道名命中同一段内容，可能是占位画面或同一路上游。",
        "* 报告里的 url 已去掉 query，签名 token 不会出现在 artifact 里。",
    ]
    (outdir / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    checked = outdir / "live.checked.m3u"
    with checked.open("w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for entry, result in zip(entries, results):
            if result["status"] not in ("PASS",) or result.get("excluded") == "yes":
                continue
            f.write(entry.extinf + "\n")
            for opt in entry.opts:
                f.write(opt + "\n")
            f.write(entry.url + "\n")

    if args.history:
        args.history.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "playlist": str(args.playlist),
            "total": len(results), **counts,
        }
        with args.history.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    print("\n".join(lines[:8]))
    print(f"\n报告目录：{outdir}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CatTV 直播源检测器（唯一实现）")
    ap.add_argument("playlist", type=Path, help="输入 m3u/m3u8 清单")
    ap.add_argument("--outdir", type=Path, default=Path("reports"))
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--segments", type=int, default=2, help="每源采样分片数")
    ap.add_argument("--variant-tries", type=int, default=3, help="主清单最多试几个档位")
    ap.add_argument("--retries", type=int, default=1, help="瞬时失败的额外重试次数")
    ap.add_argument("--continuity-gap", type=float, default=0.0,
                    help="隔 N 秒再取一次清单，发现『播几分钟后换台』（0=关闭，会增加耗时）")
    ap.add_argument("--limit", type=int, default=0, help="只检测前 N 条（冒烟测试）")
    ap.add_argument("--retest-from", type=Path, default=None,
                    help="只复检该 status.csv 里指定状态的条目")
    ap.add_argument("--retest-status", default="PARTIAL,FAIL")
    ap.add_argument("--history", type=Path, default=None,
                    help="把本次汇总追加到 jsonl 历史")
    ap.add_argument("--aliases", type=Path, default=None,
                    help="频道别名映射（默认读清单同目录 aliases.txt）")
    ap.add_argument("--blocklist", type=Path, default=None,
                    help="死源黑名单（默认读 blocklist.txt）")
    ap.add_argument("--paused", type=Path, default=None,
                    help="人工暂停发布名单（默认读 paused.txt）")
    ap.add_argument("--keep", type=Path, default=None,
                    help="人工确认保留名单：判成 UNRELIABLE 也照常发布（默认读 keep.txt）")
    ap.add_argument("--suspect-state", type=Path, default=None,
                    help="跨轮 SUSPECT 累计状态（默认输出目录 suspect-state.json）")
    ap.add_argument("--today", default=None, help="本次检测日期，默认取本地日期")
    args = ap.parse_args(argv)

    def sidecar(arg: Path | None, filename: str) -> Path | None:
        if arg:
            return arg
        cand = args.playlist.parent / filename
        return cand if cand.exists() else None

    args.aliases = load_name_map(sidecar(args.aliases, "aliases.txt"))
    blocklist = load_exclusions(sidecar(args.blocklist, "blocklist.txt"))
    paused = load_exclusions(sidecar(args.paused, "paused.txt"))
    args.exclusions = blocklist.merge(paused)
    # 人工确认保留：名单里写的是频道名，比对时用归并后的 channel_key。
    keep_rules = load_exclusions(sidecar(args.keep, "keep.txt"))
    args.keep_keys = {channel_key(n, args.aliases) for n in keep_rules.names}
    args.today = args.today or time.strftime("%Y-%m-%d")
    if args.suspect_state:
        args.suspect_state_path = args.suspect_state
    else:
        # 默认放输出目录；GitHub Actions 会显式指定 history/suspect-state.json。
        args.suspect_state_path = args.outdir / "suspect-state.json"
    args.suspect_state = load_suspect_state(args.suspect_state_path)

    entries = parse_playlist(args.playlist)
    if not entries:
        raise SystemExit("未识别到 #EXTINF + HTTP(S) 地址。")

    if args.retest_from:
        wanted = {s.strip().upper() for s in args.retest_status.split(",") if s.strip()}
        keep = read_retest_filter(args.retest_from, wanted)
        selected = [e for e in entries
                    if hashlib.sha256(e.url.encode()).hexdigest()[:16] in keep]
        if not selected:
            print(f"没有需要复检的条目（状态 {sorted(wanted)}）。")
            return 0
        print(f"复检 {len(selected)}/{len(entries)} 条（状态 {sorted(wanted)}）。")
        entries = selected
    if args.limit:
        entries = entries[:args.limit]

    workers = max(1, min(args.workers, 16))
    results: list[dict | None] = [None] * len(entries)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(check_channel, i, e, args): i for i, e in enumerate(entries)}
        for future in as_completed(futures):
            i = futures[future]
            try:
                results[i] = future.result()
            except Exception as exc:  # noqa: BLE001 - one bad entry must not kill the run
                e = entries[i]
                results[i] = {k: "" for k in FIELDS}
                results[i].update({
                    "name": e.name, "group": e.group, "status": "FAIL",
                    "detail": f"UNHANDLED:{type(exc).__name__}", "url": redact(e.url),
                    "endpoint_key": endpoint_key(e.url), "_index": i,
                })
            r = results[i]
            print(f"[{i + 1}/{len(entries)}] {r['status']:<7} {r['name'][:26]:<28} "
                  f"{r.get('redirect_host') or r.get('endpoint_key', '')[:24]:<26} {r['detail'][:52]}")

    final = [r for r in results if r is not None]
    if args.continuity_gap > 0:
        run_continuity_pass(final, entries, args)
    apply_exclusions(final, entries, args.exclusions, args.aliases)
    write_reports(final, entries, args.outdir, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
