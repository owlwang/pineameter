# 云同步与中心服务（中心服务 + 板端同步代理，支持千级设备并发上报）

松果盒子本地继续自治采集和写 SQLite，后台同步线程把已封口的数据批量上传到中心服务（`server/center_server.py`，纯 Python 标准库，无需额外 pip 依赖）。中心服务管理家庭/成员/设备台账、配对码注册、心跳、版本化配置下发、租约命令队列与幂等批次入库，并提供多设备管理网页（`/`）、分页/筛选管理 API 和 Prometheus `/metrics`。`cloud.enabled=false` 时完全不影响板端本地功能。

## 1. 面向几千台同时上报的架构

```text
几千台松果盒子（各自本地 SQLite 自治，断网可跑）
  ratings.db ── CloudSyncAgent（board/src/cloud_sync.py）
                  · 游标增量 + 本地 outbox（cloud_sync_pending 固定 batch_id）
                  · 心跳/同步 ±20% 随机抖动，失败指数退避并服从 Retry-After
                  · 单轮上传带时间预算与批次上限，不饿死心跳
                     │  设备主动外连（HTTPS 反代推荐，每设备独立 secret）
                     ▼
中心服务（server/center_server.py）
  HTTP 接入层：有界线程池（--max-workers）+ 有界准入（--max-queue）
     │  超出容量立即返回 503 + Retry-After（非阻塞拒入，杜绝线程风暴）
     │  解压/Gzip、JSON 解析、行序列化在线程池并行完成（不占用写锁）
     ▼
  单写者 + 分组提交（Single-Writer Group Commit）
     · 专用单写线程消费有界写队列（write_queue）
     · 每次最多攒 group_commit_size（默认 32）或 group_commit_window_ms（默认 4ms）窗口的任务
     · 合并为一次 BEGIN IMMEDIATE ... COMMIT（WAL 提交开销摊薄几十倍）
     · 每个任务内用 SAVEPOINT 隔离：单个任务出错只回滚它自己，同组其它任务照常提交
     · 严格在 COMMIT 成功后才唤醒请求返回 200 OK（绝不未落库先确认）
     · 写队列满 / 超时 -> 立即返回 503 + Retry-After（背压而非无限排队）
  读路径：WAL 多连接并发读（线程本地长连接），读不阻塞写、写不阻塞读
  计数缓存：device_counters / table_counters / server_counters 与业务写入同事务原子更新，
            管理概览 O(1) 查计数，不再对 records 全表 COUNT/GROUP BY 扫描
```

### 1.1 相比初版 MVP 修掉的并发与安全硬伤

| 问题（初版行为） | 现在的行为 |
|---|---|
| 单表超过 5000 行被 `rows[:5000]` 静默截断，客户端游标却照常推进（丢数据） | **绝不静默截断**：超过单表/整批行数上限直接返回 `413`，整批不入库，客户端调小批次重发 |
| `gzip.decompress` 无解压上限（16MB 压缩包可解压出数 GB 撑爆内存） | 流式解压 + **解压后字节硬上限**（默认 32MB，CLI `--max-uncompressed-mb` 可调），超限 413 |
| 配对码「先查 used 再 UPDATE」非原子，并发抢同一个码可超发 | 所有写走单写者事务（`BEGIN IMMEDIATE`），注册与核销配对码在同一原子事务内完成；并发 24 路抢 1 个码实测**恰好 1 个成功** |
| 并发重发同一 `batch_id` 双双通过查重，撞主键返回 500 | 入库前复查 + 主键保护，并发的同一 `batch_id` **全部返回 200**，只有 1 个 `duplicate:false`，其余 `duplicate:true` 且不重复计数 |
| 落盘临时文件名固定，并发同批次互相覆盖 `.tmp` | 临时文件名带 PID/线程 ID/随机后缀，原子 `os.replace` 后清理残留 |
| `ThreadingHTTPServer` 线程无上限，来多少连接开多少线程 | 有界 `ThreadPoolExecutor` + 非阻塞信号量准入；打满时**立即 503 + `Retry-After`**，并短时排干请求体避免 TCP RST |
| `overview()` 每台设备 2 次 `COUNT(*)` + 全表扫 `records` 求 `row_counts` | `device_counters`/`table_counters` 同事务增量维护，`overview` 单条 LEFT JOIN 完成，支持分页和单设备过滤 |
| 配置版本写死 `config_version: 1`，下发配置不热生效 | 单调递增 `config_rev`，支持全局/家庭两级覆盖；心跳按 `config_version` 做**差量下发**（版本一致就不重复传 config），板端收到后热更新间隔参数 |
| 命令标为 `delivered` 后若设备未 ACK 永久丢单 | 命令带**租约超时**（默认 120s）：超时未 ACK 自动重投，ACK 幂等且可携带 `result` 回执 |
| 无设备封禁/密钥轮换、无指标接口 | 支持暂停/恢复设备、轮换设备密钥；新增 Prometheus `/metrics` 与速率/延迟统计 |

