# 批次判定与公开错误

[开发总览](README.md) · 步骤 4 · 调度与 API 开发 · 在[运行时修复](runtime.md)后合并

本步的可观测目标是相同输入和任务完成顺序产生相同的 v1 响应与计数。交换完成顺序后，已交付的图片集合、张数、停止原因和错误优先级仍应一致。图片顺序沿用 `as_completed` 交给收集循环的顺序。只整理判断与映射，保留 `Dispatcher.generate(payload)` 的列表返回值和异常契约。

## 4A 先用离线样本固定行为

用[现有可控 Future](../../../tests/test_http_dispatch_failures.py#L26)指定正序和逆序。预期值手写，不能调用待测映射计算预期。分别核对调度返回值或异常、请求日志和 HTTP 响应。将预留阶段、单轮汇总和结果编码分开断言。

| 样本 | 执行结束时预期 |
|---|---|
| 两个任务成功，反转完成顺序 | 图片顺序随收集次序变化。只有一条请求结果，张数 2，正常结束无停止原因 |
| 第 1 轮有图，第 2 轮一个失败 | 返回之前的图和本轮成功项，200。当前轮所有已提交任务结束后停止，不再开始下一轮 |
| 第 2 个提交失败，第 1 个已启动 | 收完首个任务，若成功则交付 1 张，原因 `submit_failed`。已排入队列却未获准的任务执行次数为 0 |
| 没有图片，超分失败同时出现普通执行错误 | `mixed_worker_errors`，502 和 `image_generation_failed`。仅有超分失败时为 503 和 `upscale_failed` |
| 两次相同的已知结果错误，随后改为两种不同错误 | 相同原因去重后按单项映射。两种不同已知原因记 `mixed_worker_errors`，两种不同未知原因记 `worker_failed`，两种组合零图均走通用 502 |
| 零图时超分失败与截止同时发生 | 诊断原因 `mixed_worker_errors`，HTTP 仍为 503 `upscale_failed`。加上一张成功图后返回 200，保留内部混合原因 |
| 整单截止或等待结果超时，各自零图 | 均为 `image_request_timeout`，前者 504，后者 502。已有图时均保留图片并区分停止原因 |
| 预留失败，无图或前一轮已有图 | 普通容量不足为 429 和 `Retry-After: 10`，已有图则 200。一次停止只保留一份容量快照 |
| 本轮只有提交前拒绝，没有执行失败 | 不进入本轮失败优先级。保留现有后续分支、上限和结束行为 |

对[已有部分成功测试](../../../tests/test_http_admission_stop.py#L26)补上零图、历史成功和混合原因的排列。用同一组静态样本验生成、编辑、JSON 与 SSE。SSE 先检查整批合法，发送头之前失败仍返回 JSON。使用完整的小尺寸图片夹具，避免把无效编码当成功事件。

## 4B 从一处提取判断

1. 保留 [Dispatcher.generate](../../../src/cgimg/http_dispatch.py#L424) 对入场、计时、计数、提交、收集和最终日志的所有权。[预留异常分支](../../../src/cgimg/http_dispatch.py#L455)与[后续分支](../../../src/cgimg/http_dispatch.py#L526)留在原处。尤其不要把预留阶段的优先级并入执行阶段。
2. 只提取[本轮失败判断](../../../src/cgimg/http_dispatch.py#L505)。输入为累计是否已有图片、其他失败集合、原始结果原因集合、是否超分失败、是否超过整单时限、累计是否出现过 `auth_invalid`。无需传入图片、请求对象、Future 或调度器。
3. 没有执行失败时继续原循环。有失败时返回内部停止原因和动作，动作可以是交付已有图或抛出既有错误类别。使用小函数和现有类型，在调用处保留收集到的超分、截止对象和提交异常链。结果错误仍按原因重新构造，保持现有行为。无需复制图片数据。只在确实降低耦合时抽独立模块。
4. 停止原因与错误选择分别计算。已知结果原因原样进入集合，未知原因在诊断里归为 `worker_failed`。加上提交、执行、超分、截止等本轮原因。去重后多于一项记 `mixed_worker_errors`。不修改调用方集合，不能用任意一项代表混合结果。

**发生执行失败时，从上到下命中第一项即结束。** 对照 [现有混合错误断言](../../../tests/test_http_dispatch_failures.py#L73)。

| 条件 | 调用处动作 |
|---|---|
| 本轮或更早已有图片 | 交付全部已确认图片 |
| 存在提交失败、普通执行失败或空任务返回 | 通用执行错误，保留原提交异常为原因 |
| 有超分错误 | 原超分异常 |
| 累计出现 `auth_invalid` | 沿用 `AuthenticationUnavailable` |
| 有截止错误 | 原截止异常 |
| 只有一种原始结果错误 | 传递该 `ImageResultError`，走 4C 映射 |
| 其余组合 | 通用执行错误 |

[执行包装](../../../src/cgimg/http_dispatch.py#L383)仍负责归还正常完成任务的槽位。步骤 1 若留下未确认退出的进程，按其所有权约定跟踪。本步不新增释放路径。请求计数必须在 `finally` 归还，禁止因部分成功跳过已启动任务的收尾。

## 4C 统一结果错误，单独交付

[公开码](../../../src/cgimg/http_image_trace.py#L9)和[响应文案](../../../src/cgimg/http_api.py#L35)当前分处两地。用一张只依赖普通 Python 值的表保存原因、码、HTTP 状态、原文案和参数。由表派生已有 `RESULT_ERROR_CODES` 视图，保持[诊断](../../../src/cgimg/http_diagnostics.py#L279)、[事件](../../../src/cgimg/http_event_log.py#L68)和[证据](../../../src/cgimg/http_image_evidence.py#L11)的依赖方向，避免它们导入 FastAPI 应用。移除重复表。

| 内部原因 | 状态 | 公开码 | param |
|---|---|---|---|
| `content_policy_violation` | 400 | `content_policy_violation` | null |
| `local_file_required` | 422 | `image_local_file_required` | `prompt` |
| `text_only_response` | 502 | `image_text_only` | null |
| `image_result_missing` | 502 | `image_result_missing` | null |
| `image_upstream_turn_error` | 502 | `image_upstream_turn_error` | null |
| `result_poll_timeout` | 502 | `image_request_timeout` | null |
| `upstream_quota_exhausted` | 502 | `image_upstream_quota_exhausted` | null |

[HTTP 错误封装](../../../src/cgimg/http_api.py#L198)继续按状态生成 `type`，v1 只有 `error.type/code/message/param`。保留原文与响应头。请求校验、上传、容量、整单截止和超分错误走原分支。

**单列防御性变更。** 正常诊断已过滤未知原因，但直接构造未知 `ImageResultError` 时，[现有 HTTP 处理](../../../src/cgimg/http_api.py#L269)按键索引可能抛出 `KeyError`。先用替身固定反例，再将未知项回落为原通用 502、`image_generation_failed` 和原安全文案。不要把它混入 4B 的等价重构。任意异常细节都不进入公开响应。

## 验证与回退

下列命令按改动选取。第一条覆盖 4A、4B，第二条覆盖 4C。新增用例放在相关模块中，若另建测试文件需明确加入对应命令。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_admission_stop.py tests/test_http_dispatch_failures.py tests/test_http_request_deadline.py tests/test_http_dispatch.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_image_trace.py tests/test_http_request_logging.py tests/test_http_error_archive.py tests/test_http_api.py tests/test_http_image_sse.py tests/test_http_edits.py
```

若行为对照出现偏差，单独撤回对应判断或映射改动，保留通过的基线样本和步骤 1、2 的修复。只有[接口试用](api-migration.md)确认需要结构化结果时，才让同一次执行同时交出图片与停止原因。任何版本都不能从日志回推结果。
