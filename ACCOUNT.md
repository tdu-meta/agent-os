# Account · 个人 Mac 上的 ChatGPT 订阅

Agent OS 的每一轮保存三个选择。Node 决定在哪执行，Account 决定使用哪份授权和额度，Model 决定调用哪个模型。会话和 review.md 仍由 Rust Host 保存。换节点、切换模型或派给子会话时，用户可以看到这一轮选用的账号。

[OpenAI 的示例](https://developers.openai.com/cookbook/articles/sign-in-with-chatgpt)明确包含在本地运行的个人项目。仓库可以保持私有。实际可用性由本人的账号、工作区、授权和模型列表决定。此处只涵盖本人 Mac 的个人运行环境，不推定多人托管服务或任意云节点都具备相同资格。

## 先验证一次

在本人 Mac 的 Agent OS 仓库根目录执行。需要 Python 3.11+、Rust 工具链和系统浏览器。首次会在 harness/.venv 安装固定版本依赖并编译 Host。无需 Docker、SSH、Tailscale、OpenAI API Key 或 Meta 账号。

    git pull --ff-only && bash run-chatgpt.sh

1. 在终端确认连接后，浏览器打开 OpenAI 登录页。选择本人账号和工作区，单独允许 Agent OS 使用 ChatGPT 方案。授权将在本机 127.0.0.1 的临时端口完成。请勿复制回调地址、令牌或配置文件到聊天。
2. 回到终端查看可用模型。输入模型序号，回车默认选第一个。只登录，或只读到模型列表，都不足以通过。
3. 看清所选模型及[用量设置](https://chatgpt.com/settings/usage)后，输入 YES 确认一次调用。Host 会请求该模型复述一个随机短码。请求消耗订阅额度，若你已允许使用额外 ChatGPT credits，也可能消耗 credits。脚本不会用 API Key，也不会自动重试。
4. 只有收到完整回复，短码与该轮的节点、账号、模型记录均一致，才会打印 `ACCOUNT PASS`。只需反馈这一行。若看到 `ACCOUNT STOP`，只反馈这一行的错误码。此项与 [M12 跨端三轮](M12.md) 分别验收。

## 其他入口

| 命令 | 行为 |
|---|---|
| `bash run-chatgpt.sh --check` | 本地测试回环登录、签名验证和 Host 路由。使用临时目录及模拟服务，不读本人凭据，不调用真实模型。 |
| `bash run-chatgpt.sh --connect` | 登录、授权并查询模型列表，不发送推理请求。 |
| `bash run-chatgpt.sh --status` | 只读本地授权记录，无法证明远程授权仍有效。 |
| `bash run-chatgpt.sh --workspace` | 在本机打开订阅工作区，手动发送或派发。 |
| `bash run-chatgpt.sh --disconnect` | 关闭工作区后执行，撤销授权并删除本机密钥。若撤销未确认，请到 ChatGPT 设置中断开。 |

工作区只监听 [Mac 本机](http://127.0.0.1:18789/harness)，请先停止占用该端口的演练和转发。使用终端临时工作区令牌登录，勿与他人分享。在 Mac 节点选择 ChatGPT 订阅和模型。模型列表来自本人授权，工作区最多显示 31 个，含终端选定的模型。每次主动发送或派发会提交该轮输入及相关的原始会话任务和 review.md。Host 记录会话历史，当前模型输入仅包含上述上下文。回车或 Ctrl+C 退出后清除本次临时库，保留本人授权。此入口不启动常驻后台任务。

## 授权与隔离

- 通过 [Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) 使用 Agent OS 自己的注册信息和 PKCE。核对身份签名、受众、有效期、nonce 以及 `chatgpt.tokens.use.direct` 等授权。每个本机系统用户支持一个独立的 ChatGPT 账号及工作区，运行期间拒绝切换到不同身份。
- 授权资料保存在本机 `~/.config/agent-os/chatgpt/`，目录仅本人可访问，文件权限 0600。不要同步到 Git、工作台、云盘或容器。刷新时替换轮换令牌。断开后保留主机 ID、注册 ID 与身份绑定，供本人重新连接。
- Rust Host 仅持有临时桥接授权。SQLite 只记公开账号别名，浏览器、子会话和 Docker 均不接收订阅令牌。普通用户和管理员都不能代用他人订阅。个人订阅工作区只向本人发出一个工作区登录令牌。
- 提交时核对节点、账号、模型。如另一设备已更改配置，Host 拒绝不匹配的提交。子会话继承派发时的选择，重复提交核对原任务。旧版演练保留无账号路径，不自动升级成收费路线。
- [订阅请求](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)使用官方 SDK，关闭存储和自动重试，读取流直到完成。未授权、请求中断或达到限额时停止，不改用按量 API。可检查用量或重新授权。已发出的请求可能消耗额度。
- 仅允许本人主动操作。此版本不允许其他用户、CoS 定时任务或共享云节点使用个人订阅。未来若扩展后台运行，按[官方条款](https://openai.com/policies/sign-in-with-chatgpt-terms/)另行征得本人明确授权。
