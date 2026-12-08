#!/usr/bin/env bash
#
# MPEG-TS 双卷校验/接合 API 样例
#
# 前置：
#   1) 已生成样本：python scripts/make_samples.py samples 40
#   2) 已启动服务：docker compose up --build
#   3) 本机有 curl 与 jq（jq 仅用于美化输出，可去掉）
#
# 覆盖：
#   A. 接缝回绕（两卷均合格 -> 允许下载，零暂存 / 有限暂存两种跑法）
#   B. 卷内掉包（cc_gap + cc_duplicate，/check 报错且 /join 被拒）
#   C. 坏尾包（truncated_tail，/check 报错且 /join 被拒）
#
# 指标说明（GET /jobs/{id}）：
#   source_bytes_read     本次任务从两个源文件实际读取的字节数
#   scratch_peak_bytes    额外暂存文件的峰值字节数（scratch_limit=0 时恒为 0）
#   scratch_total_bytes   写入暂存文件的累计字节数（滚动段会重复计数）

set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
SCRATCH_LIMIT="${SCRATCH_LIMIT:-3008}"   # 默认 3008 = 16 个 188 字节包；设 0 即纯流式
OUT_DIR="${OUT_DIR:-/tmp/ts-joiner-demo}"
mkdir -p "$OUT_DIR"

j() { jq . 2>/dev/null || cat; }

echo "=== 0. 健康检查与可选卷列表 ==="
curl -sS "$BASE/" | j
curl -sS "$BASE/volumes" | j

# ---------------------------------------------------------------------------
# A. 接缝回绕：两卷都合格，允许下载
# ---------------------------------------------------------------------------
echo
echo "=== A1. /check 接缝回绕（只校验，不下载） ==="
curl -sS -X POST "$BASE/check" \
  -H 'Content-Type: application/json' \
  -d '{"volume1":"seam_wrap_v1.ts","volume2":"seam_wrap_v2.ts"}' | j

echo
echo "=== A2. /join 建立接缝回绕接合任务（scratch_limit=0 纯流式） ==="
JOB_ZERO=$(curl -sS -X POST "$BASE/join" \
  -H 'Content-Type: application/json' \
  -d '{"volume1":"seam_wrap_v1.ts","volume2":"seam_wrap_v2.ts","scratch_limit":0}')
echo "$JOB_ZERO" | j
JOB_ID_ZERO=$(echo "$JOB_ZERO" | jq -r .job_id)

echo
echo "=== A3. 下载接合成品（零暂存） ==="
curl -sS -D "$OUT_DIR/headers_zero.txt" -o "$OUT_DIR/joined_zero_scratch.ts" \
  "$BASE/jobs/$JOB_ID_ZERO/download"
cat "$OUT_DIR/headers_zero.txt"
echo "saved: $OUT_DIR/joined_zero_scratch.ts ($(stat -c%s "$OUT_DIR/joined_zero_scratch.ts") bytes)"

echo
echo "=== A4. 任务指标（源文件实读字节 / 暂存峰值字节） ==="
curl -sS "$BASE/jobs/$JOB_ID_ZERO" | j

echo
echo "=== A5. 同样任务，但设置额外暂存上限 ${SCRATCH_LIMIT} 字节 ==="
JOB_BUF=$(curl -sS -X POST "$BASE/join" \
  -H 'Content-Type: application/json' \
  -d "{\"volume1\":\"seam_wrap_v1.ts\",\"volume2\":\"seam_wrap_v2.ts\",\"scratch_limit\":$SCRATCH_LIMIT}")
echo "$JOB_BUF" | j
JOB_ID_BUF=$(echo "$JOB_BUF" | jq -r .job_id)
curl -sS -D "$OUT_DIR/headers_buf.txt" -o "$OUT_DIR/joined_buffered.ts" \
  "$BASE/jobs/$JOB_ID_BUF/download"
curl -sS "$BASE/jobs/$JOB_ID_BUF" | j
echo "两份成品字节级一致：$(cmp -s "$OUT_DIR/joined_zero_scratch.ts" "$OUT_DIR/joined_buffered.ts" && echo yes || echo no)"

# ---------------------------------------------------------------------------
# B. 卷内掉包：/check 报 cc_gap / cc_duplicate，/join 返回 409
# ---------------------------------------------------------------------------
echo
echo "=== B1. /check 卷内掉包（返回卷名与原文件字节偏移） ==="
curl -sS -X POST "$BASE/check" \
  -H 'Content-Type: application/json' \
  -d '{"volume1":"volume_loss_v1.ts","volume2":"volume_loss_v2.ts"}' | j

echo
echo "=== B2. /join 应被拒绝（HTTP 409，无下载） ==="
curl -sS -o "$OUT_DIR/join_loss.json" -w "HTTP %{http_code}\n" -X POST "$BASE/join" \
  -H 'Content-Type: application/json' \
  -d '{"volume1":"volume_loss_v1.ts","volume2":"volume_loss_v2.ts","scratch_limit":0}'
cat "$OUT_DIR/join_loss.json" | j

# ---------------------------------------------------------------------------
# C. 坏尾包：truncated_tail，/join 返回 409
# ---------------------------------------------------------------------------
echo
echo "=== C1. /check 坏尾包 ==="
curl -sS -X POST "$BASE/check" \
  -H 'Content-Type: application/json' \
  -d '{"volume1":"bad_tail_v1.ts","volume2":"bad_tail_v2.ts"}' | j

echo
echo "=== C2. /join 应被拒绝（HTTP 409，无下载） ==="
curl -sS -o "$OUT_DIR/join_tail.json" -w "HTTP %{http_code}\n" -X POST "$BASE/join" \
  -H 'Content-Type: application/json' \
  -d '{"volume1":"bad_tail_v1.ts","volume2":"bad_tail_v2.ts","scratch_limit":0}'
cat "$OUT_DIR/join_tail.json" | j

echo
echo "样例执行完毕，输出目录: $OUT_DIR"
