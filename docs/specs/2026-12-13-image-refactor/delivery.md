# 步骤 3 · 图片与演示文稿交付

[返回开发总览](README.md) · 基线 `8d27e0b` · 图像处理、CLI 与 MCP 开发

**第二阶段已在本地开发、交叉复核并提交，尚未发布。** 本阶段保留 HTTP 响应结构、调度、耗时预算、进程隔离和第三方原文。下表记录基线反例及修复目标。

| 基线反例 | 修复后验收 |
|---|---|
| 仅含 8 字节签名的 PNG 被保存并计为 1 张 | 保存前失败，未创建该图片，也没有可返回的伪路径 |
| 同一嵌套 GIF 在常规解析有结果，迟到补查却为空 | 满足本次请求全部条件时，两条路径返回相同原件 |
| 风格化 PPT 跳过第 2 页后仍有成品，调用方只知道少一页 | 结果准确指出原始缺页号，保留实际页序 |
| 第一页即中止，旧 PPTX 仍在，CLI 退出 0 | 本次退出 1，明确没有新文件，原文件字节不变 |

## 2026-12-13 离线验收与发布边界

| 提交 | 实际验收结果 |
|---|---|
| `d625b04` | PNG 写入前校验等 55 项通过。复核发现空白 Base64 被计为成功，修复后缓存隔离与空数据专项 1 项通过 |
| `8e551a0` | GIF 原件、两处补查与编辑过滤等分组通过 119、42、25 项。复核发现嵌套引用影响静态图终态，限定到 GIF 后 35 项通过。静态图对照使用 PNG |
| `3f35674` | MCP 与演示文稿 35 项通过。通过三条工具入口读取序列化结果，重开实际 PPTX 校对图片顺序、原始页号和零页保护 |
| `98e87fc` | CLI 23 项通过，覆盖旧结果与新缺页信息。另用子进程执行已安装入口脚本，模拟生成和额度中止，三条命令部分交付均退出 0，零页均退出 1 并保留旧文件 |
| `87eb2d0` | [异常分支](../../../tests/test_deck_errors.py) 6 项在第一阶段和合并后的本地代码上均通过，覆盖空提示、品牌生成失败、风格化全部失败和组装异常 |

各组有重叠。使用临时目录、合成图片和本地替身，未跑全量测试或主动发起真实生图。下文保留分项设计与复测命令，均从仓库根目录执行。

