#!/usr/bin/env python3
# CatTV V3.1 HLS checker
# Standard-library only; does not modify V2/V3 files.
from __future__ import annotations

import argparse
import csv
import concurrent.futures
import os
import re
import time
from dataclasses import dataclass, asdict
from typing import Optional
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
FIELDS = [
    "name", "group", "host", "status", "http_status", "playlist_type",
    "playlist_ok", "variant_ok", "segment_ok", "segments_tested",
    "segment_http", "content_type", "redirect_host", "has_key", "has_map",
    "elapsed_ms", "detail", "url"
]

def redact_url(url: str) -> str:
    """Remove query and fragment so signed tokens are not written to CSV."""
    try:
        p = urlsplit(url)
        return urlunsplit((p.scheme, p.netloc, p.path, "", ""))
    except Exception:
        return url.split("?", 1)[0].split("#", 1)[0]

def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except Exception:
        return ""

def fetch(url: str, timeout: float, limit: int = 2_000_000):
    req = Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Connection": "close"})
    started = time.monotonic()
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read(limit)
            return {
                "ok": 200 <= resp.status < 300,
                "status": str(resp.status),
                "body": body,
                "content_type": resp.headers.get("Content-Type", ""),
                "final_url": resp.geturl(),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "error": ""
            }
    except HTTPError as e:
        return {"ok": False, "status": str(e.code), "body": b"",
                "content_type": e.headers.get("Content-Type", "") if e.headers else "",
                "final_url": e.geturl(), "elapsed_ms": int((time.monotonic()-started)*1000),
                "error": f"HTTPError {e.code}"}
    except (URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        return {"ok": False, "status": "ERR", "body": b"", "content_type": "",
                "final_url": url, "elapsed_ms": int((time.monotonic()-started)*1000),
                "error": f"{type(reason).__name__}: {reason}"[:240]}

def parse_m3u(text: str):
    entries = []
    name, group = "", ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            name = line.split(",", 1)[-1].strip() if "," in line else "Unknown"
            m = re.search(r'group-title="([^"]*)"', line)
            group = m.group(1) if m else ""
        elif not line.startswith("#") and line.startswith(("http://", "https://")):
            entries.append((name or "Unknown", group, line))
            name, group = "", ""
    return entries

def parse_attributes(line: str):
    # Handles quoted and unquoted HLS attribute values.
    out = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line):
        out[m.group(1)] = m.group(2).strip('"')
    return out

