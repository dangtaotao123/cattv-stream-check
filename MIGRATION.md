# 从旧版迁移到单一实现

## 1. 删除这些文件（git 历史里仍可查）

```
scripts/check_live.py
scripts/check_v3.py
scripts/check_v3_1.py
scripts/check_v3_1_1.py
.github/workflows/check-live.yml
.github/workflows/check-v3.yml
.github/workflows/check-v3-1.yml
.github/workflows/check-v3-1-1.yml
live/live-cn.m3u              # 122 条全部被 live.m3u 覆盖，已并入
live/live.checked.v2.m3u      # 历史产物
live/live.v3.test.m3u         # 历史产物
```

并入的依据（实测，不是猜的）：`live-cn.m3u` 的 122 条里，`live.m3u` 缺少的条目为 **0**；
`live.m3u` 比它多 9 条（台湾/香港那几组），共 131 条、31 个不同主机端点。

## 2. 新增这些文件

```
scripts/checker.py                          # 合并后的唯一实现
scripts/compare_reports.py                  # 新旧报告差异对比
scripts/archive_history.py                  # 结果压成一行，按天归档 history/
tests/fixture_server.py                     # 本地假流（不访问外网）
tests/test_checker.py                       # 34 条回归用例
.github/workflows/check-streams.yml         # push / 手动：先测后检（只读）
.github/workflows/daily-check.yml           # 每日定时：检测 + 提交一行历史
README.md                                   # 重写，与新实现对齐
.gitignore
```

原有 `live/live.m3u` 不用动，把它当唯一真源。

## 3. 旧 bug → 新行为 → 对应测试

| # | 旧问题（哪个版本） | 新行为 | 测试用例 |
|---|---|---|---|
| 1 | v3.1 / v3.1.1 把 200 但不是 HLS 的响应判 PASS，还写进候选清单 | 非 HLS 一律 PARTIAL，只有 Content-Type 是 `video/*` `audio/*` `application/octet-stream` 才允许 direct 通道 | `test_html_page_is_not_a_pass` |
| 2 | v3.1 / v3.1.1 采样**最早**的分片，直播滑窗里早已过期的头部让好源变 PARTIAL 后被丢掉 | 无 `EXT-X-ENDLIST` 时采样最新分片；VOD 取头部 | `test_live_window_samples_newest_segment` |
| 3 | v3 只测 `variants[0]`（通常最低码率/纯音频档），一挂就整条判 PARTIAL | 按码率降序试前 N 档，第一个能用的胜出 | `test_master_skips_dead_low_variant`、`test_master_falls_back_to_next_variant` |
| 4 | 四个版本都只记录 `has_key`，从不校验 key，加密流一律 PASS | 真去取 key（含 16 字节校验），取不到降为 PARTIAL，`key_ok` 入列 | `test_encrypted_stream_verifies_key`、`test_encrypted_stream_without_key_is_partial` |
| 5 | 四个版本都不看 `EXT-X-MAP`，fMP4 初始化片 404 照样 PASS | 真去取初始化片，取不到降为 PARTIAL，`map_ok` 入列 | `test_fmp4_init_segment_is_verified` |
| 6 | v2 把含 query 的完整 URL 写进 `status.csv`（签名 token 泄漏） | 所有报告 URL 脱敏；输出清单保留完整 URL 以保证能播 | `test_signed_token_never_reaches_reports` |
| 7 | v3.1 用 `(name, group)` 回写候选清单，同名镜像一个 PASS 就全量放行 | 按源索引回写，只放行真正通过的那条 | `test_checked_playlist_drops_streams_shared_by_other_channels` |
| 8 | v3.1 排序靠 `(name, group)` 反查原始顺序（O(n²)，同名错序） | 每条自带 `_index`，按索引排 | `test_runs_clean_and_covers_every_entry`、`test_summary_counts_add_up` |
| 9 | 空响应三版判定不一致（FAIL / PARTIAL / FAIL） | 统一为 FAIL + `EMPTY_RESPONSE` | `test_empty_response_fails` |
| 10 | 每个源取两遍清单（v2 25 次请求 vs 其他 21 次） | 一次探测走到底，`requests` 列可核对 | 见 `status.csv` 的 `requests` 列 |
| 11 | 失败无重试，8 秒超时下抖动即误判 | `--retries` 只对超时/连接类/5xx/429 退避重试 | `test_404_playlist_reports_http_code`（404 不重试，直接报 HTTP_404） |
| 12 | 推一次 `live.v3.test.m3u` 并发跑 3 个 job，源站收到 3 倍请求 | 一个工作流 + `concurrency` 取消同分支旧运行 | 工作流本身 |
| 13 | `check-v3-1*.yml` 缺 `permissions: contents: read` | 统一显式最小权限 | 工作流本身 |
| 14 | 无任何自动化测试，靠推分支试 | 19 条本地假流用例，CI 先测后检 | `python -m unittest discover -s tests -v` |
| 15 | 需要 Referer 的源没带请求头，被误判 FAIL | 解析 `#EXTVLCOPT:http-referrer` / `http-user-agent` | `test_referer_option_is_applied` |
| 16 | 报告里看不出协议，117 条 http 明文源混在里面 | 新增 `scheme` 列，`summary.txt` 按协议拆分并提示明文风险 | `test_scheme_column_recorded` |
| 17 | 换逻辑后没法判断"是新版更准还是新版更糟" | `compare_reports.py` 按指纹对齐两份报告，分出改善/退化/一致 | `test_buckets_improved_regressed_same` |
| 18 | 指纹撞车只在 summary 里占一句话，CSV 里看不出哪条源有问题，也分不清"主+备用"和"不同频道同一路流" | 新增 `fp_shared_count` / `fp_suspect` 两列，可在 CSV 里直接筛出可疑源 | `test_different_channel_names_on_one_stream_are_suspicious`、`test_two_names_on_one_stream_are_marked_unreliable` |
| 19 | 没有时间线：单次 FAIL 分不清"源坏了"还是"这一下超时" | `daily-check.yml` 每天跑一次，`archive_history.py` 一天一行追加 `history/YYYY-MM.jsonl`（当天重跑覆盖，不堆重复） | `test_same_day_rerun_keeps_one_line`、`test_new_day_appends_a_second_line` |
| 20 | 同一个频道的主用源和备用源是两个独立条目，播放器里显示成两个频道；m3u 本身没有"同频道多源自动切换"的语法 | 新增 `channel_key` 归并（只去结尾「备用」标记，不同频道名不合并）；输出 `live.channels.m3u`（每频道一条）与 `live.lines.txt`（TVBox `url1#url2` 多线路） | `test_backup_suffix_variants_collapse_to_one_key`、`test_different_channels_never_merge`、`test_merge_keeps_one_entry_per_channel_and_lists_all_urls` |
| 21 | 有些源前几分钟是一路内容、过一会儿换成别的（换上游/轮播），只采样一次看不出来 | 新增 `--continuity-gap N`：N 秒后再取一次清单，媒体序号倒退或分片目录整段变化标 `stream_switch=yes`；另加 `seg_prefixes`、`discontinuities` 两个静态线索列 | `test_segment_prefix_and_media_sequence_helpers` |
| 22 | 指纹撞车只写成一句告警：`fp_suspect=yes` 的源照样进订阅清单，"能下载"被当成"能看" | 新增 `UNRELIABLE` 状态与 `unreliable_reason` 列：同主机把首片相同的流喂给不同频道、且序号差 ≤5 时直接降级并不进任何清单；`tvg_id` 入列用于识别同一频道的中英文名 | `test_two_names_on_one_stream_are_marked_unreliable`、`test_fanout_with_close_sequence_is_unreliable` |
| 23 | 降级判据过宽会误杀：中英文名（TVBS-Asia / TVBS亚洲）挂在两个 CDN、或目录按小时轮换但序号正常往前走 | 三条收窄：`tvg-id` 相同视为同一频道；跨主机不算扇出；只有序号**倒退**才判换上游 | `test_bilingual_names_sharing_tvg_id_are_the_same_channel`、`test_same_stream_on_two_hosts_is_not_unreliable`、`test_directory_rotation_with_forward_sequence_stays_pass` |

