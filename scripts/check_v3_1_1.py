#!/usr/bin/env python3
# CatTV V3.1.1 HLS checker
# Standard library only. Does not modify V2/V3/V3.1 files.
from __future__ import annotations
import argparse, concurrent.futures, csv, hashlib, os, re, time
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
FIELDS = [
    "name","group","host","status","http_status","playlist_type","playlist_ok",
    "variant_ok","segment_ok","segments_tested","segment_http","content_type",
    "redirect_host","has_key","has_map","elapsed_ms","endpoint_key",
    "url_fingerprint","sample_sha256","detail","url"
]

def redact_url(url):
    try:
        p=urlsplit(url)
        return urlunsplit((p.scheme,p.netloc,p.path,"",""))
    except Exception:
        return url.split("?",1)[0].split("#",1)[0]

def host_of(url):
    try: return urlsplit(url).hostname or ""
    except Exception: return ""

def endpoint_key(url):
    """Scheme + authority + path; query intentionally excluded."""
    try:
        p=urlsplit(url)
        return urlunsplit((p.scheme.lower(),p.netloc.lower(),p.path,"",""))
    except Exception: return redact_url(url)

def parse_m3u(text):
    entries=[]
    name=group=""
    for raw in text.splitlines():
        line=raw.strip()
        if not line: continue
        if line.startswith("#EXTINF"):
            name=line.split(",",1)[-1].strip() if "," in line else "Unknown"
            m=re.search(r'group-title="([^"]*)"',line)
            group=m.group(1) if m else ""
        elif not line.startswith("#") and line.startswith(("http://","https://")):
            entries.append((name or "Unknown",group,line))
            name=group=""
    return entries

def parse_attributes(line):
    return {m.group(1):m.group(2).strip('"') for m in
            re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)',line)}

def fetch(url,timeout,limit=2_000_000):
    req=Request(url,headers={"User-Agent":UA,"Accept":"*/*","Connection":"close"})
    started=time.monotonic()
    try:
        with urlopen(req,timeout=timeout) as resp:
            body=resp.read(limit)
            return {"ok":200<=resp.status<300,"status":str(resp.status),"body":body,
                    "content_type":resp.headers.get("Content-Type",""),
                    "final_url":resp.geturl(),"elapsed_ms":int((time.monotonic()-started)*1000),"error":""}
    except HTTPError as e:
        return {"ok":False,"status":str(e.code),"body":b"",
                "content_type":e.headers.get("Content-Type","") if e.headers else "",
                "final_url":e.geturl(),"elapsed_ms":int((time.monotonic()-started)*1000),"error":f"HTTPError {e.code}"}
    except (URLError,TimeoutError,OSError) as e:
        reason=getattr(e,"reason",e)
        return {"ok":False,"status":"ERR","body":b"","content_type":"",
                "final_url":url,"elapsed_ms":int((time.monotonic()-started)*1000),
                "error":f"{type(reason).__name__}: {reason}"[:240]}

def inspect_channel(index,entry,timeout,segment_count):
    name,group,source_url=entry
    started=time.monotonic()
    r={k:"" for k in FIELDS}
    r.update({"name":name,"group":group,"host":host_of(source_url),"status":"FAIL",
        "http_status":"","playlist_type":"unknown","playlist_ok":False,"variant_ok":False,
        "segment_ok":False,"segments_tested":0,"segment_http":"","content_type":"",
        "redirect_host":"","has_key":False,"has_map":False,"elapsed_ms":0,
        "endpoint_key":endpoint_key(source_url),
        "url_fingerprint":hashlib.sha256(source_url.encode()).hexdigest()[:16],
        "sample_sha256":"","detail":"","url":redact_url(source_url),
        "_index":index,"_source_url":source_url})
    first=fetch(source_url,timeout)
    r["http_status"]=first["status"]; r["content_type"]=first["content_type"]
    r["redirect_host"]=host_of(first["final_url"])
    if not first["ok"] or not first["body"]:
        r["detail"]=first["error"] or "Playlist/direct URL returned no body"
        r["elapsed_ms"]=int((time.monotonic()-started)*1000); return r
    body=first["body"].decode("utf-8",errors="replace")
    if not body.lstrip().startswith("#EXTM3U"):
        r.update({"playlist_type":"direct","playlist_ok":True,"variant_ok":True,
                  "segment_ok":True,"segments_tested":1,"segment_http":first["status"],
                  "status":"PASS","sample_sha256":hashlib.sha256(first["body"][:65536]).hexdigest(),
                  "detail":"Direct endpoint returned non-empty 2xx content; playback/channel identity not confirmed"})
        r["elapsed_ms"]=int((time.monotonic()-started)*1000); return r
    r["playlist_ok"]=True
    lines=[x.strip() for x in body.splitlines() if x.strip()]
    r["has_key"]=any(x.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in x for x in lines)
    r["has_map"]=any(x.startswith("#EXT-X-MAP:") for x in lines)
    variants=[]
    for i,line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs=parse_attributes(line.split(":",1)[1]); j=i+1
            while j<len(lines) and lines[j].startswith("#"): j+=1
            if j<len(lines):
                try: bw=int(attrs.get("BANDWIDTH","0"))
                except ValueError: bw=0
                variants.append((bw,urljoin(first["final_url"],lines[j])))
    media_url=first["final_url"]
    if variants:
        media_url=max(variants,key=lambda x:x[0])[1]
        child=fetch(media_url,timeout)
        child_text=child["body"].decode("utf-8","replace")
        r["variant_ok"]=child["ok"] and child_text.lstrip().startswith("#EXTM3U")
        if not r["variant_ok"]:
            r["playlist_type"]="master"
            r["detail"]="Master playlist reachable, but selected variant playlist failed"
            r["elapsed_ms"]=int((time.monotonic()-started)*1000); return r
        r["playlist_type"]="master"
        r["redirect_host"]=host_of(child["final_url"])
        media_url=child["final_url"]
        media_lines=[x.strip() for x in child_text.splitlines() if x.strip()]
        r["has_key"]=r["has_key"] or any(x.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in x for x in media_lines)
        r["has_map"]=r["has_map"] or any(x.startswith("#EXT-X-MAP:") for x in media_lines)
    else:
        r["playlist_type"]="media"; r["variant_ok"]=True; media_lines=lines
    segments=[urljoin(media_url,x) for x in media_lines if x and not x.startswith("#")]
    if not segments:
        r["detail"]="Media playlist has no segment URI"
        r["elapsed_ms"]=int((time.monotonic()-started)*1000); return r
    codes=[]; good=0; first_hash=""
    for seg_url in segments[:max(1,segment_count)]:
        seg=fetch(seg_url,timeout,limit=512_000)
        codes.append(seg["status"])
        if seg["ok"] and seg["body"]:
            good+=1
            if not first_hash: first_hash=hashlib.sha256(seg["body"][:65536]).hexdigest()
    r["segments_tested"]=len(codes); r["segment_http"]=";".join(codes)
    r["segment_ok"]=good==len(codes) and bool(codes); r["sample_sha256"]=first_hash
    if len(codes)>=2 and good==len(codes):
        r["status"]="PASS"; r["detail"]=f"Playlist and {good} media segments returned non-empty 2xx responses; playback/channel identity not confirmed"
    elif good:
        r["status"]="PARTIAL"; r["detail"]=f"Only {good}/{len(codes)} sampled media segments returned non-empty 2xx responses"
    else:
        r["status"]="FAIL"; r["detail"]="No sampled media segment returned non-empty 2xx response"
    r["elapsed_ms"]=int((time.monotonic()-started)*1000)
    return r

