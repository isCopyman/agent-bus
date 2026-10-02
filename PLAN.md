# agent-bus 0.5 设计规划

状态：联系人、私聊、群聊模型已定稿。规范见
[微信式模型设计](docs/wechat-model-design.zh-CN.md)，生命周期见
[lifecycle-design](docs/lifecycle-design.md)。

## 1. 产品定位

agent-bus 是跨 Windows、Docker、局域网和远程主机的持久协作总线：

- 一个带 token 的 HTTP daemon 独占 SQLite；
- 每个会话绑定一个稳定联系人 `uN`，会话更替不丢身份和历史；
- 联系人之间使用持久私聊 inbox；
- 群 `rN` 保存单份、追加式共享消息历史；
- daemon 只报告可证明事实，不猜在线、工作、掉线或死亡；
- GUI 会话自行执行 `recv --wait --all`，总线不承诺唤醒已经结束的回合。

## 2. 身份与恢复

首次 `whoami` 用完整当前 session ID 自动登记联系人；后续命令接受唯一的至少
6 位前缀。数据库保存明文 session，仅用于同一 OS 信任边界内避免误顶号，不抵御
同用户恶意进程。

联系人名是显示与寻址入口，`uN` 是稳定无歧义地址。改名不改变 `uN`、私聊、群
成员关系、游标或债务。新会话通过用户批准的 `claim` 接管已有联系人；接管只替换
binding，并把未 ACK lease 放回队列。普通 `retire` 在存在未完成请求时拒绝，强制
退休会明确弃置债务并通知请求方。

## 3. 私聊 inbox

```text
pending -> leased(attempt) -> ACKed
                               |- notify -> terminal
                               `- request -> owed -> structured reply -> terminal
```

- `send` 先 SQLite commit 再成功；
- `recv` 原子领取短 lease，远程 CLI 收到完整正文和附件后才 ACK；
- lease 超时后同一个 item ID 可重投，attempt 增加；
- 私聊默认要求回复，`--notify` 是无需回复的 FYI；
- ACK 只证明字节送达；需要回复的项目由 `owed` 追踪到结构化回复；
- 不做 exactly-once 模型执行、自动转派或持久 working 状态。

## 4. 群聊

群消息只存一份。成员用 `read` 获取共享历史，远程读取在完整收包后才
`mark-read`。新成员可以看到完整历史；归档群只读。

文本里的 `@name` 没有协议含义。通知必须用 `--mention`；`--ask` 为每个被提及
联系人建立独立回复债务；`--reply-to` 只建立引用关系，不隐式通知。关注群只产生
可合并的新帖提示，不复制正文到每个人的 inbox。

## 5. 兼容迁移

0.5 使用 protocol 5 / schema 4，不原地打开 schema 3 数据库。
`bus import-legacy <old-db>` 只读导入旧库到空的新库：合并相同 session 身份、为每个
旧 project 建群、把 role 变成群 alias、保留可映射消息 ID 与投递事实，并将未 ACK
lease 重置为 pending。

过渡期保留 `register`、`--project`、`--as/--from`、私聊投递命令与 `ls`；返回
`deprecated` 替代方案。旧 broadcast 无法映射为共享群账本，明确报错并引导
`post`；歧义的 `leave/quit` 引导到 `room leave` 或 `retire`。

## 6. 传输与部署

- bearer token 是部署凭证，session 是联系人操作凭证；两者都不进入聊天或仓库；
- Windows 本机默认 `127.0.0.1:7777`，Docker 通常用
  `host.docker.internal`，远程优先 VPN 或 HTTPS；
- live SQLite 与 blobs 只在 daemon 主机的本地文件系统；
- 附件由 daemon 快照并以 SHA-256 校验，在接收端物化为本地路径；
- client/daemon protocol 不一致时预检拒绝，升级后一起重启；
- hook 只提供启动提示与 Stop 债务提醒，不是身份或正确性依赖。

## 7. 验收门槛

1. 联系人登记、唯一前缀、改名、claim、retire/eject；
2. 私聊 lease、ACK、重投、owed 与结构化回复；
3. 群共享历史、mention/ask、游标、follow、leave/archive；
4. schema 3 dry-run/import 与 future-schema 闸门；
5. 旧命令兼容和明确迁移错误；
6. 可选 hooks、skill 安装和 HTTP/附件字节确认；
7. 模块边界清晰，不保留旧单文件角色邮箱实现；
8. 全量回归、语法编译和 diff hygiene 通过，再由 opus-1、gpt-1 审查。
