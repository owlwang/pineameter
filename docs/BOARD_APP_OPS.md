# 首页 App 升级、原生启动链路与 AI ISP 运维说明

本文整理在松果派（MaixCAM2 / MaixPy）上把 PineaMeter 安装/升级到首页「收视洞察」图标 App、用原生启动链路做真板验收，以及使用 `ai_isp`（暗光 AI 画质增强）时实测确认的机制与踩坑点。适用于自行部署或二次开发 `board/` 固件的场景。

文中的 `<board-ip>` 请替换成你的板子 IP；板端路径均为本应用或 MaixPy 官方约定路径，不涉及任何外部服务凭据。

## 1. 首页 App 目录结构与覆盖升级

MaixPy 应用位于 `/maixapp/apps/<app_id>/`。本应用的目录是 `/maixapp/apps/tv_ratings/`，首页图标元数据由 `/maixapp/apps/gen_app_info.py` 汇总生成到 `/maixapp/apps/app.info`。最小安装包恰好包含三个文件：

- `main.py`：自包含打包固件（`scripts/build_bundle.py` 生成）；
- `app.yaml`：首行必须为 `id: tv_ratings`，含 `icon: icon.png`；
- `icon.png`：`128×128` PNG 图标。

`scripts/board_tool.py install` 适合**首次安装**：它做包完整性检查、要求交互确认、拒绝覆盖已存在的同名目录，并在刷新首页失败时清理已写入文件。已经装过首页 App 后要**覆盖升级**时，建议按下面的顺序手动或通过脚本执行：

1. **整目录备份**：在板端执行 `cp -a /maixapp/apps/tv_ratings /root/tv_ratings_app_backups/<时间戳>/tv_ratings`（外层目录先 `mkdir -p`），同时备份 `/boot/configs` 和两个传感器 `.ini`（`/opt/etc/os04d10_sdr_online.ini`、`/opt/etc/os04d10_sdr_online_720p.ini`）作为排障参照。备份后在备份目录和 Mac 上分别核对 `main.py` 的 SHA-256 一致。
2. **确认不在运行**：没有正在运行的 `tv_ratings` 进程，busy 标记 `/maixapp/modelbest/run/busy` 不存在。
3. **原子替换文件**：新 `main.py` 先写入同目录临时文件（如 `main.py.install_tmp`）、`flush` + `os.fsync`、语法编译检查通过后 `os.replace` 覆盖正式文件，权限设为 `0644`，最后核对磁盘文件 SHA-256 与本地新包一致。只覆盖内容有变化的文件，不动 `app.yaml`、`icon.png` 和 `/root/tv_ratings/` 下的用户配置、密钥、人脸库与数据库。
4. **失败回滚**：任何关键验收项失败时，用备份目录里的 `main.py` 以同样「临时文件 + `os.replace`」方式换回，并核对 SHA-256 回到升级前的值。不要为回滚去覆盖 `/root/tv_ratings/settings.json` 或 `secrets.json`。

## 2. 原生「点图标」链路与多 `launcher_daemon` 叠加坑

### 2.1 官方启动链路

MaixCDK `components/basic/src/maix_app.cpp` 中 `switch_app()` 的实现逻辑是：向 `/tmp/run_app.txt` 写入三行文本后设置退出标志，由首页 launcher 自己退出并交给 `launcher_daemon` 接管：

```text
/maixapp/apps/tv_ratings/main.py
tv_ratings
<start_param，可留空>
```

`launcher_daemon`（`/maixapp/apps/launcher/launcher_daemon`）的主循环行为：

1. 拉起首页 GUI（`/maixapp/apps/launcher/launcher daemon`）并等待其退出；
2. 读取并删除 `/tmp/run_app.txt`，解析可执行路径、`app_id` 和启动参数；
3. `fork` 子进程，`chdir` 到 App 所在目录，以 `python3 /maixapp/apps/<id>/main.py` 启动，stdout/stderr 重定向到 `/maixapp/tmp/last_run.log`（并带上环境变量 `APP_START_PARAM`）；
4. 等待 App 退出后回到第 1 步重新拉起首页 GUI；若 App 异常退出，`launcher_daemon` 会把退出信息写入 `/maixapp/tmp/app_exit_msg.txt`（`app_id\n退出码\n消息` 三行格式）。

因此要模拟一次真实的「点图标」，只需写合法的 `/tmp/run_app.txt`，再让当前唯一的首页 GUI 进程正常退出（发一次 `SIGTERM` 即可），不要绕开 `launcher_daemon` 直接手动 `python3 main.py`——后者测不到 `chdir`、stdout 重定向、退出后自动回首页这些真实链路。

