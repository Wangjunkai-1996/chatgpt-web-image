# 生图优化验收记录

2026-12-04 核对发布提交 `c31f964`，对照基线 `ccfa838`。首批交付已覆盖图片输出、同一任务的结果查询、参考图提示词和 HTTP 格式化。复核发现的四类交付问题已随 `8d84620` 修复，性能观测和真实成片对照仍待完成。[开发总计划](2026-12-03-image-improvements.md)

## 发布版已核对的行为

| 范围 | 已有证据 |
| --- | --- |
| HTTP 生成、编辑与多图 | 两个入口共用静态尺寸、超分和输出校验。显式超分在提交前预检，自动模式依据实际放大倍率决定是否调用模型。已启动的同批 worker 全部回收，单张失败时保留同批的成功图片。GIF 通过逐帧校验后交付原字节。[超分用例](../../tests/test_http_upscale.py) · [调度用例](../../tests/test_http_dispatch_failures.py) · [输出用例](../../tests/test_http_image_output.py) |
| 托管任务结果查询 | 已提交任务在授权有效、目标一致、剩余时间充足时可针对指定瞬时错误额外做一次只读结果查询。定向用例检查同一生成提交次数、取消、限流、失权及恢复后的结算。[结果查询用例](../../tests/test_http_image_poll_retry.py) · [诊断用例](../../tests/test_http_diagnostics.py) |
| 单图、参考图与三类幻灯片 | 普通风格参考与幻灯片参考使用各自的后缀。参考风格 deck 每页增强一次，品牌 deck 合成原 Logo。普通、品牌和参考风格 deck 都在生成前校验 PPTX 比例。CLI/MCP 保留原生像素语义及可选双倍超分。[参考图用例](../../tests/test_ref_modes.py) · [幻灯片用例](../../tests/test_styled_deck.py) · [部分交付用例](../../tests/test_deck_partial.py) |
| HTTP 结果格式化 | Base64 输出直接构造结果，其他格式委托原 formatter。首尾空白、条目顺序、空 URL、修订提示词、空结果消息和原函数恢复均有断言。交付前仍执行严格解码；托管与旧账号的 GIF 返回原始字节。[格式化与恢复用例](../../tests/test_http_generate.py) |

发布记录列有即时及延迟健康、鉴权、模型列表、重启和 OOM 检查。发布当时未发起线上生图，后续的两笔真实业务验收见下节。

## 修复版线上业务验收

2026-12-04 09:18–09:20（北京时间），用公开 KKAI API 的 `gpt-image-2.6-sunburst` 发起一次文生图和一次参考图编辑。两笔各请求一张 `1024×1024` 图片，均返回 HTTP 200 和一张可解码的同尺寸 PNG。

| 请求 | 客户端 HTTP 耗时 | NewAPI 结算 | 图服事件 |
| --- | ---: | --- | --- |
| 文生图 | 20.95 秒 | 一条消费记录，10,000 quota | 生成成功，租约释放，上游流阶段 13.56 秒 |
| 参考图编辑 | 30.65 秒 | 一条消费记录，10,000 quota | 校验一张参考图，编辑成功，租约释放，上游流阶段 16.97 秒 |

编辑以生成结果原文件为输入。目视确认杯身和把手由蓝色改为红色，黄色圆形、杯型、构图及背景保留。以 NewAPI 请求 ID 逐笔核对消费记录，以响应的 `X-Request-ID` 对上 `8d84620` 图服的诊断事件。两笔在核账时均未见错误、取消、退款或重复扣费记录。

首次公开用量查询被 Cloudflare 返回 403/1010，当时逐笔核账通过服务器内网的同一鉴权接口完成。公网查询已于后续收尾中修正验收客户端并复验，详见下节。两笔生图请求均未出现 429。单次样本中图服耗时最长的是上游流阶段，输出编码和参考图接收未显出需要优先优化的瓶颈。并发时的 429、端到端 p95 和质量对照仍需更多样本。脱敏请求记录、图服事件及图片保存在本机 `.deploy/business-acceptance-20261204T011727Z/`。

### 公网查账 403 收尾

2026-12-04 09:47–09:51（北京时间），在同一 Mac、同一 Key、同一路径下复验。初次请求返回 403，响应带有 `CF-Ray`，缺少 NewAPI 请求 ID。验收客户端补上自身产品标识后，公网用量和日志接口都返回 HTTP 200、业务成功及 NewAPI 请求 ID。这次变更仅涉及验收客户端，Cloudflare 的具体拦截规则未经核查。

