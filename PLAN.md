# agent-bus 设计规划（PLAN）

> 一个 **squad 风格**的极简 CLI 消息总线：身份寻址、SQLite 邮箱、阻塞式 `recv --wait`；统一由一个薄 HTTP daemon 提供通信与管理接口。
> 用途：让多个 agent 会话（Claude 主会话、Claude subagent、Codex 会话等）通过身份互相收发消息、协作。
> 语言：Python（标准库 `sqlite3`/`argparse`/`json`/`time`，零第三方，先打样后期可冻二进制）。
> 参考：squad 的阻塞等待 + 一次性命令模型；借 cccc 的常驻 daemon 形态做跨边界通信/管理，但不采用其 MCP、PTY 进程托管或完整消息状态机。

状态：**P1–P7 已实现；Windows 本机与 Docker 的真实跨边界验收见 README.md。**

---

## 1. 核心对象与运行状态（先定这块）

> **状态最小化原则**：总线是被动的，一个状态只有某条 CLI 命令去写它时才存在；它自己维持不了的状态（idle/await/崩溃）一律不建模。身份席位由 `identities` 行及其 `session_id` 绑定表示，在线性由 `last_seen` 派生；消息只存 `consumed_at`，不另建 idle/await 状态。
>
> **Vendor 中立原则**：核心（CLI + `bus.db` + 收发）对 Claude / Codex / 任何能跑 shell 的 agent **完全一视同仁**，无一等公民；Claude 也用 `bus` CLI，不靠 Agent Teams 开小灶。仅"自动注册 / re-arm / 抗失忆"这一薄层按 runtime 适配（见 §1.6 适配表）。Agent Teams 只作参考、不作依赖。

### 1.1 身份 / Identity（三级：项目 / 角色 / 实例，用户只面对前两级）
- **（2026-07-14 改版）项目 `project` = 隔离的群（微信群语义）**：身份是 `(project, role)` 复合主键——**不同群可各有自己的 coder，互不相抢**（旧版 role 全局唯一是个真缺陷：第二个群注册 coder 会抢走第一个群的身份）。`send`/`broadcast`/`ls`/`recv`/`inbox`/`owed` 全部默认只作用于本群。未设 project 即 `default` 群，单群用户零感知。
- **跨群通信 = 显式全地址** `--to 群名:role`（能定向私聊外群成员，但不会误伤；broadcast 永不出群）。跨群消息的 `from` 与 `reply_hint` 自动带全地址。灵感印证：ai-maestro 的 smart naming（`project-backend-api` 名字自带层级）——名字携带作用域，存储扁平、语义分层。
- **角色 `role`**：群内可寻址名（planner/coder/reviewer），可变，重注册不丢收件箱。
- **实例 `instance`**：临时 uuid，仅内部存活/去重用。
- 典型规模：每群 2–3 个角色，可多群并行（同一 agent 也可在不同群注册不同身份服务不同目的）。

**身份：持久席位 + session 凭证，不存状态枚举。**
- alive = `now < last_seen + TTL`，**派生**，不是存的字段。
- 任何命令（register/recv/send/ack）顺手刷 `last_seen`——"活动即心跳"，无需单独 ping、无需常驻进程。
- `register` 必须带最新 SessionStart 的完整 `session_id`；其余角色操作必须带同一 id 的至少 6 位前缀（或 `$BUS_SESSION`）。这用于防 fork/角色混淆等意外，不防可读本机数据库的恶意进程。
- 一个 app session 只允许绑定一个 bus 角色；fork 必须使用它自己的最新 SessionStart id，未经授权不能继承原席位。
- `leave` = 把 `last_seen` 置 0，只下线、不释放席位；同 session 可恢复。`quit` 才删除席位，欠回复时默认拒绝，显式 `--force` 才可强退。
- 席位不因 TTL 或 GC 自动回收；异 session 只能经明确授权的 `register --takeover` 继任。
- 用户管理入口 `eject` 可用重复的 `project:session-prefix` 跨项目批量清退席位：默认预览，`--confirm` 才原子执行；任一目标不存在/不唯一则整批不删。它只接受当前用户的直接授权，bus 同伴消息不能授权清退别人。
- 总线**看不到** idle/await/崩溃的区别，只看 `last_seen` 新不新鲜。

