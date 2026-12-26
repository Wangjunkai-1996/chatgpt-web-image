"""Explain one sanitized image case without guessing relationships between concurrent attempts."""
from cgimg.http_error_archive import is_incident

_OUTCOME = {
    "failed": "整单失败", "partial": "部分交付", "recovered": "出现异常后完整交付",
    "no_result": "尚无交付记录",
}
_POLL = {
    "poll_turn_unverified": ("读到了会话，但未匹配本次提交", "按 turn 检查标识缺失、会话不符或分支未匹配。"),
    "poll_read_failed": ("会话读取报错，未取得有效快照", "检查 turn 的 read_error、HTTP 状态和重试结果。"),
    "poll_no_reads": ("未记录到会话读取结果", "检查首轮等待、剩余预算及任务列表读取结果。"),
    "poll_evidence_missing": ("缺少轮询快照", "检查子进程退出码和诊断通道是否可用。"),
    "poll_unclassified_turn_error": ("本轮有未分类错误", "检查出错节点的角色、状态、通道和终止标志。"),
    "poll_unaccepted_image_reference": ("本轮出现图片引用，但未记录到可用结果", "核查引用是否来自输入、旧分支或未完成的工具消息。"),
    "poll_last_seen_in_progress": ("最后一次匹配时仍在处理", "核对结果补查时间和最后一次匹配的节点角色、状态。"),
    "poll_no_terminal_result": ("匹配到本轮，但未取得可交付结果", "核对工具状态、候选引用数和最后补查结果。"),
    "poll_timeout_with_task_error": ("同时出现任务级错误", "核对本轮错误标志和任务列表变化，确认两者是否相关。"),
    "result_poll_timeout": ("未获得可交付结果", "检查本次提交的轮询读取、匹配次数和补查结果。"),
}
_REFERENCE_FAILURES = {
    "empty_file": "参考图文件为空",
    "unsupported_format": "参考图格式不受支持",
    "mime_mismatch": "参考图的声明类型与文件格式不一致",
    "image_pixel_limit": "参考图超过单张像素上限",
    "total_pixel_limit": "参考图超过合计像素上限",
    "animated_image": "参考图包含多帧",
    "decode_failed": "参考图解码失败",
}
_FINDINGS = {
    "worker_limit": ("图服执行槽已满", "对照占用数、上限和等位耗时。"),
    "pool_lock_busy": ("调度存储锁繁忙", "按首次和最后一次锁冲突时间对照容器日志的 image_account_lock_timing。"),
    "no_eligible_accounts": ("调度时没有可用账号", "检查 excluded_rows 中的占用、额度和冷却计数。"),
    "no_accounts_configured": ("账号池未配置可用记录", "核对图服的账号池配置。"),
    "account_store_unavailable": ("图服账号账本不可用", "核对账本挂载、身份和写入许可，检查文件系统和 SQLite 状态。"),
    "edit_upload_busy": ("参考图校验槽已占用", "检查并发上传数和校验耗时。"),
    "reselection_exhausted": ("补派次数已耗尽", "按 rejected 核对额度、认证或占用冲突。"),
    "replacement_shortfall": ("补派时可用账号数不足", "核对提交前拒绝数和实际补派数。"),
    "local_file_required": ("上游回复需要访问本地文件", "核对是否应随编辑请求上传参考文件。"),
    "text_only_response": ("上游只返回文字", "核对事件流中的工具调用和图片引用标志。"),
    "image_request_timeout": ("图服报告请求超时", "对照调度和工作进程记录定位超时阶段。"),
    "image_result_missing": ("未获得可交付的图片", "检查流结束标志、图片引用、轮询与补查结果。"),
    "image_upstream_turn_error": ("连续两次确认上游本轮已出错结束，未返回图片",
                                  "核对 poll.turn_code、poll.turn_type 和 upstream.stream_error_code、upstream.stream_error_type，再比对文案分类与指纹。"),
    "request_deadline": ("请求共享时间预算耗尽", "按批次对照等位、已完成的尝试及剩余时间。"),
    "worker_timeout": ("图服工作进程超过时限", "检查进程最后阶段和未完成的读取或处理。"),
    "mixed_worker_errors": ("同批出现多种错误", "按 attempt_id 分别核对失败阶段和终止原因。"),
    "response_failed": ("图服在构造响应时失败", "核对工作进程返回的图片数、输出格式和响应编码。"),
    "recovery_no_url": ("补查取得图片引用，但未解析出下载地址", "检查下载地址解析阶段。"),
    "recovery_no_bytes": ("补查下载未取得图片数据", "核对下载状态和剩余时间。"),
    "recovery_late": ("补查下载完成时已超过时限", "对照下载耗时和补查时间预算。"),
    "image_tool_failed": ("本轮生图工具报告失败", "核对工具错误标志和最终状态。"),
    "upstream_refusal": ("本轮命中拒绝回复", "检查是否另有明确的审核标志。"),
    "upscale_failed": ("本地放大失败", "检查放大等待、处理耗时及异常位置。"),
    "invalid_image": ("图片校验失败", "检查输出格式、解码和校验处的异常。"),
    "local_processing_error": ("本地图片处理出错", "核对校验、放大和编码耗时及异常位置。"),
    "incomplete_stream": ("事件流中途结束", "核对最后一次读取和流传输异常。"),
    "empty_stream": ("未收到有效事件", "检查上游响应和首条事件读取。"),
    "stream_error": ("事件流中出现错误", "核对 upstream.stream_error_code、upstream.stream_error_type 和 HTTP 状态码。"),
    "upstream_timeout": ("上游交互超时", "核对失败阶段和该阶段的耗时、重试记录。"),
    "upstream_429": ("上游返回限流状态", "按失败阶段核对 HTTP 状态和额度证据。"),
    "upstream_5xx": ("上游返回服务端错误", "按失败阶段和状态码检查同时段的异常。"),
    "upstream_http_422": ("上游返回 HTTP 422", "对照失败阶段核查上游接口的字段类型和取值限制。"),
    "image_auth_unavailable": ("提交前账号认证失败，补派未能完成请求", "检查认证失败次数和补派停止原因。"),
    "auth_invalid": ("提交前账号认证失败", "核对失败阶段和补派结果。"),
    "image_upstream_quota_exhausted": ("生图额度不足", "核对预检和提交时的拒绝记录及补派次数。"),
    "upstream_quota_exhausted": ("生图额度不足", "核对预检和提交时的拒绝记录及补派次数。"),
    "lease_conflict": ("账号在派发后被占用", "检查首次占用冲突次数和补派结果。"),
}


