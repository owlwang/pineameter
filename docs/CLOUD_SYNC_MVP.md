# 云同步 MVP（中心服务 + 板端同步代理）

这是多设备/多家庭管理的 MVP：松果盒子本地继续自治采集和写 SQLite，后台同步线程把已封口的数据批量上传到中心服务；中心服务保存家庭/成员/设备台账、心跳、批次文件与可查询的行记录，并提供一个极简管理页。`cloud.enabled=false` 时完全不影响现有本地功能。

## 架构

```text
板端（或模拟设备）
  ratings.db（已有 viewer_seconds / sessions / playback_segments / model_calls_audit）
     ├─ CloudSyncAgent（board/src/cloud_sync.py）：游标增量 + gzip JSON 批量上传 + 心跳
     │        HTTPS 外连（每设备独立 secret）
     ▼
中心服务（server/center_server.py，stdlib + SQLite + 本地批次文件目录）
  ├─ 家庭/成员台账（households）
  ├─ 配对码/设备注册（pairing_codes / devices，设备 secret 只存 sha256）
  ├─ 心跳 + 配置 + 命令队列（heartbeat / config / commands）
  ├─ 批次（batches）+ 可幂等 upsert 的行（records，按 device+table+row_key 唯一）
  └─ 极简管理页 `/`（输入 admin token 查看设备/家庭/最近批次/行统计）
```

## 本地跑通（不需要板子）

### 1. 直接跑模拟设备闭环

```bash
python3 scripts/simulate_sync.py
```

脚本会在临时目录启动一个中心服务，自动完成：创建家庭 → 生成一次性配对码 → 注册模拟设备 → 生成本地 SQLite 示例数据 → 心跳 + 首次批量上传 → 追加 1 条增量再上传 → 打印服务端概览并断言记录数正确。

### 1.1 单步骤工具脚本

- `scripts/cloud_onboard.py`：建家庭/配对码/注册设备，生成云配置 JSON（0600），可选通过 SSH 合并写入板端 `/root/tv_ratings/settings.json`；
- `scripts/verify_cloud_sync.py`：在 Mac/运维机上轮询中心服务，验证目标设备心跳在线、批次数与记录数达标。

### 2. 单独启动中心服务

```bash
python3 server/center_server.py serve --host 127.0.0.1 --port 8787 \
  --data-dir server/data --admin-token '换成强随机令牌'
```

- 省略 `--admin-token` 时会自动生成并写入 `server/data/admin_token`（0600），启动日志会打印文件位置。
- 浏览器打开 `http://127.0.0.1:8787/`，输入 admin token 即可看设备在线/心跳、家庭、最近批次与行统计。
- 默认仅绑定 `127.0.0.1`；正式部署请在反向代理（Caddy/Nginx）后启用 HTTPS，并给 admin 端点配置强令牌。

### 3. 管理 API 快速调用

```bash
BASE=http://127.0.0.1:8787
ADMIN='你的-admin-token'

# 建家庭（成员仅文字标签，不含人脸特征）
curl -s -X POST "$BASE/api/admin/households" -H "X-Admin-Token: $ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"1号家庭","location":"北京·客厅","members":[{"member_id":"M1","label":"本人","age_band":"25-34","gender":"男"}]}'

# 给家庭生成一次性配对码（默认 24h 有效）
curl -s -X POST "$BASE/api/admin/pairing-codes" -H "X-Admin-Token: $ADMIN" -H 'Content-Type: application/json' \
  -d '{"household_id":"hh_xxxx"}'

# 设备端用配对码注册，换取 device_id + device_secret（只返回一次，请存 0600 文件）
curl -s -X POST "$BASE/v1/device/enroll" -H 'Content-Type: application/json' \
  -d '{"pairing_code":"ABCD2345","device_uid":"pinea-sn-001","app_version":"0.1.0","firmware":"1.1.14"}'

# 查看概览
curl -s "$BASE/api/admin/overview" -H "X-Admin-Token: $ADMIN"
```

可选：创建下行命令（心跳时随响应下发，设备可 ACK）：

```bash
curl -s -X POST "$BASE/api/admin/commands" -H "X-Admin-Token: $ADMIN" -H 'Content-Type: application/json' \
  -d '{"device_id":"dev_xxxx","type":"set_profile","payload":{"profile":"ad_focus"}}'
```

## 板端接入

1. 设备注册拿到 `device_id` / `device_secret` 后，把密钥保存在板端 `0600` 权限的本地文件或本地 `settings.json`（不要进 Git、不要发聊天）。
2. 在板端配置里启用 `cloud` 段（示例模板已加在 `configs/settings.example.json`，默认 `enabled: false`）：

```json
"cloud": {
  "enabled": true,
  "base_url": "https://center.example.com:8787",
  "device_id": "dev_xxxxxxxxxxxx",
  "device_secret": "注册返回的密钥",
  "heartbeat_interval_s": 60,
  "sync_interval_s": 600,
  "batch_max_rows": 500,
  "lag_seconds": 30
}
```

