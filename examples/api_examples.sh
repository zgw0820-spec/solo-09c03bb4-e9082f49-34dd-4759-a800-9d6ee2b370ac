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

echo
echo "=================================================="
printf '示例结果: %d 通过, %d 失败\n' "$PASS" "$FAIL"
echo "产物与响应头保存在: $OUT_DIR"
echo "=================================================="
[ "$FAIL" -eq 0 ]