def rejected_attempt(row):
    return row.get("pre_submission_rejected") or row.get("rejected_at_submission")


def _finding(reason, delivery, policy_match, reference_failure):
    if reason in _POLL:
        detail, check = _POLL[reason]
        return "结果轮询超时，" + detail, check
    if reason == "image_local_file_required":
        reason = "local_file_required"
    if reason == "image_text_only":
        reason = "text_only_response"
    if reason in _FINDINGS:
        return _FINDINGS[reason]
    if delivery.get("request_stage") == "edit_upload":
        if reason == "invalid_request" and (field := delivery.get("error_param")):
            if field in ("image", "image[]", "reference_images"):
                detail = _REFERENCE_FAILURES.get(reference_failure, "参考图接收或校验失败")
                return detail, "核对上传文件的数量、格式和大小。"
            return "图片编辑参数校验失败", "根据 error_param 核对字段类型、取值和参数组合。"
        return "图片编辑请求在接收或校验阶段失败", "核对 HTTP 状态、上传记录和请求字段。"
    if delivery.get("request_stage") == "validate" or reason == "invalid_request":
        return "请求校验失败", "根据 error_param 核对字段类型、取值和参数组合。"
    if reason == "content_policy_violation":
        if policy_match:
            return "命中明确的审核信号", "核对事件流或本轮终止消息中的审核标志。"
        return "图服将结果归类为内容政策拒绝", "核对是否有明确的审核标志或仅有拒绝回复。"
    if "quota" in reason:
        return "记录到额度相关异常", "区分预检额度不足、额度信息过期与提交后的上游拒绝。"
    if reason.startswith("upstream_"):
        return "上游交互发生异常", "按阶段核对 HTTP 状态、异常类型和重试记录。"
    return "尚无法确定具体原因", "检查首个异常、进程退出码和对应版本的代码位置。"


def _select(row, *keys):
    return {key: row[key] for key in keys if key in row}


def _failure(row, timings):
    detail = _select(row, "attempt_id", "pre_submission_rejected", "rejected_at_submission", "stage", "code", "http_status",
                     "terminal_reason", "attribution", "exception", "cause", "exit_code", "revision", "upstream")
    detail["at"] = row.get("observed_at", row["at"])
    if row.get("frames"):
        detail["location"] = row["frames"][-1]
    if timing := timings.get(row.get("attempt_id")):
        detail.update(_select(timing, "timing_ms", "child_timing_missing"))
    if poll := row.get("poll"):
        detail["poll"] = {key: value for key, value in poll.items() if key != "changes"}
        recovery_errors = [_select(change, "read_error", "http_status", "at_ms")
                           for change in poll.get("changes", [])
                           if change.get("source") == "recovery" and "read_error" in change]
        if recovery_errors:
            detail["poll"]["recovery_errors"] = recovery_errors
    return detail


