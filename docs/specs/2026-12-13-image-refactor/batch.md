# 批次判定与公开错误

[开发总览](README.md) · 第三阶段（步骤 4） · 基线 `3c04ed1`，已包含[运行时修复](runtime.md)

**2026-12-13 已完成本地开发与交叉复核。** 第三阶段提交 `b5705bb` 位于 `fork/codex/phase3-batch-errors`，尚未部署。保留 `Dispatcher.generate(payload)` 的列表返回值、异常契约和 v1 响应结构。交换完成顺序后，已交付的图片集合、张数、停止原因和错误优先级保持一致。图片顺序沿用 `as_completed` 交给收集循环的顺序。唯一有意改变的对外行为是 HTTP 层收到未知结果原因时返回通用 502。

| 提交 | 改动与复核结果 |
|---|---|
| 4A · `4d89ae6`、`998231d` | 先固定批次行为。架构复核后补齐第二次提交失败、仅提交前拒绝、截止与已知结果错误并存、成功响应完整键集和正常完成时省略停止字段。相同的 154 个样例在基线和重构后均通过 |
| 4B · `259a63f` | 将内联判断提取为纯函数，分开计算内部停止原因和对外异常优先级。测试复核后增加四例，核对既往拒绝的影响以及两个输入集合均保持原值 |
| 4C · `94680e2` | 移除分散的公开码、文案和状态判断。七类已知结果共用一张表。两条路由、两种请求方式及旧码表共 29 项与基线一致 |
| 4C · `ff7a02d`、`bf25dcb` | 单独修复未知原因。安全复核覆盖正文、日志与响应头。逐项检查响应头的名称和值，防止格式化输出遮蔽泄漏。8 个反例修复前失败、修复后通过 |

相对第二阶段，4 个源码文件净增 64 行，4 个测试文件净增 379 行。维护收益在于批次失败优先级和错误映射各有一个修改位置。未新增依赖，未调整入场、重试、超时或进程回收策略。未测吞吐量或延迟。

## 4A 先用离线样本固定行为

