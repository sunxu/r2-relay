# 本地 Python HTTPS 代理（开发分支）

程序由 `python -m r2relay_local` 启动 mitmdump，并加载项目自己的 Python addon。默认监听 `127.0.0.1:18585`；只有 `*.r2.cloudflarestorage.com` 的 CONNECT 进入 TLS MITM，其他 HTTPS 原样隧道转发。下载默认关闭；下载启用时接管 R2 GET，并将响应改写到仅监听 loopback 的磁盘响应服务。mitmproxy allow-hosts 同时允许 R2 endpoint 和 `127.0.0.1:<port>`，否则本地 Loopback 响应无法送回原始客户端。

## 运行

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -e './local[test]'
export R2_RELAY_VPS_URL=https://YOUR_VPS_HOST:8443
export R2_RELAY_TOKEN='YOUR_SECRET'
# 如果 VPS 使用私有测试 CA，请指定该 CA；httpx 仍验证证书：
# export R2_RELAY_VPS_CA_FILE=/path/to/vps-ca.pem
python -m r2relay_local
```

代理首次启动后，可从 `~/.mitmproxy/mitmproxy-ca-cert.pem` 取得代理 CA 公共证书。调用方自行在其原 CA 信任库之上追加代理 CA，并使用 aiohttp `proxy="http://127.0.0.1:18585"`。禁止使用 `ssl=False` 代替 CA 验证；不得提交 mitmproxy CA 私钥、token 或真实签名 URL。

## 行为

- Content-Length 已知且不超过配置的单分片上限（默认 128 MiB），且全局缓冲预算（默认 1024 MiB）允许时，完整读取分片并计算 MD5。
- 未知长度、超上限或超预算请求不进入缓存，改走普通流式 R2 直传。两个数值均由 `~/.config/r2-relay/config.toml` 管理，不再通过 `R2_RELAY_BUFFER_BUDGET` 环境变量设置。
- Prepare 和分片传输各最多额外重试 2 次，状态查询连续最多额外重试 3 次；上传执行状态按 `upload.poll_interval_ms` 轮询（默认 600 毫秒）（首查立即发起，重试退避独立）。同一 request_id 恢复，不确定 Prepare 仅 replay-only。
- 仅在明确安全时直传：Prepare 全部确定建连失败，或重试耗尽且至少一次收到绑定 request_id 的明确容量拒绝 503、所有尝试均确认未准入/未发送；普通 503 或任何一次不确定结果不允许直传。
- VPS 缓存写入失败且尚未启动 R2 Worker 时，匹配 execution_id 的 507 可直传；507 确认丢失时，查询到同执行 FAILED、upload_phase=FAILED、attempts=0、CacheStorageUnavailable 且无上游响应，也可直传。
- VPS → R2 最终失败、不可恢复的未知结果或等待预算耗尽时，终止原请求流（HTTP/1.1 断开，HTTP/2 可重置流），不返回 HTTP 错误码；只有成功才转交真实 R2 状态、ETag、端到端头和正文。原调用方自行决定重试；已启动的 Worker 可能继续执行。
- 上传业务及 VPS HTTPX PUT 日志不输出签名 URL、鉴权头或正文；保留执行 ID、底层异常类型、HTTP 状态、耗时和重试统计。外部访问日志不在此保证内。
- 当前采用声明长度预算预留，真实高负载与恶意 HTTP 长度仍需外网/真实客户端验证。

**仍未生产验收：** 实际 VPS 8443、真实 R2 签名/ETag 与 100 Mbps 链路测试。


## Mac → VPS HTTP/1.1 与 DATA 异常处理

RelayClient → VPS:8443 固定 HTTP/1.1，不再读取 `R2_RELAY_HTTP2`。原调用方 → 18585、VPS → R2 及 Local Range / Predownload 直连 R2 的协议行为不变；旧环境变量仅对这两个直连客户端继续生效。

DATA PUT 使用独立有界连接池，每次请求使用独立连接；Prepare、Query 和 Remote 下载保持原连接池。DATA 单次总预算为 `max(data_min_timeout_seconds, size_bytes * 8 / (data_min_mbps * 1_000_000))` 秒（默认 10 秒、8 Mbps），取上传剩余总预算与该值的较小值，包含建连、发送和确认，HTTPX 单次操作超时仍为 30 秒。DATA 超时或协程取消时，在 httpcore 正常关闭前尝试设置 SO_LINGER=0 并 abort 底层 asyncio transport。日志 `upload_data_abortive_close outcome=requested` 仅表示已请求强制关闭；不保证对端收到 RST。不兼容时保留普通取消路径并记录 `outcome=unavailable`。注入的自定义 HTTPX Client 不启用 socket 控制；原执行查询、AWAITING_DATA 后重传和禁止竞争性 R2 PUT 的规则不变。独立 DATA 连接会增加 TLS 握手开销。

使用不同内容的受控测试分片（确保 MISS），记录 `data_upload_ms`、`data_mbps`、`vps_http_version=HTTP/1.1` 及 RST 日志。使用独立测试任务，不修改生产 Multipart 有效分片。

## 上传缓存资源配置

默认配置随安装包提供：`r2relay_local/defaults.toml`。首次配置时，在仓库根目录执行：

```bash
mkdir -p ~/.config/r2-relay
cp -n local/r2relay_local/defaults.toml ~/.config/r2-relay/config.toml
chmod 600 ~/.config/r2-relay/config.toml
```

配置内容：

```toml
schema_version = 1