| 公网 GET | 有效 Key、显式客户端标识 | 无 Key、相同客户端标识 |
| --- | --- | --- |
| `/api/usage/token/` | HTTP 200，`code: true`，Token 有效 | HTTP 401，`Token not provided` |
| `/api/log/token` | HTTP 200，`success: true`，两笔消费记录匹配 | HTTP 401，`Token not provided` |

本机验收脚本 `.deploy/business-acceptance-20261204T011727Z/reconcile.py` 已固定客户端标识，并改为从 Mac 直接查询公开 HTTPS 接口。图服事件仍按原两笔请求 ID 通过 SSH 读取。原内网证据保留在 `accounting-and-traces.json`，新增公网证据单独保存为 `public-accounting-and-traces.json`；不发起新的生图请求。对比和未鉴权检查的脱敏记录保存在 `.deploy/closeout-20261204T014753Z/`。这些本机验收资产不纳入 Git。

以下命令均通过，公网证据再次核对了两张图片的尺寸、参考图身份、各一笔消费、图服处理结果和租约释放。本次只修正本机验收脚本及记录，没有生产应用或 Cloudflare 配置变更，无需重新部署或运行全量测试。

```sh
python3 -B .deploy/business-acceptance-20261204T011727Z/reconcile.py
python3 -B .deploy/business-acceptance-20261204T011727Z/verify.py public-accounting-and-traces.json
git diff --check
```

## 发布后发现的交付边界

下表记录 `c31f964` 的缺口。四项修复已随 `8d84620` 发布。

| 场景 | 发布版缺口 | 补修的验收条件 |
| --- | --- | --- |
| 原生尺寸静态图 | 未指定目标尺寸且未超分时，带方向标记的 JPEG 输出方向有误，透明图转 JPEG 丢失白底，CMYK JPEG 转默认 PNG 编码失败。[静态输出](../../src/cgimg/http_image_output.py) | 已补修并验证 JPEG 的方向与尺寸、透明图转 JPEG 的全透明和半透明像素、CMYK JPEG 转 RGB PNG 的尺寸和颜色。GIF 保留原字节。 |
| 已生成一批，后续预留失败 | 已有成功图时能处理指定的容量异常，但下一批预留出现其他异常时会向外层抛错，使先前成功图消失。[批次调度](../../src/cgimg/http_dispatch.py) | 生成与编辑均在后续预留失败时返回已有图片。首批预留失败时保留原错误。选取账号中途抛错时不会留下未派发槽位的预留记录，用例核对调用次数与最终占用。 |
| 结果流关闭时报错 | 校验或生成失败后，清理异常能覆盖原错误；取得有效图后，清理异常也能覆盖正常返回。原函数的恢复已有验证。[生成与清理](../../src/cgimg/http_generate.py) | 已获有效图片时正常交付，已有主要异常时保留原异常。两种情况都记录脱敏清理告警，恢复 formatter 和推理配置。托管账号的用例还核对仅生成一条结算记录。没有有效图片且没有在途异常时，单独抛出清理错误。 |
| 托管成功扣减写盘失败 | 图片校验成功后，持久化额度扣减失败可能被当作部分成功吞掉，随后产生成功回执但余额未扣减。 | 托管记账异常必须传播给父进程。无论结果流清理是否同时失败，均记录一次失败及用量未知，维持已提交任务的租约保护，不能返回未完成记账的成功结果。 |

### 工作树定向回归

在本仓库根目录运行以下两组，首轮共 253 项通过。第一组 219 项通过，保留一条既有警告。第二组 34 项通过。本次补修只运行定向测试。

```sh
uv run --no-sync pytest -q tests/test_http_generate.py tests/test_http_generate_edit.py tests/test_http_image_output.py tests/test_http_upscale.py tests/test_http_api.py tests/test_http_edits.py tests/test_http_web_gif_stream.py tests/test_http_web_gif_download.py tests/test_http_managed_usage.py
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-sync pytest -q -p no:cacheprovider tests/test_http_dispatch_failures.py tests/test_http_dispatch.py
```

补充托管写盘失败回归后，仅复验其直接相关范围，64 项通过。`git diff --check` 通过，全量测试未运行。

```sh
uv run --no-sync pytest -q tests/test_http_generate.py tests/test_http_image_poll_retry.py tests/test_http_managed_usage.py
git diff --check
```

## 同一输入的格式化基准

