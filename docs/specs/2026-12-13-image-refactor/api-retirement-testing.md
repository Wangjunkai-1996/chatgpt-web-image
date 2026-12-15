# 测试与计费 · 内部 v1 退役

[五阶段总册](api-retirement-development.md) · [图服 HTTP](api-retirement-http.md) · [网关与调用方](api-retirement-gateway.md)

**本地离线回归已覆盖协议、统计及部分计费行为。** 下文以图服 `cb4829b` 和 Sub2API `352709d61e` 为改动前基线。[实现记录](api-retirement-implementation.md#最终镜像与网关)另有实际请求的图服结果和 Sub2API 用量抽样核对。客户端实收和 NewAPI 最终净扣费缺少独立回执。

## 先读一个例子

从[图服对照用例](../../../tests/test_http_image_v2.py#L48)追到[原因映射](../../../src/cgimg/http_image_summary.py#L34)，再看[夹具导出](../../../tests/export_image_http_fixtures.py#L24)。固定时间和 PNG，生成与 multipart 编辑各请求 4 张。串行替身提供两种可重复的停止点。

| 合成场景 | 单图 worker 调用次数 | 整批调度次数 | 私有 v2 摘要 | 公开响应与按张计量 |
|---|---|---|---|---|
| 第 2 张后无可用容量 | 2 | 1 | `partial`，2/4，`capacity` | HTTP 200，2 张，计 2 张 |
| 第 3 次调用时模拟结果轮询超时 | 3 | 1 | `partial`，2/4，`result_timeout` | HTTP 200，2 张，计 2 张 |

两份公开正文在同一传输模式下应相同，经网关转发的两组 JSON 样例各发一次图服请求。第 3 次 worker 调用属于同一批。按请求中的 `n=4` 计量会多计 2 张，按 worker 调用次数计量会在超时场景多计 1 张。两张内容相同的图仍计 2 张，多帧 GIF 计 1 张。

**练习**　让替身保留两张有效图片，只把摘要中的 `response_images` 改为 1。先断言网关报告协议异常，仍保留两张图片，公开正文无 `summary`，没有第二次请求。再把摘要恢复为 2，将其中一张的 Base64 换成无效字符串，期望只剩 1 张。对应网关用例为 `TestPrivateImageProtocolJSONCompatibility`。这组反例能发现直接按摘要计数的错误。

## 已有离线用例

| 输入或故障 | 必查结果 | 阅读入口 |
|---|---|---|
| 认证失败、坏 JSON、上传过大 | 分别为 401、400、413，零调度。前两者没有图片结果事件 | [早期错误](../../../tests/test_http_image_v2.py#L143) |
| 已请求 SSE，第 2 张缺元数据 | 发头前整批返回 502 JSON，零图，无完成事件。单次请求只调度一次 | [整批校验](../../../tests/test_http_image_sse.py#L122)、[双版失败](../../../tests/test_http_image_v2.py#L112) |
| 单图 SSE 完整，或图服 v1、v2 的一个事件跨块 | 按完整事件计数，逐图顺序不变。公开流末尾仅一次 `[DONE]`，隐藏 `image_batch.completed` 和私有字段 | [分块测试](../../../tests/test_http_image_sse.py#L75)、`TestPrivateImageProtocolSSE` |
| 首图后 EOF、半个事件、摘要重复、摘要后缺结束 | 只保留完整且已校验的图片，报告协议异常，禁止补发 `[DONE]`。零完整事件计 0 | `TestPrivateImageProtocolSSE`、`TestPrivateImageProtocolPythonContract` |
| 响应丢失、v2 意外 404、429 摘要自相矛盾 | 双版可选时也只访问 v2 一次。公开返回 502 和 `upstream_outcome_unknown`，不改发 v1 | `TestPrivateImageProtocolNoReplayAcrossVersions` |

**断连用例的边界**　图服已在 v1、v2 分别模拟[编辑上传断开](../../../tests/test_http_edit_deadline.py#L17)和[发出第 1 或第 2 张后断开](../../../tests/test_http_image_sse.py#L136)。前者零调度、零结果事件，临时文件关闭、上传槽归还。后者一次调度，响应已构造，原有结果事件只记一次，不补发 `[DONE]`。两者各计一次入口命中和一次断连。

**传输差异**　私有图服的多图请求即使指定 `stream=true`，网关 `ForwardImages` 也走批量 JSON。多图 SSE 夹具直接送入 `handlePrivateImageV2SSE`，只证明解析器能处理这类流。单图 SSE 才通过转发路径检查流式交付。客户端断流时，图服已构造、网关已验证、客户端已收到的张数可能不同，逐层记录。

## 读懂统计和计费结果

[图服统计](../../../src/cgimg/http_protocol_stats.py)按请求入口及应用侧结束状态累计。[窗口工具](../../../scripts/check-image-protocol.py)需要至少两份连续快照，使用第一份作为基线。序号跳跃、进程切换或计数倒退会触发 `invalid_window`。期初仍有 v1 在途或期间新增 v1 请求，优先报告 `v1_observed`。

例如期初有 1 笔 v2 生成在途，期间又进来 1 笔，结束时只增加了 1 次 2xx。完成的可能是旧请求。工具按每条路由计算 `max(0, 2xx 增量 - 期初在途)` 后求和，得到 `v2_new_2xx_min=0`，报告 `insufficient_samples`。仅有 404、断连或在途请求也不能通过。`window_checked` 只证明该窗口没有观测到旧请求且至少有一个新 v2 请求在应用侧完成 2xx。仍需核对操作覆盖、采集起止与交付结果。

Sub2API 相关文件位于 `backend/internal/service/`。先读 `openai_images_private_v2_contract_test.go` 的 `TestPrivateImageProtocolPythonContract`。它用独立保存的合成 PNG、时间戳、公开 JSON 和 SSE 格式校验响应，逐项检查场景及重复项。即使拿一条重复样本替换另一条、保持总数不变，测试也会失败。

| 输入来源 | 日志标识 | 对照范围 |
|---|---|---|
| 当前图服默认导出 | `external=true, fixtures=16` | 生成、编辑各 3 条 JSON 和 5 条 SSE，独立校验公开响应 |
| 过渡提交 `7a32c20` 默认导出 | `external=true, fixtures=32` | 双版各 16 条。旧版 SSE 只核对公开格式，旧版 JSON 还经过网关转发 |
| 未设置 `CGIMG_HTTP_FIXTURES` | `external=false, fixtures=16` | 使用 `testdata/private_image_v2.json`，仅验证网关与冻结样本的兼容性。跨仓验收仍需本次导出 |

再读 `openai_images_private_v2_billing_test.go` 的 `checkPrivateImageBilling`。每组 v2 的 16 条中，10 条走完整转发并执行 `billing` 子测试，含生成和编辑的完整 JSON、两种部分交付 JSON、完整与首图后截断的单图 SSE。其余 6 条是多图 SSE 解析器样本。

测试把同一转发结果交给 `RecordUsage` 两次，只发一次图片请求。合成单价为 0.01，倍率为 1，交付 2 张应计 0.02，单图截断前已收齐 1 张应计 0.01。仓储替身第二次返回 `Applied=false`，断言两次命令和指纹相同、余额缓存只扣减一次、没有额外直接扣款。真实仓储能否识别重复任务、结果未知时的结算、NewAPI 最终账单仍待验证。

## 五阶段的验收门槛

| 阶段 | 离线检查 | 允许继续的证据 |
|---|---|---|
| 1 统计 | [挂载前缀、断连与写出失败](../../../tests/test_http_protocol_stats.py)、[窗口缺口与跨窗口请求](../../../tests/test_http_protocol_window.py) | 六条路径各自计数准确，结果事件数量不变。两端实际统计连续，未解释的旧调用为零 |
| 2 回退 | 清空隔离缓存后切换到备用网关，再执行模型查询、生成、编辑和管理自测 | 主备分别命中内部 v2，公开 v1 仍可用。低频任务有独立验证记录 |
| 3 交付与计费 | 交付张数、截断、未知结果不重放、有图时重复提交计费任务 | 验证发往图服的请求次数、两层用量和最终净扣费，重复任务没有第二笔有效扣费。另附下节业务对账 |
| 4 停用 | [开关组合、旧路径首响应和恢复双版](../../../tests/test_http_api_retirement.py) | 两版都关闭时拒绝启动。只开 v2 时三个旧路径按原方法访问均为 404、零调度。另证实没有扣费，恢复后仅处理新请求 |
| 5 删除 | 移走旧路由后仍用原始公开客户端及允许回退的网关验收 | 公开协议、故障响应与计费复验通过。保留旧路径负例，测试不依赖运行中的内部 v1 |

## 如何核对真实账单

1. 从已有自然请求中分别选生成与编辑样本，登记实际经过的网关、传输方式和结算模式。用已有请求关联信息逐层核实，若同一请求对应多个图服 `case_id`，逐一解释。报告只留样本代号、脱敏数值与证据位置，不复制原始请求或图片。
2. 记录图服构造张数、网关有效张数、可证实的客户端实收张数和流结束方式。历史 NewAPI 的 `status=ok` 也可能对应 `end_reason=eof`。检查实际结束标记或结束原因。缺少任一关键证据时标为待核，避免把 200 直接算作完整交付。
3. 逐层复核用量、计费模式、当时适用的价格和倍率，追到最终扣费、撤销或退款。按张计费的完整传输样本应只结算有效张数，部分交付 2/4 按 2 张核算。其他模式按实际规则复算。Sub2API 和 NewAPI 分别核对本层账本，金额单位可以不同。一个业务请求在同一层无重复结算。
4. 结果未知、各层实收张数不同、缺少账单或无法关联时，保留未决记录并暂停推进。禁止重放请求补证或仅凭摘要调账。若停用后出现差异，按[回退判断](api-retirement-development.md#发布负责人怎样判断回退)恢复双版。

[历史 8 个本地样本](api-migration.md#L55)使用内存账本和临时 SQLite。它们能说明当时的代码行为，实际事务和最终扣费仍需另验。

## 开发时的定向检查

在图服根目录按改动范围选取。用 `.venv/bin/python -B -m tests.export_image_http_fixtures` 生成 v2 输入。跨仓导出和网关测试见[网关定向验证](api-retirement-gateway.md#定向验证)。核对日志来源、实际用例名和数量，`SKIP`、`no tests to run` 或缺少指定的输入都不能计为通过。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_protocol_stats.py tests/test_http_protocol_window.py tests/test_http_api_retirement.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_image_v2.py tests/test_http_api_migration.py tests/test_http_image_sse.py tests/test_http_edit_deadline.py
```

在含本次改动的 Sub2API `backend/` 目录，使用本机 Go 1.27.5 和已缓存依赖。将 `fixture_file` 设为本次导出文件的绝对路径。仅复验契约及其计费子测试时运行第一条。单独检查返回张数和倍率时运行第二条。

```sh
env GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off CGIMG_HTTP_FIXTURES="${fixture_file:?请指定本次导出文件}" go test -mod=readonly ./internal/service -run '^TestPrivateImageProtocolPythonContract$' -count=1 -timeout=30s -v
env GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off go test -mod=readonly ./internal/service -run '^(TestForwardOpenAIImages_ActualOutputCountIndependentOfBillingSwitch|TestOpenAIGatewayServiceRecordUsage_ChannelImageBillingUsesImageCountAndSharedMultiplier)$' -count=1 -timeout=30s -v
```
