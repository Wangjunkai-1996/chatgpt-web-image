# 账号池 HTTP 接口、停写与回归

2026 年 12 月 14 日 · 源码基线 `0f2cdec` · 开发规格，待实现

[开发总览](account-pool-development.md) · [调度和进程](account-pool-runtime.md) · [存储和迁移](account-pool-storage.md) · [分批上线](account-pool-rollout.md)

## 现有接口与功能覆盖

| 入口 | 必须保留的行为 | 现有定向覆盖 |
| --- | --- | --- |
| `GET /v1/models`、可选的 `GET /v2/models` | 同一模型目录和 Bearer 鉴权，响应无图片摘要。`CGIMG_ENABLE_IMAGE_API_V2=1` 才挂载三条 v2 路由。模型查询没有派发和账本副作用。 | [HTTP API](../../../tests/test_http_api.py#L43) · [v2 路由](../../../tests/test_http_image_v2.py#L143) |
| `POST /v1/images/generations`、可选的 v2 同名入口 | 保留非空提示词、模型、`n=1…4`、比例和尺寸预设、画质映射、`b64_json`、`user` 以及未知字段校验。覆盖 PNG、JPEG、WebP、GIF 和静态超分。GIF 的模型、帧数、帧延时和像素上限按原规则校验。 | [参数、格式和部分交付](../../../tests/test_http_api.py#L87) · [模型与大小定义](../../../src/cgimg/http_api.py#L47) |
| `POST /v1/images/edits`、可选的 v2 同名入口 | 仅接收 multipart 的 `image`、`image[]`，混用时保留顺序。1–8 张单帧 PNG、JPEG 或 WebP。校验文件大小、像素、文件类型、重复字段、截断、解码和安全的错误参数名。维持独立上传验证槽，关闭所有临时文件，上传时限计入同一整单截止。 | [上传解析和清理](../../../src/cgimg/http_edits.py#L133) · [编辑参数](../../../tests/test_http_edits.py) · [编辑时限](../../../tests/test_http_edit_deadline.py) |
| 普通 JSON 响应 | 同一派发返回的已确认图片按收集顺序交付，实际图片数不超过 `n`。完整和部分结果沿用 HTTP 200，v1 使用 `created`、`data`，v2 附同次派发的 `summary`。零图沿用既有失败映射。 | [共用响应](../../../src/cgimg/http_api.py#L246) · [双版对照](../../../tests/test_http_image_v2.py#L45) · [生成续批](../../../tests/test_http_admission_stop.py#L89) |
| `stream=true` | 仅返回完成的图。分别使用 `image_generation.completed` 和 `image_edit.completed`，每张一事件。v2 在逐图事件后加一条 `image_batch.completed`，完整发送以一次 `[DONE]` 收尾。发头前验证整批。零图或预检失败仍返回 JSON。发头后断连保留已发送的数据，禁止补造完成事件。 | [SSE 序列化](../../../src/cgimg/http_image_stream.py#L17) · [逐图事件和断连](../../../tests/test_http_image_sse.py) · [双版早期失败](../../../tests/test_http_image_v2.py#L103) |
| `GET /healthz`、`GET /readyz` | 健康探针反映进程。受保护的就绪查询返回本地配置状态、可用量和派发计数。账号已配置但暂时无可用量时继续返回配置状态。完全未配置时继续返回 `503 upstream_not_configured`。 | [探针](../../../src/cgimg/http_api.py#L221) · [验证配置、只读和去重](../../../tests/test_http_admission_diagnostics.py#L112) |
| `PUT /internal/accounts/{source_instance}/{account_id}` | 维持独立管理鉴权、来源/目标授权、请求限制和原响应。覆盖启用类 `enroll`、`reauthorize`、`resume`，暂停类 `operator_pause`、`plan_unconfirmed`，移除类 `operator_remove`、`plan_paid`、`official_terminal`、`source_deleted`，含永久终态。精确重放返回 200，新版本接受返回 202，旧版本、同版本不同命令、冲突身份等返回原 409 代码。 | [管理路由](../../../src/cgimg/http_management_api.py#L97) · [命令规则](../../../src/cgimg/http_managed_schema.py#L19) · [幂等与撤销](../../../src/cgimg/http_managed.py#L80) · [管理用例](../../../tests/test_http_managed.py) |
| `GET /internal/accounts` | 保持来源校验、点查缺失的 `row=null`、按 `account_id` 升序的游标分页和 `next_after_account_id`。回执维持现有状态、版本、用量及观察字段。分页条件只限制回执列表，计算占用原因要关联跨页、跨来源和普通账号的冲突。点查与分页均保留 `Cache-Control: no-store`。 | [参数与响应](../../../src/cgimg/http_management_api.py#L131) · [回执计算](../../../src/cgimg/http_managed.py#L29) |

## 第一批改动

1. 接入控制复用现有路由和鉴权。按匹配路由识别版本，在鉴权后、获取上传验证槽或调用派发与管理写入之前统一登记。检查模式并登记与开始排空共用一个同步边界。同步区只改模式和计数。框架可在依赖执行前解析生成 JSON，保留提前校验的响应顺序。登记后复用既有整单截止和一个 `ImageCase`，编辑转入生成时沿用该上下文。管理写入的登记覆盖命令提交和结果结束。 [鉴权和时限](../../../src/cgimg/http_api.py#L172) · [编辑入口](../../../src/cgimg/http_api.py#L299) · [早期错误](../../../tests/test_http_image_v2.py#L143)
2. 将 HTTP 活动记录延伸到 ASGI 响应发送结束，包括最后一段 JSON/SSE、异常、取消和断连。用单一所有者配合 `finally` 归还计数，避免处理器已返回 `StreamingResponse` 时提前判定排空。现有 `active_image_requests` 只反映调度器中的等待和派发。新增的受保护状态显示已受理上传、等待、生成、响应发送、管理写和维护等计数，并与普通/托管子进程、延迟结算与持久账本核对。计数清零与可停写须分别确认。 [现有调度计数](../../../src/cgimg/http_dispatch.py#L567) · [延迟收尾](../../../src/cgimg/http_worker_cleanup.py#L97)
3. 排空时阻止新生成、编辑、管理写和新维护领取，允许先前已登记的任务在原时限内完成。后台维护有单独的暂停领取入口，受理矩阵覆盖管理配置在启动时自动启动维护的路径。排空核验后进入冻结，存储入口按持久许可关闭所有业务写入。无许可、模式不明及只读验收启动时保持冻结。恢复接入前验证许可、账本标识和模式。 [生命周期](../../../src/cgimg/http_api.py#L150) · [维护循环](../../../src/cgimg/http_maintenance.py#L21)
4. 排空和冻结期间保留允许的本地读操作。`/readyz` 走纯读快照，沿用不补 ID 的语义。管理查询的 `migrate=False` 仍经 `_locked()` 创建锁文件，冻结时改用纯读快照。测试使用不可写目录核对业务数据与目录元数据。运维日志独立落盘。账本损坏或无法读取时保持故障状态并留存内部原因，健康探针仍可报告进程状态。 [就绪读](../../../src/cgimg/http_accounts.py#L178) · [管理读](../../../src/cgimg/http_managed.py#L58) · [建目录和锁文件](../../../src/cgimg/http_accounts.py#L49)

## 错误、事件与网关联动

- 保留正常运行的图像公开错误、状态、头和失败优先级。容量用 `429 server_busy` 与原 `Retry-After`，整单截止用 `504 image_request_timeout`，结果轮询超时沿用 `502 image_request_timeout`。上游内容审核、需要本地文件、文本结果、缺少图片、上游终止和额度失败，继续由已知错误表映射。未知异常以通用 502 脱敏。管理存储故障沿用 `503 account_store_unavailable`。 [HTTP 错误分支](../../../src/cgimg/http_api.py#L273) · [结果错误表](../../../src/cgimg/http_result_errors.py#L17)
- 维护态拒绝拟用 `503 service_maintenance`。图像沿用现有 OpenAI 风格 `error`，启用的 v2 图片路由同时带 `failed` 摘要。请求张数未解析时保留 `null`。管理沿用 `{"code": "service_maintenance"}` 和 `Cache-Control: no-store`。未鉴权请求及未挂载路由沿用原响应。变更随第一批离线验证网关兼容，再用于发布控制。 [共用错误处理](../../../src/cgimg/http_api.py#L202) · [v2 摘要](../../../src/cgimg/http_image_summary.py#L40) · [管理响应](../../../src/cgimg/http_management_api.py#L54)
- 调度与存储用结构化内部原因区分普通容量、短时存储争用、账本不可用、许可拒绝、候选资格变化与整单超时。保留 `pool_lock_busy` 与 `pool_lock_stop` 的既有图表口径。续批发生存储异常时保留已确认的图与 200，v2 继续使用既有原因分类或 `unknown` 兜底，准确原因留在此次派发的脱敏事件中。新增图像公开码或 v2 原因枚举另行评审。 [调度结果记录](../../../src/cgimg/http_dispatch.py#L670) · [现有争用字段](../../../src/cgimg/http_capacity_evidence.py#L20) · [部分摘要](../../../src/cgimg/http_image_summary.py#L12)
- 使用本地 `case_id`、合法网关请求号和内部尝试 ID 关联事件。已建立上下文且构造响应的请求记录一次 `image_request_result`，其中张数是准备发送张数。鉴权失败、早期坏 JSON、上传中途断连均保留零条结果的基线行为。拟议的图像维护拒绝应先建立上下文，再返回错误并记录一次结果。若新增发送中断日志，使用独立事件，避免重复计入请求结果。维护拒绝和主动参数错误分别聚合。为维护错误增加公开码允许项，在事件字段与枚举中允许新增的内部原因，并核对轮转文件上的归因和说明。只保存已允许的代码、阶段、耗时、张数和脱敏关联字段。 [响应事件](../../../src/cgimg/http_diagnostics.py#L238) · [允许名单](../../../src/cgimg/http_image_evidence.py#L17) · [事件字段](../../../src/cgimg/http_event_log.py#L24) · [原因归并](../../../src/cgimg/http_error_report.py#L55) · [个案说明](../../../src/cgimg/http_error_case.py#L74)
- 使用现有双版 HTTP 夹具补完整、部分、断流、429 和维护 503 的网关对照。普通请求按有效图片数计费，v2 摘要仅用于内部诊断，正常和断流场景均核对网关收到的图片数、公开响应和实际结束原因。账本故障或结果未知禁止自动换 v1 重送。对 NewAPI 的公开提示词映射有需要时作为独立网关改动。 [双版和网关联调](api-migration.md#双版适配与离线联调) · [HTTP 夹具](../../../tests/export_image_http_fixtures.py)

## 需要补齐的用例

| 计划新增或补充 | 固定输入与验收 |
| --- | --- |
| 停止接入与恢复 | 参数化 v1/v2、生成/编辑、JSON/SSE、管理写。先以事件屏障停住已受理任务，再触发排空。随后到达的合法请求返回维护错误，无上传槽、派发、管理提交或新维护领取。旧任务能结算和发送。复验未鉴权的 401、早期 JSON 校验错误和未挂载路由的 404。 |
| 上传、响应与异常收尾 | 用 ASGI 事件驱动模拟上传读、生成校验、排队、管理提交、JSON/SSE 发送卡住和断连。覆盖超时、取消、半途断开及响应构造异常。已受理计数保持到对应终态，上传文件与资源归还各一次，延迟进程退出仍阻止停写。 |
| 重启与只读 | 在管理配置开启时分别以排空、冻结、只读验收、缺失许可和许可不匹配状态启动。检查维护未领取、未初始化写入、健康路由正常、只读查询不会触发 JSON 迁移或锁文件创建。账本错误在脱敏日志可被查询，拒绝图像无调用。 |
| 管理契约 | 用合成账号和固定时钟覆盖全部操作类别、精确重放和冲突、永久终态、状态及回执、点查缺失和边界分页。账本夹具预置同一身份的跨页、跨来源及普通账号记录，确认占用原因覆盖整个池。对管理路由复验来源限制、目标冲突、请求体与查询参数限制和错误响应头。用屏障控制校验命令时的排空，以及撤销与发送的两种顺序。比较 JSON 和 SQLite 的可见结果。 |
| 带账本的端到端对照 | 对两个独立临时账本、相同业务输入、同一合成 worker 运行固定日志夹具。避免只替换 `app.state.generate` 而绕过真实调度。复核 `n=1…4`、生成和编辑、静态和 GIF、完整/部分/零图、编辑拒绝、争用、容量、账本故障、已确认超时或未知结果。网关回放比对请求次数、实收张数和对外响应。 |
| 事件与回退 | 构造一条维护拒绝、一条账本故障、一条短争用、一条结果未知，按 `case_id` 查到正确归因。加入合成的敏感输入确保不进入主事件、轮转文件、错误归档及查询报告。断流后不多出结果记录。迁移前后按同一方法核对管理回执、就绪计数、派发记录和未决状态。 |

CLI 和 MCP 的参数模式、登录状态、模型读取、图像与幻灯片交付继续用原认证目录和处理流程。HTTP 普通模式目前可能回落共用路径。上线前按真实平台和配置解析路径，确保会写 HTTP 账本的工具已纳入发布控制或隔离。只在修改共享组件时追加 CLI/MCP 定向回归。 [HTTP 路径回落](../../../src/cgimg/http_accounts.py#L34) · [CLI 入口](../../../src/cgimg/cli.py#L111) · [MCP 工具](../../../src/cgimg/server.py) · [CLI 测试](../../../tests/test_cli.py) · [MCP 测试](../../../tests/test_server.py)

## 实施时的定向命令

以下命令对应已存在的基线测试，按本次变更选组或以 `-k` 缩小范围。新增用例优先放入对应测试文件，使用事件屏障与合成替身验证竞争和断连，避免用固定等待掩盖时序问题。先确认测试用例被选中，再按同一夹具比较旧版和候选版。此次只完成开发文档，运行结果待实施时记录。

```sh
uv run --frozen --no-sync pytest -q tests/test_http_api.py tests/test_http_image_v2.py tests/test_http_api_migration.py
uv run --frozen --no-sync pytest -q tests/test_http_edits.py tests/test_http_edit_deadline.py tests/test_http_image_sse.py
uv run --frozen --no-sync pytest -q tests/test_http_result_errors.py tests/test_http_admission_stop.py tests/test_http_image_output.py
uv run --frozen --no-sync pytest -q tests/test_http_managed.py tests/test_http_admission_diagnostics.py
uv run --frozen --no-sync pytest -q tests/test_http_request_logging.py tests/test_http_error_case.py tests/test_http_error_report.py
uv run --frozen --no-sync pytest -q tests/test_cli.py tests/test_server.py
```

第一批交付维护控制及只读回归。第二批用同一套 HTTP 夹具比对两种存储的接口结果和事件，再进入正式切换演练。上线前保留文档列出的错误、断连和管理操作验收记录。 [分批上线与回退](account-pool-rollout.md)
