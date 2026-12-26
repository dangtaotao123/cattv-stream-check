#!/usr/bin/env python3
"""CatTV HLS checker v2: follow master playlists and verify a media segment."""
from __future__ import annotations

import csv
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUT = Path(os.environ.get("PLAYLIST", ROOT / "live/live.m3u"))
REPORT_DIR = ROOT / "reports"
OUTPUT = ROOT / "live/live.checked.m3u"
TIMEOUT = float(os.environ.get("TIMEOUT", "10"))
WORKERS = int(os.environ.get("WORKERS", "6"))
MAX_PLAYLIST_BYTES = 512 * 1024
MAX_MEDIA_BYTES = 64 * 1024
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"


@dataclass
class Entry:
    extinf: str
    url: str
    name: str
    group: str = ""


def parse_playlist(path: Path) -> list[Entry]:
    if not path.exists():
        raise SystemExit(f"找不到输入文件：{path}（需要 live/live.m3u）")
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    entries, current = [], None
    for raw in lines:
        line = raw.strip()
        if line.startswith("#EXTINF"):
            current = line
        elif line and not line.startswith("#") and re.match(r"^https?://", line, re.I):
            if current:
                name = current.rsplit(",", 1)[-1].strip() if "," in current else "未命名频道"
                match = re.search(r'group-title="([^"]*)"', current)
                entries.append(Entry(current, line, name, match.group(1) if match else ""))
                current = None
    return entries


