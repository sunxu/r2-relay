# R2 Relay 需求规格

版本：v1.0（2026-11-08）  
状态：仓库负责人已确认的需求基线；RC1 离线实现已合并 `main`（PR #15，Merge Commit `18e068a923238bccb83b2e8a77fe25ac4f7abb32`）；真实 VPS/R2 生产验收仍待完成。**RLY 编号、要求与既定设计约束未改变。**

## 目标与流量
原始 Python/aiohttp 程序经显式 HTTP 代理上传 Cloudflare R2 Multipart Upload 的分片。代理读取完整 HTTPS PUT 请求体计算 MD5，与 VPS 进行缓存协商：首次上传分片字节到 VPS，命中后不再传输字节。VPS 将缓存分片上传到原预签名 R2 URL，把 R2 实际响应返回原调用方。目标负载：100 个约 10 MB 分片；本地上行 100 Mbps，VPS 线路 1000 Mbps；性能目标是在可靠条件下尽量跑满本地上行。

## 硬性需求

| ID | 优先级 | 要求 |
|---|---|---|
| RLY-001 | P0 | 本地 Python 显式 HTTP/HTTPS 代理监听 `127.0.0.1:18585`，支持 CONNECT、对目标 R2 HTTPS MITM。 |
| RLY-002 | P0 | 仅为 R2 `UploadPart` PUT（包含 `uploadId` 和 `partNumber`）执行缓存流程；其他请求按普通代理透传，不管理合并。 |
| RLY-003 | P0 | 调用方启动时将原有 CA 与代理 CA 合并；保持 TLS 验证，目标站证书有正确 SAN。 |
| RLY-004 | P0 | 目标 UploadPart 请求必须先完整读取进本地内存、再根据请求字节计算 MD5、查询 VPS；有全局内存预算与合法大请求直传路径。 |
| RLY-005 | P0 | VPS 内容缓存的唯一键为小写十六进制 MD5，不使用其他字段判断缓存 HIT；不专门处理同 MD5 首次并发写入和恶意 MD5 碰撞。 |
| RLY-006 | P0 | 本地→VPS 使用 HTTPS HTTP/1.1 连接池（DATA 独立连接），VPS 监听 8443；MISS 才传分片正文，HIT 不传正文。上传状态按 `upload.poll_interval_ms` 轮询（默认 600 毫秒）；Prepare/数据各最多额外重试 2 次，查询连续最多额外重试 3 次；HTTPX 默认操作超时 30 秒，DATA 单次总预算 max(upload.data_min_timeout_seconds, size_bytes × 8 / (upload.data_min_mbps × 1,000,000)) 秒（默认 10 秒、8 Mbps）且受上传剩余总预算限制，异常 DATA 尝试强制关闭 TCP；上传总预算 TOML 默认 75 秒。 |
| RLY-007 | P0 | VPS 磁盘保存原始分片，接收上限默认 512 MiB（环境变量可覆盖）；完整发布后立即安排该请求的 R2 PUT；不同 R2 请求保留独立原 URL/签名上下文。同一 v2 request_id 只创建一个执行，未知 Prepare 仅恢复原执行，数据重传须确认原执行等待正文。 |
| RLY-008 | P0 | 缓存从首次完整写入 VPS 起固定保留 1800 秒；命中与重试均不续期；到期停止命中并删除。 |
| RLY-009 | P0 | VPS 缓存索引与上传任务状态在单 Python 进程内维护，不使用数据库；重启扫描磁盘文件名，恢复尚未到期的完整 MD5 缓存文件。 |
| RLY-010 | P0 | VPS 使用当前请求的 R2 预签名 URL 执行 UploadPart，针对暂时性失败最多额外重试 3 次；记录最终真实错误供本地查询，不能伪造 R2 200/ETag。 |
| RLY-011 | P0 | 本地代理仅在确认 R2 成功时返回真实状态、ETag、端到端头和正文，过滤逐跳头；最终中继失败（包括 R2 非 2xx）终止原请求流，不返回 HTTP 错误码，HTTP/2 可重置流。 |
| RLY-012 | P0 | 仅在明确安全时直连：Prepare 全部确定建连失败；或重试耗尽、至少一次绑定 request_id 的明确容量拒绝且所有尝试确定未准入/未发送；或同执行缓存写入拒绝（绑定 execution_id 的 507 或查询到 FAILED/FAILED、attempts=0、CacheStorageUnavailable、无上游响应）。任何不确定 Prepare、R2 Worker 失败/未知或预算耗尽不得竞争性直传。 |
| RLY-013 | P0 | 合并、取消和 ListParts 均不由本系统接管；原始业务自行调用 CompleteMultipartUpload。 |
| RLY-014 | P0 | R2 请求每次携带当前 URL 和签名头；缓存内容跨 UploadId 可复用，但对应 R2 PUT 的执行结果不可跨不同目标盲目复用。 |
| RLY-015 | P1 | 记录缓存命中、传输字节、耗时、R2 状态与重试、回退原因、阶段、请求/执行 ID、异常类型；上传业务及 VPS HTTPX PUT 日志不得输出签名 URL、鉴权头或正文。 |
| RLY-016 | P1 | 按 4/8/16 等并发比较端到端吞吐、失败率及内存，力争本地可用上行利用率≥90%，不保证物理链路一定能达到。 |
| RLY-017 | P1 | 生产 VPS 部署由 Owner 指定完整 Commit SHA，通过 GitHub Actions 校验目标属于 main 且部署专项 CI 通过后，使用独立、无密码的部署系统账号及 SSH Forced Command 执行固定 Root 接收器（sudo 仅允许不带额外参数的固定 Root receiver，部署锁文件必须 root-owned 且权限受限），完成版本化安装（已存在版本必须通过完整性校验后复用）、原子切换、服务健康检查与失败回滚；Push/PR 合并不得自动部署，部署范围不得修改 Caddy、凭据、缓存或其他服务。 |