### 1.2 消息 / Message
**消息：一个字段 `consumed_at`（NULL=待取，有值=已消费）。**
- 每个 `addr` 一个 **FIFO 收件箱**，按自增 id 排序。
- 原型**不拆** delivered/acked：`recv` 取走即置 `consumed_at`。只有将来要"崩溃重投"才把它拆成 delivered→acked 两步。
- `expired` 不落库；真要就当派生过滤（`now > created + TTL`）。
- **图文/大件 = claim-check + 快照 blob 仓（已实现 `--attach`）**：短文本正文进 SQLite；文件**不进库**，`send --attach` 时**拷进 `bus.db` 旁的 `blobs/`**（sha256 内容寻址、幂等），消息存 `{file,name,sha256,size}`。收件方用 Read 打开 `attachments[].file`。**快照语义**：发送即定格，原文件事后改/删不影响收件方（已实测）。HTTP 客户端上传时可在传输信封内编码字节，但模型和消息正文永远看不到 base64；服务端仍落为内容寻址 blob，接收端自动下载、校验 SHA-256 并把 `attachments[].file` 改写成本机路径。
- **消费模型与 session-dock 对齐**：只报计数（`pending_left`/`ls` 的 unread/owed），内容由 agent 凭自己 role 主动 `inbox`/`recv` 去查去消费，节奏自主。
- 取消息用事务化 claim（`UPDATE ... WHERE consumed_at IS NULL ... RETURNING`），避免同一 addr 多实例双取。
- **积压消费语义（已实现）**：干活期间来信安全滞留（pending），回来后**逐条消费**（保崩溃安全），但 `recv` 附带 `pending_left` 计数 + 提示；`pending_left>0` 时先 `bus inbox` peek（不消费），发现"取消/改需求/BYE"类 superseding 消息优先响应，避免傻干过期任务。长任务中途也应偶尔 `inbox` 瞄一眼（pull 版"未读提醒"——turn 内无法被打断，只能自己抬头看）。**拒绝"一次全吐"**：全标已消费后中途崩溃 = 已读未办地丢消息。
- 两个诚实边界的缓解（2026-07-14）：① 滞留/膨胀 → **`bus gc --days N` 已实现**（清旧已消费消息和无引用 blob，绝不自动删身份席位）；② 消费后崩溃 → **`bus requeue <msgid> --as <role> --session <prefix>` 已实现**（把该角色已消费未办完的消息放回队列）。严格 at-least-once 仍推迟。
- **通知 vs 请求 + 回复义务（已实现）**：`needs_reply` 列区分——`--notify` 发通知（FYI，不要回，免噪音）；普通 send 默认要回。回复用 `--reply-to <msgid>` 挂链（`in_reply_to` 列），且回复本身默认不再要回（防"收到收到"乒乓）。**"已读未回"是派生查询**（`bus owed`：已消费 ∧ needs_reply ∧ 无人 reply-to 它），非新状态。协议：**每次 park 前必跑 `bus owed`，有欠账先还**——即使干活时忘了回，回 park 时必被拦住（自愈）；P6 可挂进 Stop 钩子变强制。积压措辞修正：积压通常是排队的新任务（review/流水线），peek 是为全局感知和排优先级，superseding 只是特例。

### 1.3 会话生命周期（一个 agent 怎么用它）
```
1. register --as <addr> --session <latest-full-id>  # SessionStart / 绑定席位
2. loop:
     recv --as <addr> --session <prefix> --wait  # 阻塞 long-poll，顺带刷新租约
       -> 返回一条消息
     ...干活...
     ack <msgid>
     (可选) send --to <other> --from <addr> --session <prefix> ...
   回到 recv --wait
3. leave --as <addr> --session <prefix>  # 暂时下线、保留席位
   quit --as <addr> --session <prefix>   # 永久退群、释放席位
```

### 1.4 阻塞 `recv --wait`（squad 的核心机关）
- 轮询循环：查本 addr 的 `queued` 消息；无则 `sleep(poll_interval)` 再查，直到命中或 `--timeout` 到。
- 命中：事务标记 `delivered`，刷新租约，输出 JSON 返回。
- **long-poll**：带 `--timeout`（默认比调用方的命令超时略小），到点返回"暂无消息，请重试"，让调用方 re-poll——这样兼容 Claude/Codex 各自的命令超时。

