# Sub2API 内网图片上游

上游来源：`vuhai2002/chatgpt-web-image`，原始提交
`966aa87f3cf9d6263a25b963fed48f2a78683bd3`。
内网 HTTP 入口独立于 CLI 和 stdio MCP。默认部署通过共享 Docker 网络访问。参见[工程入口](#工程入口)。
学习和自测可先用合成输入跑通私网协议，再按需要检查容器与网关。[定向验证](#定向验证)

## Sub2API 配置

在图片分组新增账号，导入 ChatGPT 账号完成后再启用：

| 字段 | 值 |
| --- | --- |
| 名称 | `chatgpt-web-image` |
| 平台 / 类型 | OpenAI / API Key（内部值 `apikey`） |
| Base URL | `http://kkai-chatgpt-web-image:8080/v2`（按服务在共享网络中的实际名称调整） |
| API Key | 部署目录下 `secrets/api-key` 的文件内容 |
| 并发 | `128`（与服务 `CGIMG_MAX_CONCURRENCY` 一致） |
| 模型映射 / 白名单 | `GET /v2/models` 返回的正式型号按同名映射；包含 Image 2、2.5、2.6 |
| 透传 / 账号代理 | 关闭 / 不设置代理（服务同机内网） |
| 分组 | 选择启用图片生成的目标 OpenAI 分组 |

独立 API Key 是网关访问密钥，不是 ChatGPT access token。用自己的终端读取：

```sh
ssh deploy-host.example 'cd /opt/chatgpt-web-image && sudo cat secrets/api-key'
```

图服内部 HTTP 提供 `GET /v2/models`、`POST /v2/images/generations` 和 `POST /v2/images/edits`，均需要 Bearer Key。旧私网 `/v1` 路由返回 404，当前镜像无需 `CGIMG_ENABLE_IMAGE_API_V1` 或 `CGIMG_ENABLE_IMAGE_API_V2`。客户端通过 Sub2API 使用公开的 `/v1`。
下文直连示例中的 `IMAGE_API_BASE` 只填图服地址，例如 `http://kkai-chatgpt-web-image:8080`。示例已在路径中带 `/v2`，Sub2API 配置表里的 Base URL 则需要带 `/v2`。
生成参数：`prompt`、`n=1..4`、`size=auto/比例/WxH`、
`quality` 支持 `auto`、`low`、`medium`、`high`。所有型号的生成和编辑都接受别名
`standard`（按 `auto` 处理）和 `max`（按 `high` 处理）。
`quality` 通过提示词表达画质偏好。HTTP 生图推理等级沿用 `auto`，静态输出画布由 `size` 决定。
`response_format` 可省略或传 `b64_json`。省略 `stream` 或传 `false` 时，从 JSON 的
`data[].b64_json` 读取图片。生成和编辑均可传 `stream=true` 接收 SSE 完成事件。
`output_format` 默认 `png`，也支持 `jpeg`、`webp`。
2.6 还支持 `output_format=gif`，返回真实多帧 GIF 原件。

| `model` | 生成路径 |
| --- | --- |
| `gpt-image-2`（默认） | 原网页 conversation 路径，保留现有驱动配置 |
| `gpt-image-2.5-flare` / `gpt-image-2.5-sunburst` | 正式名称原样传入两次网页请求 |
| `gpt-image-2.5-flare-2026-09-08` / `gpt-image-2.5-sunburst-2026-09-08` | 快照名称原样传入两次网页请求 |
| `gpt-image-2.6-flare` / `gpt-image-2.6-sunburst` | 同一网页流程，支持静态图片与 GIF |

所有型号均使用 `/backend-api/f/conversation/prepare` 和
`/backend-api/f/conversation`，沿用网页托管凭据、租约、一次提交保护和 401 复活观测。
内部使用 vendor 已知的图片路由；对新型号，两次网络请求的 `model` 原样传入调用方
选择的正式名称，不改成 `auto`，也不进入 Codex 生图端点。
网页未提供独立可验证的底层绘图版本标识；这里保证请求型号透传，验收实际图像和动画文件。
详见[本次验证记录](../docs/web-image-models-20261129.md)。

GIF 请求：

```json
{"model":"gpt-image-2.6-flare","prompt":"A ball moving left to right","output_format":"gif","frame_count":9,"frame_duration_ms":110}
```

帧数和帧时长可省略，填写时只用于 GIF。帧时长为 10–655350ms，必须是 10ms 的倍数，
与 GIF 格式精度一致。动画要求通过网页提示传递给绘图工具；返回文件逐帧核对显式帧数
和时长，不满足时返回 502，不把静态图拼成动画。适配器本地限制为 2–64 帧、
每帧至多 20MP、累计至多 160MP、图像文件至多 64MiB；这些不是上游额度说明。
GIF 输出校验会验证完整帧数据，保留原始动画字节、循环和帧时长，拒绝静态或截断结果。

### HTTP 尺寸预设

文生图的 JSON 和参考图编辑的 multipart 表单都可以直接传比例，例如
`{"prompt":"A red bicycle","size":"4:5"}`。下表的比例会解析成对应的宽高，静态图按表交付。

| 横向 `size` | 输出尺寸 | 竖向 `size` | 输出尺寸 |
| --- | --- | --- | --- |
| `5:4` | 2000×1600 | `4:5` | 1600×2000 |
| `7:5` | 2240×1600 | `5:7` | 1600×2240 |
| `16:10` 或 `8:5` | 2048×1280 | `10:16` 或 `5:8` | 1280×2048 |
| `2:1` | 2048×1024 | `1:2` | 1024×2048 |
| `21:9` 或 `7:3` | 2016×864 | `9:21` 或 `3:7` | 864×2016 |
| `5:2` | 2400×960 | `2:5` | 960×2400 |
| `3:1` | 2016×672 | `1:3` | 672×2016 |

预设的宽高均为 16 的倍数。需要其他像素尺寸或 4K 时，直接传 `WxH`。

网关使用的网页比例为 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`16:9`。
默认尺寸和 `auto` 使用 `1:1`。匹配这七种比例的静态图使用网页比例参数。
表中的预设和其他比例的静态 `WxH` 通过提示词传递目标宽高比。
上游返回同一比例时，网关保留完整构图，只在像素尺寸不同时等比缩放。
上游返回其他比例时，网关等比缩放、居中裁剪，铺满交付尺寸。原生细节取决于网页返回的图片。
GIF 使用最接近的网页比例，交付像素以原始动画为准。

静态文生图和参考图编辑指定表中预设或 `WxH` 后，1K/2K 默认使用 Lanczos 等比缩放。
总像素不超过 `2048×2048` 均走这条快速路径，包括 `2560×1440` 和 `1536×2048`。
总像素超过该门槛的高清尺寸，网关才会根据网页实际返回的图片判断是否做 AI 超分。
例如 `{"prompt":"A red bicycle","size":"3840x2160"}` 请求横版 4K，
`2160x3840` 请求竖版 4K。内容需要等比放大时使用 Real-ESRGAN，然后交付精确尺寸；
原图宽高均满足目标尺寸时直接裁剪或缩小。
省略尺寸、使用 `auto` 或直接传七种网页比例之一时，默认交付网页原生尺寸。
显式 `upscale=true` 可将没有目标像素尺寸的静态图宽高各放大 2 倍；
`upscale=false` 可为单次请求关闭 AI 超分。编辑请求用同名 multipart 表单字段。
GIF 保留原始动画，显式请求 GIF 超分返回 400。
普通缩放保持目标像素和构图，不会恢复源图中不存在的细节。

参考图编辑使用 `multipart/form-data`，传入 `model`、`prompt` 及 1–8 个 `image` 或
`image[]` 文件，按上传顺序交给网页绘图工具。参考图支持静态 PNG、JPEG 和 WebP，
单图上限 32 MiB，合计上限 64 MiB。

在提示词中按上传顺序给每张参考图分配用途。以下请求让绘图工具保留第一张图的商品，
并借用第二张图的色彩和光影。

```sh
curl "$IMAGE_API_BASE/v2/images/edits" \
  -H "Authorization: Bearer $IMAGE_API_KEY" \
  -F 'model=gpt-image-2' \
  -F 'prompt=图 1 为商品主体，图 2 仅提供色彩和光影。请生成一张商品海报。' \
  -F 'image[]=@product.png' \
  -F 'image[]=@lighting.png'
```

**通过 SSE 接收成图**

JSON 请求使用布尔值 `true`，编辑表单使用文本 `true`。直连请求示例：

```sh
curl -N "$IMAGE_API_BASE/v2/images/generations" \
  -H "Authorization: Bearer $IMAGE_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-image-2","prompt":"A red bicycle","stream":true}'

curl -N "$IMAGE_API_BASE/v2/images/edits" \
  -H "Authorization: Bearer $IMAGE_API_KEY" \
  -F 'prompt=把车身改成蓝色' -F 'image[]=@bicycle.png' -F 'stream=true'
```

生成返回 `image_generation.completed`，编辑返回 `image_edit.completed`。每个事件的
`data` 行含一张完整图片的 `b64_json`、实际 `size`、`output_format` 和 Unix 秒 `created_at`，
直连时，结束前会收到 `image_batch.completed`，最后一条为 `data: [DONE]`。客户端应按 SSE 空行组装事件，一个网络数据块可能只含部分图片。
当前只提供最终成图，`partial_images` 可省略或传 0，正数返回 400。

图服在本批生成结束并确认有成图后才发送响应头，等待期间没有图服心跳。
调用方和代理的响应头等待时限应覆盖约定的生图时长，整次请求另留图片传输时间。
直连调用先检查 HTTP 状态，出错时读取 JSON 错误；流中断时不要自动重提交同一笔生成。
多图按实际成图数量发送完成事件。经 Sub2API 的多图请求走现有批量 JSON 路径，
由外层网关决定最终的事件格式。

目前不支持遮罩、远程参考图 URL、URL 输出、文字接口或异步 `/images/batches`。
未知参数返回 400。可以并发提交单张请求，首次派发的等待时间由 `CGIMG_ADMISSION_WAIT_SECS` 控制。
`n=4` 拆成四个单张任务，默认逐张派发，已经开始的批次可在请求期限内等待本地在跑的任务释放容量。
连接保持时，批次提前停止会返回已经成功生成的图片，以实际 `data` 数组长度为准。
图服收到断连信号后结束容量等待并停止派发剩余批次。已派发任务仍按原流程完成收尾。经网关访问时，图服须收到网关转发的断连信号。
不编造 token usage。托管任务提交后，查询同一任务结果遇到符合条件的瞬时故障时，
适配器在原截止时间内最多重试一次该查询。若事件流达到硬超时，另按下文的 3 秒预算补查原会话。
两条恢复路径均禁止再次提交生图。

SQLite 记录已出图用量和提交后结算时，进入事务前最多等锁 500 毫秒，事务内容与提交不会重放。
领取前或已确认未提交的锁冲突可返回 `429 server_busy`。已提交、状态不明或同批存在其他未确认失败时，
锁冲突且无可交付图片会返回 `503 account_store_unavailable`，不带 `Retry-After`。此时不要自动重提。
结算异常可查 `image_worker_timing.outcome=settlement_failed`，已扣用量与最终交付须分开核对。

编辑接口的参考图校验保持单槽，最多等待 250 毫秒，等待人数上限为并发槽数和 8 中较小者。
等位计入整单期限，获准后的 `image_edit_upload_timing.wait_ms` 单列等位耗时。队列满或等位超时返回 429，
整单先到期返回 504。编辑参数 `input_fidelity` 可省略或传 `auto`，不支持显式指定高低保真。

AUTH 托管账号在参考图上传或 prepare 阶段发生可信 401，且持久化租约与观测确认
尚未提交、未扣额时，账号进入 `reauth_required`，调度器排除它的所有别名后补派。
认证、额度变化和租约冲突共用最多三轮补派；单图为首次尝试加最多三次补派，
最多尝试四个不同账号。多图请求也共用三轮预算，不按失败原因或后续批次重置。
认证失败后没有可用替代账号、三轮补派耗尽后仍被明确拒绝或时间耗尽，返回
`502 image_auth_unavailable`，不带 `Retry-After`。已提交、提交结果未知、租约过期
或结算保存失败不会凭 401 切号重提；仍按原有失败保护处理。多图请求保留已成功的结果。

### AUTH 托管交付（可选）

未设置 `CGIMG_SOURCE_INSTANCE` 和 `CGIMG_TARGET_INSTANCE` 时，私有托管路由
不会挂载。启用时在容器内配置独立的管理密钥和摘要密钥
（`CGIMG_MANAGEMENT_KEY_FILE`、`CGIMG_MANAGEMENT_DIGEST_KEY_FILE`）；Compose
通过 `CGIMG_MANAGEMENT_KEY_HOST_FILE` 和
`CGIMG_MANAGEMENT_DIGEST_KEY_HOST_FILE` 映射宿主密钥文件。AUTH 使用为其配置的私有入口
调用 `PUT /internal/accounts/{source_instance}/{account_id}` 及鉴权的点查/列表
GET。摘要密钥缺失时仍可读状态，但写入返回固定错误。公共图片 Key 不能访问
这些路由，公网代理也不能转发 `/internal/`。

使用 `-f deploy/compose.yml -f deploy/compose.management.yml` 启用该覆盖。基础 Compose 不映射宿主端口，也不挂载管理密钥。
仍使用 JSON 的实例首次启用前，先停服务并备份普通账号文件，再迁移到 `data/http/auth.json`。
目录设为 `0700`，文件设为 `0600`，所有者为 `10030:10030`。
使用 SQLite 的实例通过受鉴权的 AUTH 管理入口写入已有账本，存储与回退按[账号池配置](#http-账号池配置)执行。
启用时可先用一个已授权的账号验证导入、出图和回执。

正常任务结算会将经过 UUID 校验的 `X-KKai-Image-Request-Id` 保存为用量事件中的可选
`sub2api_request_id`，并通过管理回执返回，便于关联网关请求与账号诊断。
旧读取端可忽略该字段；当前 AUTH 不展示它。未携带任务上下文的外部取消或重启清理
不补造请求标识，因此历史事件和这类事件仍可能没有此字段。

## 导入普通 JSON 账号

以下 `cgimg login` 步骤适用于基础 Compose 的普通 JSON 账号文件。启用了 AUTH 管理覆盖的实例使用托管入口。已迁移到 SQLite 的实例通过管理入口写入账本，复制 `auth.json` 不会导入 SQLite。

账号由用户自行登录。SSH 到部署主机，进入 Compose 文件所在目录。请替换示例主机名和目录：

```sh
ssh deploy-host.example
cd /opt/chatgpt-web-image
sudo docker compose stop chatgpt-web-image
sudo docker compose run --rm --no-deps chatgpt-web-image /app/.venv/bin/cgimg login
```

在自己的浏览器打开打印的 OpenAI 授权链接并登录。跳到
`https://platform.openai.com/auth/callback?...`（页面可能显示错误）后复制完整地址。
在同一个 SSH 终端执行下面命令，通过隐藏输入提交地址，避免写入 shell 历史或进程参数：

```sh
sudo docker compose run --rm --no-deps chatgpt-web-image /app/.venv/bin/python -c 'import getpass; from cgimg.auth.oauth_login import complete; complete(getpass.getpass("Paste full callback URL: ")); print("Account imported")'
sudo docker compose up -d --no-deps --no-build --pull never chatgpt-web-image
```

重复流程可增加其他账号。每次先停服务，完成导入后启动，避免账号文件并发修改并确保重载账号池。
不要在聊天或工单里粘贴回调 URL、账号 Token。此流程保留原项目的 OAuth 行为，
仅通过 SSH 向管理员开放；没有新增公网登录端点。

已有本项目 `auth.json` 时，也可先停服务，经 SSH 安全复制到
部署目录下的 `data/config/cgimg/auth.json`，设置 owner `10030:10030`、
mode `0600` 后启动。不要直接导入其他 OAuth 客户端的 refresh token；其 client ID 可能不同。

## 构建发布镜像

在 Mac 上用待发布的 Git 提交构建。提交应包含本次要发布的源码和 Dockerfile。

```sh
bash deploy/build-image.sh HEAD
```

脚本使用固定的 `desktop-linux` 构建器生成 `linux/amd64` 镜像，并将唯一镜像标签、
源码版本、镜像身份、构建日志、归档及 SHA-256 保存在同一个 `.deploy/` 发布目录。
有专用构建器时可设 `CGIMG_BUILDER`。后续发布应沿用同一个构建器。

Dockerfile 根据 `pyproject.toml` 和 `uv.lock` 单独安装锁定依赖。只修改业务源码或提交号时，
缓存保留的构建器会复用 `uv` 和依赖层。首次构建、依赖变更或对应缓存被清理后，
相应的安装步骤会重新执行。可在 `build.log` 核对 `pip install` 和
`uv sync --no-install-project` 的 `CACHED` 状态。

镜像的编译阶段使用固定摘要的官方 SQLite 3.55.0 源码。运行阶段只复制共享库，
构建时校验应用 Python 实际加载的 SQLite 版本和源代码标识。需要验证 SQLite 运行库时，用待验镜像
和与目标部署同类型的本地卷核对 WAL、外键、同步写入、只读打开和一致备份。把验收目录设为
UID `10030` 可写的私有空目录，并使用镜像的不可变 ID。

```sh
docker run --rm --pull=never --network none --read-only --user 10030:10030 \
  --mount "type=bind,src=$CGIMG_SQLITE_CHECK_DIR,dst=/check" \
  --entrypoint /app/.venv/bin/python "$CGIMG_CANDIDATE_IMAGE_ID" \
  -m cgimg.http_sqlite_check /check
```

完成[容器启动检查](#容器启动检查)后，上传该目录内的归档并校验 SHA-256、镜像身份和源码版本，
再按下文排空并切换。上传或连接失败后复用同一份已校验的归档。

### sys1 发布与回滚记录

在 `/srv/kkai/chatgpt-web-image` 下按本次 `release-id` 新建 root 专用的
`evidence/image-release-<发布编号>/`（0700）。正式切换把该目录下尚未创建的
`switch` 绝对路径传给 `--evidence`。预演另用 `check-only`。即时和延迟验收均指向
同一份正式记录。保留原始目录、前版配置、镜像和账本备份，勿随上传包删除。

在切换工具释放发布锁后，从本次制品目录读取预期标签，在 sys1 上执行以下只读检查。

```sh
sudo -n /usr/bin/python3 -B /usr/local/libexec/openai-login/prune-image-tags.py --verify-release "$(cat image-tag)"
```

只有退出 0 且返回 `verified=true` 才通过。工具核对当前容器、两代镜像标签与 ID，以及
`preflight.json`、`published.json`、`rollback.json`、`result.json`。锁忙时等释放后重试。
校验失败须保留现场，停止清理，查明记录与现场的差异。不要手工改写历史记录。
历史 `ops/image-release-*/switch` 也能直接识别。继续执行原有的账本、健康和延迟验收。

## HTTP 账号池配置

| `CGIMG_HTTP_ACCOUNT_BACKEND` | 用途 |
| --- | --- |
| `json` | 仓库通用 Compose 模板的默认值。基础配置使用 `/data/config/cgimg/auth.json`，AUTH 管理覆盖使用 `/data/http/auth.json`。三个 `CGIMG_HTTP_SQLITE_*` 配置留空。 |
| `sqlite-readonly` | 用已有账本做只读验收。生成与写操作停用，鉴权的 `/readyz` 正常返回 `503 service_maintenance`。 |
| `sqlite` | 用已有账本提供服务。启动时核对账本标识、批次、结构和持久写入许可。 |

两种 SQLite 模式都需要容器内的绝对目录 `CGIMG_HTTP_SQLITE_DIR`，以及导入回执中的 `CGIMG_HTTP_SQLITE_LEDGER_ID` 和 `CGIMG_HTTP_SQLITE_BATCH_ID`。
`sqlite` 还须配置 `CGIMG_HTTP_RELEASE_STATE` 的绝对路径。服务不会自行建库或签发许可，发布锁文件须原位保留。首次迁移按[切换操作单](../docs/specs/2026-12-13-image-refactor/account-pool-rollout.md#阶段-3正式切换操作单)执行。

**已迁移的 sys1** 重建时沿用现场的两份 Compose 文件，保留 `./data/http:/data/http:ro` 和显式后端配置 `${CGIMG_HTTP_ACCOUNT_BACKEND:?sys1 requires an explicit SQLite mode}`。
检查合并配置与实际挂载，确认常规服务使用 `sqlite`，许可仍指向最新账本。另建自测实例时可使用仓库通用模板。[旧 JSON 写入退役记录](../docs/specs/2026-12-13-image-refactor/account-pool-rollout.md#sys1-旧-json-写入退役)

### SQLite v11 到 v12 库存回执切换

v12 增加 AUTH 跨页清单所需的持久库存代次。升级时从已冻结的 v11 备份创建全新账本目录和账本 ID，旧库及其许可保留。不要原地改写当前账本，也不要清理历史占用或额度不确定记录。

先用当前镜像的 `http_release_control drain --sqlite-dir ... --ledger-id ... --batch ... --schema-version 11` 停止新请求和维护领取，再用 `status` 确认 `drain_complete=true`，活动请求、生成槽、子进程、待结算、维护租约、未知租约和未完成刷新均为零。历史生成保护租约、历史占用和额度不确定账号可以保留，它们会随账本复制。随后停止 Compose 服务，确认日志包含正常应用关闭和进程结束，且没有 `image_worker_shutdown_incomplete`。

停服后按排空回执的修订号执行 `http_sqlite_rollback_permit` 的 `--expected-draining-revision` 冻结 v11 许可。使用 SQLite 在线备份 API 复制已停写的账本，校验冻结源与备份摘要相等，再从备份运行 `http_inventory_maintenance sqlite` 准备 v12 候选。用 `http_sqlite_inventory_cutover digest` 分别记录源、备份和候选摘要。只有 `http_sqlite_inventory_cutover authorize` 确认完整性、旧表逐行一致、管理账号库存索引齐全后，才会创建独立的冻结 v12 许可。

确认冻结许可仍匹配候选摘要后，用 `http_sqlite_rollback_permit --expected-frozen-revision ... --expect-state-sha256 ...` 启用 v12 许可，再更新 Compose 环境中的账本目录、账本 ID 与许可路径并启动新镜像。检查 `/healthz`、鉴权 `/readyz`、`/v2/models` 及 AUTH 管理清单。保留旧 v11 镜像、数据库和冻结许可。v12 许可启用后，禁止让 v11 镜像读取 v12 数据；回退到 v11 必须先停写并使用明确的数据转换或恢复方案。

## 运维

在 Compose 文件所在目录管理服务，并使用与 Sub2API 共享的 Docker 网络。普通部署没有 host port。启用 AUTH 托管交付时，Compose
仅映射配置的管理端口（默认 `127.0.0.1:18080`），仍须使用独立管理密钥。
部署主机的 Docker 使用 `route_localnet=0` 时，可将 `CGIMG_MANAGEMENT_HOST_IP` 设为
实际的私有网络网关，并在 AUTH 显式允许同一地址；
不要绑定 `0.0.0.0` 或公网地址。
持久化目录 `data` 保存账号凭据和独立轮转的图服诊断日志。
镜像以源码提交标记并固定 ID，本机构建、归档校验后上传；生产不构建。
运行用户 UID/GID `10030`、只读根文件系统、16 GiB 内存上限（不额外使用 swap）、4 核 CPU 配额；
PID/thread 总上限 1088、nofile 8192。内存与 CPU 可由
`CGIMG_MEMORY_LIMIT`、`CGIMG_CPU_LIMIT` 调整，不代表启动即占用全部配额。
生产 Compose 默认最多 128 个独立生图子进程；每个进程只看到一个账号，
同一账号同时最多一个任务。账号总量不受 128 限制，调度器会轮换使用空闲账号。
每个文生图或编辑请求的并行图片数由 `CGIMG_BATCH_CONCURRENCY` 控制，默认为 1，
允许 1–4。请求四张时共用同一个请求期限。灰度可在 `.env` 将
`CGIMG_BATCH_CONCURRENCY=1`、`CGIMG_MAX_CONCURRENCY=4` 和 `CGIMG_ADMISSION_WAIT_SECS=60` 搭配使用。
首次派发等待默认关闭，可设置 0 至 120 秒，也计入整批请求期限。等待队列最多接收与并发执行槽数量
相同的请求，并设有 8 个请求的上限。队列已满或等待到期时返回 429。
同步响应在整批结束后才发送响应头。灰度前核对网关和调用方的响应头超时，
使其覆盖图服的请求期限并留出响应编码余量，否则顺序生成的成图可能无法送达。
已提交的单张结果不明时，当前同步请求会保留已确认的成图，并停止派发这批剩余图片。
可用账号少于并发上限时，以实际空闲账号数为准；只有一个账号时仍然串行。
共享凭据通过文件锁逐账号更新，避免不同任务覆盖彼此刷新后的 Token 和额度。
重复账号按 ID、邮箱和 Token 身份去重；近期有效额度提示可复用，避免每张都探测。

每单默认串行时，可在 `.env` 设置 `CGIMG_BATCH_TWO_CANARY_PERCENT`，按有效网关请求 ID
对四张静态文生图请求稳定分组，命中的请求每轮最多并行两张。取值 `0`–`100`，默认 `0`。
灰度期间保持 `CGIMG_MAX_CONCURRENCY` 和超时配置，按组比较四图整单 P95 和完整交付率，
同时观察单图 P95 和 429 率。`image_request_admission` 记录分组、实际派发的最大单轮张数、
首轮等位和后续等位。`pool_lock_wait_ms` 单独记录账号池文件锁耗时。

Compose 将脱敏的请求结果、等位时间、子任务阶段耗时和失败码保存在宿主机
`data/image-events/events.jsonl`。当前文件与三份轮转文件各约 10 MiB，跨容器替换保留。
日志目录由运行用户创建，已有目录需对组及其他用户关闭访问。如 `data` 无法由运行用户写入，
部署前用 `install -d -o 10030 -g 10030 -m 0700 data/image-events` 准备日志目录。
将 `CGIMG_IMAGE_EVENT_LOG_DIR` 设置为空可关闭文件留存，保留原有容器日志。

在部署目录用网关请求 UUID 筛选普通日志及轮转文件，同一个网关 UUID 可能对应多个本地请求。

```sh
jq -cs --arg rid "$REQUEST_ID" 'map(select(.sub2api_request_id == $rid)) | sort_by(.at)[]' data/image-events/events.jsonl*
```

先看 `image_request_result` 的交付张数、状态码和失败阶段。批次提前结束时，
`image_request_admission.stop_reason` 解释部分交付的原因。再看每条
`image_worker_failure` 的 `stage`、`code`、`attribution` 和可用的源码版本 `revision`。
`id` 可对照管理回执中的诊断 ID。容量不足时，`excluded_rows` 按原因汇总被排除的候选记录，
结合 `active_workers`、`max_workers` 区分槽位占满、账号占用、额度不足或冷却。
没有合法网关 UUID 的请求仍可按本地 `case_id` 排查。

`upstream` 记录事件流标记、终态和计时。结构化错误事件和带明确错误标记的助手或工具消息
还可提供 `stream_error_code` 和 `stream_error_type`。两项分别保留首次识别出的白名单值，
用于核对只在事件流里出现的错误。错误证据变更时立即写入子进程诊断记录。
`submit_trace_id` 是生图提交时发给上游的追踪 UUID，可用于按次核对上游记录。
`poll` 汇总轮询与补查的成功读取次数 `reads`、
读取失败次数 `read_errors`、可关联原请求的次数 `matched_reads`、最后一次读取的轮次与状态、
当前轮次图片引用数 `candidates`、结果解析采用的引用数 `accepted`、补查阶段 `recovery`。
`task_error_seen` 和 `task_image_seen` 表示同一会话的任务列表曾出现对应信号，不能证明属于本次提交。
`poll_timeout_with_task_error` 只说明轮询超时伴有任务错误。`poll_turn_unverified` 表示未能匹配原轮次，
`poll_no_terminal_result` 表示没有可确认的最终结果。两者都不能推断为审核拒绝或上游排队。
`poll.changes` 按任务列表、轮次、轮询和补查分别合并相同状态，记录首次和末次观察相对
轮询起点的毫秒数、次数、可识别的读取异常和 HTTP 状态码。每次尝试最多保留 8 条变化，
优先保留首次异常及最近变化。`dropped_changes` 表示被丢弃的变化数。
缺字段表示没有采集到对应证据。日志不保留提示词、回复原文、图片地址、凭据或上游会话标识。

图服连续两次读到本次提交的同一条终止错误，且未见成图或仍在运行的任务时，返回
`502 image_upstream_turn_error`。确认沿用正常轮询间隔，不重新提交。明确的审核、额度
和工具错误仍优先按原规则处理。仅凭这类 502 无法判定审核拒绝或扣额情况。

查看 `poll.turn_check` 区分等待确认（`confirming`）、已确认（`confirmed`）以及继续等待的原因。
`turn_code` 和 `turn_type` 仅保留白名单中的上游错误子码与类型，`other` 表示值未列入白名单。
`notice_hint` 是文案类别线索。空文本和疑似回显不产生指纹。其余文案的
`notice_fingerprint` 仅根据提示类别和字符类别序列生成，不同文案可能具有相同指纹。
两者只供复盘，均不决定审核、计费或重试。

### SQLite 结算告警与恢复

结算失败立即向容器日志输出 ERROR 事件 `image_worker_settlement_failed`。
SQLite 写入实例约每 30 秒检查一次，未收尾数、过期生成占用数、证据冲突数或账本可读性变化时，
输出 `image_settlement_alert`。异常解除时输出 INFO。可按事件名接入日志告警，服务本身不外发通知。

每轮最多复核 4 笔由本进程确认子进程已退出或未启动的失败记录，沿用原请求的写入许可。
仅在账本能确认未提交、明确拒绝或已使用时收尾。已使用按未确认交付处理，不重新扣减或重发。
刷新未决、证据冲突、已提交但缺少凭证的记录都留待核查。过期时间只用于告警。
关闭事件文件或后台维护不影响 SQLite 结算检查。

1. 用匹配账本的 `http_release_control status` 检查 `settlement_failures`（当前阻塞数）与
   `settlement_failures_total`（本进程累计次数）。排空仍要求当前阻塞数为零。
2. 在私有 `events.jsonl*` 按 `attempt_id` 对照失败和 `image_worker_settlement_recovered`。
   启动恢复同样会记录收尾事件，未决原因见 `image_attempt_recovery_hold`。
3. 如阻塞持续，暂停发布，核对存储可用性、账本凭证和子进程退出情况。
   对照 `ledger.expired_generation_reservations`、`ledger.uncertain_refreshes` 和
   `ledger.evidence_conflicts` 的变化。这些计数可重叠。保留备份和证据，禁止手工清零或按过期时间释放。

### 运行日报

启用私有事件日志后，进程启动约 30 秒及北京时间跨日后首次检查时，
容器日志输出上一自然日的 `image_daily_report`。重启可能重复输出同一天，按 `start` 和 `end` 去重。
自动报告中的 `ledger_now` 和 `settlement_failures_now` 是出报时的 SQLite 快照。
下面的命令只读取事件文件，可单独查询昨天或滚动 24 小时。

```sh
docker exec kkai-chatgpt-web-image /app/.venv/bin/python -m cgimg.http_daily_report --yesterday
docker exec kkai-chatgpt-web-image /app/.venv/bin/python -m cgimg.http_daily_report --hours 24
```

按 `image_request_result` 的记录时间统计，包含起点、排除终点。按生成和编辑、单图和多图分组。
未解析到请求张数的请求归为 `unknown`。整单完整率按请求计算，按张返回率只统计已知请求张数。
P95/P99 包含失败请求，单位毫秒。统计反映图服准备的响应，无法证明客户端已收到图片。
`incidents` 统计事件次数，包括上游流超时后补查的次数。日志轮转可能截断窗口，
需先看 `archive.first_at`、`last_at`、`starts_late` 和 `skipped_lines`，缺少数据时不推断全天表现。

日报按工作进程的尝试次数统计内部异常。一次请求可能有多次尝试，不能把它们与请求失败数相加。
- `worker_failures` 按内部原因汇总，`admission_rejections` 记录准入拒绝原因。
- `reselection` 记录各类拒绝次数、实际补派数、补派成功数和无法补派数。SQLite 托管账号上传参考图时
  收到明确的凭证撤销响应后，只有原进程已退出、同一凭证已隔离并提交 `not_sent` 结算才允许补派一次。
- `stream_recovery` 按超时尝试关联工作进程结果，缺少对应记录计入 `unknown`。只查询原会话和提交消息，
  在原截止时间和 3 秒预算内最多读取三次，结果不明时禁止重提交。
- `worker_latency` 按成功任务统计 P50、P95、P99（毫秒）。`native` 表示未执行 AI 超分，
  `upscaled` 表示实际执行了超分，两组都包含整个工作进程耗时。另列超分计算和排队耗时。

### 定期复盘生图错误

启用上述日志目录后，已鉴权的生图和编辑请求会自动分配图服本地 `case_id`。
首次记录到失败、部分交付、补派或轮询重试时，图服立即把该请求此前最多 64 条脱敏事件和
本次异常写入 `data/image-events/errors.jsonl`，并继续追加到请求结束。子进程先将诊断写入
独立通道，父进程在该次尝试结束时转存。没有异常的成功请求
只进普通日志。错误档案独立轮转，当前文件和 9 份备份各约 10 MiB，保留时长随流量变化。
关闭 `CGIMG_IMAGE_EVENT_LOG_DIR` 同时关闭两份日志。不会回填上线前的历史请求。

下面是在图服容器内只读审查最近一天、一周及单笔案例的命令。`--request` 用网关请求 UUID
查询所有留存文件，返回去重的本地案例号列表 `case_ids`，不会合并同一 UUID 的不同请求。
将 `CASE_ID` 设为列表或汇总中给出的 32 位本地案例号。离线副本也可以通过 `--directory` 指定目录。

```sh
docker exec kkai-chatgpt-web-image /app/.venv/bin/python -m cgimg.http_error_report --hours 24
docker exec kkai-chatgpt-web-image /app/.venv/bin/python -m cgimg.http_error_report --hours 168
docker exec kkai-chatgpt-web-image /app/.venv/bin/python -m cgimg.http_error_report --request "$REQUEST_ID"
docker exec kkai-chatgpt-web-image /app/.venv/bin/python -m cgimg.http_error_report --case "$CASE_ID"
```

报告按 UTC 终态时间统计，同一案例多次报错只计一单。`failed` 表示整单失败，
`partial` 表示部分交付，`recovered` 表示出现异常后完整交付。`no_result` 按最后记录时间计入，
可能仍在处理或缺少终态，需单独核对。`issues` 优先按影响交付的请求数 `affected` 排序，
每组给出一个优先选自失败或部分交付的案例。先看主要原因，再查该案例的模型、阶段耗时、
重试、轮询证据和最终错误。原因是对现有证据的归类，上游未说明的原因仍需进一步调查。

单笔报告先看 `diagnosis.conclusion`、`limits` 和 `next_check`，再检查以下证据。

- `delivery` 是图服准备的响应，包含总耗时、返回状态和交付张数，不能证明客户端已收到图片。
- `dispatch` 含首次、后续等位耗时、补派计数及停止原因。两段等位均为零只排除图服这两类等待。
  遇到 `pool_lock_busy` 时，用 `pool_lock_first_busy_at` 和 `pool_lock_last_busy_at` 对照容器日志
  `image_account_lock_timing` 的持锁起止时间。两组时间均为 UTC。图服父进程、生成和维护子进程中
  已覆盖的账号池操作，在等锁或持锁达到 50 ms 时记录操作名、`wait_ms` 和 `hold_ms`。
  子进程退出后由父进程输出最近 16 条。外部进程持锁、多次短时持锁和解锁前强制终止可能缺少记录。
  首次派发、后续批次和补派共享 500 ms 派发等锁预算。若整单或容量排队更早到期，按较早的时限停止等待。
  `pool_lock_stop` 为 `waiter_limit` 时表示等待名额已满，为 `budget_elapsed` 时表示累计预算已用尽。
- 参考图校验失败时，`image_edit_upload_timing.reference_failure` 可区分解码、格式、MIME 等原因。
- `poll_retries` 记录轮询读取重试，`failures` 逐次列出失败阶段、异常类型、源码位置和轮询摘要。
  `branch_error_*` 记录本轮最后回复前最近的报错节点，包括角色、状态和白名单中的子码及类型。
  `image_tool_calls`、`image_tool_replies`、`image_tool_status` 和 `turn_pending` 可区分工具是否调用、
  是否回复和本轮是否还有进行中的节点。`turn_input_refs`、`turn_excluded_refs`、
  `turn_unfinished_refs` 和 `turn_output_refs` 分别统计输入、已筛除、未完成及可进入恢复下载的图片引用。
  可进入恢复下载的引用仍需验证图片内容和实际交付。
  `pre_submission_rejected` 标记提交前拒绝，`rejected_at_submission` 标记提交时确认的上游额度拒绝。
  补派也失败时，报告保留具体认证或额度错误及调度停止原因。只通过同一个 `attempt_id` 关联各阶段耗时，
  不按行序配对并行子任务。各阶段计时可能重叠，不要相加推算请求总时长。
- `failures[].upstream` 中的 `stream_state` 记录上游 SSE 的最后观测状态。`reading` 表示最后记录时仍在读取，
  `done` 表示看到结束标记，`eof` 表示读到流末尾但未看到该标记。`hard_timeout`、`read_error` 和
  `stopped` 分别记录触及 SSE 读取上限、读取报错和读取提前中止。
  `stream_events` 统计解析出的事件，排除 `[DONE]`。`first_event_ms`、`last_event_ms` 和
  `first_ref_ms` 分别是首次事件、末次事件和首次非参考图引用相对开始读取上游响应流的耗时。
  `stream_elapsed_ms` 截止最后一次记录或读取结束，`stream_limit_ms` 是上游 SSE 读取上限。
  提交的流式传输从发起请求起受 curl 总时限约束，取配置的轮询上限、整单剩余时间及已有传输上限中的最小值。
  `close_start_ms` 和 `close_end_ms` 记录首次显式关闭响应的起止时间，相对于流读取开始计时。
  工作进程被强制终止时保留最近写入的快照。排查超时时，将该快照与请求和阶段耗时对照。
- `events` 包含完整的留存证据。优先按异常或重试的观察时刻 `observed_at` 排序，
  其他事件按父进程记录时刻 `at` 排序。两种时间均为 UTC。未找到案例时 `diagnosis` 为 null。

检查 `archive.first_at`、`last_at` 和 `skipped_lines`。`skipped_lines` 统计无法读取的记录行。
活跃归档在报告扫描期间轮转时可能漏读部分历史记录。需要复核时，以同一份稳定副本重跑报告。
档案不包含鉴权前失败或全部正常请求，不能据此计算全站失败率。

### 并发与超时

调整并发时，在 `.env` 设置 `CGIMG_MAX_CONCURRENCY=128`（允许 1–128），
然后只重建本服务，同时把 Sub2API 上游账号并发调成相同值。
HTTP 阻塞线程池覆盖执行槽和首次派发等待位，并预留额外 8 个线程，鉴权、模型列表和健康检查不占阻塞线程；
大图片 JSON 在工作线程编码。不要把 ASGI 默认 40 线程误当实际图片吞吐上限。
128 是本次配置容量；真实吞吐取决于可用账号、上游响应及图片大小。
上调前结合实际内存、账号额度和失败率验证；大尺寸图片集中返回可能增加内存峰值。
`CGIMG_TASK_TIMEOUT` 默认每个 HTTP 图片请求共用 900 秒；鉴权后建立截止时间，
参考图校验、各批次、切号补派及超分共用剩余时间，不为每张图或补派重新计时。
截止后不再启动任务；无成功图片且尚未启动的请求返回 `504 image_request_timeout`。
已经启动的生图进程超时会被结束，提交结果不确定时维持原有失败保护，不自动重提任务。
AI 超分使用独立的跨进程处理槽，显式与自动超分共用限额，不随 128 路生图并发放开。
`CGIMG_UPSCALE_CONCURRENCY` 默认 `2`、允许 `1–4`；`CGIMG_UPSCALE_THREADS`
默认 `2`、允许 `1–2`，控制每路 ONNX 推理线程。当前 4 核配额下，四路配合单线程
只应在固定输入的吞吐、峰值内存和普通图片延迟验证通过后启用；回退配置为两路、每路两线程。
等待超分槽也计入原任务超时，进程退出后内核释放槽位。运行中不删除或替换超分锁文件，
调整槽数或线程数需要排空在途请求并重建本服务。
开始执行前会持久化账号占用期限；正常完成后释放，超时/强制终止/重启则保留到期，
默认最长 30 分钟，避免结果不确定时重复派发。已经刷新的凭据即时保存，不依赖任务结束。
不要提高 uvicorn 的 `--workers`：账号排他调度由唯一 HTTP 进程负责。
健康检查 `/healthz` 只检查进程。受保护的 `/readyz` 核对本地账号池和运行状态，不探测上游。
就绪时也提供本进程的调度计数，其中 `active_image_requests` 包含正在等待
首次或后续派发的请求，`active_images` 统计已占用的执行槽。排空前先停发新流量，确认
`active_image_requests` 降到 0。账号为空时 503 属于待配置状态。不要循环探测上游账号。
发布许可持有独占锁时，新生成、编辑及管理写请求返回 `503 service_maintenance`，`/healthz` 仍可响应。
容器停止后还要确认日志包含 `Application shutdown complete` 和 `Finished server process`，
且没有 `image_worker_shutdown_incomplete`。该告警表示本进程内仍有子进程或待收尾任务。
先暂停发布，确认旧写入者退出并核对账本，再决定是否用保留的精确镜像 ID 回退。仅看就绪探针或请求计数不足以判断旧进程已完整退出。

```sh
sudo docker compose ps
sudo docker compose logs --tail 30 chatgpt-web-image
sudo docker compose exec -T chatgpt-web-image /app/.venv/bin/python -c 'import json,pathlib,urllib.request; k=pathlib.Path("/run/secrets/cgimg_api_key").read_text().strip(); r=urllib.request.Request("http://127.0.0.1:8080/readyz",headers={"Authorization":"Bearer "+k}); print(urllib.request.urlopen(r).read().decode())'
```

回退本次首次部署只需 `sudo docker compose stop chatgpt-web-image`；保留 data/secrets。
后续升级保留精确镜像 ID 和对应配置。SQLite 开写后，应用回退使用已验收的兼容镜像和同一份最新账本，
按[回退矩阵](../docs/specs/2026-12-13-image-refactor/account-pool-rollout.md#中止与回退矩阵)核对许可，禁止恢复旧 JSON 覆盖新写入。
回退的图服和网关也须支持私网 v2。旧双版图服镜像按当次保留的仅 v2 配置恢复。[协议退役记录](../docs/specs/2026-12-13-image-refactor/api-retirement-implementation.md#最终镜像与网关)
不运行其他应用的 Compose，不修改 Edge 或 Sub2API 蓝绿配置。

### JSON 账号池的排空与恢复

以下步骤仅适用于仍使用 JSON 的实例。已迁移的 sys1 不再执行 JSON 初始化、排空或恢复。

启用时设置 `CGIMG_HTTP_RELEASE_STATE=/data/release/state.json`。`/data/release` 由服务用户创建或预置为 `10030:10030`、权限 `0700`，与 HTTP 账号文件目录和 CLI/MCP 目录分开。管理扩展的 HTTP 账本已指向 `/data/http/auth.json`。如果原实例和 CLI/MCP 共用账号目录，先停止旧服务，保持原文件备份，再按已有账号迁移流程建立独立的 HTTP 账本。

首次启用时先确认旧实例和其他账本写入者都已退出，再用候选镜像初始化一次。以下命令在发布目录执行。生产目录如果通过多个 Compose 文件启动，执行时沿用相同的文件组合。

```sh
sudo install -d -m 0700 -o 10030 -g 10030 data/release
sudo docker compose run --rm --no-deps chatgpt-web-image /app/.venv/bin/python -m cgimg.http_release_control initialize
```

服务运行后，通过容器内受文件权限保护的 Unix 套接字操作。

```sh
cgimg_release_control() {
    sudo docker compose exec -T chatgpt-web-image /app/.venv/bin/python -m cgimg.http_release_control "$@"
}
cgimg_release_control drain
cgimg_release_control status
cgimg_release_control timings
# 仅在 status 输出 can_freeze=true 后，复制该次输出的 revision。
cgimg_release_control freeze REVISION
cgimg_release_control status
cgimg_release_control resume
```

`drain` 停止受理生成、编辑和管理写入，也暂停新的后台领取。已经受理的请求可完成结算和响应发送。`status` 给出请求、槽位、生成子进程、后台任务、延迟退出、结算失败和账本未决的脱敏计数。`freeze` 复核状态并拒绝过期的修订号。排空期间 `/readyz` 返回 503，`/healthz` 可继续检查进程。

账本不可读、存在租约或未决、或发生收尾失败时，冻结命令会拒绝。先保留证据并复核，必要时通过原有账本流程处理后重新排空。如果进程在排空中重启，状态仍为排空。复核上一实例的关停和持久记录后，通过 `resume` 恢复并重新发起 `drain`。许可文件缺失、损坏、路径不符或残留 `state.json.pending` 时服务会停写。应停稳服务，保留状态文件和日志，查明存储故障后恢复已核对的许可。启用后固定状态目录和文件名，回退配置前检查许可状态并确认旧进程退出。

`timings` 的累计统计在服务进程重启后清零。高峰对照记录采集时段、运行实例、请求和批次分布、槽位、完整交付率及错误分布。`CGIMG_HTTP_MAINTENANCE_ENABLED=0` 可在启动时独立关闭后台维护领取。

## 定向验证

### 离线协议回归

从仓库根目录运行。已有开发环境可直接执行。第一条用合成结果检查 v2 模型目录、生成和编辑，以及旧路由返回 404 且未派发。第二条覆盖 multipart、SSE、断连和请求日志。两条均无需账号、容器或真实生图。

```sh
uv run --frozen --no-sync pytest -q tests/test_http_api_retirement.py tests/test_http_image_v2.py
uv run --frozen --no-sync pytest -q tests/test_http_edits.py tests/test_http_edit_deadline.py tests/test_http_image_sse.py tests/test_http_client_disconnect.py tests/test_http_request_logging.py
git diff --check
```

需要对照网关解析时，用 `.venv/bin/python -B -m tests.export_image_http_fixtures` 导出 16 条 v2 合成响应。批次优先级与错误映射见[批次验证记录](../docs/specs/2026-12-13-image-refactor/batch.md#离线验证记录)。

账号池短测通过私网 v2 验证 JSON 和 SQLite 都能领取账号并交付合成图片。默认输入各覆盖 4 笔请求、6 张图片。这个规模适合检查压测脚本是否跑通。

```sh
.venv/bin/python -B scripts/account-pool-load.py --profile sustained --groups 1 --backend both --scale 1
```

### 容器启动检查

用待验证的镜像、临时网关密钥和隔离的空数据目录启动单 worker 容器。检查 `/healthz` 返回 200，携带测试密钥访问 `/readyz` 返回 503，随后优雅停机并确认退出和清理日志。这一组检查覆盖生产依赖、容器入口、空配置和关闭流程。

账号池兼容版还需在同一个候选镜像里通过三种后端的 Uvicorn 启停检查。脚本通过标准输入送入容器，应用代码和依赖均来自候选镜像。它在隔离临时目录内导入合成账号、核发许可并验证 SQLite 只读和写入启动，不访问上游。

```sh
docker run --rm --pull=never --platform linux/amd64 --network none --read-only \
  --tmpfs /tmp:uid=10030,gid=10030,mode=1770 --user 10030:10030 -i \
  --entrypoint /app/.venv/bin/python "$CGIMG_CANDIDATE_IMAGE_ID" - \
  < tests/test_http_account_rehearsal.py
```

### 真实联调

导入账号后，按实际目标版本在授权环境中分别验证图服直连与网关转发。核对生成和编辑使用到的返回码、图像数量、文件内容及所选传输的结果，记录发布版本。真实生成会消耗上游配额。

## 工程入口

`cgimg` 和 `cgimg-mcp` 是本地命令。HTTP 容器通过 `uvicorn cgimg.http_api:application --factory` 启动。`application()` 从文件加载网关访问密钥并读取环境配置，`create_app(...)` 可以用显式参数在进程内构造测试应用。[命令注册](../pyproject.toml) · [工程导航](../AGENTS.md#engineering-entry-points) · [容器命令](../Dockerfile#L16)

| 初始化入口 | 总执行槽默认值 | 每单批次并发默认值 |
|---|---:|---:|
| `application()` 未设置环境变量时的默认值 | 4 | 1 |
| 直接调用 `create_app(...)` 或 `Dispatcher(...)` | 4 | 4 |
| `deploy/compose.yml` 默认环境配置 | 128 | 1 |

实际限制以部署配置为准。执行槽与 HTTP 阻塞线程限额按进程计数，由部署启动一个 Uvicorn worker。[HTTP 工厂](../src/cgimg/http_api.py) · [调度器](../src/cgimg/http_dispatch.py) · [Compose 配置](compose.yml)

Compose 将宿主 `./data` 挂到 `/data`，从 `/run/secrets/cgimg_api_key` 读取网关密钥。诊断日志默认写到 `/data/image-events/`。HTTP 账号存储见[账号池配置](#http-账号池配置)。本地 CLI/MCP 在 `APPDATA` 下使用 `cgimg` 目录，未配置时使用 `~/.config/cgimg`。[Compose 路径](compose.yml) · [本地配置目录](../src/cgimg/auth/tokens.py)
