#!/usr/bin/env python3
"""对比两份 status.csv：旧版工具 vs 新版 checker。

用途：改造完检测逻辑后，只抽检几条源，确认"判定没变差"，再决定要不要全量跑。

    python scripts/checker.py live/live.m3u --limit 5 --outdir reports-smoke
    # 从旧 artifact 里拿到 status.csv，命名 old-status.csv
    python scripts/compare_reports.py old-status.csv reports-smoke/status.csv

输出三组：
    改善  = 旧版非 PASS，新版 PASS（多半是旧版误杀）
    退化  = 旧版 PASS，新版非 PASS（必须逐条看 detail，多半是真坏了或旧版误判）
    一致  = 两边同状态
匹配优先用 url_fingerprint（含 query 的完整 URL 哈希），其次 endpoint_key，最后脱敏 url。
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path


def load(path: Path) -> dict[str, dict]:
    if not path.exists():
        raise SystemExit(f"报告不存在：{path}")
    rows: dict[str, dict] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            for key in ("url_fingerprint", "endpoint_key", "url"):
                value = (row.get(key) or "").strip()
                if value:
                    rows.setdefault(value, row)
                    break
    return rows


def lookup(index: dict[str, dict], row: dict) -> dict | None:
    for key in ("url_fingerprint", "endpoint_key", "url"):
        value = (row.get(key) or "").strip()
        if value and value in index:
            return index[value]
    return None


def status_of(row: dict) -> str:
    return (row.get("status") or "UNKNOWN").strip().upper()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="对比新旧两份 status.csv")
    ap.add_argument("old", type=Path)
    ap.add_argument("new", type=Path)
    args = ap.parse_args(argv)

    old = load(args.old)
    new = load(args.new)
    improved, regressed, same, only_new = [], [], [], []
    matched_old: set[int] = set()

    for new_row in new.values():
        old_row = lookup(old, new_row)
        if old_row is None:
            only_new.append(new_row)
            continue
        matched_old.add(id(old_row))
        so, sn = status_of(old_row), status_of(new_row)
        bucket = (improved if so != "PASS" and sn == "PASS"
                  else regressed if so == "PASS" and sn != "PASS"
                  else same)
        bucket.append((old_row, new_row))

    only_old = [row for row in old.values() if id(row) not in matched_old]

    def fmt(pair) -> str:
        o, n = pair
        return (f"  {n.get('name', '')[:24]:<26} {status_of(o):<8} -> {status_of(n):<8} "
                f"{(n.get('detail') or '')[:44]}")

    print(f"对比：{args.old} -> {args.new}")
    print(f"旧报告 {len(old)} 条，新报告 {len(new)} 条")
    print(f"改善（旧非PASS -> 新PASS）：{len(improved)}")
    for pair in improved:
        print(fmt(pair))
    print(f"退化（旧PASS -> 新非PASS）：{len(regressed)}")
    for pair in regressed:
        print(fmt(pair))
    print(f"一致：{len(same)}")
    if only_new:
        print(f"只在新报告里出现：{len(only_new)}")
    if only_old:
        print(f"只在旧报告里出现：{len(only_old)}")
    if regressed:
        print("\n退化条目请逐条看 detail：可能是源真坏了，也可能是旧版误判（例如把 HTML 提示页当 PASS）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
