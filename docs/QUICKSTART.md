# 快速上手（Quickstart）

本文面向第一次拿到本仓库代码的开发者与部署者。所有路径均为相对于仓库根目录的相对路径，或使用通用占位符；请勿把个人电脑的绝对路径、密码或 API Key 提交进仓库。

## 系统数据流一览

![PineaMeter 系统架构与数据流](assets/architecture_flowchart.png)

系统分为 **1. 松果派固件**（`board/`，板端采集、NPU 感知、MiniCPM 复核与调参、本地 SQLite 落库）、**2. 上位机**（`scripts/host_control.py serve` 启动的上位机 Web 后台，局域网连单台松果派做建档、标定与回放）和 **3. 数据大屏**（`server/center_server.py`，汇总多台云同步数据并提供 `/analytics` 全局大屏、`/households` 画像与 `/report` 汇报）三部分。云同步只上传结构化指标，不上传图片、录音与人脸特征向量。

## 1. 准备环境

### 1.1 桌面开发与单元测试

需要 Python 3.11 或更高版本：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python3 -m pytest -q
```

所有单元测试默认离线运行（网络请求使用假传输层或本地模拟），不要求插开发板，也不要求真实 API Key。代码对板端 `maix` 包采用惰性导入，因此在普通电脑操作系统上即可直接导入和测试 `board/src` 下的业务逻辑。

### 1.2 准备官方开发包（仅上板/远程控制时需要）

远程 SSH 启动板端 App、同步设备配置等脚本依赖松果官方开发包中的 `maixpy_skill` 工具。请自行通过官方渠道获取开发包，放到：

```text
vendor/pineacam-devkit/
```

或者指定环境变量（推荐放在自己方便的位置）：

```bash
export PINEACAM_DEVKIT_ROOT=/path/to/your/pineacam-devkit
```

`vendor/` 已在 `.gitignore` 中忽略。首次使用前请确认开发板已完成官方系统升级与网络配对，并配置好 SSH 登录（密钥或交互密码）。SSH 专用密钥请放在 `~/.ssh/` 下，切勿复制进本仓库。

## 2. 配置参数与密钥

### 2.1 运行参数

默认参数来自 `configs/settings.example.json`（纯示例参数，可直接入库），代码通过 `board.src.config.load_settings(override_path=...)` 在默认值上深度合并你的本地覆盖文件。本地覆盖文件可保存为 `configs/settings.local.json`（已 gitignore）。

关键配置组：
- `camera`：采集分辨率、帧率等。
- `audio`：采样率、环形缓冲时长、`silence_rms_threshold`（声音判活静音电平阈值）、静音判定时长。请按入户现场底噪标定静音线，避免正常电视声被误判静音。
- `sampling`：固定档位的本地采样间隔（常规 `interval_normal_s`、广告重点 `interval_ad_focus_s`、省电 `interval_eco_s`）。
- `supervisor` / `vlm`：MiniCPM5 智能大脑与 MiniCPM-V 复核间隔范围、驻留门控参数。

### 2.2 模型 API Key（MAP Key）与第三方凭据

- 板端个人 Key 建议通过官方/仓库脚本在交互终端输入（不回显），以 `0600` 权限写到板端 tmpfs（如 `/run/tv_ratings/key`）或板端本地受保护文件（如 `/root/tv_ratings/secrets.json`）。
- 也可以参考 `scripts/setup_secrets.py` 的本地原子写入与字段校验逻辑管理凭据。
- 注意：写入 tmpfs 的 Key 在板子重启后会失效，需要重新注入或配置持久化 `secrets.json`。切勿把 Key 写进 `settings.example.json` 或任何 `.py` 源码。

## 3. 构建并启动

### 3.1 构建板端 App 包

```bash
python3 scripts/build_bundle.py --out dist/board_app
```

产物固定为三个文件：`main.py`（打包合并后的自包含入口）、`app.yaml`、`icon.png`。打包器内置了密钥模式检查（`build_bundle.py`），包含私钥块或可疑 `sk-` 字面量会直接报错拒绝打包。

### 3.2 上板运行

- **板子本地启动**：将安装包部署为板端应用后，在板子首页点击「收视洞察」图标启动（应用 id 见 `board/assets/app_template.yaml` / `scripts/build_bundle.py` 中的 `APP_ID`，默认 `tv_ratings`）。脱离 Mac 也可独立运行。
- **通过官方 `cli.py` 或 `scripts/board_tool.py` 启动**：开发包就位后可使用官方 `cli.py run` 方式运行。

### 3.3 启动上位机 Web 后台（完整 Web 工作台）

```bash
python3 scripts/host_control.py serve --host 127.0.0.1 --port 8890
```

然后在浏览器打开 `http://127.0.0.1:8890`（默认仅绑定本机回环地址，局域网其它机器无法访问；绑定非回环需配访问令牌，见 3.4）。功能包括：
- 查看与连接目标下位机、自动搜索局域网内松果设备、失联自动找回；
- 远程启动/停止板端 App、切档位、暂停、导出报告；
- 查看五张核心指标卡（正在收看频道、在场人数、面向屏幕、观看距离、声音判活）与三栏实时画面；
- 客户（家庭）与设备台账管理、成员人脸本地录入、观看距离卷尺标定；
- MiniCPM 智能问答、MiniCPM5 主动调参状态与贡献度离线回放对比。

