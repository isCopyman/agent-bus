# Agent-bus 生命周期：最小共识

> 历史稿，仅记录 0.4 角色邮箱阶段的取舍。0.5 的权威规范是
> [`lifecycle-design.md`](lifecycle-design.md) 与
> [`wechat-model-design.zh-CN.md`](wechat-model-design.zh-CN.md)。

本稿只保留能关闭机械可避免错误的机制。GUI agent 是否在长时间工作、已经结束回合、
网络断开或进程死亡，本质上不可区分；系统不猜。

## 五条硬规则

1. 角色与 session 一对一绑定；所有角色操作必须携带 session。
2. `send` 先落盘再成功；接收方没有 wait 时，消息只保持 pending。
3. `recv --wait --all` 是客户端主动批量取件，不是持久 agent 状态；调用消失，查询自然停止。
4. 真正领取消息时使用短 delivery lease；客户端完整收包后 ACK。未 ACK 超租后只在
   后续 recv 时惰性重投，同一 `msgid`，`attempts` 增加。
5. ACKed 请求进入 `owed`，直到 `reply-to`；沉默不释放席位、不自动转派、不删消息。

## 最小状态

```text
pending -> leased(attempts) -> ACKed
                               |- notify -> terminal
                               `- request -> owed -> reply-to -> terminal
                                             `- force release -> abandoned
```

不做 `working/progress/stalled`、自动在线判断、自动转派、持久 wait 登记、后台扫描、
WebSocket、sidecar 或托管 runner。

## wait 的实现

空队列时，活跃的 `recv --wait --all` worker 默认每 1 秒在 WAL SQLite 上执行纯 SELECT；
发现候选后才做
一次短原子 UPDATE。每轮 SELECT 都是独立 autocommit 读；SELECT 仅提供候选，UPDATE
必须重验全部可领取谓词，零行就重新循环。claim 必须是服务端写响应前的最后一步；正常
ACK 由 CLI 在完整收包/下载附件后同步完成，`ack_hint` 只用于毒消息人工出口。
没有 wait 就没有投递尝试。未来可以用 daemon 内存 condition
替换查询，但不能改变协议或制造持久化“在线/waiting”状态。

## 恢复义务

不能承诺 GUI agent “BYE 前始终在场”，只能要求“每次在场都履约”：

```text
owed + 本批 messages -> 整体查看、处理/回复 -> 需要继续协作时再次 recv --wait --all
```

wait 同时返回旧 `owed` 与本次全部可领取 `messages`；若只有 `owed`，立即返回提醒，
不继续阻塞，且必须先处理、禁止立即重挂热循环。agent 依据新消息是否取消/修正旧任务
自行排序，但必须清理每项请求。

wait 应尽量保持 agent/UI 层前台阻塞：当前回合不结束，并持续轮询同一工具句柄直到
recv 返回。禁止结束回合后留下 wait 进程或声称它会自动唤醒模型。若运行时无法维持
前台阻塞，返回用户前先取消 wait；下次真实唤醒再执行 owed/inbox 恢复流程。
未 re-arm 时消息仍安全排队。只有显式 leave/quit/takeover/eject 改变席位事实。
