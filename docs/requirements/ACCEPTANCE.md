# 验收矩阵

状态（2026-11-09）：RC1 Runner 模拟/本地真实进程测试已通过；真实 VPS R2 Relay API 与 Caddy HTTPS 8443 已部署，统一只读检查 `UNIFIED_DEPLOYMENT_STATUS_PASS`，Runtime Smoke `RUNTIME_SMOKE_PASS`。真实外部客户端 TLS/IP SAN 验收仍由 #33 跟踪；真实 Cloudflare R2 SigV4/Multipart 仍由 #16 跟踪。Mac→VPS 短时吞吐基线已记录并关闭 #17。各 Txx 必须区分 `PASS_SIMULATED` 与 `PASS_REAL`，不得将模拟覆盖误写为真实 R2 PASS。

| 测试 ID | 需求 | 场景与通过条件 |
|---|---|---|
| T01 | RLY-001/003 | aiohttp 使用显式代理 18585、合并 CA，完成正确的 R2 HTTPS CONNECT/TLS 验证。 |
| T02 | RLY-002/013 | 非目标 HTTPS 直接隧道、R2 非 UploadPart 正常转发，合并请求无特殊处理。 |
| T03 | RLY-004/005 | 读取完整 10 MB 请求体计算 MD5，MD5 对应预期字节；无 MD5 请求头仍正常。 |
| T04 | RLY-006/007 | 正常 MISS 正文只发送一次，故障时仅在原执行明确等待正文时重传；完整持久化后进入 R2 上传流程，每执行最多启动一个 Worker。 |
| T05 | RLY-005/006 | HIT 时不向 VPS 发送正文，传输字节统计为零。 |
| T06 | RLY-014 | 同 MD5 + 不同 UploadId/Key 复用相同缓存字节，但 R2 PUT 使用当前请求 URL。 |
| T07 | RLY-008 | 首次完整落盘 1800 秒时停止命中；命中和失败重试不续期。 |
| T08 | RLY-009 | VPS 重启扫描完整缓存文件并剔除已过期文件，进程内队列不声称恢复。 |
| T09 | RLY-010 | 首次 R2 502、重试成功，最多总计 4 次请求并返回真实结果。 |
| T10 | RLY-010/011 | 重试耗尽、签名无效、网络异常时不伪造 R2 ETag/成功；最终中继失败终止原请求流，不发送 HTTP 错误码。 |
| T11 | RLY-011 | 成功时完整保留真实 ETag、状态、端到端头和响应正文，去除逐跳头；失败状态仅供内部诊断。 |
| T12 | RLY-012 | 确定未准入的容量拒绝重试耗尽、全部建连失败、同执行明确缓存拒绝可从完整缓冲区直传；普通 503、未知执行、预算耗尽、Worker 失败不得竞争性直传。 |
| T13 | RLY-012 | R2 最终业务 403/502 不触发直传竞争，也不向调用方透传 HTTP 错误码。 |
| T14 | RLY-004 | 超出内存阈值的合法分片不导致无限内存增长，按预先确定的直传路径处理。 |
| T15 | RLY-007/008 | 临时文件不可被 HIT；文件到期删除时 R2 任务失败可诊断。 |
| T16 | RLY-006/016 | 使用已存在的 GitHub Runner 100×10 MiB MockTransport 基准作为离线模拟证据；不得将其解释为真实公网吞吐。Owner 已明确不执行 4/8/16 并发测试，不新增此类并发测试。真实 Mac→VPS 吞吐证据单独记录于 Issue #17。 |
| T17 | RLY-005/016 | 重试全部缓存命中时，本地到 VPS 文件正文为 0 B，只有元数据请求。 |
| T18 | RLY-001/012 | 代理重启、VPS 停机、HTTP/2 断链、签名参数复杂时不破坏正常上传路径。 |
| T19 | RLY-017 | 固定 Issue #41 仅接受仓库 Owner 的 `/deploy <完整 SHA>`；拒绝错误 Issue/作者/格式、非 main 祖先及部署专项 CI 未成功的 Commit；SSH 使用独立无密码部署账号，Forced Command 仅能 sudo 执行固定 Root 接收器；成功时只切换并重启 R2 Relay API，健康检查失败恢复旧版本；已存在的目标版本必须校验所有权、权限、符号链接和运行时导入后才能复用；Caddy、8443、凭据、缓存和其他服务不变。 |
| T20 | RLY-018 | 新 Release 必须由受信任的完整 SHA 生成 `.deployment-commit`（root:r2relay、0640）；部署后 verifier 可读取并与 Release 目录 SHA 一致；缺失环境文件、缓存目录、Release 根目录、标记文件及 unit 必须分别报告准确路径错误；旧 Release 缺少标记时不得误报为 `vps.env` 缺失；VPS Bootstrap 必须同步升级 Root Receiver，避免旧接收器继续删除标记。 |
| T21 | RLY-019 | 唯一受支持的生产状态入口 `vps_r2_deployment_status` 直接调用固定 root-only service verifier；验证当前 Release 指针与 commit marker、Release 所有权/权限、EnvironmentFile 权限及必需字段、systemd unit 模板与监听边界；验证失败必须 fail-closed；不得在 MCP 响应中返回凭据或 Token，不修改生产环境。旧 `deployment_inspect` 源码、测试和文档从仓库退役。 |

