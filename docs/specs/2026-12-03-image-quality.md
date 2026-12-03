# 生图质量与参数语义开发规格

实现顺序为参考意图、尺寸契约、参数说明与研究对照。以 `ccfa838` 为历史基线，按当前工作树中的 CLI/MCP 超分、HTTP 静态图适配和生成诊断编写。沿用现有命令、MCP 工具和 HTTP 字段，新增逻辑在本仓适配层完成。用本地样图和模拟上游验收代码行为，研究矩阵用于后续评价真实成片。

## 参考图和各入口

普通风格参考只借鉴色彩、构图、光影等视觉特征。当前 `ref_mode=style` 的后缀无条件要求创建幻灯片，普通商品图和照片也会读到该指令。让内部 `ref_suffix` 根据幻灯片意图选泛用或幻灯片文案。普通单图可复用 `style=slide/fintech` 表达幻灯片意图。`styled_deck` 已在逐页派发前使用幻灯片风格的增强流程，继续以 `enhance=False` 和默认布局样式调用生成。由其传入仅供内部使用的幻灯片参考标志，再由生成引擎将标志交给 `ref_suffix`。这个标志只影响参考后缀，附图与后缀各一次，文本增强与离线模板的调用次数也分别断言。保留公开 `RefMode`、`Style` 及其别名。 [参考模式](../../src/cgimg/engine/ref_modes.py) · [生成流程](../../src/cgimg/engine/generate.py) · [品牌及参考幻灯片](../../src/cgimg/branding/deck.py)

| CLI / MCP 入口 | 预期行为 |
| --- | --- |
| `gen` / `generate_image`，无参考图 | 保留默认 `style=auto`、`enhance=True`、`thinking=auto`。传了 `ref_mode=render` 但无参考图时，仍走普通提示词路径。请求不带附件或参考后缀。 |
| `gen` / `generate_image`，`ref_mode=style` | 上传参考文件一次。`style=auto` 的后缀只写普通新图，`slide/fintech` 的后缀明确为新幻灯片。两种后缀都要求借鉴风格，保留用户给的新内容。 |
| `gen` / `generate_image`，`logo/asset` | 别名同义，使用原参考文件及 Logo 指令。单图模式由模型合成，产品文案将“原样使用”描述为目标，像素级验收走现有品牌叠加。 |
| `gen` / `generate_image`，`render/restyle/architecture` | 仅有附件才进入此模式。原提示词保留在参考约束前，跳过文本增强和布局模板，附加一次结构及镜头约束。对建筑样例核对楼层、门窗、体量和相机位置。 |
| `deck` / `generate_slide_deck` | 默认 `style=slide`、`thinking=max`，逐页传递提示词、尺寸、配置和超分选项。保留页序、实际生成数、PPTX 加工及既有部分交付信息。 |
| `branded` / `branded_deck` | 用现有调色、留白和 `overlay_logo`。生成图完成尺寸处理后再叠加原 Logo，核对叠加位置、宽高比例、透明度和字形。 |
| `styled` / `styled_deck` | 逐页复用参考图、配色和现有幻灯片增强。最终请求包含一次附件、一次幻灯片参考后缀，且布局处理只发生一次。核对已生成页顺序及部分交付。 |
| `ppt` / `build_pptx` | 直接用给定图片组装，继续按输入顺序排版。PPTX 支持 `16:9`、`1:1`、`3:4`、`9:16`。三类生成 deck 的文档与仅组装工具使用这张支持表。[PPTX 画布](../../src/cgimg/ppt/builder.py) |
| HTTP `/v1/images/generations` / `/v1/images/edits` | 静态图生成使用传入的 `prompt`，编辑还按上传顺序传递经核验的 1–8 张参考图。GIF 沿用现有动画提示。多参考示例用提示词指明“图 1 为商品主体，图 2 仅提供色彩和光影”。接口能力以现有模型及上传约束为准。 |

开发时验证空参考值和缺失文件。普通 `style`、显式幻灯片 `style`、Logo 和建筑各断言最终提示词与附件。保留现有文件校验与 HTTP multipart 字节、像素、格式、动图边界。复用文本模板、已有品牌合成和现有请求级配置恢复，避免把 CLI 文件路径规则引入 HTTP。 [CLI 入口](../../src/cgimg/cli.py) · [MCP 入口](../../src/cgimg/server.py) · [编辑校验](../../src/cgimg/http_edits.py)

## 提示词增强、模型与画质

`enhance=True` 的普通短提示词当前通过文本模型扩写。长普通提示词满足现有规则时原样使用，幻灯片和品牌仍可触发增强。`--no-enhance` 或 MCP `enhance=False` 用于关闭文本扩写。幻灯片或品牌仍可使用确定性布局模板。为固定文案提供一个简短例子，清楚标出必须保留的原文、数字、商品型号和禁止出现的元素。先保留已有增强默认值，以测试证明关闭增强时没有文本调用。布局模板保留原文。增强返回过短或失败时走现有回退，原提示词及现有品牌约束仍可用于生成。自由改写后的文字保真度用研究样本测量。 [增强与回退](../../src/cgimg/engine/enhance.py) · [生成入口](../../src/cgimg/engine/generate.py)

