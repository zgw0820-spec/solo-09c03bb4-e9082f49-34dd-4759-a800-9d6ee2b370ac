# data/compilations — 已发布的剪辑交接档（handover）

本目录存放 `POST /publish` 发布的交接档文档，每个新档号一个
`<档号>.json`。文档只记录按交接顺序排列的源段引用：

```json
{
  "kind": "cold-handover-v1",
  "archive_id": "demo-handover-v1",
  "segments": [
    {"source_id": "demo", "offset": 100000, "length": 50000},
    {"source_id": "demo-recover", "offset": 262144, "length": 131072}
  ],
  "sources": [
    {"archive_id": "demo", "manifest_sha256": "<发布时源清单文件的 SHA-256>", "...": "..."}
  ]
}
```

要点：

- **不另存录像**：这里只有几百字节到几 KB 的 JSON 引用；字节始终从
  `data/archives/<源档号>/` 的普通冷档条带按原规则校验/恢复读取。
- **重启持久**：服务启动时扫描本目录，发布成功后即使重启进程/容器，
  `GET /read?archive_id=<新档号>` 仍可跨段取字节。
- **Docker Compose**：`docker-compose.yml` 把 `./data` 以只读挂到 `/data`，
  并把本目录 `./data/compilations` 单独以读写嵌套挂到 `/data/compilations`
  （环境变量 `HANDOVER_DIR`），这是数据树中唯一可写的位置。
- 本目录初始为空；`bash examples/api_examples.sh` 会发布示例交接档
  `demo-handover-v1`（重复运行时该档已存在，脚本会复用）。
