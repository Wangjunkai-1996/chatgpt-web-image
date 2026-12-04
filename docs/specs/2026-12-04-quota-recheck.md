# 图片额度核验失败的有限复查

## 问题与生产盘点

2026-12-04 通过 AUTH 的只读记录和管理查询核对：三个 `review_required` 账号均为 `quota_unknown`，来源账号 ID 为 1841、2470、2462。各账号的新管理版本已被接收，但未成功安装（accepted revision 2、active revision 1）。旧实现已经删除待验凭据，不能直接把旧余额或旧凭据当作当前有效证据。

同时抽查的 29 个 `quota_wait` 账号均为明确的零额度，没有异常观察。它们继续等待正常额度重置，不属于此次恢复对象。池数量会随真实业务变化，此处是操作前快照。

## 根因和最小修复

上游额度响应没有唯一、有效的 `image_gen.remaining` 时，原实现以 `plan_unconfirmed` 归类并直接进入人工处理。验证路径清除待验凭据；维护路径停止后续检查。AUTH 还可能将该分类当成套餐问题，触发额外的套餐复核。

修复只针对已通过身份和个人 Free 套餐检查、但未取得明确额度的情况。已知用户、工作区和预期邮箱必须先匹配，再决定是否允许额度复查；落盘前仍保留原有身份和版本检查。

- 额度响应缺失归为 `transient / quota_unknown`，不冒充套餐冲突。
- 第一次缺失后至少等待 60 秒，第二次至少等待 120 秒；第三次缺失后进入 `review_required`，停止自动额度复查。
- 待验账号保留原候选凭据和操作 ID；已接入账号进入 `quota_wait`。两者都不得凭旧正余额参与生图。
- 缺失次数持久化到当前账号记录。同一命令重放不能重置预算；新管理版本或成功核验才能重置。
- 预算统计累计的 `quota_unknown` 响应次数，其他网络异常继续遵循既有退避规则，不声称所有异常路径合计只检查三次。
- 明确的零额度、401、撤销、身份冲突、付费套餐和官方终态继续走原有分类。总额或重置时间未知不否定已明确的剩余额度。

保留原余额快照以兼容现有 AUTH 回执门禁；调度状态必须为 `ready` 才可使用。没有新增公开接口、自动登录循环或数据库迁移，也不自动改写历史 `review_required` 账号。

## 历史账号恢复

这三个账号需要从 AUTH 的现有 `retry` 动作重新授权，每个账号只提交一个持久化幂等请求键。提交时核对账号 ID、原因、允许动作、来源版本和控制版本；冲突或响应不明先查状态，不创建第二次登录操作。

恢复以新操作被接收、网页授权完成、图服验证通过和 AUTH 对账回执为准。取得正额度才算可生图；取得零额度算已恢复核验但仍需等待重置。身份或授权问题继续保持停调，不强制设为 `ready`。

## 验证与交付

只运行托管状态、额度复查、额度记账和历史计数的直接相关回归。用模拟时钟验证退避、重放预算、三次耗尽、成功恢复、零额度及新版本和在途租约边界；上游身份测试覆盖非空但不匹配的用户、工作区和邮箱。生产恢复使用正常授权和额度核验，不额外发起付费生图。

以下两组共 74 个独立用例通过，保留既有 Starlette 弃用提示；全量套件未运行。

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-sync pytest -q -p no:cacheprovider tests/test_http_quota_identity.py tests/test_http_quota_recheck.py tests/test_http_managed.py
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-sync pytest -q -p no:cacheprovider tests/test_http_managed_usage.py tests/test_http_managed_counter.py
git diff --check
```

发布沿用现有本机 Linux AMD64 镜像构建与 sys1 图服单服务更新流程，保留原镜像和配置用于回滚。上线后核对精确镜像、源码、健康、鉴权、模型、重启/OOM 和回退资料，再追踪三条恢复操作的实际结果。脱敏执行记录保存在本机 `.deploy/quota-recovery-20261204/`，不保存 Token、密码或管理员会话。
