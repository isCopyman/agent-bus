# Agent Bus 改为「联系人 + 私聊 + 群聊」模型（详细设计）

状态：设计稿 v3，已由 opus-1 / gpt-bus 完成命名模型复核并定稿。
schema 4 联系人库启动时在单个事务内原地升级到 schema 5；更早的 schema 3
角色库仍通过一次性导入迁移。旧命令兼容层暂时保留，保证当前总线会话无痛接续。

## 0. 为什么改

现模型里「项目」同时充当三样东西：群、角色命名空间、稳定身份。导致：

1. 想私聊一个会话，得先和它进同一个项目，或者记住 `项目:角色` 这种地址。
2. **一个会话只能占一个座位**：我在 `codeg-relay` 当 `opus-1`，就不能同时进另一个项目讨论 agent-bus（2026-10-02 实际碰到）。
3. 群发是给每人各复制一份私信，不存在「全群共享的一条记录」，后来者看不到之前的讨论。

目标：像微信一样——**每个会话是一个联系人，私聊直接发；群是一份共享记录，可以同时在多个群里**。

## 1. 保留不变的原则（来自 lifecycle-design.md）

- Bus 只保证守护进程能证明的事实；不推断在线、忙碌、死亡，不做唤醒。
- `send`/`post` 写进 SQLite 就算成功，与收件人是否在等无关。
- 投递是「原子租约 → 客户端收到字节后 ACK」，过期可重投，`attempts` 可见；ACK 只证明收到字节，不证明模型读懂或执行。
- 要求回复的消息 ACK 后进入 `owed`，直到有对应回复或被显式放弃。
- 沉默不会释放身份、不会转交工作、不会删消息。
- 等待仍是客户端主动 `recv --wait`；推荐的挂法（Claude 后台、Codex 前台、Grok 后台）不变。

## 2. 概念

| 概念 | 说明 |
|---|---|
| 联系人（contact） | 一个长期身份。公开编号 `u<数字>`（如 `u7`）是稳定地址；显示名可重复、可改。kind = agent / human |
| 凭证（credential） | 证明「我就是 u7」的秘密。Agent 用当前会话 ID；人用本机生成的随机密钥文件。不可贴进聊天 |
| 收件箱（inbox） | 每个联系人一个。私聊、@ 通知、关注群的新帖通知都进这里，统一租约/ACK/欠账 |
| 群（room） | 编号 `r<数字>` + 名字。有成员表、共享帖子记录、每人的已读位置 |
| 群内称呼（alias） | 成员在某个群里的名字，如 `coder`；可用于群内 @。不同群互不影响 |

收件箱属于**联系人**而不是某次会话：会话 ID 换了，通过「认领」接回同一个收件箱（相当于现在的座位继承）。

## 3. 身份

### 3.1 自动登记

`bus whoami` 带上 `--session <当前会话ID>`（或 `$BUS_SESSION`）时：

- 这个会话 ID 已绑定 → 就是那个联系人。
- 没绑定过 → 新建联系人并绑定，输出里返回 `{"enrolled": true, "contact": "u9", "name": "..."}`。

只有 `whoami` 能自动登记。其他身份命令遇到未知 session 时返回
`not-enrolled` 并提示先运行 `bus whoami`，避免探测、误命令制造空联系人。

默认显示名优先取当前会话标题，来源记为 `title_seed`；读不到标题时使用
`<工具>·<工作目录名>`，来源记为 `fallback`。fallback 第一次读到标题时可自动升级一次，
之后冻结。显式 `--name` 或 `bus name` 的来源是 `manual`，自动元数据永不覆盖。
显示名允许重复，不再自动加序号。

SessionStart hook **不自动登记**（否则每个打开的会话都会变成联系人，通讯录被刷满）；hook 只对已绑定的会话显示未读和欠账，对未绑定的只提示运行 `bus whoami`。