### 2.2 为什么会叠出多个 daemon（本次实测最大的坑）

松果官方开发包 `maixpy_skill` 的 `mode enter` 与 `mode exit` 行为不对称：

- `mode enter`：先 `pkill` 所有 `launcher_daemon` 和 `launcher daemon` GUI，再杀掉 `/maixapp/apps/` 下其它进程，最后刷新黑屏；
- `mode exit`：**直接 `nohup /maixapp/apps/launcher/launcher_daemon ... &` 启动一个新 daemon，不检查也不停止已经在跑的 daemon**。

也就是说，连续执行两次 `mode exit`，或者测试脚本在预检里「为了保险」每次先调一次 `mode exit`，都会多叠一个常驻 `launcher_daemon`。多个 daemon 再各自 fork 出首页 GUI，会出现：

- 多个 LVGL GUI 同时争用 VO 显示输出与触摸屏，CPU 占用各自长期在 25%~35%；
- 一个进程已经打开显示时，另一个进程调用 `display.Display()` 失败：App 在 `screen_ui.open()` 抛 `RuntimeError`，首页 GUI 侧则记录 `code 13` / `Open display failed`（写入 `app_exit_msg.txt`）；
- 如果只杀 GUI 而没杀干净所有 daemon，没被请求启动 App 的其余 daemon 会立刻重拉一个新的首页 GUI，跟刚启动的 App 抢屏幕；
- 多个 GUI 持续并存争抢显示，实测最终会把整块板子拖到网络与显示都无响应（ICMP、SSH、80 端口全不通，ARP 不刷新），只能物理断电重上电恢复。

### 2.3 进程枚举与收敛的安全写法

在板子上写检查/清理脚本时遵守四条规则，可避免「测试脚本自己制造事故」：

1. **按 `/proc/<pid>/exe` 识别 daemon 和 GUI**，不要用宽字符串 `pkill -f`；
2. **跳过僵尸进程**：`/proc/<pid>/stat` 右括号后的第一个字段（state）为 `Z` 的进程已经退出，只是父进程还没回收，不算活着的 GUI；
3. **App 进程按 `argv` token 精确匹配**：把 `cmdline` 按 `\x00` 拆成参数列表后判断 `"/maixapp/apps/tv_ratings/main.py" in argv`。不要在整行命令行字符串里做子串搜索——`bash -c "python3 - <<EOF ... /maixapp/apps/tv_ratings/main.py ..."` 这类检查命令自身的父 shell 命令行里也含有这段文字，会被误认成正在运行的 App；
4. **先收敛到严格单实例再测试**：顺序停掉所有 App → 停掉所有 daemon → 停掉残留 GUI → 确认三者计数全为 0 → 启动恰好一个 `launcher_daemon` → 等到「恰好 1 个 daemon + 恰好 1 个 GUI」再写 `run_app.txt` 并对唯一 GUI 发一次 `SIGTERM`。整个测试期间不要再调用 `mode exit`。

按 `exe` 与 `argv` 枚举进程的参考实现：

```python
import os
from pathlib import Path

def scan_procs():
    daemons, guis, apps = [], [], []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            st = (p / "stat").read_text()
            rest = st[st.rfind(")") + 2:].split()
            if rest[0] == "Z":
                continue
            ppid = int(rest[1])
            ex = os.readlink(p / "exe")
            argv = [x.decode("utf-8", "ignore") for x in (p / "cmdline").read_bytes().split(b"\x00") if x]
        except Exception:
            continue
        if ex.endswith("/launcher_daemon"):
            daemons.append(int(p.name))
        elif ex.endswith("/launcher/launcher"):
            guis.append(int(p.name))
        elif "/maixapp/apps/tv_ratings/main.py" in argv:
            apps.append({"pid": int(p.name), "ppid": ppid})
    return daemons, guis, apps
```

验证 App 确实由 launcher 托管时，同时断言：App 的 `ppid` 等于当前唯一 daemon 的 PID、`readlink /proc/<pid>/cwd` 为 `/maixapp/apps/tv_ratings`、当前首页 GUI 列表为空。

## 3. 优雅退出验证与板端 Web 访问前提

### 3.1 两种优雅退出方式都要测

