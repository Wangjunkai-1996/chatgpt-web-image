# 图服 HTTP 图片处理性能开发规格

以生产已发布树 `ccfa838` 为性能基准，接续开发时以工作树中的故障诊断实现为集成基线。首批改动移除 HTTP Base64 图片结果为了生成空 `url` 而做的一次整图解码。超分、参考图传输和静态图编码的调整依赖分阶段测量。

## HTTP 结果格式化

`POST /v1/images/generations` 与 `POST /v1/images/edits` 共用单图 worker。编辑入口先验证 multipart，再把参考图交给同一生成入口。托管账号走 `http_upstream.outputs()`，旧账号走 `stream_image_outputs_with_pool()`。两路最终交给 `generate_images()` 处理 `ImageOutput`。正常结果、文本回显后的继续轮询、长轮询恢复以及 GIF 原图下载，都可能到达 vendor 格式化入口。Codex 的独立格式化分支也调用同一个函数，fixture 可直接覆盖该分支的输入形状。 [HTTP 入口](../../src/cgimg/http_api.py) · [Worker](../../src/cgimg/http_worker.py) · [托管上游](../../src/cgimg/http_upstream.py) · [Vendor 格式化与调用点](../../src/cgimg/_vendor/services/protocol/conversation.py)

现在 HTTP worker 用空函数替换 `conversation.save_image_bytes`。`format_image_result` 在调用该函数前仍会执行 `base64.b64decode`。把现有空存储钩子换成同签名的 HTTP 适配器内格式化函数。对于 `b64_json`，直接从条目构造结果。其他响应格式委托原始 formatter，沿用自身格式化及存储契约。保留仓库的 vendor 更新机制，改动放在 `cgimg` HTTP 层。 [HTTP 结果处理](../../src/cgimg/http_generate.py) · [Vendor 维护约定](../../AGENTS.md)

| 边界 | 约定 |
| --- | --- |
| Formatter 的输入 | 接收现有的 `items`、`prompt`、`response_format`、`base_url`、`created` 和 `message`。按原规则去掉 Base64 首尾空白，跳过空条目，保留条目顺序和 `revised_prompt` 的提示词回退规则。 |
| Formatter 的输出 | `created` 和 `data` 沿用原始形状。每个有效条目包含 `b64_json`、空字符串 `url` 和 `revised_prompt`。仅在 `data` 为空且原 `message` 非空时保留 `message`。 |
| worker stdout 与 HTTP | worker 输出 `{"data": [{"b64_json": "…"}]}`。对外成功响应仍由 HTTP 适配器添加 `created` 并应用 `n` 上限。内部 `url`、提示词、上游消息或诊断只在现有允许的作用域内使用。 |
| 格式和边界校验 | `checked_image()` 继续执行严格 Base64 解码、空数据及编码前后字节上限、格式探测、完整解码、每帧与累计像素限制。静态图片继续按请求格式转换，并按原约定处理尺寸、方向、透明度与超分。畸形内容在校验阶段走 `invalid_image`。 |
| GIF | 只选已完成的 GIF 原图，保留原始字节、帧时长、循环和透明度。验证帧数、每帧时长、累计像素、格式、尾标记和截断。参考图和预览指针排除规则也继续生效。 |
| CLI、MCP 和 URL | HTTP worker 运行期间之外使用原始 formatter。现有 CLI/MCP 图片路径及需要存储 URL 的调用继续由原路径处理。后续任何 HTTP URL 输出功能必须先补充自己的存储契约。 |

只在独立且一次处理一张图的 HTTP worker 内设置钩子。使用原对象保存与恢复配对，覆盖正常结果、无图、校验失败、超分错误、迭代抛错及迭代器关闭失败。让 `finally` 或同等的作用域结束机制即使遇到清理异常也恢复函数。沿用托管租约结算、已提交状态和部分结果逻辑。保留 `observe_conversation`、`no_image_reason` 和现有安全诊断，日志与返回值继续遵循已有脱敏边界。有效图片通过校验后才走现有 `generated(work)` 路径，空结果、文字结果和已提交后异常继续走现有失败处理，重试边界由已有证据决定。 [故障诊断](../../src/cgimg/http_diagnostics.py) · [派发和退出处理](../../src/cgimg/http_dispatch.py) · [租约结算](../../src/cgimg/http_managed_usage.py) · [结果验证](../../src/cgimg/http_image_output.py)

## 分阶段测量

先用内存中的合成 fixture 测 formatter 改动前后实际解码次数、局部耗时和分配量。其他性能项先用单调时钟复用已有 progress 和诊断边界，补充缺失的开始及结束点。父子进程分别计算持续时间，避免跨进程时钟相减。用已有的安全关联 ID 对照各阶段。聚合标签限于路由、结果、格式、参考图数量或大小区间、尺寸区间和超分状态。

| 区间 | 起止点和用途 |
| --- | --- |
| 父进程入口 | 统计 multipart 验证时间、输入字节、参考图数量、实际 IPC 请求与响应字节。分开记录 admission 拒绝、开始派发及 `n` 张图完成情况。 |
| 账号和 worker 占用 | 在父进程分别记录本地 worker 预留至 `_active` 移除、托管 generation 取得租约至 `finish` 的处理完成。记录成功释放、保留待核实、撤销或超时。有保留租约时，从其持久化终态计算真实持有时间，避免用进程退出时间代替。 |
| 上游操作 | 既有 progress 边界区分参考图上传、准备、生成或轮询、结果下载。首次请求与已提交后继续轮询分别计算。 |
| 输出处理 | 区分 formatter、Base64 校验及 Pillow 解码、超分锁等待、锁内推理、静态图编码和 worker 返回结果。记录 `upscale` 省略、显式启用、显式关闭，以及按实际尺寸是否需要放大。结合账号持有时间判断是否影响可服务容量。 |