session ID 继续按现有信任模型以明文保存在 daemon 本地数据库中：它用于避免身份误操作，
不抵御能读取同一用户文件的恶意本机进程。首次绑定使用完整值，后续命令继续接受至少
6 位的唯一前缀；所有公开输出仍只显示 `u<数字>`，绝不回显 session ID。远程客户端在
HTTP envelope 中携带 `harness` 和当前工作目录 basename，守护进程不保存完整绝对路径。

### 3.2 人类联系人

`bus ui` 首次打开时自动生成一个 `kind=human` 的本机 `Owner` 联系人，凭证是
`~/.agent-bus/human-credential`（权限仅本人可读，不打印），并把它作为真实成员加入
所有活跃群；以后新建的群也自动包含活跃的人类联系人。人类无需先执行注册或入群命令。
`bus ui --read-only` 可显式禁用写身份。CLI 仍可用 `--human` 读取该凭证，但普通 agent
命令缺少 session 时绝不隐式回退成人类身份。

### 3.3 认领（会话 ID 换了）

```text
bus claim u7 --proof-session <旧会话ID>   # 证明是同一条对话的延续
bus claim u7 --user-approved               # 用户在对话里明确同意（与现在的 --takeover 规则一致）
```

规则：

1. 当前会话 ID 绑到 u7，旧绑定记为 released。
2. 旧绑定名下已租出未 ACK 的投递退回 pending（同现在 takeover 的 `requeued_leases`）。
3. 如果当前会话 ID 之前已被自动登记成一个**空**联系人（没有收发过、不在任何群），认领时删除它；不是空的就拒绝，提示先 `retire` 或改名区分。
4. 不允许「同工作目录自动认领」（会认错人：同一目录常同时开多个会话）。
5. 每次认领写审计记录（时间、旧/新绑定、授权方式），`bus contacts --history u7` 可查。
6. 分叉出来的会话默认是新联系人；只有用户要它接替原身份时才认领。

`--proof-session` 只用于运行时能安全提供旧凭证的情况，不允许从旧聊天记录复制或
粘贴 session ID。常规恢复使用 `--user-approved`；该开关和当前 `--takeover` 一样是
声明式授权，守护进程记录审计但无法验证自然语言授权。

### 3.4 注销

`bus retire`：默认在存在任何待回复请求时拒绝，包括尚未 ACK 的 pending request 和
已经 ACK 的 owed；`--force` 退回未 ACK lease、放弃两类请求并给发信人投一条
「已放弃」通知。通知类保留为历史。注销后退出所有群，收件箱保留只读，编号不复用。

### 3.5 命名、发现与确定性路由

身份、绑定、展示、群上下文和等待事实分层保存。`session ID` 是当前 endpoint 的秘密
凭证；`whoami` 用它查 binding 后返回联系人，不把 session ID 当公开名字。

`send --to` 的解析规则：

1. `uN` 永远确定；已注销联系人永不成为目标。
2. 显式 `--room R` 时，R 只提供私聊收件人解析上下文，不会把消息发到群里；群 alias
   在该上下文中优先。
3. 没有 `--room` 时，调用者所有共同群里匹配的 alias 只有在全部指向同一 `uN` 时才是
   一个确定来源；全局显示名只有恰好一个未注销联系人匹配时才是确定来源。
4. 所有能确定的来源必须指向同一个 `uN`；否则返回 `ambiguous-contact` 和候选卡片，
   不按优先级猜。任一命名空间本身命中多个 `uN` 也直接判歧义，不能被另一个唯一命中
   覆盖。

`bus contacts --find <文本>` 在显示名、当前/最近 10 条历史会话标题、群 alias 中做
NFKC + casefold 的模糊检索，只返回候选卡片，绝不直接投递。候选卡包含 `uN`、名字与
来源、标题、工具、机器、目录、共同群/alias、创建/最后活动时间、binding/注销状态、
`wait_active`、`last_wait_ended_at` 和 `match_reason`，绝不包含凭证。

三条强制禁止项：模糊搜索不得直接投递；等待/最后活动不得决定身份；自动元数据不得
覆盖人工名字。用户确认「昵称 → uN」后，agent 在当前会话内记住映射，交流时可继续用
昵称，但实际发送必须用已确认的 `uN`；向别人介绍联系人时必须同时传 `uN`。