### 3.4 局域网访问与访问令牌（默认安全）

- **板端 Web 默认只绑 `127.0.0.1`**（仅板子本机回环可访问），避免同一 Wi-Fi 下未授权设备拉取实时画面或调用控制接口。
- 如需手机或电脑在同一 Wi-Fi 打开 `http://<板子IP>:8790/`：
  1. 在本地覆盖配置（如 `configs/settings.local.json`）的 `toolsd` 中设置 `"host": "0.0.0.0"`；
  2. 配置至少 16 个字符的访问令牌：`"auth_token": "把这里换成你的强随机令牌"`，或设置环境变量 `PINEAMETER_WEB_TOKEN` / `TV_RATINGS_WEB_TOKEN`；
  3. 未配置令牌（或令牌短于 16 字符）时，板端 Web 会拒绝在非回环地址启动并给出明确报错；
  4. 浏览器打开页面后，若接口返回 401 会提示输入访问令牌并保存在浏览器 localStorage；也可直接访问 `http://<板子IP>:8790/?token=<令牌>`。所有 `/api/*` 请求需要 `Authorization: Bearer <令牌>`（`<img>` 图片请求自动改用 `?token=`）；仅公开健康检查 `/api/health` 供设备发现使用。
- **上位机 Web 后台**：默认只绑 `127.0.0.1`。通过它启动板端 App 时，会通过板端 tmpfs override 自动生成一次性随机令牌并让板端 Web 绑定 `0.0.0.0`，由上位机 Web 后台携带令牌代理访问，无需手工配置。若用 `python3 scripts/host_control.py serve --host 0.0.0.0` 把上位机 Web 后台暴露到局域网，必须同时提供 `--auth-token <令牌>`（或环境变量 `PINEAMETER_HOST_TOKEN`，≥16 字符），否则拒绝启动；上位机 Web 后台 API 同样校验令牌（页面 401 时会提示输入）。

### 3.5 本地跑通云同步（模拟设备）

```bash
# 不需要板子：自动启动临时中心服务并模拟一台设备完成注册/心跳/批量上传/增量同步
python3 scripts/simulate_sync.py

# 单独启动中心服务（管理页 http://127.0.0.1:8787/，输入 admin token）
python3 server/center_server.py serve --host 127.0.0.1 --port 8787 --data-dir server/data --admin-token 'change-me-strong-token'
```

