# 内部 v1 退役 · 实现与学习记录

[五阶段总册](api-retirement-development.md) · [图服 HTTP](api-retirement-http.md) · [网关与调用方](api-retirement-gateway.md) · [测试与计费](api-retirement-testing.md)

**2026 年 12 月 15 日，上海时间。已完成本地协议改造和离线演练。sys1 保留双版，未切流、未删除内部 v1。** 本地提交为图服 `7a32c20`、Sub2API `a971341d2`。公开客户端仍使用网关的 `/v1`。未修改 NewAPI、存储写入路径或线上配置，未构建镜像或推送源码。

## 先读这段测试

从[关闭与恢复演练](../../../tests/test_http_api_retirement.py#L68)开始。给本地应用注入合成返回值，每轮重新创建应用。用实际中间件产出的启动和退出日志调用[窗口工具](../../../scripts/check-image-protocol.py#L46)。每轮各发一次 v2 生成和编辑，两个请求都返回一张合成图。先预测下表最后两列，再读断言。

| 本轮应用 | 额外的一笔 v1 生成 | 调度次数 | 统计报告 |
|---|---|---:|---|
| 双版 | 200 | 3 | `v1_observed` |
| 仅 v2 | 无 | 2 | `window_checked` |
| 仅 v2 | 404 | 2 | `v1_observed` |
| 恢复双版 | 200 | 3 | `v1_observed` |

第三轮最关键。旧请求到达图服就应被统计。它没有匹配到处理函数，所以没有调度，也没有图片结果事件。只按图片结果事件数判断，第二、三轮就会看起来完全一样。再看[三条入口矩阵](../../../tests/test_http_api_retirement.py#L36)，它还验证旧模型查询和编辑的首响应、重定向、上传读取与业务事件。演练不涉及网络、常驻服务、生产排空或真实计费。

## 五阶段进度

| 阶段 | 本地证据 | 仍缺什么 |
|---|---|---|
| 1 入口统计 | [图服中间件](../../../src/cgimg/http_protocol_stats.py#L34)覆盖两版各三条路径及其他 v1 路径。[网关](api-retirement-gateway.md)覆盖转发、目录、同步和管理自测四处 HTTP 调用 | 同一实际窗口的双端连续快照、直连来源、失败归因和低频任务覆盖 |
| 2 消除旧依赖 | 已核对在用图片网关与备用版本。当前代码支持 v2，旧备用版本仍需要 v1 | 备用版本的 v2 能力、实际回退验证、调用方清单。未纳入版本控制的旧检查工具仍引用 v1，本次未改动 |
| 3 交付与计费 | [双版与仅 v2 导出](../../../tests/export_image_http_fixtures.py#L24)中的 16 条 v2 响应逐条一致。网关按独立公开预期检查，10 个计费子用例通过 | 真实客户端实收、数据库事务去重、两层用量和最终净扣费 |
| 4 可逆停用 | [工厂与开关](../../../src/cgimg/http_api.py#L421)支持仅 v1、双版、仅 v2。两版都关时拒绝初始化。上表演练已通过 | 主备兼容和业务验收尚未通过，未执行线上停用或恢复 |
| 5 删除旧版 | 网关在缺少内部 v1 样本时仍能校验公开契约 | 尚不具备删除条件。保留内部 v1 路由、网关旧版分支、恢复开关及双版用例 |

只读核对时图服为 `b54ad96`，图片网关为 `352709d61e`，其可回退版本为 `87a125fd23`。若直接删除 v1，备用网关将失去模型、生成和编辑入口。即使采用[短验收方案](api-migration.md#sys1-内部-v1-退役计划)，也必须先解决这些兼容性与证据缺口。等待固定时长无法证明不存在旧调用。

## 交叉复核中修正了什么

1. **挂载前缀会隐藏旧请求。** 直接比对完整路径会漏掉挂载在子目录下的请求。[反例](../../../tests/test_http_protocol_stats.py#L11)让同一批路径分别从根目录和子目录进入。改为按应用相对路径分类。计数器只用固定标签，不记录图片、请求头或原始路径。
2. **只数 v2 请求会误报成功。** 全部 404 或全部断连都可能有请求数。更隐蔽的情况是期初已有一笔在途，期间又进来一笔，最后只有一个成功。无法确认成功的是哪笔。[检查器](../../../scripts/check-image-protocol.py#L46)改为按路由扣除期初在途的影响。[反例](../../../tests/test_http_protocol_window.py#L60)同时验证不同路由不能相互抵消。仅模型查询成功也能通过协议检查，所以还要单独验证图片和账单。
3. **日志组件可能在运行中替换。** 网关每次报告时读取当前日志实例。测试中途更换记录器，确认四次快照连续。仅在启动时保存记录器会让后续快照落入旧实例。
4. **计费任务重试与图片重发要分开测。** [计费分册](api-retirement-testing.md#读懂统计和计费结果)解释了每次只发一笔图片请求，再重复提交用量。仓储替身第二次返回未应用，断言指纹相同、余额缓存只扣减一次。多图 SSE 仅验证解析器，实际多图转发走 JSON。

## 验证命令和结果

各轮范围有重叠，不能相加。下文记录执行参数，省略部分输出重定向。复现实验可用[网关定向验证](api-retirement-gateway.md#定向验证)里的临时文件，避免覆盖原始记录。未跑任何仓库的全量套件。下列命令为本轮记录，整包失败复现保留在最后一节。

### 图服

在图服根目录执行。开关测试先出现 6 项失败，实现后 6 项通过，补入上表演练后 7 项通过。两组统计测试初次修正后分别通过 11 和 21 项。交叉复核追加的筛选用例改前有 9 项失败、2 项通过，修正后两份文件共 41 项通过。其余两次回归依次通过 284、87 项。Starlette TestClient 有既有的 httpx 弃用提醒。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_api_retirement.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_protocol_stats.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_protocol_window.py -x
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_protocol_stats.py tests/test_http_protocol_window.py -k 'mounted or attempt_without_success or completion_may_belong or old_route_entries'
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_protocol_stats.py tests/test_http_protocol_window.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_image_sse.py tests/test_http_edit_deadline.py tests/test_http_image_v2.py tests/test_http_api.py tests/test_http_edits.py tests/test_http_request_logging.py tests/test_http_api_migration.py tests/test_http_result_errors.py tests/test_http_release_admission.py tests/test_http_sqlite_release_control.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_api_retirement.py tests/test_http_image_v2.py tests/test_http_image_sse.py tests/test_http_edit_deadline.py tests/test_http_release_admission.py
CGIMG_IMAGE=local:smoke CGIMG_ENABLE_IMAGE_API_V1=0 CGIMG_ENABLE_IMAGE_API_V2=1 docker compose -f deploy/compose.yml config --format json
```

Compose 仅解析模板，开关分别得到字符串 `0` 和 `1`，没有启动容器。[窗口工具的合成示例](api-retirement-http.md#怎样读离线窗口报告)退出码为 0，报告新增 v2 成功下界为 2。

### 跨仓契约与网关定向检查

本轮使用已缓存的 Go 1.27.5。下文用 `d` 表示当次本地结果目录，用 `SUB2_BACKEND` 表示图片分支的 `backend` 目录。路径随机器变化。两组导出和对应的 Go 契约检查在临时合并状态下完成。两组均标为 `external=true`，各含 10 个通过的计费子用例。未提供外部输入时，网关会明确标为 `external=false`，只校验冻结输入。

```sh
d="$PWD/.deploy/retire-v1-20261215"
.venv/bin/python -B -m tests.export_image_http_fixtures --v2-only > "$d/v2only.json"
.venv/bin/python -B -m tests.export_image_http_fixtures > "$d/both.json"
python3 -B - "$d" <<'PY'
from pathlib import Path
import sys,json
d=Path(sys.argv[1])
dual=json.loads((d/'both.json').read_text())
single=json.loads((d/'v2only.json').read_text())
assert len(single)==16 and len(dual)==32 and single==[row for row in dual if row["version"]==2]
print('v2-only 16/16 matches v2 on dual')
PY
cd "${SUB2_BACKEND:?}"
export PATH="$HOME/go/pkg/mod/golang.org/toolchain@v0.0.1-go1.27.5.darwin-arm64/bin:$PATH" GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off GIT_NO_LAZY_FETCH=1
for dataset in v2only both; do
  CGIMG_HTTP_FIXTURES="$d/$dataset.json" go test -mod=readonly ./internal/service -run '^TestPrivateImageProtocolPythonContract$' -count=1 -timeout=30s -v
done
```

取消临时合并后，在 `a971341d2` 上使用仅 v2 的 16 条外部样本。前两组分别通过 14 和 2 个顶层用例，无跳过。网关统计的单独回归通过 3 项。两个统计文件的 `gofmt -l` 输出为空。

```sh
export CGIMG_HTTP_FIXTURES="$d/v2only.json"
go test -mod=readonly ./internal/service -run '^(TestPrivateImageHTTP.*|TestPrivateImageProtocol.*|TestAccountTestService_OpenAIImageAPIKey(UsesConfiguredV1BaseURL|OmitsUnsupportedResponseFormat)|TestForwardOpenAIImages_ActualOutputCountIndependentOfBillingSwitch|TestOpenAIGatewayServiceRecordUsage_ChannelImageBillingUsesImageCountAndSharedMultiplier)$' -count=1 -timeout=45s -v
go test -mod=readonly -tags unit ./internal/handler -run '^(TestPrivateImageProtocolNoReplayAcrossVersions|TestOpenAIGatewayHandlerImages_WebImageReplayBoundary)$' -count=1 -timeout=35s -v
go test -mod=readonly ./internal/service -run '^TestPrivateImageHTTP' -count=1 -timeout=30s -v
gofmt -l internal/service/openai_private_image_http.go internal/service/openai_private_image_http_test.go
```

### 为什么整包仍未通过

曾在图片分支临时合入文本修复 `ea2f50833c`，未产生合并提交。三个受影响的 Go 包中，`cmd/server` 通过，`internal/service` 有 14 个顶层失败并在 240 秒时超时，`internal/handler` 有 6 个顶层失败。以下是当时的检查命令和复测范围。第一个命令的测试输出保存在本机 unit.log。按用例名筛选复测，分别在未改动的文本基线和临时合并结果中执行。

```sh
export CGIMG_HTTP_FIXTURES="$d/both.json"
go test -mod=readonly -tags unit ./cmd/server ./internal/service ./internal/handler -count=1 -timeout=240s > "$d/unit.log" 2>&1
cases=$(awk '/^--- FAIL: /{print $3} /TestOpenAIWSConnPool_AcquireAtCapacityWakesWhenCapacityFreedByEviction \(0s\)/{print $1}' "$d/unit.log" | sort -u | paste -sd '|' -)
# label 为 baseline 或 integration，对应上文的两份源码
go test -mod=readonly -tags unit ./internal/service ./internal/handler -run "^($cases)$" -count=1 -timeout=60s -v > "$d/$label.log" 2>&1 || true
awk '/^--- FAIL: /{print $3}' "$d/$label.log" | sort > "$d/$label.failed"
diff -u "$d/baseline.failed" "$d/integration.failed"
```

两次用同一规则提取失败顶层用例名并排序，20 个名称完全一致。`TestOpenAIWSConnPool_AcquireAtCapacityWakesWhenCapacityFreedByEviction` 在整包超时时正在运行，在两次定向复测中均用 0.05 秒通过。这个对照说明基线也存在这 20 个失败，无法确定整包超时原因或未执行部分的结果。复测保留失败输出以对比清单，命令中的 `|| true` 仅用于继续收集日志，不能用其退出码判定测试通过。没有修改无关代码或放宽断言。已取消临时合并，文本分支未改动。图服和网关提交均用 `git diff --cached --check` 或 `git diff HEAD^ HEAD --check` 检查空白。
