# Cold Archive Reader · 冷档字节范围读取服务

给剪辑软件用的本地冷档读取接口（FastAPI）。档案按**条带（stripe）**编码：每条带存
两片等长定长数据片 `data0`、`data1` 和一片等长异或校验片 `parity = data0 XOR data1`，
末条带尾部用零补到定长。清单（manifest）记录原长 `original_length` 和**每一片的
SHA-256**。

读取只涉及请求命中的条带；需要的数据片缺失或校验不过时，用同条带另两片流式还原，
并对**两个辅助片 + 还原结果共三片**逐一做 SHA-256 校验，三者全部通过才放行。任何一片
凑不齐，整个请求返回结构化错误和**第一个不可恢复的逻辑字节偏移**，绝不返回半段录像。
组装过程按固定块流式进行并写入私有 spool 文件，**工作内存不随请求长度增长**。

此外提供**剪辑交接档发布 API**（`POST /publish`）：把多份普通冷档中选定的
字节段按交接顺序登记为一个新档号（允许同段重复、只引用普通冷档、不另存
录像），发布为 `data/compilations/<新档号>.json`；重启后仍可用同一个
`/read` 按新档号跨源跨段取字节。源清单漂移或任一片不可恢复时，报新档内
首个取不到的偏移且不发部分数据。详见第 3 节「剪辑交接档」。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 仓库已内置并预生成 ./data 演示数据集（约 7.5 MB）
docker compose up --build -d

# 等待健康检查通过
docker compose ps
curl -s http://localhost:8000/health
```

然后在宿主机跑示例脚本（脚本自带字节级校验），覆盖直读、坏片恢复、恢复失败、
越界，以及**交接档发布与跨段取档**（脚本会发布 `demo-handover-v1` 并逐字节
校验跨源拼接）：

```bash
bash examples/api_examples.sh
```

也可以在 Compose 网络内运行示例容器（可选 profile）：

```bash
docker compose --profile examples run --rm examples
```

停止：

```bash
docker compose down
```

服务监听 `http://localhost:8000`，交互式 API 文档在 `http://localhost:8000/docs`
（FastAPI 自动生成）。

> 冷档数据卷 `./data` 以 **只读** 挂进容器；请求的临时组装文件写容器内 `/tmp/spool`，
> 响应发送后立即删除，冷档条带/清单本身不会被服务修改。唯一例外是
> `./data/compilations`——发布交接档只在这里写很小的 JSON 引用文档
> （见第 3 节「剪辑交接档」），Compose 把该子目录单独以读写嵌套挂载到
> `/data/compilations`（`HANDOVER_DIR`），因此发布的新档号在容器重启、
> `docker compose down/up` 后仍然可用。

