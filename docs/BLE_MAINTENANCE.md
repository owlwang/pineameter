# BLE 5.4 + Web Bluetooth 现场运维工具（Wi-Fi 配网与设备检修）

本文说明 PineaMeter 的蓝牙现场运维能力：维护人员用手机或笔记本电脑打开一个网页，通过 **Web Bluetooth** 连接松果派板子的 BLE 5.4 广播，即可完成 **Wi-Fi 扫描与配网、实时状态查看、一键体检、脱敏日志读取与授权重启**。

适用场景：入户或门店批量部署后，设备还没有连上现场 Wi-Fi、连错了密码、IP 变动导致找不到设备、或者现场不方便接网线/USB 线时，维护人员无需知道设备 IP、无需和设备处在同一局域网、也无需拆机接串口，就能在几米蓝牙距离内完成配网与检修。

## 1. 架构与独立性

板端运维服务是一个独立的轻量守护进程（systemd 服务名 `pineameter-ble-maint.service`），**不依赖测量 App `tv_ratings` 是否在运行**：

- 测量 App 未启动、崩溃退出或卡在异常状态时，只要 Linux 和蓝牙服务还在运行，蓝牙运维通道依然可用；
- 运维守护进程只做 BLE 射频通信和只读状态/日志检查，以及维护人员显式下发的 Wi-Fi 配网指令。**不访问相机、显示器、麦克风、扬声器或 NPU**，不改动传感器 `.ini` 文件或 `/boot/configs`；
- 进程以 `Nice=5` 运行，日常只有低频状态缓存刷新，不与测量任务争抢 CPU 或内存；
- Wi-Fi 配网直接调用板端官方 MaixPy 接口 `maix.network.wifi.Wifi("wlan0")` 的 `connect()`，沿用官方写入 `/boot/wifi.ssid`、`/boot/wifi.pass` 与 `wpa_supplicant` 的完整路径和**连接失败自动回滚原 Wi-Fi** 保护，板端屏幕「设置」中的 Wi-Fi 状态保持一致。

### 为什么板端没有用 python-dbus

松果派原厂系统预装了 BlueZ 5.64（`bluetoothd`、`busctl`、`bluetoothctl`），但没有安装 Python 的 `dbus` / `pydbus` / `gi` 模块。为避免在入户设备上额外装包改系统依赖，仓库中的 `board/src/ble_gatt.py` 用 **Python 标准库直接实现了 D-Bus 二进制协议编解码与 BlueZ GATT 服务注册**（`org.bluez.GattManager1`、`org.bluez.LEAdvertisingManager1`、`org.freedesktop.DBus.Properties` 与 `ObjectManager`）。服务退出时会调用 `UnregisterApplication` 和 `UnregisterAdvertisement` 干净注销，并恢复系统蓝牙适配器原有的广播状态。

## 2. GATT 服务与传输协议

服务使用标准 128-bit UUID，广播包中携带主服务 UUID，网页按服务 UUID 筛选设备（蓝牙列表里显示名称可能是广播名 `PM-Maint-xxxx`，也可能是系统蓝牙名 `maixcam2-xxxx`，两者均可选中）。

| 角色 | UUID | 属性 | 用途 |
|---|---|---|---|
| GATT Service | `6d500001-5a3c-4f8e-9b21-7c2e8a41f001` | Primary | 运维主服务 |
| `info` 状态特征 | `6d50fff1-5a3c-4f8e-9b21-7c2e8a41f001` | read, notify | 精简实时状态 JSON（设备名、当前 SSID、IP、电量、电压、测量 App 是否运行） |
| `cmd` 命令特征 | `6d50fff2-5a3c-4f8e-9b21-7c2e8a41f001` | write, write-without-response | 接收维护端下发的 JSON 指令（单包不超过 450 字节） |
| `evt` 事件/结果特征 | `6d50fff4-5a3c-4f8e-9b21-7c2e8a41f001` | read, notify | 推送指令受理回执、执行结果与状态分片通知 |

