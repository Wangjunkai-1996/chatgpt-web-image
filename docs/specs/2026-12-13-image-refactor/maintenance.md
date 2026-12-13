# 开发入口、同步脚本与启动依赖

[开发总览](README.md) · 第四阶段（步骤 5） · 本地基线 `b5705bb`

把 5A、5B、5C 分开提交。三项都能独立回退。本步不执行真实上游更新，不部署，不改持久化格式、默认并发或生产拓扑。

| 提交 | 本地验收 |
|---|---|
| 5A · `2005798` | 工程指南、部署说明和来源说明分别对照源码、Compose 与现有测试。审核 48 个本地链接、17 个测试路径和 4 个本地适配路径 |
| 5B · `4966fc7` | 两个 Bash 文件的语法检查通过，20 项同步离线回归和 6 项导入及契约检查通过 |
| 5C · `268ef91` | 锁检查、8 项上传和截止回归，以及 macOS 和禁网 Linux 容器启动通过 |

## 5A 修订工程入口

| 目标位置 | 需要补齐的事实 | 验收 |
|---|---|---|
| [开发指南](../../../AGENTS.md#L114)、[部署说明](../../../deploy/README.md#L363) | CLI/MCP 与 HTTP 有各自入口。标出请求模型、编辑上传、调度、进程、请求结果日志和相关测试 | 从文档可追到 [application](../../../src/cgimg/http_api.py#L306)、[编辑复用生成](../../../src/cgimg/http_api.py#L274)、[调度器](../../../src/cgimg/http_dispatch.py#L324) 与 [SSE](../../../src/cgimg/http_image_stream.py#L16) |
| [容器命令](../../../Dockerfile#L16)和测试说明 | 一个 Uvicorn worker。调度槽和线程限制按进程计数。工厂默认批次并发 1，直接构造调度器默认为 4，实际设置以部署配置为准 | 不建议通过增加 worker 绕过单进程约束。区分本地协议替身、容器启动和真实联调的证据 |
| [同步说明](../../../NOTICE)、[脚本首尾提示](../../../scripts/update-vendor.sh#L7) | 本地适配文件和原样文件各自的来源、入口和责任。脚本末尾的示例与仓库验证范围保持一致 | 不改许可证与来源。开发指南引用本目录的定向检查。历史设计文档保留原始时间和结论 |

只改文档时检查实际差异及链接。在工具改动中同步修正脚本提示。不要让本轮提案中的候选接口出现在当前可用接口清单里。

## 5B 让同步失败时仍能恢复原版本

基线缺目标文件时会跳过文件并推进版本号，同版本时会提前退出并漏报本地漂移。这两条均用临时上游仓库复现。现在由[同步入口](../../../scripts/update-vendor.sh)检查受管文件，由[事务函数](../../../scripts/vendor-sync-transaction.sh)负责备份、替换和恢复。

1. **范围**　沿用 [Bash 清单](../../../scripts/update-vendor.sh#L34)。当前 17 个原样文件、3 个上游有对应路径的本地适配和顶层包标记共 21 个 Python 文件。测试以清单的并集对照实际受管路径，数量仅作当前参考。四个本地文件不参与覆盖，保留原有变更告警。[PowerShell](../../../scripts/update-vendor.ps1)只负责转发参数和退出码。
2. **写前检查**　进入共享工作目录、检查上次未完成备份和读取版本前即取得互斥，持有至本次提交或恢复结束。占用时另一个进程非零退出。把目标解析到 commit，覆盖附注标签。读取原 [VENDOR_REV](../../../VENDOR_REV)，在旧版本空缺或旧对象不可读时停止。先把所有必需的目标文件读入同一文件系统的独立临时目录，校验路径、普通文件类型、读取成功和内容。缺少任一目标时列出路径并以非零结束，仓库文件与版本不动。按原版本核对受管路径。有旧版文件的路径若在工作区缺失或内容不符，报告漂移并停止。旧版和工作区均没有而目标新增的受管路径可以写入。同版本也做比对，一致则零写入。明确处理 Git 的 CRLF 工作副本，不能通过删除所有行内回车掩盖差异。
3. **提交与恢复**　备份待换文件和原版本内容，记录原先不存在的路径。逐个替换后复核内容，最后以同目录临时文件替换版本文件。普通失败或可捕获中断时恢复全部已换路径，删除本次新增的文件并保留原退出状态。恢复失败则保留备份、列出未恢复路径并中止。严禁重置整棵工作树。
4. **中断边界**　多个文件的替换无法整体原子提交。进程被强制结束后若留有未完成备份，下次先提示核对并恢复，不能覆盖现场继续同步。更新期间不从工作副本打包。目标版本已经写入且复核通过后如仅清理失败，明确提示已提交及残留位置。

### 恢复中断的同步

普通替换失败和可捕获信号会触发自动回退。强制终止可能留下 `scratch/vendor-sync.lock/` 与 `scratch/vendor-sync-transaction/`。下一次普通同步会停止并给出路径。

1. 若锁仍在，读取锁中的 `pid` 并核对当前进程。确认启动本脚本的进程和为该工作副本执行的文件操作均已结束。只杀主 Bash 时，`cp`、`mv` 或 `rm` 可能仍活着。若中断发生在写入 PID 前，用脚本进程和文件操作的路径核对。
2. 确认锁已无人使用后，删除该锁目录的 `pid` 文件（若有），用 `rmdir scratch/vendor-sync.lock` 移除空锁目录。保留整个事务目录。
3. 运行 `bash scripts/update-vendor.sh --recover`。它会重新取得锁，核对上次是否完整提交，或恢复备份和原版本，并报告任何未能恢复的路径。若同一受管文件在中断后又有本地编辑，先对照 `previous` 和 `staged` 保存该编辑，再处理冲突。成功前保留恢复材料。
4. 若日志确认版本已提交且只剩 `scratch/vendor-sync-cleanup.*`，该目录是清理残留。核对日志给出的路径，再清理该目录。

### 离线回归

在临时目录复制脚本、生成合成文件和本地 Git 仓库，将测试副本用到的上游指向本地夹具。用独立临时目录隔离每个场景，只比较字节、退出码和受管路径。测试禁止读写真实上游工作目录。故障用替身触发，不向生产脚本加入测试开关。

| 夹具 | 必须断言 |
|---|---|
| 目标缺少清单尾部文件 | 非零，前面所有文件与版本内容不变，错误点名缺失项 |
| 同版本无差异或存在本地漂移 | 一致则不改文件。漂移或本地缺失则非零，保留本地状态并点名路径。仅 CRLF 行尾变化按相同处理，行内回车变化仍报告差异 |
| 旧版本为空、旧对象不可读，或另一个同步正运行 | 非零，受管文件与版本不变 |
| 中断后以同一目标重跑 | 先核对并恢复或确认上次提交，保留恢复材料直至确认完成 |
| 中间替换失败、写版本失败、恢复再次失败 | 前两者恢复旧文件和版本。最后一种保留恢复材料和报告，禁止下一轮直接覆盖 |
| 用附注标签正常更新，包含本地适配的上游差异 | 只替换确认的原样文件，版本最后更新，四个本地文件逐字节不变，有适配提醒 |

[同步回归](../../../tests/test_update_vendor.py)使用临时仓库和命令替身覆盖脚本行为。导入和契约测试独立验证现有应用。

基线运行 `.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_update_vendor.py -k 'end_of_manifest or drift'`，两项均按预期失败。交叉复核还补了替换失败的原始退出码、版本文件刚替换时的 `TERM`、以及同步期间保存本地编辑的场景。下面两条语法检查和两组定向测试在新实现均通过。

```sh
bash -n scripts/update-vendor.sh
bash -n scripts/vendor-sync-transaction.sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_update_vendor.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_vendor_contract.py tests/test_vendor_import.py
```

## 5C 启动依赖单独处理

[镜像构建与启动](../../../Dockerfile#L9)使用冻结锁文件且不安装开发依赖，最后直接运行 Uvicorn。基线依赖 MCP 间接带入 Uvicorn，本次在[项目依赖](../../../pyproject.toml#L18)直接声明，保留[锁定版本 0.49.0](../../../uv.lock#L1517)及原平台条件。

- 在独立依赖变更中直接声明容器运行所需的 `uvicorn`，对齐现有平台范围，优先保留已锁版本。按项目现有工具更新锁，审阅直接依赖、平台标记及解析结果。无关升级分开处理，避免引入额外可选组件。
- 用 Python 3.12 及仅生产依赖的隔离环境验证实际入口。用临时配置与空数据目录启动单 worker，检查 `/healthz` 返回 200、空配置下经验证的 `/readyz` 返回 503、正常关闭无残留。容器检查应独立留证，不能用开发环境导入代替。
- [上传回归](../../../tests/test_http_edits.py#L185)覆盖真实 multipart 解析、成功与截断后临时文件关闭。[截止测试](../../../tests/test_http_edit_deadline.py#L15)覆盖超时和中断后槽位可复用。Windows 单独验证 CLI 帮助与导入，HTTP 在现有 Linux 容器目标验证。
- 若依赖解析、启动或导入行为偏离，成对撤回项目声明和锁文件。容器构建与发布另按仓库规则执行。

```sh
uv lock --check --offline
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_edits.py tests/test_http_edit_deadline.py -k 'uploads_reuse or spooled or edit_ends or edit_rechecks'
```

锁文件检查确认声明与锁一致。启动检查另行确认隔离环境的安装、运行和退出。

### 2026-12-13 启动验收结果

锁定版本保持 `0.49.0`，未升级其他依赖。以下三条检查分别通过。上传与截止专项 8 项通过，52 项未选，报告一条已有的 Starlette TestClient 弃用提醒。

```sh
perl -e 'alarm 20; exec @ARGV or die $!' uv lock --offline --no-python-downloads
perl -e 'alarm 20; exec @ARGV or die $!' uv lock --check --offline
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_edits.py tests/test_http_edit_deadline.py -k 'uploads_reuse or spooled or edit_ends or edit_rechecks'
```

| 环境 | 检查方式 | 结果 |
|---|---|---|
| macOS | 在临时 `UV_PROJECT_ENVIRONMENT` 内用 `uv sync --frozen --no-dev --offline --no-python-downloads --python "$PWD/.venv/bin/python"` 安装。通过该环境的 `uvicorn cgimg.http_api:application --factory --fd 3 --workers 1 --no-access-log` 启动 | Python 3.12.13，52 个锁定生产包，无 pytest。仅环回访问，`/healthz` 200，带认证的 `/readyz` 503，退出后端口与进程组均释放 |
| Linux 容器 | 通过 `uv build --wheel --offline --no-python-downloads --out-dir <fixture>` 生成 wheel。在本机已有镜像中以 `--pull=never --network=none --platform=linux/amd64` 运行。用 `uv pip install --offline --no-deps --target /tmp/cgimg-project` 安装 wheel，再设置 `PYTHONPATH`，使用镜像里的 Uvicorn 单 worker 启动工厂 | 验明加载本次 wheel，容器用户为 10030。Python 3.12.13，52 个锁定生产包，同样返回 200 和 503，进程组和端口均回收 |

本地容器检查覆盖本次 wheel 与已有锁定依赖的组合。完整 Dockerfile 构建和 Windows CLI／导入检查仍待执行。本轮跳过全量测试，也未运行真实上游同步或部署。