## 已确认的简化与限制
- MD5 视为可信的字节缓存标识；不做跨租户碰撞防御或额外键匹配。
- 同一个 MD5 的首次并发请求不设计专门的消重协议；由此导致的重复写入或覆盖属于已接受边界，但不得让未完成文件被当作完整 HIT。
- 不使用数据库，不恢复重启前内存中的请求、连接和执行任务；只恢复有效缓存文件索引。
- 缓存固定过期，不因活跃上传延寿；过期后尚未重新打开缓存的 R2 Worker 可能失败。
- 不监听、不控制 CompleteMultipartUpload。若外部合并失败且外部未重新发起 UploadPart，本系统不能自行感知或主动修复；有新 UploadPart 时可复用仍有效的字节缓存。
- 预签名 URL 的有效期独立于 VPS 缓存期限；过期的 URL 不能被 VPS 延期使用。
- 原始 aiohttp 超时/取消可能发生在 VPS 重试完成前；不修改原始业务超时设置。
- 非目标 HTTPS 原样隧道传输；目标域名同一 CONNECT 内的非 UploadPart 也需正确转发。

## 部署参数
本地监听 `127.0.0.1:18585`，VPS HTTPS `:8443`（443 已占用）；VPS 地址、TLS 证书、Token、缓存容量与路径由部署环境提供，不提交真实密钥。


## R2 Download Relay v1（独立能力）

下载需求和验收基线单独维护，避免改变既有 UploadPart PUT 需求：