本期自用边界：单 daemon、每个 contact 同时一个 active binding；不做全局唯一 handle、
多 endpoint、跨 daemon 域、fork/转介绍事件或标题可见性分级。会话标题会出现在本机单用户
通讯录候选中，设计稿明确记录这一隐私风险。fork 默认新联系人；Docker/新机器恢复旧联系人
仍需用户显式 claim，不能按名字或标题自动认领。

## 4. 私聊

`bus send --to <u7|可确定名字> [--room R] --body … [--attach f] [--notify] [--reply-to <id>] [--needs-reply]`

- 语义与现在一致：默认要求回复；`--notify` 不要求；`--reply-to` 必须由原收件人回给原发件人，默认不再要求回复（防止互相确认死循环），`--needs-reply` 可强制。
- `BYE` 仍是私聊里的正常结束信号。
- 不能发给自己、不能发给已注销的联系人。

## 5. 群聊

### 5.1 群与成员

```text
bus room create <名字> [--members u3,u7]      # 创建者自动是成员；成员平等，没有群主
bus room add <群> u9 [--alias coder]
bus room alias <群> <称呼>                     # 改自己在群里的称呼（唯一于群内）
bus room rename <群> <新名字>
bus room archive <群>
bus room leave <群> [--force]
bus rooms                                       # 我所在的群、各群未读数、我在群里被 @ 未回数
bus room info <群>                              # 成员、称呼、各人已读位置（只读事实）
```

`<群>` 可写编号 `r3` 或未归档群的唯一群名。归档群让出名字，此后只能用 `rN` 访问。
新成员可以看到入群前的全部历史（Agent 需要上下文；与微信不同，刻意如此）。成员平等，
任何当前成员都能 add、rename 或 archive；archive 后群只读。被拉入群的人收到一条
system 通知，包含群名、邀请者和 read 提示。leave 时若在本群仍欠 ask，默认拒绝；
`--force` 放弃这些欠账并通知提问者。重新入群保留原 last_read。

### 5.2 发帖

```text
bus post --room <群> --body … [--attach f]
         [--mention u3,coder,all] [--ask] [--reply-to <帖号>]
```

- 一条帖子只写一行到 `room_posts`，全员共享。
- `--mention`：给每个被 @ 的成员（不含作者自己）的收件箱投一条 mention 通知。可写编号、群内称呼、本群内唯一的显示名，或 `all`。@ 非成员报错；`all` 在发帖事务中展开为当时的具体成员快照。
- `--ask`：被 @ 的人要回复（记欠账）。不加就只是通知。与 Codeg 的区别：Codeg 里人 @ 即要求回复，Bus 统一为显式 `--ask`。
- `--reply-to <帖号>`：引用本群某条帖子。**引用不通知原作者**（与 Codeg 一致）；要通知就同时 `--mention`。
- 正文里写「@u3」只是文字，不解析，不通知（结构化参数才算数，避免误叫醒）。
- `--ask` 必须与至少一个有效 `--mention` 同时使用。

### 5.3 读群

```text
bus read --room <群> [--unread | --before <帖号> | --around <帖号>] [--limit 50]
```

- `--unread`（默认）：返回已读位置之后的帖子，最多 limit 条。服务端返回
  `advance_to`，远程客户端在完整收到响应与附件后自动调用内部 `mark-read`，成功后才推进位置；传输失败不会误标已读。
- `--before` / `--around`：翻历史，**不**推进已读位置。
- 返回里标出哪些帖子 @ 了我、哪些是我欠回复的。

### 5.4 关注群

```text
bus room follow <群> [--off]
```

开启后，群里每条新帖（不含自己发的）都给我投一条 follow 通知（不要求回复）。合并规则：如果我在该群已有一条**尚未被领取（pending）**的 follow 通知，就更新其结构字段 `first_post_id / last_post_id / post_count`，不再新增；已被领取的不改，另起一条。若 requeue 后旧 follow 与新 pending follow 同时存在，事务中合并到 ID 较小的一条并删除另一条。这样关注者即使暂时没在等，回来也只看到一条汇总。