### 分片通知协议

BLE GATT 单个特征属性值上限为 512 字节，长 JSON（例如状态详情、体检报告或多行日志）无法放在一条通知里。因此所有较长结果都用小信封分片发送：

```json
{"id": "指令ID", "kind": "ack|result", "seq": 0, "total": 3, "part": "本片的JSON文本片段"}
```

- `kind = "ack"`：设备收到指令并进入后台执行队列时立即发出的受理回执，网页收到后只更新进度提示，不当作最终结果；
- `kind = "result"`：最终执行结果，按 `seq` 从 `0` 到 `total - 1` 收集 `part` 并拼接后做一次 `JSON.parse`，即还原完整结果对象；
- 每个信封序列化后的 UTF-8 字节长度不超过 **480 字节**（小于 ATT 512 上限），兼容各种 MTU 协商结果；分片协议在 Python（`chunk_result_envelopes`）和网页 JavaScript 中成对实现并有单元测试覆盖（含中文、引号、换行、反斜杠与多字节字符混排）。

### 为什么指令写下去立刻返回

Wi-Fi 扫描需要约 2.5~3 秒，连接新 Wi-Fi 并等待 DHCP 获取 IP 最长可达 25~45 秒，如果让 GATT `WriteValue` 同步等待结果，会触发 ATT 默认 30 秒超时。因此守护进程收到合法指令后先写入后台工作线程并立刻返回 `WriteValue` 响应，同时通过 `evt` 特征发出 `ack` 回执，执行完毕后再推送完整的 `result` 分片。守护进程同时限制并发任务数（最多 4 个），并为 `set_wifi` 加单任务互斥锁，避免维护端连续重复点击造成多个配网流程互相覆盖。

## 3. 支持的运维指令（白名单）

GATT 写特征只接受下列白名单 `cmd` 字段，**不提供任意 shell 命令执行接口**：

| `cmd` | 参数 | 返回要点 | 说明与限制 |
|---|---|---|---|
| `ping` | 无 | `{ok, pong, ts_ms}` | 连通性测试 |
| `get_status` | 无 | 设备型号/芯片、当前 SSID/IP/网关/本机 IP 列表、电量百分比与电压 mV、CPU 温度、可用内存、剩余磁盘、测量 App 运行状态与心跳新鲜度 | 只读；测量 App 状态来自 `/run/tv_ratings/live_state.json` 文件时间戳，不要求测量 App 的 Web 端口开启 |
| `scan_wifi` | 无 | `{ok, count, aps: [{ssid, rssi, security, channel}]}` | 调官方 `Wifi.start_scan` / `get_scan_result`，按信号强度排序去重取前 20 个；扫描不影响当前 STA 连接 |
| `set_wifi` | `ssid`, `password`, 可选 `timeout_s`(5~45，默认 25) | 成功返回 `{ok:true, ssid, ip, message}`；失败返回 `{ok:false, error, rolled_back_to_previous:true}` | 见下方配网安全规则 |
| `get_diagnostics` | 无 | `{ok, summary_ok, total, checks:[{name, level, ok, detail}]}` | 9 项只读体检（见下节） |
| `get_logs` | 无 | `{ok, text, redacted:true}` | 读取最近测量事件与 `last_run.log` 尾部（上限约 5.5KB），输出前做密钥/密码脱敏 |
| `reboot_device` | 必须显式传 `confirm: true` | `{ok:true, reboot_scheduled:true}` 或拒绝 | 先把结果通过蓝牙发回给网页，2 秒后才执行 `systemctl reboot`；缺少 `confirm: true` 一律拒绝 |

### Wi-Fi 配网安全规则