## 2. 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python tools/make_archive.py demo   # 生成 ./data 三个演示档
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
bash examples/api_examples.sh
```

本仓库的验证是在 Python 3.11 虚拟环境中用同一套 `app.main:app` 代码完成的
（见第 7 节）。

## 3. API 参考

### 读取（核心接口）

```
GET /read?archive_id=<档号>&offset=<起始字节>&length=<长度>
```

兼容路由（同一处理函数）：

- `GET /api/read`、`GET /api/v1/read`（同样的 query 参数）
- `GET /archives/{archive_id}/read?offset=&length=`
- `GET /v1/archives/{archive_id}/read?offset=&length=`
- `GET /api/v1/archives/{archive_id}/read?offset=&length=`
- `POST /read` 与 `POST /api/v1/read`，JSON 体：
  `{"archive_id": "demo", "offset": 100000, "length": 50000}`

参数约定：

| 参数 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `archive_id` | string | 非空 | 档号，对应 `data/manifests/<档号>.json`（别名 `archive`、`id`） |
| `offset` | int | `>= 0` | 原录像中的起始字节（含）（别名 `start`、`start_byte`） |
| `length` | int | `> 0` | 读取字节数（别名 `len`、`size`） |

别名与规范参数等价，便于不同剪辑客户端对接；同时支持 `POST /read` JSON 体
（字段名同上，可用规范名或别名）。

范围契约：`0 <= offset` 且 `offset + length <= original_length`，否则 `400
range_out_of_bounds`。

**成功响应**：`200`，`Content-Type: application/octet-stream`，Body 恰好 `length`
字节，按原始字节序拼接。响应头附带可核验元数据：

| 响应头 | 含义 |
|---|---|
| `X-Archive-Id` / `X-Original-Length` | 档号与清单原长 |
| `X-Read-Offset` / `X-Read-Length` | 实际读取区间 |
| `X-Payload-SHA256` | 返回体的 SHA-256（剪辑软件可直接校验） |
| `ETag` | 等于 `"载荷sha256"` |
| `X-Stripes-Read` | 本次实际读取的条带序号，如 `0,1,2` |
| `X-Direct-Slices` | 直接校验通过的数据片，如 `stripe=0:data0;stripe=0:data1` |
| `X-Recovered-Slices` | 经 XOR 还原的数据片，如 `stripe=1:data0` |
| `X-Recovery-Events` | 恢复事件明细，无恢复时为 `-`，如 `stripe=1:data0:recovered:checksum_or_length_failed` |

**错误响应**（统一 JSON 形态，顶层即带 `code`、`message`、`detail`）：

| HTTP | `code` | 触发条件 | 关键字段 |
|---|---|---|---|
| `422` | `invalid_parameter` | 参数缺失/非整数/负 offset/`length<=0` | `detail` 为校验明细 |
| `404` | `archive_not_found` | 档号或清单不存在 | `available` 现有档号列表 |
| `400` | `range_out_of_bounds` | 区间超出原长 | `original_length`、`requested_end` |
| `409` | `unrecoverable_slice` | 命中的数据片无法凑齐并三校验通过 | **`offset` 第一个不可恢复字节偏移**、`stripe`、`slice_role`、`reason`、`extra` |
| `500` | `manifest_error` / `storage_error` | 清单损坏或磁盘 I/O 错误 | — |

`unrecoverable_slice` 的 `reason` 取值：`helper_slice_missing`、
`helper_length_invalid`、`helper_checksum_failed`、`helper_truncated_read`、
`recovery_read_error`、`reconstructed_checksum_failed`、`spool_size_mismatch`；
交接档读取另有 `source_manifest_missing`、`source_manifest_mismatch`
（见下节）。

### 剪辑交接档（发布 API 与跨段读取）

剪辑组把几份普通冷档里选好的字节段，按交接顺序拼成一份素材交接。交接档
**不另存录像**：发布只写一份很小的 JSON 引用文档到
`data/compilations/<新档号>.json`，内容是有序段 `{source_id, offset, length}`；
同一段允许重复出现。交接档的逻辑长度等于各段长度之和，之后用普通的
`GET /read?archive_id=<新档号>` 即可按交接顺序跨源、跨段取字节，返回体与
“把各源区间按序拼接”逐字节一致。

**1) 发布**（新档号 + 有序源段）：

```bash
curl -sS -X POST http://localhost:8000/publish \
  -H 'Content-Type: application/json' \
  -d '{
    "archive_id": "demo-handover-v1",
    "segments": [
      {"source_id": "demo",         "offset": 100000, "length": 50000},
      {"source_id": "demo-recover", "offset": 262144, "length": 131072},
      {"source_id": "demo",         "offset": 100000, "length": 50000},
      {"source_id": "demo-failed",  "offset": 0,      "length": 4096}
    ]
  }'
