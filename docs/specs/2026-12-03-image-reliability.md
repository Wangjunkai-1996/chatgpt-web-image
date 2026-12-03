# 生图 HTTP 可靠性开发规格

面向图服开发与测试。评审基线为发布提交 `ccfa838`，动手前以当前工作树为准核对同文件中的诊断和 CLI 超分改动。交付覆盖 `POST /v1/images/generations` 与 `POST /v1/images/edits`。编辑请求完成引用图校验后沿用生成调度。每个 worker 对应一张图、一份账号租约，两条入口继续使用原有 JSON 返回形状及错误码。[HTTP 入口](../../src/cgimg/http_api.py) · [worker 协议](../../src/cgimg/http_worker.py)

## 超分意图与批量结果

`http_dispatch.py` 目前看 `payload.upscale` 决定请求级锁与批次大小，`http_generate.py` 则在静态 `WxH` 且 `upscale=null` 时允许 AI 放大。真正的推理已有跨进程文件锁。另一个缺口是调度器遇到 `SuperResolutionError` 会立刻退出当前批次，其他已启动的 worker 仍可能完成并结算。[调度](../../src/cgimg/http_dispatch.py) · [生成](../../src/cgimg/http_generate.py) · [图像处理](../../src/cgimg/http_image_output.py)

| 输入 | 请求准入与预检 | 输出处理 |
| --- | --- | --- |
| 静态，`upscale=true`，比例尺寸（含 `auto`） | 沿用请求级超分锁、每批一个 worker 和提交前模型预检。锁忙返回现有 `429 server_busy` 和 `Retry-After` | 按原图放大至两倍，执行现有输出像素上限 |
| 静态，`upscale=true`，显式 `WxH` | 同上 | 输出目标画布尺寸。仅在等比适配倍率大于 1 时调用 AI |
| 静态，`upscale` 省略或为 `null`，显式 `WxH` | 走普通请求准入与 worker 数量限制。原图尺寸到手后再决定是否需要 AI | 先应用 EXIF 方向，再按当前画布适配规则算倍率。倍率大于 1 才用现有文件锁进入超分。等尺寸或缩小直接走现有普通处理 |
| 静态，`upscale=false`，任意尺寸，或默认为 `null` 的比例尺寸 | 走普通请求准入 | 显式 `WxH` 需要适配时使用普通缩放，比例尺寸沿用原图尺寸 |
| GIF | 沿用其输入验证及批次规则。显式 `true` 返回现有参数错误 | 沿用原 GIF 验证、原始帧和字节返回路径 |

参数解释沿用 `ImageRequest` 的三态和当前尺寸规范化。可用同一组简单的内部计算提供两个信息，即是否明确要求提前准入，以及处理静态原图时是否允许 AI。只有在 `_fit_static_image` 得到实际像素后才决定是否调用推理。自动模式若确实需要 AI 且运行时不可用，按现有 `upscale_failed` 处理该张，并由对应 worker 结算。用现有文件锁保证推理互斥，用 worker 截止时间约束等锁。原图无需放大时，模型不可用也应照常出图。

在 `Dispatcher._generate` 中，收齐本批所有已提交的 futures 再决定返回。继续按完成顺序收集已验证图片，每个 worker 最多收一张，总数最多 `n`。有图且任一 worker 失败或调度无法续派时，返回 HTTP 200 与成功图片。全部失败时，有明确的 `SuperResolutionError` 则沿用 `503 upscale_failed`，其余失败沿用 `502 image_generation_failed`。这一优先级按错误类别决定，避免并发完成顺序改变 HTTP 状态。未成功派出的账号立即解除本地预留。每个已经启动的 worker 继续用其原有超时、`finally` 和租约记账路径，超时、中断和撤销按现有规则处理。收到失败或不可用结果后结束批次，已提交的图片任务只派发一次。[错误映射](../../src/cgimg/http_api.py) · [调度与回收](../../src/cgimg/http_dispatch.py)

## 托管结果查询

底层轮询会处理普通 HTTP 异常并退避。托管路径的拦截器先将首次结果查询的瞬时错误转成 `UpstreamIssue`，结束轮询并执行账号失败处置。通过本地扩展修复这条路径。原样 vendored 文件继续由更新脚本管理。[本地传输拦截](../../src/cgimg/http_upstream_transport.py) · [入口与生命周期](../../src/cgimg/http_upstream.py) · [底层轮询](../../src/cgimg/_vendor/services/openai_backend_api.py)