[HTTP 容器](../../../Dockerfile#L16)不启动 MCP，也不提供演示文稿工具。`missing_slides` 属于[单独启动的 MCP 服务](../../../pyproject.toml#L22)。仓内没有发现拒绝此新增字段的解析器。外部严格校验字段的接收端尚未联调，发布 MCP 前需确认它们能同时读取新旧结果。CLI 使用者需同步处理零页退出码，避免自动重跑。

## 3.1 本地 PNG 在写入前完成验证

[收集输出](../../../src/cgimg/engine/generate.py#L43)由 `gen`、MCP `generate_image` 和三类生成式 PPT 共用。基线只凭文件签名决定直接写入。现在由[本地图片输出模块](../../../src/cgimg/engine/image_output.py)校验并独占写入，避免把未经验证的结果另存入缓存。保留原有返回类型、命名、顺序及 `n` 上限。[HTTP 图片转换](../../../src/cgimg/http_image_output.py#L69)保持原状。

1. 先替换成功样例中的伪 PNG。用 Pillow 在内存生成一张小图，覆盖[收集测试](../../../tests/test_generate_collect.py#L20)、[参考图模式](../../../tests/test_ref_modes.py#L43)和[模型选择](../../../tests/test_upstream_model.py#L58)中的模拟**输出**。[CLI 测试](../../../tests/test_cli.py#L12)也使用参考图模式夹具。保留用于验证输入透传的参考字节。
2. 在 `_collect_saved` 中先跳过空值，解码非空结果。对 PNG 检查含 CRC 的完整末尾 IEND 块，打开并执行 `verify()`，再以新的字节流重新打开并调用 `load()`。成功则保留原始 PNG 字节。继续将其他支持的格式转为 PNG，保留 CMYK 到 RGB 的处理。不要全局放宽截断图片检查。
3. 验证和转换完成后才独占创建目标文件。写入或关闭失败时，只清理本次成功创建但未写完的文件，保留同名旧文件。写入完成才追加路径。到达 `n` 后停止读流，继续保留已有的消息处理规则。
4. 将当前图片的解码、转换和本地保存错误明确传出，保留原始异常链。异常捕获范围限于处理单张结果的代码。三类 PPT 在通用生成失败处理前单独透传本地错误，沿用[超分异常的处理方式](../../../src/cgimg/branding/deck.py#L116)。本地错误不触发重新生成，也不转成额度耗尽或普通跳页。

**离线断言**　仅签名、缺末尾校验字节、数据块校验损坏、校验正确但像素流无法解码分别失败。最后一种样例重算损坏 IDAT 的 CRC，先证实 `verify()` 成功而 `load()` 失败。合法 RGBA 图逐字节相同，CMYK JPEG 保存为可解码的 PNG。先好后坏且 `n=2` 时抛错并保留首张，`n=1` 时只处理首张并正常返回。模拟写入失败和文件名碰撞，检查目录内容与旧文件。三类 PPT 均测本地损坏，断言不进入额度判断且只调用一次生成函数。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_generate_collect.py tests/test_ref_modes.py tests/test_upstream_model.py tests/test_cli.py::test_gen_cli_reference_and_options_reach_engine tests/test_styled_deck.py
```

## 3.2 常规 GIF 解析与迟到补查共用原件规则

[常规解析](../../../src/cgimg/http_web_gif.py#L42)在流事件和完整结果记录中都调用 `gif_asset_ids`。[迟到补查](../../../src/cgimg/http_image_recovery.py#L62)经过 [recovery_image_ids](../../../src/cgimg/http_image_poll.py#L212)，基线只从外层读取指针。现在 GIF 补查与常规解析共用原件选择规则。补查只读取原任务的结果，不能延长原预算或再次生成。

1. 以[现有消息夹具](../../../tests/test_http_web_gif.py#L13)构造扁平和嵌套消息。用同一消息分别走流事件、完整记录和补查。仅补查样例要求本次输入、结果与当前节点的父链、节点及消息标识一致，含正确接收方。常规提取器遍历消息集合，两条路径共同验证原件选择与顺序，单独对补查验证当前轮次和旁支排除。用两种资源标识分别断言 `(["gif-original"], [])` 和 `([], ["gif-original"])`，保留顺序并去重。
2. 在 GIF 补查时显式传递本次输出格式。复用 `gif_asset_ids` 选取候选，继续要求 GIF 类型、完成状态和生成高度符合既有规则。原件指针优先取非空外层值，缺失时才读内层，拒收预览图、变速副本、水印和不完整片段。禁止递归搜集全部指针。静态请求继续走原有判定。
3. 在补查中保留[当前轮次关联及终止判断](../../../src/cgimg/http_image_poll.py#L195)，再按角色、接收方和输出资格过滤。排除上传参考图、输入节点、历史及旁支已有的资源，排除集合也要识别嵌套指针。输入可能没有 GIF 类型或完成标识，不能只用合格 GIF 结果建立排除集合。缺少关联、仅有预览或未完成时没有可交付候选，沿用原等待、超时与错误分类。
4. 区分“出现过图片引用”和“可交付 GIF”。通用 `_asset_pointers` 还用于[轮询记录](../../../src/cgimg/http_poll_trace.py#L94)和[提前终止判断](../../../src/cgimg/http_turn_failure.py#L34)。若扩展通用函数，补测嵌套引用不会被误判为无图终态，保持候选数与最终接受数的区别。
5. [生成入口](../../../src/cgimg/http_generate.py#L48)中[编辑过滤](../../../src/cgimg/http_web_edit.py#L80)和 [GIF 解析](../../../src/cgimg/http_web_gif.py#L118)都会替换 `_extract_image_tool_records`。基线后安装的 GIF 解析会覆盖编辑过滤。现在先安装 GIF 解析，编辑层包装它的解析结果，退出时逆序恢复。保持钩子有效至输出流关闭。通过实际生成入口测组合行为，避免只在两个独立上下文各测一次。

| 离线输入 | 通过条件 |
|---|---|
| 外层和内层指针不同，原件重复出现 | 两条解析路径都只取外层原件一次，消息内容未改变 |
| 补查时参考图回显、旁支同名、进行中记录与有效结果混合 | 仅交付本次完成的原件。移除有效结果后不交付任何图片。另测错误轮次及明确终止错误 |
| 编辑加 GIF，先只有参考图，后收到两帧动画 | 用本身符合 GIF 条件的输入回显，直接断言编辑过滤后的提取结果已剔除它，不能因回显提前完成。验证原始字节、帧数、时长、循环以及流式响应的实际尺寸。对截断或单帧结果沿用图片验证失败 |
| 正常结束、提前得到结果、解析抛错、流关闭抛错 | 退出后恢复记录提取、事件更新、解析、下载和编辑钩子的原函数。再执行一次静态样例，结果与基线相同。清理不能覆盖首发错误或丢掉已验证的结果 |

将组合用例放入 [test_http_generate.py](../../../tests/test_http_generate.py#L357)，名称含 `gif`。覆盖[普通迟到](../../../src/cgimg/http_upstream.py#L207)和[轮询超时](../../../src/cgimg/http_upstream.py#L221)两处传入的格式，避免仅在测试中替换整个输出流。通用引用判断有变更时再执行最后一条。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_web_gif.py tests/test_http_image_poll.py tests/test_http_web_gif_stream.py tests/test_http_managed_result_recovery.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_generate.py tests/test_http_generate_edit_upload.py tests/test_http_image_output.py tests/test_http_recovery_deadline.py -k 'gif or animation or poll_records or input_only or recovery_budget or uploaded_reference_ids or direct_retry_poll or stream_cleanup or every_frame or managed_image_validation_keeps_original_exception'
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_poll_trace.py tests/test_http_turn_failure.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_http_turn_failure.py tests/test_http_poll_trace.py tests/test_http_image_quota.py tests/test_http_web_gif_stream.py tests/test_http_managed_result_recovery.py -k 'nested_reference_only or quota_notice_requires or gif_recovery or gif_original_matches or gif_recovery_only or ambiguous_snapshot'
```

## 3.3 三类 PPT 统一报告原始缺页号

[普通](../../../src/cgimg/engine/decks.py#L44)、[品牌和风格化](../../../src/cgimg/branding/deck.py#L25)都调用 [finish_deck](../../../src/cgimg/engine/decks.py#L22)。由它统一计算结果，[MCP 三个工具](../../../src/cgimg/server.py#L90)直接返回。单独组装已有图片的 `ppt` 与 `build_pptx` 维持原约定。

1. 按输入顺序保留成功项的原始页号和路径。页号从 1 开始，普通版重命名完成、品牌版叠标完成、风格化版获得有效图片后才登记。沿用旧文件名，不能从文件名推断页号。风格化版普通生成失败仍最多尝试 3 次，跳过后可继续，遇到额度中止立即结束。
2. 由成功页号求 `1..total` 范围内的升序补集，作为新增的 `missing_slides`。仅将成功图片按原顺序交给 [PPTX 组装](../../../src/cgimg/ppt/builder.py#L24)，不插空白页。保持 `path`、`image_paths`、`incomplete`、`generated`、`total`、`reset_at` 和已有的 `brand_colors`。满足 `generated == len(image_paths)`、`generated + len(missing_slides) == total`、`incomplete == bool(missing_slides)`。
3. 零页受控中止返回 `path=null` 和空图片列表，不调用组装器。普通和品牌版的非额度失败、风格化版非额度全部失败、本地处理失败及组装失败仍抛错。空提示列表沿用输入错误。零页保护仅针对未调用组装器的分支。

| 输入 A、B、C、D | 实际 PPTX 页序 | missing_slides | CLI 退出码 |
|---|---|---|---|
| 全部完成 | A、B、C、D | `[]` | 0 |
| 第三页额度中止 | A、B | `[3,4]` | 0 |
| 风格化版仅 B 跳过 | A、C、D | `[2]` | 0 |
| 风格化版 B 跳过，C 完成，D 额度中止 | A、C | `[2,4]` | 0 |
| 第一页额度中止 | 本次无文件 | `[1,2,3,4]` | 1 |

**验收**　给 A 至 D 使用不同颜色的小图，复用[风格化 PPT 测试](../../../tests/test_styled_deck.py#L12)使用真实组装器，以 `Presentation` 重开实际文件并核对页数和嵌入图片。三类工具均测完整、部分和零页，风格化版加测两个中间缺页场景。用 [MCP 入口](../../../tests/test_server.py#L83)调用 `server.mcp.call_tool` 核对序列化结果。零页时分别预置同名旧文件和空目录。对只有跳页的结果检查 `reset_at` 为空。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_deck_partial.py tests/test_styled_deck.py tests/test_branding.py tests/test_server.py -k 'deck or mcp_generation_options'
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_deck_errors.py
```

## 3.4 CLI 退出码与兼容发布

[三个命令](../../../src/cgimg/cli.py#L60)共用 `_print_deck`，基线打印后都返回 0。现在共享函数依据本次结果中的 `path` 返回退出码，兼容仅有 `path` 与 `image_paths` 的旧样例，`deck`、`branded`、`styled` 直接返回该值。成功写入时保留标准输出中的路径、品牌色与图片顺序。部分交付在标准错误显示已交付数、总数、缺页号和可用的重置时间。零页时标准错误明确提示本次未写入 PPTX，标准输出不打印旧文件路径。禁止用目标文件是否存在判断成功。

在 [CLI 测试](../../../tests/test_cli.py#L95)中参数化三条命令，检查上表适用行的退出码、标准输出与标准错误。新增用例名包含 `deck`，保留既有参数透传测试。零页时同时断言旧文件原样保留或目标仍不存在。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_cli.py -k deck
```

- **发布顺序**　实现时同步更新 [工具说明](../../../src/cgimg/server.py#L90)、[仓库工具表](../../../AGENTS.md#L24)和[使用文档](../../../README.md#L105)。先让严格校验字段的接收端接受可选 `missing_slides`，再启用返回。缺少字段表示旧版无法确定缺页位置。单独公告 CLI 零页由 0 改为 1，提醒自动化脚本保留现有产物、按本次结果判断，避免因非零退出自动重跑。
- **独立回退**　先撤回依赖新字段的 CLI 输出或保留字段缺失兼容，再撤回 MCP 字段。退回旧 CLI 后脚本仍须核对本次是否输出新路径。GIF 回退按[服务排空约定](../../../deploy/README.md#L320)处理，确认在途响应结束后恢复旧版。PNG 验证回退后，对存量输出独立复核可解码性。保留已生成的图片与演示文稿，不自动重放原请求。