本应用提供两条都能走完整 `finally`（关音频 → 关相机与模型 → 关 Web → 关屏幕 → 关存储 → 释放后还原系统配置）的正常退出路径，升级验收建议各跑一轮：

- **应用内退出（Web 接口）**：`POST http://127.0.0.1:<port>/api/control`，JSON body 为 `{"action":"quit"}`。主循环收到 `stop_event` 后正常收尾，`exit_reason` 记为 `touch_quit`，并写出 `/run/tv_ratings/last_summary.json`。
- **外部信号退出（`SIGTERM`）**：`install_sigterm_handler()` 注册的处理器只做异步信号安全的置标志（`_EXTERNAL_STOP = True`），不在信号上下文里调用 C++ 相机/NPU 接口。主循环下一拍看到标志后以 `exit_reason = "signal_stop"` 退出；若 MaixPy 自身把信号转成 `SystemExit(0)`，`run()` 的 `except SystemExit` 分支同样按干净退出处理并执行 `finally`。

不要用 `kill -9` 作为常规退出验证（`kill -9` 只适合专门测断电/崩溃恢复的场景，见第 4.4 节）。正常退出后应满足：

- App 进程消失，`launcher_daemon` 自动拉回首页 GUI，最终仍是恰好 1 个 daemon + 1 个 GUI；
- `/tmp/run_app.txt` 不存在，busy 标记 `/maixapp/modelbest/run/busy` 不存在（注意不是 `/maixapp/tmp/run/busy`）；
- `/run/tv_ratings/last_summary.json` 为本轮新写、`frames_read` 符合预期，且没有新生成的 `/run/tv_ratings/last_exit_debug.txt`；
- `/maixapp/tmp/last_run.log` 中没有 Python `Traceback`，并有底层驱动正常释放日志（如 `maix npu driver used count: 0, driver released.`）；
- `/boot/configs` 与两个传感器 `.ini` 的 SHA-256 与开测前完全一致；`/root/tv_ratings/settings.json`、`secrets.json` 未变；数据库 `PRAGMA quick_check` 返回 `ok`。

### 3.2 为什么从电脑连不上板子的 8790 端口

板端 `EmbeddedWebServer` 默认读取 `toolsd` 配置：

```json
{"host": "127.0.0.1", "port": 8790, "auth_token": ""}
```

即从首页图标直接启动且没有覆盖配置时，Web 只监听**板子自己的回环地址 `127.0.0.1`**。此时从 Mac 访问 `http://<board-ip>:8790/api/health` 永远是连接失败（`URLError` / 超时），这不代表 App 没起来。检查方式有两种：

- **在板子本机请求 `127.0.0.1`**：通过 SSH 在板端执行 Python 请求 `http://127.0.0.1:8790/api/health` 与 `/api/state`。默认 `auth_token` 为空时回环请求无需令牌。
- **远程访问走既有安全通道**：用上位机 `scripts/host_control.py`（它临时运行时注入一次性随机令牌并代理请求）、`docs/NCM_DIRECT.md` 的 USB 直连 + SSH 本地转发，或自行修改绑定地址并配置不少于 16 位的令牌。不要为了测试方便把无令牌服务直接暴露到 `0.0.0.0`。

另外，当默认端口被占用时 `EmbeddedWebServer` 会尝试候选端口（实际端口见 `state["system"]["web_port"]`）。如果想知道某个正在运行的 App 进程到底在听哪个端口，可以在板端读取该 PID 的 socket inode 再对照 `/proc/net/tcp*` 的 LISTEN 行：

```python
from pathlib import Path
import os

def listen_ports_of_pid(pid: int) -> set[int]:
    inodes = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            lnk = os.readlink(fd)
            if lnk.startswith("socket:["):
                inodes.add(lnk[8:-1])
        except Exception:
            pass
    ports = set()
    for tf in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(tf).read_text().splitlines()[1:]
        except Exception:
            continue
        for ln in lines:
            parts = ln.split()
            # parts[1]=local_address, parts[3]=state(0A 表示 LISTEN), parts[9]=inode
            if len(parts) >= 10 and parts[3] == "0A" and parts[9] in inodes:
                ports.add(int(parts[1].split(":")[1], 16))
    return ports
```

## 4. `ai_isp`（暗光 AI 画质增强）实测机制与约束

完整噪声/延迟/检出率对照数据见 [README](../README.md)「松果派固件：板载触控与暗光画质增强」一节，这里只列部署和开发时最容易踩错的结论。

### 4.1 用官方配置键控制，不改传感器 `.ini`