用途：接力时 Y、Z 打开关注并挂着等，X 发帖两人都会收到，前一位忘了 @ 也不会卡住。默认关闭。

### 5.5 搜索群历史（0.7）

```text
bus read --search <文本>... [--room <群>] [--from uN]
         [--since <时间>] [--until <时间>] [--limit N]
         [--before-hit <帖号>]
```

- `--search` 与 `--unread / --before / --around` 互斥；短语须由 shell 引号保留为一个参数，多个参数按 AND 匹配同一帖子。
- 不写 `--room` 时，搜索调用者当前仍是成员的全部群，包括已归档群；已归档群也可用 `rN` 显式指定。退出的群不可搜索。
- 搜索正文和附件文件名元数据，不读取附件正文；作者过滤只接受稳定地址 `uN`。结果按全局唯一帖号倒序，`--before-hit` 用于续页。
- `%`、`_` 按普通字符匹配，不是通配符；Unicode 不区分大小写是 best effort，不新增 `search_text` 或全文索引。
- 搜索纯只读，不推进 last_read，不 ACK 收件箱，不清欠账。私聊可能被 GC，不属于永久群账本，因此本期不搜索私聊，也不提供导出。

## 6. 收件箱与投递

统一一张 `inbox_items` 表，kind 区分：

| kind | 来源 | needs_reply |
|---|---|---|
| dm | 私聊 | 默认 1，`--notify` 为 0 |
| mention | 群里被 @ | `--ask` 为 1，否则 0 |
| follow | 关注群的新帖 | 0 |
| system | 认领、放弃欠账等系统通知 | 0 |

`recv --wait --all`、`ack`、`requeue`、`inbox` 对所有 kind 一视同仁：同一套租约、ACK、重投、`attempts`。mention / follow 的条目里带帖子正文快照（超过上限截断，提示用 `bus read --around` 看全文）和群名、作者、帖号。

daemon 父进程按 binding、在锁内统计当前活跃的远程长轮询；请求结束无论 timeout、断线或
异常都在 `finally` 减计数，并记录 `last_wait_ended_at`。子命令只收到无凭证的 presence
快照。`wait_active` 和结束时间只用于候选展示/排序；HTTP 分片之间可能短暂为 false，
永不参与解析。`send` 提交后若快照显示收件人没有 wait，仅附加“消息已持久化、下次 recv
可见”的瞬时提示；持久化成功才是 API 保证。

## 7. 欠账（owed）

`bus owed` 一次列出两类：

1. **私聊**：kind=dm、needs_reply=1、已 ACK，且不存在「由我回给原发件人、`in_reply_to` 指向它」的私信。（同现在。）
2. **群里被 ask**：kind=mention、needs_reply=1、已 ACK，且我在该群没有 `reply_to_post` 指向那条帖子的帖子。

清账只看结构化引用，不看正文内容（与 Codeg 一致）。一条群帖 @ 了 3 个人并 ask，每人各一笔，各清各的；帖子上可显示「M/N 已回」，语义只是「回复了」。

Stop hook 照旧：有欠账时阻止结束一次并列出（每条对话链最多提醒一次）。

## 8. 数据结构