### 1.2 安全与防爆破设计（NAT 友好）

- **注册防爆破只统计“猜错的码”**：默认同一 IP 在 60 秒内出现 30 次**不存在的配对码（404）**后触发 `429 + Retry-After`；**成功兑换的合法配对码绝不计数**——工厂/学校/4G 下几千台设备共用一个 NAT 公网 IP 也不会被误拦。可用 `CenterApp(..., enroll_rate_limit=(limit, window_s))` 调整。
- **设备密钥安全**：设备 `secret` 只在注册/轮换响应中返回一次，数据库只存 `SHA-256` 哈希，校验用 `hmac.compare_digest` 常量时间比较；被暂停（`suspended`）或密钥轮换后的旧设备立即被拒绝（暂停返回 403，错密钥返回 401）。
- **配置下发防篡改**：服务端只接受 4 个白名单配置字段并做上下限钳制；板端 `_apply_server_config` 再做一层独立钳制，且**绝不接受服务端下发的 `base_url`、`device_id`、`device_secret`**，防止配置接口被劫持后改指向攻击者服务器。

### 1.3 板端背压与重试行为

- **固定 outbox**：批次发网络前先落盘到本地 `cloud_sync_pending`（含固定 `batch_id`、payload 与游标）；只有收到服务端确认才推进 `cloud_sync_state` 游标并清除 pending。
- **退避与重试**：遇到 429/503/5xx 或连接错误，按 `min(max_backoff_s, base * 2^n)` 指数退避并叠加 `jitter_ratio`（默认 ±20%）抖动；若服务端给了 `Retry-After`，**实际等待时间不短于 `Retry-After`**。
- **周期抖动**：心跳和同步间隔默认带 ±20% 随机抖动，3000 台设备同时断网恢复不会在同一秒形成雷群。
- **不饿死心跳**：单轮上传受 `max_batches_per_cycle`（默认 20）和 `sync_time_budget_s`（默认 20s）双重预算约束，到达心跳时刻立即让出循环先心跳；追赶积压时自动缩短下一轮同步间隔加速追平。

## 2. 本地跑通（不需要板子）

### 2.1 单设备闭环模拟

```bash
python3 scripts/simulate_sync.py
```

自动完成：建家庭 → 生成配对码 → 注册 → 造本地 SQLite 数据 → 心跳 + 批量上传 → 增量再传 → 断言服务端计数正确。

### 2.2 几千台设备压测与三方对账（`scripts/load_test_sync.py`）

```bash
# 默认自起一个真实子进程运行 center_server.py serve（独立 GIL，模拟真实进程部署），跑完自动清理临时目录
python3 scripts/load_test_sync.py \
  --devices 3000 --households 150 --batches-per-device 3 --rows-per-batch 30 \
  --client-concurrency 200 --server-workers 64 --server-queue 1024 --retries 4

# 也可以压一台已经在运行的外部中心服务（跨机器压测时更真实，此时跳过本机 SQLite 对账）
python3 scripts/load_test_sync.py \
  --base-url http://<中心IP>:8787 --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" \
  --devices 3000 --batches-per-device 2 --client-concurrency 200
```

脚本流程：
1. 建 N 个家庭并通过 `/api/admin/pairing-codes/batch` **单事务批量生成配对码**；
2. 用真实 HTTP `/v1/device/enroll` 并发注册全部设备；
3. 全部设备并发发送心跳；
4. 每台设备按序上传 `--batches-per-device` 个 gzip 批次，遇 429/503/5xx/连接错误按 `Retry-After` / 退避重试；
5. 抽样重放已接受的批次验证幂等；
6. **三方对账**（自起服务时）：
   - 客户端计划应收的唯一批次/行数；
   - 服务端 SQLite 真实 `COUNT(*)`（`batches`、`records`）；
   - 服务端 O(1) 计数缓存（`device_counters`、`table_counters`）与 `/api/admin/summary` 的 `batches_total`。
   三者完全相等且重复重放无新增才算 `PASS`（退出码 0），否则退出码 1。`--json <path>` 可导出完整 JSON 报告（含 p50/p95/p99/max 延迟、状态码分布、重试次数、服务端处理耗时分布）。