`maix_npu_ai_isp` 是 MaixPy 写在 `/boot/configs` 里的官方系统配置键，板端官方接口为 `app.set_sys_config_kv("npu", "ai_isp", "1" 或 "0")`（写文件同时同步 C++ 侧 `sys_conf` 缓存）。官方压测页也有对应开关，官方夜视 App 同样用这个键。

2×2 交叉实测（`1280×720`）结论：

- 只把官方 `maix_npu_ai_isp` 设为 `1`、保持 `.ini` 的 `bAiIspEnable = 0` 不变，新进程开相机后 `cam.get_aiisp_workmode()` 为 `True`，画面降噪生效；
- 只把 `.ini` 的 `bAiIspEnable` 改为 `1`、官方 `maix_npu_ai_isp=0`，`get_aiisp_workmode()` 仍为 `False`，噪点不降。

所以实现里只管理官方 `maix_npu_ai_isp`（原子写 `/boot/configs` 对应行 + 调 `app.set_sys_config_kv` 同步缓存），不碰 `/opt/etc/*.ini`，降低改动系统传感器调参文件的风险。

生效分辨率要注意：默认 `1280×720` 下正常开启；实测用 `640×480` 开相机时 `get_aiisp_workmode()` 返回 `False`。排查 AI ISP 是否生效时请先在 `1280×720` 下验证。

### 4.2 NPU 切片在进程内首次加载模型时锁定，禁止运行中原地热切换

`maix_npu_ai_isp` 同时控制两件事：

1. 相机 ISP 管线是否启用 AI ISP 降噪；
2. 模型加载器加载 `_npu.axmodel`（独占整块 NPU）还是 `_vnpu.axmodel`（使用 VNPU 切片，把部分 NPU 算力分给 AI ISP）。

模型加载器读取配置、决定用整块 NPU 还是 VNPU 切片的时机，是在**进程内首次加载模型**时，之后这个选择在该进程内固定。如果在同一进程里先加载过 `_npu` 模型，再运行中途改配置、原地关闭重开相机并重载模型，就会出现错配：相机已经处于 AI ISP 模式（`get_aiisp_workmode() == True`），模型加载器却仍按 `_npu` 去申请整块 NPU。实测后果是：

- 模型创建失败，报 `code: -2147090298`（即 `0x80060086`）；
- 在多模型/混合精度重载路径下进一步触发原生段错误 `SIGSEGV`，进程退出码 `139`。

安全做法（也是官方夜视 App 的做法）：在进入相机与加载任何 NPU 模型**之前**一次性定档，整个进程只加载一次对应切片的模型，运行中不再原地切。本仓库 `board/` 的实现是：

- `ai_isp=off` / `on`：启动时先写好官方配置，再正式开相机、首次加载模型；
- `ai_isp=auto`（默认）：启动时先开一次纯相机（此时尚未加载任何模型）读几帧取曝光中位数，随后关掉临时相机并留出释放时间，按曝光阈值写好官方配置，再正式开相机加载模型；
- 运行中通过 Web（`set_ai_isp`）、`tune_sampling` 工具或 MiniCPM5 下发 `ai_isp`：只写入 `data_dir/ai_isp_mode_override.json` 持久化保存，返回 `deferred_to_next_start=True`，下次启动生效，不中断当前帧流；
- 退出时先释放相机与模型，再把 `/boot/configs` 还原回基线字节，并调用缓存刷新（避免进程退出阶段 MaixPy 用内存里的旧缓存回写覆盖已还原的文件）。

### 4.3 断电/强杀后的基线恢复：只还原单个键，不整文件覆盖

`restore_baseline()` 只能处理正常执行到 `finally` 的退出。如果设备在 `ai_isp=1` 运行期间被断电或 `kill -9`，磁盘上的 `/boot/configs` 会留在 `maix_npu_ai_isp=1`。如果下次启动时直接把当前磁盘文件当作「原始基线」抓下来，退出时就会把 `1` 当成原始值还原，出厂配置基线就永久漂移到开启状态，影响其它官方应用。

本仓库的处理方式（`AiIspFileController.capture_baseline`）：

- 首次抓到的干净 `/boot/configs` 会持久化保存到 `backup_dir/<文件名>.orig`（`0600`）；
- 之后每次启动抓基线时，若磁盘上的 `maix_npu_ai_isp` 与 `.orig` 中记录的值不同，认为存在上次异常退出残留，**只把当前文件中 `maix_npu_ai_isp=` 这一行的值改回 `.orig` 的值并同步官方配置缓存**，其余行原样保留；
- 不能拿旧的 `.orig` 整文件覆盖回去，否则用户在两次运行之间改过的 Wi-Fi、时区等 `/boot/configs` 里的其它配置会被旧备份抹掉。