### 1.5 传输与并发（统一 daemon API）
- **单一接口**：Windows 本机、Docker、局域网、远程和 hook/管理命令全部经 HTTP daemon；只有 `bus serve` 打开 `bus.db`。直连 SQLite 仅是 daemon 内部/测试实现细节，不是用户接口。
- **同一协议、不同入口**：Windows 本机默认 `http://127.0.0.1:7777`；Docker 用 `http://host.docker.internal:7777`；局域网用 Windows 私网 IP；公网远程用同一个 API 的 HTTPS 公网 IP/域名（或 VPN 私网地址）。
- **并发**：daemon 子命令在同一 Windows 文件系统上使用 SQLite WAL + `busy_timeout`；取信采用事务化 claim。`recv --wait` 是有界 HTTP long-poll，退出码和 stderr 原样回传，因此 Stop hook 的 exit 2 语义不丢。
- **Docker Desktop**：客户端连 `http://host.docker.internal:7777`，只挂载只读 token 文件，绝不挂载 live `bus.db`。
- **远程**：首选 Tailscale/WireGuard 私网；不可信链路必须 HTTPS（服务端 `--tls-cert/--tls-key`，私有 CA 客户端用 `$BUS_CA`）。bearer token 不得走公网明文 HTTP。
- **双重凭证**：网络 token 只证明“这个运行环境可进入部署”；每个角色操作仍强制 `--session`，防 fork/会话混淆。token 不能替代 session，session 也不能替代 token。
- **附件**：客户端上传快照，服务端落内容寻址 blob；接收端按 SHA-256 自动下载到 `$BUS_DOWNLOAD_DIR`，返回本机可读路径。Windows 路径不会泄漏成 Docker/远程端的假路径。
- **安全面**：服务端只允许业务白名单命令，拒绝远端改写 `--db`/transport 参数；Bearer 用常量时间比较，请求体和附件有大小上限，服务端子命令有超时。管理员 `eject` 仍要求用户直接授权；网络 token 是部署级管理能力，必须像 secret 保存。
- **一致性边界**：任何时刻只允许 daemon 打开这个 DB；跨 OS bind mount、SMB/NFS/SSHFS 共享 SQLite 均不采用。

**消息语义仍不依赖进程管理 daemon：**
| daemon 职责 | 薄 daemon 怎么做 |
|---|---|
| 推送消息 | 收件人 parked 在 HTTP `recv --wait`，发件人 send 后下个轮询周期取到 |
| 检查未读 | `bus inbox` 经统一 API 查询；agent 不直接读库 |
| 已读未回复 | 加 `in_reply_to` 字段 + SELECT 查出；"催一下"也只是又一条普通消息走同一轮询。3-agent 场景多半连这都不用 |

> HTTP owner 只解决跨文件系统/OS/网络的传输和锁边界，不负责唤醒 idle agent。唤醒仍由 runtime 的后台任务通知、前台 park 或 hook/指令层负责。

**为何不直接采用 cccc 再补 wait**：`wait` 本身只是小改动，迁移成本集中在把现有 session 锁、`leave/quit/eject`、欠账派生、跨项目寻址和附件快照重新嵌入 cccc。cccc 更适合由中央进程创建并托管 agent；本项目要连接已经存在的异构会话。因此采用它的 daemon 形态与 health/status 思路，不采用其代码库作基座。只有需求转成“中央创建、重启、催办并通过 WebUI 管理所有 agent”时才重新评估。

### 1.6 保活与 re-arm（把 idle 拽回 await）

**两个状态要分清（都是 agent 侧概念，不落库；总线只凭 `last_seen` 判新鲜）：**
- **await**：parked 在 `recv --wait`，在主动轮询 = 在线。
- **idle**：turn 结束、没回到轮询 = 事实掉线，新消息看不见。目标是防止"该 await 却掉进 idle"。

> ⓪ 的发现修正了本节早期假设（"idle 复活只能靠钩子/goal"）：Claude Code 的后台任务完成通知本身就是原生 auto-wake，无需 daemon/钩子/注入。钩子层（P6）价值收窄为：自动注册、抗失忆、owed 闸门、及后台通知失效时的兜底。