板端启用云同步时，在本地 `settings.local.json` 增加 `cloud` 配置（默认 `enabled: false`），或设置环境变量 `PINEAMETER_CLOUD_BASE_URL` / `PINEAMETER_DEVICE_ID` / `PINEAMETER_DEVICE_SECRET`。真机接入用 `scripts/cloud_onboard.py` 注册并写配置，再在 Mac 上用 `scripts/verify_cloud_sync.py` 轮询验证心跳与批次入库；完整 API、安全、重试语义和上板步骤见 [云同步与中心服务文档](CLOUD_SYNC_MVP.md)。

### 3.6 USB Type-C 直连（无路由器 / 无 Wi-Fi 时连板子）

用支持数据传输的 Type-C 线直连电脑和板子（板子默认开启 NCM/RNDIS USB 网卡）。在仓库目录运行只读发现脚本，拿到板子 IP 后按提示做 SSH 本地端口转发，浏览器打开 `http://127.0.0.1:18790/`：

```bash
python3 scripts/ncm_discover.py
# 识别到 SSH 后执行它打印的隧道命令（形如 ssh -N -L 18790:127.0.0.1:8790 root@<板子IP>）
```

这样即使板端 Web 保持默认的 `127.0.0.1` 绑定，也能安全打开后台，不必把 Web 暴露到局域网。详细排障见 [NCM_DIRECT.md](./NCM_DIRECT.md)。

## 4. 首次使用建议流程

1. **摆位**：盒子固定在电视旁，镜头尽量覆盖主要座位区域，首次摆好后不再随意移动。
2. **建档（可选）**：后台「客户与设备」新建家庭档案并登记松果设备 IPv4 地址，点击「设为当前」。
3. **录人脸（可选）**：后台「成员录入」让一位成员正对镜头录入（仅存板端本地 0600）。不录入也可正常测人数和距离。
4. **标定距离**：用卷尺量中心点实际距离（米）输入并点「标定中心距离」。
5. **测量**：点启动测量。日常看首屏五张 KPI 卡与下方主动调参日志。
6. **导出与收尾**：
   - 「导出报告」或屏幕「导出CSV」将 `viewer_seconds_*.csv` 与 `session_summary_*.json` 写入**板端** `exports/` 目录（位于数据库同级目录下），不会触发浏览器下载；需要时用 `scp root@<板子IP>:...` 拷回电脑。
   - 「导出对比结果 JSON」会直接下载到当前浏览器所在电脑。
   - 结束测量请点「结束测量 / 保存退出」或屏幕右上「退出」，让程序保存数据库并干净释放相机和麦克风。

## 5. 指标口径速查

- **在场人数**：当前镜头内可见人数。
- **面向屏幕（KPI）**：严格视线口径，只有视觉复核明确判定看向电视（`tv`）才计入；本地头朝向估算的 `tv_estimated` 在界面上显示为「估计看屏」，不混入严格 KPI。
- **观看距离**：单目深度估算值（非激光测距），卷尺标定后更准确。
- **声音判活**：被动麦克风测量电平与声音活动状态，盒子本身不播放任何声音。
- **MiniCPM 贡献度**：将同一批真实记录离线重放对比纯本地规则与融合 MiniCPM 标签的差异，用于衡量模型复核带来的标签明确率提升，不外推为所有家庭环境的固定准确率。

## 6. 隐私与安全清单

- 人脸特征仅存板端本地文件，不上传模型云端；送视觉模型的拼图由本地框选并压缩生成，对外分享截图请自行给人脸打码。
- 音频指纹频道识别会将音频片段发送至你配置的第三方识别服务接口；不配置该服务凭据时不会发起识别请求。
- 正式入户测量前请取得受访家庭告知与授权。
- 公开发布前请自行核查工作区与提交历史，确认未混入密钥、口令、个人电脑路径或内部资料；`secrets.json`、`settings.local.json` 等本地文件不要提交入库。
