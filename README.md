# CatTV Stream Check

IPTV 播放清单的**可达性检测器**：判断一条源现在还能不能起播，把能用的挑出来。
纯 Python 标准库，无第三方依赖，本地和 GitHub Actions 都能直接跑。

只做"能不能取到"，不解码画面——不判断画质、稳定性、地区可用性。**能机械判出来的只有一件事：这条流是不是被多个频道名共用**，这类会直接降级成 `UNRELIABLE`（见下文），剩下的频道身份仍需人工看画面。

> 本仓库的检测脚本、CI 与文档由维护者与 AI 助手协作完成；每条判定为什么这样定、旧脚本的哪些行为被改掉，逐条列在 [MIGRATION.md](MIGRATION.md)。

```bash
python scripts/checker.py live/live.m3u --outdir reports
```

## 订阅地址

`raw.githubusercontent.com` 是仓库文件的原始地址，不需要登录，直接填进播放器：

| 用途 | 地址 |
|---|---|
| **TVBox / 影视仓**（一个频道挂多条线路，能切线路） | `https://raw.githubusercontent.com/dangtaotao123/cattv-stream-check/main/live/live.lines.txt` |
| **通用播放器**（VLC / Kodi / TiviMate 等，每频道只留一条最好的源） | `https://raw.githubusercontent.com/dangtaotao123/cattv-stream-check/main/live/live.channels.m3u` |
| 全部可用源（含「（备用）」条目，自己手选） | `https://raw.githubusercontent.com/dangtaotao123/cattv-stream-check/main/live/live.checked.m3u` |
| 原始清单（99 条，人工维护，含暂时取不到的源） | `https://raw.githubusercontent.com/dangtaotao123/cattv-stream-check/main/live/live.m3u` |

**频道为什么要归并**：m3u 里一条 URL 就是一个频道入口，标准格式没有「同一频道多源自动切换」这种语法。所以 `CCTV-3 综艺` 和 `CCTV-3 综艺（备用）` 在多数客户端会显示成两个频道。这里按频道名归并（去掉结尾的「（备用）/【备用】/-备用」）后输出两种形态：

- `live.channels.m3u`：一个频道一条，选当天表现最好的源。配合每日重跑，等于用「每天重新选源」替代「播放中自动切换」。
- `live.lines.txt`：TVBox 的 `频道名,url1#url2` 写法，一个频道挂所有 PASS 的源，客户端里能切线路，部分客户端支持线路失败自动切。

只归并**同频道名**的条目；`CCTV-3 综艺` 和 `江苏卫视` 这类不同频道名永远不会合并——否则会把一路错流包装成一个正常频道（见下文 `fp_suspect`）。

几点要知道：

- 三份清单都由 `daily-check` 每天生成并提交，**不要手改**，下次运行会覆盖；要增删频道改 `live/live.m3u`。
- 如果某天 PASS 数为 0（源站整体异常），工作流会**保留上一次的清单不清空**，避免订阅端变空。
- raw 地址有几分钟 CDN 缓存，`?v=日期` 可以绕过，但多数播放器会自己定时重取。
- 清单里带 query 的签名 URL 会照原样保留（去掉了就播不了）；这类地址可能几小时到几天后过期，属于源站行为，不是检测出错。

## 目录

```
scripts/checker.py            # 唯一的检测实现（v2 / v3 / v3.1 / v3.1.1 已合并到这里）
scripts/compare_reports.py    # 新旧两份 status.csv 的差异对比
scripts/archive_history.py    # 把一次结果压成一行，按天归档到 history/
tests/fixture_server.py       # 本地假流服务，复刻各种失败现场
tests/test_checker.py         # 42 条回归用例，不需要外网
.github/workflows/check-streams.yml        # push / 手动触发：先跑测试，再全量检测
.github/workflows/daily-check.yml          # 每日定时：检测 + 归档 history/ + 更新订阅清单
live/live.m3u                 # 唯一真源清单，人工维护（原 live-cn.m3u 已并入并删除）
live/live.channels.m3u        # 订阅源：每频道一条，daily-check 每天覆盖
live/live.lines.txt           # 订阅源：TVBox 多线路写法，daily-check 每天覆盖
live/live.checked.m3u         # 订阅源：全部 PASS 条目（含备用），daily-check 每天覆盖
history/YYYY-MM.jsonl         # 每日结果时间线，一天一行（由 daily-check 提交）
```