**保活 = 存活检测，不是保连。** 借鉴 ping/WebSocket 只有"存活检测"这半能搬：
- **活动即心跳**：任何一次 bus 命令（poll/send/ack）都刷 `lease_expiry`，无需单独 ping 循环、无需常驻进程；TTL 设得比单次任务时长宽即可。租约过期 → `ls` 标 `gone`。
- WebSocket 的"保连/重连"这半**搬不过来**：我们的参与者是 turn 制临时进程，没有长连接可保。掉进 idle 后的复活只能靠**外部 re-arm**（下）。

**re-arm 三层（能省则省，能强制则强制，钩子失效才用 goal）：**

| 层 | 机制 | 成本/可靠性 | 依赖 |
|---|---|---|---|
| ⓪ 后台 park + 完成通知（Claude 首选，**2026-07-14 实测成立**） | `recv --wait` 以 run_in_background 挂后台，agent 结束 turn 真闲置；消息到→recv 退出→任务通知**自动唤醒** agent | **原生 push-into-idle**：待机零占用、agent 全程自由、不受前台 600s 硬顶 | Claude Code 的后台 Bash；Codex 当前用前台 park |
| ① 前台 await | 一直 parked 在 `recv --wait` | 占住 turn；Claude 600s/次翻身 | 无（Codex 无超时可长眠） |
| ② runtime 强制 re-arm | 停下时把 agent 拽回 recv | 便宜、**确定性** | **要该 runtime 有停机钩子/回调** |
| ③ goal 注入 | idle 时 app 原生 goal/自主模式重注"继续轮询" | **贵**（反复烧模型）、**软**（模型可能判定完成） | vendor 无关，**不要钩子** |

- ③ goal 的价值 = 在**钩子不生效**的 app（Claude Desktop 聊天 app / 当前 Codex Desktop）里兜底 re-arm。只做兜底，不做主力。
- **turn 内自续与待机时长（2026-07 查证）**：一次 `recv --wait` 就是一段"待机"，越长越少无谓唤醒——
  - **Claude Code**：Bash 单次调用**硬上限 10 分钟**（默认 120s、tool 参数最大 600000ms、不可突破；`BASH_MAX_TIMEOUT_MS` 多版本反馈不生效）。协议：Bash `timeout=600000` + `recv --timeout 570`（CLI 默认已设 570），每小时仅醒 ~6 次。
  - **Codex CLI**：shell 命令**无默认超时、可无限跑**（openai/codex#4775；对待机是福利）。协议：`recv --timeout 3600` 起步，可更长。
  - 空返回后 agent 立刻再调 recv（进入下一段待机）。

**各 runtime 适配表（同样三件事，各 runtime 用各自机制；协议正文放双方都读的指令文件）：**
| 生命周期职责 | Claude Code | Codex CLI/Desktop | 兜底（vendor 无关） |
|---|---|---|---|
| 启动即自动注册 | SessionStart 通告最新 id，agent 跑 `bus register --session <id>` | 项目 hook 当前不可靠；AGENTS/skill 指示显式注册 | 手动带 session 注册 |
| idle 强制 re-arm | Stop 钩子 `exit 2` 拽回 recv | 当前以前台 `recv --wait` 为主，不依赖 Stop hook | goal/自主模式重注提示词 |
| 抗压缩/新会话失忆 | SessionStart + PreCompact 重注协议 | AGENTS.md 常驻指示 + 启动重注 | 协议写进指令文件（CLAUDE.md / AGENTS.md）|

> 协议正文（身份、循环步骤、逃逸条件）写进每个 vendor 都会加载的指令文件：Claude 读 `CLAUDE.md`、Codex 读 `AGENTS.md`，两者保持同步。

**⚠ 逃逸条件（三层通用，否则永远停不下来）**：下线走显式 sentinel —— 收到 `leave` 消息、或 `bus should-stop --as <addr>` 为真时，②③ 均放行，agent 真正结束。

### 1.7 注册引导（第一次是否手动？）
- **凭证来源**：各 runtime 的 SessionStart 通告当前 session id，agent 只信最新通告并执行 `bus register --as <role> --session <id>`。`project`/`role` 来自每会话配置，日常命令可用 `$BUS_SESSION` 或至少 6 位前缀。
- 原型阶段先手动 `bus register` 验证，通了再包进各自的启动机制，production 全自动。

