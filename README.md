# MPEG-TS 双卷校验 / 接合 / PES 取样服务

归档送检场景：两卷 MPEG-TS 录像分卷时包计数被重置，直接拼接会在接缝处被误报为
丢包。本服务从**本地只读目录**按文件名选择同一节目、时码已对齐的两卷 TS，先逐卷
校验，只有两卷都通过才允许下载按原顺序接合、且按 PID 接续连续性计数器（CC）的成品。

播控排查场景：从坏录像归档卷中取一条视频 PES 交给解码器离线分析。凭**卷名、视频
PID、首包的原卷字节偏移**，服务定位长度字段为 0 的视频 PES，对区间逐包校验，
通过后才允许下载只含原 PES 头与负载的成品（PES 头可跨包）。

## 1. 核心规则

### 双卷校验与接合

- 只接受 188 字节固定包长：`0x47` 同步字，尾包不足 188 字节报 `truncated_tail`。
- 连续性计数器按 **PID 独立、模 16 回绕**：
  - **带负载包**（AFC=01/11）CC 必须 `+1 mod 16`；相等报 `cc_duplicate`，
    其余不连续报 `cc_gap`；
  - **无负载包**（AFC=10，仅适配字段）CC 必须与上一包保持不变，变动报 `cc_gap`；
  - **空包**（PID 0x1FFF）不参与任何计数，也不建 PID 状态。
- 检测项（均返回卷名 + 原文件字节偏移）：
  `bad_sync`、`cc_gap`、`cc_duplicate`、`discontinuity_indicator`、
  `bad_adaptation_length`、`reserved_adaptation_control`、`truncated_tail`。
- 接合：
  - 第一卷**逐字节原样**输出；
  - 仅改写第二卷中需要接续的 PID 的 CC（每个 PID 加固定模 16 增量），
    第一卷独有/第二卷新增的 PID 不动；
  - 第二卷首包带负载时目标 CC = 卷一末 CC `+1 mod 16`；无负载时目标 CC = 卷一末 CC；
  - 接缝正好 15→0 时识别为回绕（`wraps=true`，增量 0，无需改写）。
- 流式处理：固定大小分块读取（默认 1024 包/块 = 192,512 字节），只保留每 PID
  常量级状态，**工作内存不随卷长增长**。
- 额外暂存：值班员可在任务上设 `scratch_limit` 字节上限；
  - `0`（默认）= 纯流式，从不创建暂存文件；
  - `>0` = 输出分块写入滚动暂存段，达到上限即排空释放，峰值不超过该上限；
  - 任务记录 `source_bytes_read`（源文件实读字节）与
    `scratch_peak_bytes`（暂存文件峰值字节）。

### PES 取样

- 请求指定卷名、视频 PID 和首包的原卷字节偏移（188 的整数倍）；该位置**必须**
  是这条 PES 的起点：同步字正常、属于目标 PID、带 PUSI 且带负载，负载以
  `00 00 01` 起始、stream_id 为视频（`0xE0..0xEF`）、**PES_packet_length = 0**。
  PES 头可以横跨多个 TS 包，服务跨包拼齐 6 字节固定头再判定。
- **结束边界**：同 PID 的下一个带负载的起始包（PUSI）。成品只含原 PES 头与负载
  （剥掉 TS 包头与适配字段），边界包本身不属于成品。
- **校验区间**为起点到结束包（含）：任何包坏同步字，或目标 PID 包的传输错误
  标志（TEI）、包结构（适配字段控制/长度）、连续计数异常，即报出错包的
  **原卷偏移**并拒绝下载（HTTP 409）。区间外的坏包根本不会被读到，不妨碍取样。
- 尾包截断报残包偏移（`truncated_tail`）；到卷尾仍未闭合报**卷尾偏移**
  （`unclosed_pes`）；均拒绝下载。
- 取样只从指定偏移**定位读取**到结束包为止，不整卷扫描；工作内存不随样本变长，
  额外暂存与接合共用同一套有界滚动段机制，`scratch_limit=0` 为纯流式。

## 2. 目录结构

```
app/
  mpegts.py        TS 解析、逐卷校验、接缝计算、流式接合
  pes.py           视频 PES 区间扫描校验与流式提取
  scratch.py       有界额外暂存（0 上限即纯流式）
  main.py          FastAPI 路由、任务注册表、指标记录
scripts/
  make_samples.py  生成合成样本（接缝/掉包/坏尾包 + PES 交错/缺陷/未闭合）
  api_examples.sh  必交场景的真实 curl 样例（A~F 六组）
tests/test_api.py  30 项端到端与单元测试
Dockerfile, docker-compose.yml
```

## 3. Docker Compose 启动

```bash
# 1. 准备样本（也可把真实只读卷目录替换挂载到 ./samples）
python scripts/make_samples.py samples 40

# 2. 构建并启动（源目录以只读方式挂载）
docker compose up --build
# 服务监听 http://127.0.0.1:8000，交互文档 /docs
```