## 判定规则

| 状态 | 含义 |
|---|---|
| `PASS` | 起播链路的每一步都取得到：主清单 → 选中的 variant → `EXT-X-KEY`（若有）→ `EXT-X-MAP`（若有）→ 最新的媒体分片全部 2xx |
| `UNRELIABLE` | 链路全通，但**这条流不是这个频道**：首片与别的频道名完全相同（一址多名），或间隔采样发现序号倒退（换了上游）。这类源不进任何订阅清单 |
| `PARTIAL` | 清单可达，但某一步没验证成功：加密 key 取不到、初始化片 404、返回的不是 HLS、或者只有最新分片能取 |
| `FAIL` | 清单本身取不到（404 / 超时 / DNS），或采样的分片全灭 |

几条刻意的设计：

- **主清单按码率从高到低试**，前三个档位里第一个能用的胜出。不再固定取第一个——那通常是最低码率的纯音频档，会让正常频道冤死。
- **直播清单采样最新的分片**，不是最早的。滑窗里最先过期的是头部，取头部会让好源被判 PARTIAL 后被丢掉。VOD（有 `EXT-X-ENDLIST`）仍然取头部。
- **加密流会真的去取 key**（`key_ok` 列），fMP4 会真的去取初始化片（`map_ok` 列）。取不到不算 PASS——否则播放器黑屏，报告却是绿的。
- **HTTP 200 但不是 HLS 一律 PARTIAL**，除非 Content-Type 明确是 `video/*` / `audio/*` / `application/octet-stream`。防盗链返回的 HTML 提示页因此不会被当成好源写进候选清单。
- **报告里的 URL 去掉 query**，签名 token 不进 artifact；`live.checked.m3u` 里保留原始完整 URL，否则播不了。
- 支持 `#EXTVLCOPT:http-referrer=` / `http-user-agent=`，需要 Referer 的授权源不会因为没带请求头被误判 FAIL。
- **`channel_key` 把同频道的主备源归一**（去掉结尾「（备用）」），只用于输出层归并，判定仍逐条独立——所以「主源挂、备用源好」不会被平均成一个状态。
- **`--continuity-gap N` 会在 N 秒后再取一次清单**，比对媒体序号与分片目录：序号倒退或目录整段变了就标 `stream_switch=yes`。用来发现「播几分钟后跳到别的台」这类换上游行为（默认关闭，开启后耗时明显增加）。
- **`UNRELIABLE` 是「取得到但不能信」的独立状态**，不是 FAIL 的变体：判定为 PASS 之后再过一道闸，
  命中「一址多名」或「序号倒退」就降级，并且**不写进三份订阅清单**。这样「能下载」不会被错当成「能看」。
  判据只看证据，不看直觉：
  - 两个不同频道名（按 `channel_key` 归一后仍不同）的首片内容 sha256 完全相同 → 一址多名。
    组内 `media_seq` 相差 ≤5 时说明它们连播放进度都一致，是同一路流扇出的硬证据，`unreliable_reason` 会写明差值。
  - `--continuity-gap` 打开时，复取到的序号**倒退**（`seq_delta<0`）才算换上游。
    目录按小时轮换、序号正常往前走的好源不会被误伤——那种只留 `stream_switch=yes` 当线索。

## 报告

`--outdir` 下产出这些：

| 文件 | 内容 |
|---|---|
| `status.csv` | 每条源的判定。关键列见下 |
| `summary.txt` | 总数、按分组/协议统计、"多个频道共用同一首片指纹"的告警 |
| `live.checked.m3u` | 只含 PASS 的候选清单，`#EXTINF` / `#EXTVLCOPT` 原样保留 |
| `live.channels.m3u` | 按频道归并后每频道一条（选最好的源），可直接当订阅 |
| `live.lines.txt` | TVBox 写法：`频道名,url1#url2`，一个频道挂多条线路 |

