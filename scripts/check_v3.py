#!/usr/bin/env python3
"""CatTV V3 HLS diagnostic checker. V3-only; never edits V2 inputs/outputs."""
from __future__ import annotations
import csv, os, re, socket, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUT = Path(os.environ.get("PLAYLIST", ROOT / "live/live.v3.test.m3u"))
REPORT_DIR = ROOT / "reports/v3"
OUTPUT = ROOT / "live/live.v3.checked.m3u"
TIMEOUT = float(os.environ.get("TIMEOUT", "10"))
WORKERS = int(os.environ.get("WORKERS", "6"))
MAX_BYTES = 512 * 1024
UA = os.environ.get("USER_AGENT", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36")

@dataclass
class Entry:
    extinf: str
    url: str
    name: str
    group: str = ""

def parse_playlist(path: Path) -> list[Entry]:
    if not path.exists():
        raise SystemExit(f"找不到输入文件：{path}")
    entries, current = [], None
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF"):
            current = line
        elif line and not line.startswith("#") and re.match(r"^https?://", line, re.I) and current:
            name = current.rsplit(",", 1)[-1].strip() if "," in current else "未命名频道"
            m = re.search(r'group-title="([^"]*)"', current)
            entries.append(Entry(current, line, name, m.group(1) if m else ""))
            current = None
    return entries

def safe_url(url: str) -> str:
    """Remove query and fragment so signed tokens are never written to reports."""
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "[redacted]" if p.query else "", ""))

