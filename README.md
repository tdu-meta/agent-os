# Agent OS · CoS r3

基于 Library 的 Agent-OS-CoS-r2.zip，SHA256 为 10af4a2354f693c9c8a2e7b63f4c4cb61d0df3c13e68a5e22475ff5ffcd18f7e。调度入口 cos.py 与 COS.md 保持不变。COS.md 尾段记录的是 r1 起点。当前状态见私有工作台 https://agent-os-lab.tfang-du.chatgpt.site/#cos-agent-os 。

## 保留 M1 本机演示记录

工作台 M1 v7 已由用户勾选三项通过。本轮未连接 Mac，也未获取用户的聊天内容。之前解压的 r1、r2 以及本版的 bash run-m1.sh 均使用临时演示库，退出会清理。若要保留历史，请等任务返回，保持原演示进程运行，在另一个终端执行下列命令。

    python3 export-m1.py

适用于 Python 3.9+。工具仅向本机 127.0.0.1 的单用户演示 API 发 GET 请求，默认端口 8787，可通过 --port 指定。所有可见会话按事件序号分页读出，保存为个人主目录中的独立 Agent-OS-M1-*.json，输出文件位置。文件包含消息正文，留在本机即可。导出期间应避免继续发消息，跨会话读取没有统一快照。该文件用于查阅，不包含数据库恢复所需的运行状态。若只需 M1 验收，无需导出。

## M2 身份和权限

本轮交付本机 API。沿用单用户模式时不要设置 AGENT_OS_ACCOUNTS。多用户模式使用独立全新 AGENT_OS_DB 路径和 AGENT_OS_ACCOUNTS 环境变量，后者为 JSON 数组，含 2 或 3 个对象。每个对象有独立的 user_id、role 和 token。仅一名 admin，其余为 user。每个 token 使用独立安全随机源生成 32 字节并转成 64 位小写十六进制。请勿将真实凭据放进示例、日志、URL 或工程包。仅重开同一份账号与角色配置的多用户库，禁止指向现有业务库。演示配置不提供在线身份管理或令牌吊销。

HTTP 和 WebSocket 握手均要求 Authorization Bearer 请求头。GET /api/me 查询本人。GET /api/admin/users 仅管理员可列出账号和角色。管理员也不能读取他人的会话。每个账号一个串行 Worker 循环，进度和完成依原始任务归属落库。子进程不继承账号环境变量。现有单用户网页仍只支持单用户演示，多用户尚无浏览器登录流程。未开启远程访问。Worker 文件系统隔离和 Memory、Artifact、Job 尚待实现，M3 尚未验收。

## 复现验证

在 Linux 的一次性数据库、合成账号和回环端口完成测试。原始输出见 results.txt。需 Rust 1.90+、C 编译器、Bash、Python 3.11+ 与 Node 22+。以下命令不接触用户数据库。不要设置真实账号环境变量。

    (cd runtime/Agent-OS-Runtime && cargo fmt --check && cargo test --locked)
    bash verify.sh
    python3 checks/export_live.py runtime/Agent-OS-Runtime/target/debug/agent-os-runtime
    python3 checks/m1_live.py --binary runtime/Agent-OS-Runtime/target/debug/agent-os-runtime

Rust 共 29 项，其中 4 项是多用户真实进程测试，覆盖双账号并发、三账号权限、同名重试、伪造身份、HTTP 和 WebSocket 隔离与回放。verify.sh 另有 44 项检查，含模拟或静态测试。M7 预检单独列出。导出检查使用两个虚构会话 270 条事件，测试分页、文件权限和重复导出。M1 HTTP 检查覆盖即时与排队发言，在 Linux 执行，未代替 Mac 浏览器实测。