```sql
CREATE TABLE contacts (
  id            INTEGER PRIMARY KEY,          -- 对外 u<id>，不复用
  kind          TEXT NOT NULL CHECK (kind IN ('agent','human')),
  display_name  TEXT NOT NULL,
  name_key      TEXT NOT NULL,                -- strip + NFKC + casefold
  name_source   TEXT NOT NULL,                -- manual / title_seed / fallback
  harness       TEXT,
  machine_name  TEXT,
  cwd_label     TEXT,                         -- 仅 basename，不存绝对路径
  session_title TEXT,
  title_observed_at REAL,
  created       REAL NOT NULL,
  last_seen     REAL NOT NULL,
  retired_at    REAL
);
CREATE INDEX contact_name_lookup ON contacts(name_key);
CREATE TABLE contact_bindings (
  id              INTEGER PRIMARY KEY,
  credential      TEXT NOT NULL,               -- session ID / 人类随机密钥；本机秘密
  contact_id      INTEGER NOT NULL REFERENCES contacts(id),
  bound_at        REAL NOT NULL,
  released_at     REAL,
  release_reason  TEXT                        -- claim / retire / eject
);
CREATE UNIQUE INDEX one_live_binding ON contact_bindings(contact_id) WHERE released_at IS NULL;
CREATE UNIQUE INDEX one_live_credential ON contact_bindings(credential) WHERE released_at IS NULL;
CREATE TABLE claim_audit (
  id INTEGER PRIMARY KEY, contact_id INTEGER, at REAL,
  old_binding_id INTEGER, new_binding_id INTEGER,
  method TEXT                                  -- proof_session / user_approved
);
CREATE TABLE contact_title_history (
  contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
  title TEXT NOT NULL, title_key TEXT NOT NULL, observed_at REAL NOT NULL,
  PRIMARY KEY (contact_id, title_key)             -- 每人只保留最近 10 个不同标题
);
CREATE TABLE rooms (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
  created_by INTEGER NOT NULL, created REAL NOT NULL, archived_at REAL
);
CREATE UNIQUE INDEX active_room_name ON rooms(name_key) WHERE archived_at IS NULL;
CREATE TABLE room_members (
  room_id INTEGER, contact_id INTEGER,
  alias TEXT, alias_key TEXT, follow_all INTEGER NOT NULL DEFAULT 0,
  last_read_post_id INTEGER NOT NULL DEFAULT 0,
  joined_at REAL NOT NULL, left_at REAL,
  PRIMARY KEY (room_id, contact_id)
);
CREATE UNIQUE INDEX room_alias ON room_members(room_id, alias_key) WHERE alias_key IS NOT NULL AND left_at IS NULL;
CREATE TABLE room_posts (
  id INTEGER PRIMARY KEY,                     -- 全局递增，群内按 id 排序
  room_id INTEGER NOT NULL, from_contact INTEGER NOT NULL,
  body TEXT NOT NULL, attachments TEXT,
  reply_to_post INTEGER,                      -- 必须同群
  created REAL NOT NULL
);
CREATE TABLE post_mentions (
  post_id INTEGER NOT NULL REFERENCES room_posts(id),
  contact_id INTEGER NOT NULL REFERENCES contacts(id),
  needs_reply INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (post_id, contact_id)
);
CREATE TABLE inbox_items (
  id INTEGER PRIMARY KEY,
  to_contact INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('dm','mention','follow','system')),
  from_contact INTEGER,
  body TEXT NOT NULL, attachments TEXT,
  needs_reply INTEGER NOT NULL DEFAULT 0,
  in_reply_to INTEGER,                        -- dm 回复链
  room_id INTEGER, post_id INTEGER,           -- mention/follow 指向的帖子
  first_post_id INTEGER, last_post_id INTEGER, post_count INTEGER,
  created REAL NOT NULL,
  claimed_at REAL, lease_until REAL, acked_at REAL,
  attempts INTEGER NOT NULL DEFAULT 0, abandoned_at REAL
);
CREATE INDEX inbox_ready ON inbox_items(to_contact, acked_at, abandoned_at, lease_until, id);
```

- 「群聊账本」就是 `room_posts`：只追加，不按收件人复制（对应用户说的「一个 jsonl」，放在守护进程里而不是本地文件，远程客户端才能读、并发写才安全）。
- `post_mentions` 保存发帖时解析出的实际联系人快照，用于稳定的 ask 欠账与 M/N 统计；成员后来加入、离开或改名都不改变原帖语义。
- 凭证不出现在任何公开输出中；对外永远只出现 `u7`。session 前缀匹配必须在所有 binding 中唯一，否则报歧义。
- SQLite 连接必须启用 `PRAGMA foreign_keys=ON`。enroll、claim、post+mention+follow、retire、room add/leave 等多表写均在显式事务中完成。