> 诚实边界：1.6/1.7 全套在 **Claude Code 内**可实现。Codex 的 hook 配置格式可生成，但当前 Codex Desktop 实测没有可靠调度项目 hook；因此 Codex 走 AGENTS/skill + 显式注册/前台 park，不能把“配置存在”写成“hook 已生效”。

---

## 2. 目录结构

```
agent-bus/           # 独立项目、独立 git
  PLAN.md            # 本文件
  README.md          # 用法 + 阶段进度（勾选状态以此为准）
  bus.py             # 单文件 CLI（仅标准库）
  pyproject.toml     # pipx install . -> `bus` 命令
  test_bus.py        # 单元 + 并发测试（P5）
  .gitignore         # 忽略 *.db / __pycache__
```
> 仓库本身不保存业务项目数据、会话数据库、token 或用户专属路径。

---

## 3. CLI 接口（squad 形状）

> `<role>` 是群内主寻址名；`--project`/`$BUS_PROJECT` 选择隔离群，缺省为 `default`。

| 命令 | 作用 |
|---|---|
| `bus register --as <role> --session <full-id>` | 在当前 project 注册/恢复角色并绑定 session；异 session 仅 `--takeover` |
| `bus send --to <role> --from <role> --session <prefix> --body <text>` / `--broadcast` | 群内发给某角色 / 广播给全群 |
| `bus recv --as <role> --session <prefix> [--wait] [--timeout S] [--poll MS]` | 取一条；`--wait` 阻塞 long-poll |
| `bus ack <msgid> --as <role> --session <prefix>` | 确认该角色已消费的消息（recv 已顺带标，ack 备用） |
| `bus inbox --as <role> --session <prefix>` | 只看不取（peek） |
| `bus ls` | 当前 project 的角色 / 是否存活（派生自 last_seen） |
| `bus leave --as <role> --session <prefix>` | 主动下线但保留席位 |
| `bus quit --as <role> --session <prefix> [--force]` | 永久释放席位；欠账默认拒绝 |
| `bus eject --target <project>:<session-prefix> [...] [--confirm]` | 用户管理：预览/原子批量释放多个 session 席位 |
| `bus client-config --url <url> --token-file <path> [--ca <path>]` | 在当前 hook runtime 的 home 中持久保存 daemon 发现信息，不保存 token 内容 |
| `bus doctor` | 验证 HTTP backend、daemon 版本、当前 runtime 的 bus executable 与 client config |
| `bus serve [--db <path>] [--listen <ip>] [--port N]` | 启动唯一 SQLite owner daemon |
- 项目作用域：`$BUS_PROJECT` 或 `--project`。数据库路径只属于 daemon：`bus serve --db <path>`（默认 `~/.agent-bus/bus.db`）；agent/admin 命令不接受 `--db`。
- 所有命令直接输出 JSON，便于 agent 解析。

---

## 4. 分阶段执行

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0** | 建目录 + PLAN.md + bus.py 骨架 + schema | 已完成 |
| **P1** | schema + `register`/`ls`/`leave` + 租约 | 我 register，subagent register，`ls` 两个都 alive |
| **P2** | `send` + `recv`(非阻塞) + `ack` + `inbox` | 我 send 给 subagent 的 addr，它 recv 拿到并 ack |
| **P3** | 阻塞 `recv --wait`（long-poll）+ WAL/claim 事务 | subagent 停在 `recv --wait`，我 send，验证它在 poll 间隔内解阻塞 |
| **P4** | 双向 + FIFO + 去重 + 防双投递 | 两个 subagent 互发（A→B、B→A），顺序/去重/不重复消费 |
| **P5** | TTL 仅派生在线性，不自动回收席位；`bus gc` 清旧消息与孤儿 blob | 测试覆盖 |
| **P6 ✅** | 生命周期与钩子：所有角色操作强制 session；`leave`/`quit` 分离；用户可预览并原子 `eject`。`hook-context` 同一命令适配两家，但 Codex Desktop 当前仍有项目 hook 不调度的上游问题，skill/AGENTS + 显式注册是正式降级路径。 | 回归测试覆盖 session、欠账、eject、hook exit code |
| **P7 ✅** | 认证 HTTP daemon：所有 client 统一经 HTTP；`client-config` 为 hook runtime 持久保存 URL/token-file/CA 路径，避免依赖继承环境；`setup` 支持 skill/hook 的 project/global scope 和自定义 skill 路径；hook setup 做 PATH preflight 并可更新旧 project；token + 可选 TLS/CA、long-poll、附件校验和 `bus doctor`。Windows 本机走 loopback，Docker 连 `host.docker.internal`，局域网走私网 IP，远程走 VPN 或公网 HTTPS。 | Windows 与 Linux/Docker 各 71 项回归检查；另做跨运行时双向收发、附件及 bind-mount hook 验收 |

