# 图片请求结果日志

负责角色为可观测性。当前有 worker 分段计时、派发和补派计数，以及编辑上传诊断。对多图请求，完整成功、部分成功和零图还需要从多个事件关联。首期统计鉴权成功到 JSON 或 SSE 响应准备完成的应用耗时。鉴权失败、依赖运行前被 FastAPI 拒绝的畸形 JSON、响应前断开及 SSE 发送结果在这一统计范围之外。 [现有诊断](../../../src/cgimg/http_diagnostics.py) · [HTTP 路由](../../../src/cgimg/http_api.py)

## 事件契约

| 字段 | 来源与取值 |
| --- | --- |
| `event` | 固定为 `image_request_result` |
| `route` | 图片路由的 `generate` 或 `edit` |
| `requested_images` | 进入共用生成函数的已校验模型的 `n`。请求提前结束时为 `null` |
| `response_images` | 响应中的实际图片张数。受控错误为 0 |
| `outcome` | `complete`、`partial` 或 `failed`。部分成图仍返回 200 |
| `http_status`、`error_code` | 最终 HTTP 状态及服务自己定义的公开错误码。成功时错误码为 `null` |
| `transport` | 准备返回的 `json` 或 `sse`。SSE 请求在开流前失败时记录 `json` |
| `duration_ms` | 使用与请求截止时间同源的单调时钟 |
| `sub2api_request_id` | 复用 UUID 校验，缺失或无效时省略 |

## 实现

1. 成功鉴权的图像路由将开始时间写入现有 `request.state`，并从同一时间计算 deadline。生成函数入口记录已校验的 `n`。编辑复用生成函数，两条路径共用成功记录点。
2. JSON 完成序列化、SSE 完成整批结果检查且响应对象构造成功后，调用同一个结果记录函数。张数取实际传入响应的图片列表。现有 `http_error` 在构造受控错误后调用同一函数，该函数只为有鉴权启动标记的图片请求记录。每条分支由构造好的响应决定终态。
3. 复用 `http_diagnostics` 的结构化日志。只读显式字段和服务定义的错误码，日志采集范围限于表中字段。worker 错误细节从现有诊断关联。仪表盘同时聚合 `http_status` 和 `error_code`，便于区分上传的 504 和轮询的 502，按路由和结果聚合耗时。请求 ID 仅作查询键。

## 验收

- JSON 和 SSE 都覆盖请求 2 张取得 2 张，以及请求 2 张取得 1 张。两种响应格式的状态和数据按现有契约返回，每笔恰好一条结果事件。
- 覆盖已鉴权的字段错误、multipart 拒绝、上传槽繁忙、零图和 SSE 成品校验失败。验证模型未成立时的 `n=null`、有效模型的 `n`，以及错误响应的 `transport=json`。
- 覆盖同名超时码的 504 和 502。上传的 504 由 [超时方案](upload-deadline.md) 的实际入口触发。
- 检查 401、鉴权前的 JSON 解析失败和非图像路由的事件计数为零。用夹具核对不同请求 ID 的并发请求互不串值，并严格断言事件字段白名单。

```sh
.venv/bin/pytest -q -p no:cacheprovider tests/test_http_request_logging.py tests/test_http_api.py tests/test_http_edits.py tests/test_http_edit_deadline.py tests/test_http_request_deadline.py tests/test_http_image_sse.py tests/test_http_admission_diagnostics.py
```