def fetch(url: str, max_bytes: int = MAX_BYTES) -> dict:
    headers = {"User-Agent": UA, "Accept": "*/*", "Connection": "close"}
    req = urllib.request.Request(url, headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read(max_bytes)
            return {"ok": 200 <= r.status < 300, "code": r.status, "ctype": r.headers.get("Content-Type", ""),
                    "data": data, "final_url": r.geturl(), "ms": round((time.monotonic()-started)*1000), "error": ""}
    except urllib.error.HTTPError as e:
        return {"ok": False, "code": e.code, "ctype": e.headers.get("Content-Type", ""), "data": b"",
                "final_url": e.geturl(), "ms": round((time.monotonic()-started)*1000), "error": f"HTTPError {e.code}"}
    except Exception as e:
        reason = getattr(e, "reason", e)
        return {"ok": False, "code": "", "ctype": "", "data": b"", "final_url": url,
                "ms": round((time.monotonic()-started)*1000), "error": type(reason).__name__}

def parse_hls(data: bytes, base_url: str) -> dict:
    txt = data.decode("utf-8", errors="replace")
    lines = [x.strip() for x in txt.splitlines() if x.strip()]
    if not any(x == "#EXTM3U" for x in lines[:5]):
        return {"kind": "not_hls", "variant": "", "segments": [], "has_key": False, "has_map": False}
    variants, segments = [], []
    expect_variant = False
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            expect_variant = True
        elif line.startswith("#"):
            continue
        else:
            absolute = urllib.parse.urljoin(base_url, line)
            if expect_variant:
                variants.append(absolute); expect_variant = False
            else:
                segments.append(absolute)
    return {"kind": "master" if variants else "media", "variant": variants[0] if variants else "",
            "segments": segments[:2], "has_key": any(x.startswith("#EXT-X-KEY:") for x in lines),
            "has_map": any(x.startswith("#EXT-X-MAP:") for x in lines)}

def probe(e: Entry) -> dict:
    start = time.monotonic()
    out = {"name":e.name,"group":e.group,"host":urllib.parse.urlsplit(e.url).hostname or "",
           "status":"FAIL","http_status":"","playlist_type":"","playlist_ok":False,
           "variant_ok":False,"segment_ok":False,"segments_tested":0,"segment_http":"",
           "content_type":"","redirect_host":"","has_key":False,"has_map":False,
           "elapsed_ms":0,"detail":"","url":safe_url(e.url)}
    first = fetch(e.url)
    out["http_status"] = first["code"]
    out["content_type"] = first["ctype"]
    out["redirect_host"] = urllib.parse.urlsplit(first["final_url"]).hostname or ""
    if not first["ok"]:
        out["detail"] = first["error"] or "playlist request failed"
    else:
        p = parse_hls(first["data"], first["final_url"])
        out["playlist_type"] = p["kind"]
        if p["kind"] == "not_hls":
            out["detail"] = "HTTP response is not an HLS playlist"
            out["status"] = "PARTIAL"
        else:
            out["playlist_ok"] = True
            out["has_key"], out["has_map"] = p["has_key"], p["has_map"]
            media = p
            if p["kind"] == "master":
                v = fetch(p["variant"])
                out["variant_ok"] = v["ok"]
                if not v["ok"]:
                    out["detail"] = "master_ok; variant " + (v["error"] or "request failed")
                    media = None
                else:
                    media = parse_hls(v["data"], v["final_url"])
                    if media["kind"] == "not_hls":
                        out["detail"] = "master_ok; variant response is not HLS"
                        media = None
            else:
                out["variant_ok"] = True
            if media and media["kind"] == "media" and media["segments"]:
                checks = [fetch(u, 64*1024) for u in media["segments"]]
                out["segments_tested"] = len(checks)
                out["segment_ok"] = any(x["ok"] and bool(x["data"]) for x in checks)
                out["segment_http"] = ";".join(str(x["code"] or x["error"]) for x in checks)
                if out["segment_ok"]:
                    out["status"] = "PASS"
                    out["detail"] = "playlist/variant and at least one media segment reachable"
                else:
                    out["status"] = "PARTIAL"
                    out["detail"] = "playlist reachable; media segment request failed"
            else:
                out["status"] = "PARTIAL"
                if not out["detail"]: out["detail"] = "playlist reachable; no media segment URI found"
    out["elapsed_ms"] = round((time.monotonic()-start)*1000)
    return out

def main():
    entries = parse_playlist(INPUT)
    if not entries: raise SystemExit("没有识别到 #EXTINF + HTTP(S) 地址条目")
    REPORT_DIR.mkdir(parents=True, exist_ok=True); OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    results = [None] * len(entries)
    with ThreadPoolExecutor(max_workers=max(1,min(WORKERS,12))) as pool:
        futures = {pool.submit(probe,e):i for i,e in enumerate(entries)}
        for f in as_completed(futures):
            i=futures[f]
            try: results[i]=f.result()
            except Exception as exc:
                e=entries[i]; results[i]={"name":e.name,"group":e.group,"host":urllib.parse.urlsplit(e.url).hostname or "","status":"FAIL","detail":type(exc).__name__,"url":safe_url(e.url)}
            r=results[i]
            print(f"[{i+1}/{len(entries)}] {r['status']:<7} {r['name']} | {r['host']} | {r.get('playlist_type','')} | {r.get('detail','')}")
    fields=["name","group","host","status","http_status","playlist_type","playlist_ok","variant_ok","segment_ok","segments_tested","segment_http","content_type","redirect_host","has_key","has_map","elapsed_ms","detail","url"]
    with (REPORT_DIR/"status.csv").open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=fields,extrasaction="ignore"); w.writeheader(); w.writerows(results)
    with OUTPUT.open("w",encoding="utf-8",newline="\n") as f:
        f.write("#EXTM3U\n")
        for e,r in zip(entries,results):
            if r.get("status")=="PASS": f.write(e.extinf+"\n"+e.url+"\n")
    counts={k:sum(1 for r in results if r.get("status")==k) for k in ("PASS","PARTIAL","FAIL")}
    summary=(f"Total entries: {len(entries)}\nPASS: {counts['PASS']}\nPARTIAL: {counts['PARTIAL']}\nFAIL: {counts['FAIL']}\n\n"
             "HLS check follows master playlists to a media playlist and requests up to two media segments.\n"
             "PASS means at least one sampled segment was reachable from the GitHub Actions runner; it does not prove CatTV playback, continuity, quality, or mainland-China access.\n"
             "CSV URLs have query strings redacted to avoid publishing signed tokens. Original V2 files are not modified.\n")
    (REPORT_DIR/"summary.txt").write_text(summary,encoding="utf-8")
    print("\n"+summary)
if __name__=="__main__": main()
