# Windows 账号存储兼容

负责角色为跨平台开发。PowerShell 安装脚本会运行 `cgimg login`。该命令和 MCP 的 `login_status` 工具会导入账号存储。账号存储在导入时依赖 `fcntl`，写入后使用 `os.O_DIRECTORY` 同步目录。原生 Windows 需要可用的文件锁及相应的同步路径。该项可按实际 Windows 用户需求独立排期。 [PowerShell 安装器](../../../install.ps1) · [CLI 登录](../../../src/cgimg/cli.py) · [MCP 工具](../../../src/cgimg/server.py) · [账号存储](../../../src/cgimg/auth/store.py)

## 实现

1. 在 `auth/store.py` 内收敛按平台选择文件锁的逻辑。POSIX 通过现有锁文件使用 `flock`。Windows 使用标准库 `msvcrt` 对固定锁文件从固定偏移锁定一个字节，并采用有限等待。获取和释放使用同一文件描述符和偏移。超出等待时间或遇到其他文件错误时，在开始写入前报错。锁文件的生命周期与账号 JSON 独立。
2. 写入保留同目录临时文件、`flush`、文件 `fsync`、`os.replace` 和失败清理顺序。支持目录同步的平台沿用现有步骤。Windows 文件继承用户配置目录实际设置的 ACL，POSIX 文件继续使用 `0600`。
3. 继续通过现有 `load_accounts`、`save_accounts` 完成迁移和保存。HTTP legacy worker 对这两个函数有单账号适配，验证 `upsert_account` 仍经过它们。文件锁的目标是串行化文件写入，多个独立 CLI 进程基于同一旧快照修改时的合并语义属于另外的数据一致性问题。 [Windows 路径](../../../src/cgimg/auth/tokens.py) · [HTTP worker 适配](../../../src/cgimg/http_accounts.py)

两个安装器前后的轻量检查共用 `tokens.login_status()`。状态检查复用账号存储的格式归一化，按是否有账号记录包含访问令牌判断登录状态，读取时保留原文件。回归覆盖缺失文件、空 v2、非空 v2 和旧格式。 [状态检查](../../../src/cgimg/auth/tokens.py)

## 验收

- 在原生 Windows Python 3.12 环境，使用隔离的 `APPDATA` 导入真实的账号存储入口，确认空目录可读。用假 OAuth 覆盖 CLI 登录写入、新进程读回、旧格式迁移、CLI 注销和 MCP `login_status`。
- 用两个 Windows 测试进程验证写入互斥。覆盖短暂竞争后成功、持锁进程退出后恢复、持续竞争时写入失败、替换失败后原文件完整且临时文件清理。断言最终文件是完整 v2 JSON。并行读写时验证平台错误可被正确报告。
- 在 macOS 或 Linux 验证原文件权限、原子保存和迁移。定向跑 HTTP legacy 账号适配，确认现有单账号更新还通过原入口。Windows 兼容结论以 Windows 的验证结果为准。

```powershell
uv run python -c "from cgimg.auth import store; print(len(store.load_accounts()))"
uv run pytest -q -p no:cacheprovider tests/test_store.py tests/test_tokens.py tests/test_oauth_login.py tests/test_cli_accounts.py tests/test_server.py
```

```sh
.venv/bin/pytest -q -p no:cacheprovider tests/test_store.py tests/test_tokens.py tests/test_cli_accounts.py tests/test_http_accounts.py
```
