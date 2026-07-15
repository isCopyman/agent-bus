# Lead review of the lifecycle proposal

> Historical review only. Its `working/progress/stalled` intermediate model was
> deliberately removed after GUI-runtime constraints were clarified. The
> authoritative design is `lifecycle-design.md`.

我们对以下原则已有共识：

1. `send` 必须先持久化；唤醒只是低延迟优化。
2. 消息应区分 `pending -> delivering -> working -> completed`。
3. 未 ACK 的 delivery lease 可自动恢复；已 ACK 的 working lease 到期只标
   `stalled`，不能自动制造第二个执行者。
4. daemon 只声明可证明事实；`working/stalled` 是基于租约的派生视图。
5. WebSocket、sidecar 和自动死信处理不进入第一版。

请 reviewer 在第二轮集中回答以下边界，并给出修订后的最小状态表。

## 1. Condvar 与子进程网关的矛盾

当前 HTTP handler 用 `subprocess.run(bus.py recv ...)` 启动独立 Python 进程。
daemon 进程内的 condition variable 不能直接唤醒该子进程。若为此再增加 pipe、
socket 或 Windows event IPC，复杂度可能高于让 daemon 原生执行 recv。

请在以下两条中明确选择并说明理由：

- daemon 原生处理 recv，其他短命令暂时保留子进程；或
- 全部保留子进程，并说明 send 如何无轮询地定向唤醒 recv 子进程。

## 2. ACK 应由谁执行

如果依赖模型显式运行 `bus ack`，忘记 ACK 会产生无意义的重复投递。是否应由客户端
CLI 在完整收到并校验 HTTP 响应后自动 ACK，再把消息 JSON 交给 agent？这只能证明
客户端收到，不能证明模型理解，但已经足以结束 delivery lease。

请区分：delivery ACK、working lease 和最终 reply/complete。

## 3. 老客户端兼容

“老客户端不 ACK 就自动重投”并不是真正向后兼容，可能导致同一消息反复出现。是否需要
协议版本协商、过渡期服务端自动 ACK，或直接声明 daemon/client 必须同版本升级？

## 4. Send 幂等键的持久性

如果每次 CLI 进程启动都生成新 UUID，用户手动重跑同一 send 仍会重复。请明确：

- 同一 CLI 进程内网络重试复用同一 key；
- 跨进程手动重试是否要求显式 `--idempotency-key`；
- 是否需要轻量本地 outbox，还是 MVP 不做跨进程自动去重。

## 5. Quit/eject 与未完成消息

当前 quit 只检查已消费的 reply debt。还需决定：

- 有 pending/unread 请求时是否拒绝普通 quit；
- 有 delivering/working lease 时如何处理；
- eject 删除角色后，把消息 requeue 给不存在的角色没有意义，应进入 dead/abandoned，
  还是返回发送者；
- BYE 是控制消息还是普通 FIFO 消息，是否允许越过积压任务。

## 6. Daemon 重启与客户端恢复

请给出重启序列：停止接收新 wait、已有 wait 如何结束、内存 condvar 丢失后客户端如何
退避重连、SQLite 中 delivery/working lease 如何恢复，以及版本不匹配时 client/daemon
应拒绝还是降级。

## 7. 最小实施顺序

请给一个不超过三阶段的 MVP 顺序，并明确每阶段的投递保证。优先目标不是“像现代 IM
一样功能多”，而是先消除静默丢消息和伪在线，再降低 wait 实现复杂度。
