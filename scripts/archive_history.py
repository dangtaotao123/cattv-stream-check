"""把一次检测结果压成一行，按天追加到 history/YYYY-MM.jsonl。

    python scripts/archive_history.py reports/status.csv --history-dir history

只存聚合 + 失败名单，一行不到 200 字节：一个月千把字节，一年也就十几 KB，
所以历史既不会把仓库撑大，也不会拖慢 workflow。
同一天重跑会覆盖当天那一行，不会堆出重复记录。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
from collections import Counter
from pathlib import Path


def base_channel(name: str) -> str:
    """'辽宁卫视（备用）' -> '辽宁卫视'：区分『同频道主备』与『不同频道同一路流』。"""
    return re.sub(r"\s*[（(]\s*备用\s*[)）]\s*$", "", (name or "").strip())


def build_record(csv_path: Path, day: str) -> dict:
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    status = Counter((r.get("status") or "").strip().upper() for r in rows)
    failed = [r["name"] for r in rows if (r.get("status") or "").upper() == "FAIL"]
    partial = [r["name"] for r in rows if (r.get("status") or "").upper() == "PARTIAL"]
    unreliable = [r["name"] for r in rows
                  if (r.get("status") or "").upper() == "UNRELIABLE"]
    suspect_names = [r["name"] for r in rows
                     if (r.get("status") or "").upper() == "SUSPECT"]
    cross_channel = [r["name"] for r in rows
                     if (r.get("cross_channel") or "").lower() == "yes"]
    channel_switch = [r["name"] for r in rows
                      if (r.get("channel_switch") or "").lower() == "yes"]
    kept_manual = [r["name"] for r in rows
                   if (r.get("kept_manual") or "").lower() == "yes"]

    fps: dict[str, set[str]] = {}
    for r in rows:
        fp = r.get("fingerprint") or ""
        if (r.get("status") or "").upper() == "PASS" and fp:
            fps.setdefault(fp, set()).add(r.get("name") or "")
    shared = {fp: names for fp, names in fps.items() if len(names) > 1}
    suspect_fps = [fp for fp, names in shared.items()
                   if len({base_channel(n) for n in names}) > 1]

    return {
        "date": day,
        "total": len(rows),
        "pass": status.get("PASS", 0),
        "suspect": status.get("SUSPECT", 0),
        "unreliable": status.get("UNRELIABLE", 0),
        "partial": status.get("PARTIAL", 0),
        "fail": status.get("FAIL", 0),
        "failed": failed,
        "partial_names": partial,
        "suspect_names": suspect_names,
        "unreliable_names": unreliable,
        "cross_channel_names": cross_channel,
        "channel_switch_names": channel_switch,
        "kept_manual_names": kept_manual,
        "shared_fp_groups": len(shared),
        "suspect_fp_groups": len(suspect_fps),
    }


def append_record(record: dict, history_dir: Path) -> Path:
    history_dir.mkdir(parents=True, exist_ok=True)
    path = history_dir / f"{record['date'][:7]}.jsonl"

    kept: list[str] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                old = json.loads(line)
            except json.JSONDecodeError:
                continue
            if old.get("date") != record["date"]:  # 当天旧记录作废，不重复记账
                kept.append(json.dumps(old, ensure_ascii=False))
    kept.append(json.dumps(record, ensure_ascii=False))
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把 status.csv 汇总成按天一行的时间线")
    ap.add_argument("status_csv", type=Path)
    ap.add_argument("--history-dir", type=Path, default=Path("history"))
    ap.add_argument("--date", default=None, help="记录日期，默认取 runner 当天（UTC）")
    args = ap.parse_args(argv)

    if not args.status_csv.exists():
        raise SystemExit(f"找不到报告：{args.status_csv}")
    day = args.date or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    record = build_record(args.status_csv, day)
    path = append_record(record, args.history_dir)
    print(f"{path} <- {record['date']} PASS={record['pass']} "
          f"SUSPECT={record['suspect']} UNRELIABLE={record['unreliable']} "
          f"PARTIAL={record['partial']} FAIL={record['fail']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
