"""Behaviour tests for scripts/checker.py.

    python -m unittest discover -s tests -v

Each case replays a failure mode that the old v2/v3/v3.1/v3.1.1 scripts got
wrong, so a regression shows up here instead of in a GitHub Actions artifact.
"""
from __future__ import annotations

import csv
import json
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture_server import FixtureServer  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
CHECKER = REPO / "scripts" / "checker.py"

# name -> path on the fixture server
CASES = [
    ("主清单_低档已失效", "/master.m3u8"),
    ("主清单_高档已失效", "/master-top-dead.m3u8"),
    ("直播滑窗_首片已过期", "/slider-solo.m3u8"),
    ("AES加密_key可取", "/enc.m3u8"),
    ("AES加密_key缺失", "/enc-missing-key.m3u8"),
    ("fMP4_正常", "/cmaf.m3u8"),
    ("fMP4_初始化片缺失", "/cmaf-missing-init.m3u8"),
    ("所有档位都不可用", "/master-dead.m3u8"),
    ("返回HTML非HLS", "/page.html"),
    ("空响应", "/empty.m3u8"),
    ("裸TS流", "/direct.ts?token=SECRET-TOKEN"),
    ("清单404", "/missing.m3u8"),
    ("同名频道", "/slider.m3u8"),
    ("同名频道", "/missing.m3u8"),
    ("需要Referer的分片", "/guarded.m3u8"),
    # 两个不同频道名挂在同一路流上：链路全通，但内容不可信
    ("串流频道A", "/dup.m3u8"),
    ("串流频道B", "/dup.m3u8"),
]


def build_playlist(base: str, path: Path) -> None:
    """每条用例一个独立 tvg-id：tvg-id 相同会被当成同一个频道，判重就不成立了。"""
    lines = ["#EXTM3U"]
    for i, (name, route) in enumerate(CASES):
        lines.append(f'#EXTINF:-1 tvg-id="id{i},x" group-title="测试",{name}')
        if route.startswith("/guarded"):
            lines.append("#EXTVLCOPT:http-referrer=https://example.test/")
        lines.append(base + route)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_checker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHECKER), *args],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


