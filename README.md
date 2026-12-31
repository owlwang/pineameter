# PineaMeter（收视洞察）— MiniCPM 火种计划 S2 智能硬件赛道参赛作品

> **参赛赛事**：MiniCPM 火种计划 · S2 智能硬件赛道（使用松果 CAM AI 开发板）  
> **作品名称**：PineaMeter（收视洞察）｜本仓库为参赛项目完整开源代码与复现说明。
> **官方赛事说明**：<https://openbmb.cn/docs/community/minicpm-spark-program-hardware>

松果 CAM（内置 NPU）＋ MiniCPM 多模态模型的电视收视与注意力测量系统，整体由 **松果派固件、上位机、数据大屏** 三部分组成。放在电视机旁的松果派自动记录**正在播哪个台、谁在看、有没有面向屏幕、坐姿还是躺着、什么表情、离电视多远**，无需观众按按钮配合：松果派固件在本地完成测量与落库，上位机在电脑上做现场部署与单机分析，数据大屏汇总多台设备做收视调研与看板汇报。

`PineaMeter` = Pinea（松果 PineaCAM）＋ meter（测量仪），取自收视测量行业的 PeopleMeter；中文名「收视洞察」。

## 系统架构与数据流

整体就是三个产品形态：**1. 松果派固件**、**2. 上位机** 和 **3. 数据大屏**。上位机在局域网内管理单台松果派，数据大屏在中心端汇总多台松果派的云同步数据。三条产品线之间由两条纵向子系统彻底打通：**BLE 5.4 现场运维子系统**（连接上位机网页与板端独立蓝牙守护进程，解决入户无网/断网时的配网与检修）和**云端同步后端子系统**（`server/center_server.py` 设备注册、心跳、幂等批量入库、配置与命令下发，贯通板端固件与数据大屏），形成从端侧感知、现场部署、设备运维到云端业务分析的完整商业闭环。

![PineaMeter 系统架构与数据流](docs/assets/architecture_flowchart.png)

### 三部分职责一览

| 组成部分 | 运行位置与代码 | 负责什么 | 入口与交互方式 |
|---|---|---|---|
| **1. 松果派固件** | 松果派（松果 CAM 开发板）板端；源码 `board/`，打包为 `dist/board_app` 三文件安装包 | 摄像头与麦克风采集、本地 NPU 姿态/人脸表情/单目深度与成员特征比对、声场判活与静音门控、第三方音频识台（有声才查）、`MiniCPM-V` 复核、`MiniCPM5-2B` 智能大脑护栏内调参、`fusion.py` 按秒融合并写入板端 SQLite；`cloud_sync.py` 断网续传 | • **板载 2.4 寸触控屏**（盒子端直接看与点按）<br>• **板端局域网 Web**（`8790`）<br>• **云同步客户端**（上行批量数据，下行接收心跳配置与远程命令） |
| **2. 上位机** | 电脑（Mac 等）浏览器访问；后端 `scripts/host_control.py serve`，台账与回放由 `scripts/panel_registry.py`、`scripts/ablation_replay.py` 等支撑 | 面向**单台**松果派的现场部署与深度分析：实时三栏画面、KPI 与模型运行指标、成员建档（特征只存本地）、卷尺距离标定、参数配置、MiniCPM5 调参记录查看与贡献度离线回放、报告问答与数据导出 | **上位机 Web 后台**（默认 `8890`，通过局域网 HTTP 连接松果派 IP） |
| **3. 数据大屏** | 中心服务器或电脑运行 `server/center_server.py`（源码 `server/`，纯 Python 标准库） | 接收多台松果派上报并做单写者幂等汇总与预聚合；面向多设备/多家庭的业务分析：各台人数历史趋势、昨日同时段对比、收视调研指标（Rating/Share/Reach/ATV、驻留换台、广告注意力）、地区分布、家庭用户画像与可打印汇报；附带设备运维管理 | • **全局数据大屏 `/analytics`**<br>• **家庭画像 `/households`**、**汇报页 `/report`**<br>• **设备管理台 `/`**（配对、暂停/恢复、密钥轮换、配置下发） |

### 图例与数据流读法

- **蓝框为 MiniCPM 模型模块**：`MiniCPM-V`（1B 日常复核 / 35B-A3B 难例兜底）与 `MiniCPM5-2B` 智能大脑；深色粗框 `/analytics` 为数据大屏主页面，白框为本地模块与交互页面；**蓝色虚线**为 MiniCPM5 在安全护栏内的调频回路（改本地几何采样 **2~15s**、VLM 复核 **3~30s**、首次驻留门槛 **0~30s**）。
- **松果派固件内部主链路**：摄像头画面经本地 NPU 模型组产出几何标签（按跟踪节拍每秒桶投票），麦克风伴音经声场判活门控（**只有有声片段才查第三方识台**，盒子全程不发声）；本地标签不依赖视觉复核也会直接送入 `fusion.py`，`MiniCPM-V` 仅在驻留门控满足时复核「姿势 / 视线朝向 / 表情」；融合结果按秒写入板端 SQLite。
- **第 1 部分与第 2 部分之间（局域网 HTTP，双向）**：上位机通过局域网连单台松果派，读取实时画面与状态、下发参数与标定配置、查询 SQLite 历史数据做回放和导出。这条链路**不依赖外网**，拔掉外网照常使用。
- **第 1 部分到第 3 部分（云同步与心跳总线，不经过第 2 部分）**：松果派直接把 `viewer_seconds` 等结构化数据按 `batch_id` 幂等批量 gzip 上传到中心服务，经心跳接收配置版本和远程命令。**云同步只传结构化指标文本，不传图片、录音和人脸特征向量**；上位机和数据大屏可以各自独立运行，也可以同时连同一批松果派。

关键设计：

- **端侧自治，断网不断测**：所有采集、融合、落库都在板子本地完成。拔掉 Mac、断开外网，本地测量和板载屏幕照常工作；MiniCPM 复核超时或失败会自动熔断降级回本地规则。
- **MiniCPM 出「大脑」，不只当「眼睛」**：MiniCPM5 不是写死阈值的定时器，它读取近期在场人数、注意力变化、门控状态和 token 预算，输出调参动作与中文理由；`agent_supervisor.py` 用 Python 代码硬性约束参数上下限、冷却时间、单会话次数预算与人工接管优先级，模型不能直接越权改参数。
- **人员跟踪节拍与采样调频解耦**：轻量本地跟踪（`tracking.tick_interval_s`，默认 0.8s）固定节拍运行，不随 `sample_interval_s`（2~15s）或 MiniCPM5 调参漂移；板端跟踪后端用 `maix.tracker.ByteTracker`（卡尔曼预测 + 高低分两段匹配，低分框只续轨迹不开新身份），外层 `person_tracking.py` 统一做稳定编号映射与离场冷静期（编号离场后默认 10s 内不分配给新目标），每秒按桶内投票产出几何样本、跨秒最多补 1 秒（替代单快照跨秒零阶保持回填）。深度、人脸身份特征、姿态表情与云端 VLM 仍按原慢节拍运行。`tracking.enabled=false` 可退回原单节拍路径。已通过离线单测（含模拟快慢节拍全流程回放）与松果真板实测：板上 `StablePersonTracker` 直通 `maix.tracker.ByteTracker`（非 Python 兜底），3 目标单次更新均值约 **0.98ms**，新目标在 **1 个跟踪拍内**出现、0.25 分低分遮挡不新增编号、离场冷静期内不复用旧编号；两人完全对穿、检测框重合的瞬间纯 IoU 仍可能短暂换号，由融合层人脸/成员身份标签兜底。
- **静默契约**：麦克风只被动收音做判活和音频指纹比对，盒子不播放任何提示音或测试音；静音持续 4.5 秒（可配）后暂停识台查询。