- [R2 Download Relay v1 技术需求与验收标准](R2_DOWNLOAD_RELAY_V1_CN.md)
- 跟踪任务：[Issue #63](https://github.com/sunxu/r2-relay/issues/63)
- 状态：Owner 已确认设计；尚未实现、尚未部署。
- 固定参数：VPS Part 大小 16 MiB、分片阈值严格大于 24 MiB；Mac 单文件并发 16、全局并发 32。四项均由 TOML 配置管理。
- 下载与上传隔离：不改变现有上传 MD5 缓存、1800 秒上传 TTL 和上传配置默认值。


## 2026-11-29 上传可靠性修订（Issue #90）

- RLY-006/007：Mac→VPS 上传协议 v2 使用已有 request_id 去重；不确定的 Prepare 仅允许恢复原执行，数据传输须确认原任务等待正文后才重传；服务端单执行只启动一次 Worker。旧 v1 客户端保持兼容。VPS 重启、记录过期后不重建未知执行。
- RLY-006/010：Prepare、数据各最多额外重试 2 次；状态查询连续最多额外重试 3 次，0.5/1/2 秒退避及抖动；HTTPX 默认 30 秒，上传总预算由本地 TOML `upload.total_timeout_seconds` 配置（正整数，默认 75 秒）；VPS→R2 原重试不变。
- RLY-011/012：成功仍返回真实 R2 响应；最终中继失败（包括 R2 非 2xx）终止请求流，不发送 HTTP 错误码。安全直连条件以现行 RLY-012 为准；未知执行不直传。HTTP/2 可能仅重置流。原调用方自行决定是否重试。
- RLY-015：新增异常日志记录阶段、请求/执行 ID、底层异常类型、HTTP 状态码、耗时，不记录签名 URL、鉴权头或正文。

- 同一 request_id 的明确未准入 503 可安全重试；连接池超时可重试；不明确的请求仍只允许 replay-only。v2 的缓存 507 须有匹配 execution_id 的拒绝证明方可直传。终态恢复直接复用；接收超时沿用现有 transfer TTL，不改变 VPS Worker 截止时间。
- 本地非预期异常安全终止，取消释放内存；上传业务日志及 VPS HTTPX PUT 请求日志脱敏，新增阶段重试与最终结果统计。

- Owner 确认 VPS 最大分片 512 MiB，默认代码及部署示例对齐；默认上传轮询 600ms。明确容量拒绝及丢失缓存 507 的严格终态恢复遵循现行 RLY-012。

- RLY-006/029/033/039：上传预算和轮询仅用于 PUT；Mac Remote 下载使用独立 TOML `download.remote.total_timeout_seconds`（默认 900 秒）和 `download.remote.poll_interval_ms`（默认 200 毫秒），正整数，旧配置继承；GET 不再读取上传执行预算或轮询间隔。保持既有下载协议、单次 HTTP 超时及 Local 后端不变。

- 2026-11-30 Owner 授权 RLY-006/015：Mac RelayClient → VPS 固定 HTTP/1.1；DATA 单次预算按 8 Mbps（十进制）计算、下限 10 秒，受上传剩余预算限制；独立 DATA socket 超时/取消时尝试 abortive close，保留原安全恢复。原调用方、Local Range / Predownload 直连、VPS/Caddy、VPS→R2 与下载预算不变。Remote GET 验收改为实际 HTTP/1.1，历史验收证据不改写。

- Owner 2026-11-30 / RLY-006/015：新增本地 TOML `upload.poll_interval_ms`、`upload.data_min_mbps`、`upload.data_min_timeout_seconds`，均为正整数，默认 600/8/10，兼容旧配置；启动日志记录生效值，保留总预算截断、独立下载预算及原安全恢复。

- Owner 授权 / Issue #98 / RLY-006/007/015：VPS DATA 请求体等待新非空数据或 EOF 的无进展超时默认 5 秒，环境变量 `R2_RELAY_DATA_IDLE_TIMEOUT_SECONDS` 为正整数；不限制连续有效传输或缓存磁盘写入。超时内部返回 408，清理临时文件，v2 保留原执行并恢复 AWAITING_DATA；原执行 TTL、v1 失败语义、R2 Worker、直传安全边界及下载保持不变。