### 2.3 实测记录（真实运行结果，非理论估算）

测试环境：macOS 开发机（10 核），服务端以独立子进程运行、客户端并发 120~200 线程通过本机回环 HTTP 请求。**压测期间本机有其它虚拟机（OrbStack）任务在后台运行（系统 Load Average 一度在 16~168 间波动、多核 CPU 被抢占）**，因此下表吞吐与延迟应理解为**高背景负载共享桌面下的保守下限**，而不是干净机房基准。

| 场景 | 注册 | 心跳并发 | 批量上传 | 延迟与对账 |
|---|---|---|---|---|
| **3000 台**（150 家庭，每台 3 批 × 30 行 = 9000 批 / 27 万行） | 3000/3000 成功，0 重试 | 3000/3000 成功，0 失败 | **9000/9000 批入库，0 重试**，实测约 278.7 批/秒（8361.9 行/秒） | 心跳 p95 286.7ms / 最大 366.5ms；上传最大延迟 1032ms；DB 批次=9000=计数器、DB 行=270000=期望=表计数器、重复重放 0 新增 |
| **5000 台**（250 家庭，每台 2 批 × 25 行 = 10000 批 / 25 万行） | 5000/5000 成功，0 重试 | 5000/5000 成功，0 失败 | **10000/10000 批入库，0 重试**，实测约 271.7 批/秒（6792.3 行/秒） | 心跳 p95 288.8ms / 最大 404.0ms；上传最大延迟 1294ms；全部计数器与真实 `COUNT(*)` 对账一致，重复重放 0 新增 |
| **小容量池过载背压**（服务端 `workers=8, queue=16`，200 路大请求同时打爆，首轮禁止重试） | — | — | 首轮服务端返回 **162 个 HTTP 503 + 34 个 200**（拒绝而非崩溃） | 第二轮允许重试（最多 8 次）：**200/200 全部成功**，首轮已入库的 34 批全部按幂等去重，最终 DB 200 批 / 30,000 行与计数缓存完全一致 |

**按稳态需求核对余量**：3000 台家庭设备按默认心跳 60s、同步间隔 600s 计算，考虑 ±20% 抖动后平均只需约 **50 次心跳/秒 + 5 批/秒**；即便全部 3000 台挤在同一分钟内各传 1 批（500 行/批），平均也仅约 **50 批/秒（2.5 万行/秒）**。上述最低实测吞吐已高于稳态均值一个数量级以上，且客户端自带抖动与退避，断网恢复不会形成齐步冲击。

**长尾稳定性改进对照**（同机同参数对比初版多写线程直写）：改为单写者分组提交后，消除了写锁排队雪崩——同一压测下批次上传最大延迟从 **4380ms 降到 323ms 量级**，p99 从 **1354ms 降到约 300ms 量级**（不同背景负载轮次间会有波动，趋势一致：尾部毛刺大幅收敛）。

### 2.4 自动化测试覆盖

`tests/test_center_scale.py` 包含专项并发与可靠性测试，与原有测试合计 **264 项全部通过**，覆盖：
- 重叠行/不同 `batch_id` 与重复批次下计数器精确且重启不丢；
- 24 路并发抢 1 个配对码恰好 1 个成功；30 路并发同 `batch_id` 全部 200 且只入库 1 次；
- Gzip 炸弹与超行数批次拒绝且 0 部分写入；
- 工作池占满时立即 503 + `Retry-After`，释放后恢复 200；
- 未知配对码爆破触发 429，而 130 个同 NAT 合法码全部注册成功；
- 设备暂停/恢复/密钥轮换；配置版本差量下发与客户端钳制防篡改；
- 命令家庭广播、租约超时重投、ACK 幂等与结果回执；
- 分组提交 `SAVEPOINT` 隔离部分失败任务（同组正常任务提交、失败任务已执行 INSERT 被回滚）；
- 真实过载突发（不预占信号量）后重试恢复且计数与 DB 精确一致；
- 旧版 MVP 数据库启动自动迁移并回填计数缓存。