def _turn_details(failures):
    hints = {"policy": "文案含审核相关字样，未匹配已知拒绝规则", "quota": "文案提到额度",
             "busy": "文案提到服务繁忙", "rate_limit": "文案提到限流", "timeout": "文案提到超时",
             "empty": "没有可识别的错误文案", "unknown": "文案未命中已知类别", "echo": "疑似回显输入"}
    confirmed = [f for f in failures if not rejected_attempt(f) and f.get("poll", {}).get("turn_check") == "confirmed"]
    if len(confirmed) != 1:
        return ""
    failure = confirmed[0]
    poll = failure["poll"]
    details = []
    recognized = False
    for source, evidence, prefix in (("轮询", poll, "turn"), ("事件流", failure.get("upstream", {}), "stream_error")):
        for field, label in (("code", "子码"), ("type", "类型")):
            if value := evidence.get(f"{prefix}_{field}"):
                recognized |= value != "other"
                detail = f"为 {value}" if value != "other" else "未列入白名单"
                details.append(f"{source}错误{label}{detail}")
    if not recognized:
        details.append("轮询和事件流均未采集到可识别的错误子码或类型")
    if hint := hints.get(poll.get("notice_hint")):
        details.append(hint)
    return "".join("，" + detail for detail in details)


def explain_case(rows, reason, outcome):
    """Rows are revalidated and sorted by observation time by the archive reader."""
    timings = {r["attempt_id"]: r for r in rows if r["event"] == "image_worker_timing" and "attempt_id" in r}
    delivery, dispatch, failures, retries = {}, {}, [], []
    reference_failure = None
    for row in rows:
        event = row["event"]
        if event == "image_request_result":
            delivery = _select(row, "at", "route", "model", "requested_images", "response_images", "duration_ms",
                               "http_status", "error_code", "request_stage", "error_param", "transport")
        elif event.startswith(("image_admission_", "image_request_admission")):
            dispatch.update({k: v for k, v in row.items()
                             if k not in ("at", "event", "model", "case_id", "sub2api_request_id")})
        elif event == "image_edit_upload_timing":
            reference_failure = row.get("reference_failure")
        elif event == "image_worker_failure":
            failures.append(_failure(row, timings))
        elif event == "image_poll_retry":
            retries.append(dict(_select(row, "attempt_id", "stage", "code", "http_status", "poll"),
                                at=row.get("observed_at", row["at"])))

    policy_match = any(f.get("upstream", {}).get("moderation_blocked") or f.get("poll", {}).get("policy_match")
                       for f in failures if not rejected_attempt(f))
    finding, check = _finding(reason, delivery, policy_match, reference_failure)
    limits = []
    if outcome == "no_result":
        limits.append("缺少请求终态，可能仍在处理或部分日志已轮转。")
    if reason in _POLL or reason == "image_request_timeout" and delivery.get("request_stage") == "dispatch":
        limits.append("超时只说明在时限内未取得结果，无法据此确认上游排队、审核拒绝或内部故障。")
    if any(f.get("poll", {}).get("task_error_seen") or f.get("poll", {}).get("task_image_seen")
           or f.get("poll", {}).get("timeout_with_task_error") for f in failures):
        limits.append("会话级任务信号可能来自其他轮次。")
    if reason in ("content_policy_violation", "upstream_refusal") and not policy_match:
        limits.append("拒绝回复本身不能证明触发了内容审核。")
    if reason == "image_upstream_turn_error":
        finding += _turn_details(failures)
        limits.append("未命中明确的拒绝或额度规则。文案线索和指纹只用于排查，不能单独确定上游原因。")
    if any("attempt_id" not in f for f in failures):
        limits.append("部分失败缺少尝试标识，无法关联对应的阶段耗时。")
    first = next((r for r in rows if is_incident(r)), {})
    return {"outcome": outcome, "reason": reason, "conclusion": f"{_OUTCOME[outcome]}，{finding}。",
            "limits": limits, "next_check": check, "first_issue_at": first.get("observed_at", first.get("at")),
            "delivery": delivery, "dispatch": dispatch, "poll_retries": retries, "failures": failures}
