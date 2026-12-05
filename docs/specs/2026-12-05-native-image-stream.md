# 生图服务原生 SSE 开发规格

2026-12-05 · 图服已实现并通过本地定向验证 · 开发基线 `16c21bd`

## 交付目标

使用 `POST /v1/images/generations` 或 multipart `POST /v1/images/edits` 的客户端可以传 `stream: true`，直接从图服按 SSE 协议读取完整图片。触发本次需求的 11 笔 `gpt-image-2` 请求都在参数校验时因 `stream` 返回了 400。首版交付的是最终成图，逐步清晰的中间图另行立项。网页会话的进度事件携带文本或状态，当前 worker 在取得成品、完成校验和处理后才交付图片。[接口入口](../../src/cgimg/http_api.py) · [worker 成品处理](../../src/cgimg/http_generate.py)

**首版决定在确认成图后发送 HTTP 200 和首个 SSE 事件。** 两种响应格式共用一次现有调度。多图请求沿用调度器的整批返回时机，随后按实际成功张数逐张发送。首图等待期与现有 JSON 请求相同。这样，无账号、容量不足、超时或零成图仍能通过原有 HTTP 错误交付给图服的直接调用方。这也避开了现有网关对“先发 200、随后只有错误事件”的计费歧义。需要即时首包、等待期心跳或边生成边交付多张图片时，另行设计网关错误结算和调度时序。[现有调度](../../src/cgimg/http_dispatch.py)

## 图服直连接口约定

| 输入或结果 | 行为 |
| --- | --- |
| JSON 生成 | 省略 `stream` 或传布尔值 `false` 时沿用现有 JSON。布尔值 `true` 选择 SSE。保留旧模型实际接受的数字 `0`、`0.0` 的非流式语义。其他数字、字符串、数组和 null 走 400。 |
| multipart 编辑 | `stream` 接受小写文本 `true`、`false` 或省略。重复字段、非法值在派发前报 400。上传数量、字节数、像素、文件类型和真实解码校验沿用编辑入口。 |
| 协商与预览 | 响应格式由请求字段决定。单独发送 `Accept: text/event-stream` 仍走 JSON。`partial_images` 可省略或显式为整数 0（multipart 为文本 `0`）。正数返回 400，错误的 `param` 指向 `partial_images` 并说明此服务仅返回成图。负数、小数、布尔值和非法类型按参数错误处理。 |
| 成功与部分成功 | SSE 响应头含 `Content-Type: text/event-stream`（可带 UTF-8 charset）和 `Cache-Control: no-cache`，数量为调度器实际返回的 1 至 `n` 张，`n` 范围沿用 1–4。一张 GIF 对应一个成图事件。实际得到 1 张即只发 1 个事件。 |
| 失败与断连 | 发头前的验证和生成失败仍返回现有 OpenAI 形状的 JSON 错误，保留真实 HTTP 状态和响应头。写流期间连接中断即结束该次传输。已提交任务及租约按原截止时间收尾。传输中断不触发应用层补派。 |

生成用 `image_generation.completed`，编辑用 `image_edit.completed`。`event` 与 JSON 顶层 `type` 严格相同。`created_at` 为 Unix 秒。`b64_json` 直接取已校验成品。`output_format` 为最终交付格式。`size` 为实际成品像素宽高。仅输出有事实来源的字段。当前没有 token 用量证据，事件省略 `usage`。成功流以唯一的 `data: [DONE]` 结束。每条 data 占一个逻辑行，所有事件含末尾空行。下例的 Base64 已省略。

```text
event: image_generation.completed
data: {"type":"image_generation.completed","created_at":1796472000,"size":"1024x1024","output_format":"png","b64_json":"..."}

data: [DONE]

```

## 实现分工

| 负责人 | 交付 |
| --- | --- |
| API / 后端 | 在 `ImageRequest` 统一解析输入并在编辑表单中显式转换。通过两个已知路由选择事件类型。保留现有 `generate` 公共错误映射和请求截止时间。在一次 `app.state.generate(payload)` 成功后才选择返回现有 JSON 或 Starlette `StreamingResponse`。 |
| 图片处理 / 运行时 | 在现有成品校验、静态图适配或 GIF 原件验证处取得实际宽高，随流式请求的内部结果传回。公开 JSON 的条目保持原形。原生尺寸、比例、精确画布、超分和 GIF 都以最终输出为准。复用已有图像对象，避免为补元数据再次解码整张图片。 |
| 网关集成 | 在本地隔离环境以图服为 API Key 账号的上游，分别验证直连、Sub2API、NewAPI。记录各跳实际输入、内容类型、事件名、交付张数、计费依据及派发次数。 |
| QA / 维护 | 用现有 FastAPI 测试夹具替换生成引擎，按下表覆盖协议和回归。实现合入时更新对接手册内两处仅支持非流式的描述，补生成、编辑以及长请求的客户端示例。 |

