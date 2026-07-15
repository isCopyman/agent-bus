# agent-bus 设计规划

状态：GUI-first 瘦架构已定稿，权威生命周期见
[`docs/lifecycle-design.md`](docs/lifecycle-design.md)。

## 1. 产品定位

agent-bus 是一个跨 Windows、Docker、局域网和远程主机的**持久角色邮箱**：

- 一个带 token 的 HTTP daemon 独占 SQLite；
- 所有客户端使用同一 `bus` CLI/API；
- `(project, role)` 是邮箱地址，session 是防误顶号凭证；
- daemon 不托管 GUI agent，不猜在线、工作、掉线或死亡；
- agent 在能执行时主动 `recv --wait --all` 批量取件。

参考 CCCC 的单 daemon/统一控制面，但不采用 MCP、PTY/headless 进程托管、WebUI
或复杂 agent 状态机。CCCC 能自动唤醒自己管理的 CLI 进程；本项目面对既有 GUI
会话，只承诺消息持久化和恢复后拉取。

## 2. 最小对象

### 席位

```text
(project, role) -> one session_id
```

- register 必须带完整当前 session；后续命令接受唯一的至少 6 位前缀；
- 一个 session 只能绑定一个角色；
- 沉默不回收席位；
- `leave` 记录显式暂离但保留绑定；
- `quit` 释放；`takeover/eject` 只能由用户明确授权；
- `ls` 只报绑定、显式 leave、最近总线交互、pending/leased/owed 数量，不报
  online/waiting/working/dead。

### 角色邮箱

```text
pending -> leased(attempts) -> ACKed
                               |- notify -> terminal
                               `- request -> owed -> reply-to -> terminal
```

- send 必须先 SQLite commit 再成功；
- pending 属于角色邮箱，不属于某个 session；同名继任者继承；
- recv 原子 claim，短 lease 只覆盖响应/附件传输到 CLI；
- CLI 完整收包后同步 ACK，ACK 不表示模型开始工作；
- 未 ACK 超租后在下一次 recv 时惰性重投，稳定 msgid，attempts 增加；
- ACKed 请求由 owed 保存到 reply-to；
- 不做 working/progress/stalled、自动转派或后台 sweeper。

## 3. 接收模型

`recv --wait --all` 是客户端持有的一次性批量 pull，不是持久 agent 状态：

```text
agent 调用 recv --wait --all
  -> 空邮箱：默认每 1 秒做一次 WAL/autocommit SELECT
  -> 有候选：短条件 UPDATE 重验可领取谓词并 claim
  -> 返回正文/附件，CLI 同步 ACK
  -> 当前批消息、owed 提醒或超时后本次调用结束
```

没有 wait 时不发生投递，消息安静地留在 pending。agent 下次醒来执行：

```text
owed + 本批 messages -> 整体查看、处理/回复 -> 需要继续协作时再次 recv --wait --all
```

wait 应尽量作为 agent/UI 层的前台阻塞调用：当前回合必须保持打开，并持续轮询同一
工具句柄直到返回。禁止在 wait 进程仍活跃时结束回合、把它当后台任务，或声称后台
完成会自动唤醒模型。若运行时无法维持前台阻塞，返回用户前必须取消 wait；下次真实
唤醒后再查 owed/inbox。只有 owed 时必须先处理，禁止立即重挂形成热循环。

空轮询只读，不长期持有 SQLite 事务。未来若实测需要，可用 daemon 内存 condition
替换轮询；它只是性能优化，不能新增持久 wait/在线状态，也不能改变客户端协议。

## 4. 传输与部署

- Windows 本机默认 `http://127.0.0.1:7777`；
- Docker Desktop 通常用 `host.docker.internal`；
- LAN/远程使用同一 API，优先 VPN；不可信链路必须 HTTPS；
- bearer token 是 daemon 部署凭证，session 是角色操作凭证；
- token 内容放用户/系统级独立文件，`client.json` 只保存 URL/token 路径/CA；
- live SQLite 绝不跨 Windows/Linux bind mount、SMB、NFS 或 SSHFS；
- 附件经 daemon 快照、SHA-256 校验并下载为接收端本地路径；
- client/daemon protocol 不匹配时在执行命令前双向拒绝，必须一起升级/重启。

## 5. 明确接受的边界

- 无法区分 GUI agent 在长任务、结束回合、断线或死亡；
- 无法唤醒没有 wait 的任意 GUI 会话；
- 不保证 exactly-once 模型执行；attempts/msgid 让重投可见；
- force eject 与在途响应存在极小重复副作用窗口，下游需要 fencing 才能彻底解决；
- ACK 后、模型读取前消失的 FYI 通知可能未被模型处理；请求仍由 owed 可追踪。

## 6. 实施与验收

1. schema v3：delivery lease、acked_at、attempts、abandoned_at；
2. 客户端同步 auto-ACK、毒消息人工 ACK 出口；
3. role mailbox 继承、quit/eject 保护和通知；
4. fact-only ls、无 wait/liveness 持久状态；
5. protocol v4 双向版本闸门；
6. Windows daemon、HTTP、附件、身份冲突、重投、继任、Docker/远程配置回归测试；
7. 只有出现真实负载证据时，才考虑用 condition 替代 1 秒轮询。