## 3. 单独启动与参数调优

```bash
python3 server/center_server.py serve --host 127.0.0.1 --port 8787 \
  --data-dir server/data --admin-token '换成强随机令牌' \
  --max-workers 64 --max-queue 256 \
  --group-commit-size 32 --group-commit-window-ms 4 \
  --max-uncompressed-mb 32 --command-lease-s 120
```

- 省略 `--admin-token` 时自动生成并写入 `<data-dir>/admin_token`（`0600`）。默认只绑 `127.0.0.1`；非回环绑定要求 admin token ≥16 字符，否则拒绝启动。
- 参数说明：
  - `--max-workers`（默认 64，环境变量 `PINEAMETER_CENTER_WORKERS`）：处理 HTTP 请求与行序列化的有界工作线程数；
  - `--max-queue`（默认 256，`PINEAMETER_CENTER_QUEUE`）：允许同时排队的请求数上限（与工作线程数一起决定准入信号量容量，超出立即 503）；
  - `--group-commit-size` / `--group-commit-window-ms`：单写者合并提交的最大任务数与最大攒批窗口（窗口设 0 表示不人为等待、拿到多少立即提交）；
  - `--no-batch-archive`：关闭 `<data-dir>/batches/` 原始 gzip 批次文件归档（**数据仍完整写入 SQLite**；超大规模长期运行时避免产生数千万小文件导致 inode/目录膨胀，建议关闭或外接对象存储）；
  - `--max-uncompressed-mb`：解压后体积硬上限；`--command-lease-s`：命令未 ACK 租约秒数。

## 4. 管理 API 一览

管理端接口均需请求头 `X-Admin-Token: <token>`（或 `Authorization: Bearer <token>`）。

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/admin/households` | 创建家庭/成员文字档案（不含人脸特征） |
| GET | `/api/admin/households` | 家庭列表（含各自覆盖配置） |
| POST | `/api/admin/pairing-codes` | 生成单个一次性配对码（`household_id`, `ttl_s`） |
| POST | `/api/admin/pairing-codes/batch` | **批量**生成配对码（`household_id`, `count` 1~10000, `ttl_s`） |
| GET | `/api/admin/summary` | 快速聚合卡片数据（在线/离线/暂停、累计批次/行、近 60s 速率、P95、最近 20 批次、配置家庭下拉） |
| GET | `/api/admin/devices` | 分页筛选设备：`page`, `page_size`(≤200), `q`, `status`(online/offline/suspended/active), `household_id`；不含 `secret_hash` |
| GET | `/api/admin/overview` | 兼容旧版的概览；支持 `device_uid` / `device_id` / `status` / `limit` / `offset` 过滤（`verify_cloud_sync.py` 已使用轻量过滤） |
| GET | `/api/admin/batches` | 最近批次列表（支持 `device_id`, `household_id`, `limit`, `offset`） |
| POST | `/api/admin/devices/manage` | 设备生命周期：`{"device_id":"...","action":"suspend"|"activate"|"rotate_secret"}`（轮换返回新 `device_secret` 仅此一次） |
| POST | `/api/admin/config` | 下发同步参数：`{"scope":"global"|"household","household_id":"...","config":{"heartbeat_interval_s":...,"sync_interval_s":...,"batch_max_rows":...,"lag_seconds":...}}`（`config_version` 自动递增） |
| POST | `/api/admin/commands` | 下发命令：传 `device_id` 给单台，或传 `household_id` 给家庭内全部在线注册设备**广播**（`type` 限 1-40 字母数字 `._-`） |
| GET | `/api/admin/commands` | 查询命令状态与执行回执（`device_id`, `household_id`, `status`, `limit`, `offset`） |
| GET | `/metrics` | Prometheus 文本格式指标（需 admin token）：请求状态类计数、批次/行/字节累计、重复批次、限流 429 与背压 503 计数、活跃线程与容量、写队列深度、近 60s 入库速率、批次耗时 p50/p95/p99、在线/离线/暂停设备数 |

设备端接口：

| 方法 | 路径 | 鉴权 | 用途 |
|---|---|---|---|
| POST | `/v1/device/enroll` | 一次性配对码（错误码尝试受 IP 防爆破限流） | 换取 `device_id` + `device_secret`（secret 仅此一次返回） |
| GET | `/v1/device/config` | `X-Device-Id` + Bearer secret | 拉取完整配置（含 `config_version`） |
| POST | `/v1/device/heartbeat` | `X-Device-Id` + Bearer secret | 心跳；携带 `config_version` 且与当前一致时不回传 `config`，不一致或未携带则附带 `config`；同时返回租约内待执行 `commands` |
| POST | `/v1/device/batches` | `X-Device-Id` + Bearer secret | 上传 JSON 或 gzip JSON 批次；返回 `duplicate`、`accepted_rows` |
| POST | `/v1/device/commands/ack` | `X-Device-Id` + Bearer secret | 确认命令（幂等，可带 `result` 对象回执） |

## 5. 管理网页（`/`）

浏览器打开 `http://<host>:8787/`，输入 admin token（保存在当前浏览器 localStorage）后：
- 顶部卡片显示在线/离线/暂停设备数、累计批次、累计入库行、近 60 秒入库行、批次 P95 与活跃线程；
- 设备表支持关键词、状态、家庭筛选与**服务端分页**，每行可直接点「暂停/恢复」「命令」「轮换密钥」（轮换后的新密钥弹窗只显示一次）；
- 「全局 / 家庭采集节奏下发」表单可直接修改心跳间隔、同步间隔、每批行数与封口延迟并下发，设备下次心跳自动热生效；
- 下方显示最近 20 条批次明细，默认每 5 秒自动刷新（可勾选关闭）。