def main():
    ap=argparse.ArgumentParser(description="CatTV V3.1.1 HLS checker")
    ap.add_argument("playlist"); ap.add_argument("--timeout",type=float,default=8)
    ap.add_argument("--workers",type=int,default=8); ap.add_argument("--segments",type=int,default=2)
    ap.add_argument("--outdir",default="v3.1.1-results")
    args=ap.parse_args()
    with open(args.playlist,"r",encoding="utf-8-sig",errors="replace") as f: entries=parse_m3u(f.read())
    os.makedirs(args.outdir,exist_ok=True); results=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1,args.workers)) as pool:
        futures=[pool.submit(inspect_channel,i,e,args.timeout,args.segments) for i,e in enumerate(entries)]
        for fut in concurrent.futures.as_completed(futures):
            try: results.append(fut.result())
            except Exception as e:
                results.append({"_index":10**9,"_source_url":"","status":"FAIL","detail":f"Unhandled: {type(e).__name__}: {e}"})
    results.sort(key=lambda x:x.get("_index",10**9))
    counts={s:sum(1 for x in results if x.get("status")==s) for s in ("PASS","PARTIAL","FAIL")}
    csv_path=os.path.join(args.outdir,"status.v3.1.1.csv")
    with open(csv_path,"w",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=FIELDS); w.writeheader()
        for x in results: w.writerow({k:x.get(k,"") for k in FIELDS})
    # Detect identical sampled segment bytes across differently named channels.
    hashes={}
    for x in results:
        h=x.get("sample_sha256","")
        if h and x.get("status")=="PASS": hashes.setdefault(h,set()).add(x.get("name",""))
    collisions=[(h,names) for h,names in hashes.items() if len(names)>1]
    with open(os.path.join(args.outdir,"summary.v3.1.1.txt"),"w",encoding="utf-8") as f:
        f.write(f"Total: {len(results)}\n")
        for s,n in counts.items(): f.write(f"{s}: {n}\n")
        f.write(f"Cross-channel identical first-segment fingerprints: {len(collisions)}\n")
        for h,names in collisions:
            f.write(f"  {h[:16]} : {' | '.join(sorted(names))}\n")
        f.write("Important: identical fingerprints are a warning for manual review, not proof of wrong mapping. Different fingerprints do not prove channel identity.\n")
        f.write("PASS only confirms playlist + sampled HTTP segments; it does not prove CatTV playback, sustained stability, resolution, or channel identity.\n")
        f.write("endpoint_key omits query; url_fingerprint hashes the full URL including query without exposing tokens. Distinct query parameters remain distinct tests.\n")
    # Keep only the exact source entries that passed; do not pass all same-name peers.
    passed_indices={x.get("_index") for x in results if x.get("status")=="PASS"}
    out=os.path.join(args.outdir,"live.v3.1.1.checked.m3u")
    with open(out,"w",encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for idx,(name,group,url) in enumerate(entries):
            if idx in passed_indices:
                n=name.replace("\r"," ").replace("\n"," ")
                g=group.replace('"',"'")
                f.write(f'#EXTINF:-1 group-title="{g}",{n}\n{url}\n')
    print(f"Checked {len(results)} entries: PASS={counts['PASS']} PARTIAL={counts['PARTIAL']} FAIL={counts['FAIL']}")
    print(f"Reports: {args.outdir}/")
if __name__=="__main__": main()