class CheckerBehaviour(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FixtureServer().__enter__()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.playlist = cls.root / "live.m3u"
        build_playlist(cls.server.base, cls.playlist)
        cls.out = cls.root / "reports"
        cls.proc = run_checker(str(cls.playlist), "--outdir", str(cls.out),
                               "--timeout", "5", "--retries", "0")
        with (cls.out / "status.csv").open(encoding="utf-8-sig", newline="") as f:
            cls.rows = list(csv.DictReader(f))
        cls.by_name = {}
        for row in cls.rows:
            cls.by_name.setdefault(row["name"], []).append(row)

    @classmethod
    def tearDownClass(cls):
        cls.server.__exit__()
        cls.tmp.cleanup()

    # -- plumbing ---------------------------------------------------------- #
    def test_runs_clean_and_covers_every_entry(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stderr)
        self.assertEqual(len(self.rows), len(CASES))

    def test_signed_token_never_reaches_reports(self):
        """Reports must not carry signed query strings; the output playlist keeps them on purpose."""
        for name in ("status.csv", "summary.txt"):
            text = (self.out / name).read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("SECRET-TOKEN", text)
            self.assertNotIn("token=", text)

    # -- status decisions -------------------------------------------------- #
    def test_master_skips_dead_low_variant(self):
        row = self.by_name["主清单_低档已失效"][0]
        self.assertEqual(row["status"], "PASS")
        self.assertEqual(row["variant_bw"], "1927833")
        self.assertEqual(row["variants_tried"], "1")

    def test_master_falls_back_to_next_variant(self):
        row = self.by_name["主清单_高档已失效"][0]
        self.assertEqual(row["status"], "PASS", row["detail"])
        self.assertEqual(row["variant_bw"], "232370")
        self.assertEqual(row["variants_tried"], "2")

    def test_live_window_samples_newest_segment(self):
        row = self.by_name["直播滑窗_首片已过期"][0]
        self.assertEqual(row["status"], "PASS", row["detail"])
        self.assertEqual(row["segment_http"], "200;200")

    def test_encrypted_stream_verifies_key(self):
        row = self.by_name["AES加密_key可取"][0]
        self.assertEqual(row["status"], "PASS", row["detail"])
        self.assertEqual(row["key_method"], "AES-128")
        self.assertEqual(row["key_ok"], "True")

    def test_encrypted_stream_without_key_is_partial(self):
        row = self.by_name["AES加密_key缺失"][0]
        self.assertEqual(row["status"], "PARTIAL")
        self.assertIn("key", row["detail"])

    def test_fmp4_init_segment_is_verified(self):
        ok = self.by_name["fMP4_正常"][0]
        self.assertEqual(ok["status"], "PASS", ok["detail"])
        self.assertEqual(ok["map_ok"], "True")
        bad = self.by_name["fMP4_初始化片缺失"][0]
        self.assertEqual(bad["status"], "PARTIAL")
        self.assertIn("初始化片", bad["detail"])

    def test_dead_master_fails(self):
        row = self.by_name["所有档位都不可用"][0]
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("所有已试档位", row["detail"])

    def test_html_page_is_not_a_pass(self):
        row = self.by_name["返回HTML非HLS"][0]
        self.assertEqual(row["status"], "PARTIAL")
        self.assertEqual(row["playlist_type"], "non_hls")

    def test_empty_response_fails(self):
        row = self.by_name["空响应"][0]
        self.assertEqual(row["status"], "FAIL")
        self.assertEqual(row["detail"], "EMPTY_RESPONSE")

    def test_bare_transport_stream_passes_as_direct_media(self):
        row = self.by_name["裸TS流"][0]
        self.assertEqual(row["status"], "PASS")
        self.assertEqual(row["playlist_type"], "direct_media")

    def test_404_playlist_reports_http_code(self):
        row = self.by_name["清单404"][0]
        self.assertEqual(row["status"], "FAIL")
        self.assertEqual(row["http_status"], "404")
        self.assertEqual(row["detail"], "HTTP_404")

    def test_referer_option_is_applied(self):
        row = self.by_name["需要Referer的分片"][0]
        self.assertEqual(row["status"], "PASS", row["detail"])

    # -- output playlist --------------------------------------------------- #
    def test_checked_playlist_drops_streams_shared_by_other_channels(self):
        """一址多名（串流）的条目不能进订阅清单，宁可少一个频道也不给错画面。"""
        text = (self.out / "live.checked.m3u").read_text(encoding="utf-8")
        self.assertNotIn("串流频道A", text, text)
        self.assertNotIn("串流频道B", text, text)
        self.assertIn(self.server.base + "/master.m3u8", text)

    def test_checked_playlist_matches_pass_count(self):
        text = (self.out / "live.checked.m3u").read_text(encoding="utf-8")
        uris = [ln for ln in text.splitlines() if ln.startswith("http")]
        self.assertEqual(len(uris), sum(r["status"] == "PASS" for r in self.rows))

    def test_summary_counts_add_up(self):
        summary = (self.out / "summary.txt").read_text(encoding="utf-8")
        total = len(self.rows)
        self.assertIn(f"总条目：{total}", summary)
        for status in ("PASS", "SUSPECT", "UNRELIABLE", "PARTIAL", "FAIL"):
            counted = sum(r["status"] == status for r in self.rows)
            self.assertIn(f"：{counted}", summary)

    def test_scheme_column_recorded(self):
        self.assertTrue(all(r["scheme"] in ("http", "https") for r in self.rows))
        self.assertIn("scheme", self.rows[0].keys())

    def test_fingerprint_columns_recorded(self):
        for col in ("fp_shared_count", "fp_suspect", "unreliable_reason"):
            self.assertIn(col, self.rows[0].keys())

    def test_two_names_on_one_stream_are_first_suspect_then_unreliable(self):
        """两个不同频道名取到同一段 /dup.m3u8：首轮 SUSPECT，连续复现后隔离。"""
        row = self.by_name["串流频道A"][0]
        self.assertEqual(row["status"], "SUSPECT", row["detail"])
        self.assertEqual(row["suspect_count"], "1")
        self.assertGreaterEqual(int(row["fp_shared_count"]), 2)
        self.assertEqual(row["fp_suspect"], "yes")
        self.assertIn("同一路流", row["unreliable_reason"])
        self.assertEqual(self.by_name["串流频道B"][0]["status"], "SUSPECT")
        summary = (self.out / "summary.txt").read_text(encoding="utf-8")
        self.assertIn("不同频道名却吐同一段内容", summary)
        self.assertIn("SUSPECT", summary)

        state_path = self.out / "suspect-state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        fp = row["url_fingerprint"]
        self.assertEqual(state["sources"][fp]["count"], 1)

        second = run_checker(
            str(self.playlist), "--outdir", str(self.out / "second"),
            "--timeout", "5", "--retries", "0",
            "--suspect-state", str(state_path), "--today", "2027-01-02")
        self.assertEqual(second.returncode, 0, second.stderr)
        with (self.out / "second" / "status.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        second_a = next(r for r in rows if r["name"] == "串流频道A")
        self.assertEqual(second_a["status"], "UNRELIABLE")
        self.assertEqual(second_a["suspect_count"], "2")
        self.assertIn("同一路流", second_a["unreliable_reason"])

    # -- cli extras -------------------------------------------------------- #
    def test_limit_option(self):
        out = self.root / "limited"
        proc = run_checker(str(self.playlist), "--outdir", str(out),
                           "--limit", "3", "--timeout", "5", "--retries", "0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with (out / "status.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 3)

    def test_retest_only_touches_failed_entries(self):
        out = self.root / "retest"
        proc = run_checker(str(self.playlist), "--outdir", str(out),
                           "--retest-from", str(self.out / "status.csv"),
                           "--retest-status", "FAIL",
                           "--timeout", "5", "--retries", "0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with (out / "status.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        failed = sum(r["status"] == "FAIL" for r in self.rows)
        self.assertEqual(len(rows), failed)


class ErrorCodes(unittest.TestCase):
    """detail 里的错误码必须是稳定可读的，且能被重试策略识别。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "scripts"))
        import checker  # noqa: PLC0415 - 延迟导入，避免污染其它用例
        cls.checker = checker

    def test_connection_reset_from_urlerror_is_normalised(self):
        raw = urllib.error.URLError(ConnectionResetError(10054, "reset"))
        self.assertEqual(self.checker.classify_error(raw), "CONNECTION_RESET")
        self.assertIn("CONNECTION_RESET", self.checker.RETRYABLE)

    def test_dns_and_timeout_codes(self):
        self.assertEqual(
            self.checker.classify_error(urllib.error.URLError(socket.gaierror(-2, "x"))), "DNS_ERROR")
        self.assertEqual(
            self.checker.classify_error(urllib.error.URLError(socket.timeout("t"))), "TIMEOUT")

    def test_refused_is_mapped(self):
        self.assertEqual(
            self.checker.classify_error(urllib.error.URLError(ConnectionRefusedError(111, "x"))),
            "CONNECTION_REFUSED")


class FingerprintAnnotation(unittest.TestCase):
    """fp_shared_count / fp_suspect：分得清『同频道主+备用』和『不同频道同一路流』。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "scripts"))
        import checker  # noqa: PLC0415 - 延迟导入，避免污染其它用例
        cls.checker = checker

    @staticmethod
    def _rows():
        return [
            {"name": "辽宁卫视", "status": "PASS", "fingerprint": "aa"},
            {"name": "辽宁卫视（备用）", "status": "PASS", "fingerprint": "aa"},
            {"name": "山东卫视", "status": "PASS", "fingerprint": "bb"},
            {"name": "江苏卫视", "status": "PASS", "fingerprint": "bb"},
            {"name": "CCTV-1", "status": "PASS", "fingerprint": "cc"},
            {"name": "取不到的源", "status": "FAIL", "fingerprint": ""},
        ]

    def test_same_channel_main_and_backup_is_normal(self):
        rows = self._rows()
        collisions, suspect = self.checker.annotate_fingerprints(rows)
        self.assertEqual(rows[0]["fp_shared_count"], 2)
        self.assertEqual(rows[0]["fp_suspect"], "")
        self.assertNotIn("aa", suspect)

    def test_different_channel_names_on_one_stream_are_suspicious(self):
        rows = self._rows()
        collisions, suspect = self.checker.annotate_fingerprints(rows)
        self.assertEqual(rows[2]["fp_shared_count"], 2)
        self.assertEqual(rows[2]["fp_suspect"], "yes")
        self.assertIn("bb", suspect)
        self.assertEqual(rows[4]["fp_shared_count"], "")
        self.assertEqual(rows[5]["fp_suspect"], "")
        self.assertEqual(sorted(collisions), ["aa", "bb"])


class UnreliableMarking(unittest.TestCase):
    """UNRELIABLE：链路通但『不是这个频道』的源不能算 PASS，也不能进订阅清单。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "scripts"))
        import checker  # noqa: PLC0415 - 延迟导入
        cls.checker = checker

    def _mark(self, rows):
        self.checker.annotate_fingerprints(rows)
        self.checker.mark_unreliable(rows)
        return rows

    def test_same_channel_main_and_backup_stays_pass(self):
        rows = self._mark([
            {"name": "辽宁卫视", "status": "PASS", "fingerprint": "aa", "media_seq": 100,
             "endpoint_key": "http://h1/a.m3u8"},
            {"name": "辽宁卫视（备用）", "status": "PASS", "fingerprint": "aa", "media_seq": 100,
             "endpoint_key": "http://h1/b.m3u8"},
        ])
        self.assertEqual([r["status"] for r in rows], ["PASS", "PASS"])
        self.assertEqual(rows[0]["unreliable_reason"], "")

    def test_fanout_with_close_sequence_needs_two_runs(self):
        """一台机器用同一路流喂多个频道名：首轮 SUSPECT，连续第二轮才隔离。"""
        rows = [
            {"name": "江西卫视", "status": "PASS", "fingerprint": "bb", "media_seq": 35189,
             "url_fingerprint": "fp-jx", "endpoint_key": "http://h1/gslb/zbdq5.m3u8"},
            {"name": "四川卫视", "status": "PASS", "fingerprint": "bb", "media_seq": 35190,
             "url_fingerprint": "fp-sc", "endpoint_key": "http://h1/gslb/zbdq5.m3u8?id=sc"},
        ]
        self.checker.annotate_fingerprints(rows)
        state = {"sources": {}}
        self.checker.update_suspect_state(rows, state, "2027-01-01")
        self.checker.mark_unreliable(rows, set(), state)
        self.assertEqual([r["status"] for r in rows], ["SUSPECT", "SUSPECT"])
        self.assertEqual(rows[0]["suspect_count"], "1")
        self.assertIn("序号差 1", rows[0]["unreliable_reason"])
        self.assertIn("同一路流", rows[0]["unreliable_reason"])

        # 第二天是新一轮检测，需要重新生成指纹冲突标记。
        for row in rows:
            row["status"] = "PASS"
        self.checker.annotate_fingerprints(rows)
        self.checker.update_suspect_state(rows, state, "2027-01-02")
        self.checker.mark_unreliable(rows, set(), state)
        self.assertEqual([r["status"] for r in rows], ["UNRELIABLE", "UNRELIABLE"])
        self.assertEqual(rows[0]["suspect_count"], "2")

    def test_fanout_far_apart_sequence_is_not_unreliable(self):
        """首片撞了但进度差很远：多半只是同一个开场画面，降级过头会误杀好源。"""
        rows = self._mark([
            {"name": "江西卫视", "status": "PASS", "fingerprint": "cc", "media_seq": 100,
             "endpoint_key": "http://h1/a.m3u8"},
            {"name": "四川卫视", "status": "PASS", "fingerprint": "cc", "media_seq": 9000,
             "endpoint_key": "http://h1/b.m3u8"},
        ])
        self.assertEqual([r["status"] for r in rows], ["PASS", "PASS"])
        self.assertEqual(rows[0]["fp_suspect"], "yes")     # 线索照记，但不降级
        self.assertEqual(rows[0]["unreliable_reason"], "")

    def test_same_stream_on_two_hosts_is_not_unreliable(self):
        """同一个频道的中英文名挂在不同 CDN 上：不是串流，不能降级。"""
        rows = self._mark([
            {"name": "CCTV文化精品", "status": "PASS", "fingerprint": "ff", "media_seq": 35189,
             "endpoint_key": "http://cdn-a/live/a.m3u8"},
            {"name": "CCTV-Culture of Quality SD (1080p)", "status": "PASS", "fingerprint": "ff",
             "media_seq": 35189, "endpoint_key": "http://cdn-b/live/b.m3u8"},
        ])
        self.assertEqual([r["status"] for r in rows], ["PASS", "PASS"])
        self.assertEqual(rows[0]["fp_suspect"], "yes")

    def test_bilingual_names_sharing_tvg_id_are_the_same_channel(self):
        """tvg-id 相同就是同一个频道（TVBS-Asia / TVBS亚洲），不降级。"""
        rows = self._mark([
            {"name": "TVBS-Asia (1080p)", "status": "PASS", "fingerprint": "ab", "media_seq": 7,
             "tvg_id": "492812", "endpoint_key": "http://h1/a.m3u8"},
            {"name": "TVBS亚洲", "status": "PASS", "fingerprint": "ab", "media_seq": 7,
             "tvg_id": "492812", "endpoint_key": "http://h1/b.m3u8"},
        ])
        self.assertEqual([r["status"] for r in rows], ["PASS", "PASS"])
        self.assertEqual(rows[0]["fp_suspect"], "")

    def test_upstream_switch_needs_two_runs(self):
        """序号倒退首轮 SUSPECT，连续复现后才隔离。"""
        rows = [
            {"name": "延边卫视", "status": "PASS", "fingerprint": "dd", "media_seq": 785597,
             "url_fingerprint": "fp-yb", "stream_switch": "yes", "seq_delta": -3},
        ]
        self.checker.annotate_fingerprints(rows)
        state = {"sources": {}}
        self.checker.update_suspect_state(rows, state, "2027-01-01")
        self.checker.mark_unreliable(rows, set(), state)
        self.assertEqual(rows[0]["status"], "SUSPECT")
        self.assertEqual(rows[0]["suspect_count"], "1")
        self.assertIn("上游切换", rows[0]["unreliable_reason"])
        self.assertIn("跳台", rows[0]["unreliable_reason"])

        rows[0]["status"] = "PASS"
        self.checker.update_suspect_state(rows, state, "2027-01-02")
        self.checker.mark_unreliable(rows, set(), state)
        self.assertEqual(rows[0]["status"], "UNRELIABLE")
        self.assertEqual(rows[0]["suspect_count"], "2")

    def test_directory_rotation_with_forward_sequence_stays_pass(self):
        """目录按小时轮换、序号正常往前走，是好源，不能误降级。"""
        rows = self._mark([
            {"name": "吉林市新闻综合", "status": "PASS", "fingerprint": "ee", "media_seq": 100,
             "stream_switch": "yes", "seq_delta": 12},
        ])
        self.assertEqual(rows[0]["status"], "PASS")
        self.assertEqual(rows[0]["stream_switch"], "yes")

    def test_unreliable_sources_do_not_reach_channel_outputs(self):
        def entry(name, url):
            return self.checker.Entry(extinf=f"#EXTINF:-1,{name}", url=url, name=name,
                                      group="影视")

        entries = [entry("CCTV怀旧剧场", "http://h/zbdq5.m3u8?id=hjjc")]
        results = [{"name": "CCTV怀旧剧场", "channel_key": "CCTV怀旧剧场", "group": "影视",
                    "status": "UNRELIABLE", "scheme": "http", "elapsed_ms": 10, "_index": 0}]
        m3u, txt, channel_count = self.checker.merge_channels(results, entries)
        self.assertEqual(channel_count, 0)
        self.assertEqual([ln for ln in m3u if ln.startswith("http")], [])
        self.assertNotIn("CCTV怀旧剧场", txt)

    def test_groups_follow_fixed_order_and_aliases(self):
        """订阅清单的分组必须按固定顺序排，同名老组名并到新名字上。"""
        plan = [("纪录甲", "纪录"), ("港台乙", "香港-综合"), ("央视丙", "央视"),
                ("卫视丁", "卫视"), ("地方戊", "地方"), ("影视己", "影视"),
                ("杂项庚", "未分组"), ("港台辛", "港澳台")]

        def entry(name, group):
            return self.checker.Entry(
                extinf=f'#EXTINF:-1 group-title="{group}",{name}',
                url=f"http://h/{name}.m3u8", name=name, group=group)

        entries = [entry(n, g) for n, g in plan]
        results = [{"name": n, "channel_key": n, "group": g, "status": "PASS",
                    "scheme": "http", "elapsed_ms": 10, "_index": i}
                   for i, (n, g) in enumerate(plan)]
        m3u, txt, _ = self.checker.merge_channels(results, entries)

        got = [self.checker.parse_attributes(ln)["GROUP-TITLE"]
               for ln in m3u if ln.startswith("#EXTINF")]
        self.assertEqual(got, ["央视", "卫视", "地方", "港澳台", "港澳台",
                               "影视", "纪录", "其他"])
        self.assertEqual([ln.split(",")[0] for ln in txt if ln.endswith("#genre#")],
                         ["央视", "卫视", "地方", "港澳台", "影视", "纪录", "其他"])

    def test_unknown_group_is_kept_out_of_named_groups(self):
        """认不出来的组名不许插到已知分组中间，统一落到最后的「其他」。"""
        self.assertEqual(self.checker.canonical_group("随便写写"), "其他")
        self.assertEqual(self.checker.canonical_group("香港-综合"), "港澳台")
        self.assertGreater(self.checker.group_sort_key("随便写写"),
                           self.checker.group_sort_key("纪录"))

    def test_keep_list_publishes_flagged_channel(self):
        """人工确认保留的频道：判据记账但不剔除，照常发布。"""
        row = {"name": "CCTV-8 电视剧", "channel_key": "CCTV-8 电视剧", "status": "PASS",
               "url_fingerprint": "fp-cctv8", "fp_suspect": "yes",
               "_fp_same_host_conflict": True, "_fp_seq_spread": 2}
        state = {"sources": {"fp-cctv8": {"count": 2}}}
        marked = self.checker.mark_unreliable([row], {"CCTV-8 电视剧"}, state)
        self.assertEqual(marked, 0)
        self.assertEqual(row["status"], "PASS")
        self.assertEqual(row["kept_manual"], "yes")
        self.assertIn("人工保留", row["unreliable_reason"])
        self.assertIn("同一主机", row["unreliable_reason"])

    def test_keep_list_does_not_rescue_failed_channel(self):
        """白名单只覆盖 UNRELIABLE，连不上的 FAIL 依然不发布。"""
        row = {"name": "东方卫视", "channel_key": "东方卫视", "status": "FAIL"}
        self.checker.mark_unreliable([row], {"东方卫视"})
        self.assertEqual(row["status"], "FAIL")

    def test_channel_outside_keep_list_needs_two_runs(self):
        """不在白名单里的频道，首轮 SUSPECT，连续两轮后隔离。"""
        row = {"name": "某台", "channel_key": "某台", "status": "PASS",
               "url_fingerprint": "fp-other", "fp_suspect": "yes",
               "_fp_same_host_conflict": True, "_fp_seq_spread": 1}
        state = {"sources": {}}
        self.checker.update_suspect_state([row], state, "2027-01-01")
        marked = self.checker.mark_unreliable([row], {"CCTV-8 电视剧"}, state)
        self.assertEqual(marked, 0)
        self.assertEqual(row["status"], "SUSPECT")
        self.assertEqual(row["suspect_count"], "1")

        row["status"] = "PASS"
        self.checker.update_suspect_state([row], state, "2027-01-02")
        marked = self.checker.mark_unreliable([row], {"CCTV-8 电视剧"}, state)
        self.assertEqual(marked, 1)
        self.assertEqual(row["status"], "UNRELIABLE")
        self.assertEqual(row["suspect_count"], "2")


class ArchiveHistory(unittest.TestCase):
    """history/YYYY-MM.jsonl：一天一行，当天重跑覆盖，不堆重复记录。"""

    @staticmethod
    def _csv(path: Path) -> None:
        rows = [
            {"name": "A", "status": "PASS", "fingerprint": "x", "cross_channel": "yes"},
            {"name": "A（备用）", "status": "PASS", "fingerprint": "x"},
            {"name": "B", "status": "FAIL", "fingerprint": ""},
            {"name": "C", "status": "PARTIAL", "fingerprint": "", "channel_switch": "yes"},
            {"name": "D", "status": "SUSPECT", "fingerprint": "", "suspect_count": "1"},
        ]
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=[
                "name", "status", "fingerprint", "cross_channel", "channel_switch",
                "suspect_count"])
            w.writeheader()
            w.writerows(rows)

    def _run(self, status_csv: Path, hist: Path, day: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(REPO / "scripts" / "archive_history.py"),
             str(status_csv), "--history-dir", str(hist), "--date", day],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def test_same_day_rerun_keeps_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status = root / "status.csv"
            self._csv(status)
            hist = root / "history"
            for _ in range(2):
                proc = self._run(status, hist, "2026-03-01")
                self.assertEqual(proc.returncode, 0, proc.stderr)

            lines = [ln for ln in (hist / "2026-03.jsonl").read_text(
                encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual((rec["total"], rec["pass"], rec["suspect"],
                               rec["partial"], rec["fail"]),
                             (5, 2, 1, 1, 1))
            self.assertEqual(rec["unreliable"], 0)
            self.assertEqual(rec["suspect_names"], ["D"])
            self.assertEqual(rec["cross_channel_names"], ["A"])
            self.assertEqual(rec["channel_switch_names"], ["C"])
            self.assertEqual(rec["failed"], ["B"])
            self.assertEqual(rec["shared_fp_groups"], 1)
            self.assertEqual(rec["suspect_fp_groups"], 0)  # A 与 A（备用）是同频道

    def test_new_day_appends_a_second_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status = root / "status.csv"
            self._csv(status)
            hist = root / "history"
            for day in ("2026-03-01", "2026-03-02"):
                self.assertEqual(self._run(status, hist, day).returncode, 0)
            lines = [ln for ln in (hist / "2026-03.jsonl").read_text(
                encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual([json.loads(ln)["date"] for ln in lines],
                             ["2026-03-01", "2026-03-02"])


class ChannelMerge(unittest.TestCase):
    """频道归并：『（备用）』是同一频道的第二个源，不是第二个频道。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "scripts"))
        import checker  # noqa: PLC0415 - 延迟导入
        cls.checker = checker

    def test_backup_suffix_variants_collapse_to_one_key(self):
        ck = self.checker.channel_key
        self.assertEqual(ck("CCTV-3 综艺（备用）"), "CCTV-3 综艺")
        self.assertEqual(ck("CCTV-3 综艺(备用)"), "CCTV-3 综艺")
        self.assertEqual(ck("辽宁卫视【备用】"), "辽宁卫视")
        self.assertEqual(ck("CCTV-3 综艺"), "CCTV-3 综艺")
        self.assertEqual(ck("东方卫视-备用"), "东方卫视")

    def test_different_channels_never_merge(self):
        ck = self.checker.channel_key
        self.assertNotEqual(ck("CCTV-3 综艺"), ck("CCTV-5 体育"))
        # 只去结尾标记，不能把名字里的"备用"二字当频道名的一部分删掉
        self.assertEqual(ck("备用频道"), "备用频道")

    def test_merge_keeps_one_entry_per_channel_and_lists_all_urls(self):
        def entry(name, url, group="央视"):
            return self.checker.Entry(
                extinf=f'#EXTINF:-1 tvg-id="t" group-title="{group}",{name}',
                url=url, name=name, group=group)

        entries = [
            entry("CCTV-3 综艺", "http://a/3.m3u8"),
            entry("CCTV-3 综艺（备用）", "https://b/3.m3u8"),
            entry("CCTV-5 体育", "http://c/5.m3u8"),
        ]
        results = [
            {"name": "CCTV-3 综艺", "channel_key": "CCTV-3 综艺", "group": "央视",
             "status": "PASS", "scheme": "http", "elapsed_ms": 100, "_index": 0},
            {"name": "CCTV-3 综艺（备用）", "channel_key": "CCTV-3 综艺", "group": "央视",
             "status": "PASS", "scheme": "https", "elapsed_ms": 900, "_index": 1},
            {"name": "CCTV-5 体育", "channel_key": "CCTV-5 体育", "group": "央视",
             "status": "FAIL", "scheme": "http", "elapsed_ms": 100, "_index": 2},
        ]
        m3u, txt, channel_count = self.checker.merge_channels(results, entries)
        self.assertEqual(channel_count, 1)                 # CCTV-5 没有 PASS 源，不进清单
        uris = [ln for ln in m3u if ln.startswith("http")]
        self.assertEqual(uris, ["https://b/3.m3u8"])       # https 优先当主用源
        extinf = [ln for ln in m3u if ln.startswith("#EXTINF")]
        self.assertEqual(len(extinf), 1)
        self.assertTrue(extinf[0].endswith(",CCTV-3 综艺"))  # 频道名不带"（备用）"
        self.assertIn("央视,#genre#", txt)
        # 两条线路都在，https 那条排前面（主用源）
        self.assertIn("CCTV-3 综艺,https://b/3.m3u8#http://a/3.m3u8", txt)

    def test_segment_prefix_and_media_sequence_helpers(self):
        self.assertEqual(self.checker.seg_prefix("http://h/a/b/seg1.ts"),
                         self.checker.seg_prefix("http://h/a/b/seg2.ts"))
        self.assertNotEqual(self.checker.seg_prefix("http://h/a/b/seg1.ts"),
                            self.checker.seg_prefix("http://h/other/seg1.ts"))
        self.assertEqual(self.checker.media_sequence_of("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:42\n"), 42)
        self.assertIsNone(self.checker.media_sequence_of("#EXTM3U\n"))