## 参赛信息、评审维度与本项目实现

规则来源：官方赛道说明 [MiniCPM 火种计划 S2 · 智能硬件赛道项目招募](https://openbmb.cn/docs/community/minicpm-spark-program-hardware)。以下对照官方初审基础验收与正式评审四个维度，列出本项目的对应实现。

### 初审基础验收与本项目实现对应

赛道共同要求：「模型的输出须参与后续行动或结果判断」。

| 官方验收要求 | 本项目的对应实现 |
|---|---|
| **硬件参与，模型贡献明确** | • 硬件：松果 CAM（内置 NPU）常驻运行姿态、人脸、表情、单目深度与本地成员特征比对模型，脱离电脑也能独立采集。<br>• 模型贡献可量化：`MiniCPM-V` 复核标签直接参与融合判定；离线同输入回放示例窗口中，姿势明确占比从 `0%` 提升到 `63.37%`，表情明确占比从 `27.23%` 提升到 `71.78%`（回放对比口径，非全环境固定准确率）；另做过 10 对真机拼图 `1B` 与 `35B-A3B` 的小样本延迟/明确率对比。 |
| **场景具体，结果可验证** | • 场景：家庭客厅看电视——传统调研靠人按键容易漏记，Kinect＋电脑方案贵且重，普通观众只想知道「家里人在看哪个台、有没有认真看」。<br>• 结果可核对：正在收看频道、在场人数、面向屏幕（严格 `tv` 口径，区分 `tv_estimated`）、姿势、表情、观看距离六类数据按秒写入 SQLite（`viewer_seconds` 等表），支持导出 CSV / JSON；频道切换需连续 2 次命中确认，防止瞬时误切。 |
| **过程可查，材料可复现** | • 仓库内含板端源码、上位机、中心服务、测试、提示词模板、示例配置、实拍截图与架构流程图；`python3 -m pytest -q` 可离线跑通 **267 项测试**（不需要板子与外网）。<br>• 打包（`scripts/build_bundle.py`）、云同步模拟（`scripts/simulate_sync.py`）、真机注册与验证脚本（`cloud_onboard.py` / `verify_cloud_sync.py`）和运行文档齐全；模型调用写入审计表 `model_calls_audit`，调参动作带中文理由与日志。 |
| **共同要求：模型输出参与后续行动或结果判断** | • 结果判断：`MiniCPM-V-4.7-1B`（及可选 `35B-A3B`）输出的姿势/视线/表情标签直接进入 `fusion.py` 融合与最终秒级指标。<br>• 后续行动：`MiniCPM5-2B` 的调参决策在安全护栏内实际改写本地几何采样间隔（2~15s）、VLM 复核间隔（3~30s）、首次驻留门槛（实时生效），以及暗光画质增强 `ai_isp` 档位（off/auto/on，启动定档，运行中调整持久化保存到下次启动生效）；工具问答通过 `agent_tools.py` 实际执行查询指标、切档位、导出报告等操作，决策直接落到执行动作上。 |

### 正式评审四个维度与本项目实现对应

| 官方评审维度 | 本项目对应的实现与证据 |
|---|---|
| **模型相关性** | • 视觉语义理解交给 `MiniCPM-V-4.7-1B`（日常主力，`model_fast`）与 `MiniCPM-V-4.7-35B-A3B`（精细复核/难例兜底，`model_quality`），补足本地 NPU 小模型对侧脸、复杂表情与视线朝向判断不准的问题。<br>• 决策与执行交给 `MiniCPM5-2B`（`agent.model_fast`）：承担主动测量大脑（动态调频）与工具调用问答/报告生成，模型输出直接决定采集节奏或触发工具执行。<br>• 端侧 NPU 小模型负责低延迟骨架/人脸/深度几何打底，与 MiniCPM 语义理解和大脑决策分层配合。 |
| **案例成熟度与质量** | • 已上松果真板连续运行：板载 2.4 寸触控客户端、局域网 Web 与上位机 Web 后台三端可用，包含成员录入（特征只存本地 0600）、卷尺距离标定、CSV/JSON 导出与贡献度回放。<br>• 工程细节完整：声场判活静音门控（盒子不发声，静音时暂停识台）、频道切换防抖、VLM 驻留门控、失败熔断降级回本地规则、断网本地续采。<br>• 多设备云同步已完成松果真机联调：配对注册、心跳、gzip 批量上传，断网 22 秒恢复后用同一 `batch_id` 补传且服务端无重复批次（64 批 / 23,300 条记录对齐，`verify_cloud_sync.py` 校验 PASS）；中心服务支持几千台设备并发上报（单写者分组提交、有界线程池背压、过载 503+Retry-After、设备暂停/密钥轮换、配置热下发），并做过 3000/5000 台模拟设备并发压测对账。<br>• 默认安全策略：Web 默认仅绑 `127.0.0.1`，非回环绑定强制 ≥16 字符访问令牌；267 项离线测试通过。 |
| **传播价值** | • 选题贴近家庭日常：一句话能讲清「把每户好几千的 Kinect＋电脑方案压成约 ¥500 级松果盒子，还能自动听出电视在播哪个台、看有没有人在看」。<br>• 投递材料齐全：配套制作了带配音与片尾实机联调段的演示视频、产品汇报 PPT/PDF 与独立图文《用户手册》（作为投稿/群投稿附件提交），仓库内提供实拍截图与数据流图。<br>• 复现与素材干净：离线测试无需硬件即可运行；仓库内不存放真实密钥，演示图片中的人脸已做像素马赛克脱敏。 |
| **案例创新性** | • 主动测量大脑：让 `MiniCPM5` 根据近期观众与现场统计动态调整采集频率，把「固定节拍采样」升级为「模型按现场变化主动决定采样节奏」，并用 Python 护栏限定边界。<br>• 视听与语义按秒融合：本地骨架/深度/身份比对、MiniCPM 视觉语义、第三方音频指纹频道与声场判活在同一秒桶融合，严格区分「在场」与「面向屏幕看」（`tv` 与 `tv_estimated` 分开统计）。<br>• 隐私优先的多户入户架构：端侧本地自治、断网可测；成员人脸特征与人脸库不出板，云同步只上传结构化秒级指标，支持断网本地持久化批次重试。 |

## 界面实拍

以下实拍按三部分排列（演示图中的人脸均已做像素马赛克；中心与大屏数字为本地示例或 MOCK 数据）：

### 1. 松果派固件：板载触控与暗光画质增强（`board/`）

<img src="docs/assets/board_client_ui.png" alt="板载触控客户端界面" width="600">

松果 2.4 寸屏直接运行（上图由板端生产绘制代码 `MaixScreen` 渲染）。顶部显示测量状态、声音判活、当前档位与正在收看频道；中部显示在场人数、面向电视人数、个人姿态与表情、MiniCPM 最近一次复核结果与耗时；底部四个触控大按钮（暂停/继续、问报告、导出 CSV、保存退出），全程测量不发声。

**暗光画质增强 `ai_isp`（默认 `auto`，启动时一次定档；也可由 MiniCPM5 调参保存到下次启动）**

一句话场景价值：**拉上窗帘、晚上不开灯看电视这类弱光环境下，开启 AI ISP 能把画面噪点大幅压低，让人脸和人体姿态更容易检出**；而光线充足时默认关闭以让模型独占整块 NPU。

- **三档模式与启动定档**：`off`（AI ISP 关，模型独占整块 NPU）、`on`（开启 AI ISP，模型走 VNPU 切片）、`auto`（默认，启动时先做一次约 1 秒的纯相机曝光预检——此时尚未加载任何 NPU 模型——再决定本次开还是关；预检按曝光中位数与滞回区间判定：≥`exp_on_threshold_us`（默认 35ms，可配）开、≤`exp_off_threshold_us`（默认 22ms）关，22～35ms 中间区间沿用上一次 `auto` 的选择（首次默认关）避免临界亮度开机来回跳档；无曝光接口时才用亮度阈值兜底。运行中仍持续跟踪曝光 EMA，仅用于状态显示和 MiniCPM5 决策参考，不再热切换）。开机后本次运行保持定档不变，MiniCPM5 主动调参、`tune_sampling` 工具和 Web 接口 `{"action":"set_ai_isp","mode":...}` 下发的 `ai_isp` 会持久化到 `data_dir/ai_isp_mode_override.json` **下次启动生效**，不会中断正在进行的测量。
- **为什么改成「启动定档」而不在运行中原地热切换（真板踩坑后的可靠结论）**：真板矩阵实测发现 `maix_npu_ai_isp` 同时决定相机 AI ISP 场景与模型加载器选 `_npu`（整块 NPU）还是 `_vnpu`（切片）模型，而模型加载器的切片选择在进程内首次模型加载后即锁定。若在同一进程先加载过 `_npu` 模型再在运行中改配置原地重开相机/模型，会出现「相机已开 AI ISP、模型却按 `_npu` 加载」的切片错配（模型创建报 `0x80060086`，严重时进程段错误 `exit_code=139`）。因此实现改为对齐官方夜视 App 的做法——在首次模型加载前一次写定官方配置并一次加载模型，宁可把运行中调整延迟到下次启动，也不冒测量中途崩溃风险。
- **只写官方配置，不改系统 `.ini`，退出逐字节还原**：实现只原子修改 `/boot/configs` 中的官方 `maix_npu_ai_isp` 并调官方 `app.set_sys_config_kv` 同步配置缓存，全程不改传感器 `/opt/etc/*.ini`。退出 App 时先释放相机与模型、再逐字节还原 `/boot/configs` 原始字节；若上次异常断电或强杀导致 `/boot/configs` 残留上次修改值，下次启动会根据首次持久化基线只回写 `maix_npu_ai_isp` 键恢复（不影响同期修改的 Wi-Fi 等其它键）；已在打包固件上真板端到端验证：运行中下发 `ai_isp` 不中断帧流，全程 `.ini` SHA-256 不变，退出后 `/boot/configs` 与 `.ini` 三份文件 SHA-256 与开跑前完全一致并回桌面。
- **生效分辨率说明**：`ai_isp` 在默认 **1280×720**（`camera.width/height` 默认 1280×720）下实测正常开启；实测用 `640×480` 开相机时 `get_aiisp_workmode()` 未开启，故不要用小分辨率去探测 AI ISP 是否生效。

**松果真机弱光实测数据（修正后干净基线实测）**

A. 空场景同曝光噪点与推理延迟对照（2026-12-31 复测，1280×720，只改官方 `maix_npu_ai_isp`、`.ini` 保持 0，按 OFF → ON → OFF 顺序测量）：

| 状态 | `get_aiisp_workmode()` | 曝光时间 | 画面亮度均值 | 时间域噪点标准差 `t_std` | `pose` 单次推理中位 | `face` 单次推理中位 |
|---|---|---:|---:|---:|---:|---:|
| OFF 第 1 次 | False | 29.98 ms | 75.8 | **3.21** | **12.54 ms** | 13.46 ms |
| ON（官方 `maix_npu_ai_isp=1`） | **True** | 29.98 ms | 77.2 | **0.94（降 70.8%）** | **17.70 ms（+5.16 ms，+41%）** | 15.46 ms |
| OFF 复测 | False | 29.98 ms | 76.6 | **3.27** | **12.56 ms** | 12.86 ms |

两轮 OFF 噪点仅差 1.9%，两轮曝光完全一致、亮度差不足 2%，证明约七成的时域噪点下降来自 AI ISP 本身而非光线变化。代价是模型改走 VNPU 切片使单次 `pose` 推理慢约 5ms；首次在 VNPU 切片加载模型有约 10～12 秒预热，预热后稳态连续出流与跟踪正常（真板端到端实测）。

B. 传统纯硬件 ISP 在线调参对照（AI ISP 关、模型不走 VNPU、同一相机进程内在线 `AX_ISP_IQ_Set*` 调参不重开相机，每档及结束均调用 C 桥恢复备份，恢复后噪声指标与基线一致（4.20 vs 4.22）；系统配置文件零改动）：

- 读出板上默认状态：3DNR 的 7 个时域/空域/色度子滤波器默认已全部开启（`sub_en=[1,1,1,1,1,1,1]`），CNR、YNR、RLTM 也默认开启（Auto）。
- **默认传统 3DNR 一直在强力压噪**：关闭时域滤波 TF 后 `t_std` 从基线 **4.22 升至 20.72（约 5 倍）**；关闭整个 3DNR 总开关后升至 **38.89（约 9 倍）**。
- **默认 Auto 之上再拧传统旋钮已压不出更多降噪**：测试的 CNR LUT 0.75×/1.25×、YNR 手动 128、Dehaze 50 的 `t_std` 分别为 `4.20 / 4.23 / 4.99 / 4.68`（基线 `4.22`），没有任何纯传统 ISP 档位达到 AI ISP 的 `0.94` 水平。因此弱光靠 AI ISP 降噪、亮光回完整 NPU 的路线合理。

C. 有人弱光检出实测（真人自然坐姿、各 24 帧，两轮平均亮度 140 vs 137、曝光中位数 70ms / 50ms）：

AI ISP 关闭时人脸检出率（置信度≥0.35）仅 **12.5%**、人体姿态检出率 **12.5%**（平均 1.5/17 个骨架点）、人脸特征跨帧余弦相似度 **0.18**；开启后分别升至 **100%**、**100%**（**15.0/17** 个骨架点）与 **0.67**（相邻帧 **0.81**），人脸检测平均置信度 `0.11 → 0.85`。可见暗光噪点会把几何与人脸前端「打盲」，开启 AI ISP 的收益直接体现在检出率上。

![弱光真人 AI ISP 开关 A/B 对比（人脸已打码）](docs/assets/dark_ai_isp_person_ab.jpg)

*图：左为 AI ISP 关闭、右为开启（同一弱光场景、画面亮度均值 140 vs 137）；真实帧上检测到的人脸区域已做像素马赛克。仓库中不含未打码原图。*

**机位倾斜监测与距离补偿（IMU，可选功能，默认关闭）**

松果派板载六轴 IMU（ST LSM6DSOW，官方驱动 `maix.ext_dev.imu`）。本功能利用加速度计重力向量计算设备俯仰/横滚姿态（不用陀螺仪积分，避免长时间零漂；自动丢弃传感器初始化阶段的全零样本），提供两项能力：

- **默认关闭，Web 后台开关**：`settings.example.json` 中 `imu.enabled` 默认为 `false`；未开启时不启动后台线程、不打开 IMU（真板实测启动时 `imu_state.enabled=false` 且采样数 `samples=0`）。开启入口在 Web 后台「成员录入」页底部的「机位倾斜监测与距离补偿」卡片（「开启 IMU 监测」「重设水平基准」按钮），也可通过接口 `POST /api/control` 下发 `{"action":"set_imu","enabled":true}` 或 `{"action":"set_imu","reset_baseline":true}`。该开关为运行期开关，每次启动默认仍为关闭。
- **设备被碰歪自动发现**：开启时以当前机位采集约 3 秒平均重力向量作为水平基准；之后重力向量与基准的总偏角 `≥ tilt_warn_deg`（默认 8°）持续 `hold_s`（默认 3 秒）判定为机位偏移，`imu_state.tilted=true`、偏移计数 `shift_count` 加一并写入事件日志，Web 后台提示「机位已偏移告警」；偏角回落到阈值一半以内并持续保持后自动解除告警（带滞回，不反复刷屏）。
- **俯仰倾角补偿测距**：开启且基准建立后，距离估计会把相机当前俯仰角相对基准的变化折算成针孔射线深度逆旋转（`raw_distance_m` 保留模型原始输出不变，`distance_m` 输出补偿后再经幂律标定的距离）。补偿仅在 `|Δpitch| ≤ 30°` 且倍率夹在 `[0.6, 1.6]` 内生效，避免异常角度放大误差；机位正常时补偿量接近零。补偿只能修正轻微碰斜，不能替代稳固安装与卷尺标定。

**电池电量监测、停电/插头松脱检测与低电量断电保护**

松果派板载 CW2015 锂电池电量计（支持锂电池充放电管理与断电后电池续航供电）。真板实测确认 CW2015 的 `status` 字段因内核未绑定电池参数恒报 `Discharging`（即使正在充电也一样），不能用来判断外电是否连接；同时实测拔插 Type-C 发现 `dwc3` 的 `link_state` 在外电插回后可能仍停留在 `Suspend`。因此实现采用**电池电压阶跃/漂移与链路状态相结合**的保守判据（`board/src/power_monitor.py`）：

- **断电/插头松脱切换电池检测**：外电断开时电池电压从充电器浮充电压（实测约 `4.229V`）跌落到电池带载电压（实测约 `4.159V`），实现以电压下跌跳变（默认 ≥45mV）或持续走低（8 秒内 ≥40mV）快速确认切到电池供电；插回电源时电压瞬间回弹（实测 +71mV）立即确认恢复外电，即使 `link_state` 仍处于 `Suspend` 也不会误判回电池。状态 `power_state`（电量%、电压、`power_source` 为 `mains`/`battery`/`unknown`、置信度、`link_state`、`power_loss_count`、`battery_warning`、`protect_triggered`）在 `/api/state`、`live_state.json` 和 Web 后台系统信息列表实时展示。
- **停电期间数据保护**：确认切到电池供电的瞬间记录事件、计数 `power_loss_count`，并立即在主循环触发一次缓冲收视数据落盘，缩短意外掉电时的数据丢失窗口。只要电池还有电，测量不中断、正常靠电池续航。
- **低电量保护（防过放与防文件损坏）**：只有在**明确确认正在电池供电且置信度高**、且电量 `≤ shutdown_soc`（默认 8%，可配）**持续 `hold_s`（默认 20 秒）**时才触发一次保护（锁存不重复触发；市电恢复或阈值回升即重置计时）：先走应用完整正常退出流程（保存剩余数据和 summary、关闭相机/音频/存储、逐字节还原 `/boot/configs` 配置），全部还原完成后才执行 `systemctl poweroff` 安全关机保护电池。插电状态下无论电量多低都绝不会触发保护；若想低电量只优雅退出 App 不关机，可把 `power.poweroff_after_exit` 设为 `false`。
- **配置**：`configs/settings.example.json` 的 `power` 节（`enabled` 默认 true、`warn_soc` 默认 20、`shutdown_soc` 默认 8、`hold_s` 默认 20、`poll_interval_s` 默认 2、`poweroff_after_exit` 默认 true）。

**BLE 5.4 + Web Bluetooth 现场运维工具（商业入户场景配网与检修）**

面向批量入户部署后「现场设备还没连网、Wi-Fi 密码填错、IP 变动找不到设备、不便接网线或 USB 线」的常见运维场景，本仓库提供了一套完整的蓝牙现场运维工具：维护人员用手机或笔记本上的 Chrome / Edge 打开网页，点「连接蓝牙设备」即可通过 Web Bluetooth 直接给设备配 Wi-Fi、看实时状态、做一键体检、拉取脱敏日志和授权重启——**不需要知道板子 IP，也不需要和板子在同一个 Wi-Fi 下**。

- **独立守护进程**：板端以独立的 `pineameter-ble-maint.service`（systemd 服务）运行，不依赖测量 App 是否启动；不访问相机、麦克风、扬声器、显示器或 NPU，不改 `.ini` 与 `/boot/configs`。板端无需安装 `python-dbus` 等第三方包，仓库用纯 Python 标准库直接实现 D-Bus 协议栈对接 BlueZ GATT 与 LE 广播。
- **配网安全**：直接调用板端官方 `maix.network.wifi.Wifi.connect()`，连接失败或超时由官方接口自动回滚原 Wi-Fi 配置；整个配网过程走蓝牙通道，即使新密码填错 Wi-Fi 断开，维护人员与板子之间的蓝牙仍保持连接，可当场修改重试。密码零回显、不写日志，日志与异常均做脱敏处理。
- **部署与管理**：离线打包 `python3 scripts/build_ble_service.py`；Mac 端安装/启停/卸载 `python3 scripts/ble_service_tool.py install --host <board-ip>`（另有 `status`/`start`/`stop`/`restart`/`uninstall` 子命令）。
- **网页入口**：本地上位机启动后访问 `http://localhost:8890/ble-maintenance`（`host_control.py` 已托管 `scripts/ble_maintenance.html`），或执行 `python3 -m http.server 8899 --directory scripts` 后访问 `http://localhost:8899/ble_maintenance.html`。需使用 Chrome / Edge 并通过 `https` 或 `localhost` 等安全上下文打开。
- **安全边界说明**：为现场免配对快速连接，当前 GATT 未强制开启 BLE 配对绑定加密，射频范围内设备理论上可连接发起指令，建议生产环境平时停用、检修工单期间按需开启（详见文档威胁边界一节）。完整协议、指令表、安装步骤与真板射频验证记录见 **[docs/BLE_MAINTENANCE.md](docs/BLE_MAINTENANCE.md)**。

### 2. 上位机：实时监控与现场操作（`scripts/host_control.py`）

![PineaMeter 上位机 Web 后台实时监控](docs/assets/dashboard_overview.jpg)

五张 KPI 卡依次显示正在收看频道（`CCTV1`）、在场人数、面向屏幕严格口径人数、观看距离与声音判活；下方为三栏实时画面（摄像头实拍、坐姿画布、表情画布，人脸已做像素马赛克）、MiniCPM 智能问答和模型运行指标（VLM 驻留门控、声场电平、内存、成功率与延迟）。上位机顶栏提供「蓝牙运维」入口（`navBleMaintLink`，仅在上位机模式下显示），点击在新标签页直接打开 `/ble-maintenance` 运维工具，现场人员无需重开网页即可从单台监控切换到蓝牙配网与检修。 顶栏另有「历史回放」页签（板端局域网 Web 与上位机均可用）：通过只读接口 `/api/replay` 列出 SQLite 中的历史会话并逐秒读取落库数据，支持 1×～30× 倍速、进度条拖动与整场人数曲线游标，复用实时监控的画布绘制函数重播在场人数、严格面向屏幕、姿势、表情、距离与频道变化（画面明确标注「真实落库数据 · 非实时」，回放过程不发起任何云端模型调用）。

**MiniCPM5 主动调参与贡献度对比回放**

![MiniCPM5 主动调参与贡献度回放](docs/assets/minicpm_supervisor_ablation.jpg)

左栏是 MiniCPM5 的调参记录（实际生效参数、决策耗时、中文理由、冷却与门控拦截说明）；右栏把同一批记录离线重放，对比「纯本地规则」与「MiniCPM 融合」的标签差异（示例窗口内姿势明确占比 0% → 63.37%，表情明确占比 27.23% → 71.78%）。

### 3. 数据大屏：全局收视大屏与中心设备管理（`server/`）

<img src="docs/assets/center_sync_admin.jpg" alt="中心服务管理页" width="820">

多设备群管理台：顶部实时卡片（在线/离线/暂停数、累计批次与入库行、近 60 秒入库速率、批次 P95、活跃线程），设备表支持关键词/状态/家庭筛选与服务端分页，可直接在网页执行暂停/恢复、下发命令、轮换密钥和全局/家庭采集节奏下发（图中为本地种子示例设备数据）。

面向业务的**全局数据大屏 `/analytics`** 首屏如下（收视趋势、昨日对比与核心调研指标）：

![全局数据大屏首屏（MOCK 演示数据）](docs/assets/center_analytics_dashboard.jpg)

## 解决什么问题

传统电视收视调研常见三条路线，各有硬伤：

| 路线 | 主要问题 | 本项目的做法 |
|---|---|---|
| 受访者按键器 / 日记卡 | 漏按、忘按造成时间断档；只记「开着电视」，不知道人有没有看 | 被动连续感知，按秒落库，不依赖观众配合 |
| Kinect ＋ x86 主机 | 每户要配深度摄像头、适配器和一台电脑主机，整套成本好几千，入户部署重 | 一台内置 NPU 的松果 CAM（整机约 ¥500 级）独立运行，脱离电脑也能测 |
| 纯端侧小模型规则 | 小模型对遮挡、侧脸、复杂表情容易给出模糊标签（`unclear`），精度有天花板 | 端侧 NPU 打底保实时，MiniCPM-V 复核拿不准的标签，MiniCPM5 按现场情况主动调频率 |

## 模型分工

| 模型 / 服务 | 运行位置 | 负责什么 | 调用与配置 |
|---|---|---|---|
| `YOLO11n-pose` | 松果 NPU（`.mud`） | 人体检测与骨架关键点，判定坐 / 站 / 躺与在场人数 | 常驻板端，按本地几何采样间隔执行 |
| `YOLOv8n-face` + 人脸关键点/表情分类 | 松果 NPU | 人脸位置、关键点与本地表情初判 | 常驻板端 |
| `YOLO26n-depth` | 松果 NPU | 单目深度估计观看距离 | 常驻板端，卷尺标定后更准 |
| `InsightFace WebFace-R50` | 松果 NPU | 已录入成员的身份比对 | 特征只写板端本地 `0600` 文件，不上传 |
| `MiniCPM-V-4.7-1B` | 模型 API（`vlm.model_fast`） | 日常视觉理解主力：复核姿势、严格视线朝向（是否看向电视）、表情细节 | 受驻留门控、间隔与 RPM/熔断限制 |
| `MiniCPM-V-4.7-35B-A3B` | 模型 API（`vlm.model_quality`） | 高质量精细复核、难例兜底（`active_model` 可切到 `quality`） | 小样本对比见下方说明 |
| `MiniCPM5-2B` | 模型 API（`agent.model_fast`） | 主动测量大脑（调频决策）＋ 工具调用问答（`agent_tools.py`）与报告小结 | `supervisor.enabled` 控制主动调频 |
| 第三方音频指纹服务 | 第三方云服务 | 听电视伴音识别频道 | 可选；未配 `acr_lcd` 凭据不启用，界面只显示频道名 |

**1B 与 35B 小样本对比（10 对真机现场拼图，仅供分级选型参考）**：

- `MiniCPM-V-4.7-1B`：平均耗时约 **578ms**，表情给出非 `unclear` 明确标签 **7/10**；
- `MiniCPM-V-4.7-35B-A3B`：平均耗时约 **818ms**，表情非 `unclear` **10/10**。

因此默认策略是 `1B` 高频跑日常复核，需要更高质量标签时切 `model_quality`（35B），而不是让大模型常驻每条路径。模型权重与接口许可以面壁智能官方说明为准。

## 六类数据与指标口径

所有秒级记录写入 `viewer_seconds` 等 SQLite 表，并同步合并 `viewer_second_extra` 中的距离与成员标签：

| 数据维度 | 口径说明 |
|---|---|
| 正在收看频道 | 第三方音频指纹匹配；换台需连续命中（默认 2 次，`fingerprint.channel_switch_hits`）才确认切台，短时未命中保持原频道不闪跳；静音或未配置凭据时不查询 |
| 在场人数 | 当前镜头内可见人数（本地 NPU 检测与跟踪） |
| 面向屏幕 | **严格 KPI 口径**：仅当视觉复核明确判定 `gaze_target == "tv"` 才计入「面向屏幕」；本地头朝向估算的 `tv_estimated` 在界面显示为「估计看屏」，不混进严格 KPI |
| 观看距离 | 单目深度估算值（非激光测距），建议首次使用用卷尺在后台「标定中心距离」 |
| 姿势 / 坐姿 | 坐 / 站 / 躺等姿态类别，本地骨架与 MiniCPM 复核融合 |
| 表情 | 常见表情分类与明确度，MiniCPM 复核纠正本地模糊判断 |

另外：

- **声音判活**：电平与声音活动状态（如「人声活动 / 静音」），默认静音线 `audio.silence_rms_threshold = 185`（约 7.5 秒平滑窗口），入户时建议按房间底噪微调。
- **MiniCPM 贡献度对比**：`scripts/ablation_replay.py` 用**同一批**记录离线重放纯本地规则与融合结果，衡量模型复核带来的标签明确率变化，**不外推为所有家庭环境下的固定准确率**。

## 真机原始接口证据包（可下载核对）

`docs/evidence/live_session_20261231/` 保存了真机播放并锁定 **CCTV1**、真人观看期间的板端 `/api/state`、`/api/dashboard` 原始返回 JSON、MiniCPM-V 模型调用审计记录、`/api/replay` 回放样本以及两份长会话离线贡献度重放结果 JSON（附 `SHA256SUMS.txt` 完整性哈希与口径说明）。评审可直接打开核对 `vlm.last_raw` 模型原始返回、识台锁定与 `no_match` 防抖统计、驻留门控拦截次数等字段。

## 快速开始（桌面无需板子）

环境要求：Python 3.11+（开发与测试在 macOS / Linux 桌面进行；上板运行使用 MaixPy 自带运行时）。核心板端逻辑只依赖标准库与 MaixPy 惰性导入，`numpy` / `scipy` 为桌面音频重采样可选加速。

```bash
# 1. 创建虚拟环境并安装开发依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# 2. 运行离线测试（不需要硬件、不访问外网；当前 267 项）
python3 -m pytest -q

# 3. 构建板端三文件安装包（main.py + app.yaml + icon.png -> dist/board_app）
python3 scripts/build_bundle.py --out dist/board_app

# 4. 本地一键跑通云同步模拟（自动起临时中心服务 + 模拟设备注册/心跳/批量上传/增量同步）
python3 scripts/simulate_sync.py
```

## 上真板子运行

### 1. 准备官方开发包与设备连接

远程 SSH 控制、`host_control.py` 和 `board_tool.py` 依赖松果官方开发包中的 `maixpy_skill`（负责 SSH 连接、开发模式与运行器）：

- 将官方 PineaCAM / MaixPy 开发包放到 `vendor/pineacam-devkit/`（已 gitignore，本仓库不分发第三方开发包），或设置环境变量 `PINEACAM_DEVKIT_ROOT` 指向已有目录；
- 在开发包 `.maixpy/config.json` 中配好板子 IP 和 `root` 用户，确保本机可 SSH 免密或按开发包方式登录板子；
- 板端安装应用后应用 ID 默认为 `tv_ratings`。

### 2. 配置密钥（0600，绝不入库）

板端从两个位置读取 MAP Key（优先级从高到低）：

- `/run/tv_ratings/key`（tmpfs 临时文件，`0600`，**重启后失效**）：可在开发机交互终端执行 `python3 scripts/board_tool.py set-key` 写入；
- `/root/tv_ratings/secrets.json`（持久文件，必须是**权限 `0600` 的非符号链接普通文件**，否则拒绝读取）：
    - `map_api_key`（必填）：用于调用 MiniCPM-V / MiniCPM5；
    - `acr_lcd`（可选）：`{"host": "...", "access_key": "...", "access_secret": "..."}`（填你的识台项目 API 域名，仅域名本身，不带 `https://` 或路径）。不配这一项只是关闭识台，其它测量全部正常。

也可以用交互式脚本生成完整结构：在本机本人终端运行 `python3 scripts/setup_secrets.py --out ./secrets.local.json`（该脚本会交互询问模型 Key 与第三方识台 AVR/LCD 三组凭据字段，并自动生成 `local_tool_token`），核对后自行部署到板端 `/root/tv_ratings/secrets.json` 并 `chmod 600`。

切勿把 Key 写进 `configs/settings.example.json` 或任何 `.py` 文件；`build_bundle.py` 打包时会扫描私钥与可疑 `sk-` 字面量并拒绝带密钥打包。

### 3. 构建、安装与启动

#### 方式 A：上位机 Web 后台（推荐联调与日常使用）

```bash
python3 scripts/build_bundle.py --out dist/board_app
python3 scripts/host_control.py serve --host 127.0.0.1 --port 8890
```

浏览器打开 `http://127.0.0.1:8890`，在顶部输入板子 IP 点「连接」（或点「自动搜索」）。点击「开始测量」时，上位机 Web 后台会上传 `dist/board_app/main.py` 临时运行，并自动通过板端 tmpfs override 注入一次性随机 Web 令牌、让板端 Web 绑定 `0.0.0.0`，再由上位机 Web 后台携带令牌代理访问——**不需要手工配板端令牌**。

#### 方式 B：安装为板端首页独立 App（脱离 Mac 运行）

```bash
python3 scripts/build_bundle.py --out dist/board_app
python3 scripts/board_tool.py check-package
python3 scripts/board_tool.py install   # 需在本人交互式终端输入确认；首次安装，同名目录已存在会拒绝覆盖
```

安装后在板子首页点「收视洞察」图标即可独立运行。设备忙（`busy` 标记存在）时工具会拒绝操作；覆盖升级前请先备份旧目录。已安装图标的覆盖升级步骤、原生点图标链路验收、`launcher_daemon` 多实例叠加避坑以及 `ai_isp` 与 NPU 切片实测注意事项见 **[docs/BOARD_APP_OPS.md](docs/BOARD_APP_OPS.md)**。

- **本地参数覆盖**：复制或新建 `configs/settings.local.json`（已 gitignore），通过 `board.src.config.load_settings(override_path=...)` 深度合并覆盖默认配置，例如调整 `audio.silence_rms_threshold` 静音线或 `sampling` 间隔。板端持久配置文件路径为 `/root/tv_ratings/settings.json`。

## 多设备云同步（面向几千台并发上报）

板端 `board/src/cloud_sync.py` 在 `cloud.enabled = true` 时启动后台同步线程，向中心服务 `server/center_server.py`（纯 Python 标准库，无额外 pip 依赖）同步数据。中心服务支持几千台设备同时连接与批量上传，内置多设备群管理网页（`/`）、分页筛选 API、配置热下发和 Prometheus `/metrics`。

### 高并发与安全设计要点

- **单写者分组提交（Group Commit）**：Gzip 解压、JSON 解析与行序列化在有界 HTTP 工作线程池并行完成；SQLite 写事务统一交给一个专用写线程，按窗口/条数合并为一次 `COMMIT`（每个任务用 `SAVEPOINT` 隔离单任务错误），**提交成功后才返回 200**。消除了几千路并发抢 SQLite 写锁的长尾雪崩，同时严格保证未落库不确认。
- **有界资源与背压**：HTTP 工作池（`--max-workers`）+ 准入信号量（`--max-queue`）打满时**立即返回 `503 + Retry-After`**（不无限开线程、不无限排队）；写队列满/超时同样 503 背压。拒绝时短时排干请求体避免客户端收到 TCP RST。
- **绝不静默丢行 + 防解压炸弹**：超过单表/整批行数上限直接 413 拒绝（客户端不会推进游标），流式 Gzip 解压带解压后字节硬上限（默认 32MB）。
- **批量重试语义**：新批次生成时先落盘到板端 `cloud_sync_pending`（固定 `batch_id`、payload 与游标），**只有收到服务端确认后才推进游标并清除 pending**。失败/超时/断网恢复后用**同一个 `batch_id`** 重发，服务端按 `(device_id, batch_id)` 幂等去重（30 路并发重发同一 `batch_id` 全部 200，仅 1 次实际入库）。
- **客户端防雪崩**：心跳与同步间隔默认带 ±20% 随机抖动；遇到 429/503/5xx 或断网做指数退避并服从服务端 `Retry-After`；单轮上传有时间预算，优先保证心跳。
- **O(1) 计数与轻量查询**：`device_counters` / `table_counters` 与数据同事务更新，概览页不再全表 `COUNT(*)`；设备列表支持分页、关键词、家庭、在线/暂停状态过滤。
- **设备群运维能力**：单个或按家庭广播命令（租约超时未 ACK 自动重投、幂等 ACK 与结果回执）；设备暂停/恢复与密钥轮换（密钥只存 SHA-256 哈希）；全局/家庭两级 `heartbeat_interval_s` 等 4 项参数热下发（板端钳制白名单与上下限，不接受改 `base_url`/密钥）；注册防爆破只统计“猜错的配对码”，不误伤同一 NAT 下大量合法装机。

### 几千台模拟压测与对账

```bash
# 拉起独立子进程跑真实 center_server.py serve，模拟 N 台设备注册/心跳/gzip 上传并做三方对账
python3 scripts/load_test_sync.py \
  --devices 3000 --households 150 --batches-per-device 3 --rows-per-batch 30 \
  --client-concurrency 200 --server-workers 64 --server-queue 1024
```

本机实测（共享桌面机，压测期间有后台虚拟机高 CPU 负载竞争，数字为保守下限）：
- **3000 台设备**（9000 批 / 27 万行）与 **5000 台设备**（10000 批 / 25 万行）全部完成注册与并发上传，**入库批次数与记录数 0 丢失**，服务端 `device_counters` / `table_counters` 计数缓存与真实 `COUNT(*)` 完全一致，重复重放 0 新增；
- 小容量池（`workers=8, queue=16`）被 200 路请求打爆时返回 `503 + Retry-After`，客户端重试后 **200/200 全部补齐且计数精确**。

完整 API、压测报告、参数调优与部署建议见 **[docs/CLOUD_SYNC_MVP.md](docs/CLOUD_SYNC_MVP.md)**。

### Center 业务分析大屏、可打印汇报与 Mock 模式

除了设备运维页（`/`），中心服务还提供面向业务的聚合看板与汇报（均要求 Admin Token 鉴权）：

- **收视洞察大屏 `/analytics`（全局数据驾驶舱）**：按正式收视调研（TAM）口径做成全局数据大屏——
  - **历史趋势主图**：全局总人数 + 各频道观看人数连续多折线，支持切换**人数 / 收视份额% / 终端收视率%**、叠加**昨日同时段虚线**对比、十字准星悬浮读数、点击图例开关频道和任意添加频道；时间窗口 1h～7d、桶粒度 1～60 分钟可调。
  - **每个台自己的历史趋势**：Top 10 频道各自一张独立人数趋势小卡（从 0 起算、均值虚线、峰值与昨日虚线），点击卡片可在主图单台聚焦。
  - **收视调研核心指标明细表**（参考 GB/T 30350-2013、广电《广播电视收视大数据指标及计算方法》与 T/CSMPTE 27—2023）：收视份额 Share%、人口收视率 Rating%（支持页面一键设置推及人口基数）与总收视率 TR、终端收视率%（无需人口基数）、有效到达家庭与家庭到达率、人口到达率（显式设推及人口后计算，口径不混除）、观众人均收视时长 ATV、人均日收视时长、平均/中位单次驻留时长、换台流入/流出/净流入、节目与广告注意力率及注意力差（pp）。人口到达率与到达门槛（≥30/60/180s）设置持久化保存。
  - **流向与分布图**：Top 换台路径与净流入/净流出排行、累计有效到达曲线（Reach Build）、按家庭城市的地区收视分布；下方保留最新秒人数占比、近 60 秒排行、时段×频道热力图和各频道情绪姿态画像；支持 **7 种带 BOM 的 CSV 导出**。深度行为指标基于原始秒表精确计算并单独标明覆盖窗口（未锁定短暂丢失桥接处理、不虚计频道时长）。
- **可打印汇报页 `/report`**：白底正式汇报排版（核心指标、份额 Top10、收视调研核心指标明细与昨日对比摘要、高峰时段 Top8、画像汇总与口径说明），浏览器一键「打印 / 另存为 PDF」。
- **规模与一致性设计**：上传批次在同一写事务里写入结构化事实表 `fact_viewer_second`（幂等覆盖），分钟汇总表 `rollup_minute_channel` 按窗口删除重算（晚到/重传不双算），用数据版本号 `analytics_fact_rev` 触发重算（有变化立即更新、无变化不写库）。频道名目录从 `playback_segments` 自动学习；未锁定频道单列展示、不混进份额分母。
- **Mock 演示模式（与真实数据目录隔离）**：`python3 server/center_server.py mock --port 8788` 默认写入独立的 `server/mock_data`（不碰生产的 `server/data`），约 4～5 秒生成并预热 **50 家庭（8 类原型、8 个城市、每户登记成员）/ 60 设备**、**至少 48 小时**分钟与小时汇总（支持昨日同时段对比）与最近 **60 分钟**逐秒事实（含错峰广告时段与广告期换台/分心行为），后台每 2 秒通过真实批次接口持续推送实时数据。页面和汇报都带醒目的 `MOCK 模拟数据` 标识。
- **家庭用户画像模块 `/households`**：按「户」聚合三类画像——**观看偏好**（Top 频道与份额、内容类型偏好如剧集/新闻/综艺/体育、单频道忠实度）、**常看时段**（24 小时作息强度热力格与日均分钟柱图、高峰小时、分时段占比、日均有人看时长与同看人数规模）、**情绪与姿态倾向**（姿态/表情完整分布、面向屏幕率、看手机占比、平均距离）。支持搜索家庭、按标签筛选、多种排序和分页，点进单户详情查看完整分布并导出该户画像 JSON。画像标签全部由**确定性阈值规则**计算（非大模型拍脑袋），每条标签都附带触发依据数字；底层由两张家庭小时预聚合表支撑，与批次同机制幂等重算。

全局大屏首屏实拍见上文「界面实拍 → 3. 数据大屏」。下面几张分别是**各台自身历史趋势小卡**、**收视调研核心指标明细表**和**家庭用户画像**（均来自本地 mock 演示模式，数字为模拟器生成）：

![每个台自己的观看人数历史趋势（MOCK 模拟数据）](docs/assets/center_channel_trends.jpg)

![各频道收视调研核心指标明细（MOCK 模拟数据）](docs/assets/center_tam_metrics.jpg)

![家庭用户画像列表（MOCK 演示数据）](docs/assets/center_household_profiles.jpg)

![单户用户画像详情（MOCK 演示数据）](docs/assets/center_household_profile_detail.jpg)

详细口径、API 列表与配置说明见 **[docs/CENTER_ANALYTICS.md](docs/CENTER_ANALYTICS.md)**。

### 真机接入三步

```bash
# 1. 在中心服务器（或同一局域网的 Mac）启动中心服务
#    绑非回环地址必须提供 >=16 字符的 admin token
python3 server/center_server.py serve --host 0.0.0.0 --port 8787 \
  --data-dir ./center-data --admin-token '请换成强随机管理令牌'

# 2. 一键完成建家庭 / 配对码 / 设备注册，并把 cloud 配置合并写入板端 /root/tv_ratings/settings.json（0600）
#    管理令牌也可通过环境变量 PINEAMETER_CENTER_ADMIN_TOKEN 提供
#    注意：--ssh-host 通过系统 ssh -o BatchMode=yes 非交互登录板子，需提前配好 SSH 密钥免密
python3 scripts/cloud_onboard.py \
  --base-url http://<中心服务IP>:8787 --admin-token '请换成强随机管理令牌' \
  --ssh-host root@<板子IP> --device-uid pinea-demo-01 \
  --household-name '示例家庭' --location '客厅' \
  --heartbeat-interval-s 10 --sync-interval-s 15 --lag-seconds 3

# 也可只生成配置不写板（加 --out-config ./cloud_cfg.json，拿到后自行部署为 0600）；
# 不带 --ssh-host 且不带 --out-config 时，脚本直接把云配置打印出来供手动写入。

# 3. 在 Mac 上验证真机心跳、批次和数据是否到达中心服务
python3 scripts/verify_cloud_sync.py \
  --base-url http://127.0.0.1:8787 --admin-token '请换成强随机管理令牌' \
  --device-uid pinea-demo-01 --timeout 90
```

### 松果真机联调实测记录

- **一次性配对与全量同步**：通过 `cloud_onboard.py` 在真机（MaixCAM2，aarch64）完成注册并写入 `0600` 配置后，板端自动心跳并追平本地约 1.9 万条 `viewer_seconds` 历史数据及模型审计记录。
- **断网重试**：主动停掉中心服务 22 秒，板子继续本地采集，`cloud_sync_pending` 正常生成待发批次且游标保持不动；重启中心服务后板子自动补传，断网期间生成的 `batch_id` 在服务端数据库中**恰好出现 1 次**，最终追平至 64 批 / 23,300 条记录，`verify_cloud_sync.py` 校验 `PASS`。

板端也可以通过环境变量覆盖云同步配置：`PINEAMETER_CLOUD_BASE_URL`、`PINEAMETER_DEVICE_ID`、`PINEAMETER_DEVICE_SECRET`；断网演练步骤与完整运维说明见 **[docs/CLOUD_SYNC_MVP.md](docs/CLOUD_SYNC_MVP.md)**。

## 安全、绑定与隐私

### 网络绑定与鉴权规则

| 服务 | 默认绑定 | 非回环绑定要求 | 令牌环境变量 / 参数 |
|---|---|---|---|
| 板端 Web（`toolsd`，8790） | `127.0.0.1` | 必须配置 ≥16 字符 `toolsd.auth_token`，否则拒绝启动 | `PINEAMETER_WEB_TOKEN` 或 `TV_RATINGS_WEB_TOKEN` |
| 上位机 Web 后台（`host_control.py`，8890） | `127.0.0.1` | 必须提供 `--auth-token`（≥16 字符），否则拒绝启动 | `PINEAMETER_HOST_TOKEN` 或 `--auth-token` |
| 中心服务（`center_server.py`，8787） | `127.0.0.1` | 必须提供 `--admin-token`（≥16 字符） | `PINEAMETER_CENTER_ADMIN_TOKEN` |

- 板端 Web 的 `/api/*` 全部校验 `Authorization: Bearer <token>`，页面 `<img>` 自动使用 `?token=`；仅 `/api/health` 免密供设备发现。开启局域网访问时，浏览器打开页面若收到 401 会提示输入令牌并保存在本浏览器 `localStorage`。
- 中心服务管理 API 使用 `X-Admin-Token`（或 Bearer）；设备侧接口使用注册返回的 `device_id` + `device_secret`（只返回一次，请妥善保存）。中心管理令牌自动写入数据目录 `admin_token`（`0600`）。

### 隐私边界

- **人脸特征不出板**：成员人脸特征与比对库只保存在板端本地 `0600` 文件，不会上传到模型 API，也不会被云同步读取。视频流送给 MiniCPM 的是拼图画面（用于视觉理解复核），实时预览图仅在本机/局域网内经令牌鉴权传输。
- **云同步传什么、不传什么**：云同步只上传 4 张结构化业务表——`viewer_seconds`（含 `member_label` 成员文字标签、`distance_m`、`sound_activity`）、`sessions`、`playback_segments`、`model_calls_audit`；**不上传**摄像头图片、原始录音、人脸特征向量或人脸库文件。如果录入了真实姓名作为成员标签，该文字标签会随同步上行，正式入户部署时建议使用匿名编号作为标签。
- **正式部署建议**：云同步原生协议为 HTTP（可配置 HTTPS 反代），跨公网或多户正式部署时请在中心服务前加 HTTPS 反向代理（或 VPN/内网穿透加密隧道），并为每个家庭建立知情同意记录。

## 仓库结构与常用脚本

```text
board/
  src/                 # 板端核心模块（视觉前端、融合、声音状态、调参大脑、存储、云同步、HTTP、触控 UI）
  src/web_assets/      # 板端/上位机 Web 前端（原生 HTML + JS，无外部 CDN 依赖）
  assets/              # App 图标与应用清单模板
configs/               # 示例配置（settings.example.json 等）与提示词模板（不含真实密钥）
docs/                  # 快速上手、云同步文档与 README 配图
scripts/               # 打包、安装、上位机 Web 后台、评估回放、云同步与压测工具
server/                # 中心服务（center_server.py、analytics.py、mock_mode.py 等，仅依赖 Python 标准库）
tests/                 # 267 项离线单元与集成测试（无需硬件）
```

三部分与目录对应：**松果派固件** = `board/`（打包后上板）＋ `configs/`；**上位机** = `scripts/host_control.py`（及 `scripts/panel_registry.py` 等脚本）；**数据大屏** = `server/`（中心服务与全局大屏 `/analytics`、画像 `/households`）。

常用脚本速查：

| 脚本 | 用途 |
|---|---|
| `scripts/build_bundle.py` | 将板端模块打包为自包含三文件安装包（含密钥扫描） |
| `scripts/board_tool.py` | 上板安全检查与安装：`check-package` / `status` / `set-key` / `install` / `archive` |
| `scripts/host_control.py` | 上位机 Web 后台（`serve`）及命令行 `status` / `start` / `stop` |
| `scripts/setup_secrets.py` | 交互式生成完整 `secrets.json` 并原子写入（`0600`） |
| `scripts/ablation_replay.py` | 离线 `use_vlm` 消融重放，量化 MiniCPM 贡献度 |
| `scripts/evaluate.py` | 离线广告段与逐秒标签评估指标计算并输出 Markdown |
| `scripts/window_report.py` | 按时间窗从 `viewer_seconds` 计算正式注意力指标 |
| `scripts/board_npu_bench.py` | 板端 NPU 延迟/内存基准与真实麦克风采集测试 |
| `scripts/soak_monitor.py` | 长时间稳定性与资源占用采样监控 |
| `scripts/acr_bootstrap.py` | 第三方识台桶与项目初始化辅助 |
| `scripts/make_pseudo_tv.py` / `scripts/fetch_sipeed_dl.py` | 伪电视时间表生成（测试用）/ 松果官方公开模型下载辅助 |
| `scripts/panel_registry.py` | 上位机 Web 后台的多家庭与多设备台账管理 |
| `scripts/simulate_sync.py` | 本地一键模拟云同步闭环（不需要板子） |
| `scripts/cloud_onboard.py` / `scripts/verify_cloud_sync.py` | 真机云同步注册写配置 / 联调验证 |
| `scripts/load_test_sync.py` | 千级设备并发压测（注册/心跳/批次/重放）与三方一致性对账 |
| `scripts/ncm_discover.py` | USB Type-C NCM/RNDIS 直连发现板子 IP 并给出 SSH 本地隧道命令（只读探测、不扫局域网） |
| `scripts/build_ble_service.py` | 离线打包独立单文件 BLE 运维守护程序 `ble_maintaind.py`（纯标准库 D-Bus/BlueZ 实现，含密钥扫描） |
| `scripts/ble_service_tool.py` | Mac 端安装/启停/查看/卸载板端 BLE 运维 systemd 服务（`pineameter-ble-maint.service`，独立于测量 App）；配套 Web Bluetooth 运维网页 `scripts/ble_maintenance.html` |

## 文档

- **[docs/QUICKSTART.md](docs/QUICKSTART.md)**：从环境准备、参数与密钥配置、上板启动、局域网访问令牌、首次使用流程（建档/录入/标定/导出）到隐私清单的完整上手说明。
- **[docs/CLOUD_SYNC_MVP.md](docs/CLOUD_SYNC_MVP.md)**：面向千级并发的中心服务架构与背压/一致性语义、压测方法与实测数据、管理 API 一览、真机接入与生产部署建议。
- **[docs/CENTER_ANALYTICS.md](docs/CENTER_ANALYTICS.md)**：Center 收视份额/时段热力/画像大屏、CSV 导出、可打印汇报页与 Mock 模拟模式说明。
- **[docs/NCM_DIRECT.md](docs/NCM_DIRECT.md)**：无路由器/无 Wi-Fi 场景下用 Type-C USB 网卡直连板子，配合 SSH 本地转发安全访问板端后台（板端 Web 默认只绑 `127.0.0.1` 也不受影响）。
- **[docs/BLE_MAINTENANCE.md](docs/BLE_MAINTENANCE.md)**：BLE 5.4 + Web Bluetooth 现场运维工具——蓝牙快速配 Wi-Fi（自动回滚、密码零回显）、一键体检与脱敏日志、独立守护服务安装与威胁边界说明。
- **[docs/BOARD_APP_OPS.md](docs/BOARD_APP_OPS.md)**：首页图标 App 覆盖升级与备份回滚、原生 `launcher_daemon` 启动链路验收与多 daemon 避坑、板端 Web 回环访问前提，以及 `ai_isp` 生效条件、NPU 切片锁定、断电基线恢复与跨启动滞回说明。

## 已知边界与说明

- 观看距离为单目估算，精度受摆位与镜头视角影响，正式测量前请做卷尺标定；摄像头需固定位置并覆盖主要座位区。
- MiniCPM-V 与 MiniCPM5 通过外部模型 API 调用，离线或无 MAP Key 时端侧 NPU 基础测量仍可运行，但视觉复核、识台（需访问第三方识台云服务）与智能调频不可用，系统会自动降级到本地规则并如实展示状态。
- 中心服务面向单机几千台设备并发场景设计（单写者分组提交、WAL 并发读与有界背压），尚未实现多角色权限体系、OIDC 登录、OTA 固件升级和多机分片集群；热下发配置目前支持心跳间隔、同步间隔、每批行数与封口延迟四项白名单参数。若手工直接 SQL 删除 `records` 行需同步校准计数缓存（详见云同步文档）。
- 本仓库当前未附带开源许可证文件；第三方模型权重、官方开发包与外部服务的许可与使用条款遵循各自官方规定。

<sub>识台服务说明：音频指纹识别由第三方云服务提供，仅在配置 `acr_lcd` 凭据后启用。</sub>