`status.csv` 主要列：`status`、`channel_key`（归并后的频道名）、`scheme`（http/https，用于识别明文源）、
`http_status`、`playlist_type`、`variant_bw`（选中档位码率）、`variants_tried`、`segments_tested`、
`segment_http`（各分片状态码）、`newest_segment_ok`、`key_method`、`key_ok`、`map_ok`、
`seg_prefixes`（采样分片落在几个主机/目录上，>1 说明清单里拼了不同上游）、
`discontinuities`（`EXT-X-DISCONTINUITY` 个数，切流/插播的痕迹）、
`media_seq` / `seq_delta` / `stream_switch`（`--continuity-gap` 开启时才有值）、
`tvg_id`（清单里的台标 id，同一频道的中英文名常共用同一个 `tvg-id`，用来判「是不是同一频道」）、
`fingerprint`（首片内容指纹）、`fp_shared_count` / `fp_suspect`（见下）、`unreliable_reason`（被降级的人话原因）、`detail`（人话原因）、`url`（已脱敏）。

**怎么用指纹发现"假源"**：`fingerprint` 是首个分片的 sha256 前 16 位，内容相同才会撞。

- `fp_shared_count>1`：这条流和另外 N 个频道取到了完全相同的首片。
- `fp_suspect=yes`：撞车的里面**出现了不同频道名**（如"山东卫视"和"江苏卫视"返回同一段数据），
  这类源会被直接降级成 `UNRELIABLE`，不进订阅清单，原因写在 `unreliable_reason`。
  正常的主频道+备用频道（`辽宁卫视` / `辽宁卫视（备用）`）不会被标。
- 实测样本：某台服务器用同一个 `zbdq5.m3u8?id=xxx` 接口挂了 32 个频道名，后端只有 4~5 路流在轮换，
  1 分钟内采样 8 次，目录在 `yss / 102 / 106 / hjjc / mkt` 之间跳，除个别目录外分片一律 404。
  播放器落到哪一路全看运气——所以会出现「频道名是 A、画面是广告或 B」和「播几分钟跳台」。

`summary.txt` 里除总数还会给**按协议**和**按分组**的拆分，撞车组会逐条列出并标注是否可疑；http 明文源占比高时会单独提示。

## 常用参数

```bash
--timeout 8          # 单请求超时秒数
--workers 8          # 并发，上限 16
--segments 2         # 每源采样几个分片
--variant-tries 3    # 主清单最多试几个档位
--retries 1          # 超时/连接类失败的额外重试次数
--limit 50           # 只跑前 50 条，改逻辑后先这样冒烟
--retest-from reports/status.csv   # 只复检上次 PARTIAL/FAIL 的条目（看新坏没坏）
--continuity-gap 30  # 隔 30 秒再取一次清单，标记「播一会儿换台」的源（0=关闭）
--history history/runs.jsonl       # 临时手动留痕；每日归档走 archive_history.py
```

## 改造后怎么核对"判定没变差"

```bash
# 1) 先抽 5 条冒烟，确认脚本和网络都没问题
python scripts/checker.py live/live.m3u --limit 5 --outdir reports-smoke

# 2) 拿旧版 artifact 里的 status.csv 当基线（命名 old-status.csv）
python scripts/compare_reports.py old-status.csv reports-smoke/status.csv
```

对比工具按 `url_fingerprint` 匹配同一条源，输出三组：

- **改善**：旧版非 PASS、新版 PASS —— 多半是旧版误杀（采样了过期分片、或把最低档当唯一档）。
- **退化**：旧版 PASS、新版非 PASS —— 必须逐条看 `detail`，要么源真坏了，要么旧版把 HTML 提示页误判成 PASS。
- **一致**：两边同状态。

没有退化（或退化的都能解释成"旧版误判"）再全量跑，这时候全量结果才值得信。

## 在 Actions 里跑

`Actions → Check streams → Run workflow`，参数留空即用默认值（`live/live.m3u`，采样 2 片，超时 8 秒，并发 8）。

流程是**先跑 `tests/`，测试全绿才发起真实检测**——一个回归不会再产出误导性 artifact。
跑完在 run 页面直接能看到汇总（已写进 Step Summary），完整报告在 artifact `stream-check-<run_number>`（保留 30 天）。

要检测别的清单，把 `playlist` 输入改成该路径即可（`live-cn.m3u` 已并入 `live.m3u`，不再单独维护）。
只想看看上次失败的源有没有恢复：`retest` 填 `reports/status.csv`（或上次 artifact 里的那份）——注意本地路径要有这个文件。

## 每日归档（时间线）