[upload]
max_part_mib = 128
global_buffer_mib = 1024
total_timeout_seconds = 75
poll_interval_ms = 600
data_min_mbps = 8
data_min_timeout_seconds = 10

# 下载默认关闭；启用前必须根据 Mac 内存和临时磁盘容量填写预算。
[download]
enabled = false
backend = "remote"
max_temp_mib = 0
temp_dir = "~/.cache/r2-relay/downloads"

[download.remote]
total_timeout_seconds = 900
poll_interval_ms = 200
max_concurrency = 16
global_max_concurrency = 32
small_response_memory_mib = 0

[download.local]
chunk_size_mib = 2
min_size_mib = 2
max_connections_per_get = 8
global_max_connections = 128

[download.predownload]
enabled = false
```

- `max_part_mib`：单个 UploadPart 进入缓存加速的最大请求体，默认 128 MiB。
- `global_buffer_mib`：所有正在缓存的 UploadPart 共享的 Content-Length 预留预算，默认 1024 MiB。
- `total_timeout_seconds`：每个 UploadPart 的中继总时间预算，默认 75 秒，正整数；包含 Prepare、数据传输、所有重试及退避、VPS 排队与结果查询。修改后重启本地代理。HTTPX 默认操作超时仍为 30 秒；预算耗尽终止本地等待与请求流，不保证取消已启动的 VPS Worker。明确安全的直连回退不计入该中继预算。
- 超过本地上传限制的请求由 mitmproxy 流式转发到原始 R2。VPS 接收分片默认上限 512 MiB（Owner 确认生产上限；`R2_RELAY_MAX_PART_BYTES=536870912`），与本地默认 128 MiB 兼容。若人为配置本地上限高于 VPS，VPS 413 仍安全终止，不自动直传。
- `download.remote.max_concurrency = 16`：单文件同时取回的 Part 数上限。
- `download.remote.global_max_concurrency = 32`：所有下载任务共享的 Part 传输上限；等待 VPS READY 的 Part 不占用传输名额。
- `download.remote.small_response_memory_mib`：所有小响应共享的内存预算；启用下载时至少为 24 MiB，预算耗尽时排队。
- `download.max_temp_mib`：remote/local 共享的本地临时磁盘预算；启用 remote 时至少为 25 MiB，启用 local 时至少为 2 MiB。超预算的单个对象按原有逻辑处理。
- `download.temp_dir`：本地任务级临时文件目录。大响应只使用一个任务文件，按 Part 偏移写入，不保存第二套 Part 文件。
- 下载默认关闭。启用 remote 时须配置小响应内存预算及临时磁盘预算；启用 local 时只需共享临时磁盘预算，不需要 remote 小响应内存预算。
- 所有发往 Cloudflare R2 S3 endpoint 的 GET 在下载启用后由本地代理接管；原始 URL、Range/条件请求头和签名头交给 VPS。VPS 不可用或下载失败时返回明确 502，不静默直连 R2。
- Mac 只并发取回 VPS 已 READY 的 Part：单文件最多 16、所有任务合计最多 32。每片验证长度和 SHA-256 后直接写入一个任务级文件；所有 Part 完成且 VPS 任务 COMPLETE 后才返回原始响应。
- 大文件通过仅监听 `127.0.0.1` 的 Loopback 文件响应服务交给 mitmproxy，并开启 response streaming；不把完整大文件读入 Python 内存。
- 本地代理启动时使用 mitmproxy `connection_strategy=lazy`：先让 addon 决定是否接管，再建立上游连接，避免已接管的 R2 GET/UploadPart 预先连接原始 R2 主机。
- 旧版 `[download]` 下的 `max_concurrency`、`global_max_concurrency` 和 `small_response_memory_mib` 已删除；**不向后兼容**，必须迁移到 `[download.remote]`，否则启动时明确报 `unknown config key`。共享 `max_temp_mib`、`temp_dir` 仍保留在 `[download]`。
- 启动时日志输出实际加载的配置来源、上传预算、下载启用状态及后端、共享临时目录和预算、Predownload 状态与目录、当前后端的并发和内存设置；不打印 Token、VPS URL、R2 签名 URL 或请求头。
- 修改配置后重启本地 R2 Relay（18585）进程生效。
- 可用 `R2_RELAY_CONFIG=/absolute/path/config.toml` 指定另一份配置文件；该变量只指定配置文件路径，不承载数值配置。



## 真实 Cloudflare R2 GET 验收

Stage 2 的 Mock R2 全栈验收已覆盖 mitmproxy CONNECT、Caddy TLS/HTTP/2、VPS、16 MiB Part 组装和 Loopback 流式返回。真实 Cloudflare R2 验收必须在 VPS 下载服务部署并启用后，由操作者提供一条有效签名 GET 请求。

操作步骤见 [真实 R2 GET 验收手册](../docs/R2_DOWNLOAD_REAL_R2_ACCEPTANCE_CN.md)。手册先建立 25 MiB 对象的 R2 直连 Range 基线，再使用权限为 0600 的本地 JSON 请求描述文件运行 `local/poc/real_r2_download_acceptance.py`。脚本只输出状态码、长度、SHA-256、HTTP 版本及 VPS/本地清理结果，不输出签名 URL 或请求头；`PASS_REAL` 要求远端任务删除成功且本地临时资源释放。脚本直接验证 RelayClient → VPS → R2；随后手册还要求用 curl 经本地 18585 再完成一次真实 mitmproxy GET。该脚本不会在 CI 中运行，也不会部署或启用 VPS 下载服务。


### 上传与 Remote 下载时间预算（独立配置）

`upload.total_timeout_seconds` 默认 75 秒，仅用于 UploadPart；上传轮询由 `upload.poll_interval_ms` 配置，默认 600 ms。`download.remote.total_timeout_seconds` 默认 900 秒，从 VPS 创建 GET 任务成功后开始，用于等待响应头、READY Part、完整性检查与本地取回，以及独立的小响应内存准入等待；不是整个调用方 HTTP 请求的硬截止时间。`download.remote.poll_interval_ms` 默认 200 毫秒。两项均为正整数，旧 TOML 自动继承默认值。Remote 单次 HTTP 操作超时和 Local Range 下载机制不变。若此前临时将上传预算设为 900 秒，应按需恢复 75 秒。修改后重启 Mac 代理；无需更新 VPS。

### 上传时序参数

`upload.poll_interval_ms` 默认 600 毫秒，首查立即发起；不改变重试退避。`upload.data_min_mbps` 默认 8（十进制 Mbps），`upload.data_min_timeout_seconds` 默认 10 秒（预算下限，不是固定超时）。三项均为正整数，旧 TOML 继承默认值；修改后重启 Mac 代理，不影响下载。