- **输入校验**：`ssid` 必须为 1~32 字节且不含 `\r`、`\n`、NUL；`password` 长度必须为 0（开放网络）或 8~63 字节 WPA/WPA2 密码，且不含控制字符。长度不合法在本地直接拒绝，不会调用配网接口。
- **官方自动回滚**：调用官方 `Wifi.connect(ssid, password, wait=True, timeout=...)`，若密码错误、AP 不可达或超时未拿到 IP，官方接口会把 `/boot/wifi.ssid` 等配置和系统 Wi-Fi 服务回滚到配网前的状态。
- **蓝牙不中断**：整个配网过程通过蓝牙 GATT 传输，不依赖 Wi-Fi 链路。即使新密码填错导致 Wi-Fi 断开，维护网页与板子之间的蓝牙连接仍然保持，维护人员可以当场修改密码重新下发，不用跑到设备旁插线。
- **密码零回显与日志脱敏**：密码不会出现在任何返回 JSON、运行日志或 systemd journal 中；接口抛出的异常文本也会把密码子串替换为 `***` 后才返回。`get_logs` 会额外读取本机 `wpa_supplicant.conf` 中的 PSK 并对所有日志文本做替换脱敏，同时用正则屏蔽 `Bearer` 令牌、`sk-` 密钥与 `psk=` 字段。

### 一键体检 9 项内容

1. **Wi-Fi 连接**：STA 是否已连接并拿到 IP；
2. **网关连通**：`ping -c 1 -W 2 <网关IP>`（固定参数调用，不拼 shell 字符串）；
3. **模型服务网络**：模型平台 API 域名 TCP 443 可达性（只建立 TCP 连接，不发送任何 API Key）；
4. **系统时间**：年份是否在合理范围内（HTTPS 证书校验依赖正确系统时间）；
5. **存储空间**：根分区剩余空间（<500 MB 判异常，<1500 MB 判注意）；
6. **可用内存**：`/proc/meminfo` 的 `MemAvailable`；
7. **电池电量**：CW2015 电量计电量百分比与电压（≤20% 标记注意）；
8. **麦克风声卡**：只读 `/proc/asound/cards` 检查声卡是否存在（**不打开采集流、不发声**）；
9. **测量 App 运行状态**：心跳快照新鲜度。设备在桌面首页未启动测量时显示 `info`（说明级），不误判为故障。

## 4. 安装与日常管理

仓库提供离线打包脚本与 Mac 端管理工具，全程只操作独立的 systemd 服务，**不会安装或覆盖测量 App，也不会改动 Wi-Fi、相机、屏幕或系统配置**。

### 离线打包

```bash
python3 scripts/build_ble_service.py
# 默认输出 dist/ble_maintaind.py（dist/ 已被 gitignore）
```

### 在 Mac 上安装并启动服务到板子

要求 Mac 能 SSH 免密登录板子 `root` 用户（与开发包 `maixpy_skill` 的 SSH 前提一致）：

```bash
# 指定板子 IP
python3 scripts/ble_service_tool.py install --host <board-ip>

# 或者不传 --host，自动读取开发包 vendor/pineacam-devkit/.maixpy/config.json 中当前设备的 IP
python3 scripts/ble_service_tool.py install
```

安装动作会：
1. 在 Mac 本地构建单文件守护程序并做密钥扫描与语法检查；
2. 上传到板端后核对 SHA-256，原子写入 `/usr/local/lib/pineameter/ble_maintaind.py`（权限 `0755`）；
3. 写入 `/etc/systemd/system/pineameter-ble-maint.service`（包含运行所需的 `LD_LIBRARY_PATH` 与 `PATH` 环境变量——实测 systemd 干净环境默认不带 `LD_LIBRARY_PATH`，缺少时 `import maix` 会报找不到 `libonnxruntime.so.1`）；
4. 执行 `daemon-reload`、`enable`（开机自启）和 `restart`，并确认 `systemctl is-active` 为 `active`、journal 打印 `started` 日志，否则报错退出。

日常管理子命令：

```bash
python3 scripts/ble_service_tool.py status --host <board-ip>
python3 scripts/ble_service_tool.py stop --host <board-ip>
python3 scripts/ble_service_tool.py start --host <board-ip>
python3 scripts/ble_service_tool.py restart --host <board-ip>
python3 scripts/ble_service_tool.py uninstall --host <board-ip>
```