也支持环境变量覆盖（避免把密钥写进配置文件）：`PINEAMETER_CLOUD_BASE_URL`、`PINEAMETER_DEVICE_ID`、`PINEAMETER_DEVICE_SECRET`。

3. 启动板端 App 后 `RuntimeEngine` 会自动启动 `cloud-sync` 后台线程；停止 App 时会自动退出该线程。单次手动同步也可以直接用 CLI：

```bash
python3 -m board.src.cloud_sync --db /root/tv_ratings/data/ratings.db \
  --base-url https://center.example.com:8787 --device-id dev_xxx --device-secret '密钥' --once --lag-seconds 30
```

## 上真板子接入步骤（完整流程）

前提：中心服务已在一台 Mac/服务器上启动，板子与它网络互通；板端已经跑通本地采集（`tv_ratings` App）。

### 第 1 步：启动中心服务（开发联调可用局域网 HTTP）

```bash
# Mac 上先看本机局域网 IP（示例 192.168.30.20）
ipconfig getifaddr en0

# 绑定 0.0.0.0 让同一 Wi-Fi 的板子可访问；非回环绑定需要 >=16 字符 admin token
python3 server/center_server.py serve --host 0.0.0.0 --port 8787 \
  --data-dir server/data --admin-token 'change-me-strong-token-2026'
```

记下 `http://<Mac局域网IP>:8787` 作为下面脚本的 `--base-url`。正式部署不要直接暴露 HTTP：用 Caddy/Nginx 做 HTTPS 反向代理并限制管理页访问来源。

### 第 2 步：构建包含云同步的新板端包

```bash
python3 scripts/build_bundle.py --out dist/board_app
```

然后通过你现有的上板方式运行它：在上位机 Web 后台（`scripts/host_control.py serve`）点击「启动 App」，或使用官方 `cli.py run dist/board_app/main.py` 推送到板子运行（App id 仍为 `tv_ratings`）。板子上的 `RuntimeEngine` 只有在 `/root/tv_ratings/settings.json` 里 `cloud.enabled=true` 时才启动同步线程。

### 第 3 步：一键注册设备并写入板端配置

在 Mac 终端（能 SSH 登录板子）执行：

```bash
export PINEAMETER_CENTER_ADMIN_TOKEN='change-me-strong-token-2026'

# 新建家庭 + 配对码 + 注册设备 + 把 cloud 配置合并写入板端 /root/tv_ratings/settings.json (0600)
python3 scripts/cloud_onboard.py \
  --base-url http://192.168.30.20:8787 \
  --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" \
  --household-name "1号家庭" --location "北京·客厅" \
  --device-uid pinea-sn-001 \
  --ssh-host root@192.168.30.239
```

- 已有家庭时把 `--household-name` 换成 `--household-id hh_xxxxxxxx`；
- 如果板子 SSH 暂时不通，先加 `--out-config private-notes/cloud_settings.json` 在本地生成 0600 配置，再手动 `scp` 合并到板端 `/root/tv_ratings/settings.json`（保留文件原有其它配置，只加/改 `cloud` 段）；
- 联调想快点看到效果时可以加短间隔参数：`--heartbeat-interval-s 10 --sync-interval-s 15 --lag-seconds 5`；生产建议默认 `60 / 600 / 30`；
- 设备注册返回的 `device_secret` 不会回显在终端（写入 0600 文件/板端 settings），**不要提交到 Git，也不要发到聊天群**；
- 板端 settings.json 合并示例：

```json
{
  "cloud": {
    "enabled": true,
    "base_url": "http://192.168.30.20:8787",
    "device_id": "dev_xxxxxxxxxxxx",
    "device_secret": "<注册返回的密钥>",
    "heartbeat_interval_s": 10,
    "sync_interval_s": 15,
    "batch_max_rows": 500,
    "lag_seconds": 5
  }
}
```

> 如果板端已有其它本地配置（如自定义静音阈值），`cloud_onboard.py --ssh-host` 是**合并**写入，不会覆盖其它字段。若你更愿意把密钥放环境变量，可只用 `PINEAMETER_CLOUD_BASE_URL / PINEAMETER_DEVICE_ID / PINEAMETER_DEVICE_SECRET`（注意：需通过启动环境注入，重启后仍在）。

### 第 4 步：启动板端 App

在板子首页打开「收视洞察」或在上位机 Web 后台点「启动 App」。启动后：
- `cloud-sync` 后台线程会立即发一次心跳，并立刻做首轮同步（之后按 `heartbeat_interval_s` / `sync_interval_s` 周期执行）；
- 中心服务概览/管理页 `http://<MacIP>:8787/` 输入 admin token 应能看到该设备 `在线`、批次数 ≥1、记录数增长。

### 第 5 步：联调验证脚本（Mac 上执行）

```bash
python3 scripts/verify_cloud_sync.py \
  --base-url http://192.168.30.20:8787 \
  --admin-token "$PINEAMETER_CENTER_ADMIN_TOKEN" \
  --device-uid pinea-sn-001 --timeout 120 --interval 3
```