## 4. 决策记录

1. **`live-cn.m3u` 并入** → 已完成：它是 `live.m3u` 的真子集（缺 0 条），所以并入 = 删掉它，`live.m3u` 已是全集，131 条。工作流默认只跑 `live.m3u`。
2. **历史清单删除** → 已完成：`live.checked.v2.m3u`、`live.v3.test.m3u` 一起删，`reports/` 加进 `.gitignore`，产物只活在 artifact 里（订阅用的 `live/live.checked.m3u` 例外，见本节第 5 条）。
3. **是否提交历史** → **已定：不把完整报告塞进仓库；只保留一行/天的聚合时间线。** 完整报告放仓库会让仓库膨胀、每次多一次提交、还容易触发新的运行；一行记录既能看趋势，又不占空间，因此采用折中方案：`daily-check.yml` 每天产出**一行**记录（约 200 字节，含失败名单与撞车组数），由单独一个工作流提交，主检测工作流仍是只读。

   | | 提交完整报告 | 一天一行（已采用） | 完全不提交（原方案） |
   |---|---|---|---|
   | 好处 | 可复现细节 | 有趋势、可定位连续失败；仓库几乎不增长；与主流程解耦 | 权限最省、零自动 commit |
   | 代价 | 仓库膨胀、每次多提交、易触发新 run | 需 `contents: write`；每天一个 commit；跨 60 天无提交会被 GitHub 停用定时任务 | 超 30 天后查不到任何历史 |

4. **加协议标记** → 已完成：`status.csv` 新增 `scheme` 列（当前清单 http 117 / https 14），`summary.txt` 会按协议拆分并提示"http 为明文传输，部分播放器会拦"。没有做自动降权排序——排序属于选源策略，工具只负责如实标注。

5. **订阅清单入库** → 已完成：每日任务把三份清单覆盖写入 `live/` 并提交——`live.channels.m3u`（每频道一条）、`live.lines.txt`（TVBox 多线路）、`live.checked.m3u`（全部 PASS 条目），对外给固定 raw 地址；`PASS=0`（源站整体异常）时保留旧文件不清空，避免订阅端变空。清单里的签名 URL 原样保留——去掉 query 就播不了。原来把 `*.checked.m3u` 全部忽略的做法只适合"产物只给人看"，不适合当订阅源。

6. **频道归并与换流检测** → 已完成：`channel_key` 只归并同频道名的主备源（不同频道名永不合并，避免把一路错流包装成正常频道）；`--continuity-gap` 用于发现换上游。频道身份的最终判断仍需人看画面，工具只出线索，理由见 README「已知局限」。

## 5. 验证方式

```bash
python -m unittest discover -s tests -v                      # 34 passed，纯本地
python scripts/checker.py live/live.m3u --limit 5 --outdir reports-smoke
python scripts/compare_reports.py old-status.csv reports-smoke/status.csv
```

第三条是核对"新版判定有没有变差"的关键：`old-status.csv` 从旧版 artifact 里拿。

批量检测有意留给 Actions 跑：131 条源分布在 31 个第三方主机上，从单一出口同时压过去容易触发限流，也会把"IP 被封"误读成"源坏了"。本地只在改逻辑时做抽条冒烟。
