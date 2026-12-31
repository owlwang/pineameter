# 真机实时会话原始接口证据（2026-12-31）

本目录文件均为松果派（MaixCAM2 / AX630C）真机运行期间接口或 SQLite 记录的**原始 JSON 输出**（除 `api_replay_sample_first60s.json` 截取前 60 秒作为结构样例外，其余 `api_state` / `api_dashboard` / `model_calls_audit` 文件未做任何字段删改；仅在展示代码导出审计表时不导出任何鉴权密钥列——审计表本身无密钥字段）。

采集背景：
- 环境：测试人员真人坐在电视下方机位前，电视播放 **CCTV1**（非 Mock）。
- 会话 ID：`sess_20261231_215343`。
- 时间窗口：`2026-12-31 22:07:15` ~ `22:07:38` 附近（以各 JSON 内 `ts_ms` / `ts_sec` 字段为准）。
- 相关截图：视频片尾实机演示段与 PPT 上位机实拍页均来自同一时段，画面中的人脸与衣物标识已打像素马赛克。

## 文件说明

| 文件 | 内容 | 可重点核对的字段 |
|---|---|---|
| `*_api_state.json`（3 份不同时间点） | 板端 `/api/state` 原样返回 | `channel.locked=true` 与 `channel_name="CCTV1"`（识台锁定与防抖统计 `calls`/`ok`/`no_match`）、`vlm.last_raw`（MiniCPM-V 原始 JSON 字符串）、`vlm.model="MiniCPM-V-4.7-1B"`、`dwell.gated_vlm_skips`（驻留门控拦截次数）、`ai_isp_state`（auto 曝光定档）、`power_state`（电量/市电）、`system.rows_written`（落库行数） |
| `*_api_dashboard.json`（3 份） | 板端 `/api/dashboard` 原样返回 | `live.viewers`（在场观众的姿势、严格 `facing_tv`、`gaze_target`、表情、距离）与 `live.active_segment` |
| `model_calls_audit_last20.json` | SQLite `model_calls_audit` 最近 20 条调用审计 | `model_id`、`latency_ms`、`ok`、`error_type`、`tokens_in` / `tokens_out`（存在失败与成功并存时本地降级与门控策略的原始痕迹） |
| `api_replay_sample_first60s.json` | 新增 `/api/replay` 历史回放接口前 60 秒样本 | 每秒 `present` / `facing` / `avg_dist` / `channel` / `viewers` 结构 |
| `ablation_contrib_session_173153.json` | 板端历史长会话（6,972 秒、900 次 VLM 事件）当前代码 `compute_vlm_contribution` 离线重放结果 | 纯本地几何先验 vs 接入 MiniCPM-V：姿势明确率 `0% → 93.31%`、表情明确率 `0% → 66.33%`、严格面向屏幕 `0 → 2472` 人·秒 |
| `ablation_contrib_session_200440.json` | 另一段真机会话（1,790 秒、346 次 VLM 事件）离线重放结果 | 姿势明确率 `0% → 92.75%`、表情明确率 `30.19% → 95.15%` |

## 口径声明（不夸大）

1. 离线回放反映「同一批录制事件在本地几何先验与加入 MiniCPM-V 复核两种条件下的融合标签差异」，属单户小样本历史会话重放，不外推为所有家庭环境下的固定准确率。
2. 大屏多户规模化展示使用显式标注的 MOCK 模拟器数据（入户条件限制无法短期组织几百上千户真实家庭），中心后端承载能力另由 `scripts/load_test_sync.py` 3000 / 5000 台模拟设备并发压测验证（0 丢失、计数一致）。
3. `SHA256SUMS.txt` 记录本目录 JSON 文件的 SHA-256，可用于核对文件未被改动。