def inspect_channel(entry, timeout: float, segment_count: int):
    name, group, source_url = entry
    started = time.monotonic()
    result = {k: "" for k in FIELDS}
    result.update({"name": name, "group": group, "host": host_of(source_url),
                   "status": "FAIL", "http_status": "", "playlist_type": "unknown",
                   "playlist_ok": False, "variant_ok": False, "segment_ok": False,
                   "segments_tested": 0, "segment_http": "", "content_type": "",
                   "redirect_host": "", "has_key": False, "has_map": False,
                   "detail": "", "url": redact_url(source_url)})
    first = fetch(source_url, timeout)
    result["http_status"] = first["status"]
    result["content_type"] = first["content_type"]
    result["redirect_host"] = host_of(first["final_url"])
    if not first["ok"] or not first["body"]:
        result["detail"] = first["error"] or "Playlist/direct URL returned no body"
        result["elapsed_ms"] = int((time.monotonic()-started)*1000)
        return result

    body_text = first["body"].decode("utf-8", errors="replace")
    if not body_text.lstrip().startswith("#EXTM3U"):
        result["playlist_type"] = "direct"
        result["playlist_ok"] = True
        result["variant_ok"] = True
        result["segment_ok"] = True
        result["segments_tested"] = 1
        result["segment_http"] = first["status"]
        result["status"] = "PASS"
        result["detail"] = "Direct media endpoint returned a non-empty 2xx response; playback not confirmed"
        result["elapsed_ms"] = int((time.monotonic()-started)*1000)
        return result

    result["playlist_ok"] = True
    lines = [x.strip() for x in body_text.splitlines() if x.strip()]
    result["has_key"] = any(x.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in x for x in lines)
    result["has_map"] = any(x.startswith("#EXT-X-MAP:") for x in lines)

    # Master playlist: choose the highest-bandwidth variant, then inspect its media playlist.
    variants = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            if j < len(lines):
                try:
                    bw = int(attrs.get("BANDWIDTH", "0"))
                except ValueError:
                    bw = 0
                variants.append((bw, urljoin(first["final_url"], lines[j])))
    media_url = first["final_url"]
    if variants:
        media_url = sorted(variants, key=lambda x: x[0], reverse=True)[0][1]
        child = fetch(media_url, timeout)
        result["variant_ok"] = child["ok"] and child["body"].decode("utf-8", "replace").lstrip().startswith("#EXTM3U")
        if not result["variant_ok"]:
            result["detail"] = "Master playlist reachable, but selected variant playlist failed"
            result["elapsed_ms"] = int((time.monotonic()-started)*1000)
            return result
        result["playlist_type"] = "master"
        result["redirect_host"] = host_of(child["final_url"])
        media_url = child["final_url"]
        media_text = child["body"].decode("utf-8", errors="replace")
        media_lines = [x.strip() for x in media_text.splitlines() if x.strip()]
        result["has_key"] = result["has_key"] or any(x.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in x for x in media_lines)
        result["has_map"] = result["has_map"] or any(x.startswith("#EXT-X-MAP:") for x in media_lines)
    else:
        result["playlist_type"] = "media"
        result["variant_ok"] = True
        media_lines = lines

    # Only URI lines in the media playlist are media segments; tags are excluded.
    segments = [urljoin(media_url, x) for x in media_lines if x and not x.startswith("#")]
    if not segments:
        result["detail"] = "Media playlist has no segment URI"
        result["elapsed_ms"] = int((time.monotonic()-started)*1000)
        return result

    codes, good = [], 0
    for seg_url in segments[:max(1, segment_count)]:
        seg = fetch(seg_url, timeout, limit=512_000)
        codes.append(seg["status"])
        if seg["ok"] and len(seg["body"]) > 0:
            good += 1
    result["segments_tested"] = len(codes)
    result["segment_http"] = ";".join(codes)
    result["segment_ok"] = good == len(codes) and len(codes) >= 1
    if len(codes) >= 2 and good == len(codes):
        result["status"] = "PASS"
        result["detail"] = f"Playlist and {good} media segments returned non-empty 2xx responses; playback not confirmed"
    elif good:
        result["status"] = "PARTIAL"
        result["detail"] = f"Only {good}/{len(codes)} tested media segments returned non-empty 2xx responses"
    else:
        result["status"] = "FAIL"
        result["detail"] = "No tested media segment returned a non-empty 2xx response"
    result["elapsed_ms"] = int((time.monotonic()-started)*1000)
    return result

def main():
    ap = argparse.ArgumentParser(description="CatTV V3.1 HLS playlist checker")
    ap.add_argument("playlist", help="Input M3U/M3U8 file")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--segments", type=int, default=2)
    ap.add_argument("--outdir", default="v3.1-results")
    args = ap.parse_args()

    with open(args.playlist, "r", encoding="utf-8-sig", errors="replace") as f:
        entries = parse_m3u(f.read())
    os.makedirs(args.outdir, exist_ok=True)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(inspect_channel, e, args.timeout, args.segments) for e in entries]
        for fut in concurrent.futures.as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as e:
                results.append({k: "" for k in FIELDS} | {"status": "FAIL", "detail": f"Unhandled: {type(e).__name__}: {e}"})

    # Preserve source order for readable reports.
    order = {(n, g, u): i for i, (n, g, u) in enumerate(entries)}
    results.sort(key=lambda r: order.get((r["name"], r["group"], next((u for n,g,u in entries if n == r["name"] and g == r["group"]), "")), 10**9))
    csv_path = os.path.join(args.outdir, "status.v3.1.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(results)

    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("PASS", "PARTIAL", "FAIL")}
    with open(os.path.join(args.outdir, "summary.v3.1.txt"), "w", encoding="utf-8") as f:
        f.write(f"Total: {len(results)}\n")
        for s, n in counts.items():
            f.write(f"{s}: {n}\n")
        f.write("Note: PASS means playlist and sampled HTTP segments responded; it does not prove CatTV playback, sustained stability, or resolution.\n")

    # Strict output playlist: only PASS entries. Source URLs remain intact here;
    # CSV/report URLs are query-redacted to avoid exposing signed tokens.
    passed = {(r["name"], r["group"]) for r in results if r["status"] == "PASS"}
    out_m3u = os.path.join(args.outdir, "live.v3.1.checked.m3u")
    with open(out_m3u, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for name, group, url in entries:
            if (name, group) in passed:
                safe_name = name.replace("\r", " ").replace("\n", " ")
                safe_group = group.replace('"', "'")
                f.write(f'#EXTINF:-1 group-title="{safe_group}",{safe_name}\n{url}\n')
    print(f"Checked {len(results)} channels: PASS={counts['PASS']} PARTIAL={counts['PARTIAL']} FAIL={counts['FAIL']}")
    print(f"Reports: {args.outdir}/")

if __name__ == "__main__":
    main()