真板验证方法：启动固件使 `maix_npu_ai_isp=1` 后对进程发 `kill -9`，确认磁盘 `/boot/configs` 残留 `1`；随后以同一数据目录再次启动并正常退出，检查键值回到 `0`、退出后 `/boot/configs` 与两个 `.ini` 的 SHA-256 与最初完全一致，同时单独改过的其它键（如测试用的网络字段）未被覆盖。离线测试对应 `tests/test_ai_isp_control.py` 中的崩溃基线恢复用例。

### 4.4 `auto` 跨启动滞回：避免临界弱光每次开机跳档

启动一次定档后，`auto` 在单次开机内不再切档，但跨多次开机仍可能抖动：实测同一弱光房间曝光时间会在约 `30ms`、`34.9ms`、`40ms` 之间波动，若只按单阈值 `≥35ms 开、否则关` 判断，同一房间这次开机开 AI ISP、下次就可能关。

因此 `auto` 启动判档保留双阈值滞回并记忆上一次结果：

- 曝光中位数 `>= exp_on_threshold_us`（默认 35000µs，即 35ms）：本次开；
- 曝光中位数 `<= exp_off_threshold_us`（默认 22000µs，即 22ms）：本次关；
- 处于 22ms~35ms 中间区间：读取 `data_dir/ai_isp_auto_last.json` 沿用上一次 `auto` 的决定（首次无记录时默认关）；
- 本次结果写回 `ai_isp_auto_last.json` 供下次开机参考。

无可用曝光接口时才退回画面亮度均值阈值兜底。运行中的 `ai_isp_state` 里仍能看到当前曝光 EMA 供界面显示和 MiniCPM5 调参参考。

### 4.5 性能代价与预热预期

- 开启 AI ISP 后模型走 VNPU 切片，单次 `pose` 推理比整块 NPU 慢约 5ms（实测 `12.54ms → 17.70ms`）。弱光下降噪收益远大于这点延迟差；亮光下用完整 NPU 更划算。
- 首次在 VNPU 切片上加载深度/人脸/姿态模型有约 **10~12 秒一次性预热**。这段时间进程并没有死锁，预热结束后帧数会连续增长（真板实测稳态约 11~16 帧/秒随负载变化）。做自动化健康检查时不要在启动后前几秒采样不到帧数上涨就判失败或强杀进程——强杀在预热/加载阶段还可能留下未清理的驱动状态。

现场大规模部署后的 Wi-Fi 配网与检修还可以用独立的 BLE 运维工具（不依赖设备 IP 和同一局域网），详见 [BLE_MAINTENANCE.md](BLE_MAINTENANCE.md)。

## 5. 升级验收清单（建议逐项打勾）

- [ ] 已整目录备份原 App 并核对备份 `main.py` 的 SHA-256 与原包一致，备份位置不只在 `/tmp`（tmpfs 重启即失）；
- [ ] 测试开始前板子处于「恰好 1 个 `launcher_daemon` + 恰好 1 个首页 GUI、0 个残留 App、busy 标记不存在」状态，预检过程没有调用 `mode exit`；
- [ ] 新 `main.py` 原子写入后磁盘 SHA-256 与新包一致，`app.yaml` / `icon.png` 正常；
- [ ] 模拟点图标后 App 由该唯一 daemon 拉起（`PPID` 等于 daemon PID、`cwd` 正确、无 GUI 抢屏）；
- [ ] 预热结束后 Web `/api/health` 正常（在板端 `127.0.0.1` 请求）且 `frames_read` 两次采样递增，`npu_errors` 为空；
- [ ] 运行期间两个传感器 `.ini` 的 SHA-256 未变化；
- [ ] Web `quit` 与 `SIGTERM` 两种退出都走完整收尾并自动回到首页（回到首页后依然只有 1 个 GUI、1 个 daemon，busy 标记清除）；
- [ ] 每次退出后 `/boot/configs` 与两个 `.ini` 的 SHA-256 与开测前完全一致，用户 `settings.json` / `secrets.json` 未变，数据库 `quick_check` 为 `ok`；
- [ ] 若任一关键项失败，自动回滚到备份 `main.py` 并把进程收敛回单 daemon + 单 GUI 首页状态。
