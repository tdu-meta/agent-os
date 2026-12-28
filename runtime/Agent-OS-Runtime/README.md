# Agent OS Runtime 0.1

在单机上验证一个问题：把任务派给 Worker 后，同一会话能否继续聊天，并在原会话里收到一次结果？

## 在 Mac 上试跑

需要 Rust 1.90 或更高版本、Cargo 和本机 C 编译器。安装 Rust 可使用 https://rustup.rs/ 。如果缺少 Mac 编译工具，先运行 `xcode-select --install`。解压后在项目目录执行下列命令。

```sh
cargo run --locked
```

首次构建需要联网下载依赖，运行时无需外部服务或模型密钥。浏览器打开 http://127.0.0.1:8787 ，按 Ctrl+C 停止。也可以在终端运行 `bash run-mac.sh`，脚本会编译并打开浏览器。如果端口已被占用，改用 `PORT=8989 cargo run --locked`。应用仅监听本机回环地址，无账号或远程访问功能。

## 第一次验证 · 约 20 分钟

1. **后台派发**。点「载入会议记录」，然后点「派发任务」。收到已接手回复后，确认任务状态显示在聊天框上方。示例 Worker 用 10 秒模拟一项耗时工作。
2. **中途提问**。在 Worker 完成前点「中途问 MVP」。确认短问题先得到本地回答。随后停止输入，观察同一个会话是否自动收到三条待办，且只收到一次。
3. **忙时排队**。勾选「直答延迟 12 秒」，重新派发示例并马上问 MVP。确认事件流里先出现 callback_queued，随后依次是 answer 和 delivered。延迟只用于模拟主发言人繁忙。
4. **接续**。再派发一项任务，切换到新会话，发送 ping。回到原会话，确认没有串话。刷新页面后，原会话可以重放已提交的历史。
5. **失败路径**。向 Worker 发送没有待办标记的普通文本，确认收到明确的失败说明。也可以执行中停止 Host，再从相同目录重启，检查 recovered 事件。

在 [架构工作台](https://agent-os-lab.tfang-du.chatgpt.site) 记录第一个卡点，每轮只改一处。运行数据只保存在本地，工作台没有自动连接此进程。

## 版本边界

- Host 用 Rust、Tokio、Axum 和 SQLite 实现。浏览器用 HTTP 提交消息，通过 WebSocket 订阅事件。SQLite 使用 bundled 构建，无需单独安装。
- 一个 Host 处理多个命名会话，后台同一时间只运行一个 Worker 子进程。运行时从数据库读取回调目标，Worker 不负责决定回哪个会话。
- 用户明确选择「提问」或「派发任务」。Talker 只认识 MVP 和 ping，Worker 只提取最多三条带「待办：」「TODO:」或「[ ]」等标记的记录。示例中的进度和延迟是可控的演示值。
- 其他提问进入 waiting_model，保留原文，释放会话。本版未接 Thinker 或真实模型，没有自动续跑 waiting_model 的提供方。没有加入定时调度、远程节点、鉴权或 Memory Engine。下一步可优先把一个规则适配器换成真实服务，保持相同的事件契约。
- 默认数据库是当前目录的 agent-os.db。明文保存测试消息。必要时通过 AGENT_OS_DB 指定其他文件路径。对同一数据库只启动一个 Host。DEMO_MS 控制示例 Worker 的延迟，默认 10000，最高 30000。Host 在 40 秒后停止超时的子进程。
- 重启时只对本例的只读提取任务重新执行。数据库事务保护每个任务只有一个终态回答。浏览器按 seq 去重。重启可能导致 Worker 多次执行，因此有外部副作用的任务需要额外的幂等设计。

## 接口速查

```sh
curl http://127.0.0.1:8787/api/health
curl -H 'Content-Type: application/json' -d '{"session":"main","request_id":"test-1","kind":"dispatch","text":"TODO: check callback"}' http://127.0.0.1:8787/api/messages
curl -H 'Content-Type: application/json' -d '{"session":"main","request_id":"test-2","kind":"ask","text":"MVP 是什么意思？"}' http://127.0.0.1:8787/api/messages
curl 'http://127.0.0.1:8787/api/events?session=main&after=0'
```

- POST /api/messages 提交成功返回 202 和任务编号。相同 session、request_id 和内容会返回原任务编号。内容变更却复用同一编号时返回 409。ask 支持 hold_ms 0–15000 毫秒。
- GET /api/sessions 列出有事件的会话。GET /api/events 按 seq 返回指定会话的历史，每页最多 128 条。将最后的 seq 作为下一页的 after 值。
- ws://127.0.0.1:8787/ws?session=main&after=0 从游标开始重放，然后推送新事件。seq 为全库递增序号，同一会话内可能有间隔。送达表示已提交至会话日志，不代表用户已读。

## 测试和代码

```sh
cargo test --locked
cargo fmt --check
cargo clippy --all-targets --locked -- -D warnings
```

- src/main.rs 包含 HTTP、WebSocket、子进程和回调调度。
- src/db.rs 与 src/schema.sql 管理任务、事件和按会话排序的回复队列。
- src/demo.rs 包含可替换的本地直答与示例 Worker。
- web/index.html 是嵌入可执行文件的本地页面。
- src/tests.rs 与 tests/runtime.rs 用临时数据库和真实子进程覆盖重启、重连、去重、错误、跨会话和发言次序。

在 Linux x86_64 上用 Rust 1.90 运行自动化测试。Mac 需要在本机编译。

本次验证结果为 7 项单元测试和 4 项真实进程测试全部通过，另通过 rustfmt、Clippy、前端脚本语法检查和启动脚本语法检查。托管预览的浏览器访问返回 HTTP 403，未验证实际点击体验与 macOS 启动流程。请直接在本机回环地址试跑，避免通过预览代理访问。
