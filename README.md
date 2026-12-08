# MPEG-TS 双卷校验 / 接合服务

归档送检场景：两卷 MPEG-TS 录像分卷时包计数被重置，直接拼接会在接缝处被误报为
丢包。本服务从**本地只读目录**按文件名选择同一节目、时码已对齐的两卷 TS，先逐卷
校验，只有两卷都通过才允许下载按原顺序接合、且按 PID 接续连续性计数器（CC）的成品。

## 1. 核心规则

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

## 2. 目录结构

```
app/
  mpegts.py        TS 解析、逐卷校验、接缝计算、流式接合
  scratch.py       有界额外暂存（0 上限即纯流式）
  main.py          FastAPI 路由、任务注册表、指标记录
scripts/
  make_samples.py  生成合成样本（接缝回绕/计数器重置/卷内掉包/坏尾包）
  api_examples.sh  三类必交场景的真实 curl 样例
tests/test_api.py  16 项端到端与单元测试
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

`POST /check` / `POST /join` 请求体：

```json
{"volume1": "seam_wrap_v1.ts", "volume2": "seam_wrap_v2.ts", "scratch_limit": 0}
```

文件名仅接受源目录内的裸文件名（拒绝路径分隔符，防目录穿越）。

### 失败响应示例（卷内掉包）

```json
{
  "detail": {
    "message": "校验未通过，拒绝接合/下载",
    "volume2": {
      "volume": "volume_loss_v2.ts",
      "ok": false,
      "findings": [
        {"code": "cc_duplicate", "offset": 564, "pid": 256, "detail": "..."},
        {"code": "cc_gap",        "offset": 940, "pid": 256, "detail": "..."}
      ]
    }
  }
}
```

### 任务指标（GET /jobs/{id}）

| 字段 | 含义 |
| --- | --- |
| `source_bytes_read` | 本次任务从两个源文件**实际读取**的字节数 |
| `scratch_peak_bytes` | 额外暂存文件的**峰值**字节数（`scratch_limit=0` 时恒为 0） |
| `scratch_total_bytes` | 写入暂存文件的累计字节数（滚动段重复计数） |
| `output_packet_count` | 实际输出的 188 字节包数 |

## 5. 样例与测试

```bash
# API 样例（服务启动后；包含接缝回绕、卷内掉包、坏尾包三组）
bash scripts/api_examples.sh

# 测试
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

## 6. 设计边界 / 说明

- 节目相同、时码对齐由调用方保证；服务不解析 PAT/PMT，不做内容级比对。
- 任务注册表为进程内有界结构（默认保留最近 100 个任务），服务重启即清空。
- 单卷发现上限 200 条（`findings_truncated=true` 表示还有更多），避免内存随
  错误数量增长；字节偏移始终是该包在原卷中的起始偏移。
- 适配字段长度校验：AFC=10 时长度必须为 183；AFC=11 时长度 183 会挤没负载；
  任何超过 183 的长度均非法。