验收证据：测试命令、环境、代码 commit、原始计数器和日志、错误注入方法、PASS/FAIL。性能要求以本地到 VPS 可用带宽为基准，明确协议开销；对照原始直传 R2。

## RC1 模拟环境与未完成验收的区分

- **已通过 Runner 离线全栈**：aiohttp → mitmdump CONNECT/TLS → Caddy HTTPS/HTTP2 `8443` → VPS Uvicorn → 独立 Mock R2 TCP 服务；验证 MD5 缓存 HIT/MISS、模拟 502/429 重试及 403、ETag 透传、VPS 进程重启后缓存恢复。证据：[Actions #42443068248](https://github.com/sunxu/r2-relay/actions/runs/42443068248)，[中文说明](../RUNNER_FULLSTACK_CN.md)。
- **已通过 Runner 离线负载**：历史结果为 100 × 10 MiB、Runner 内部并发 8，第二轮缓存命中时本地→VPS 分片正文为 0 B。仅作为既有离线模拟证据，不是公网测试；不再扩展或重跑 4/8/16 并发矩阵。真实 Mac→VPS 的已完成观测见 [Issue #17](https://github.com/sunxu/r2-relay/issues/17) 及 [R17 报告](../R17_EXISTING_NETWORK_EVIDENCE_CN.md)。
- **当前仍待外部验收**：外部客户端对 VPS 自签名 CA 的信任、双栈 IP SAN/TLS 与鉴权连通性（[Issue #33](https://github.com/sunxu/r2-relay/issues/33)）；真实 Cloudflare R2 SigV4、真实 ETag、Multipart Complete 与 R2 故障行为（[Issue #16](https://github.com/sunxu/r2-relay/issues/16)）。Mac→VPS 短时网络吞吐基线见已关闭的 [Issue #17](https://github.com/sunxu/r2-relay/issues/17)。
- **状态定义**：`PASS_SIMULATED` 仅表示对应模拟场景通过；`NOT_TESTED_REAL` 表示真实环境尚无证据，绝不等同于 `PASS_REAL`。


## 统一生产状态入口（RLY-019）

- 唯一权威入口：MCP 工具 `vps_r2_deployment_status`，输出 schema `r2_relay_unified_deployment_status_v1`。
- 统一入口直接调用固定 root-only `r2_loopback_control.py` 验证器，不再运行或依赖第二套 Legacy Inspector。
- 验证器检查当前 Release 指针与 commit marker、Release 所有权/权限、EnvironmentFile 权限及必需字段、systemd unit 模板和 443/8443/18085 监听边界。
- EnvironmentFile 值只在 root 验证器内存中用于校验，不会进入 MCP 响应；统一检查不修改生产环境，也不执行真实 R2 请求。
- 旧 `deployment_inspect` 源码、测试和文档已从仓库退役。历史 VPS 上可能残留的文件或 MCP 工具注册不由本次代码变更自动删除。


## R2 Download Relay v1（Issue #63）

| 测试 ID | 需求 | 场景与通过条件 |
|---|---|---|
| T22 | RLY-020/021 | 所有 R2 GET 均由本地代理接管并由 VPS 执行，原始 URL/请求头保留。 |
| T23 | RLY-023 | <=24 MiB 使用本地内存；>24 MiB 使用 Part/本地磁盘。 |
| T24 | RLY-025/026/027 | VPS 从 R2 响应流直接生成 16 MiB Part；仅原子发布的完整 Part 可读取。 |
| T25 | RLY-028 | 未 READY Part 等待；READY 后完整返回；等待不占全局数据传输名额。 |
| T26 | RLY-030 | 单文件最多 16、所有任务全局最多 32 个 Part 同时传输，均由 TOML 配置。 |
| T27 | RLY-032/033 | 本地大文件使用单个磁盘临时文件按偏移写入；全部校验且 VPS COMPLETE 后才向原始客户端返回。 |
| T28 | RLY-034/035 | 真实状态、端到端头、Range 和编码语义保留，hop-by-hop 头过滤。 |
| T29 | RLY-036/037 | 上游失败不发布半成品；正常完成主动删除；600 秒空闲 TTL 兜底；活动读写不被清理。 |
| T30 | RLY-038 | VPS 磁盘与任务准入、本地内存预算和等待者数量有界。 |
| T31 | Gate 0 / DL-T21 | 1 GiB 本地磁盘响应在 regular CONNECT HTTP/1.1 下不整体进入 Python 内存；客户端断开可传递到 Loopback 文件服务；mitmdump RSS 增量低于 128 MiB。RelayClient → VPS HTTP/2 在后续下载全栈测试中单独验收。 |
| T32 | RLY-039 | 现有上传路径、默认配置和既有测试全部回归通过。 |
| T33 | R2 real acceptance | 真实 R2 GET/Range GET 与故障场景 PASS_REAL；Mock 只能标记 PASS_SIMULATED。 |


## RLY-033 方案 B 设计验收（2026-11-21，待实施）

历史 v1 的 T27（方案 A：全文校验后才返回）保留为已上线版本的原始验收定义，**不得据此认定方案 B 已通过**。以下为 RLY-033 方案 B 的独立新验收项；当前状态均为 **NOT_IMPLEMENTED / NOT_TESTED**。对应详细场景见 [R2 下载中继规格](../R2_DOWNLOAD_RELAY_V1_CN.md) 的 DL-T10/11/14/15/16/18/20/25。

| 测试 ID | 需求 | 方案 B 的待验证通过条件 |
|---|---|---|
| T34 | RLY-029/033/034 | VPS 已获得真实 R2 响应头，任务仍 RECEIVING、正文被受控阻塞时，Mac → mitmproxy → 原始客户端**已经收到**真实状态码与合法端到端头；不得因 Loopback/mitmproxy 缓冲等到 COMPLETE；200/206、Range/Content-Range、304、未知长度均保留 HTTP 语义。 |
| T35 | RLY-025/027/030/032/033/038 | 已知 Content-Length 且 >24 MiB 的响应：任务仍 RECEIVING、Part 2 未 READY 时，客户端可收到经 Mac 长度和 SHA-256 双重核验的 Part 1；Part 乱序并发取回仍严格按响应体顺序交付，背压有效、16/32 并发与内存/磁盘预算不超限；全长及最终 COMPLETE 验证后才能正常 EOF。 |
| T36 | RLY-024/033/035/036/037 | 头前失败可返回明确代理错误；**头后失败或长度/摘要不符必须异常中断**、客户端能发现，不能插入 502 正文或正常 EOF；小响应保持有界缓冲、未知长度正文可保守等待 COMPLETE；客户端取消安全释放本地/VPS 资源，不重复 GET 混合版本。 |
| T37 | RLY-033/034/035 | 使用真实 R2 与 IOTA 下载链路独立验证响应头先到、已校验 Part 有序流出、206 Range、签名头、失败/取消语义及 IOTA 接管兼容性；仅在真实证据齐全时报告 PASS_REAL，不以 Mock 或历史 v1 PASS 代替。 |

这些 T34–T37 是 **设计验收目标**，不等于已写测试代码或已投入生产。后续代码实现与部署必须走独立 PR、CI、Owner 授权和真实 R2/IOTA 验收。

详细测试矩阵见 [R2_DOWNLOAD_RELAY_V1_CN.md](R2_DOWNLOAD_RELAY_V1_CN.md)。VPS API 与 TOML 配置的 Stage 1 说明见 [R2_DOWNLOAD_VPS_CORE_CN.md](../R2_DOWNLOAD_VPS_CORE_CN.md)。Gate 0 的 1 GiB PoC 已通过；该结果不代表下载业务实现或真实 R2 验收通过。


## 2026-11-29 上传可靠性修订验收（Issue #90）

以下覆盖新版本的 T04/T10/T11/T12/T13/T18；旧验收证据仅代表旧行为。

- T04：正常 MISS 只发送一次正文；中断后仅在原执行明确等待正文时重传；并发重复 Prepare/数据请求不新增 Worker。
- T10/T13：确认丢失后恢复真实响应；耗尽、不可恢复、R2 非 2xx 均终止流，不返回 HTTP 错误码，不竞争性直传；真实 mitmdump/aiohttp 测试隔离调用方自身的自动 PUT 重试。
- T11：成功状态/ETag/端到端头和原始正文保持不变；失败状态保留在内部日志而非 HTTP 响应。
- T12/T18：仅明确安全时允许直传；状态查询重试；VPS 重启/丢失执行时不重建未知执行；新增错误日志不泄露签名 URL/Token。
- 当前为 PR 验收目标，CI/真实生产结果另行记录，不提前声明 PASS_REAL。

- 默认上传总预算 75 秒，允许本地 TOML 正整数覆盖；验收旧配置兼容、覆盖值传入 RelayClient、非法值拒绝、Prepare 和数据阶段共享同一时间预算。

- 新增畸形执行结果、终态 ACK 恢复无需再查、确定未发送/明确准入拒绝和不确定请求、未标记 507、接收超时释放临时文件及取消/异常清理、上传签名不进入 VPS 日志的离线验收。

- 补充 T04/T12/T18：512 MiB 默认准入边界（仅元数据，无巨型正文）、容量拒绝耗尽安全直连及未知状态不直连、丢失缓存 507 严格终态复核、HIT ACK 丢失/重启、总预算耗尽仍有 Worker、600ms 默认轮询、原调用方 HTTP/2 失败无 HTTP 状态。历史证据不改写；真实生产尚未验收。

- 复审收口：原调用方 HTTP/2 使用真实 CONNECT + h2-only ALPN，成功必须协商 h2，失败必须无 HTTP 响应并实际断流；不把 HTTP/1.1 或超时当作通过。Prepare 缓存查询、HIT/MISS 启动前异常必须终态化并按原 TTL 清理；非缓存写入拒绝不得伪造 507 直连证明。

- T34/T35/T36/T32：回归验证上传预算和下载预算互不影响，Remote GET 流式/完整路径可越过短上传预算、使用独立轮询及超时，超时后清理；配置默认值、覆盖、非法值及旧 TOML 兼容。仅离线验收，不声称真实 R2 PASS。

- PR #95 / T04/T10/T13/T18：固定 RelayClient HTTP/1.1，验证 DATA 大小预算及总预算截断，真实 TLS socket 对端区分 RST 和 EOF；ReadTimeout/WriteTimeout/取消触发 RST，正常完成及完整 HTTP 错误不触发；状态查询、原执行重传和下载预算不变。Remote GET 验收脚本 v2 要求实际 HTTP/1.1，历史 HTTP/2 验收不改写；原调用方 HTTP/2 仍须通过既有测试。真实 macOS/VPS 尚需验收。

- T04/T10/T18/T34/T35/T36 / Issue #96：验证三项上传时序配置的默认值、覆盖值、非法值拒绝、旧 TOML 兼容、addon 生效及日志、DATA 取消/两阶段轮询/安全重试；下载预算、HTTPX 超时和上传总预算不变。离线验收不代替生产验证。

- Issue #98 / T04/T15/T18：VPS DATA 首块、分块间、缺失 EOF 无进展超时；持续有进展的传输可超过 5 秒，空数据不得续期；超时清理临时文件、无 Worker、v2 同 transfer_id 重试仅启动一次 Worker；原执行 TTL、v1 及下载回归。仅离线验收。