在 Darwin arm64、Python 3.12.13、Pillow 12.2.0 上，用 Python 标准库 `Random(129)` 生成 2048×1365 RGB 像素，保存为压缩等级 0 的 PNG。源图为 8,390,669 字节，Base64 为 11,187,560 字节。PNG 的 SHA-256 为 `4843bbeabe5cecdabc996299ceee3e656cb6d61ad46a660701ff2298d13ef421`。

从两个 Git 提交读取 formatter 的实际函数。基线按旧版 HTTP 行为将 URL 存储函数替换为空字符串回执，目标版使用该提交的阶段计时函数和内存 trace。两侧各预热一次，交替先后顺序，各采样 11 次。每次校验完整返回结构及 Base64 内容，用 `perf_counter_ns` 测时、`tracemalloc` 测调用期间的 Python 堆峰值。p95 使用最近秩。以下为保留了逐次原始值的一次复测。

| 提交 | 样本数 | 每次额外整图解码 / 存储函数调用 | p50 毫秒 | p95 毫秒 | Python 堆峰值（字节） |
| --- | ---: | ---: | ---: | ---: | ---: |
| `ccfa838` | 11 | 1 / 1 | 15.633167 | 16.271791 | 19,578,426 |
| `c31f964` | 11 | 0 / 0 | 0.010375 | 0.015750 | 174 |

脚本和原始 JSON 保存在验收机的本地目录 `.deploy/audit-20261204/`，该目录由 Git 忽略。`formatter-ab.json` 保存了每次的纳秒、分配峰值与调用次数。在具有这两个文件的仓库根目录可运行以下命令重新采样。基准独立测量 formatter；完整 worker 还包括严格图片验证、诊断文件写入、上游等待及进程间传输。

```sh
uv run --no-sync python -B .deploy/audit-20261204/benchmark_formatter.py
```

## CLI、MCP 与品牌图像的离线回归

CLI 核对单图请求中的参考图、提示词和构图尺寸，并验证三类演示文稿命令传给生成引擎的参数和页序。MCP 测试调用注册的四个生图工具，核对默认值、显式选项、模拟上游收到的提示词和附件，以及超分前后的保存尺寸。品牌用例核对超分之后叠加的原 Logo 位置、比例、透明与半透明像素，并比对 PPTX 内嵌的图片字节。[CLI 用例](../../tests/test_cli.py) · [MCP 用例](../../tests/test_server.py) · [品牌用例](../../tests/test_branding.py)

以下定向测试分别通过 13、10、5 项。品牌和 MCP 用例出现既有 Pillow 接口弃用提示。全量套件未运行。

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-sync pytest -q -p no:cacheprovider tests/test_cli.py
uv run --no-sync pytest -q tests/test_server.py
uv run --no-sync pytest -q tests/test_branding.py
git diff --check
```

## 原规格尚待验收的项目

| 项目 | 发布版已有信息 | 仍需取得的证据 |
| --- | --- | --- |
| 请求及批次 | 有容量拒绝事件、编辑 multipart 耗时与字节、单 worker IPC 字节。 | 按一次请求关联准入、实际派发数和已交付张数。分别统计完整、部分、失败、取消、超时和无法采集的请求。 |
| worker 与账号占用 | 有 worker 总时长和租约结算后的 released、retained 或 revoked 分类。 | 分别计量预留到释放本地槽位、取得租约到实际结束占用。保留租约须按持久化边界核对到期、撤销或替换，记录可用样本和缺失原因。 |
| 阶段耗时与超分 | 有 formatter、校验、锁等待、推理、编码及 worker I/O 时间。托管上游记录阶段转换，恢复 GET 有单独事件。 | 核对失败、取消和退出时最后一个阶段的耗时及中断状态，区分首次轮询与恢复、输入与返回 I/O。区分省略超分和显式关闭，结合尺寸区间与实际放大需求分组统计。 |
| 端到端性能 | 已有离线局部基准、发布健康检查，以及线上文生图和参考图编辑各一笔的客户端耗时。 | 用代表性负载或经许可的业务样本报告各档样本数、p50/p95 与容器峰值 RSS，纳入超时、未达到阶段及采样失败。全链路收益以同口径测量为准。 |
| 成片研究 | 已验证提示词、参考图顺序、模型选项、Logo 合成与交付画布。 | 按原研究矩阵控制单个变量，盲评商品主体、建筑结构、Logo、排版和固定文字，记录 OCR 字符错误率、首稿可用率、失败数和耗时。 |

上述验收条件来自原有[性能规格](2026-12-03-image-performance.md)和[质量规格](2026-12-03-image-quality.md)。是否调整超分准入、复用参考图 IPC、改变 PNG 编码或改变进程隔离，均按原规格约定的实测瓶颈决定。