class CompareReports(unittest.TestCase):
    """compare_reports.py 用来核对"新版是否把旧版判错过"。"""

    def _write(self, path: Path, rows):
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["name", "status", "detail", "url", "url_fingerprint"])
            w.writeheader()
            w.writerows(rows)

    def test_buckets_improved_regressed_same(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / "old.csv", root / "new.csv"
            self._write(old, [
                {"name": "A", "status": "FAIL", "detail": "", "url": "http://a", "url_fingerprint": "fa"},
                {"name": "B", "status": "PASS", "detail": "", "url": "http://b", "url_fingerprint": "fb"},
                {"name": "C", "status": "PASS", "detail": "", "url": "http://c", "url_fingerprint": "fc"},
            ])
            self._write(new, [
                {"name": "A", "status": "PASS", "detail": "ok", "url": "http://a", "url_fingerprint": "fa"},
                {"name": "B", "status": "FAIL", "detail": "HTTP_404", "url": "http://b", "url_fingerprint": "fb"},
                {"name": "C", "status": "PASS", "detail": "ok", "url": "http://c", "url_fingerprint": "fc"},
            ])
            proc = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "compare_reports.py"), str(old), str(new)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("改善（旧非PASS -> 新PASS）：1", out)
        self.assertIn("退化（旧PASS -> 新非PASS）：1", out)
        self.assertIn("一致：1", out)
        self.assertIn("HTTP_404", out)


