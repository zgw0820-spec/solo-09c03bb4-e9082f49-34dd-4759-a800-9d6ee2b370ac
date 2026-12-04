#!/usr/bin/env bash
#
# API examples for the cold-archive byte-range reader.
#
# Runs three headline scenarios against a live service and verifies the
# returned bytes against the pristine source recordings in data/source:
#
#   1. direct read          -> healthy archive, bytes match the master
#   2. bad-slice recovery   -> corrupted data slice rebuilt via XOR
#   3. recovery failure     -> 409 JSON with the first unrecoverable offset,
#                              no partial recording
#
# Plus a range-boundary rejection check.
#
# Usage:
#   bash examples/api_examples.sh
#   BASE_URL=http://localhost:8000 DATA_DIR=/path/to/data bash examples/api_examples.sh
#
# Requirements on the host: curl, cmp, sha256sum, tail, head, grep, stat.

set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DATA_DIR="${DATA_DIR:-$REPO_ROOT/data}"
OUT_DIR="${OUT_DIR:-/tmp/cold-archive-examples}"

PASS=0
FAIL=0

mkdir -p "$OUT_DIR"

log()  { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
step() { printf '\033[1;33m$ %s\033[0m\n' "$*"; }
ok()   { printf '  \033[1;32mPASS\033[0m %s\n' "$*"; PASS=$((PASS + 1)); }
bad()  { printf '  \033[1;31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL + 1)); }

# Extract a top-level scalar field from a small JSON document without python.
json_field() { # $1 = file, $2 = key
  grep -o "\"$2\"[[:space:]]*:[[:space:]]*[^,}]*" "$1" 2>/dev/null \
    | head -1 \
    | sed 's/.*:[[:space:]]*//' \
    | sed 's/^"//; s/"$//'
}

# Extract exactly length bytes of the pristine source at byte offset.
expected_range() { # $1=archive_id $2=offset $3=length $4=out_file
  tail -c +$(( $2 + 1 )) "$DATA_DIR/source/$1.bin" | head -c "$3" > "$4"
}

check_payload_matches_source() { # id offset length actual_file label
  local id="$1" off="$2" len="$3" actual="$4" label="$5"
  local expected="$OUT_DIR/expected-$id-$off-$len.bin"
  expected_range "$id" "$off" "$len" "$expected"
  local actual_size expected_size
  actual_size=$(stat -c%s "$actual")
  expected_size=$(stat -c%s "$expected")
  if [ "$actual_size" != "$len" ]; then
    bad "$label: response size $actual_size != requested $len"
    return 1
  fi
  if [ "$expected_size" != "$len" ]; then
    bad "$label: source extract size $expected_size != $len (is DATA_DIR correct? $DATA_DIR)"
    return 1
  fi
  if cmp -s "$expected" "$actual"; then
    ok "$label: $len bytes byte-for-byte equal to data/source/$id.bin[$off:$((off+len))]"
  else
    bad "$label: payload differs from pristine source"
    cmp -l "$expected" "$actual" | head -5 || true
    return 1
  fi
}

# Wait for /health.
log "等待服务就绪: $BASE_URL/health"
ready=0
for i in $(seq 1 60); do
  if curl -fsS --max-time 3 "$BASE_URL/health" > "$OUT_DIR/health.json" 2>/dev/null; then
    ready=1; break
  fi
  sleep 1
done
if [ "$ready" != "1" ]; then
  echo "服务不可达: $BASE_URL/health" >&2
  cat "$OUT_DIR/health.json" 2>/dev/null || true
  exit 2
fi
cat "$OUT_DIR/health.json"; echo

# ---------------------------------------------------------------------------
# Scenario 0: catalogue
# ---------------------------------------------------------------------------
log "场景 0: 清单 / 档案列表"
step "curl -sS $BASE_URL/v1/archives"
curl -sS "$BASE_URL/v1/archives" | tee "$OUT_DIR/archives.json"
echo

# ---------------------------------------------------------------------------
# Scenario 1: direct read (crosses the data0/data1 boundary in one stripe)
# ---------------------------------------------------------------------------
log "场景 1: 直读（健康档 demo，跨 data0/data1 边界）"
ID=demo; OFF=100000; LEN=50000
URL="$BASE_URL/read?archive_id=$ID&offset=$OFF&length=$LEN"
step "curl -sS -D $OUT_DIR/direct.hdr -o $OUT_DIR/direct.bin '$URL'"
CODE=$(curl -sS --max-time 120 -D "$OUT_DIR/direct.hdr" -o "$OUT_DIR/direct.bin" -w '%{http_code}' "$URL")
echo "HTTP $CODE"
grep -iE '^(content-length|x-archive-id|x-original-length|x-payload-sha256|x-stripes-read|x-recovery-events):' "$OUT_DIR/direct.hdr" || true
if [ "$CODE" = "200" ]; then
  ok "直读返回 200"
  check_payload_matches_source "$ID" "$OFF" "$LEN" "$OUT_DIR/direct.bin" "直读" || true
  HDR_SHA=$(grep -i '^x-payload-sha256:' "$OUT_DIR/direct.hdr" | tr -d '\r' | awk '{print $2}')
  BODY_SHA=$(sha256sum "$OUT_DIR/direct.bin" | awk '{print $1}')
  if [ "$HDR_SHA" = "$BODY_SHA" ]; then
    ok "X-Payload-SHA256 与响应体一致 ($BODY_SHA)"
  else
    bad "载荷哈希不一致 header=$HDR_SHA body=$BODY_SHA"
  fi
  if grep -qi '^x-recovery-events: -' "$OUT_DIR/direct.hdr"; then
    ok "健康档未触发恢复 (X-Recovery-Events: -)"
  else
    bad "健康档出现意外恢复事件: $(grep -i '^x-recovery-events:' "$OUT_DIR/direct.hdr")"
  fi
else
  bad "直读期望 200，实际 $CODE"; cat "$OUT_DIR/direct.bin"
fi

# Tail padding edge: last stripe's valid tail must not include zero padding.
log "场景 1b: 末条带尾部（读到原长结尾，不含补零）"
OFF=999000; LEN=1000
URL="$BASE_URL/read?archive_id=demo&offset=$OFF&length=$LEN"
step "curl -sS -o $OUT_DIR/tail.bin '$URL'"
CODE=$(curl -sS --max-time 120 -o "$OUT_DIR/tail.bin" -w '%{http_code}' "$URL")
echo "HTTP $CODE"
if [ "$CODE" = "200" ]; then
  check_payload_matches_source demo "$OFF" "$LEN" "$OUT_DIR/tail.bin" "尾部读取" || true
else
  bad "尾部读取期望 200，实际 $CODE"; cat "$OUT_DIR/tail.bin"
fi

# ---------------------------------------------------------------------------
# Scenario 2: bad-slice recovery
# ---------------------------------------------------------------------------
log "场景 2: 坏片恢复（demo-recover  stripe=1 data0 校验失败 -> XOR 还原）"
ID=demo-recover; OFF=262144; LEN=131072   # exactly stripe 1's data0 slice
URL="$BASE_URL/read?archive_id=$ID&offset=$OFF&length=$LEN"
step "curl -sS -D $OUT_DIR/recover.hdr -o $OUT_DIR/recover.bin '$URL'"
CODE=$(curl -sS --max-time 120 -D "$OUT_DIR/recover.hdr" -o "$OUT_DIR/recover.bin" -w '%{http_code}' "$URL")
echo "HTTP $CODE"
grep -iE '^(x-stripes-read|x-direct-slices|x-recovered-slices|x-recovery-events|x-payload-sha256):' "$OUT_DIR/recover.hdr" || true
if [ "$CODE" = "200" ]; then
  ok "坏片恢复后返回 200（坏片没有挡住可读录像）"
  check_payload_matches_source "$ID" "$OFF" "$LEN" "$OUT_DIR/recover.bin" "坏片恢复" || true
  if grep -qi 'stripe=1:data0:recovered' "$OUT_DIR/recover.hdr"; then
    ok "响应头记录了 stripe=1:data0 的恢复事件"
  else
    bad "响应头缺少 stripe=1:data0:recovered 事件"
  fi
  if grep -qi '^x-recovered-slices: stripe=1:data0' "$OUT_DIR/recover.hdr"; then
    ok "X-Recovered-Slices 指出还原片 stripe=1:data0"
  else
    bad "X-Recovered-Slices 内容不符: $(grep -i '^x-recovered-slices:' "$OUT_DIR/recover.hdr")"
  fi
else
  bad "恢复场景期望 200，实际 $CODE"; cat "$OUT_DIR/recover.bin"
fi

# ---------------------------------------------------------------------------
# Scenario 3: unrecoverable -> first offset, no partial recording
# ---------------------------------------------------------------------------
log "场景 3: 恢复失败（demo-failed stripe=2 data1 与 parity 同损）"
ID=demo-failed; OFF=600000; LEN=180000
URL="$BASE_URL/read?archive_id=$ID&offset=$OFF&length=$LEN"
step "curl -sS -D $OUT_DIR/fail.hdr -o $OUT_DIR/fail.json -w '%{http_code}' '$URL'"
CODE=$(curl -sS --max-time 120 -D "$OUT_DIR/fail.hdr" -o "$OUT_DIR/fail.json" -w '%{http_code}' "$URL")
echo "HTTP $CODE"
echo "--- error body ---"; cat "$OUT_DIR/fail.json"; echo
CTYPE=$(grep -i '^content-type:' "$OUT_DIR/fail.hdr" | tr -d '\r' | awk '{print $2}')
if [ "$CODE" = "409" ]; then
  ok "恢复失败返回 409 Conflict"
else
  bad "恢复失败期望 409，实际 $CODE"
fi
if echo "$CTYPE" | grep -qi 'application/json'; then
  ok "错误响应为 JSON（不是半段录像字节流）"
else
  bad "错误响应 Content-Type 不是 JSON: $CTYPE"
fi
ERR_CODE=$(json_field "$OUT_DIR/fail.json" code)
ERR_OFFSET=$(json_field "$OUT_DIR/fail.json" offset)
ERR_STRIPE=$(json_field "$OUT_DIR/fail.json" stripe)
ERR_ROLE=$(json_field "$OUT_DIR/fail.json" slice_role)
ERR_REASON=$(json_field "$OUT_DIR/fail.json" reason)
echo "  code=$ERR_CODE offset=$ERR_OFFSET stripe=$ERR_STRIPE role=$ERR_ROLE reason=$ERR_REASON"
if [ "$ERR_CODE" = "unrecoverable_slice" ]; then ok "错误码 = unrecoverable_slice"; else bad "错误码不符: $ERR_CODE"; fi
if [ "$ERR_OFFSET" = "655360" ]; then ok "第一个不可恢复字节偏移 = 655360 (stripe2 data1 起点)"; else bad "offset 期望 655360，实际 $ERR_OFFSET"; fi
if [ "$ERR_STRIPE" = "2" ] && [ "$ERR_ROLE" = "data1" ]; then ok "定位到 stripe=2 data1"; else bad "定位不符: stripe=$ERR_STRIPE role=$ERR_ROLE"; fi
if [ "$ERR_REASON" = "helper_checksum_failed" ]; then ok "原因 = 辅助片 parity 校验失败（三者无法全部通过）"; else bad "reason 不符: $ERR_REASON"; fi
FAIL_BODY_SIZE=$(stat -c%s "$OUT_DIR/fail.json")
if [ "$FAIL_BODY_SIZE" -lt 4096 ] && [ "$FAIL_BODY_SIZE" -lt "$LEN" ]; then
  ok "错误体仅 $FAIL_BODY_SIZE 字节，未夹带 $LEN 字节的半段录像"
else
  bad "错误体大小异常: $FAIL_BODY_SIZE（请求长度 $LEN）"
fi

# ---------------------------------------------------------------------------
# Scenario 4: range contract violation
# ---------------------------------------------------------------------------
log "场景 4: 范围越界（offset+length > 原长 1000000）"
URL="$BASE_URL/read?archive_id=demo&offset=1000000&length=1"
step "curl -sS -o $OUT_DIR/range.json -w '%{http_code}' '$URL'"
CODE=$(curl -sS --max-time 30 -o "$OUT_DIR/range.json" -w '%{http_code}' "$URL")
echo "HTTP $CODE"; cat "$OUT_DIR/range.json"; echo
if [ "$CODE" = "400" ] && [ "$(json_field "$OUT_DIR/range.json" code)" = "range_out_of_bounds" ]; then
  ok "越界范围返回 400 range_out_of_bounds"
else
  bad "越界范围处理不符: HTTP $CODE"; cat "$OUT_DIR/range.json"
fi

log "未知档号"
CODE=$(curl -sS -o "$OUT_DIR/missing.json" -w '%{http_code}' "$BASE_URL/read?archive_id=nope&offset=0&length=10")
echo "HTTP $CODE"; cat "$OUT_DIR/missing.json"; echo
if [ "$CODE" = "404" ] && [ "$(json_field "$OUT_DIR/missing.json" code)" = "archive_not_found" ]; then
  ok "未知档号返回 404 archive_not_found"
else
  bad "未知档号处理不符: HTTP $CODE"
fi

# ---------------------------------------------------------------------------
# Scenario 5: 发布剪辑交接档（POST /publish）
#   新档号 demo-handover-v1，按交接顺序引用 4 个源段：
#     0) demo            [100000, 150000)  健康直读
#     1) demo-recover    [262144, 393216)  含 stripe=1 data0 坏片 -> XOR 恢复
#     2) demo            [100000, 150000)  同一段重复出现（允许）
#     3) demo-failed     [0, 4096)         取其未受损的 stripe=0 头部
#   交接总长 = 50000 + 131072 + 50000 + 4096 = 235168
# ---------------------------------------------------------------------------
HANDOVER_ID="demo-handover-v1"
HANDOVER_TOTAL=235168
PUBLISH_BODY="$OUT_DIR/publish-handover.json"
cat > "$PUBLISH_BODY" <<'JSON'
{
  "archive_id": "demo-handover-v1",
  "segments": [
    {"source_id": "demo",         "offset": 100000, "length": 50000},
    {"source_id": "demo-recover", "offset": 262144, "length": 131072},
    {"source_id": "demo",         "offset": 100000, "length": 50000},
    {"source_id": "demo-failed",  "offset": 0,      "length": 4096}
  ]
}
JSON

log "场景 5: 发布交接档 POST /publish（跨源、按序、允许重复段）"
step "curl -sS -X POST $BASE_URL/publish -H 'Content-Type: application/json' --data @$PUBLISH_BODY"
PCODE=$(curl -sS --max-time 30 -D "$OUT_DIR/publish.hdr" -o "$OUT_DIR/publish.resp.json" \
  -w '%{http_code}' -X POST "$BASE_URL/publish" \
  -H 'Content-Type: application/json' --data @"$PUBLISH_BODY")
echo "HTTP $PCODE"; cat "$OUT_DIR/publish.resp.json"; echo
if [ "$PCODE" = "200" ] && [ "$(json_field "$OUT_DIR/publish.resp.json" archive_id)" = "$HANDOVER_ID" ]; then
  ok "发布成功 200，新档号 = $HANDOVER_ID"
  if [ "$(json_field "$OUT_DIR/publish.resp.json" original_length)" = "$HANDOVER_TOTAL" ]; then
    ok "交接总长 = 四段长度之和 $HANDOVER_TOTAL"
  else
    bad "交接总长不符: $(json_field "$OUT_DIR/publish.resp.json" original_length)"
  fi
  if [ "$(json_field "$OUT_DIR/publish.resp.json" segment_count)" = "4" ]; then
    ok "segment_count = 4（含重复段）"
  else
    bad "segment_count 不符: $(json_field "$OUT_DIR/publish.resp.json" segment_count)"
  fi
else
  # 重复运行本脚本时档号已存在：发布应被 409 拒绝，随后复用已发布档做读取校验。
  if [ "$PCODE" = "409" ] && [ "$(json_field "$OUT_DIR/publish.resp.json" code)" = "archive_id_taken" ]; then
    ok "交接档已存在（脚本重复运行）：发布返回 409 archive_id_taken，复用既有档"
  else
    bad "发布期望 200（首次）或 409 archive_id_taken（重复运行），实际 HTTP $PCODE"
  fi
fi

log "场景 5b: 档号已占用 -> 整份不发布（409）"
DUP_CODE=$(curl -sS -o "$OUT_DIR/publish-dup.json" -w '%{http_code}' -X POST "$BASE_URL/publish" \
  -H 'Content-Type: application/json' --data @"$PUBLISH_BODY")
echo "HTTP $DUP_CODE"; cat "$OUT_DIR/publish-dup.json"; echo
if [ "$DUP_CODE" = "409" ] && [ "$(json_field "$OUT_DIR/publish-dup.json" code)" = "archive_id_taken" ]; then
  ok "重复档号返回 409 archive_id_taken"
else
  bad "重复档号期望 409 archive_id_taken，实际 $DUP_CODE"
fi

log "场景 5c: 源段越界 -> 400 segment_range_out_of_bounds，且不落文档"
cat > "$OUT_DIR/publish-oob.json" <<'JSON'
{
  "archive_id": "demo-handover-oob",
  "segments": [{"source_id": "demo", "offset": 999999, "length": 10}]
}
JSON
OOB_CODE=$(curl -sS -o "$OUT_DIR/publish-oob.resp.json" -w '%{http_code}' -X POST "$BASE_URL/publish" \
  -H 'Content-Type: application/json' --data @"$OUT_DIR/publish-oob.json")
echo "HTTP $OOB_CODE"; cat "$OUT_DIR/publish-oob.resp.json"; echo
if [ "$OOB_CODE" = "400" ] && [ "$(json_field "$OUT_DIR/publish-oob.resp.json" code)" = "segment_range_out_of_bounds" ]; then
  ok "越界源段返回 400 segment_range_out_of_bounds"
else
  bad "越界发布期望 400，实际 $OOB_CODE"
fi
if [ ! -e "$DATA_DIR/compilations/demo-handover-oob.json" ]; then
  ok "越界发布未在 $DATA_DIR/compilations 留下文档（整份不发布）"
else
  bad "越界发布竟写出了文档: $DATA_DIR/compilations/demo-handover-oob.json"
fi

log "场景 5d: 源档不存在 -> 404 source_archive_not_found"
cat > "$OUT_DIR/publish-missing.json" <<'JSON'
{
  "archive_id": "demo-handover-missing",
  "segments": [{"source_id": "no-such-cold-archive", "offset": 0, "length": 16}]
}
JSON
MISS_CODE=$(curl -sS -o "$OUT_DIR/publish-missing.resp.json" -w '%{http_code}' -X POST "$BASE_URL/publish" \
  -H 'Content-Type: application/json' --data @"$OUT_DIR/publish-missing.json")
echo "HTTP $MISS_CODE"; cat "$OUT_DIR/publish-missing.resp.json"; echo
if [ "$MISS_CODE" = "404" ] && [ "$(json_field "$OUT_DIR/publish-missing.resp.json" code)" = "source_archive_not_found" ]; then
  ok "缺失源档返回 404 source_archive_not_found"
else
  bad "缺失源档期望 404，实际 $MISS_CODE"
fi

# Build the byte-exact expected handover payload by concatenating the same
# source ranges in handover order (the duplicate segment is appended twice).
HANDOVER_EXPECTED="$OUT_DIR/handover-expected.bin"
: > "$HANDOVER_EXPECTED"
append_source_range() { # $1=source id $2=offset $3=length
  tail -c +$(( $2 + 1 )) "$DATA_DIR/source/$1.bin" | head -c "$3" >> "$HANDOVER_EXPECTED"
}
append_source_range demo         100000 50000
append_source_range demo-recover 262144 131072
append_source_range demo         100000 50000
append_source_range demo-failed  0      4096
EXP_SIZE=$(stat -c%s "$HANDOVER_EXPECTED")
if [ "$EXP_SIZE" = "$HANDOVER_TOTAL" ]; then
  ok "期望交接载荷拼接长度 = $HANDOVER_TOTAL"
else
  bad "期望交接载荷长度 $EXP_SIZE != $HANDOVER_TOTAL（DATA_DIR=$DATA_DIR 是否正确？）"
fi

# ---------------------------------------------------------------------------
# Scenario 6: cross-segment read of the published handover (whole range)
# ---------------------------------------------------------------------------
log "场景 6: 按新档号 /read 跨段取全部 $HANDOVER_TOTAL 字节"
HO_URL="$BASE_URL/read?archive_id=$HANDOVER_ID&offset=0&length=$HANDOVER_TOTAL"
step "curl -sS -D $OUT_DIR/handover.hdr -o $OUT_DIR/handover.bin '$HO_URL'"
HO_CODE=$(curl -sS --max-time 120 -D "$OUT_DIR/handover.hdr" -o "$OUT_DIR/handover.bin" -w '%{http_code}' "$HO_URL")
echo "HTTP $HO_CODE"
grep -iE '^(content-length|x-archive-id|x-archive-kind|x-original-length|x-payload-sha256|x-stripes-read|x-sources-read|x-handover-segments|x-recovery-events):' "$OUT_DIR/handover.hdr" || true
if [ "$HO_CODE" = "200" ]; then
  ok "交接档整段读取返回 200"
  ACT_SIZE=$(stat -c%s "$OUT_DIR/handover.bin")
  if [ "$ACT_SIZE" = "$HANDOVER_TOTAL" ]; then ok "响应体恰好 $HANDOVER_TOTAL 字节"; else bad "响应体长度 $ACT_SIZE != $HANDOVER_TOTAL"; fi
  if cmp -s "$HANDOVER_EXPECTED" "$OUT_DIR/handover.bin"; then
    ok "跨段拼接字节与四段源档按序拼接结果逐字节一致（含重复段）"
  else
    bad "交接载荷与期望拼接不一致"; cmp -l "$HANDOVER_EXPECTED" "$OUT_DIR/handover.bin" | head -5 || true
  fi
  HDR_SHA=$(grep -i '^x-payload-sha256:' "$OUT_DIR/handover.hdr" | tr -d '\r' | awk '{print $2}')
  BODY_SHA=$(sha256sum "$OUT_DIR/handover.bin" | awk '{print $1}')
  if [ "$HDR_SHA" = "$BODY_SHA" ]; then ok "交接载荷 X-Payload-SHA256 一致 ($BODY_SHA)"; else bad "哈希不一致 header=$HDR_SHA body=$BODY_SHA"; fi
  if grep -qi "^x-archive-id: $HANDOVER_ID" "$OUT_DIR/handover.hdr"; then ok "X-Archive-Id = $HANDOVER_ID"; else bad "X-Archive-Id 不符"; fi
  if grep -qi 'demo-recover:stripe=1:data0:recovered' "$OUT_DIR/handover.hdr"; then
    ok "跨源读取中 demo-recover 坏片经 XOR 恢复，事件带源档限定"
  else
    bad "交接读取缺少 demo-recover 的恢复事件: $(grep -i '^x-recovery-events:' "$OUT_DIR/handover.hdr")"
  fi
else
  bad "交接档读取期望 200，实际 $HO_CODE"; cat "$OUT_DIR/handover.bin"
fi

# ---------------------------------------------------------------------------
# Scenario 7: sub-range crossing the seg0/seg1 handover boundary
#   comp [49500, 51500): last 500B of demo[100000:150000] then first 1500B
#   of demo-recover[262144:393216].
# ---------------------------------------------------------------------------
log "场景 7: 交接档内跨段边界子区间 offset=49500 length=2000"
HO_OFF=49500; HO_LEN=2000
HO_CROSS_EXPECTED="$OUT_DIR/handover-cross.expected"
tail -c +$(( HO_OFF + 1 )) "$HANDOVER_EXPECTED" | head -c "$HO_LEN" > "$HO_CROSS_EXPECTED"
CROSS_URL="$BASE_URL/read?archive_id=$HANDOVER_ID&offset=$HO_OFF&length=$HO_LEN"
step "curl -sS -o $OUT_DIR/handover-cross.bin '$CROSS_URL'"
CROSS_CODE=$(curl -sS --max-time 60 -D "$OUT_DIR/handover-cross.hdr" -o "$OUT_DIR/handover-cross.bin" -w '%{http_code}' "$CROSS_URL")
echo "HTTP $CROSS_CODE"
if [ "$CROSS_CODE" = "200" ] && cmp -s "$HO_CROSS_EXPECTED" "$OUT_DIR/handover-cross.bin"; then
  ok "跨交接段边界的 2000 字节与拼接期望逐字节一致"
else
  bad "跨段边界子区间不符 (HTTP $CROSS_CODE)"; cmp -l "$HO_CROSS_EXPECTED" "$OUT_DIR/handover-cross.bin" | head -5 || true
  cat "$OUT_DIR/handover-cross.bin" | head -c 400; echo
fi
if grep -qi '^x-handover-segments: 0,1' "$OUT_DIR/handover-cross.hdr"; then
  ok "响应头 X-Handover-Segments: 0,1（确实命中两个交接段）"
else
  bad "X-Handover-Segments 期望 0,1: $(grep -i '^x-handover-segments:' "$OUT_DIR/handover-cross.hdr" || true)"
fi

echo
echo "=================================================="
printf '示例结果: %d 通过, %d 失败\n' "$PASS" "$FAIL"
echo "产物与响应头保存在: $OUT_DIR"
echo "=================================================="
[ "$FAIL" -eq 0 ]