复用 [HTTP 路由](../../src/cgimg/http_api.py)、[编辑解析](../../src/cgimg/http_edits.py)、[错误映射](../../src/cgimg/http_image_validation.py) 和 [成品校验](../../src/cgimg/http_image_output.py)。序列化器只接收已验证的成品和公开元数据。可在独立的小模块中用同步迭代器逐图生成 SSE 字节，由 Starlette 在线程池驱动。每次最多编码一张，写完再取下一张。在构造或返回 `StreamingResponse` **之前**检查整批待发条目的结构、非空图片和必要元数据。Starlette 先提交响应头再进入迭代器。把校验放进迭代器会把原可报告的 502 变成半截 200。校验直接查看现有对象，循环序列化时一次只持有一张额外图片的编码数据。避免把整个 JSON 响应再反序列化、在事件循环编码几十 MiB、一次拼出四张图片，或为每个客户端开常驻线程/无界队列。使用已有 FastAPI、Starlette 和 Python 标准库。

流式是客户端传输选择。调度、子进程的单张执行、账号重选、持久化租约及额度结算继续走原入口。首版不引入第二次生成调用、后台任务表、vendor 改动或渠道参数覆盖。故障日志沿用脱敏的请求标识、阶段和错误码。图片、Base64、参考图、prompt、账号和凭据均不进入响应诊断或日志。[worker 结果传递](../../src/cgimg/http_worker.py) · [现有配额结算测试](../../tests/test_http_managed_usage.py) · [对接手册](../../deploy/README.md)

## 网关联调边界

以本地源码 NewAPI `5cdd458b9`、Sub2API `e5517b6cb` 为参考。以下是联调用例的依据，部署环境中的限值和计费模式需在相应验收环境核对。

- **单图和编辑。** Sub2API 的 OpenAI API Key 路径会透传合法 SSE。NewAPI 按 JSON 顶层类型识别两种 completed 事件。各层应只把有图片数据的完整事件计入成功。按真实输出取 `size`。两层价格规则各自核算。Sub2API 源码入口为 `backend/internal/service/openai_images.go` 和 `image_output_accounting.go`（同目录）。NewAPI 入口为 `relay/channel/openai/relay_image.go`。
- **多图。** 首版图服直连接口按一笔 SSE 请求交付多张成图。现有 Sub2API 在 `n > 1` 时向上游发一笔非流式批量请求，NewAPI 可把返回的 JSON 再封成 SSE。该转换当前固定使用 `image_generation.completed`，包含编辑批次。因此单测要覆盖图服自己的编辑事件。联调须单列经 NewAPI 的多图编辑事件差异。要对外承诺该路径返回 `image_edit.completed`，需独立修正并验证 NewAPI 的 JSON 转 SSE 分支。该分支仅复制 `b64_json`、`url` 和 `revised_prompt`，图服旧 JSON 的条目只含图片，因此此路径也不保证交付 `size` 或 `output_format`。分别验 Sub2API 缺少实际尺寸时使用的输入或默认计费档位，以及 NewAPI 的请求价格快照。核对 `openai_images.go` 中的 `forceNonStreamingBatch` 和 NewAPI 的 `openaiImageJSONAsStreamHandler`。
- **超时与首字节。** 默认图服总预算为 900 秒，从鉴权后开始，包含上传、调度、作图和处理。晚发头期间没有图服心跳。核对客户端、反向代理和两级网关的有效响应头等待、空闲和整次请求预算，按最短者验证慢图。响应头等待需覆盖约定生成时长并留传输余量。用可控延迟测试即可。等待预算不匹配的路径须记录实际界限，不能把“支持 stream”当成长连接提速或保活保证。
- **大图。** 单图交付最多 64 MiB，Base64 最多 89,478,488 字节，单事件还含 JSON 和 SSE 开销。Sub2API 分别限制单行、完整事件和排队字节。NewAPI 扫描器限制单行。核对两层实际限值，覆盖合法大图及边界截断。用传输分块输送单个合法 SSE 事件。不能把一张图拆成多条 completed，也不能在 Base64 中插入换行。多图降级后走整批 JSON，还受 Sub2API 的 `gateway.upstream_response_read_max_bytes` 限制。源码默认 128 MiB，两张各 64 MiB 的图片经 Base64 即约 170.7 MiB。加入“单帧合法、整批超限”的失败和计费用例。若环境上限不足，单列受影响上限，不以放宽全局限制作为图服改动。源码入口为 Sub2API 的 `sse_transport_limits.go` 和 NewAPI 的 `relay/helper/stream_scanner.go`。
- **失败与计费。** NewAPI 若启用下行心跳，可能在等待图服期间先向客户端提交 200。此后图服发出的 HTTP 429/5xx 会在外层表现为流内错误。用一次超过首个网关心跳的慢失败，逐跳核对图服真实状态、`Retry-After`、外层错误并确认零产出时的账单。相关代码为 NewAPI 的 `relay/channel/api_request.go` 和 `controller/relay.go`。
- **传输截断。** 应用可预见的零图失败应在 SSE 开流前返回。NewAPI 的普通流内 error 是软错误，零 completed 或传输中断时可能保留请求张数。Sub2API 的 API Key 透传也不能把 HTTP 200 当成成图证明。注入发送首个完成事件前截断、发送一张后断开，分别核对客户端可见结果、上下游实际生成和两级账本。区分“确实零产出”和“上游已出图但客户端断开”。发现零产出记为成功、重复收费或重复派发时，记录在哪一层发生并修正后再开放该路径。

