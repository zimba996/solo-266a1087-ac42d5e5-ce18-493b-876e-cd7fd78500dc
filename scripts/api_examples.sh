#!/usr/bin/env bash
#
# MPEG-TS 双卷校验/接合 + PES 取样 API 样例
#
# 前置：
#   1) 已生成样本：python scripts/make_samples.py samples 40
#   2) 已启动服务：docker compose up --build
#   3) 本机有 curl 与 jq（jq 用于读取清单与美化输出）
#
# 覆盖：
#   A. 接缝回绕（两卷均合格 -> 允许下载，零暂存 / 有限暂存两种跑法）
#   B. 卷内掉包（cc_gap + cc_duplicate，/check 报错且 /join 被拒）
#   C. 坏尾包（truncated_tail，/check 报错且 /join 被拒）
#   D. PES 取样：头跨包 + 多 PID 交错（零暂存 / 有限暂存，附字节指标）
#   E. PES 取样：坏样本被拒（报出错包原卷偏移），区间外坏包不妨碍取样
#   F. PES 取样：末条 PES 未闭合（报卷尾偏移），同卷闭合 PES 正常取样
#
# 指标说明（GET /jobs/{id} 与 GET /samples/{id}）：
#   source_bytes_read     本次任务从源文件实际读取（查验）的字节数
#   scratch_peak_bytes    额外暂存文件的峰值字节数（scratch_limit=0 时恒为 0）
#   scratch_total_bytes   写入暂存文件的累计字节数（滚动段会重复计数）

set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
SCRATCH_LIMIT="${SCRATCH_LIMIT:-3008}"   # 默认 3008 = 16 个 188 字节包；设 0 即纯流式
OUT_DIR="${OUT_DIR:-/tmp/ts-joiner-demo}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="${MANIFEST:-$SCRIPT_DIR/../samples/pes_manifest.json}"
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

# ---------------------------------------------------------------------------
# D. PES 取样：头跨包 + 多 PID 交错（pes_interleaved.ts，PES#1 的头 9 字节
#    横跨前两个视频包 3+6，区间内交错音频 PID 与空包）
# ---------------------------------------------------------------------------
VIDEO_PID=$(jq -r '.video_pid' "$MANIFEST")
D_OFF=$(jq -r '.volumes["pes_interleaved.ts"].pes[0].start_offset' "$MANIFEST")
D_SIZE=$(jq -r '.volumes["pes_interleaved.ts"].pes[0].product_bytes' "$MANIFEST")

echo
echo "=== D1. POST /samples 头跨包 PES（视频 PID=$VIDEO_PID，首包偏移 $D_OFF，零暂存） ==="
SAMPLE_D=$(curl -sS -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_interleaved.ts\",\"pid\":$VIDEO_PID,\"offset\":$D_OFF,\"scratch_limit\":0}")
echo "$SAMPLE_D" | j
SID_D=$(echo "$SAMPLE_D" | jq -r .job_id)

echo
echo "=== D2. 下载 PES 成品（只含原 PES 头与负载） ==="
curl -sS -D "$OUT_DIR/headers_pes_zero.txt" -o "$OUT_DIR/pes_interleaved_1.pes" \
  "$BASE/samples/$SID_D/download"
cat "$OUT_DIR/headers_pes_zero.txt"
echo "saved: $OUT_DIR/pes_interleaved_1.pes ($(stat -c%s "$OUT_DIR/pes_interleaved_1.pes") bytes, 清单记录 $D_SIZE bytes)"
echo "PES 头 9 字节: $(head -c 9 "$OUT_DIR/pes_interleaved_1.pes" | od -An -tx1)"

echo
echo "=== D3. 取样任务指标（源文件实读字节 / 暂存峰值字节） ==="
curl -sS "$BASE/samples/$SID_D" | j

echo
echo "=== D4. 同一 PES，设置额外暂存上限 300 字节（非 188 整数倍） ==="
SAMPLE_D4=$(curl -sS -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_interleaved.ts\",\"pid\":$VIDEO_PID,\"offset\":$D_OFF,\"scratch_limit\":300}")
SID_D4=$(echo "$SAMPLE_D4" | jq -r .job_id)
curl -sS -o "$OUT_DIR/pes_interleaved_1_buffered.pes" "$BASE/samples/$SID_D4/download"
curl -sS "$BASE/samples/$SID_D4" | j
echo "两种暂存方式成品字节级一致：$(cmp -s "$OUT_DIR/pes_interleaved_1.pes" "$OUT_DIR/pes_interleaved_1_buffered.pes" && echo yes || echo no)"

