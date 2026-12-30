# Agent OS · Rust MVP

源码以私有 GitHub 仓库 [tdu-meta/agent-os](https://github.com/tdu-meta/agent-os) 的 main 为准。首次用有权限的账号执行以下命令。

    git clone https://github.com/tdu-meta/agent-os.git
    cd agent-os

后续在仓库内运行 git pull --ff-only。若本地历史分叉，先检查 git status 和 git log，保留本地工作。不要把旧解压目录直接复制到仓库。任务状态、验收和已验证提交见[工作台](https://agent-os-lab.tfang-du.chatgpt.site/#cos-agent-os)。COS.md 记录派单流程。

## M3 会话资源

多用户模式下，通过已认证的 POST /api/resources 写入已存在会话的元数据。请求字段为 session、kind、name 和 value。kind 可为 memory、artifact 或 job。GET /api/resources?session=main&kind=memory&name=note 读取同一用户会话下的记录。所有者仅从服务端认证主体取得，管理员也不能跨账号查看。未找到会话或记录时返回 404。value 为不超过 16384 字节的 UTF-8 文本。此接口不打开文件、不执行任务、不存储凭据。多用户演示 Worker 仅支持有 close_range 和 seccomp 的 Linux x86_64。启动时清空宿主环境和多余描述符，在读取任务前安装系统调用白名单。未确认隔离就拒绝发送任务。此限制不影响单用户 Mac 演示，也不能直接套用于任意第三方程序。

## 保留 M1 本机演示记录

工作台 M1 v7 已由用户勾选三项通过。本轮未连接 Mac，也未获取用户的聊天内容。之前解压的 r1、r2 以及本版的 bash run-m1.sh 均使用临时演示库，退出会清理。若要保留历史，请等任务返回，保持原演示进程运行，在另一个终端执行下列命令。

    python3 export-m1.py

适用于 Python 3.9+。工具仅向本机 127.0.0.1 的单用户演示 API 发 GET 请求，默认端口 8787，可通过 --port 指定。所有可见会话按事件序号分页读出，保存为个人主目录中的独立 Agent-OS-M1-*.json，输出文件位置。文件包含消息正文，留在本机即可。导出期间应避免继续发消息，跨会话读取没有统一快照。该文件用于查阅，不包含数据库恢复所需的运行状态。若只需 M1 验收，无需导出。

## M2 身份和权限

本轮交付本机 API。沿用单用户模式时不要设置 AGENT_OS_ACCOUNTS。多用户模式使用独立全新 AGENT_OS_DB 路径和 AGENT_OS_ACCOUNTS 环境变量，后者为 JSON 数组，含 2 或 3 个对象。每个对象有独立的 user_id、role 和 token。仅一名 admin，其余为 user。每个 token 使用独立安全随机源生成 32 字节并转成 64 位小写十六进制。请勿将真实凭据放进示例、日志、URL 或工程包。仅重开同一份账号与角色配置的多用户库，禁止指向现有业务库。演示配置不提供在线身份管理或令牌吊销。

HTTP 和 WebSocket 握手均要求 Authorization Bearer 请求头。GET /api/me 查询本人。GET /api/admin/users 仅管理员可列出账号和角色。管理员也不能读取他人的会话。每个账号一个串行 Worker 循环，进度和完成依原始任务归属落库。子进程不继承账号环境变量。现有单用户网页仍只支持单用户演示，多用户尚无浏览器登录流程。未开启远程访问。

## 复现验证

在 Linux 的一次性数据库、合成账号和回环端口完成测试。r3 基线见 results.txt，后续测试记录见 evidence/。需 Rust 1.90+、C 编译器、Bash、Python 3.11+ 与 Node 22+。以下命令不接触用户数据库。不要设置真实账号环境变量。

    (cd runtime/Agent-OS-Runtime && cargo fmt --check && cargo test --locked)
    bash verify.sh
    python3 checks/export_live.py runtime/Agent-OS-Runtime/target/debug/agent-os-runtime
    python3 checks/m1_live.py --binary runtime/Agent-OS-Runtime/target/debug/agent-os-runtime

r3 基线的 Rust 共 29 项，其中 4 项是多用户真实进程测试，覆盖双账号并发、三账号权限、同名重试、伪造身份、HTTP 和 WebSocket 隔离与回放。verify.sh 另有 44 项检查，含模拟或静态测试。M7 预检单独列出。导出检查使用两个虚构会话 270 条事件，测试分页、文件权限和重复导出。M1 HTTP 检查覆盖即时与排队发言，在 Linux 执行，未代替 Mac 浏览器实测。

## M4 跨客户端接续

单用户网页首次在窄屏默认进入 Main Chat，电脑首次新建会话。再次访问保留上次手动选择。选择「Main Chat · 主会话」可回放同一历史并追问。先构建新的嵌入式页面，再运行双客户端实测。

    (cd runtime/Agent-OS-Runtime && cargo build --locked)
    node checks/m4.mjs --binary runtime/Agent-OS-Runtime/target/debug/agent-os-runtime

此测试使用两个独立的网页脚本上下文和一个真实 Rust Host，网络限于回环。实体手机和电脑验收仍需两端能安全访问同一 Host。手机的 localhost 指向手机自己。不要在公网或局域网直接开放单用户演示端口。

## M5 两路演示任务

在单用户演示中选择「派发任务」，提交下面三行。两路同时执行，各自报告进度。父任务只回传一份汇总。首行改成 /parallel timeout=B 可模拟 B 超时，返回 A 的结果并标明 B 的缺项。多用户模式会拒绝此命令，以保留每个账号一个执行槽的限制。

    /parallel
    TODO: alpha
    TODO: beta

运行进程级回归测试。两项测试都使用一次性数据库和真实子进程。

    (cd runtime/Agent-OS-Runtime && cargo test --locked --test fanout -- --nocapture)

## M6 跨节点回传

[双节点验收指南](M6.md)允许同一台 Mac 运行 Host 和 Docker Compute，也可使用两台电脑。两端须以不同的设备身份和 IP 加入同一 Tailscale 网络。使用 Compute 到 Host 的 Tailscale 地址建立 SSH 隧道，保留两端回环端口 18788。普通 Docker 内网直连或同机回环测试不计入跨节点验收。

仅首行为 `/compute` 的显式派发交给已配对的节点。使用临时库和示例数据，核对注册和进度，在任务中断开并恢复隧道，确认原用户在原会话只收到一次结果。运行本机回归可用 `(cd runtime/Agent-OS-Runtime && cargo test --locked --test compute)`。

## M7 本地模型、会话资源和定时提醒

[复验步骤](M7.md)使用独立临时库和两个合成账号。默认仅用本机模拟模型，真实本地推理需显式选择。构建后运行 `python3 checks/m7_live.py`。

## M8–M12 · 自建 Harness

**在本人 Mac 上使用 ChatGPT 订阅**。先运行 `bash run-chatgpt.sh`，按提示登录并确认一次短码测试。通过后可用 `bash run-chatgpt.sh --workspace` 打开本机工作区。无需 API Key。每轮独立选择节点、账号和模型。见 [Account 与订阅验收](ACCOUNT.md)。

[开发计划与逐项验收](HARNESS.md) · [工作台依赖图](https://agent-os-lab.tfang-du.chatgpt.site/#milestones) · [原始草图](https://agent-os-sketchroom.tfang-du.chatgpt.site/?board=e580911a-a0b8-4cd3-8346-63a6c8294137)

[M8](M8.md) 使用节点侧 Python Harness 和模型 SDK，[M9](M9.md) 由 Rust Host 持久化会话检查点及个人记忆。[M10](M10.md) 增加子会话和结果回传，[M11](M11.md) 支持逐轮切换执行节点与模型。[M12](M12.md) 的 /harness 界面可用两个模拟客户端复验。

准备好 Rust 工具链、Node.js 22+ 和 Python 3.11+ 后，可在独立虚拟环境复验。测试不需要 API 密钥。

    python3 -m pip install -r harness/requirements.txt
    bash verify.sh
    bash verify-harness.sh

在 Mac 上验证容器停止后的会话接续，见 [M11 实机验证](M11.md)。在仓库根目录运行 `bash run-m11.sh`。该步骤使用本机 Docker 和合成模型，单独记录实测结果。

在 Mac 上用 `bash run-m12.sh --tailscale` 启动 [M12 手机与电脑接续演练](M12.md)。iPhone 打开 Tailscale，在 Safari 使用终端显示的私有 HTTPS 地址。无需 Termius。仅在 Mac 演练可用 `bash run-m12.sh`。两种方式均使用临时账号、合成会议记录和两个模拟模型。

按 [M12 真实模型与节点验收](M12.md#真实模型与节点验收)，先在 Mac 上运行 `bash run-m12-live.sh --prepare` 安装依赖并离线检查。真实三轮接续需要本机 Docker、OpenAI 和 Meta Model API 账号，以及单独的计费确认。演练和离线测试不会发出付费请求。