## 验收与定向测试

| 场景 | 可观察的通过条件 |
| --- | --- |
| 默认与非法输入 | 两个入口省略或关闭流式均返回旧 JSON。历史数字零、仅给 Accept、非法真值、重复表单字段、预览参数、非法参考图均有定向断言。非法请求的派发次数为 0。 |
| 单图、编辑、部分成功 | 本地替身仅派发一次。真实可解码小图的字节、格式和宽高与成品一致。编辑字段正确。校验每个空行、事件次序和唯一的 DONE。`n=4` 只成功 1 张即只有一个 completed。四张成功对应四个事件。GIF 帧数不增加事件数。 |
| 错误响应 | 覆盖鉴权 401、参数 400、上传过大 413、容量 429 及 `Retry-After: 10`，并沿用现有 502/503/504 对应失败。零成图和意外缺失内部元数据都应在返回 `StreamingResponse` 前失败。后者为脱敏 502。测试应断言原始 ASGI 状态和无 completed 事件。 |
| 慢图、慢读和断连 | 用阻塞的假引擎配合 ASGI `send` 记录实际发送时间。结果确认前没有成功响应头，释放后首个事件是成图。每张图按背压交付。断开写流、在最后一张后断开及资源清理均不增加生成次数，后续请求可用。验证真实时序时不能仅靠会缓冲响应的 TestClient。 |
| 两级网关 | 对同一组确定性假图和错误按上节逐跳核对，覆盖单图生成、单图编辑、多图及部分成功。再验证慢响应头、大帧、损坏帧、零产出与已出图后断连。记录实际张数与账本，不发起付费生产生图。 |

## 本次实现与验证记录

图服在整批结果完成后检查每张图片的必要元数据和 Base64 边界。通过后才交给 `StreamingResponse`。编码数据每次最多写 256 KiB，属于同一条 SSE data 行。已发送的图片逐张从待发列表移除。成品尺寸与格式在原 worker 校验过程中取得。[响应实现](../../src/cgimg/http_image_stream.py) · [SSE 回归测试](../../tests/test_http_image_sse.py) · [对接示例](../../deploy/README.md)

| 验证位置 | 实测结果 |
| --- | --- |
| 图服 HTTP 和 ASGI | 144 项通过。覆盖 JSON、multipart、两种完成事件、实际完成张数、长帧、整批预检和脱敏错误。用阻塞假引擎确认生成完成前无成功响应头；分别在第一张和最后一张完成后断连，派发次数仍为一次，下一笔请求可用。 |
| 成品处理和 worker | 79 项通过。覆盖 GIF 成品、静态转换、精确宽高、托管与旧账号的 worker 输入/输出边界。普通 JSON 保持原有形状。 |
| 图服大图传输 | 单个真实可解码的 64 MiB PNG 作为假引擎成品。89,478,488 个 Base64 字节分 342 块发送，每块至多 262,144 字节；接收端散列相同，一个完成事件、一个 DONE。该记录验证图服 ASGI 传输，不代表生产代理限额。 |
| 两级网关的单图 | 在本地用图服 ASGI 接受 Sub2API 构造的实际请求，使用 8×6 PNG 替代付费生成；将 Sub2API 的响应字节交给 NewAPI 适配器。生成和编辑各派发一次，客户端分别收到正确的事件名、实际尺寸、格式、相同的图片和一个 DONE。两处适配器的确认图片数均为 1。 |
| 多图编辑与真实零图失败 | 请求 4 张、产出 2 张时，Sub2API 用一笔非流式请求访问图服。NewAPI 包装出两条 `image_generation.completed`，缺少尺寸与格式。图服零产出返回 HTTP 502，Sub2API 进入可切换账号的错误分支。该测试在适配器处结束，不证明完整路由最终是否重提。 |
| 断流后的计价输入 | NewAPI 在第一条成图帧中途 EOF 或仅收到 DONE 时，适配器正常返回，确认图片数为 0，计价输入仍为 1。完整交付一张后 EOF 时为 1/1。前两项是已有网关风险；该路径开放前须单独核实并处理。以上数字取自适配器，未作真实账户扣费。 |
| 代理边界与慢失败 | 将 Sub2API 的批量读限设在实际响应长度 263 字节时交付两张；设为 262 时返回 502，本次调用一次，没有进入 Sub2API 账号切换。NewAPI 已发心跳后，慢 429 及上述 502 均表现为 HTTP 200 加 error、DONE，不携带 Retry-After，其重试策略停止。发心跳前的同一 502 可能被 NewAPI 重试。 |
| SSE 行与事件限额 | Sub2API 行或事件超限时只发送错误，确认产出为零。NewAPI 的 1 MiB 行限测试中，限内成功一张；超限时记录 scanner_error、计数零，计价输入仍为 1。这里使用本地缩小的限值触发实际解析与策略逻辑。 |