# ---------------------------------------------------------------------------
# E. PES 取样：坏样本被拒（报出错包原卷偏移），区间外坏包不妨碍取样
#    （pes_defects.ts：坏同步字 @PES#2 区间、TEI @PES#3 区间、CC 跳变 @PES#4 区间）
# ---------------------------------------------------------------------------
E_BAD_SYNC=$(jq -r '.volumes["pes_defects.ts"].defects[0].offset' "$MANIFEST")
E_TEI=$(jq -r '.volumes["pes_defects.ts"].defects[1].offset' "$MANIFEST")
E_CC=$(jq -r '.volumes["pes_defects.ts"].defects[2].offset' "$MANIFEST")
E_OFF2=$(jq -r '.volumes["pes_defects.ts"].pes[1].start_offset' "$MANIFEST")
E_OFF3=$(jq -r '.volumes["pes_defects.ts"].pes[2].start_offset' "$MANIFEST")
E_OFF4=$(jq -r '.volumes["pes_defects.ts"].pes[3].start_offset' "$MANIFEST")
E_OFF5=$(jq -r '.volumes["pes_defects.ts"].pes[4].start_offset' "$MANIFEST")
E_OFF1=$(jq -r '.volumes["pes_defects.ts"].pes[0].start_offset' "$MANIFEST")

echo
echo "=== E1. PES#2 区间内含坏同步字（@$E_BAD_SYNC），应被拒绝（HTTP 409） ==="
curl -sS -o "$OUT_DIR/sample_bad_sync.json" -w "HTTP %{http_code}\n" -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_defects.ts\",\"pid\":$VIDEO_PID,\"offset\":$E_OFF2,\"scratch_limit\":0}"
cat "$OUT_DIR/sample_bad_sync.json" | j

echo
echo "=== E2. PES#3 区间内目标 PID 带传输错误标志（@$E_TEI），应被拒绝 ==="
curl -sS -o "$OUT_DIR/sample_tei.json" -w "HTTP %{http_code}\n" -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_defects.ts\",\"pid\":$VIDEO_PID,\"offset\":$E_OFF3,\"scratch_limit\":0}"
cat "$OUT_DIR/sample_tei.json" | j

echo
echo "=== E3. PES#4 区间内连续计数跳变（@$E_CC），应被拒绝 ==="
curl -sS -o "$OUT_DIR/sample_cc.json" -w "HTTP %{http_code}\n" -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_defects.ts\",\"pid\":$VIDEO_PID,\"offset\":$E_OFF4,\"scratch_limit\":0}"
cat "$OUT_DIR/sample_cc.json" | j

echo
echo "=== E4. 坏样本之后正常取样：PES#5 区间在所有坏包之后 ==="
SAMPLE_E=$(curl -sS -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_defects.ts\",\"pid\":$VIDEO_PID,\"offset\":$E_OFF5,\"scratch_limit\":0}")
echo "$SAMPLE_E" | j
SID_E=$(echo "$SAMPLE_E" | jq -r .job_id)
curl -sS -o "$OUT_DIR/pes_defects_5.pes" "$BASE/samples/$SID_E/download"
echo "saved: $OUT_DIR/pes_defects_5.pes ($(stat -c%s "$OUT_DIR/pes_defects_5.pes") bytes)"
curl -sS "$BASE/samples/$SID_E" | j

echo
echo "=== E5. PES#1 区间在所有坏包之前，同样正常取样 ==="
curl -sS -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_defects.ts\",\"pid\":$VIDEO_PID,\"offset\":$E_OFF1,\"scratch_limit\":0}" | j

# ---------------------------------------------------------------------------
# F. PES 取样：末条 PES 未闭合（pes_unclosed.ts，到卷尾仍无下一条起始包）
# ---------------------------------------------------------------------------
F_END=$(jq -r '.volumes["pes_unclosed.ts"].volume_end_offset' "$MANIFEST")
F_OFF2=$(jq -r '.volumes["pes_unclosed.ts"].pes[1].start_offset' "$MANIFEST")
F_OFF1=$(jq -r '.volumes["pes_unclosed.ts"].pes[0].start_offset' "$MANIFEST")

echo
echo "=== F1. 末条 PES 未闭合，应报卷尾偏移 @$F_END 并拒绝（HTTP 409） ==="
curl -sS -o "$OUT_DIR/sample_unclosed.json" -w "HTTP %{http_code}\n" -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_unclosed.ts\",\"pid\":$VIDEO_PID,\"offset\":$F_OFF2,\"scratch_limit\":0}"
cat "$OUT_DIR/sample_unclosed.json" | j

echo
echo "=== F2. 同卷已闭合的 PES#1 正常取样 ==="
SAMPLE_F=$(curl -sS -X POST "$BASE/samples" \
  -H 'Content-Type: application/json' \
  -d "{\"volume\":\"pes_unclosed.ts\",\"pid\":$VIDEO_PID,\"offset\":$F_OFF1,\"scratch_limit\":0}")
echo "$SAMPLE_F" | j
SID_F=$(echo "$SAMPLE_F" | jq -r .job_id)
curl -sS -o "$OUT_DIR/pes_unclosed_1.pes" "$BASE/samples/$SID_F/download"
echo "saved: $OUT_DIR/pes_unclosed_1.pes ($(stat -c%s "$OUT_DIR/pes_unclosed_1.pes") bytes)"
curl -sS "$BASE/samples/$SID_F" | j

echo
echo "样例执行完毕，输出目录: $OUT_DIR"
