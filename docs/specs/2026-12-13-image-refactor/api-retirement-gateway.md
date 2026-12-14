# 网关开发 · 内部 HTTP 版本统计与离线契约

[五阶段总册](api-retirement-development.md) · [图服 HTTP](api-retirement-http.md) · [测试与计费](api-retirement-testing.md)

**2026 年 12 月 15 日，Sub2API 本地提交 `a971341d2`，尚未上线。** 本地已接入四处出站统计，公开响应测试已能脱离内部 v1 样本运行。运行代码仍支持内部双版。该提交基于 `352709d61e`，本地曾临时合入文本修复 `ea2f50833c` 验证兼容性，随后取消临时合并。文本分支未改动。[实现记录](api-retirement-implementation.md)区分两次验证的结果。

## 阶段 1 至 2 · 从实际发出请求的位置查漏

网关公开入口见 `backend/internal/server/routes/gateway.go`。客户端继续访问 `POST /v1/images/generations`。选用图服内部 v2 时，网关发出 `POST /v2/images/generations`。编辑保持 multipart，模型目录仍按原格式返回。代码中出现的公开 `/v1` 不能用来推断内部请求版本。

下表为本地提交中四处计数入口，文件均相对 Sub2API 的 `backend/internal/service/`。

| 来源 | 代码位置 | 用 HTTP 替身验证什么 |
|---|---|---|
| `forward` 生成、编辑 | `openai_plugin_transport.go:107` 的 `doOpenAIUpstream` | 经过通用地址构造后，实际路径只有一个版本段。发送异常计一次尝试和一次失败 |
| `catalog` 公开模型目录 | `openai_codex_models_service.go:2077` 的 `fetchOpenAIModelsUpstream` | 空缓存发出一次 `GET /v2/models`，第二次命中缓存时计数不变 |
| `sync` 后台模型目录 | `upstream_models.go:882` 的 `readUpstreamModelsResponse` | 预览与同步各自发起目录请求。选择器命中公开目录缓存时不多计 |
| `self_test` 管理图片自测 | `account_test_service.go:3171` 的 `testOpenAIImageAPIKey` | 合成单图只发一次。发送失败单列，管理响应不泄露私有摘要 |

### 怎样读一次快照

`backend/cmd/server/main.go:166` 启动统计。`openai_private_image_http.go` 在启动、每分钟和正常退出时输出 `openai.images.private_http`，空闲时也有快照。记录包括起始时间 `started_ms`、快照时间 `snapshot_ms`、序号 `sequence` 和累计值 `totals`。同一进程内对相邻快照求差，跨进程分别计算。重启、序号跳变或缺少窗口边界都要标记为证据缺口。

例如 `forward.v1.edit.attempt` 增加 2，`forward.v1.edit.404` 与 `forward.v1.edit.send_error` 各增加 1，说明发起了两次 HTTP 调用，一次收到 404，一次发送失败。发送失败可能发生在对端接收之后。尝试与结果也可能落在相邻窗口。对照[图服入口统计](api-retirement-http.md)时，保留未解释差异。

- 仅统计指定主机及端口的 v1 和 v2。操作分为 `models`、`generate`、`edit` 和 `other`。结果按状态码类别汇总，404 单列。统计中没有原始路径、请求头、正文或图片。
- `2xx` 仅证明收到了响应头。断流、实际张数和最终结算需要独立证据。网关计数无法覆盖直连工具、其他别名或未登记的低频调用。
- 学习时先看 `openai_private_image_http_test.go` 的 `TestPrivateImageHTTPCountsActualCalls`。开发时，四处都未接入时得到空表。只接入三处后，测试精确指出缺少 `sync.v2.models.attempt` 和 `sync.v2.models.2xx`。补齐第四处后通过。

## 阶段 3 至 5 · 用独立预期检查公开协议

`openai_images_private_v2_contract_test.go` 的 `TestPrivateImageProtocolPythonContract` 使用固定合成 PNG、时间戳和事件边界构造公开预期。预期来自图服 `cb4829b` 的公开格式，独立于本次图服输入与网关序列化函数。进入测试前会校验样本数量、唯一性、版本、操作、场景和请求张数。