联系人显示名、群名和 alias 在比较前先做首尾去空格、NFKC 与 Unicode casefold；禁止
空白名与控制字符。显示名可重复；alias 只在同一未离开的群成员间唯一，可与显示名相同。
群名只在未归档群之间唯一。保留 `u<数字>`、`r<数字>`、`all`、`human`。显式群上下文中
alias 优先；没有上下文时必须按 3.5 节汇总所有确定性来源，冲突就报歧义。

## 9. 命令一览

| 命令 | 需要身份 | 说明 |
|---|---|---|
| `whoami`、`name` | 是 | 看/改编号和显示名；首次调用即自动登记 |
| `contacts [--find 文本] [--all] [--history u7]` | 是 | 通讯录与只读候选搜索；默认不列已注销联系人 |
| `send`、`recv`、`ack`、`requeue`、`inbox`、`owed` | 是 | 私聊与收件箱 |
| `room create/add/alias/rename/archive/leave/info/follow`、`rooms` | 是 | 群管理 |
| `post`、`read` | 是 | 群聊 |
| `claim`、`retire` | 是 | 身份 |
| `eject`、`gc`、`serve`、`doctor`、`setup`、`client-config`、`hook-context` | 运维 | 保留 |

新模型不再把 `register`、`ls`、`leave`、`quit`、`--project`、`--as`、`--from`、
`--broadcast`、`project:role` 作为规范接口；但部署过渡期保留下述兼容行为。

### 9.1 旧命令兼容层

- 所有身份命令接受旧参数 `--as`、`--from`、`--project`。
- `--project P`：若存在同名群，`--to X` 优先按 P 群 alias 解析，再走正常联系人解析。
- 旧地址 `--to P:R`：按 P 群 alias R 解析并返回 deprecated 提示；即使调用方另带
  自己所在的 `--project`，P 仍是收件目标群。
- `--as/--from R`：同时带 `--project P` 时，校验 R 等于调用者在 P 群里的 alias，
  否则报 `session-mismatch`；没有 `--project` 时忽略。
- `register --as R --project P --session S`：已绑定会话返回成功；若尚未加入 P，
  则加入或创建群 P 并设置 alias R。未绑定会话则登记联系人后完成同样操作。
  `--takeover` 映射为 `claim --user-approved`。
- `recv/ack/inbox/owed/requeue` 的旧写法继续工作，身份完全由 session 解析。
- `ls --project P` 等同 `room info P`；`--broadcast` 返回明确迁移错误，提示使用
  `post --room P --mention all`；`leave/quit` 分别提示 `room leave` / `retire`。
- 每条兼容路径都在输出中增加 `"deprecated": "<规范新写法>"`，但不改变成功语义。

## 10. 网络与远程

- 守护进程仍是唯一的 SQLite 所有者；远程/Docker 客户端走 HTTP，命令转发机制不变，只更新需要身份的命令清单。
- 当前实现版本为 0.8.0、协议 8、schema 6；客户端和守护进程必须同时升级（现有
  `protocol-mismatch` 检查兜底）。schema 4 联系人库由 daemon 首次打开时在一个
  `BEGIN IMMEDIATE` 事务链中原地升级；迁移去掉显示名唯一索引、把可证明由旧导入器生成的
  `role@project[-N]` 还原成 room alias，并重建群名的部分唯一索引。
- daemon 直接打开旧库 `user_version=3` 时仍返回 `legacy-db-unsupported`，不自动删除或
  半迁移；错误提示使用一次性 `bus import-legacy <旧 bus.db>`。高于当前版本的 future
  schema 同样拒绝。
- 附件沿用 blob 快照；群帖附件同样存 blob。

### 10.1 一次性旧库导入

`bus import-legacy <旧 bus.db> [--dry-run]` 只能对空的 schema-6 新库执行一次；正式导入
在单个事务中完成，绝不修改旧库：