用[可控 Future](../../../tests/test_http_batch_outcomes.py#L28)指定正序和逆序。[19 组场景](../../../tests/test_http_batch_outcomes.py#L55)分别经过两种顺序、生成和编辑两条路由、JSON 和 SSE 两种请求方式，共 152 项。另有[第二次提交失败](../../../tests/test_http_batch_outcomes.py#L163)的两个场景，分别检查首个任务成功和失败。预期值手写，分别核对调度返回值或异常、请求日志和 HTTP 响应。将预留阶段、单轮汇总和结果编码分开断言。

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

[容量测试](../../../tests/test_http_admission_stop.py#L105)覆盖零图和已有图片，[执行器测试](../../../tests/test_http_dispatch_failures.py#L136)核对入队后提交失败的收尾。SSE 先检查整批合法，发送头之前失败仍返回 JSON。使用完整的小尺寸图片夹具，避免把无效编码当成功事件。

## 4B 从一处提取判断

1. 保留 [Dispatcher.generate](../../../src/cgimg/http_dispatch.py#L538) 对入场、计时、计数、提交、收集和最终日志的所有权。[预留异常分支](../../../src/cgimg/http_dispatch.py#L569)与[后续分支](../../../src/cgimg/http_dispatch.py#L637)留在原处。预留阶段与执行阶段分别判断优先级。
2. 只提取[本轮失败判断](../../../src/cgimg/http_dispatch.py#L66)。输入为累计是否已有图片、其他失败集合、原始结果原因集合、是否超分失败、是否超过整单时限、累计是否出现过 `auth_invalid`。无需传入图片、请求对象、Future 或调度器。
3. 没有执行失败时继续原循环。有失败时返回内部停止原因和错误类别，后者为 `None` 时交付已有图。[调用处](../../../src/cgimg/http_dispatch.py#L619)保留最后收集到的同类超分或截止异常对象，以及提交异常链。结果错误仍按原因重新构造。无需复制图片数据。
4. 停止原因与错误选择分别计算。已知结果原因原样进入集合，未知原因在诊断里归为 `worker_failed`。加上提交、执行、超分、截止等本轮原因。去重后多于一项记 `mixed_worker_errors`。不修改调用方集合，不能用任意一项代表混合结果。

**发生执行失败时，从上到下命中第一项即结束。** 对照 [现有混合错误断言](../../../tests/test_http_dispatch_failures.py#L73)。

| 条件 | 调用处动作 |
|---|---|
| 本轮或更早已有图片 | 交付全部已确认图片 |
| 存在提交失败、普通执行失败或空任务返回 | 通用执行错误，保留原提交异常为原因 |
| 有超分错误 | 原超分异常 |
| 累计出现 `auth_invalid` | 沿用 `AuthenticationUnavailable` |
| 有截止错误 | 原截止异常 |
| 只有一种原始结果错误 | 用该原因构造 `ImageResultError`，走 4C 映射 |
| 其余组合 | 通用执行错误 |

[执行包装](../../../src/cgimg/http_dispatch.py#L487)仍负责归还正常完成任务的槽位。步骤 1 若留下未确认退出的进程，按其所有权约定跟踪。本步不新增释放路径。请求计数必须在 `finally` 归还，禁止因部分成功跳过已启动任务的收尾。

## 4C 统一结果错误，单独交付

基线的公开码和响应文案分处两地。现在[结果错误表](../../../src/cgimg/http_result_errors.py)统一保存原因、码、HTTP 状态、原文案和参数。[原有 RESULT_ERROR_CODES](../../../src/cgimg/http_image_trace.py#L11) 由表派生，[HTTP 层](../../../src/cgimg/http_api.py#L125)直接使用表项。[诊断](../../../src/cgimg/http_diagnostics.py#L287)、[事件](../../../src/cgimg/http_event_log.py#L68)和[证据](../../../src/cgimg/http_image_evidence.py#L11)仍无需导入 FastAPI 应用。

| 内部原因 | 状态 | 公开码 | param |
|---|---|---|---|
| `content_policy_violation` | 400 | `content_policy_violation` | null |
| `local_file_required` | 422 | `image_local_file_required` | `prompt` |
| `text_only_response` | 502 | `image_text_only` | null |
| `image_result_missing` | 502 | `image_result_missing` | null |
| `image_upstream_turn_error` | 502 | `image_upstream_turn_error` | null |
| `result_poll_timeout` | 502 | `image_request_timeout` | null |
| `upstream_quota_exhausted` | 502 | `image_upstream_quota_exhausted` | null |

[HTTP 错误封装](../../../src/cgimg/http_api.py#L188)继续按状态生成 `type`，v1 只有 `error.type/code/message/param`。保留原文与响应头。请求校验、上传、容量、整单截止和超分错误走原分支。

**单列防御性变更。** 基线中，HTTP 层直接收到未知字符串或列表形式的 `ImageResultError.reason` 时，按键索引分别触发 `KeyError` 或 `TypeError`。[修复后](../../../src/cgimg/http_api.py#L258)只接受表内字符串，其余情况返回通用 502、`image_generation_failed` 和原安全文案。[回归用例](../../../tests/test_http_result_errors.py#L91)核对响应与请求结果日志均不含异常详情。这项保护限于 HTTP 层，内部调度和诊断仍要求原因值可哈希。

## 离线验证记录

所有命令均从仓库根目录执行，使用合成图片和本地替身。各组有重叠，计数不能相加。命令按实施时点列出，后续新增用例会改变重跑时的数量。未跑全量测试、真实生图、外部网关联调或性能测试。测试环境报告一条已有的 Starlette TestClient 使用 httpx 的弃用提醒。

### 4A 批次基线

首轮 66 项通过，64 项编辑请求因测试助手的默认请求头与应用夹具不匹配而失败。统一使用同一夹具的请求头后，仅重跑编辑组，64 项通过。随后两组专项各通过 8 项。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_batch_outcomes.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_batch_outcomes.py -k edit
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_admission_stop.py tests/test_http_dispatch_failures.py -k 'last_collected or single_unknown or partial_executor_submission or failed_enqueue' --tb=short
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_admission_stop.py -k capacity_before_or_after --tb=short
```

补齐交叉复核提出的场景后，将第二阶段源码解到临时目录。核对导入路径，再用同一组测试对照，154 项全部通过。

```sh
.venv/bin/python -B - <<'PY'
import os, subprocess, sys, tempfile
with tempfile.TemporaryDirectory() as baseline:
    subprocess.run(["tar","-xf","-","-C",baseline], input=subprocess.check_output(["git","archive","3c04ed1","src"]),check=True)
    env = dict(os.environ, PYTHONPATH=baseline + "/src")
    subprocess.run([sys.executable,"-B","-c","from cgimg import http_dispatch; import sys; assert http_dispatch.__file__.startswith(sys.argv[1])",baseline],env=env,check=True)
    subprocess.run([sys.executable,"-B","-m","pytest","-q","-p","no:cacheprovider","--tb=short","tests/test_http_batch_outcomes.py"], env=env,check=True)
PY
```

### 4B 批次重构

第一组 248 项通过，含上述 154 项。随后补充的优先级及输入不变性检查 4 项通过。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_batch_outcomes.py tests/test_http_admission_stop.py tests/test_http_dispatch_failures.py tests/test_http_request_deadline.py tests/test_http_dispatch.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_admission_stop.py -k prior_rejection_only
```

### 4C 已知与未知错误

第一条在改表前有 29 项通过，4 项未知字符串样例触发预期的 `KeyError`。改表后第二条仍有 29 项通过。增加列表样例后，第三条在修复前 8 项失败，在修复后 8 项通过。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_result_errors.py --tb=line
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_result_errors.py -k 'not unknown'
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_result_errors.py -k unknown --tb=line
```

综合回归 376 项通过，排除了刚单独验证的 8 项。最后强化响应头断言后，相关文件的 37 项全部通过。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_result_errors.py tests/test_http_image_trace.py tests/test_http_request_logging.py tests/test_http_error_archive.py tests/test_http_api.py tests/test_http_image_sse.py tests/test_http_edits.py tests/test_http_batch_outcomes.py -k 'not test_unknown_result_reason_falls_back_to_safe_error'
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_result_errors.py
```

## 回退与后续接口

若行为对照出现偏差，按上方提交表定位到批次判断或错误映射。回退 4B 时同时处理直接调用新函数的四例，保留 4A 的行为样本。4C 的未知原因修复依赖单表，回退映射时须保留等效的通用 502 保护，并复查响应头和日志。两处回退都保留步骤 1、2 的修复。

只有[接口试用](api-migration.md)确认需要结构化结果时，才让同一次执行同时交出图片与停止原因。任何版本都不能从日志回推结果。