class AliasAndExclusions(unittest.TestCase):
    """显式别名归并 + 黑名单/暂停：仍检测，但不进订阅。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "scripts"))
        import checker  # noqa: PLC0415
        cls.checker = checker

    def _write(self, root: Path, name: str, text: str) -> Path:
        p = root / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_alias_maps_english_hd_to_canonical(self):
        aliases = {"CGTN (1080p)": "CGTN"}
        self.assertEqual(self.checker.channel_key("CGTN (1080p)", aliases), "CGTN")
        # 备用后缀先剥离，再走别名
        self.assertEqual(self.checker.channel_key("CGTN（备用）", aliases), "CGTN")
        # 未登记的名字保持原样，不做模糊猜测
        self.assertEqual(self.checker.channel_key("CGTN 法语", aliases), "CGTN 法语")

    def test_name_map_strips_inline_comments(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write(Path(d), "aliases.txt",
                            "# 注释\nCGTN (1080p)=CGTN  # 行尾注释\n")
            m = self.checker.load_name_map(p)
        self.assertEqual(m, {"CGTN (1080p)": "CGTN"})

    def test_exclusion_host_url_name_and_inline_comment(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write(Path(d), "blocklist.txt",
                            "host:1.2.3.4:8080  # 整台主机\n"
                            "url:http://5.6.7.8/live/a.m3u8\n")
            rules = self.checker.load_exclusions(p)
        self.assertTrue(rules.match("http://1.2.3.4:8080/x.m3u8", [])
                        .startswith("host:"))
        # query 变化不影响 url 精确匹配
        self.assertTrue(rules.match(
            "http://5.6.7.8/live/a.m3u8?auth=secret", []).startswith("url:"))
        # 同主机其它路径不被单条 url 规则误伤
        self.assertEqual(rules.match("http://5.6.7.8/live/b.m3u8", []), "")

    def test_paused_name_matches_canonical_key(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write(Path(d), "paused.txt", "name:CCTV 怀旧剧场\n")
            rules = self.checker.load_exclusions(p)
        self.assertEqual(rules.match("http://x/y.m3u8", ["CCTV 怀旧剧场"]),
                         "name:CCTV 怀旧剧场")

    def test_excluded_sources_still_measured_but_not_published(self):
        c = self.checker
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            playlist = self._write(root, "live.m3u",
                                   "#EXTM3U\n"
                                   "#EXTINF:-1 group-title=\"央视\",CCTV-A\n"
                                   "http://h1/a.m3u8\n"
                                   "#EXTINF:-1 group-title=\"央视\",CCTV-A（备用）\n"
                                   "http://h1/a2.m3u8\n"
                                   "#EXTINF:-1 group-title=\"央视\",CCTV-B\n"
                                   "http://h2/b.m3u8\n"
                                   "#EXTINF:-1 group-title=\"央视\",CCTV-C\n"
                                   "http://h3/c.m3u8\n")
            entries = c.parse_playlist(playlist)
            aliases = c.load_name_map(
                self._write(root, "aliases.txt", "CCTV-A（备用）=CCTV-A\n"))
            rules = c.load_exclusions(
                self._write(root, "blocklist.txt", "host:h1\n"))
            rules = rules.merge(c.load_exclusions(
                self._write(root, "paused.txt", "name:CCTV-B\n")))

            results = []
            for i, e in enumerate(entries):
                results.append({
                    "name": e.name,
                    "channel_key": c.channel_key(e.name, aliases),
                    "group": e.group,
                    "status": "PASS",
                    "url": e.url,
                    "_index": i,
                })
            c.apply_exclusions(results, entries, rules, aliases)

            # 仍在检测结果里（带排除标记），但不进订阅
            self.assertEqual(sum(r["excluded"] == "yes" for r in results), 3)
            m3u, txt, nch = c.merge_channels(results, entries)
            self.assertEqual(nch, 1)
            self.assertIn("CCTV-C", "\n".join(m3u))
            self.assertNotIn("CCTV-A", "\n".join(m3u))
            self.assertNotIn("CCTV-B", "\n".join(m3u))
            # 被排除的 URL 不出现在 txt 多源列表
            self.assertNotIn("h1/a.m3u8", "\n".join(txt))
            self.assertNotIn("h2/b.m3u8", "\n".join(txt))


if __name__ == "__main__":
    unittest.main(verbosity=2)
