# 图服 HTTP 开发 · 内部 v1 退役

[五阶段总册](api-retirement-development.md) · [网关与调用方](api-retirement-gateway.md) · [测试与计费](api-retirement-testing.md)

**本地代码已实现入口统计、离线窗口检查和独立的 v1 开关。** 本次未部署，未删除内部 v1。阶段 1 的统计和阶段 4 的开关可以在进程内分别验证。阶段 2、3 的调用方核对和业务对账仍然独立，公开客户端继续使用网关的 `/v1`。

## 从三个请求看统计盲区

先读[进程内测试](../../../tests/test_http_api_retirement.py#L17)。这个测试把调度函数替换为一旦调用就报错的替身，再依次请求三个接口和一次健康检查。先预测下表三列计数，再对照断言。

| 独立请求 | 首个响应 | 入口增量 | 图片结果事件增量 | 整批调度增量 |
|---|---|---|---|---|
| 已鉴权 `GET /v1/models` | 200 | `v1.models` +1 | 0 | 0 |
| 未鉴权 `POST /v2/images/generations`，正文合法 | 401 | `v2.generate` +1 | 0 | 0 |
| 已鉴权 `POST /v2/images/generations`，JSON 不完整 | 400 | `v2.generate` +1 | 0 | 0 |
| `GET /healthz` | 200 | 0 | 0 | 0 |

[图片上下文](../../../src/cgimg/http_api.py#L233)在鉴权通过且匹配图片路由后建立。[结果日志](../../../src/cgimg/http_api.py#L254)只在有上下文时记录响应构造。模型查询独立处理，401 和解析阶段的坏 JSON 也没有图片结果事件。这解释了为何统计必须放在路由匹配之前。上述用例共进入 3 次、结束 3 次、在途净增 0。

## 阶段 1 · 在路由匹配前独立计数

1. [应用工厂](../../../src/cgimg/http_api.py#L194)为每个应用创建一个 `ProtocolStats`，在应用生命周期内定期报告。[注册中间件](../../../src/cgimg/http_api.py#L222)后，测试可从 `app.state.protocol_stats.snapshot()` 读取当前累计值。
2. [路径表](../../../src/cgimg/http_protocol_stats.py#L13)定义两版模型、生成和编辑六条路径。[中间件](../../../src/cgimg/http_protocol_stats.py#L34)按应用相对路径分类，忽略一个末尾斜杠。即使版本未启用或方法不匹配，仍可看到对应入口。重定向与跟随请求各算一次。未知旧路径归入 `v1.other`，其余无关路径不计。聚合只使用固定标签，避免写入 URL、请求标识、正文或图片。
3. [消息透传](../../../src/cgimg/http_protocol_stats.py#L51)只观察应用已经收发的消息，不额外读取上传或拼装 SSE。入口立即增加 `entered`，每次退出在 `finally` 里只归类一次。响应体最后一块成功发送且应用正常返回时，按状态类别记录，404 单列。传输途中观察到断连或发送引发 `OSError` 时记 `disconnect`。其他异常记 `error` 并向外传播，取消或未发完的响应可记为 `incomplete`。
4. [累计快照](../../../src/cgimg/http_protocol_stats.py#L84)中，`finished` 是所有结束类别的总和，包含失败和断连。`in_flight = entered - finished`。对照相邻两条快照可验算“期初在途 + 新进入 = 新结束 + 期末在途”。

**同为断连，发生位置决定业务结果。** [编辑上传断开](../../../tests/test_http_edit_deadline.py#L17)发生在调度之前，零调度、零结果事件，临时文件关闭，上传槽可以复用。[流式发送断开](../../../tests/test_http_image_sse.py#L136)发生在响应构造之后。v2 示例请求 4 张，图服构造 2 张，接收端看到第 1 或第 2 个事件后断开。测试核对只调度一次、只有一条结果事件、没有 `[DONE]`。两种情况下都只记一次入口断连。应用发完最后一块后再读到断连通知，则保留原状态类别。

### 怎样读离线窗口报告

[报告器](../../../src/cgimg/http_protocol_stats.py#L96)通过 `uvicorn.error` 的 INFO 级别输出 `image_protocol_stats`。开始和正常退出时各一条，期间约每 60 秒一条，空闲时也有记录。序号在写出前递增，写出失败不会中断请求，后续记录可能出现跳号。直接调用 `snapshot()` 得到的 `phase=snapshot` 用于测试，不参与定时序列。

[离线检查工具](../../../scripts/check-image-protocol.py#L46)从标准输入读取单个应用按时间排列的快照。可在本地用下列合成数据练习，两个快照都由[窗口测试的辅助函数](../../../tests/test_http_protocol_window.py#L12)生成。

```sh
.venv/bin/python -B -c 'import json; from tests.test_http_protocol_window import snapshot; print(json.dumps(snapshot(5, 4))); print(json.dumps(snapshot(6, 6)))' | .venv/bin/python -B scripts/check-image-protocol.py
```

两次累计值分别为 4 和 6。工具以首条快照末尾为起点，最后一条快照末尾为终点，得出窗口内新增 2 次 `v2.generate`。把第二个序号改为 7 会触发断档，改为 `snapshot(6, 4)` 则没有新增样本。

| 退出码和状态 | 怎样解释 |
|---|---|
| 0 · `window_checked` | 窗口通过统计检查，期初没有 v1 在途，也未出现新 v1 调用。至少一条 v2 请求在窗口内进入且以 2xx 结束。 |
| 1 · `v1_observed` | 期初有 v1 在途或窗口内有 v1 增量，包括旧路径 404。工具不会自动扣除探活或测试。 |
| 1 · `insufficient_samples` | 不足两条快照，或无法确认至少一条本窗口新进入的 v2 请求以 2xx 结束。 |
| 2 · `invalid_window` | 记录格式、序号、开始时间、窗口衔接或计数有误。单段超过 90 秒也拒绝，给 60 秒心跳预留了 30 秒误差。 |

[为什么要看下界](../../../tests/test_http_protocol_window.py#L60)？如果窗口开始时已有一笔生成在途，期间又有一笔新生成，最终只增加一个 2xx，成功的可能恰好是上一笔。工具按每条 v2 路径分别算 `max(0, 2xx 增量 - 期初在途)`，相加得到 `v2_new_2xx_min`。旧生成请求无法解释新增的模型查询成功。

**证据边界**　一次模型查询成功也能让这个数大于零。报告只覆盖首末快照之间，不证明更早或更晚的记录完整，也无法判断调用方身份、三种操作是否都被使用、客户端实收张数或最终计费。即使退出码是 0，也要单独检查失败、断流和在途数，再按[测试与计费分册](api-retirement-testing.md)核对。

## 阶段 4 可逆停用

[应用工厂](../../../src/cgimg/http_api.py#L152)的两个参数分别是 `enable_v1=True`、`enable_v2=False`。[配置解析](../../../src/cgimg/http_api.py#L421)中，`CGIMG_ENABLE_IMAGE_API_V1` 缺省为 `1`，显式值只接受 `0` 或 `1`。原有 `CGIMG_ENABLE_IMAGE_API_V2` 只有在值为 `1` 时开启。开关在创建应用时生效。

| v1 | v2 | 三种操作注册范围 |
|---|---|---|
| 1 | 0 | 缺省行为，只注册 v1 |
| 1 | 1 | 双版 |
| 0 | 1 | 只注册 v2，旧路径计数仍在 |
| 0 | 0 | 初始化调度器前拒绝创建应用 |

[模型与图片注册](../../../src/cgimg/http_api.py#L405)共享启用版本集合，仍使用各自的处理函数。[路由矩阵](../../../tests/test_http_api_retirement.py#L36)关闭自动跟随重定向，检查停用的三条路径首响应均为 404，没有上传读取、调度或图片结果事件。只有启用的 v2 图片响应包含私有摘要。[恢复用例](../../../tests/test_http_api_retirement.py#L96)先创建只开 v2 的应用，再创建双版应用，确认 v1 模型查询从 404 恢复为 200，v2 始终为 200。该测试只验证新应用处理的新请求。

[完整离线演练](../../../tests/test_http_api_retirement.py#L68)把应用实际输出的启动、退出快照交给命令行工具。仅 v2 的窗口内生成和编辑各成功一次。再加入一笔被拒绝的旧请求时，统计仍报告 `v1_observed`。恢复双版后旧请求重新成功，未触发自动补发。

## 阶段 5 单独删除

内部 v1 代码仍保留。[合成夹具导出器](../../../tests/export_image_http_fixtures.py#L73)已有 `--v2-only` 模式，可用来检查测试对旧输入的依赖。后续清理要保留旧路径 404 负例、模型目录与错误响应的独立断言，并区分[内部编辑提示](../../../src/cgimg/http_result_errors.py#L25)与网关公开的 `/v1/images/edits`。删除条件详见[总册](api-retirement-development.md#哪些证据允许停用)。

## 离线定向检查

从图服根目录执行。第一组覆盖计数、窗口检查和路由矩阵，第二组覆盖两版上传和流式发送。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_protocol_stats.py tests/test_http_protocol_window.py tests/test_http_api_retirement.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_edit_deadline.py tests/test_http_image_sse.py
```