1. 只在托管生成 worker 的现有结果轮询调用内启用。以托管 worker 已持久化的提交标记和底层轮询收到的对话标识为依据。恢复前校验原账号的有效租约与凭据修订，目标限定为该对话的同一可信上游结果 GET。状态放在这次生成的 worker 内存中，覆盖同一生成里底层多次进入轮询的情况。辅助任务查询、维护探测、媒体下载与清理继续使用各自处理路径。
2. 允许恢复普通连接中断、读取超时，以及现有分类器判为瞬时错误的 `500/502/503/504`。普通网络异常沿用类型与现有传输分类。已有明确的额度、账号、内容拒绝或其他终止证据时直接沿用现有失败路径。有正值有效 `Retry-After` 的响应交给现有上游错误处理，本地恢复机会保持未消耗。使用一秒退避，测试时替换单调时钟与 sleep。按该 worker 执行期间最多消耗一次恢复机会，第二次查询使用同一客户端、账号、方法和目标。
3. 采用本次轮询原有的时长预算和 worker 截止时间中的较早值。父进程在启动托管生成子进程前计算单调截止点，通过内部 worker 参数传入，按剩余时长向 `communicate` 设置超时并负责回收。用本地包装函数读取原 `_poll_image_results` 已经获得的超时参数，换算本次轮询的单调截止点。退避前确认剩余预算大于一秒，睡醒后复查租约、凭据修订和截止时间。对恢复 GET，将 `_get_conversation` 原有的 60 秒读取超时截在剩余预算内。机会用尽、预算不足或租约失效时交回对应的失败路径。
4. 首次瞬时错误进入恢复时只记脱敏过程信息，推迟最终诊断、账号状态变更和失败结算。恢复成功后交回原结果解析和输出校验。恢复失败时复用现有报告路径，记录最终原因。首次瞬时错误的观测仅含请求关联标识、阶段、结构化错误类型和状态码。原始异常文本、响应正文、账号凭据和对话标识留在现有保护边界内。
5. 提交 guard 仍负责在发出生成请求前持久化提交标记，`generated` 仍只在得到足量的有效图后记一次成功扣减，`finish` 仍负责每份租约的终态。已发出生成请求但最终结果不明时保留原来的未知用量与租约保护。管理侧 pause 或撤销在退避期间生效时，下一次读取前终止，沿用已撤销租约的结算。现有 HTTP 鉴权、容量 429、上游 429 的等待策略、上游鉴权和终止事件继续走各自入口。[租约](../../src/cgimg/http_managed_lease.py) · [账号状态与额度](../../src/cgimg/http_managed_outcome.py) · [用量终态](../../src/cgimg/http_managed_usage.py)

将恢复入口放在本地 `http_upstream.py` 的轮询上下文，把资格判断和异常处理留给当前 `http_upstream_transport.py` 的同一受护请求函数。使用父进程已有的 worker 启动与回收路径传递截止时间。局部状态随该 worker 结束清除。

## 回归验收矩阵

用本地假会话核对实际请求方法和地址。使用模拟单调时钟验证超时，用事件屏障或受控 future 固定异步完成顺序。

| 用例 | 可执行断言 | 测试文件 |
| --- | --- | --- |
| 生成和编辑的显式 `true`、省略、`null`、`false`、比例尺寸和 GIF | 断言现有错误/成功响应、分派参数、是否获取请求锁。锁已占用时仅显式 `true` 按现有方式失败，自动静态与普通静态仍可进入普通准入 | `test_http_api.py`、`test_http_edits.py`、`test_http_dispatch.py` |
| 隐式 `WxH` 中，原图同尺寸、目标较小、仅一边扩大且适配倍率仍为 1、目标需等比放大、EXIF 方向变化 | 对每个用例精确断言输出宽高和 AI 调用次数。目标无需 AI 时即使模型工厂报错也能返回。两个实际 AI 调用经过同一推理锁。显式 `true` 的模型预检失败时提交次数为 0 | `test_http_upscale.py`、`test_http_image_output.py`、`test_http_generate.py` |
| 批量 `n=2` 首个放大失败，后一个成功 | 交换完成顺序均返回 HTTP 200 和同一张成功图，两个 worker 均被回收，每个任务调用一次。所有失败含超分错误时统一返回 503，只有一般错误时返回 502 | `test_http_dispatch.py`、`test_http_dispatch_failures.py` |
| 批次包含提交执行器失败、空结果、超时或运行中被撤销 | 保留成功图，未启动标识立即释放，超时/撤销 worker 的占用、结算及错误按原规则处理。实际 worker 数量等于已派发数量，随后可用账号可以接单 | `test_http_dispatch_failures.py`、`test_http_managed_usage.py` |
| 同一结果 GET 首次 502 或连接超时，随后读到有效图 | 经真实本地拦截器与轮询入口回放，断言结果读取同一账号和目标共两次，生成提交一次，`generated` 和最终成功事件各一次，账号不因该次瞬时错误进入 `quota_wait` | `test_http_image_poll.py`、`test_http_managed_usage.py` |
| 两次瞬时失败，或者第二次错误类型发生变化 | 最多增加一次 GET，随后沿用最终分类与脱敏诊断。即使底层再次进入轮询也没有新增恢复机会。最终失败事件只写一次，结果不明时保留旧租约保护 | `test_http_image_poll.py`、`test_http_managed.py`、`test_http_managed_usage.py` |
| 原轮询或 worker 预算先用尽，或退避期间 pause、租约到期、修订更新 | 分别断言没有第二次上游 GET。仍有剩余预算的成功路径将原读取 timeout 限制到截止时间内，且父进程仍能执行超时回收 | `test_http_image_poll.py`、`test_http_dispatch_failures.py`、`test_http_managed_usage.py` |
| 429、明确额度错误、401/403、明确撤销或内容拒绝、带有效正值 `Retry-After` 的 503，以及初次上传、生成提交、下载或辅助查询失败 | 各自保留原有错误码、状态更新与等待语义，额外读取次数为 0。公开入口鉴权和本地准入拒绝不启动 worker。回放断言私有值不会进入响应或新增诊断 | `test_http_api.py`、`test_http_managed.py`、`test_http_image_poll.py` |

实现后的定向验收入口如下，覆盖协议、调度、租约、扣减和错误处理。

```sh
uv run --no-sync pytest -q tests/test_http_api.py tests/test_http_edits.py tests/test_http_dispatch.py tests/test_http_dispatch_failures.py tests/test_http_generate.py tests/test_http_upscale.py tests/test_http_image_output.py tests/test_http_image_poll.py tests/test_http_image_poll_retry.py tests/test_http_managed.py tests/test_http_managed_usage.py tests/test_http_admission_diagnostics.py tests/test_http_image_trace.py tests/test_http_diagnostics.py tests/test_vendor_contract.py
git diff --check
```
