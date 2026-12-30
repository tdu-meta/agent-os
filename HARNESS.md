# Agent OS · 自建 Harness

[依赖图](https://agent-os-lab.tfang-du.chatgpt.site/#milestones) · [讨论草图](https://agent-os-sketchroom.tfang-du.chatgpt.site/?board=e580911a-a0b8-4cd3-8346-63a6c8294137) · [CoS](https://agent-os-lab.tfang-du.chatgpt.site/#cos-agent-os)

目标是让同一个会话在换设备、计算节点和模型后接着工作。Rust Host 负责身份、消息、任务与持久状态。选中的计算节点运行自建轮次循环，通过适配器调用模型 SDK。每轮独立绑定节点和模型。工具环境跟随节点，需保留的文件显式写回 Host。手机、桌面关闭后，Host 和执行节点仍须在线。

| 里程碑 | 直接依赖 | 可验证的结果 |
|---|---|---|
| M8 自建 Harness 与模型 SDK | M7 | 用模型 SDK 跑完一个轮次，按权限调用工具。 |
| M9 会话持久化与记忆 | M7 | Host 保存每轮状态、个人记忆和小型文本文件。 |
| M10 子会话与消息回传 | M8、M9 | 子会话可以被直接唤醒，结果只回传一次。 |
| M11 切换节点与模型 | M8、M9 | 保留会话身份，下一轮独立选择节点和模型。 |
| M12 交互界面与端到端验收 | M10、M11 | 从手机派发，在 Mac 接续同一 Reviewer 会话。 |

M7 之后两组任务各自并行，组内没有先后关系。代码合入与验收分开记录，状态以工作台的实测证据为准。M8 的 SDK 测试使用模拟响应，M9 使用独立临时库。M11 验证节点和模型选择，M12 才将手机与 Mac、真实 GPT 与 Muse、跨节点和交互一起验收。未经用户明确安排，不使用实际模型密钥或产生费用。

## M8 · 自建 Harness 与模型 SDK

在选定节点启动自建 Harness。Rust Host 保持常驻，模型适配器按轮接收输入。先验证 GPT SDK，再接入 Muse。

- 真实 Host 和节点进程用合成输入走通请求、工具结果和最终回复，原任务只收到一次结果。
- 使用官方 SDK 与本地模拟响应验证工具循环、权限和轮次上限，注明未调用线上模型。
- 验证取消或超时、供应商未配置和失败处理，日志与结果不含凭据。

[工作台验证卡](https://agent-os-lab.tfang-du.chatgpt.site/#s7) · [实现与复验](M8.md)

## M9 · 会话持久化与记忆

在持久 SQLite 中提交轮次与 review.md。Memory Engine 管理个人记忆和会话笔记，Session Manager 管理消息与检查点。云存储留到后续。

- Host 在确认前提交轮次、笔记和 review.md，失败回滚，重试不重复。
- 终止原 Worker 并重启 Host，通过原会话取回检查点和同一文件。
- 用两个合成账号验证个人记忆、会话和文件隔离，管理员也不能跨账号读取。

[工作台验证卡](https://agent-os-lab.tfang-du.chatgpt.site/#s8) · [实现与复验](M9.md)

## M10 · 子会话与消息回传

Main Chat 创建 Reviewer，只传给它任务所需的笔记和规则。两个客户端关闭后，Host 仍应转发结果，子会话可继续对话。

- 父会话创建持久子会话，只传指定内容，其他账号无法访问。
- 两个客户端关闭时，结果唤醒父会话一次，重复消息不重复投递。
- 空闲子会话可直接接收追问，根深度为 0，深度为 2 的会话可回复但不能再创建子会话。

[工作台验证卡](https://agent-os-lab.tfang-du.chatgpt.site/#s9) · [实现与复验](M10.md)

## M11 · 切换节点与模型

同一会话从 Docker 切到 Mac，再从 GPT 切到 Muse Spark。运行环境随节点改变，Host 提供文件与上下文。

- 切换设置在下一轮生效，进行中的任务继续使用原节点和模型。
- 停止原容器后，从新节点读取 Host 的 review.md，保持同一会话 ID 和规则。
- 在同一节点切换模型并验证上下文，明确区分模拟与真实 SDK，缺少授权时明确报错且不静默回退。

[工作台验证卡](https://agent-os-lab.tfang-du.chatgpt.site/#s10) · [实现与复验](M11.md)

## M12 · 交互界面与端到端验收

[Account](ACCOUNT.md) 纳入 MVP。每轮确认 Node、Account、Model。账号是本人的授权来源，首版支持本机 ChatGPT 订阅、OpenAI API 和 Meta API。会话所有者和模型账号分开校验，子会话只继承允许的路由。

每次使用新编号的合成会议记录。将受阻项也算作未完成。依次验证 Docker + GPT、Mac + GPT、Mac + Muse Spark 三轮。

- 手机 Main Chat 可派发、查看进度、打开子会话和取消，关掉界面后任务仍可完成。
- Mac 可打开同一 Reviewer 和 review.md，主会话只收到一次汇总，能追问缺少负责人的事项。
- 使用实际账号授权的模型和真实节点完成三轮接续，沿用原规则列出未完成编号，记录跨端实测证据。
- 本人在 Mac 授权 ChatGPT 订阅并收到完整回复，核对按轮记录的账号、节点和模型，不向其他用户或云节点共享订阅，不自动转为 API 付费。

[工作台验证卡](https://agent-os-lab.tfang-du.chatgpt.site/#s11) · [实现与复验](M12.md)

## 验证边界

测试使用独立数据库、合成账号和模拟模型。运行 bash verify.sh 和 bash verify-harness.sh，Rust 回归在 runtime/Agent-OS-Runtime 下用 cargo test --locked。模型服务密钥由账号本人控制，用户输入和凭据不进入工作台、Git 或唤醒评论。付费模型接入前要核验账号和请求身份，对不确定是否已执行的请求禁止盲目重试。原有 M7 回环接口只用于本地模型或合成实验。

MVP 先验证小型 UTF-8 文件和按账号隔离的个人记忆。自动写入个人记忆不能改写用户指令，AGENTS.md 的变更需用户同意。云存储、共享记忆、实时双工语音、跨节点搬运整套执行环境暂缓。