`uninstall` 会停止并禁用服务、删除 systemd 单元文件与 `/usr/local/lib/pineameter/ble_maintaind.py` 并执行 `daemon-reload`，卸载干净。

## 5. 维护人员使用网页（Web Bluetooth）

维护网页文件在 `scripts/ble_maintenance.html`，是零外部依赖的单文件 HTML，不用联网加载任何 JS/CSS 框架。有两种打开方式：

### 方式 A：通过本地上位机后台托管（推荐）

启动仓库自带的上位机 Web 后台（默认绑定 `127.0.0.1`，属于浏览器认可的安全上下文）：

```bash
python3 scripts/host_control.py serve --host 127.0.0.1 --port 8890
```

然后用 Chrome 或 Edge 打开：

```text
http://localhost:8890/ble-maintenance
```

页面只使用浏览器蓝牙接口，不调用上位机 `/api/` 接口，因此无需输入 Web 令牌。

### 方式 B：独立静态服务托管

在仓库根目录执行：

```bash
python3 -m http.server 8899 --directory scripts
```

然后用 Chrome 或 Edge 打开 `http://localhost:8899/ble_maintenance.html`。

### 浏览器与环境要求（重要）

- **Web Bluetooth 只在安全上下文可用**：页面地址必须是 `https://...`、`http://localhost...` 或 `http://127.0.0.1...`。如果你直接打开 `http://<某个局域网IP>/ble-maintenance.html`，浏览器会禁用 `navigator.bluetooth`——网页检测到这种情况会主动提示上面的本地打开命令。
- **浏览器要求**：桌面版 Chrome / Edge（Windows、macOS、Linux）或 Android 版 Chrome；iOS / iPadOS 的 Safari 不支持 Web Bluetooth，请改用笔记本。
- 第一次点「连接蓝牙设备」时，浏览器会弹出系统蓝牙设备选择框，只会列出广播了本运维服务 UUID 的附近设备。选中后页面会自动订阅通知并拉取一次设备状态，之后每 15 秒静默刷新一次状态卡片。
- **配网操作步骤**：点「扫描附近 Wi-Fi」→ 在列表里点一下目标热点（自动填入 SSID；列表按固定列宽显示信号强度 dBm、信道与加密方式短标签，不挤占热点名称）→ 输入密码 → 点「下发 Wi-Fi 配置」并在弹窗确认。结果区会显示「配网成功 + 新 IP」或「失败原因（已回滚）」。密码框在下发完成后会自动清空，且网页绝不把密码写进日志区或 `localStorage`。

实测界面如下（真机蓝牙连接截图；图中板子未连上原 Wi-Fi，体检如实报出网络项异常与网关告警，便于现场判断断网位置）：

![PineaMeter BLE 运维网页实测界面](assets/ble_maintenance_web.jpg)


## 6. 安全模型与威胁边界（如实说明）

- 当前 GATT 服务为了现场免配对快速连接，**没有强制开启 BLE 配对绑定加密（未使用 Passkey / MITM 保护）**，蓝牙射频覆盖范围内（典型空旷几米到十几米）的任何设备在理论上都能发现并连接该服务、读取设备状态或发起指令。
- 其中风险最高的是 `set_wifi`（会把设备切到另一个网络）和 `reboot_device`（虽然必须 `confirm=true`，但确认标志只是防误触，不是密码学身份认证）。守护进程没有提供任意命令执行或读取任意文件路径的能力，密码也不会被读取回传。
- 面向商业入户部署建议结合两种运维纪律使用：
  1. **按需开启**：平时批量入户时把服务停掉（`ble_service_tool.py stop` 或 `systemctl disable --now pineameter-ble-maint.service`），只在现场工单检修时开启，检修完关闭；
  2. **近场看护**：配网属于现场操作，维护人员应在设备旁进行；完成 Wi-Fi 切换后确认设备正常上线再离开。
