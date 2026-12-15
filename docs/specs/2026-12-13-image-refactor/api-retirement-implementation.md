# 内部 v1 退役 · 实现与学习记录

[五阶段总册](api-retirement-development.md) · [图服 HTTP](api-retirement-http.md) · [网关与调用方](api-retirement-gateway.md) · [测试与计费](api-retirement-testing.md)

**2026 年 12 月 15 日，北京时间。sys1 图服 `2bc28f3` 与图片网关 `d4b5e793e` 已退役内部 v1。** 客户端使用 Sub2API 的公开 `/v1`。

| 阶段 | 现场和本地证据 |
|---|---|
| 1 入口统计 | 先发布双版图服 `7a32c20` 和网关 `a971341d2`。双端连续统计显示候选在停用前已有自然生成和编辑。双版图服的三次 v1 计数来自换版后的鉴权探针。 |
| 2 消除旧依赖 | 有效网关和备用网关分别为 `a971341d2` 和 `352709d61e`，两者均支持 v2。Sub2API 账号只找到一个图服基地址，为 v2。常见系统服务与定时任务入口检查未发现引用图服旧检查脚本。Mac 上的本地冒烟脚本已迁 v2。 |
| 3 交付与计费 | 网关 50% 完整窗口内，旧槽 1 笔生成和 1 笔编辑，候选槽 1 笔生成和 2 笔编辑。5 笔服务端结果和 Sub2API 用量逐笔匹配，均为一张图和一条结算去重记录。客户端实收与 NewAPI 用户侧逐笔最终净扣费尚无独立回执。 |
| 4 可逆停用 | 11:12:50 图服仅 v2 启动，三条旧入口返回 404。11:13:59 一笔自然编辑经网关公开 v1 和内部 v2 返回一张图，Sub2API 用量和去重记账匹配。下一完整统计窗口无新增旧路径命中。 |
| 5 删除旧版 | 图服 `2bc28f3` 通过同库切换上线。网关 `d4b5e793e` 发布完成，删除了内部 v1 正常处理。图服和备用网关均支持内部 v2。 |

图服首次换版时，发布脚本把 Uvicorn 完成停机后返回的 143 误判为未正常退出。核对排空、停机日志和无 OOM 后，按原修订续做冻结、备份、摘要校验和同库重签，没有替换账本。停机期间两笔网关请求返回 502，对应两次内部转发发送失败，没有匹配的用量记录。第二次停用切换后的完整窗口未再出现发送失败。

## 最终镜像与网关

图服启动后，`/healthz` 和鉴权的 `/readyz` 返回 200。私网 v2 模型查询返回 7 项。三个旧入口分别返回 404。SQLite 许可在原账本上为 `running`。双版镜像 `7a32c20` 及一致备份已保留。使用回退镜像时仍采用仅 v2 的配置。

网关发布范围为 `image`。新版 `d4b5e793e` 处理公开生成、编辑及账号测试，再按已配置的地址走内部 v2。过期的私网 v1 基地址会在出站前被拒绝。图片主用为蓝槽，绿色备用 `a971341d2` 支持内部 v2。

| 阶段 | 采纳窗口（北京时间） | 旧槽／候选样本 | 控制器结果 |
|---|---|---:|---|
| 10% | 11:28:27 至 11:34:41 | 3／1 | 常规通过 |
| 50% | 11:35:15 至 11:41:18 | 6／3 | 常规通过 |
| 100% | 11:42:52 至 11:45:16 | 0／3 | 旧槽零样本，使用用户明确授权的例外。双侧错误列表为空。 |

三档补核完整阶段后共关联 17 笔自然请求。每笔均返回 200，每笔图服结果是一张图，关联 Sub2API 一条图片用量、正数图片成本和一条结算去重记录。切换完成后的一笔自然编辑也满足相同条件。客户端实收与 NewAPI 用户侧逐笔最终净扣费缺少独立回执。

北京时间 11:46:14 完成切换。用 `scripts/production/kkai-sub2api-release status` 取得即时、延迟和清理后状态，三份均为 `complete`、`runtime_gate=passed`。路由和账号测试都指向蓝槽，图服健康，原账本许可和备用镜像可用。经控制器移除一个到期的历史网关镜像，清理了图服本次的远端临时上传文件。保留两份图服本机归档、当前及回退网关资产和 SQLite 一致备份。两份缺少发布清单来源的历史网关镜像仍保留。

阶段 5 的网关短测使用 Go 1.27.5。服务包定向通过，Handler 定向通过。跨仓测试以图服源码导出的 16 条 v2 外部夹具执行，包含 10 个通过的计费子用例。工作目录及变量约定沿用下方说明。

```sh
.venv/bin/python -B -m tests.export_image_http_fixtures >"$d/stage5-v2-fixtures.json"
cd "${SUB2_BACKEND:?}"
go test -mod=readonly ./internal/service -run '^(TestPrivateImageHTTP.*|TestPrivateImageProtocol.*|TestOpenAIGatewayServiceForwardImages_APIKey(GenerationUsesConfiguredV1BaseURL|EditUsesConfiguredV1BaseURL)|TestAccountTestService_OpenAIImageAPIKeyUsesConfiguredV1BaseURL)$' -count=1 -timeout=30s
go test -mod=readonly -tags unit ./internal/handler -run '^(TestPrivateImageProtocol.*|TestOpenAIGatewayHandlerImages_(WebImage.*|MixedRouteNativeStreamStopMarker))$' -count=1 -timeout=40s
CGIMG_HTTP_FIXTURES="$d/stage5-v2-fixtures.json" go test -mod=readonly ./internal/service -run '^TestPrivateImageProtocolPythonContract$' -count=1 -timeout=30s -v
```

图服阶段 5 的两组定向测试分别通过 320 项和 396 项。第二组当时另有一个失败，在独立归档出的改动前源码中也能重现。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_api{,_retirement,_migration}.py tests/test_http_image_v2.py tests/test_http_{protocol_stats,protocol_window,image_sse,edits,edit_deadline,result_errors,request_logging,release_admission}.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_{account_rehearsal,admission_diagnostics,admission_stop,batch_outcomes,capacity,error_archive,image_trace,image_validation,preflight_terminal,sqlite_dispatch,sqlite_readonly_api,sqlite_worker_integration,upscale}.py
# 在改动前源码归档目录中，repo_directory 指向当前图服 checkout
PYTHONPATH="$archive_directory/src:$archive_directory" "$repo_directory/.venv/bin/python" -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_error_archive.py::test_channel_links_attempts_without_mistaking_an_early_rejection_for_a_timeout
```

后续自测修正了该用例。每次模拟尝试使用独立的对象，与调度器一致，继续断言同次尝试的事件共用 ID、不同尝试的 ID 独立。原定向结果保留，错误归档与诊断两组用例复测共 19 项通过。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_error_archive.py tests/test_http_diagnostics.py
```

## 从负例读协议边界

从[退役回归](../../../tests/test_http_api_retirement.py)开始。三条旧路径返回 404，并单独计数，不进入上传解析和派发。对 v2 生成与编辑注入合成返回值，验证业务请求执行的次数。只统计图片结果事件会看不到旧路径请求。窗口工具使用入站计数，并按路径扣除期初在途成功的最大影响。

当前夹具命令为 `.venv/bin/python -B -m tests.export_image_http_fixtures`。它固定输出 16 条 v2 响应，与可逆停用阶段的 v2 夹具逐条一致。下文所列双版、开关和 `--v2-only` 命令来自历史提交。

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