统计每档样本量、阶段 p50/p95 和容器峰值 RSS。离线分配量可用 `tracemalloc`，容器 RSS 单独测量并计入 Python 之外的 Pillow、ONNX 和子进程内存。超时、取消、未到达阶段、诊断缺失分别计数。阶段耗时保持单次记录，避免按瓦片或帧写日志。 [上游进度](../../src/cgimg/http_upstream.py) · [超分锁](../../src/cgimg/http_image_output.py) · [本地推理](../../src/cgimg/super_resolution.py)

## 已测基线与后续改动条件

以下来自 `ccfa838` 的 Mac ARM64 本地合成实验。Python 3.12.13、Pillow 12.2.0、ONNX Runtime 1.32.0。短耗时取少量重复的中位数，512→1024 为单次实际推理。数值用于判断优先级，线上请求占比和端到端收益仍需采样。

| 项目 | 本地证据 | 调整条件 |
| --- | --- | --- |
| HTTP 丢弃 URL 前的整图解码 | 8 MiB 输入单次无用解码约 14.9 ms，额外 Python 峰值 18.67 MiB。 | 首批实施。确定性验收为该阶段解码与写 URL 均为零，最终严格校验仍执行。 |
| 自动超分路径 | `upscale=None` 且显式 `WxH` 的合成请求即使父超分锁被占用，仍会进入派发，worker 会启用自动超分。512×512 放大至 1024×1024 实际运行 7.03 s。192×192 单瓦片约 568 ms，冷进程 ONNX 初始化约 103 ms。 | 首批按可靠性规格统一语义。用计时区分已达目标尺寸、缩小和确需放大。实际放大与锁等待在账号持有时间中占显著比例时，再评估准入策略。显式尺寸本身不足以断定需要推理。 |
| 编辑参考图 IPC | 两张 8 MiB 的合成传输载荷变为 21.33 MiB JSON。父侧序列化和 UTF-8 编码约 9.4 ms、额外 Python 峰值约 42.67 MiB。子侧解析及校验约 39.0 ms、21.34 MiB。样本只测数据传输形态，Pillow 解码另测。 | 如果多参考图或 `n>1` 常见，评估同请求复用 `n=1` 的序列化结果。确认为内存热点时，再评估内部只读 spool 或 FD 的生命周期，维持字节、像素限制及跨进程隔离。 |
| 静态 PNG 重编码 | 同一 1536×1024 合成照片的校验和全转换分别约 36.6 ms / 120.6 ms，渐变图分别约 3.3 ms / 9.1 ms。压缩等级从 6 调到 1 时，两个样本分别达到原体积的约 1.6 倍和 6.7 倍。 | 先测匹配格式、尺寸与方向时的重编码占比。原编码复用需要验证元数据、色彩、透明度和方向语义，压缩等级需同时评估输出字节和传输成本。 |
| 子进程开销 | 冷进程启动并导入 HTTP worker 依赖约 256 ms。 | 将其与真实上游等待、单张图传输及推理时间一起比较。保留当前一图一进程的账户隔离、撤销和超时终止语义。 |

## 实现验收

1. 在现有 `test_http_generate.py` 的 Base64 存储测试上扩充断言。对 formatter 阶段设置解码和存储观察点，输入有效条目、首尾空白、空条目、候选条目的修订提示词和空修订提示词。检查准确的 `created`、顺序、空 `url` 和提示词回退值。注入输出校验 spy，确认返回前仍会对有效条目走真实严格解码。随后单测空结果保留 message，有结果时 message 省略，以及非 Base64 分支调用原 formatter。
2. 用 `TestClient` 和假上游分别覆盖生图 JSON 与编辑 multipart 的有效静态图，验证托管和旧账号两条 worker 路径的结果体。再用空结果、文字回显、畸形 Base64、损坏图片和超分失败验证对外错误及脱敏诊断，并确认相同 hook 在成功、失败和生成器关闭异常后恢复。检查 CLI/MCP 原 formatter 仍能为需要 `url` 的路径调用原存储。
3. 复用 PNG/JPEG/WebP 和 GIF fixture，检查静态尺寸与 EXIF 方向、GIF 全帧和精确字节。覆盖校验上限、非完整动画与混合结果，维持已有的部分成功和未确认提交保护。性能数字用于前后对照，功能测试用调用次数、原始字节及响应字段验收。

在仓库根目录执行以下定向命令，使用本地 fixture 和现有开发依赖。

```bash
uv run --no-sync pytest -q tests/test_http_generate.py tests/test_http_generate_edit.py tests/test_http_api.py tests/test_http_edits.py
uv run --no-sync pytest -q tests/test_http_image_output.py tests/test_http_web_gif_stream.py tests/test_http_web_gif_download.py tests/test_http_web_models.py tests/test_http_rejected_stream.py
uv run --no-sync pytest -q tests/test_http_image_poll.py tests/test_http_dispatch_failures.py tests/test_http_managed_usage.py tests/test_generate_collect.py tests/test_vendor_contract.py
git diff --check
```

交付记录附合成输入的尺寸、字节和环境，以及同一输入的前后结果校验、解码次数、局部耗时与可复核的峰值内存。如果后续需要优化超分、IPC 或压缩，先记录相应阶段的瓶颈和使用比例，再单独验证相关资源和输出契约。