def request_bytes(url: str, limit: int) -> tuple[int, str, bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "*/*",
            "Connection": "close",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
            return (
                getattr(response, "status", 200),
                response.headers.get("Content-Type", ""),
                response.read(limit),
                response.geturl(),
            )
    except urllib.error.HTTPError as exc:
        # Preserve the actual HTTP code (403/404/410/429 etc.) for diagnosis.
        raise HttpStatusError(exc.code, exc.reason) from exc


class HttpStatusError(Exception):
    def __init__(self, code: int, reason: object):
        self.code = code
        self.reason = str(reason)
        super().__init__(f"HTTP {code} {self.reason}")


def clean_error(exc: Exception) -> str:
    if isinstance(exc, HttpStatusError):
        return f"HTTP_{exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.timeout):
            return "TIMEOUT"
        return type(reason).__name__.upper()
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "TIMEOUT"
    if isinstance(exc, ConnectionResetError):
        return "CONNECTION_RESET"
    if isinstance(exc, ConnectionRefusedError):
        return "CONNECTION_REFUSED"
    return type(exc).__name__.upper()


def classify_url(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.lower()
    if path.endswith(".m3u8") or ".m3u8/" in path:
        return "playlist"
    return "unknown"


def child_urls(text: str, base_url: str) -> tuple[list[str], list[str]]:
    """Return variant-playlist URLs and media-segment URLs."""
    variants, segments = [], []
    lines = text.splitlines()
    next_is_variant = False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            next_is_variant = True
        elif line.startswith("#"):
            # URI= in I-frame/media tags may point to another playlist.
            if line.startswith("#EXT-X-I-FRAME-STREAM-INF") or line.startswith("#EXT-X-MEDIA"):
                m = re.search(r'URI="([^"]+)"', line)
                if m:
                    variants.append(urllib.parse.urljoin(base_url, m.group(1)))
            continue
        else:
            resolved = urllib.parse.urljoin(base_url, line)
            if next_is_variant:
                variants.append(resolved)
                next_is_variant = False
            else:
                segments.append(resolved)
    return variants, segments


def verify_hls(url: str, depth: int = 0) -> tuple[bool, str, int | str, int]:
    """Return (segment_verified, detail, last_http_status, bytes_read)."""
    if depth > 2:
        return False, "NESTED_PLAYLIST_DEPTH_LIMIT", "", 0

    code, ctype, body, final_url = request_bytes(url, MAX_PLAYLIST_BYTES)
    text = body.decode("utf-8-sig", errors="replace")
    if "#EXTM3U" not in text[:8192]:
        return False, "HTTP_RESPONSE_NOT_HLS", code, len(body)

    variants, segments = child_urls(text, final_url)

    # A master playlist has variant playlists; test up to two alternatives.
    for child in variants[:2]:
        try:
            ok, detail, child_code, nbytes = verify_hls(child, depth + 1)
            if ok:
                return True, "HLS_VARIANT_AND_SEGMENT_OK", child_code or code, nbytes
        except Exception as exc:
            last = clean_error(exc)
            # Try the next variant before giving up.
            continue

    # A media playlist contains segment URLs. Test up to two in case the first
    # segment has rolled off or is temporarily unavailable.
    errors = []
    for segment in segments[:2]:
        try:
            seg_code, _, seg_body, _ = request_bytes(segment, MAX_MEDIA_BYTES)
            if seg_body:
                return True, "HLS_SEGMENT_OK", seg_code, len(seg_body)
            errors.append("EMPTY_SEGMENT")
        except Exception as exc:
            errors.append(clean_error(exc))

    if variants:
        detail = "VARIANT_UNVERIFIED"
        if errors:
            detail += ":" + ",".join(errors[:2])
        return False, detail, code, len(body)
    if segments:
        detail = "SEGMENT_UNVERIFIED:" + (",".join(errors[:2]) if errors else "UNKNOWN")
        return False, detail, code, len(body)
    return False, "HLS_PLAYLIST_HAS_NO_MEDIA_URI", code, len(body)


def probe(entry: Entry) -> dict:
    parsed = urllib.parse.urlsplit(entry.url)
    host = parsed.hostname or ""
    start = time.monotonic()
    row = {
        "name": entry.name,
        "group": entry.group,
        "host": host,
        "status": "FAIL",
        "http_status": "",
        "playlist_ok": False,
        "segment_ok": False,
        "elapsed_ms": 0,
        "detail": "",
        "url": entry.url,
    }
    try:
        # Most supplied sources are HLS. Verify HLS structure and follow children.
        code, ctype, body, final_url = request_bytes(entry.url, MAX_PLAYLIST_BYTES)
        row["http_status"] = code
        text = body.decode("utf-8-sig", errors="replace")
        if "#EXTM3U" in text[:8192]:
            row["playlist_ok"] = True
            variants, segments = child_urls(text, final_url)
            # verify_hls re-fetches the playlist so that it can follow redirects
            # and report nested playlist/segment status consistently.
            try:
                ok, detail, verified_code, _ = verify_hls(entry.url)
                row["segment_ok"] = ok
                row["status"] = "PASS" if ok else "PARTIAL"
                row["detail"] = detail
                if verified_code:
                    row["http_status"] = verified_code
            except Exception as exc:
                row["status"] = "PARTIAL"
                row["detail"] = "PLAYLIST_OK_CHILD_" + clean_error(exc)
        elif body:
            row["status"] = "PARTIAL"
            row["detail"] = "HTTP_RESPONSE_NOT_HLS"
        else:
            row["detail"] = "EMPTY_RESPONSE"
    except Exception as exc:
        row["detail"] = clean_error(exc)
        if isinstance(exc, HttpStatusError):
            row["http_status"] = exc.code
    row["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    return row


def main() -> None:
    entries = parse_playlist(INPUT)
    if not entries:
        raise SystemExit("未识别到 #EXTINF + HTTP(S) 地址。")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    results = [None] * len(entries)
    with ThreadPoolExecutor(max_workers=max(1, min(WORKERS, 12))) as pool:
        futures = {pool.submit(probe, entry): i for i, entry in enumerate(entries)}
        for future in as_completed(futures):
            i = futures[future]
            results[i] = future.result()
            r = results[i]
            print(f"[{i+1}/{len(entries)}] {r['status']:<7} {r['name']} | {r['host']} | {r['detail']}")

    fields = ["name", "group", "host", "status", "http_status", "playlist_ok",
              "segment_ok", "elapsed_ms", "detail", "url"]
    with (REPORT_DIR / "status.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(results)

    # Candidate includes PASS only; original input is never modified.
    with OUTPUT.open("w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for entry, result in zip(entries, results):
            if result["status"] == "PASS":
                f.write(entry.extinf + "\n" + entry.url + "\n")

    counts = {s: sum(r["status"] == s for r in results) for s in ("PASS", "PARTIAL", "FAIL")}
    summary = (
        f"Total entries: {len(entries)}\n"
        f"PASS (HLS segment fetched): {counts['PASS']}\n"
        f"PARTIAL (playlist responds, segment not verified): {counts['PARTIAL']}\n"
        f"FAIL (playlist endpoint not verified): {counts['FAIL']}\n\n"
        "This checks reachability from the GitHub Actions runner, not playback quality or stability.\n"
        "A failed child segment can be caused by region restrictions, hotlink protection,\n"
        "expired tokens, temporary errors, or an unsupported playlist format.\n"
        "Inspect status.csv detail/http_status before removing any channel.\n"
        "The original live/live.m3u is not modified.\n"
    )
    (REPORT_DIR / "summary.txt").write_text(summary, encoding="utf-8")
    print("\n" + summary)


if __name__ == "__main__":
    main()