| 输入方式 | 覆盖范围 |
|---|---|
| 未设置 `CGIMG_HTTP_FIXTURES` | 读取 `testdata/private_image_v2.json` 的 16 条冻结输入，仅验证网关 |
| [图服导出器](../../../tests/export_image_http_fixtures.py)加 `--v2-only` | 在进程内关闭内部 v1，导出 16 条 v2 输入。生成和编辑各 3 组 JSON、5 组 SSE |
| 图服导出器使用默认参数 | 导出双版共 32 条。旧版 SSE 只对照公开正文，不经过旧版网关转发 |

**请求 4 张，返回 2 张。** 分别注入 `capacity` 和 `result_timeout`，检查公开 JSON 正文相同且 `ImageCount=2`。摘要数量冲突时保留已校验图片并报告异常。丢失响应、意外 404 或矛盾的 429 摘要都不能触发跨版本重放。

**流式响应。** 单图 SSE 经 `ForwardImages` 验证。完整流只有一次 `[DONE]`，截断流保留完整事件，不补结束标记。多图流式请求在此版本走批量 JSON，因此多图 SSE 样本直接测 `handlePrivateImageV2SSE`，不计作转发或计费验证。

**合成计量。** 每组 v2 的 16 条样本中，10 条经过转发并执行 `openai_images_private_v2_billing_test.go` 的 `checkPrivateImageBilling`。按测试单价 0.01，交付 2 张的金额为 0.02。第二次提交相同用量任务时，由替身返回重复结果，断言结算命令一致、缓存扣减仍只有一次。这里只重复用量任务，图片请求没有重发。真实数据库事务与最终账单仍待核对。

**剩余证据。** 本地契约已解除对内部 v1 输入的依赖。主备版本能否独立使用 v2、调用方是否全部覆盖、实际交付与最终结算是否一致仍待验证。保留内部 v1 分支及公开 v1 兼容测试。

## 定向验证

从图服根目录执行，`SUB2_BACKEND` 指向目标工作树的 `backend` 绝对路径。使用本地 Go 1.27.5 和已缓存依赖。以下示例验证仅启用 v2 的合成样本。

```sh
(
  set -eu
  : "${SUB2_BACKEND:?请指定目标 Sub2API 的 backend 绝对路径}"
  git -C "$SUB2_BACKEND" rev-parse HEAD
  fixture_file=$(mktemp)
  trap 'rm -f "$fixture_file"' EXIT
  export CGIMG_HTTP_FIXTURES="$fixture_file"
  .venv/bin/python -B -m tests.export_image_http_fixtures --v2-only > "$fixture_file"
  cd "$SUB2_BACKEND"
  export GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off
  go test -mod=readonly ./internal/service -run '^(TestPrivateImageHTTP.*|TestPrivateImageProtocol.*|TestAccountTestService_OpenAIImageAPIKey(UsesConfiguredV1BaseURL|OmitsUnsupportedResponseFormat)|TestForwardOpenAIImages_ActualOutputCountIndependentOfBillingSwitch|TestOpenAIGatewayServiceRecordUsage_ChannelImageBillingUsesImageCountAndSharedMultiplier)$' -count=1 -timeout=45s -v
  go test -mod=readonly -tags unit ./internal/handler -run '^(TestPrivateImageProtocolNoReplayAcrossVersions|TestOpenAIGatewayHandlerImages_WebImageReplayBoundary)$' -count=1 -timeout=35s -v
)
```

最终定向验证通过 14 个服务层和 2 个处理器顶层用例。复验仅 v2 的跨仓契约时，还要核对 `external=true, fixtures=16` 及 10 个 `billing` 子用例。零匹配、跳过或仅使用冻结输入均不能作为当次跨仓验证通过的证据。

整包验证中有 20 项失败在基线上复现，另遇超时。整包未通过，以上定向结果只覆盖所列行为。