- 如果后续需要更强的抗未授权连接能力，可以在 `MaintenanceBackend` 外层加一层共享维护口令/PIN 字段校验（所有写指令先比对口令哈希），板端密钥只存在 `0600` 配置文件中。当前版本未默认启用口令，以免维护人员在紧急检修时被口令挡住。

## 7. 真板验证记录

已在松果派真板（AX630C，BlueZ 5.64）与 Mac 蓝牙射频之间实测通过：

- 通过 `ble_service_tool.py install` 安装后服务处于 `active (enabled)`，重启进程注销干净、不残留广播实例；
- Mac 客户端通过真实 BLE 连接，完成服务/特征发现、`info` 读取、`get_status`（2 分片重组）、`scan_wifi`（扫到 19 个周边 2.4GHz/5GHz 热点且扫描后自身 Wi-Fi 保持在线）、`get_diagnostics`（8 项硬件/网络硬检查全部通过，1 项桌面未启动测量的 info 说明）；
- 负向测试验证：短密码 `set_wifi` 被拒绝且不触碰 Wi-Fi、缺少 `confirm` 的 `reboot_device` 被拒绝且不重启、非白名单命令被拒绝；
- 实测确认 BLE 运维服务在测量 App 运行、退出回到首页的全过程中持续在线，与测量 App 互不干扰。
- **真实浏览器 Web Bluetooth 验证通过**：在桌面浏览器（Web Bluetooth 安全上下文页面）中通过系统蓝牙选择框连接板子（服务 UUID 过滤正常命中），GATT 特征订阅与 `get_status` 分片重组正常，设备型号/芯片、当前 SSID/IP、电量电压、温度、存储与内存、测量 App 状态、运行时长全部在网页状态卡片正确显示。
- **整机断电重启自恢复验证通过**：板子物理断电重上电后，`pineameter-ble-maint.service` 自动拉起（`active`、本次启动 0 次异常重启），BLE 广播可被外部设备被动扫描发现（广播中包含本服务 UUID），无需人工干预即可供维护人员连接。
- **真机数据下的界面排版与加密标签清洗验证通过**：在 Chromium 中用真板蓝牙返回的真实状态、真实扫描热点与真实体检结果驱动网页渲染（2 倍像素密度截图与 390px 窄屏检查），所有按钮统一高度、双卡片上下边缘对齐、长热点名省略号显示且不被右侧列挤压；守护进程 `security` 字段由原始方括号串（如 `[WPA2-PSK-CCMP][WPS][ESS]`）映射为 `WPA2`、`WPA/WPA2`、`WPA3`、`WPA2/WPA3`、`WPA`、`WEP`、`开放` 短标签（不再按 24 字符硬截断出半个括号），网页端 `shortSecurity` 做同样映射兜底，因此即便板端仍是旧版守护包，刷新网页后也不会再显示半截方括号。
- **守护进程体检、加密标签与日志修正（已部署真板并实测通过）**：IP 兜底列表过滤 `docker*` / `br-*` / `veth*` / `usb*`（USB gadget 网卡固定地址）等虚拟网卡，Wi-Fi 已连接时只显示真实局域网 IP；「系统时间」详情如实写「本地时钟年份正常」（原代码只判断年份却写「HTTPS 时间有效」）；「模型服务网络」TCP 失败提示去掉与 TCP 连接无关的证书字样；「读取日志」新增 BLE 守护服务近期 journald 日志段落，服务处理 `set_wifi`、`scan_wifi`、`reboot_device` 等指令时记录目标 SSID、密码字节数与成败结果（密码本体不落日志，返回前再统一脱敏）。换网环境实测：通过网页蓝牙将板子配网到新的 5GHz Wi-Fi 并获取新局域网 IP 后，用 `ble_service_tool.py install` 更新板端守护包，实测 `security` 后端直出 `WPA2` / `WPA/WPA2` 短标签、`get_diagnostics` 8 项硬检查全部 ok、外网 `api.modelbest.cn:443` TCP 可达、日志段落完整返回，`/boot/configs` 的 SHA-256 与配网前完全一致。
