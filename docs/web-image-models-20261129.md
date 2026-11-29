# 网页 Image 2.5 / 2.6 接入与验收

实现完成，按正式型号透传并验证真实图片 / GIF。所有请求继续使用 ChatGPT 网页
conversation 流程。生产发布结果以对应提交及发布记录为准。

## 请求与输出行为

- `gpt-image-2` 保留已有网页驱动配置。
- 2.5 Flare / Sunburst、两个 2026-09-08 快照、2.6 Flare / Sunburst 均按请求
  名称原样设置 `/backend-api/f/conversation/prepare` 和 `/backend-api/f/conversation`
  的 `model`，不调用 Codex 生图接口。内部 vendor 路由标记仍为 Image 2，防止被当成文字请求。
- 复用既有请求级 `use_upstream_model`，单任务进程内恢复配置；托管刷新、租约、
  一次提交、401 恢复观测和账号选择继续复用。
- 输出支持 PNG / JPEG / WebP；2.6 另支持 GIF。动画指令通过网页提示交给绘图工具；
  显式帧数 / 时长在实际文件上逐帧核对，不符合则报错，不拼接静态图片伪造动画。
- GIF 原件由 `image_asset_pointer` 的 `mime_type=image/gif` 识别；排除 PNG
  spritesheet、速度变体与未完成产物。SSE 与轮询共用解析，兼容随机工具名。
- 动画原字节返回，保留 duration、loop、disposal。文件最多 64 MiB，2–64 帧，
  单帧最多 20 MP，累计最多 160 MP。流式下载在读取时限额。
- 帧时长可省略；显式值为 10–655350 ms、10 ms 的倍数，与 GIF 精度一致。
- 关闭拒绝的流式响应失败时，仍记录已确认的 401 / 429 / 官方终态，避免破坏恢复闭环。

网页没有提供独立可验证的底层绘图版本标识。本实现保证正式请求名称原样透传，
不把会话 `model_slug` 的回显当作底层版本证明。验收遵循用户最终要求：正常正式
型号能跑通，2.6 能返回真实 GIF。未修改 VERBATIM vendor、AUTH 或 Sub2 应用源码。

## 协议证据

2026-11-29 使用一个既有 Free 账号建立独立 ChatGPT 网页会话：页面明确显示免费版，
图像页提供 Anime reaction GIF 模板。实际绘图工具参数包含：

```json
{"animation":{"rows":3,"columns":3,"frame_count":9,"frame_duration_ms":110}}
```

返回 GIF 原件与 PNG spritesheet 分离，位于
`content.parts[].metadata.generation.animation/spritesheet`。
原件 439×388、78467 字节、9 帧、每帧 110 ms、无限循环；逐帧完整解码通过。
脱敏结构保存于 `tests/fixtures/web_gif_result.json`。独立浏览器会话已退出登录并清理。

对应官方前端来源：

- `https://chatgpt.com/cdn/assets/617936.255fdc1f7b.js`，模块 `ccwJ`：原件与动画元数据。
- `https://chatgpt.com/cdn/assets/646436.68ab2e901b.js`：网页请求构造与图片设置。

## 候选代码真实验收

在 sys1 原容器中，以临时目录加载候选模块，使用既有托管 Free 账号及正式租约执行。
未替换运行中的服务；每次只提交一次，成功后按现有逻辑扣减额度提示并释放租约。
两次实际网页请求均记录到相同的正式型号，以下表格只记录无凭据的结果摘要。

| 请求型号 | 输出 | 实际结果 | 耗时 |
| --- | --- | --- | --- |
| gpt-image-2.5-flare | PNG | 1254×1254，524906 字节 | 17.27 s |
| gpt-image-2.5-sunburst | PNG | 1254×1254，658506 字节 | 15.67 s |
| gpt-image-2.5-flare-2026-09-08 | PNG | 1254×1254，574470 字节 | 15.52 s |
| gpt-image-2.5-sunburst-2026-09-08 | PNG | 1254×1254，565352 字节 | 15.40 s |
| gpt-image-2.6-flare | GIF | 410×410，9 帧，每帧 110 ms，78441 字节 | 25.36 s |
| gpt-image-2.6-sunburst | GIF | 410×410，9 帧，每帧 110 ms，91024 字节 | 23.11 s |

## 定向检查

以下命令均在生图仓库运行，测试模拟网络，不消耗真实账号额度：

```sh
.venv/bin/pytest -q tests/test_http_api.py tests/test_http_generate.py tests/test_http_dispatch.py
# 83 passed
.venv/bin/pytest -q tests/test_http_image_output.py tests/test_http_web_gif.py tests/test_http_web_gif_stream.py tests/test_http_web_gif_download.py
# 63 passed（下载错误关闭回归增加之前）
.venv/bin/pytest -q tests/test_http_web_gif_download.py
# 15 passed（包括新增 6 项下载关闭回归）
uv run --no-sync pytest tests/test_http_web_models.py -q
# 18 passed
.venv/bin/pytest -q tests/test_http_rejected_stream.py
# 12 passed
.venv/bin/pytest -q tests/test_http_managed.py -k 'typed_401 or submission_attempt or curl_verbs'
# 6 passed，5 deselected
git diff --check
# passed
```

共 188 个不同定向用例通过。全量套件未运行。FastAPI 测试存在既有 Starlette/httpx
弃用警告，不影响通过结果。独立审查发现的流关闭异常丢失上游错误证据问题已修复并回归。