```

这份四段交接档总长 235168（= 50000 + 131072 + 50000 + 4096），包含一次
`demo-recover` 坏片 XOR 恢复和一段重复段；`examples/api_examples.sh`
场景 5–7 会自动发布它并逐字节校验。

发布路由别名（同一处理函数）：`POST /api/publish`、`POST /api/v1/publish`、
`POST /v1/publish`、`POST /handover/publish`、`POST /api/handover/publish`、
`POST /api/v1/handover/publish`、`POST /handovers`、`POST /v1/handovers`。
字段别名：新档号也可写 `new_archive_id` / `new_id` / `handover_id` /
`id` / `archive` / `name`；段列表也可写 `items` / `clips` / `parts` /
`ranges`；源档号也可写 `source_archive_id` / `archive_id` / `source`；
偏移也可写 `start` / `start_byte`；长度也可写 `len` / `size`。档号只允许
不含路径分隔符/控制字符的安全单段名（最长 128）。

成功返回 `200`：

```json
{
  "ok": true, "published": true,
  "archive_id": "demo-handover-v1", "kind": "cold-handover-v1",
  "segment_count": 4, "original_length": 235168,
  "sources": ["demo", "demo-recover", "demo-failed"],
  "document": "/workspace/data/compilations/demo-handover-v1.json",
  "read": "/read?archive_id=demo-handover-v1&offset=0&length=235168",
  "segments": [{"segment_index": 0, "offset": 0, "length": 50000, "end": 50000}, "..."]
}
```

文档落盘后立即在本进程可读写；**重启服务（或重启 Compose 容器）后扫描
`data/compilations/*.json` 重新加载，新档号依旧可用**。

**整份校验、原子发布**：先校验全部条件，最后才用临时文件 + 原子替换写出
唯一文档；任一条件不满足都不发布任何内容：

| HTTP | `code` | 触发条件 | 关键 extra |
|---|---|---|---|
| `422` | `invalid_parameter` | 缺新档号/段列表为空或非数组、段字段缺失/非整数、`offset<0`、`length<=0`、档号含 `/`、`\` 或控制字符 | `detail` 校验明细、`segment_index` |
| `409` | `archive_id_taken` | 新档号已被普通冷档（`data/manifests/<id>.json`）或已有交接档（`data/compilations/<id>.json`）占用 | `occupied_by` = `cold_archive`/`handover` |
| `404` | `source_archive_not_found` | 任一段源档不存在、清单损坏/不符合条带布局，或源档号其实是另一个交接档（**只引用普通冷档**） | `source_id`、`segment_index`、`available` |
| `400` | `segment_range_out_of_bounds` | 任一段 `offset + length > 源档 original_length` | `source_id`、`segment_index`、`original_length`、`requested_end` |

**2) 跨段取档**（接口与普通冷档完全相同，`offset/length` 是新档坐标）：

```bash
# 整份交接素材（235168 = 50000 + 131072 + 50000 + 4096）
curl -sS -D handover.hdr -o handover.bin \
  'http://localhost:8000/read?archive_id=demo-handover-v1&offset=0&length=235168'
sha256sum handover.bin   # 与响应头 X-Payload-SHA256 一致

# 跨交接段边界的子区间：新档坐标 [49500, 51500)
# = 第 0 段末尾 500B(demo[149500:150000]) + 第 1 段开头 1500B(demo-recover[262144:263644])
curl -sS -D cross.hdr -o cross.bin \
  'http://localhost:8000/read?archive_id=demo-handover-v1&offset=49500&length=2000'
```

也支持全部既有兼容形态：`GET /api/read`、`GET /api/v1/read`、
`GET /v1/archives/demo-handover-v1/read`、`POST /read` JSON 体。

交接读取的响应头沿用普通读取契约，并把条带定位加上源档限定：

| 响应头 | 交接档示例 / 说明 |
|---|---|
| `X-Archive-Kind` | `cold-handover-v1`（普通冷档为清单 `layout`，即 `stripe-2d1p-v1`） |
| `X-Original-Length` | 交接总长（各段 `length` 之和） |
| `X-Stripes-Read` | 源档限定、去重有序，如 `demo#0,demo-recover#1,demo-failed#0` |
| `X-Direct-Slices` | 如 `demo:stripe=0:data0;demo-failed:stripe=0:data0` |
| `X-Recovered-Slices` | 如 `demo-recover:stripe=1:data0` |
| `X-Recovery-Events` | 如 `demo-recover:stripe=1:data0:recovered:checksum_or_length_failed`；无恢复为 `-` |
| `X-Sources-Read` | 本次请求命中的源档号（按出现顺序去重），如 `demo,demo-recover,demo-failed` |
| `X-Handover-Segments` | 本次命中的交接段序号，如 `0,1,2,3` |

**3) 交接读取的失败语义（all-or-nothing，报新档内首个取不到的偏移）**：
组装严格按交接坐标顺序展开为源条带窗口，复用与普通读取完全相同的流式
校验/XOR 恢复/spool 管线（固定块、工作内存 O(block)，不随返回长度增长）。
每个被命中的源档在其首个窗口执行前，用发布时记录的**源清单文件 SHA-256
快照**与当前磁盘清单比对：

- 源清单文件缺失 → `409 unrecoverable_slice`，`reason=source_manifest_missing`；
- 源清单被改动/替换/无法解析/档号不符 → `reason=source_manifest_mismatch`，
  `extra` 带 `expected_manifest_sha256`/`actual_manifest_sha256`；
- 命中片按原规则无法恢复（辅助片缺失/长度错/校验不过等）→ 沿用原
  `reason`（如 `helper_checksum_failed`）。

以上任一情况，错误 JSON 顶层 `offset` 都是**新档坐标中第一个取不到的字节
偏移**（故障窗口在交接拼接中的映射起点），响应为小型 JSON、不发任何部分
数据，spool 立即删除。未命中的源条带/源档不会被打开；例如只请求交接档中
指向 `demo-failed` 健康 stripe=0 的段，即使其 stripe=2 双片同损也照常
返回。

交接档元数据：`GET /v1/handovers`（全部交接档完整文档）、
`GET /v1/handovers/{archive_id}`（含每段 `segment_bounds`）；
`GET /v1/archives`、`GET /v1/archives/{id}`、
`GET /v1/archives/{id}/manifest`、`GET /health` 均合并两类档号
（`/health` 另给 `cold_archives` 与 `handovers` 两个列表）。

### 元数据接口

- `GET /health` — 健康检查与已加载档号
- `GET /` — 端点索引
- `GET /v1/archives` — 全部档案摘要（原长、片长、条带数、片数）
- `GET /v1/archives/{archive_id}` — 单个档案摘要
- `GET /v1/archives/{archive_id}/manifest` — 完整清单（每片 sha256/文件名）

### 手动 curl 示例

```bash
# 1) 直读
curl -sS -D - -o direct.bin \
  'http://localhost:8000/read?archive_id=demo&offset=100000&length=50000'

# 2) 坏片恢复（demo-recover 的 stripe=1 data0 被植坏，仍返回正确字节）
curl -sS -D - -o recovered.bin \
  'http://localhost:8000/read?archive_id=demo-recover&offset=262144&length=131072'

# 3) 恢复失败（demo-failed 的 stripe=2 data1 与 parity 同损）
curl -sS -i \
  'http://localhost:8000/read?archive_id=demo-failed&offset=600000&length=180000'
# HTTP 409，JSON 中 "offset": 655360
```

## 4. 存储格式与清单

```
data/
  manifests/<archive_id>.json          # 普通冷档清单（可信元数据）
  archives/<archive_id>/
      stripe-00000-data0.bin           # 固定 slice_length 字节
      stripe-00000-data1.bin
      stripe-00000-parity.bin          # data0 XOR data1
      stripe-00001-*.bin
      ...
  compilations/<handover_id>.json      # 发布的交接档：有序源段引用 + 源清单指纹（不含录像）
  source/<archive_id>.bin              # 原始母带（仅用于示例比对/重建，服务不读取）
```

`compilations/` 里的文档形态见第 3 节；它是数据树中服务唯一会写入的目录，
Docker Compose 对其做独立读写挂载。普通冷档的读取路径与格式完全不变。

清单示例（字段）：

```json
{
  "version": 1,
  "layout": "stripe-2d1p-v1",
  "archive_id": "demo",
  "original_length": 1000000,
  "slice_length": 131072,
  "stripe_count": 4,
  "source_sha256": "...",
  "created_at": "2026-12-04T...",
  "slices": [
    {"stripe": 0, "role": "data0",  "length": 131072, "sha256": "<64hex>", "file": "stripe-00000-data0.bin"},
    {"stripe": 0, "role": "data1",  "length": 131072, "sha256": "<64hex>", "file": "stripe-00000-data1.bin"},
    {"stripe": 0, "role": "parity", "length": 131072, "sha256": "<64hex>", "file": "stripe-00000-parity.bin"}
  ]
}
```

几何关系：条带 `k` 覆盖逻辑字节 `[k·2S, (k+1)·2S)`；`data0` 对应
`[k·2S, k·2S+S)`，`data1` 对应 `[k·2S+S, k·2S+2S)`；最后一条带不足部分在片内
补零。任何合法请求的终点都 ≤ `original_length`，因此补零永远不会被读出。

### 预置的三个演示档（`tools/make_archive.py demo` 生成）

| 档号 | 原长 | 片长 | 植入损伤 | 用途 |
|---|---|---|---|---|
| `demo` | 1,000,000 | 128 KiB | 无 | 直读、跨片边界、尾部补零边界 |
| `demo-recover` | 1,000,000 | 128 KiB | `stripe=1 data0` 翻转字节（哈希不符） | 坏片 → XOR 还原成功 |
| `demo-failed` | 1,000,000 | 128 KiB | `stripe=2 data1` 与 `stripe=2 parity` 同损 | 不可恢复，报 `offset=655360` |

故障注入工具（对任意已存在档案操作，清单不动）：

```bash
.venv/bin/python tools/corrupt_slice.py corrupt  --id demo --stripe 0 --role data0 --offsets 100,200
.venv/bin/python tools/corrupt_slice.py delete    --id demo --stripe 1 --role parity
.venv/bin/python tools/corrupt_slice.py truncate --id demo --stripe 2 --role data1
# 重新生成全套演示数据以还原：
.venv/bin/python tools/make_archive.py demo
```

自定义档案：

```bash
.venv/bin/python tools/make_archive.py --data-dir ./data create \
  --id mycam --length 2000000 --slice-length 131072 \
  --fault 1:data0:corrupt --fault 2:parity:delete
.venv/bin/python tools/make_archive.py --data-dir ./data import \
  --id clip001 --source /path/to/master.bin --slice-length 65536
```

## 5. 关键实现说明

- **只碰涉及的条带/片**：`app/codec.py:plan_read` 由 `offset//(2S)` 到
  `(offset+length-1)//(2S)` 枚举条带，并把请求与每个 `data0/data1` 逻辑区间求交，
  生成严格有序、无缝拼接的 `SliceWindow`；`parity` 仅在恢复路径打开。
- **先验证后交付（all-or-nothing）**：`app/reader.py` 把每个窗口按固定块
  （默认 128 KiB，`ARCHIVE_BLOCK_SIZE` 可调）流式校验/还原并写入请求私有 spool；
  任一窗口失败即抛 `UnrecoverableSlice`，API 删除 spool 并返回 409 与首个不可恢复
  偏移。成功后才用 `FileResponse` 流式回传 spool，响应发送完由后台任务删除。
  客户端在收到任何 200 响应体之前，服务端已完成全部校验。
- **三片校验**：恢复时流式计算两个辅助片的 SHA-256（含长度必须恰为 S）与还原片的
  SHA-256，三者分别与清单比对；任一不符即失败并给出原因。
- **内存有界**：没有任何随 `length` 增长的 `bytes` 缓冲；XOR 以固定块做
  大整数异或（C 层完成），哈希逐块更新，输出落 spool。实测 64 MiB 请求（含一次
  恢复）服务进程 RSS 始终约 46–47 MiB（见第 7 节）。
- **只读档案**：服务对数据目录不写任何内容；Compose 以 `:ro` 挂载。

## 6. 目录结构

```
app/
  config.py      # 环境变量/路径/块大小/交接档目录
  codec.py       # 条带几何、请求规划、XOR、范围校验
  manifest.py    # 清单模型、JSON 读写、Registry
  reader.py      # 流式校验 + XOR 恢复 + spool 组装（核心，含可复用有序步骤管线）
  handover.py    # 交接档模型/Store、发布原子校验、跨源跨段组装与源清单指纹门
  seed.py        # 确定性录像生成、编码、故障注入、演示数据集
  main.py        # FastAPI 路由、发布 API、错误模型、响应头
tools/
  make_archive.py           # demo/create/import 建档 CLI
  corrupt_slice.py          # 在线故障注入 CLI
  check_memory.py           # 64 MiB 普通档有界内存验证脚本
  check_handover_memory.py  # 64 MiB 跨源交接档有界内存验证脚本
examples/
  api_examples.sh    # 直读/恢复/失败/越界/交接发布与跨段取档 示例 + 字节级断言（bash 与 dash 均可）
tests/               # 73 个 pytest：codec 规划、恢复语义、HTTP 契约、交接发布/重启/漂移/坐标映射
data/                # 预生成演示数据集（随仓库提供）；data/compilations/ 存放发布的交接文档
Dockerfile  docker-compose.yml  requirements.txt  requirements-dev.txt  Makefile
```

## 7. 已验证内容（本次完工前实跑）

- `pytest tests/ -q`：**73 passed**（原 40 个全部保持通过；新增
  `tests/test_handover.py` 33 个）。新增覆盖：
  - 发布成功后整档/子区间/跨段边界/重复段/`POST /read` 与路径路由的字节
    一致性，响应头（`X-Archive-Kind`、源限定的 `X-Stripes-Read`、
    `X-Recovered-Slices`、`X-Sources-Read`、`X-Handover-Segments`、
    `X-Payload-SHA256`）；
  - 别名路由与字段别名（`/api/v1/publish`、`/v1/handovers`、`/handovers`、
    `new_archive_id`、`items/clips/ranges`、`source_archive_id/source`、
    `start/size` 等）；
  - 原子拒绝：档号被交接档/普通冷档占用（409）、源不存在或引用交接档
    （404）、段越界（400）、非法载荷（422）、后段失败整份不写文档、
    重复发布不覆盖；
  - 重启持久：用同目录新建 `create_app(Settings(...))` 模拟重启，新 Store
    加载文档并正确跨段读取，`/health`、`/v1/archives`、
    `/v1/archives/{id}/manifest`、`/v1/handovers` 均可见；
  - 漂移语义：改写源清单 `created_at`（指纹变化）→ 整读报
    `source_manifest_mismatch` 且 `offset=0`，只读未漂移源段仍 200；
    删除源清单 → `source_manifest_missing` 且偏移映射到该段在新档内起点；
    坏片不可恢复 → 409 `offset=3000`（前缀 1000 + 源内首坏偏移 2000 的
    交接坐标映射），`stripe=2/data1/helper_checksum_failed/source_id=broken`；
  - 只命中健康条带不受同档他条带损伤影响；交接读越界 400；spool 清理。
- 对运行中的 uvicorn（`app.main:app`，与容器同一入口，默认 `./data`）执行
  `bash examples/api_examples.sh`：首次运行 **34 项断言全部 PASS**（原 18
  项场景保持全过，新增场景 5–7 共 16 项），包括：
  - `POST /publish` 发布 `demo-handover-v1`（4 段、总长 235168）返回 200；
  - 重复发布 409 `archive_id_taken`；越界发布 400 且
    `data/compilations/demo-handover-oob.json` 不存在；缺失源 404；
  - `GET /read?archive_id=demo-handover-v1&offset=0&length=235168` 返回
    235168 字节，与四段 `data/source/*.bin` 按序拼接（含重复段）
    `cmp` 逐字节一致，`X-Payload-SHA256=34299ba6…d063e60` 一致，响应头带
    `demo-recover:stripe=1:data0:recovered:checksum_or_length_failed`；
  - 跨段边界 `offset=49500&length=2000` 与期望切片逐字节一致，
    `X-Handover-Segments: 0,1`。
  - 同一脚本再次运行（走“档号已存在→复用”分支）与用 `dash` 运行，均
    **0 失败**（重复运行计数 32 项 PASS）；`bash -n` 与 `dash -n` 通过。
- **重启持久的 HTTP 实测**：杀掉 uvicorn 后以同一命令重新启动，
  `/health` 的 `handovers` 立即含 `demo-handover-v1`；重启后整档读取仍与
  拼接期望逐字节一致、SHA 不变，跨边界子区间一致，`GET /v1/handovers`
  返回三份源清单快照；同进程下普通 `demo` 直读 50000 字节与母带一致。
- 内存验证（复用同一组装管线）：
  - `tools/check_handover_memory.py --size-mib 32`：构建两个 32 MiB 源档
    （1 MiB 片，`src-b` stripe=3 data0 植坏），发布 64 MiB 交接档
    （32 + 1 恢复段 + 31，含重复式段），组装 64 MiB 含一次跨源 XOR
    恢复，载荷 SHA 与拼接期望一致；组装阶段进程 RSS 20.8 → 20.8 MiB
    （Δ +0.0），证明工作内存不随返回长度增长（结果 PASS）。
  - `tools/check_memory.py --size-mib 64` 回归：普通档 64 MiB 含一次恢复，
    哈希一致，组装 RSS 18.1 → 18.7 MiB（结果 PASS）。
- `docker-compose.yml` 通过 PyYAML 解析与结构断言：两个服务齐全，API 服务
  同时挂 `./data:/data:ro` 与 `./data/compilations:/data/compilations`，
  `HANDOVER_DIR=/data/compilations`；`/openapi.json` 含全部发布路由与
  `PublishRequestBody` schema；所有 `app/`、`tools/`、`tests/` 模块
  `compileall` 通过。

## 8. 已知限制 / 未完成项

- **本构建沙箱没有 Docker 守护进程，也没有 sudo/root，且未安装 docker CLI**
  （无 `/var/run/docker.sock`），因此 `docker compose up --build` 与镜像构建
  未能在本机实跑；`Dockerfile` 与 `docker-compose.yml`（含交接档可写嵌套挂载）
  按标准写法编写并通过 PyYAML 解析/结构断言，应用已用同一 `app.main:app` 以
  uvicorn 完整验证（含重启持久）。在装有 Docker Compose 的机器上执行第 1 节
  命令即可启动；若构建期拉 `python:3.11-slim`/pip 依赖受网络限制，需配置镜像源。
  Compose 中容器以 uid 10001 的 `appuser` 运行，仓库内 `data/compilations/`
  已随附并设为可写、发布文档为 0644；若在全新检出且该目录由 Docker 自动创建
  （root 所有 755），需先在宿主机 `chmod 777 data/compilations`（或把 Compose
  改为命名卷并调整属主）。
- 交接档是**引用清单而非录像副本**：它记录发布时刻的源清单文件 SHA-256 快照。
  此后任一被命中源档的清单文件发生任何字节变化（含 `created_at` 重写、哈希
  修改、文件替换/删除），交接读取都会按要求报 `source_manifest_mismatch/
  missing` 与新档内首个偏移，而不是静默改用新清单；源片损坏仍走原有
  2+1 XOR 恢复规则。若源档被重新生成且内容等价，重新发布一个新档号即可。
  交接档不支持嵌套引用（源必须是普通条带冷档），也没有更新/删除发布档的
  API（档号一经发布即占用；需要改版请发新档号）。
- 服务面向本机/可信网络的剪辑软件，未加鉴权与速率限制；发布接口会在数据目录
  写 JSON，生产部署建议前置网关/mTLS 或只绑定内网地址。
- 每个读取请求（含交接跨段读取）会在 `SPOOL_DIR` 写一份恰好等于请求长度的
  临时 spool 文件（磁盘而非内存，所有段窗口顺序写入同一 spool），响应后删除；
  超大并发或超大区间需要保证该目录有足够磁盘空间。崩溃残留的 `read-*.bin`
  会在下次启动时清理。
- 校验/恢复的最小单位是整片（定长 S）；片内字节损坏只要哈希不符即触发整片
  XOR 重建（流式、块有界）。当前布局是 2+1 XOR，只能容忍每条带任意一片缺失/损坏
  的恢复；同条带两片辅助同时不可信时按规范报第一个不可恢复偏移。
- 未实现 HTTP `Range` 头/Conditional 请求；区间读取完全由 `offset`+`length` 参数
  表达（任务约定的接口形态）。