在图服根目录执行的定向命令如下。HTTP 测试环境报告一条 Starlette TestClient 的 httpx 弃用提示。项目全量测试未运行。

```sh
.venv/bin/pytest -q tests/test_http_api.py tests/test_http_edits.py tests/test_http_image_sse.py
.venv/bin/pytest -q tests/test_http_image_output.py
.venv/bin/pytest -q tests/test_http_generate.py tests/test_http_generate_edit.py
git diff --check
```

网关联调使用本地临时 Go overlay，源码基线见上节。Sub2API 的 `TestCGIMGNativeLocal` 将实际出站请求交给本地图服，NewAPI 同名用例消费其输出。`TestCGIMGNativeTransportCut` 注入截断。另有 5 项仓内定向用例覆盖批量改写、流内错误、JSON 错误、断连。应用鉴权、渠道重试调度、真实两级账本、生产代理时限及生产生图仍待相应环境验收。本次仅修改图服。

本次隔离验证的 Go 选择器如下。`GW` 指向本次验证生成的临时 overlay 与 Go / ASGI 夹具目录。使用本地模块缓存及 `GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local`，图服路径与 Python 分别由 `PYTHONPATH`、`CGIMG_FIXTURE_PYTHON` 指定，`CGIMG_FIXTURE_DIR="$GW"`。夹具使用临时目录，不作为仓内回归依赖。以下命令按各自仓库运行。

```sh
# Sub2API backend，先产出实际响应帧
go test -p 3 -mod=readonly -vet=off -c -overlay "$GW/sub_overlay.json" -o "$GW/sub.test" ./internal/service
"$GW/sub.test" -test.timeout=40s -test.v -test.run '^(TestCGIMGNativeLocal|TestOpenAIGatewayServiceForwardImages_APIKeyMultipartBatchDisablesUpstreamStream|TestOpenAIGatewayServiceForwardImages_APIKeyUsesSingleNonStreamingBatchRequest)$'
go test -p 3 -mod=readonly -vet=off -v -count=1 -timeout=20s -overlay "$GW/sub_bounds.json" -run '^TestCGIMGBatchJSONCeiling$' ./internal/service
go test -p 3 -mod=readonly -vet=off -v -count=1 -timeout=20s -run '^TestImageStreamTransportLimitEmitsErrorAndPreservesUsage$/^passthrough$/^async_true$/^(line|event_bytes)$' ./internal/service

# NewAPI，消费上一阶段的响应帧及故障样本
go test -p 3 -mod=readonly -vet=off -c -overlay "$GW/new_overlay.json" -o "$GW/new.test" ./relay/channel/openai
"$GW/new.test" -test.timeout=30s -test.v -test.run '^(TestCGIMGNativeLocal|TestCGIMGNativeTransportCut|TestOpenaiImageHandlersReturnJSONError|TestOpenaiImageStreamHandlerRecordsUpstreamErrorEvent|TestOpenaiImageStreamHandlerClientDisconnectKeepsRequestedCount)$'
go test -p 3 -mod=readonly -vet=off -v -count=1 -timeout=20s -overlay "$GW/new_bounds.json" -run '^TestCGIMGImageLineCeiling$' ./relay/channel/openai
go test -p 3 -mod=readonly -vet=off -v -count=1 -timeout=20s -overlay "$GW/new_bounds.json" -run '^TestCGIMGImageLateFailure$' ./controller
```
