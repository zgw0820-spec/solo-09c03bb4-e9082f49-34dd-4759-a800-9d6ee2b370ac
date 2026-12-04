# Cold Archive Reader · 冷档字节范围读取服务

给剪辑软件用的本地冷档读取接口（FastAPI）。档案按**条带（stripe）**编码：每条带存
两片等长定长数据片 `data0`、`data1` 和一片等长异或校验片 `parity = data0 XOR data1`，
末条带尾部用零补到定长。清单（manifest）记录原长 `original_length` 和**每一片的
SHA-256**。

读取只涉及请求命中的条带；需要的数据片缺失或校验不过时，用同条带另两片流式还原，
并对**两个辅助片 + 还原结果共三片**逐一做 SHA-256 校验，三者全部通过才放行。任何一片
凑不齐，整个请求返回结构化错误和**第一个不可恢复的逻辑字节偏移**，绝不返回半段录像。
组装过程按固定块流式进行并写入私有 spool 文件，**工作内存不随请求长度增长**。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 仓库已内置并预生成 ./data 演示数据集（约 7.5 MB）
docker compose up --build -d

# 等待健康检查通过
docker compose ps
curl -s http://localhost:8000/health
```

然后在宿主机跑三个关键场景的示例（脚本自带字节级校验）：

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

> 数据卷 `./data` 以 **只读** 挂进容器；请求的临时组装文件写容器内 `/tmp/spool`，
> 响应发送后立即删除，档案本身不会被服务修改。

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
`recovery_read_error`、`reconstructed_checksum_failed`、`spool_size_mismatch`。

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
  manifests/<archive_id>.json          # 清单（可信元数据）
  archives/<archive_id>/
      stripe-00000-data0.bin           # 固定 slice_length 字节
      stripe-00000-data1.bin
      stripe-00000-parity.bin          # data0 XOR data1
      stripe-00001-*.bin
      ...
  source/<archive_id>.bin              # 原始母带（仅用于示例比对/重建，服务不读取）
```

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
  config.py      # 环境变量/路径/块大小
  codec.py       # 条带几何、请求规划、XOR、范围校验
  manifest.py    # 清单模型、JSON 读写、Registry
  reader.py      # 流式校验 + XOR 恢复 + spool 组装（核心）
  seed.py        # 确定性录像生成、编码、故障注入、演示数据集
  main.py        # FastAPI 路由、错误模型、响应头
tools/
  make_archive.py    # demo/create/import 建档 CLI
  corrupt_slice.py   # 在线故障注入 CLI
  check_memory.py    # 64 MiB 有界内存验证脚本
examples/
  api_examples.sh    # 直读/恢复/失败/越界 示例 + 字节级断言（bash 与 dash 均可）
tests/               # 39 个 pytest：codec 规划、恢复语义、HTTP 契约
data/                # 预生成演示数据集（随仓库提供）
Dockerfile  docker-compose.yml  requirements.txt  requirements-dev.txt  Makefile
```

## 7. 已验证内容（本次完工前实跑）

- `pytest tests/ -q`：**40 passed**。覆盖规划分块/尾补零边界、直读多区间字节一致、
  数据片损坏/删除/截断后的 XOR 恢复、辅助片同损时报首个偏移（`offset=20480` 等
  几何断言）、仅读涉及条带（非涉及条带不可恢复也不影响）、损坏 parity 不挡直读、
  全部 HTTP 路由/状态码/错误体/响应头/参数别名/spool 清理。
- 对运行中的 uvicorn（`app.main:app`，与容器同一入口）执行
  `bash examples/api_examples.sh`：**18 项断言全部 PASS**，包括：
  - 直读 50,000 字节与 `data/source/demo.bin` 逐字节一致，`X-Payload-SHA256` 一致；
  - 末条带尾部 1,000 字节与母带尾部一致（不含补零）；
  - `demo-recover` 损坏的 `stripe=1 data0` 经恢复返回 131,072 正确字节，响应头带
    `stripe=1:data0:recovered:checksum_or_length_failed`；
  - `demo-failed` 请求返回 **409**，JSON `offset=655360 / stripe=2 /
    slice_role=data1 / reason=helper_checksum_failed`，错误体仅 738 字节；
  - 越界 400、未知档号 404、参数错误 422。
  - 同一脚本用 `sh`（dash）再跑一遍同样 18/18 通过。
- 内存验证：`tools/check_memory.py --size-mib 64`（1 MiB 片、32 条带、含一次
  恢复）组装 64 MiB，载荷 SHA-256 与源一致，组装阶段进程 RSS 18.0 → 18.6 MiB；
  另起服务对其发 64 MiB HTTP 全量请求并采样 `/proc/<pid>/status`，服务 RSS
  46.2 → 47.3 MiB（基线约 46 MiB），返回体哈希与母带三方一致。
- `docker-compose.yml` 通过 YAML 解析与结构断言；`examples/api_examples.sh` 通过
  `bash -n` 与 `sh -n`。

## 8. 已知限制 / 未完成项

- **本构建沙箱没有 Docker 守护进程，也没有 sudo/root**（无 `/var/run/docker.sock`，
  未安装 docker CLI），因此 `docker compose up` 未能在本机实跑；Dockerfile 与
  Compose 文件按标准写法编写并做了静态校验，应用已用同一 `app.main:app` 以
  uvicorn 完整验证。在装有 Docker Compose 的机器上执行第 1 节命令即可启动；
  若构建期拉 `python:3.11-slim`/pip 依赖受网络限制，需配置镜像源。
- 服务面向本机/可信网络的剪辑软件，未加鉴权与速率限制；生产部署建议前置网关/
  mTLS 或只绑定内网地址。
- 每个请求会在 `SPOOL_DIR` 写一份恰好等于请求长度的临时文件（磁盘而非内存），
  响应后删除；超大并发或超大区间需要保证该目录有足够磁盘空间。崩溃残留的
  `read-*.bin` 会在下次启动时清理。
- 校验/恢复的最小单位是整片（定长 S）；片内字节损坏只要哈希不符即触发整片
  XOR 重建（流式、块有界）。当前布局是 2+1 XOR，只能容忍每条带任意一片缺失/损坏
  的恢复；同条带两片辅助同时不可信时按规范报第一个不可恢复偏移。
- 未实现 HTTP `Range` 头/Conditional 请求；区间读取完全由 `offset`+`length` 参数
  表达（任务约定的接口形态）。