第二个工作流 `Check streams (daily archive)` 每天 04:20 UTC（北京时间 12:20）跑一次全量，
把结果压成**一天一行**追加到 `history/YYYY-MM.jsonl`，并更新 `live/` 下的三份订阅清单（`live.channels.m3u`、`live.lines.txt`、`live.checked.m3u`），只提交这几个文件：

```json
{"date":"2026-12-28","total":99,"pass":79,"unreliable":2,"partial":0,"fail":18,
 "failed":["CCTV-7 国防军事"],"partial_names":[],"unreliable_names":["广西卫视","青海卫视"],
 "shared_fp_groups":3,"suspect_fp_groups":2}
```

为什么是日更而不是周更：

- 一级证据是**重复**：单次 FAIL 分不清"源坏了"还是"这一下被限流/超时"。同一条源连续 3 天 FAIL 才是真失效，周更只给 4 个样本/月，判定要等一个月。
- 代价几乎为零：一次全量 131 条约 60 秒，公开仓库的 Actions 分钟数不计费；一行记录不到 200 字节，一年十几 KB。
- 不想让历史影响主流程：归档独立成一个工作流，提交失败、权限变动都不影响 `push` 触发的那条检测线。

改成周更只需把 cron 换成 `"20 4 * * 1"`（每周一）。注意：仓库连续 60 天无提交时 GitHub 会自动停用定时任务，需要到 Actions 页面手动 Enable。

## 已知局限

- Runner 不在中国大陆，也不在维护者自己的家庭网络或 VPS 上。FAIL 可能是地区限制、防盗链、临时故障或 token 过期。**不要仅凭 FAIL 删频道。**
- **同一份清单，不同网络能看到的不是同一批源。** 实测过这样的源：清单对谁都返回 200，但分片只对特定地区放行——美国 runner 拿到 `200;200` 判 PASS，中国大陆直连被重置、走代理拿到清单却是分片 404。所以 PASS 的准确含义是「**检测机所在网络**能播」，不是「你在家能播」。要按自己网络筛，就在自己机器上跑一遍同一份清单。
- **「清单能取」不等于「能播」。** 有的源清单正常（`Content-Type: application/vnd.apple.mpegurl`），但它指向的 `.ts` 分片在 `/live/` 和根路径下都是 404——空壳清单。本工具会因为分片不是 2xx 判 FAIL/PARTIAL，但只看清单是否 200 的做法会漏掉这类。
- 只验证"能否取到"，不解码、不全片播放，不证明画质、持续稳定性。
- **频道身份只能部分自动验证。** 判「这条流是不是这个频道」需要看画面（台标/节目）。工具能机械抓的只有两类：`UNRELIABLE`（同主机把同一路流喂给多个频道名、或采样期间序号倒退）。其余线索仍需人工扫一眼画面对齐：`fp_suspect=yes`（不同频道名吐同一段内容但跨主机，可能是同一频道的中英文名）、`seg_prefixes>1`、`discontinuities>0`、`stream_switch=yes`。
- 「一址多名」的判据是首片前 64KB 的哈希，不是整段比对：两条流刚好共用同一段开场画面（例如同一个广告垫片）会被记成 `fp_suspect`，但只有**同主机 + 序号几乎一致**才会降级，避免误杀。
- 每源单点采样（默认 2 片），不覆盖长时间抖动；定时任务每跑一次也只代表那一个时间点。`--continuity-gap 30` 只能抓到几十秒尺度的换源，"播五分钟才跳台"这类要人工复看或另做长时观测。

## 维护约定

1. **只有 `scripts/checker.py` 一个实现。** 要试新逻辑就加参数或分支，不要复制出 `checker_v4.py`——历史上四份实现的漂移正是 bug 的来源。
2. **改判定逻辑先加测试。** 在 `tests/fixture_server.py` 里加一条路由复刻现场，在 `tests/test_checker.py` 里断言状态，`python -m unittest discover -s tests -v` 必须全绿。
3. `live/live.m3u` 是唯一真源；`reports/` 属于产物，不要提交（见 `.gitignore`）。`live/` 下三份订阅清单是例外——它们由每日任务生成提交，不要手工编辑。

## 合规

清单里的源多为第三方转发。**只检测有权访问的源**，并在源清单里保留原始作者/来源署名与许可声明。本工具只做可达性探测，不破解任何加密或鉴权。