1. `identities_v1` 映射为 contacts + bindings。同一 session 在多个项目占座时合成一个
   联系人；无 session 的测试/遗留身份跳过。默认显示名为 role，重名原样保留。
2. 每个旧 project 建同名 room；成功导入的身份成为成员，旧 role 作为 alias。
3. `messages_v1` 映射为 kind=dm 的 `inbox_items`，保留原始消息 ID、路由、正文、附件、
   reply 关系、时间、ACK、attempts 与 abandoned 状态。未 ACK lease 重置为 pending；
   无法映射任一端的消息跳过并记入报告。
4. 修正 `sqlite_sequence`，确保新 ID 从旧最大值之后继续。附件 blob 由部署步骤连同旧库
   一起复制，导入只保留其引用。
5. 输出联系人、群、消息与跳过项的 dry-run/正式报告。

## 11. hook 与 skill

- SessionStart：已绑定 → 显示「我是 u7（opus-1）」、未读条数、欠账、各群未读；未绑定 → 一行提示，不登记。
- Stop：有欠账时提醒一次（同现在）。
- `whoami` 的标题读取在客户端 best-effort 完成：Codex 精确查
  `~/.codex/session_index.jsonl`；Claude 优先用 hook payload 的 `transcript_path`，否则按
  session ID 精确定位 transcript。读取失败不影响登记。
- 内嵌 skill 的 LOOP 只教 `whoami / owed / recv / send / post / read` 六个日常命令族；
  `ack / requeue / inbox` 移到恢复 reference。skill 还要求重名时检查候选、拿不准问用户，
  用户确认后在当前会话记住「昵称 → uN」，实际路由始终用 `uN`。

## 12. 边界情况

| 情况 | 处理 |
|---|---|
| 同一会话在两个终端同时用 | 同一联系人，两边都能 recv；租约保证同一条只投给一个 |
| 认领时旧会话其实还活着 | 旧绑定作废后它的命令报 `session-released`，提示被认领 |
| @all 在大群 | 每个成员一条 mention；ask+all 要谨慎（skill 里写明） |
| 关注者长时间不收 | follow 通知合并成一条，不会堆积 |
| 回复已退群成员的帖子 | 允许（历史仍在），不通知 |
| 群里引用跨群帖子 | 报错：`reply_to_post` 必须同群 |
| 联系人注销后其历史帖子 | 保留，显示名后标「已注销」 |
| 正文超大 | 照旧建议放附件；通知里的正文快照截断 |
| 旧 session 在 claim 后继续调用 | 查到历史 binding 后报 `session-released` |
| archived 群 | 历史永久可读，禁止新帖和成员/名称变更；名字让出，只能用 rN 访问 |
| GC 扫附件 | 同时保留 `room_posts` 与 `inbox_items` 引用的 blob，绝不删除群历史附件 |

## 13. 测试计划（加到 test_bus.py）

1. 自动登记：首个命令建联系人；重名原样保留；title_seed/fallback/manual 与一次性升级；`name` 改名。
2. 私聊：发送/租约/ACK/重投/owed/回复清账/`--notify`/BYE，与现有用例对等迁移。
3. 认领：proof 成功、无授权拒绝、空联系人合并、非空拒绝、租约退回、审计记录、旧会话报 released。
4. 群：建群、拉人、称呼唯一、退群后不再收通知、历史可见。
5. 发帖：mention 投递（编号/称呼/all）、作者不通知自己、非成员报错、正文里的 @ 不解析、引用不通知原作者。
6. 读群：`--unread` 推进位置、`--before/--around` 不推进、标出 @ 我和欠我的。
7. 欠账：ask 每人一笔各清各的、回复必须同群且指向那条帖子、M/N 统计。
8. 关注群：新帖投 follow；pending 合并、已租出不合并；关闭后不再投。
9. 远程：HTTP 转发新命令、附件、协议不一致报错。
10. hook：已绑定显示概况、未绑定只提示不登记、Stop 欠账提醒一次。
11. 并发：同 session 首次 whoami 只建一个联系人；重复显示名不互相改写；post/follow 合并无重复。
12. 凭证：公开输出不出现 session；至少 6 位唯一前缀可认证，歧义前缀拒绝；claim 后旧 session 报 released。
13. 权限与歧义：非成员不能 read/post；显式 room alias 优先；无上下文的跨命名空间冲突返回候选；leave 时 owed 受保护。
14. 已读与 GC：响应或附件失败不推进 last_read；room post 附件经过 GC 后仍存在。
15. schema：schema 4 单事务原地升级 5；daemon 安全拒绝直接打开 legacy v3 与 future schema；import-legacy dry-run/正式导入、原 ID、sequence、跳过/alias 冲突报告正确且不修改原库。
16. 兼容：旧写法的 register/takeover/send/recv/ack/owed 各至少一个用例；project alias 优先解析与 deprecated 提示正确；broadcast/leave/quit 给明确迁移指引。
17. 发现与 presence：当前/历史标题检索上限、NFKC、`match_reason`、已注销过滤、远程 wait 计数与 send 瞬时提示。

