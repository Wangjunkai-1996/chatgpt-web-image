# 2026 年 12 月 13 日图服错误复盘

查看北京时间 13:09 至 23:36:16 的图服归档，按本地 `case_id` 去重。同一窗口有 222 条请求终态，完整交付 164 单、部分交付 10 单、整单失败 48 单。59 单进入错误归档，其中 1 单出现异常后仍完整交付。窗口含部署探针，归档从 13:09:22 起有数据。

## 请求归因

| 归档原因 | 失败 | 部分交付 | 完整交付 | 能定位到的阶段和原因 |
|---|---:|---:|---:|---|
| `invalid_request` | 15 | 0 | 0 | 均在派发前返回 400。10 单对应部署探针，3 单编辑请求带了接口不支持的 `style`，2 单参考图校验失败。历史归档只留 `image` 字段，无法进一步归因。 |
| `content_policy_violation` | 6 | 5 | 0 | 轮询确认属于本次提交并命中审核信号。5 单保留了同批已生成的图片。 |
| `image_upstream_turn_error` | 7 | 4 | 0 | 均为 `gpt-image-2` 四图请求，本轮连续两次出现 `end_turn=true` 和 `is_error=true`。上游未给出可定位的子码。 |
| `pool_lock_busy` | 7 | 1 | 0 | 7 单在启动子进程前累计等锁 100–110 ms 后返回 429。另 1 单在已出 1/4 张后触发旧版的 100 ms 上限。16:29:14 起已有图时使用 500 ms 上限。历史日志未标记持锁操作。 |
| `poll_unclassified_turn_error` | 6 | 0 | 0 | 均为 Flare 编辑。5 单在旧版等满约 120 秒，`8d27e0b` 已对同类明确终态加入二次确认并提前结束。余下 1 单最后回复显示完成，只有较早的分支节点报错，历史归档无该节点细节。 |
| `image_result_missing` | 5 | 0 | 0 | 均为 Flare 单图生成。上游发出 `[DONE]`，工具曾被调用。末次状态为完成，11 次匹配轮询均未发现候选图片。 |
| `upstream_timeout` | 1 | 0 | 0 | 事件流约 120 秒后硬超时。看到会话和图片引用，缺少 `[DONE]` 及可验证成品。 |
| `upstream_http_500` | 1 | 0 | 0 | 编辑参考图的签名存储 `PUT` 返回 500，发生在上传确认及生图提交之前。 |
| `auth_invalid` | 0 | 0 | 1 | 提交前收到 `401 token_revoked`，原有补派交付 4/4 张。 |

NewAPI 截图中的 `moderation_blocked` 未按截图的上游请求号匹配到这批图服异常。图服离线复现了另一条错误路径，流中明确审核拦截或轮询中的结构化审核拒绝可以落到通用失败。本次让这些明确证据走已有的 HTTP 400 `content_policy_violation`。

## 本地改动与后续复盘

- 案例报告区分编辑参数和参考图。参考图的解码、格式、MIME 等失败类别写入私有归档。定位时查看 `image_edit_upload_timing.reference_failure`。
- 派发遇到 `pool_lock_busy` 时归档首次和末次取锁失败的 UTC 时间。用这段时间对照容器日志中 `image_account_lock_timing` 的持锁起止、操作名和耗时。父进程及生成、维护子进程的已覆盖操作在等锁或持锁达到 50 ms 时记录，子进程退出后转发最近 16 条。外部进程、连续短时持锁及持锁时被强制终止仍可能缺少记录。
- 上游轮次终止报错保留白名单内的子码和类型。轮询还分别记录最后回复和前序报错节点。出现 `poll_unclassified_turn_error` 时，核对前序节点的角色、状态、子码和类型。对无结果的 Flare 单图，核对工具调用、回复、最近状态和进行中标记，并比较输入、已筛除、未完成及可进入恢复下载的图片引用数量。
- 上游流记录首末事件、首次非参考图引用的相对时间、事件数和读取上限。读取报错和硬超时后保留终态。子进程被强制终止时，父进程可将最近的流快照写入失败归档。
- 非流式响应构造失败会以 `response_failed` 归档，记录返回 502 和交付零张。
- 签名上传收到 HTTP 500 且未要求延迟时，在原传输和请求预算内仅向相同目标用相同字节重试一次。离线验证确认上传初始化、上传确认和生图提交各执行一次。第二次上传失败时停在上传阶段。

发布后的第一个可比观察窗口按路由、模型及请求张数统计终态，单列主动探针。主要比较部分交付、首次派发 429、上传阶段 500、已确认审核及无输出的计数，逐笔追踪新诊断字段。查阅 [定期复盘生图错误](../../../deploy/README.md#定期复盘生图错误) 可找到报告命令。

## 离线验证

首次复盘修复的六组命令分别通过 156、186、86、19、8、217 项。全量套件和真实上游请求均未执行，本次改动未部署。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_image_poll.py tests/test_http_managed_result_recovery.py tests/test_http_poll_trace.py tests/test_http_turn_failure.py tests/test_http_result_errors.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_edits.py tests/test_http_edit_deadline.py tests/test_http_image_validation.py tests/test_http_request_logging.py tests/test_http_error_case.py tests/test_http_error_archive.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_accounts.py tests/test_http_dispatch_lock.py tests/test_http_leases.py tests/test_http_managed.py tests/test_http_managed_usage.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_generate_edit_upload.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_generate_edit.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_batch_outcomes.py tests/test_http_error_report.py tests/test_http_auth_reselection.py tests/test_http_image_poll_retry.py tests/test_http_rejected_stream.py
git diff --check
```

补日志后的定向检查分别通过 130、205、65、99 和 59 项。各组有重叠。子进程强制终止测试验证了流和已完成的持锁记录可以回收，也验证了新会话不会使用上一次的流快照。

```sh
uv run --frozen --no-sync pytest -q tests/test_http_poll_trace.py tests/test_http_turn_evidence.py tests/test_http_turn_failure.py tests/test_http_image_poll.py tests/test_http_managed_result_recovery.py
uv run --frozen --no-sync pytest -q tests/test_http_request_logging.py tests/test_http_api.py tests/test_http_image_sse.py tests/test_http_edits.py tests/test_http_image_v2.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_diagnostics.py::test_completed_worker_lock_timing_survives_signal_exit tests/test_http_managed.py tests/test_http_managed_usage.py tests/test_http_leases.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_diagnostics.py tests/test_http_image_trace.py tests/test_http_managed_result_recovery.py tests/test_http_rejected_stream.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_accounts.py tests/test_http_dispatch_lock.py tests/test_http_dispatch_budget.py tests/test_http_worker_pending.py tests/test_http_worker_cleanup.py
git diff --check
```