看到 `[PASS] device=dev_xxx ... last_seen_age_s=.. batches=>=1 rows=>=1` 即说明「注册 → 心跳 → 批量上传 → 服务端入库」全链路通了。可用 `--json` 给脚本/CI 解析；也可以用 `--device-id dev_xxx` 直接按设备号查。

### 第 6 步：断网/重启重试演练（建议上板必做）

1. 停掉中心服务（或断开板子 Wi-Fi），让板子继续采集，本地 SQLite 正常增长；
2. 重新启动中心服务/恢复 Wi-Fi，等待下一个同步周期（联调可用 15 秒间隔）或重启板端 App；
3. 再跑 `verify_cloud_sync.py`：设备应重新在线、记录行数继续增加，且中心服务 `batches` 中同批不会重复计数；
4. 查看中心概览中设备 `last_stats.pending` 会反映本地还剩多少未同步行，清零即表示追赶完成。

板端单次手动同步调试（在板子上执行，需有源码目录时）：

```bash
python3 -m board.src.cloud_sync --db /root/tv_ratings/data/ratings.db \
  --base-url http://192.168.30.20:8787 --device-id dev_xxx --device-secret '密钥' \
  --once --lag-seconds 5
```

### 常见问题
- **板子连不上中心服务**：确认 Mac 防火墙允许 8787、板子与 Mac 同一 Wi-Fi、`--base-url` 用 Mac 的局域网 IP 而非 `127.0.0.1`；板子上可用 `curl http://<MacIP>:8787/api/health` 验证。
- **中心服务启动失败**：`--host 0.0.0.0` 时 admin token 至少 16 字符；检查端口占用；数据目录权限。
- **`verify_cloud_sync.py` 一直 waiting**：先看板端是否启用了 `cloud.enabled` 并加载了新 bundle；确认 settings.json 权限/内容；看中心服务日志与管理页设备列表；可先把 `sync_interval_s` 调到 15 秒缩短等待。
- **时间不对**：板子没联网校时会导致秒级时间偏移；上板前确认 NTP/系统时间准确。

## 同步语义（MVP）

- **本地优先**：同步只读本地 SQLite，不阻塞采集；未同步数据留在本地，游标存在 `cloud_sync_state` 表里。
- **只同步已封口数据**：`viewer_seconds` 只上传 `ts_sec <= now - lag_seconds` 的行（避免把进行中的实时秒值传上网）；分段只传已结束（`end_ts_ms` 非空）的记录；`model_calls_audit` 按自增 id 增量。
- **gzip 批量 + 幂等 + 同 batch_id 重试**：请求头 `Content-Encoding: gzip`；每批带 `batch_id` 与 `device_id`，服务端按 `(device_id, batch_id)` 去重并按 `(device_id, table_name, row_key)` upsert 行。板端在**发请求前**先把待发批次写入本地 `cloud_sync_pending` 表（含同一 `batch_id`、payload、游标）；请求失败、响应丢失或进程重启后，下一轮都会用**同一个 batch_id** 重发，服务端返回 duplicate=true 且不会多算批次/行；只有收到确认后才推进 `cloud_sync_state` 游标并清除 pending。
- **心跳与命令**：每 60 秒 `POST /v1/device/heartbeat`，上报 `pending` 队列计数与运行统计；响应里的 `config_version` / `commands` 可被主循环读取并按 `POST /v1/device/commands/ack` 确认。
- **服务端存储**：元数据与索引行在 `data_dir/center.db`，原始批次不可变文件保存在 `data_dir/batches/<device_id>/<batch_id>.json.gz`。

## API 一览

| 方法 | 路径 | 鉴权 | 用途 |
|---|---|---|---|
| POST | `/api/admin/households` | admin token | 创建家庭/成员文字档案 |
| POST | `/api/admin/pairing-codes` | admin token | 生成一次性配对码 |
| POST | `/api/admin/commands` | admin token | 给设备下发命令 |
| GET | `/api/admin/overview` | admin token | 设备/家庭/批次/行统计 |
| POST | `/v1/device/enroll` | pairing code | 设备注册换取 device_secret |
| GET | `/v1/device/config` | device Bearer | 拉取家庭/成员与同步配置 |
| POST | `/v1/device/heartbeat` | device Bearer | 心跳 + 取待执行命令 |
| POST | `/v1/device/batches` | device Bearer | 上传 gzip JSON 批次 |
| POST | `/v1/device/commands/ack` | device Bearer | 确认命令已执行 |

## 已知边界 / 下一步

- 批次重试已用本地 `cloud_sync_pending` 持久化：同一 pending 批次重发时沿用同一 `batch_id`，已由测试覆盖（服务端已接受但响应丢失场景不会产生重复批次）。
- 尚未做远程配置热更新、OTA 升级、模型/第三方识台密钥网关、多角色权限与告警；这些是下一阶段内容。
- 正式部署请用 HTTPS，限制管理页访问来源，并给每个家庭建立同意/隐私授权记录。