Compose 挂载：`./samples -> /data/source:ro`（只读）、`./scratch -> /data/scratch`。
可用环境变量（前缀 `TS_`）：`TS_SOURCE_DIR`、`TS_SCRATCH_DIR`、`TS_CHUNK_PACKETS`。

## 4. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 健康检查与运行参数 |
| GET | `/volumes` | 列出只读源目录内可选 `.ts` 文件 |
| POST | `/check` | 校验两卷并给出接缝信息；**只校验不下载** |
| POST | `/join` | 两卷均通过才创建接合任务，否则 409 |
| GET | `/jobs/{id}` | 任务状态与字节指标 |
| GET | `/jobs/{id}/download` | 流式下载接合成品（下载前会复检） |
| POST | `/samples` | 校验 PES 区间并创建取样任务，否则 409 |
| GET | `/samples/{id}` | 取样任务状态与字节指标 |
| GET | `/samples/{id}/download` | 流式下载 PES 成品（下载前会复检区间） |

`POST /check` / `POST /join` 请求体：

```json
{"volume1": "seam_wrap_v1.ts", "volume2": "seam_wrap_v2.ts", "scratch_limit": 0}
```

`POST /samples` 请求体（`offset` 必须是 188 的整数倍）：

```json
{"volume": "pes_interleaved.ts", "pid": 256, "offset": 188, "scratch_limit": 0}
```

文件名仅接受源目录内的裸文件名（拒绝路径分隔符，防目录穿越）。

### 取样失败响应示例（区间内坏同步字）

```json
{
  "detail": {
    "message": "取样校验未通过，拒绝取样/下载",
    "scan": {
      "volume": "pes_defects.ts", "pid": 256, "start_offset": 564, "ok": false,
      "findings": [
        {"code": "bad_sync", "offset": 752, "pid": null,
         "detail": "sync byte 0x48, expected 0x47"}
      ]
    }
  }
}
```

取样专用检测码：`not_pes_start`（指定位置不是该 PES 起点 / PID 不符）、
`bad_pes_header`（缺少 `00 00 01` 前缀或头被下一条 PES 截断）、
`not_video_stream`（stream_id 非视频）、`pes_length_nonzero`（长度字段非 0）、
`transport_error`（目标 PID 的 TEI 置位）、`unclosed_pes`（到卷尾未闭合，
偏移为卷尾）、`start_offset_beyond_end`（起点超出卷尾）；结构/计数类
（`bad_sync`、`reserved_adaptation_control`、`bad_adaptation_length`、
`cc_gap`、`cc_duplicate`、`truncated_tail`）与整卷校验同一套规则。

### 任务指标（GET /jobs/{id} 与 GET /samples/{id}）

| 字段 | 含义 |
| --- | --- |
| `source_bytes_read` | 本次任务从源文件**实际查验**的字节数（取样为校验扫描 + 提取两遍之和） |
| `scratch_peak_bytes` | 额外暂存文件的**峰值**字节数（`scratch_limit=0` 时恒为 0） |
| `scratch_total_bytes` | 写入暂存文件的累计字节数（滚动段重复计数） |
| `output_packet_count` | 接合任务实际输出的 188 字节包数 |
| `size_bytes` | 成品字节数（取样即 PES 头 + 负载长度） |

## 5. 样例与测试

```bash
# API 样例（服务启动后；A 接缝回绕 / B 卷内掉包 / C 坏尾包 /
#   D 头跨包多 PID 交错取样 / E 坏样本拒绝与区间外坏包 / F 末条未闭合）
bash scripts/api_examples.sh

# 测试
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

PES 样本由 `scripts/make_samples.py` 生成，各 PES 起点偏移、成品长度与坏包
位置记录在 `samples/pes_manifest.json`，`api_examples.sh` 直接读取：

- `pes_interleaved.ts`：视频/音频/空包三 PID 交错；PES#1 的 9 字节头横跨
  前两个视频包（3+6）；PES#3 到卷尾未闭合（有限归档卷的最后一条 PES 必然未闭合）。
- `pes_defects.ts`：坏同步字、TEI、CC 跳变分别落在 PES#2/#3/#4 区间内；
  PES#1（坏包之前）与 PES#5（坏包之后）取样正常。该卷整卷 `/check` 必然失败，
  但区间取样不受影响。
- `pes_unclosed.ts`：末条 PES 到卷尾未闭合，取样报卷尾偏移；PES#1 正常。

## 6. 设计边界 / 说明

- 节目相同、时码对齐由调用方保证；服务不解析 PAT/PMT，不做内容级比对。
- 取样只校验区间内的包：目标 PID 的 CC 从起点包开始计，区间之前的计数
  历史不可知也不影响取样。
- 任务注册表为进程内有界结构（默认保留最近 100 个任务），服务重启即清空。
- 单卷发现上限 200 条（`findings_truncated=true` 表示还有更多），避免内存随
  错误数量增长；取样扫描在首个致命错误处停止（反正拒绝下载，一条精确位置
  胜过一长串清单）。字节偏移始终是该包在原卷中的起始偏移。
- 适配字段长度校验：AFC=10 时长度必须为 183；AFC=11 时长度 183 会挤没负载；
  任何超过 183 的长度均非法。