## 6. 板端配置与上真板接入

### 6.1 板端 `cloud` 配置段

```json
"cloud": {
  "enabled": true,
  "base_url": "https://center.example.com:8787",
  "device_id": "dev_xxxxxxxxxxxx",
  "device_secret": "注册返回的密钥",
  "heartbeat_interval_s": 60,
  "sync_interval_s": 600,
  "batch_max_rows": 500,
  "lag_seconds": 30,
  "max_backoff_s": 300,
  "jitter_ratio": 0.2,
  "max_batches_per_cycle": 20,
  "sync_time_budget_s": 20
}
```

- 后四项为可选调度参数（有默认值），也可通过服务端 `/api/admin/config` 下发覆盖前四项（间隔与行数会在板端再次做安全钳制）。
- 支持环境变量注入密钥与地址：`PINEAMETER_CLOUD_BASE_URL`、`PINEAMETER_DEVICE_ID`、`PINEAMETER_DEVICE_SECRET`（优先级高于配置文件里的 `cloud` 段；注意要注入到 App 启动环境）。
- 板端 App 启动且 `cloud.enabled=true` 时自动拉起 `cloud-sync` 后台线程运行 `CloudSyncAgent.run_forever`；停止 App 时通过 `stop_event` 干净退出。手动单次同步调试：

```bash
python3 -m board.src.cloud_sync --db /root/tv_ratings/data/ratings.db \
  --base-url https://center.example.com:8787 --device-id dev_xxx --device-secret '密钥' --once --lag-seconds 30
```

### 6.2 上真板子三步联调

前提：中心服务已在一台服务器/Mac 上启动并与板子网络互通，板端已能本地测量。

```bash
# 1. 启动中心服务（局域网直连调试；生产请放 HTTPS 反向代理后）
python3 server/center_server.py serve --host 0.0.0.0 --port 8787 \
  --data-dir ./center-data --admin-token '请换成强随机管理令牌'

# 2. 一键建家庭/配对码/注册，并经 SSH 合并写入板端 /root/tv_ratings/settings.json（0600）
#    管理令牌也可用环境变量 PINEAMETER_CENTER_ADMIN_TOKEN；--ssh-host 使用系统 ssh BatchMode，需先配好免密密钥
python3 scripts/cloud_onboard.py \
  --base-url http://<中心服务IP>:8787 --admin-token '请换成强随机管理令牌' \
  --ssh-host root@<板子IP> --device-uid pinea-demo-01 \
  --household-name '示例家庭' --location '客厅' \
  --heartbeat-interval-s 10 --sync-interval-s 15 --lag-seconds 3

# 只生成配置不碰板（或 SSH 暂不可达时手动 scp 合并）：
#   加 --out-config ./cloud_settings.json 生成 0600 本地文件后自行合并到板端 settings.json 的 cloud 段
# 不带 --ssh-host 且不带 --out-config 时，脚本直接把云配置打印到终端供手动写入。

# 3. 在 Mac 上验证真机心跳、批次和数据到达（自动按 device_uid 轻量过滤查询）
python3 scripts/verify_cloud_sync.py \
  --base-url http://127.0.0.1:8787 --admin-token '请换成强随机管理令牌' \
  --device-uid pinea-demo-01 --timeout 90
```