| 参数 | 帮助文案与开发验收 |
| --- | --- |
| CLI/MCP `thinking` | `auto/standard/extended/max` 控制生图前推理。单图默认 `auto`，三类生图 deck 默认 `max`。检查请求级覆盖与失败后恢复。用对照数据验证文字保真和耗时。 |
| HTTP `quality` | `standard` 归一为 `auto`，`max` 归一为 `high`。现有驱动用文本提示表达质量，HTTP 推理等级沿用 `auto`。用已有请求模拟验证字段，不用该值承诺底图分辨率或细节增益。 |
| `model` | CLI/MCP 是网页编排模型。HTTP 的新图像型号按已有映射传递，兼容型号 `gpt-image-2` 保留其配置路径。记录实际请求型号，底层绘图版本仅在有可验证标识时报告。 |

用现有 mock 检查质量文本、默认努力程度及配置恢复。同一实验只改变 `thinking`、`enhance`、`quality` 或 `model` 中的一个变量。 [推理钩子](../../src/cgimg/engine/image_thinking.py) · [画质归一](../../src/cgimg/http_image_validation.py) · [HTTP 生成](../../src/cgimg/http_generate.py) · [已知模型证据](../web-image-models-20261129.md)

## 构图、像素尺寸和输出

将尺寸说明拆为网页构图、交付画布和实际超分三个环节。比例决定上游构图。HTTP 显式 `WxH` 表示静态交付画布，CLI/MCP 的 `WxH` 用于选择网页构图。超分只负责放大源图。`1:1` 等比例输入沿用网页预设及原生像素。HTTP `size=auto` 沿现有兼容规则映射到 `1:1`。用户指定 `2048x1024` 时，先用已有 `web_aspect` 选最接近的构图，再等比适配到 2048×1024，超出构图比例的剩余空间按现有补边规则处理。交付中的图像格式应与扩展名一致。 [尺寸解析](../../src/cgimg/sizes.py) · [网页构图选择](../../src/cgimg/engine/image_aspect.py) · [输出验证和适配](../../src/cgimg/http_image_output.py)

- HTTP 生成与编辑共用现有静态适配规则。保留原生比例、内存与像素边界。保留 2.6 GIF 原始多帧结果和帧数、帧时长验证。
- 首批把 CLI/MCP 的原生像素语义写入帮助和样例，沿用工作树现有 `--upscale` / `upscale=True` 的双倍原生宽高与失败保留原图行为。统一 CLI/MCP 与 HTTP 最终像素尺寸会改变现有调用结果，独立评估兼容性后再排期。
- 用带方向元数据的 JPEG、透明 PNG 和非标准比例样图做离线断言。HTTP 核对实际宽高、等比缩放、透明或白色补边及输出格式。CLI/MCP 核对原生像素、启用超分后的宽高及失败恢复。品牌 Logo 在生成图处理完成后叠加，PPTX 继续使用成片。 [现有 CLI 超分](../../src/cgimg/upscale_file.py) · [现有输出测试](../../tests/test_http_image_output.py)

## 学习对照矩阵

每组固定提示词、输入图、画布、型号及输出处理，只改变表中对应变量。用同一批本地有权使用的输入图。先通过小批量探索记录样本数和失败数，再据结果安排更大的验证。保留原始图和最终图，匿名交错摆放供盲评。未获得图片的样本计入失败，并保留请求阶段、耗时和输出错误类别。

| 案例 | 单变量对比 | 核对项 |
| --- | --- | --- |
| 商品图风格参考 | 当前模板与普通图片参考后缀 | 是否误成幻灯片，主体和构图是否符合提示词，是否复制参考字样。 |
| 固定标语海报及越南文幻灯片 | `enhance=True/False`。另组固定增强状态，比较 `thinking=auto/max` | OCR 字符错误率，包括重音、标点和数字，人工复核文本及排版，首稿可用比例和总耗时中位数。 |
| 品牌幻灯片与建筑改色 | 品牌模式核对 Logo；建筑模式固定结构只要求改材质 | Logo 叠加的像素区与缩放后的原 Logo 对照。建筑人工对照门窗、楼层、体量和视角，统计结构遗漏。 |
| 非标准比例商品横幅 | 固定源图比较画布适配和超分，另组比较 `quality=auto/high` | 原生及最终尺寸、补边比例、缩放引入的文字和边缘变化、后处理耗时。 |
| 模型研究 | 同一入口固定其余变量，仅更换一个现有 `model` 值 | 记录实际发出的型号，比较首稿可用比例、失败数和耗时。历史单样本可用于验收连通性。 |

## 实施顺序与完成条件

1. 生成维护者提交参考后缀意图与示例。QA 捕获每个 CLI/MCP 生图入口传给引擎的参数和最终请求，覆盖上表和现有目录边界。
2. 图像处理维护者和 QA 核对不同入口的尺寸行为。验收覆盖格式差异、原图保留、Logo 后合成及 HTTP/GIF 兼容。
3. 文档维护者同步现有入口帮助、README 和 HTTP 参数说明。QA 核对所有示例和对应开关。研究结果与开发回归分别记录，报告实测样本数和缺失项。

从本仓根目录运行与实际改动对应的组。新用例追加到已有文件。编码验收使用本地样图和模拟请求。以下命令是实施后的复验入口。

```sh
uv run --no-sync pytest -q tests/test_ref_modes.py tests/test_styled_deck.py tests/test_deck_partial.py tests/test_cli.py tests/test_thinking_defaults.py tests/test_server.py
uv run --no-sync pytest -q tests/test_sizes.py tests/test_http_image_output.py tests/test_http_upscale.py tests/test_upscale_cli.py tests/test_ppt_builder.py tests/test_branding.py
uv run --no-sync pytest -q tests/test_enhance.py tests/test_image_thinking.py tests/test_upstream_model.py tests/test_http_web_models.py tests/test_http_generate.py tests/test_http_edits.py tests/test_http_api.py
```
