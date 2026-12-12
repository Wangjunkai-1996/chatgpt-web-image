# 参考图上传截止时间

负责角色为 HTTP 后端。编辑入口在鉴权后设置绝对单调截止时间，并为 multipart 上传和校验独占一个槽。上传过程持续检查字节数，当前截止时间要到调度时才起作用。一个迟迟未结束的上传会让后续编辑请求持续收到槽繁忙响应。 [编辑入口](../../../src/cgimg/http_api.py) · [上传校验](../../../src/cgimg/http_edits.py) · [文件暂存](../../../src/cgimg/http_edit_multipart.py)

## 实现

1. 在编辑路由拿到上传槽后，读取 `request.state.image_deadline`，以 `deadline - time.monotonic()` 为上传及校验阶段的剩余预算。剩余时间非正时直接复用现有超时响应。
2. 用 AnyIO 的 `move_on_after` 包住 `await read_edit_request(...)`。离开后检查该 scope 的 `cancel_called` 和原单调截止时间。后一次时间比较覆盖线程校验完成时已超期但未遇到异步取消检查点的情况。预算耗尽统一返回 `504 image_request_timeout`，采用原有 JSON 错误形状。
3. 继续使用 `anyio.to_thread.run_sync` 的默认取消行为。正在处理或读取临时文件的同步调用先安全退出，再由解析层关闭文件、路由层释放槽。因此异步等待可及时取消，同步调用在途时 504 可能延后。外部取消和 `ClientDisconnect` 沿原异常路径传播。解析或校验已抛出明确的 400、413 或 503 时，保留该错误。上传被本 scope 取消或校验成功返回时已超期，才走上传超时的 504。
4. 通过截止检查后再设置上传诊断的参考图计数，并把同一个绝对截止时间交给现有生成路径。将入口超时和调度入口的 504 文案收敛到同一个构造位置，保持无 `Retry-After`。槽忙仍返回原有 429。 [调度截止检查](../../../src/cgimg/http_dispatch.py)

## 验收

| 场景 | 预期 |
| --- | --- |
| 普通分段上传在截止前完成 | 按顺序传递校验后的参考图，生成只看到原截止时间的剩余预算 |
| 本地受控 ASGI 接收在暂存之后等待下一段 | 返回 504，派发次数为 0，所有已登记文件关闭，下一笔合法编辑可以占槽 |
| 同步校验跨过截止点 | 同步线程退出后再关闭文件，返回相同 504，派发次数为 0 |
| 客户端断开或外部取消 | 关闭暂存文件并释放槽，传播原有断开或取消结果 |
| 槽繁忙、错误格式、字节超限、合法 JSON/SSE | 保持现有状态、响应结构及资源上限 |

用注入时钟和 AnyIO 事件固定时序。等待中的 ASGI 用例可直接驱动本地应用，无需真实代理。合入请求日志时再断言上传超时只有一条请求级结果，`response_images=0`，`requested_images=null`。

```sh
.venv/bin/pytest -q -p no:cacheprovider tests/test_http_edit_deadline.py tests/test_http_request_deadline.py tests/test_http_edits.py tests/test_http_admission_diagnostics.py tests/test_http_image_sse.py
```