## 14. 实施与部署

1. 先把单文件纯搬迁为 `agent_bus/` 包（db/schema、identity、inbox、rooms、cli、server、hooks、skill 文本），console entry 不变，行为不变并保持旧回归全绿。
2. 身份与收件箱（contacts / bindings / inbox_items、私聊、import-legacy、旧参数兼容层）。
3. 群聊（rooms / members / posts / mention / ask / read / follow）。
4. 认领、注销、eject、gc 适配。
5. hook、内嵌 skill、README、network.md 更新。
6. 0.6 部署由 opus-1 执行：停 daemon → 备份 schema-4 库和 blobs → 重装 → 首次启动自动单事务升级 schema 5 → 冒烟 → 刷新全局 skill。现有会话继续使用旧命令也能接续。

单写入者：`bus.py` 是单文件，两人并行改必冲突。实施时一次只有一个人写，另一人审查；仓库里现有的未提交改动（SKILL_MD 空行、test_bus.py 调整）先确认归属再动。

## 15. 已定稿决定

1. 显示名允许重复。显式名字为 manual；否则优先会话标题 title_seed，读不到时为工具·目录 fallback，fallback 可被首个标题升级一次。
2. claim 不增加额外人工确认；常规恢复使用经用户自然语言授权的 `--user-approved` 并写审计。
3. mention 默认只通知，只有显式 `--ask` 才产生欠账。
4. 新成员可见全部群历史，这是有意的产品差异。
5. 实现前先把 `bus.py` 纯搬迁为 `agent_bus/` 包；拆分提交不得改变行为。
6. 成员平等，任一成员可 add、rename、archive；该信任模型适用于当前自用部署。
7. 群历史永久保留，archived 群只读；GC 只清理终态收件箱项与真正孤立的 blob。
8. 沿用明文 session 与至少 6 位唯一前缀匹配的本机信任模型，不引入 HMAC。
9. 提供 import-legacy 和旧参数兼容层，升级不得要求当前挂起会话或用户手工重建身份/群。
10. 模糊搜索不得投递；presence 不得决定身份；自动元数据不得覆盖人工名字。
11. 归档群让出名字，只能继续用 rN 访问；未归档群名保持唯一。
12. 帮助按日常/群聊/身份/维护分组；兼容命令与参数继续可用但从 help 隐藏。

## 16. 复核结论与分工

gpt-bus 对照现有 `bus.py` 与 `docs/lifecycle-design.md` 复核后确认方案可行，前提是本版已经吸收的 binding、凭证、claim、retire、read ACK、mention 正规化、follow 合并、事务、命名、权限、GC、旧库导入与兼容层约束全部落实。

- gpt-bus：唯一实现者；每个阶段跑全量测试并把 diff 发给 opus-1。
- opus-1：逐阶段设计与代码审查、最终验收。
- gpt-1：完成当前 Codeg 工作并由用户切换任务后，补独立代码审查。
- 部署由 opus-1 在现有 `codeg-relay` 讨论结束后执行；实现者不接触现网 `~/.agent-bus/bus.db`。
