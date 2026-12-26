#!/usr/bin/env python3
"""Check IPTV playlist endpoints from a GitHub Actions runner.

Reads live/live.v3.test.m3u and writes V3-only outputs:
  reports/v3/status.csv
  reports/v3/summary.txt
  live/live.v3.checked.m3u  (only endpoints that passed the basic probe)

This is a network reachability/HLS-structure check, NOT proof of stable playback
or authorization. Results reflect the GitHub runner's network location.
"""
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
INPUT = Path(os.environ.get("PLAYLIST", ROOT / "live/live.v3.test.m3u"))
REPORT_DIR = ROOT / "reports/v3"
OUTPUT = ROOT / "live/live.v3.checked.m3u"
TIMEOUT = float(os.environ.get("TIMEOUT", "8"))
WORKERS = int(os.environ.get("WORKERS", "8"))
MAX_BYTES = 256 * 1024
UA = "Mozilla/5.0 (compatible; CatTVStreamChecker/1.0)"


@dataclass
class Entry:
    extinf: str
    url: str
    name: str
    group: str = ""


def parse_playlist(path: Path) -> list[Entry]:
    if not path.exists():
        raise SystemExit(f"找不到输入文件：{path}. 请先将 V3 测试播放列表上传为 live/live.v3.test.m3u")
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    entries: list[Entry] = []
    current = None
    for raw in lines:
        line = raw.strip()
        if line.startswith("#EXTINF"):
            current = line
        elif line and not line.startswith("#") and re.match(r"^https?://", line, re.I):
            if current:
                name = current.rsplit(",", 1)[-1].strip() if "," in current else "未命名频道"
                m = re.search(r'group-title="([^"]*)"', current)
                entries.append(Entry(current, line, name, m.group(1) if m else ""))
                current = None
    return entries


def fetch(url: str, max_bytes: int = MAX_BYTES) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Connection": "close"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        status = getattr(response, "status", 200)
        ctype = response.headers.get("Content-Type", "")
        data = response.read(max_bytes)
        return status, ctype, data


def probe(entry: Entry) -> dict:
    parsed = urllib.parse.urlsplit(entry.url)
    host = parsed.hostname or ""
    started = time.monotonic()
    result = {
        "name": entry.name, "group": entry.group, "host": host,
        "status": "FAIL", "detail": "", "http_status": "",
        "playlist_ok": False, "segment_ok": False,
        "elapsed_ms": 0, "url": entry.url,
    }
    try:
        code, ctype, data = fetch(entry.url)
        result["http_status"] = code
        text = data.decode("utf-8", errors="replace")
        looks_hls = "#EXTM3U" in text[:8192] or ".m3u8" in parsed.path.lower()
        if looks_hls and "#EXTM3U" in text[:8192]:
            result["playlist_ok"] = True
            # Try one media segment or one nested playlist. A playlist URL that
            # contains only comments/headers is not counted as playable.
            candidates = []
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("http://") or line.startswith("https://"):
                    candidates.append(line)
                elif not line.startswith("data:"):
                    candidates.append(urllib.parse.urljoin(entry.url, line))
                if len(candidates) >= 2:
                    break
            if candidates:
                try:
                    _, _, chunk = fetch(candidates[0], max_bytes=64 * 1024)
                    result["segment_ok"] = bool(chunk)
                except Exception as exc:
                    result["detail"] = "playlist_ok; segment " + type(exc).__name__
            if result["segment_ok"]:
                result["status"] = "PASS"
                result["detail"] = "HLS playlist and first media item reachable"
            else:
                result["status"] = "PARTIAL"
                if not result["detail"]:
                    result["detail"] = "HLS playlist reachable; no media item verified"
        elif data:
            # Non-HLS direct streams: a successful response with data is only
            # a weak transport-level signal; do not call it a verified stream.
            result["status"] = "PARTIAL"
            result["detail"] = "HTTP response with data; not recognized as HLS"
        else:
            result["detail"] = "empty response"
    except urllib.error.HTTPError as exc:
        result["http_status"] = exc.code
        result["detail"] = f"HTTP {exc.code}"
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        result["detail"] = type(reason).__name__
    except Exception as exc:
        result["detail"] = type(exc).__name__
    result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return result


def main() -> None:
    entries = parse_playlist(INPUT)
    if not entries:
        raise SystemExit("播放列表中没有识别到 #EXTINF + HTTP(S) 地址条目。")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    results = [None] * len(entries)
    with ThreadPoolExecutor(max_workers=max(1, min(WORKERS, 16))) as pool:
        futures = {pool.submit(probe, e): i for i, e in enumerate(entries)}
        for future in as_completed(futures):
            i = futures[future]
            results[i] = future.result()
            r = results[i]
            # Do not print full URLs or query strings into public Actions logs.
            print(f"[{i+1}/{len(entries)}] {r['status']:<7} {r['name']} | {r['host']} | {r['detail']}")

    with (REPORT_DIR / "status.csv").open("w", newline="", encoding="utf-8-sig") as f:
        fields = ["name", "group", "host", "status", "http_status", "playlist_ok",
                  "segment_ok", "elapsed_ms", "detail", "url"]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(results)

    # Candidate contains only PASS entries. The original source is never overwritten.
    with OUTPUT.open("w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for entry, result in zip(entries, results):
            if result["status"] == "PASS":
                f.write(entry.extinf + "\n" + entry.url + "\n")

    counts = {key: sum(1 for r in results if r["status"] == key)
              for key in ("PASS", "PARTIAL", "FAIL")}
    summary = (
        f"Total entries: {len(entries)}\n"
        f"PASS (HLS playlist + first media item): {counts['PASS']}\n"
        f"PARTIAL (endpoint responds, not fully verified): {counts['PARTIAL']}\n"
        f"FAIL (runner could not verify): {counts['FAIL']}\n\n"
        "Important: Results reflect the GitHub Actions runner's network location.\n"
        "They do not prove playback from mainland China, your home network, or your VPS.\n"
        "FAIL does not automatically mean the channel is dead; geo-blocking, rate limits,\n"
        "temporary errors, referer requirements, and token expiry may affect results.\n"
        "V2 files and reports were not modified. Review reports/v3/status.csv before using the V3 candidate.\n"
    )
    (REPORT_DIR / "summary.txt").write_text(summary, encoding="utf-8")
    print("\n" + summary)


if __name__ == "__main__":
    main()