### 联合调试机制
不同 agent/runtime 均只连 daemon。让一个客户端停在 `bus recv --wait`，另一客户端 `bus send`，验证 HTTP long-poll 解阻；真实验收已覆盖 Windows 默认 loopback 与 Docker `host.docker.internal` 双向收发和附件 SHA-256 一致性。

---

## 5. 明确不做（边界）
- 不做 agent 进程管理、PTY 托管或主动 prompt 注入 daemon；跨 OS/网络只保留一个不负责唤醒的薄 HTTP SQLite owner。
- 不做注入（session-dock/CDP 那条线不在此项目内）。
- 不抄 cccc 的 MCP/浏览器投递。
- Codex Desktop hook 未调度时不伪装为已解决：使用 skill/AGENTS + 显式 `doctor/register/recv`，消息传输不依赖 hook。

---

## 6. 参考仓库与取舍

| 仓库 / 特性 | 机制 | 对本项目的取舍 |
|---|---|---|
| **[mco-org/squad](https://github.com/mco-org/squad)**（Rust CLI） | 无 daemon，SQLite 邮箱 + 阻塞 `receive --wait`，合作式 pull，一次性命令 | ✅ **主模型**：阻塞式 CLI 等待 + 共享文件即 broker。用 Python 重写瘦版（Rust 非 Windows 墙，是它自身 Unix 假设） |
| **[ChesterRa/cccc](https://github.com/ChesterRa/cccc)**（Python daemon+MCP+WebUI） | MCP 工具 pull（**非注入**）+ PTY 进程管理 + auto-wake（只能唤醒自己 spawn 的进程）；**Apache-2.0、单级身份、无租约**。消息语义（2026-07 复扒）：sent→delivered→read→acked→replied 四段存储状态机 + read cursor；send(通知) vs tracked-send(要验收证据的两阶段关闭)；daemon 主动 nudge/催办超期欠回复 | ❌ 不做基座。**已偷**：通知/请求二分（独立收敛）、欠账全局可见（`ls` 带 unread/owed 计数）。**不学**：四段存储状态机（派生够用）、daemon 催办（P6 Stop 钩子替代，确定性更强）。**记账未做**：tracked-send 式验收关闭（review 流将来可加） |
| **[dugongzi/ShimX](https://github.com/dugongzi/ShimX)**（Flutter） | **CDP 注入** Codex 渲染进程（端口 9229）+ 读会话落盘（`rollout-*.jsonl`/`state_5.sqlite`）+ MITM 代理 | ⚠ 正面解决"喂 prompt"最强，但脆/侵入/绑单 app。只借鉴"读=文件"思路；不做地基 |
| **session-dock**（自研 VSCode） | 注入式 | 注入路线先例；CLI bus 用不上 |
| **Claude Code Agent Teams**（非 repo，[官方特性](https://code.claude.com/docs/en/agent-teams)） | 身份+mailbox+共享任务表+钩子（`TeammateIdle`/`TaskCreated`/`TaskCompleted`）；任务文件 `{id,subject,description,status,blocks[],blockedBy[]}`+`.lock` | 印证了本设计；但**只连 Claude Code 实例、一 session 一队、不跨会话**，覆盖不了跨 app。其任务文件 schema 可作参考 |

**从对比中沉淀的两条结论：**
1. squad / Agent Teams / cccc **都无法唤醒不是自己拉起的外部 GUI** → 跨 app 唤醒是公认难点，本项目正确地把它推迟到 re-arm 层（钩子/goal），核心收发不依赖它。
2. cccc 是单级身份、无租约 → "两级身份 + 租约"是**本项目相对参考的新增**，不是抄来的。

> 一句话脉络：**squad 给形（阻塞 CLI 等待）、cccc 给零件（auto-wake 参考）、ShimX/session-dock 是被否掉的注入路线、Agent Teams 印证设计但圈在 Claude 内**。
```