- 已有家庭时把 `--household-name` 换成 `--household-id hh_xxxxxxxx`；板端本地构建新版包：`python3 scripts/build_bundle.py --out dist/board_app`。
- `cloud_onboard.py` 通过合并方式写入 `settings.json` 的 `cloud` 段，不会覆盖板端其它已有设置（如静音线阈值）。

### 6.3 断网/重启演练

1. 停掉中心服务或断开板子 Wi-Fi，板子继续采集并写入本地 SQLite；
2. 恢复网络后：客户端按指数退避 + 抖动自动重连，`cloud_sync_pending` 里持久化的待发批次用**同一个 `batch_id`** 重发；
3. 中心服务恢复后通过 `verify_cloud_sync.py` 验证：批次与记录数继续增长，`batches` 表中同一 `(device_id, batch_id)` 只有一条，`row_counts` 与实际 `COUNT(*)` 一致。

## 7. 同步语义、数据保留与生产部署建议

### 7.1 数据一致性与存储语义

- **封口延迟**：`viewer_seconds` 只上传 `ts_sec <= now - lag_seconds` 的行，避免实时秒桶未写完就上传；分段只传 `end_ts_ms` 非空的已结束段；`model_calls_audit` 按自增 `id` 游标。
- **批次幂等与行幂等**：批次按 `(device_id, batch_id)` 主键去重（`batch_id` 在同一设备内唯一）；行按 `(device_id, table_name, row_key)` 主键使用 `INSERT OR IGNORE` **首见保留**——即使客户端因为游标重置在不同 `batch_id` 里重复发送同一行，行计数缓存也不会虚增（始终等于表中真实行数）。`accepted_rows` 字段表示本批收到并接受的行对象数，与 `duplicate` 标志配合可用于客户端确认。
- **服务端持久化**：数据写入 `<data-dir>/center.db`（WAL 模式）；`COMMIT` 成功后 `store_batch` 才返回 `200 OK`。若启用批次归档，另存 `<data-dir>/batches/<device_id>/<batch_id>.json.gz` 作为审计副本。
- **计数器维护注意**：`device_counters` / `table_counters` / `server_counters` 由写入事务增量维护。若运维人员**手工直接 SQL 删除** `records` 或 `batches` 行，缓存计数不会自动跟着减——请在停机维护后重新初始化计数或重启前通过脚本按 `COUNT(*)` 校准（如需定期清理历史数据，建议配套写归档脚本同时重算 `row_count`）。

### 7.2 规模边界与后续扩展

- **当前定位**：单机单进程中心服务面向**几千台级**设备并发上报做了工程加固（有界资源、背压、单写者分组提交、O(1) 计数与分页）。尚未实现多角色账号权限、OIDC/SSO 登录、OTA 固件升级与多机分片集群。
- **数据库演进**：存储读写均收敛在 `CenterApp` 方法内，写事务统一由 `_tx(conn)` 在单写线程中执行；若设备规模进一步达到数万级或单机磁盘吞吐触顶，可沿用同一 HTTP/队列/背压骨架，把 `_tx` 的 SQL 存储层替换为 PostgreSQL（主库写入 + 连接池），无需改动设备端协议。
- **正式部署建议**：
  - 使用 HTTPS 反向代理（Nginx/Caddy）终结 TLS，`proxy_set_header X-Forwarded-For $remote_addr`（如需按真实客户端 IP 做注册防爆破，可在反代后读取可信来源的该头——当前默认取直接对端 IP，反代部署时所有请求对端都是反代 IP，因此防爆破只针对暴力猜码且允许一定 NAT 冗余，建议反代同时配置 `limit_req` 按真实 IP 限流）；
  - 限制 `/api/admin/*` 和 `/metrics` 的网络来源（仅运维网段/VPN 可达），仅把 `/v1/device/*` 与 `/api/health` 暴露给设备；
  - 定期用 SQLite `.backup` 或 `VACUUM INTO` 做在线一致性备份；开启磁盘容量监控（`pineameter_center_write_queue_depth`、`pineameter_center_busy_rejected_total`、`pineameter_center_rate_limited_total` 突增时告警）；
  - 为每个家庭建立知情同意与数据留存授权记录。
