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
tests/fixture_server.py                     # 本地假流（不访问外网）
tests/test_checker.py                       # 21 条回归用例
.github/workflows/check-streams.yml         # 一个工作流，先测后检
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
| 7 | v3.1 用 `(name, group)` 回写候选清单，同名镜像一个 PASS 就全量放行 | 按源索引回写，只放行真正通过的那条 | `test_checked_playlist_keeps_only_the_passing_twin` |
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

## 4. 四件事的结论

1. **`live-cn.m3u` 并入** → 已完成：它是 `live.m3u` 的真子集（缺 0 条），所以并入 = 删掉它，`live.m3u` 已是全集，131 条。工作流默认只跑 `live.m3u`。
2. **历史清单删除** → 已完成：`live.checked.v2.m3u`、`live.v3.test.m3u` 一起删，`reports/` 与 `*.checked.m3u` 加进 `.gitignore`，以后产物只活在 artifact 里。
3. **是否提交历史** → **已定：不提交。** 理由：即便攒了历史，也未必能据此定位问题，却要多开 `contents: write`、每次跑多一个 commit、还可能触发新的 workflow 运行——对主流程是负担。所以工作流只读，`--history` 仅保留为本地排查开关。真要趋势时再单开一个 `schedule` 周更 workflow。

   | | 提交 `history/runs.jsonl` | 不提交（已采用） |
   |---|---|---|
   | 好处 | 有长趋势，能看出"某源这周崩了几次"；不依赖 artifact 30 天保留期 | 权限只需 `contents: read`；仓库不会被自动 commit 刷屏；不跟手工提交打架 |
   | 代价 | 要开 `contents: write` + push；每次多一个 commit；易触发新 run（得写 `[skip ci]`） | 超过 30 天查不到历史；跨 run 对比要自己存 CSV |

4. **加协议标记** → 已完成：`status.csv` 新增 `scheme` 列（你清单里 http 117 / https 14），`summary.txt` 会按协议拆分并提示"http 为明文传输，部分播放器会拦"。没有做自动降权排序——那属于你的选源策略，工具只负责如实标注。

## 5. 验证方式

```bash
python -m unittest discover -s tests -v                      # 21 passed，纯本地
python scripts/checker.py live/live.m3u --limit 5 --outdir reports-smoke
python scripts/compare_reports.py old-status.csv reports-smoke/status.csv
```

第三条是核对"新版判定有没有变差"的关键：`old-status.csv` 从旧版 artifact 里拿。
我这边没有对你的真实源发起批量请求——那会打到 31 个第三方主机上，留给你自己决定什么时候跑。
