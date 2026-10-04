const state = {
  bootstrap: null,
  messages: [],
  next: null,
  pages: 0,
  selected: null,
  context: [],
  contextLoading: false,
  contextError: "",
  replyTo: null,
  mentions: [],
  ambiguous: [],
  ignored: [],
  ignoredLabels: [],
  menu: { open: false, items: [], index: 0, start: 0 },
  sideOpen: false,
  composerRoom: "",
  drafts: {},
  draftRev: 0,
  posting: null,
  readSent: {},
  loadedScope: null,
  peer: "",
  dmLimit: 12,
};
const DM_PREVIEW = 12;
const INACTIVE_AFTER = 7 * 24 * 3600;
let uiToken = sessionStorage.getItem("agent_bus_ui_token") || "";
let queryGen = 0;
let queryController = null;
let resetInFlight = false;
let loadingMore = false;
let selectGen = 0;
let draftSeq = 0;
let postSeq = 0;
let activePost = 0;

const HARNESS = {
  claude: "Claude", codex: "Codex", grok: "Grok", gemini: "Gemini",
  opencode: "OpenCode", cursor: "Cursor", cline: "Cline", openclaw: "OpenClaw",
};
const DELIVERY = {
  pending: "未收取",
  leased: "收取中",
  "lease-expired": "收取超时，待重投",
  acked: "已收取",
  abandoned: "投递已放弃",
};

const $ = (selector) => document.querySelector(selector);
const make = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
};

function sameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

function formatTime(value, style = "short") {
  if (!value) return "—";
  const date = new Date(value * 1000);
  if (style === "clock") return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (style === "full") {
    return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(date);
  }
  const now = new Date();
  if (style === "relative") {
    if (sameDay(date, now)) return formatTime(value, "clock");
    const yesterday = new Date(now); yesterday.setDate(now.getDate() - 1);
    if (sameDay(date, yesterday)) return "昨天";
    return `${date.getMonth() + 1}/${date.getDate()}`;
  }
  return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
}

function dayLabel(value) {
  const date = new Date(value * 1000);
  const now = new Date();
  const yesterday = new Date(now); yesterday.setDate(now.getDate() - 1);
  if (sameDay(date, now)) return "今天";
  if (sameDay(date, yesterday)) return "昨天";
  return new Intl.DateTimeFormat("zh-CN", { month: "long", day: "numeric", weekday: "short", ...(date.getFullYear() !== now.getFullYear() ? { year: "numeric" } : {}) }).format(date);
}

function initials(value) {
  return (value || "?").trim().slice(0, 2).toUpperCase();
}

function snippet(text, length = 70) {
  const flat = (text || "").replace(/\s+/g, " ").trim();
  return flat.length > length ? `${flat.slice(0, length)}…` : flat;
}

async function api(path, options = {}) {
  const headers = { ...(options.body ? { "Content-Type": "application/json" } : {}) };
  if (uiToken) headers["X-AgentBus-UI"] = uiToken;
  const response = await fetch(path, { credentials: "same-origin", headers, ...options });
  let value;
  try { value = await response.json(); } catch { value = { ok: false, error: "invalid-response" }; }
  if (!response.ok || value.ok === false) {
    const error = new Error(value.detail || value.error || `HTTP ${response.status}`);
    error.status = response.status;
    error.payload = value;
    throw error;
  }
  return value;
}

async function authorize() {
  const fragment = new URLSearchParams(location.hash.replace(/^#/, ""));
  const code = fragment.get("code");
  if (!code) return true;
  history.replaceState({}, "", "/ui/");
  try {
    const session = await api("/v1/ui/session", { method: "POST", body: JSON.stringify({ code }) });
    uiToken = session.ui_token;
    sessionStorage.setItem("agent_bus_ui_token", uiToken);
    return true;
  } catch (error) {
    showAuth(`授权码无效或已过期（${error.message}）。授权码只能用一次，60 秒内有效。`);
    return false;
  }
}

function showAuth(message) {
  $("#app").classList.add("hidden");
  $("#auth").classList.remove("hidden");
  if (message) $("#auth .muted").textContent = message;
}

function handleError(error) {
  if (error.name === "AbortError") return;
  if (error.status === 401) {
    sessionStorage.removeItem("agent_bus_ui_token");
    showAuth("这个页面的授权已过期，请重新运行 bus ui。");
    return;
  }
  showError(error.message);
}

function showError(message) {
  const banner = $("#error-banner");
  banner.textContent = message ? `出错了：${message}` : "";
  banner.classList.toggle("hidden", !message);
}

const contactById = (id) => state.bootstrap?.contacts.find((item) => item.contact === id);
const roomById = (id) => state.bootstrap?.rooms.find((item) => item.room === id);
const currentRoom = () => roomById($("#room-filter").value);
const currentContact = () => contactById($("#contact-filter").value);
// A pair view is the contact filter plus a peer, limited to direct messages.
const currentPair = () => (state.peer && $("#contact-filter").value && !$("#room-filter").value
  && $("#kind-filter").value !== "room" ? [$("#contact-filter").value, state.peer] : null);
const searchQuery = () => $("#search-input").value.trim();
const chatMode = () => !searchQuery();

function displayName(contactId, room) {
  const member = room?.members.find((item) => item.contact === contactId);
  return member?.alias || contactById(contactId)?.name || contactId;
}

function harnessBadge(contact) {
  if (!contact) return null;
  const label = contact.kind === "human" ? "人类" : HARNESS[contact.harness] || contact.harness;
  if (!label) return null;
  return make("span", `harness harness-${contact.kind === "human" ? "human" : contact.harness}`, label);
}

function addressNode(id) {
  return make("span", "addr", id || "");
}

// Identity colours follow the immutable address, never the mutable name/title.
function contactTone(id) {
  if (contactById(id)?.kind === "human") return "contact-human";
  let hash = 0;
  for (const char of id || "system") hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return `contact-tone-${hash % 10}`;
}

function contactAvatar(id, label = nameOf(id), large = false, compact = false) {
  const contact = contactById(id);
  const avatar = make("span", `avatar contact-avatar ${contactTone(id)}${large ? " large" : ""}`);
  avatar.append(make("span", "avatar-initials", compact ? [...initials(label)][0] : initials(label)));
  const harness = contact?.kind === "human" ? "human" : contact?.harness;
  // Small local symbols identify the harness; they are not network-loaded logos.
  const paths = {
    human: "M8 2a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5M3 14v-2a5 5 0 0 1 10 0v2",
    codex: "M2 4l4 4-4 4M9 12h5",
    claude: "M8 1v14M1 8h14M3 3l10 10M3 13L13 3",
    grok: "M3 13L13 3M4 4h8v8",
    gemini: "M8 1Q8 8 15 8Q8 8 8 15Q8 8 1 8Q8 8 8 1Z",
  };
  if (harness) {
    const badge = make("span", "harness-mark");
    badge.title = harness === "human" ? "人类" : HARNESS[harness] || harness;
    if (paths[harness]) {
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 16 16");
      svg.setAttribute("aria-hidden", "true");
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", paths[harness]);
      svg.append(path); badge.append(svg);
    } else badge.textContent = harness.slice(0, 1).toUpperCase();
    avatar.append(badge);
  }
  const description = [label, id, harness === "human" ? "人类" : HARNESS[harness] || harness].filter(Boolean);
  if (contact?.wait_active) {
    const wait = make("span", "avatar-wait");
    wait.title = "观察到 recv 等待；不代表在线，也不保证模型会处理消息";
    avatar.append(wait); description.push(wait.title);
  }
  avatar.title = description.join(" · ");
  avatar.setAttribute("role", "img");
  avatar.setAttribute("aria-label", avatar.title);
  return avatar;
}

/* ---------- navigation ---------- */

function renderBootstrap() {
  const data = state.bootstrap;
  $("#daemon-status").textContent = `v${data.version} · 协议 ${data.protocol} · schema ${data.schema}`;
  $("#stats-line").textContent = `群消息 ${data.stats.room_posts} · 私聊 ${data.stats.direct_messages} · 未收取投递 ${data.stats.pending}`;
  const badge = $("#mode-badge");
  badge.replaceChildren();
  if (data.can_post) {
    badge.append(make("span", "", `以 ${data.writer.name} 身份发言`), addressNode(data.writer.contact));
  } else {
    badge.append(make("span", "", "只读"));
  }
  badge.classList.toggle("writer", data.can_post);
  $("#status-note").textContent = data.can_post
    ? "浏览和搜索不改变任何投递状态；只有你打开某个群并看到最新消息时，才把该群标为你已读（不算回复）。"
    : "只读查询不会标记已读、不会确认收取，也不改变谁欠谁回复。";
  const logout = make("button", "link-button", "退出");
  logout.type = "button";
  logout.addEventListener("click", logoutUi);
  badge.append(logout);

  const activeRooms = data.rooms.filter((room) => !room.archived);
  $("#room-count").textContent = String(activeRooms.length);

  fillSelect($("#room-filter"), "任意群聊", data.rooms.map((room) => [room.room, `${room.archived ? "[已归档] " : ""}${room.name} · ${room.room}`]));
  fillSelect($("#contact-filter"), "任意联系人", data.contacts.map((contact) => [contact.contact, `${contact.name} · ${contact.contact}`]));

  const writer = data.writer?.contact;
  const rooms = [...data.rooms].sort((a, b) => (a.archived - b.archived) || ((b.last_post_at || 0) - (a.last_post_at || 0)));
  const roomList = $("#room-list");
  roomList.replaceChildren();
  rooms.forEach((room) => {
    const button = make("button", `nav-item room-item${room.archived ? " archived" : ""}`);
    button.type = "button";
    button.dataset.room = room.room;
    button.title = `${room.name} · ${room.room} · ${room.members.filter((m) => !m.left).length} 位成员 · ${room.post_count} 条消息${room.archived ? " · 已归档" : ""}`;
    button.append(make("span", "nav-glyph", room.archived ? "◇" : "#"), make("span", "label", room.name));
    const mine = writer && room.members.find((member) => member.contact === writer && !member.left);
    if (mine?.pending_mentions) {
      const pill = make("span", "count-pill mention", `@${mine.pending_mentions}`);
      pill.title = "这个群里 @ 你、你还没看到的消息数；打开这个群看到最新消息后会消掉（不会算作已回复）";
      button.append(pill);
    }
    button.append(make("span", "nav-meta", room.last_post_at ? formatTime(room.last_post_at, "relative") : ""));
    button.addEventListener("click", () => chooseRoom(room.room));
    roomList.append(button);
  });

  const now = Date.now() / 1000;
  const inactive = (contact) => contact.retired || !contact.last_activity_at || now - contact.last_activity_at > INACTIVE_AFTER;
  const contacts = [...data.contacts].sort((a, b) => (b.last_activity_at || 0) - (a.last_activity_at || 0));
  const active = contacts.filter((contact) => !inactive(contact));
  const dormant = contacts.filter(inactive);
  $("#contact-count").textContent = String(active.length);
  $("#contact-list").replaceChildren(...active.map(contactButton));
  $("#inactive-list").replaceChildren(...dormant.map(contactButton));
  $("#inactive-count").textContent = String(dormant.length);
  $("#inactive-contacts").classList.toggle("hidden", !dormant.length);
  renderConversations();
  renderOutgoing();
  updateActiveNavigation();
}

function contactButton(contact) {
  const button = make("button", `nav-item contact-item${contact.retired ? " retired" : ""}`);
  button.type = "button";
  button.dataset.contact = contact.contact;
  const text = make("span", "contact-text");
  const line = make("span", "contact-line");
  line.append(make("span", "label", contact.name));
  const harness = harnessBadge(contact);
  if (harness) line.append(harness);
  text.append(line);
  const sub = contact.retired ? "已退役" : contact.title || contact.cwd || "";
  if (sub) text.append(make("span", "contact-sub", sub));
  button.append(contactAvatar(contact.contact), text, addressNode(contact.contact));
  button.title = [contact.name, contact.contact, contact.title, contact.cwd, contact.machine].filter(Boolean).join(" · ");
  button.addEventListener("click", () => chooseContact(contact.contact));
  return button;
}

const nameOf = (id) => contactById(id)?.name || id;

function contactSummary(id) {
  const contact = contactById(id);
  return [contact?.kind === "human" ? "人类" : HARNESS[contact?.harness] || contact?.harness,
    contact?.title || contact?.cwd].filter(Boolean).join(" · ");
}

function pairLabel(pair) {
  return pair.map((id) => `${nameOf(id)} · ${id}`).join(" ↔ ");
}

function conversationButton(item) {
  const writer = state.bootstrap.writer?.contact;
  const [left, right] = item.contacts;
  // When the writer is one side, the row is simply the other person.
  const other = right === writer ? left : left === writer ? right : null;
  const button = make("button", "nav-item contact-item conversation-item");
  button.type = "button";
  button.dataset.pair = item.contacts.join("|");
  const text = make("span", "contact-text");
  const line = make("span", "contact-line pair-label");
  (other ? [other] : [left, right]).forEach((id, index) => {
    if (index) line.append(make("span", "pair-separator", "↔"));
    const part = make("span", "pair-person");
    part.append(make("span", "label", nameOf(id)));
    const duplicate = state.bootstrap.contacts.filter(c =>
      c.name?.normalize("NFKC").toLowerCase() === nameOf(id).normalize("NFKC").toLowerCase()).length > 1;
    if (other || duplicate) part.append(addressNode(id));
    line.append(part);
  });
  text.append(line);
  text.append(make("span", "contact-sub dm-preview", `${nameOf(item.last_from)} · ${item.last_from}：${snippet(item.last_preview, 40)}`));
  const avatar = other ? contactAvatar(other) : make("span", "pair-avatar");
  if (!other) [left, right].forEach((id) => avatar.append(contactAvatar(id, nameOf(id), false, true)));
  button.append(avatar, text,
    make("span", "nav-meta", formatTime(item.last_at, "relative")));
  button.title = `${pairLabel(item.contacts)}\n${item.contacts.map(contactSummary).filter(Boolean).join("\n")}\n${item.message_count} 条私聊 · 最近 ${formatTime(item.last_at, "full")}`;
  button.addEventListener("click", () => chooseConversation(item.contacts));
  return button;
}

function renderConversations() {
  const items = state.bootstrap.conversations || [];
  const query = $("#dm-search").value.trim().toLocaleLowerCase();
  const filtered = items.filter((item) => !query || item.contacts.some((id) =>
    [id, nameOf(id), contactSummary(id)].join(" ").toLocaleLowerCase().includes(query)));
  $("#dm-count").textContent = String(items.length);
  const pair = currentPair();
  // The open conversation stays listed even when it is beyond the preview.
  const shown = filtered.filter((item, index) => index < state.dmLimit
    || (pair && pair.every((id) => item.contacts.includes(id))));
  $("#dm-list").replaceChildren(...shown.map(conversationButton));
  const status = $("#dm-status");
  status.textContent = !items.length ? "还没有私聊记录。群里的 @ 仍留在群聊中。"
    : !filtered.length ? "没有匹配的私聊，试试名字、uN 或会话标题。"
      : `显示 ${shown.length} / ${filtered.length} 个私聊 · 按最近消息排序`;
  status.title = "此列表展示已保存的私聊。时间是最近消息时间，不表示未读或在线。";
  const more = $("#dm-more");
  more.classList.toggle("hidden", shown.length >= filtered.length);
  more.textContent = `再显示 ${Math.min(DM_PREVIEW, filtered.length - shown.length)} 个`;
  $("#dm-less").classList.toggle("hidden", state.dmLimit <= DM_PREVIEW);
}

function fillSelect(select, placeholder, options) {
  const value = select.value;
  select.replaceChildren(new Option(placeholder, ""));
  options.forEach(([key, label]) => select.add(new Option(label, key)));
  select.value = options.some(([key]) => key === value) ? value : "";
}

function updateActiveNavigation() {
  const room = $("#room-filter").value;
  const contact = $("#contact-filter").value;
  const pair = currentPair();
  document.querySelectorAll(".nav-item").forEach((item) => {
    let active = false;
    if (item.dataset.scope === "all") active = !room && !contact;
    else if (item.dataset.room) active = item.dataset.room === room;
    else if (item.dataset.pair) active = Boolean(pair) && pair.every((id) => item.dataset.pair.split("|").includes(id));
    else if (item.dataset.contact) active = !room && !pair && item.dataset.contact === contact;
    item.classList.toggle("active", Boolean(active));
    if (active) item.setAttribute("aria-current", "true"); else item.removeAttribute("aria-current");
  });
}

function scopeChanged() {
  state.loadedScope = null;
  closeDrawer();
  state.sideOpen = false;
  renderConversations();
  updateActiveNavigation();
  updateFilterCount();
  renderScope();
  renderComposer();
  loadMessages(true, "jump");
}

function chooseRoom(room) {
  setNavigationOpen(false);
  state.peer = "";
  $("#room-filter").value = room;
  $("#contact-filter").value = "";
  $("#kind-filter").value = "all";
  scopeChanged();
}

function chooseContact(contact) {
  setNavigationOpen(false);
  state.peer = "";
  $("#contact-filter").value = contact;
  $("#room-filter").value = "";
  $("#kind-filter").value = "all";
  scopeChanged();
}

function chooseConversation(pair) {
  setNavigationOpen(false);
  const writer = state.bootstrap.writer?.contact;
  // The contact filter holds the other party, so the side card is about them.
  const [contact, peer] = pair[0] === writer ? [pair[1], pair[0]] : [pair[0], pair[1]];
  state.peer = peer;
  $("#contact-filter").value = contact;
  $("#room-filter").value = "";
  $("#kind-filter").value = "dm";
  scopeChanged();
}

function chooseAll() {
  setNavigationOpen(false);
  state.peer = "";
  $("#contact-filter").value = "";
  $("#room-filter").value = "";
  $("#kind-filter").value = "all";
  scopeChanged();
}

function updateFilterCount() {
  const count = [$("#kind-filter").value !== "all" && !currentPair(), $("#since-filter").value, $("#until-filter").value].filter(Boolean).length;
  const pill = $("#filter-count");
  pill.textContent = String(count);
  pill.classList.toggle("hidden", !count);
}

/* ---------- scope header and side panel ---------- */

function renderScope() {
  const room = currentRoom();
  const contact = currentContact();
  const query = searchQuery();
  const title = $("#scope-title");
  const sub = $("#scope-sub");
  title.replaceChildren();
  sub.replaceChildren();
  const where = room ? `# ${room.name}` : currentPair() ? pairLabel(currentPair()) : contact ? `${contact.name} · ${contact.contact} 的全部消息` : "";
  if (query) {
    title.textContent = `搜索“${query}”`;
    sub.textContent = where ? `范围：${where}${room && contact ? ` · 只看 ${contact.name}` : ""}` : "范围：全部群聊和私聊";
  } else if (room) {
    title.append(make("span", "scope-hash", "#"), make("span", "", room.name));
    if (room.archived) title.append(make("span", "tag", "已归档"));
    const members = room.members.filter((m) => !m.left).length;
    sub.append(addressNode(room.room), make("span", "", ` · ${members} 位成员 · ${room.post_count} 条消息${contact ? ` · 只看 ${contact.name}` : ""}`));
  } else if (currentPair()) {
    const [left, right] = currentPair();
    title.append(make("span", "", nameOf(left)), addressNode(left), make("span", "scope-hash", "↔"), make("span", "", nameOf(right)), addressNode(right));
    sub.append(addressNode(left), make("span", "", " ↔ "), addressNode(right), make("span", "", " · 只有这两人之间的私聊"));
  } else if (contact) {
    title.append(make("span", "", `${contact.name} 的全部消息`));
    const harness = harnessBadge(contact);
    if (harness) title.append(harness);
    sub.append(addressNode(contact.contact));
    const detail = [contact.title, contact.cwd].filter(Boolean).join(" · ");
    sub.append(make("span", "", ` · 汇总 TA 的群发言及收发的私聊；不是与 TA 的单独私聊${detail ? ` · ${detail}` : ""}`));
  } else {
    title.textContent = "全部消息";
    sub.textContent = `${state.bootstrap.rooms.length} 个群聊和所有私聊，按时间排列`;
  }
  const hasSide = Boolean(room || contact);
  const toggle = $("#toggle-side");
  toggle.classList.toggle("hidden", !hasSide);
  toggle.textContent = room ? `成员 ${room.members.filter((m) => !m.left).length}` : "联系人资料";
  toggle.setAttribute("aria-expanded", String(state.sideOpen));
  renderSidePanel();
}

function memberCounts(member) {
  const chips = [];
  if (member.unread_posts) chips.push(["未读 " + member.unread_posts, "", "群里还有这么多条它没读到"]);
  if (member.pending_mentions) chips.push(["待收取 @" + member.pending_mentions, "pending", "@ 了它，但它还没用 recv 拿走"]);
  if (member.owed_replies) chips.push(["未回复 " + member.owed_replies, "owed", "它已收取跟踪回复的 @，还没引用回复"]);
  return chips;
}

function waitLine(contact) {
  if (!contact) return null;
  const hint = "只表示 daemon 此刻是否在处理它的 recv 等待请求，不代表在线或正在干活。";
  let text;
  if (contact.wait_active) text = "观察到 recv 等待";
  else if (!contact.last_wait_ended_at) text = "本次服务启动后暂无等待记录";
  else {
    const seconds = Date.now() / 1000 - contact.last_wait_ended_at;
    if (seconds < 60) text = "刚结束 recv 等待";
    else if (seconds < 3600) text = `${Math.floor(seconds / 60)} 分钟前结束 recv 等待`;
    else if (seconds < 86400) text = `${Math.floor(seconds / 3600)} 小时前结束 recv 等待`;
    else text = `${formatTime(contact.last_wait_ended_at, "relative")} 结束 recv 等待`;
  }
  const node = make("span", `wait-line${contact.wait_active ? " active" : ""}`, text);
  node.title = contact.last_wait_ended_at && !contact.wait_active
    ? `${hint}上次结束：${formatTime(contact.last_wait_ended_at, "full")}`
    : hint;
  return node;
}

function renderSidePanel() {
  const panel = $("#side-panel");
  const room = currentRoom();
  const contact = room ? null : currentContact();
  panel.replaceChildren();
  $("#workspace").classList.toggle("has-side", Boolean(room || contact));
  panel.classList.toggle("hidden", !(room || contact));
  panel.classList.toggle("open", state.sideOpen);
  if (room) renderMembers(panel, room);
  else if (contact) renderContactCard(panel, contact);
  const close = make("button", "icon-button side-close", "×");
  close.type = "button";
  close.setAttribute("aria-label", "关闭");
  close.addEventListener("click", () => { state.sideOpen = false; renderScope(); });
  panel.querySelector(".side-head")?.append(close);
}

function renderMembers(panel, room) {
  const head = make("div", "side-head");
  head.append(make("h3", "", "成员"), make("span", "side-count", String(room.members.filter((m) => !m.left).length)));
  panel.append(head);
  const list = make("div", "member-list");
  const current = room.members.filter((m) => !m.left);
  const left = room.members.filter((m) => m.left);
  const writer = state.bootstrap.writer?.contact;
  current.forEach((member) => list.append(memberRow(member, room, member.contact === writer)));
  panel.append(list);
  if (left.length) {
    const details = make("details", "left-members");
    details.append(make("summary", "", `已离开 ${left.length}`));
    left.forEach((member) => details.append(memberRow(member, room, false)));
    panel.append(details);
  }
  const legend = make("dl", "legend");
  [["未读", "群里还没读到的消息数"], ["待收取", "被 @ 了，但还没用 recv 拿走"], ["未回复", "拿到了跟踪回复的 @，还没引用回复"]]
    .forEach(([term, text]) => legend.append(make("dt", "", term), make("dd", "", text)));
  panel.append(legend);
}

function memberRow(member, room, isWriter) {
  const contact = contactById(member.contact);
  const row = make("button", `member${member.left ? " left" : ""}`);
  row.type = "button";
  row.title = `只看 ${contact?.name || member.contact} 的消息`;
  row.addEventListener("click", () => chooseContact(member.contact));
  const text = make("span", "member-text");
  const line = make("span", "member-line");
  line.append(make("strong", "", member.alias || contact?.name || member.contact));
  if (isWriter) line.append(make("span", "you", "你"));
  const harness = harnessBadge(contact);
  if (harness) line.append(harness);
  line.append(addressNode(member.contact));
  text.append(line);
  if (member.alias && contact && member.alias !== contact.name) text.append(make("span", "member-sub", `通讯录名 ${contact.name}`));
  if (contact?.title) text.append(make("span", "member-sub", contact.title));
  const chips = memberCounts(member);
  const wait = waitLine(contact);
  if (chips.length || wait) {
    const status = make("span", "member-status");
    chips.forEach(([label, cls, hint]) => { const chip = make("span", `chip ${cls}`, label); chip.title = hint; status.append(chip); });
    if (wait) status.append(wait);
    text.append(status);
  }
  row.append(contactAvatar(member.contact, member.alias || contact?.name), text);
  return row;
}

function renderContactCard(panel, contact) {
  const head = make("div", "side-head");
  head.append(make("h3", "", "联系人资料"));
  panel.append(head);
  const card = make("div", "contact-card");
  const top = make("div", "contact-card-top");
  top.append(contactAvatar(contact.contact, contact.name, true));
  const names = make("div");
  names.append(make("strong", "", contact.name), addressNode(contact.contact));
  top.append(names);
  card.append(top);
  const facts = make("dl", "facts");
  const nameSource = { manual: "手动命名", title_seed: "取自会话标题", fallback: "自动生成" }[contact.name_source] || contact.name_source;
  [
    ["类型", contact.kind === "human" ? "人类" : HARNESS[contact.harness] || contact.harness || "智能体"],
    ["会话标题", contact.title],
    ["工作目录", contact.cwd],
    ["机器", contact.machine],
    ["名字来源", nameSource],
    ["创建于", contact.created ? formatTime(contact.created, "full") : null],
    ["最近活动", contact.last_activity_at ? formatTime(contact.last_activity_at, "full") : null],
    ["状态", contact.retired ? "已退役" : null],
  ].filter(([, value]) => value).forEach(([key, value]) => facts.append(make("dt", "", key), make("dd", "", value)));
  card.append(facts);
  const wait = waitLine(contact);
  if (wait) card.append(wait);
  panel.append(card);
  const activity = make("button", "quiet-button small", "查看 TA 的全部消息（含群发言）");
  activity.type = "button";
  activity.addEventListener("click", () => chooseContact(contact.contact));
  panel.append(activity);
  const rooms = state.bootstrap.rooms.filter((room) => room.members.some((m) => m.contact === contact.contact && !m.left));
  if (rooms.length) {
    const section = make("div", "side-section");
    section.append(make("h4", "", `所在群聊 ${rooms.length}`));
    rooms.forEach((room) => {
      const member = room.members.find((m) => m.contact === contact.contact);
      const row = make("button", "member");
      row.type = "button";
      row.addEventListener("click", () => chooseRoom(room.room));
      const text = make("span", "member-text");
      const line = make("span", "member-line");
      line.append(make("strong", "", `# ${room.name}`));
      if (member.alias && member.alias !== contact.name) line.append(make("span", "member-sub inline", `群内叫 ${member.alias}`));
      text.append(line);
      const chips = memberCounts(member);
      if (chips.length) {
        const status = make("span", "member-status");
        chips.forEach(([label, cls, hint]) => { const chip = make("span", `chip ${cls}`, label); chip.title = hint; status.append(chip); });
        text.append(status);
      }
      row.append(text);
      section.append(row);
    });
    panel.append(section);
  }
  const talks = (state.bootstrap.conversations || []).filter((item) => item.contacts.includes(contact.contact));
  if (talks.length) {
    const section = make("div", "side-section");
    section.append(make("h4", "", `私聊 ${talks.length}`));
    talks.forEach((item) => {
      const other = item.contacts.find((id) => id !== contact.contact);
      const row = make("button", "member");
      row.type = "button";
      row.addEventListener("click", () => chooseConversation(item.contacts));
      const text = make("span", "member-text");
      const line = make("span", "member-line");
      line.append(make("strong", "", `↔ ${nameOf(other)}`), addressNode(other));
      text.append(line, make("span", "member-sub", `${item.message_count} 条 · 最近 ${formatTime(item.last_at, "relative")}`));
      row.append(text);
      section.append(row);
    });
    panel.append(section);
  }
}

/* ---------- read state and outgoing ---------- */

function markRoomRead() {
  const room = currentRoom();
  const writer = state.bootstrap?.writer?.contact;
  if (!room || !writer || !state.bootstrap.can_post || document.hidden) return;
  if (!chatMode() || $("#contact-filter").value || $("#kind-filter").value !== "all"
    || $("#since-filter").value || $("#until-filter").value) return;
  if (!room.members.some((m) => m.contact === writer && !m.left)) return;
  // Only messages from a completed load of exactly this view count as seen.
  if (resetInFlight || state.loadedScope !== queryParams().toString()) return;
  const seen = state.messages.filter((item) => item.kind === "room" && item.room === room.room);
  if (!seen.length) return;
  const upTo = Math.max(...seen.map((item) => item.id));
  // The newest rendered post itself must be on screen: inside the timeline's
  // visible box and inside the window (the whole page scrolls on narrow screens).
  const node = $(`#timeline-items [data-key="room:${upTo}"]`);
  if (!node) return;
  const rect = node.getBoundingClientRect();
  const box = $("#timeline").getBoundingClientRect();
  const top = Math.max(box.top, 0);
  const bottom = Math.min(box.bottom, window.innerHeight);
  if (rect.height === 0 || rect.bottom <= top || rect.top >= bottom) return;
  if ((state.readSent[room.room] || 0) >= upTo) return;
  state.readSent[room.room] = upTo;
  api("/v1/ui/read", { method: "POST", body: JSON.stringify({ room: room.room, up_to_post: upTo }) })
    .then(() => refreshBootstrapOnly())
    .catch((error) => {
      if ((state.readSent[room.room] || 0) === upTo) delete state.readSent[room.room];
      if (error.status === 401) handleError(error);
    });
}

async function refreshBootstrapOnly() {
  try {
    state.bootstrap = await api("/v1/ui/bootstrap");
    renderBootstrap();
    renderScope();
  } catch (error) {
    handleError(error);
  }
}

function renderOutgoing() {
  const items = state.bootstrap.writer ? state.bootstrap.outgoing || [] : [];
  const section = $("#outgoing-section");
  section.classList.toggle("hidden", !items.length);
  $("#outgoing-count").textContent = String(items.length);
  const list = $("#outgoing-list");
  list.replaceChildren();
  items.forEach((item) => {
    const button = make("button", "nav-item outgoing-item");
    button.type = "button";
    const text = make("span", "contact-text");
    const line = make("span", "contact-line");
    line.append(make("span", "label", item.to || item.to_contact), addressNode(item.to_contact),
      make("span", "contact-sub inline", item.kind === "dm" ? "私聊" : `# ${item.room_name || item.room}`));
    text.append(line, make("span", "contact-sub", snippet(item.body, 40)));
    const status = { retired: "已退役", left: "已离群", gone: "投递记录已清理", abandoned: "投递已放弃" }[item.target_status !== "active" ? item.target_status : item.delivery_state];
    const meta = make("span", "nav-meta", status || DELIVERY[item.delivery_state] || "");
    button.append(text, meta);
    button.title = `等 ${item.to || item.to_contact} 回复你的 #${item.source_id}（${formatTime(item.created, "full")}）。只是记录，不会自动催。`;
    button.addEventListener("click", () => (item.kind === "dm"
      ? chooseConversation([item.to_contact, state.bootstrap.writer.contact]) : chooseRoom(item.room)));
    list.append(button);
  });
}

/* ---------- timeline ---------- */

function queryParams(before = null) {
  const params = new URLSearchParams();
  const values = {
    q: searchQuery(),
    kind: $("#kind-filter").value,
    contact: $("#contact-filter").value,
    room: $("#room-filter").value,
  };
  for (const [key, value] of Object.entries(values)) if (value) params.set(key, value);
  const pair = currentPair();
  if (pair) params.set("peer", pair[1]);
  const since = $("#since-filter").value;
  const until = $("#until-filter").value;
  if (since) params.set("since", String(new Date(since).getTime() / 1000));
  if (until) params.set("until", String(new Date(until).getTime() / 1000));
  if (before) params.set("before", before);
  params.set("limit", "50");
  return params;
}

function captureAnchor() {
  const timeline = $("#timeline");
  const top = timeline.getBoundingClientRect().top;
  const nearBottom = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 48;
  for (const node of $("#timeline-items").children) {
    if (!node.dataset.key) continue;
    const rect = node.getBoundingClientRect();
    if (rect.bottom > top) return { key: node.dataset.key, offset: rect.top - top, nearBottom };
  }
  return { nearBottom };
}

function restoreAnchor(mode, anchor) {
  const timeline = $("#timeline");
  if (mode === "jump") {
    timeline.scrollTop = chatMode() ? timeline.scrollHeight : 0;
    return;
  }
  if (mode === "follow" || (chatMode() && anchor?.nearBottom && mode !== "older")) {
    timeline.scrollTop = timeline.scrollHeight;
    return;
  }
  if (!anchor?.key) return;
  const node = [...$("#timeline-items").children].find((item) => item.dataset.key === anchor.key);
  if (!node) return;
  timeline.scrollTop += node.getBoundingClientRect().top - timeline.getBoundingClientRect().top - anchor.offset;
}

async function loadMessages(reset = true, mode = "jump") {
  if (!reset && (loadingMore || resetInFlight || !state.next)) return;
  let gen = queryGen;
  if (reset) {
    gen = ++queryGen;
    queryController?.abort();
    queryController = new AbortController();
    resetInFlight = true;
  } else {
    loadingMore = true;
    $("#load-more").disabled = true;
  }
  const signal = reset ? queryController.signal : undefined;
  const scopeKey = reset ? queryParams().toString() : null;
  if (reset && mode === "jump") showError("");
  let rendered = false;
  try {
    const result = await api(`/v1/ui/messages?${queryParams(reset ? null : state.next)}`, signal ? { signal } : {});
    if (gen !== queryGen) return;
    const anchor = captureAnchor();
    state.messages = reset ? result.messages : [...state.messages, ...result.messages];
    state.next = result.next || null;
    state.pages = reset ? 1 : state.pages + 1;
    if (reset) state.loadedScope = scopeKey;
    renderTimeline();
    restoreAnchor(reset ? mode : "older", anchor);
    refreshSelectedItem();
    rendered = true;
    const count = state.messages.length;
    $("#result-summary").textContent = searchQuery() ? `${count}${state.next ? "+" : ""} 条结果` : "";
    $("#daemon-status").title = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  } catch (error) {
    if (gen === queryGen) handleError(error);
  } finally {
    if (reset && gen === queryGen) resetInFlight = false;
    if (!reset) { loadingMore = false; $("#load-more").disabled = false; }
  }
  // After this generation's in-flight flag is cleared, so a short room that
  // never scrolls is still marked read once it is visibly loaded.
  if (rendered && gen === queryGen) markRoomRead();
}

function sameThread(a, b) {
  if (a.kind !== b.kind) return false;
  if (a.kind === "room") return a.room === b.room;
  const pair = (item) => [item.from_contact, item.to_contact].sort().join("|");
  return pair(a) === pair(b);
}

function renderTimeline() {
  const container = $("#timeline-items");
  const chat = chatMode();
  container.replaceChildren();
  const loadRow = $("#load-row");
  loadRow.classList.toggle("hidden", !state.next);
  if (chat) $("#timeline").prepend(loadRow); else $("#timeline").append(loadRow);
  if (!state.messages.length) {
    const empty = make("div", "empty");
    empty.append(make("strong", "", searchQuery() ? "没有找到匹配的消息" : "这里还没有消息"),
      make("span", "", searchQuery() ? "换个关键词，或在“筛选”里放宽时间范围。" : "换一个群聊或联系人看看。"));
    container.append(empty);
    return;
  }
  const items = chat ? [...state.messages].reverse() : state.messages;
  let previous = null;
  items.forEach((item) => {
    if (chat && (!previous || !sameDay(new Date(previous.created * 1000), new Date(item.created * 1000)))) {
      container.append(make("div", "day-divider", dayLabel(item.created)));
      previous = null;
    }
    const continued = chat && previous && previous.from_contact === item.from_contact
      && sameThread(previous, item) && item.created - previous.created < 300 && !item.reply_to;
    container.append(messageNode(item, { continued, chat }));
    previous = item;
  });
}

function findLoaded(kind, id) {
  return state.messages.find((item) => item.kind === kind && item.id === id)
    || state.context.find((item) => item.kind === kind && item.id === id);
}

function submissionFacts(item) {
  const sent = item.urgent_delivery;
  const facts = [];
  if (sent) {
    const status = { ok: "已提交", failed: "提交失败", uncertain: "提交结果不确定" }[sent.outcome] || sent.outcome;
    facts.push(`${sent.channel} ${status} · ${new Date(sent.submitted_at * 1000).toLocaleTimeString()}${sent.truncated ? " · 正文截断" : ""}（不代表已读）`);
  }
  if (item.ack_method) facts.push(item.ack_method === "hook-shown" ? "agent 显式确认已读（hook-shown）" : "recv 已收取");
  return facts.join("；");
}

function mentionStatus(mention) {
  if (mention.needs_reply && mention.replied) return { text: "已回复", cls: "done" };
  const delivery = mention.delivery ? DELIVERY[mention.delivery] || mention.delivery : null;
  if (mention.delivery === "abandoned") return { text: delivery, cls: "danger" };
  if (mention.needs_reply) {
    if (mention.delivery === "acked") return { text: "已收取，未回复", cls: "owed" };
    if (!mention.delivery) return { text: "未回复", cls: "owed" };
    return { text: `${delivery}，待回复`, cls: "pending" };
  }
  if (!delivery) return { text: "投递记录已清理", cls: "" };
  return { text: delivery, cls: mention.delivery === "acked" ? "" : "pending" };
}

function askProgress(item) {
  const asked = (item.mentions || []).filter((mention) => mention.needs_reply);
  if (!asked.length) return null;
  return { answered: asked.filter((mention) => mention.replied).length, total: asked.length };
}

function receiptsNode(item) {
  const receipts = make("div", "receipts");
  if (item.kind === "room") {
    const room = roomById(item.room);
    const progress = askProgress(item);
    if (progress) {
      const done = progress.answered === progress.total;
      const chip = make("span", `receipt-summary ${done ? "done" : "owed"}`, `回复 ${progress.answered}/${progress.total}`);
      chip.title = "跟踪回复的人里，已经引用这条消息回复的人数";
      receipts.append(chip);
    }
    (item.mentions || []).forEach((mention) => {
      const status = mentionStatus(mention);
      const node = make("span", `receipt ${status.cls}`);
      node.append(make("span", "receipt-who", `@${displayName(mention.contact, room)}`), make("span", "receipt-state", status.text));
      node.title = `${mention.contact}${mention.needs_reply ? " · 跟踪回复" : ""}${mention.attempts > 1 ? ` · 投递 ${mention.attempts} 次` : ""}`;
      if (submissionFacts(mention)) node.title += " · " + submissionFacts(mention);
      receipts.append(node);
    });
  } else {
    const delivery = item.delivery ? DELIVERY[item.delivery] || item.delivery : "投递记录已清理";
    const node = make("span", `receipt ${item.delivery === "abandoned" ? "danger" : item.delivery === "acked" || !item.delivery ? "" : "pending"}`);
    node.append(make("span", "receipt-who", `→ ${item.to || item.to_contact}`), make("span", "receipt-state", delivery));
    node.title = submissionFacts(item);
    receipts.append(node);
    if (item.needs_reply) {
      receipts.append(make("span", `receipt-summary ${item.replied ? "done" : "owed"}`, item.replied ? "已回复" : "等对方回复"));
    }
  }
  if (item.attachments?.length) {
    const names = item.attachments.map((a) => a.name || "附件").join("、");
    const node = make("span", "receipt attachment", `附件 ${item.attachments.length}`);
    node.title = names;
    receipts.append(node);
  }
  return receipts.childElementCount ? receipts : null;
}

function messageNode(item, { continued = false, chat = true } = {}) {
  const key = `${item.kind}:${item.id}`;
  const selected = state.selected?.kind === item.kind && state.selected?.id === item.id;
  const writer = state.bootstrap?.writer?.contact;
  const root = make("article", `message${continued ? " continued" : ""}${selected ? " selected" : ""}${writer && item.from_contact === writer ? " mine" : ""}${item.kind === "dm" ? " is-dm" : ""}`);
  root.dataset.key = key;
  root.tabIndex = 0;
  root.setAttribute("aria-label", `${item.from || "系统"} 的消息 #${item.id}`);
  const room = item.kind === "room" ? roomById(item.room) : null;
  const sender = contactById(item.from_contact);
  const gutter = make("div", "gutter");
  if (continued) gutter.append(make("time", "gutter-time", formatTime(item.created, "clock")));
  else gutter.append(contactAvatar(item.from_contact, item.from || item.from_contact));
  const content = make("div", "message-content");
  if (item.priority || item.urgent) content.append(make("span", "chip danger", "PRIORITY · 优先关注"));
  if (!continued) {
    const head = make("div", "message-head");
    const inRoomScope = item.kind === "room" && item.room === $("#room-filter").value;
    head.append(make("strong", `author ${contactTone(item.from_contact)}`, inRoomScope ? displayName(item.from_contact, room) : item.from || item.from_contact || "系统"));
    const harness = harnessBadge(sender);
    if (harness) head.append(harness);
    head.append(addressNode(item.from_contact));
    const scopedRoom = $("#room-filter").value;
    if (item.kind === "room" && item.room !== scopedRoom) {
      head.append(make("span", "source", `在 # ${item.room_name || item.room}`));
    } else if (item.kind === "dm") {
      head.append(make("span", "source dm", `私聊给 ${item.to || item.to_contact}`));
    }
    const time = make("time", "", formatTime(item.created, chat ? "clock" : "short"));
    time.title = formatTime(item.created, "full");
    head.append(time, make("span", "message-id", `#${item.id}`));
    content.append(head);
  }
  if (item.reply_to) {
    const target = findLoaded(item.kind, item.reply_to);
    const quote = make("div", "quote");
    if (target) {
      quote.append(make("span", "quote-who", `回复 ${target.from || target.from_contact} #${target.id}`), make("span", "quote-text", snippet(target.body)));
    } else {
      quote.append(make("span", "quote-who", `回复 #${item.reply_to}`));
    }
    content.append(quote);
  }
  content.append(make("div", "message-body", item.body));
  const receipts = receiptsNode(item);
  if (receipts) content.append(receipts);
  root.append(gutter, content);
  root.addEventListener("click", (event) => {
    if (window.getSelection()?.toString()) return;
    if (event.target.closest("a, button")) return;
    selectMessage(item);
  });
  root.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target === root) { event.preventDefault(); selectMessage(item); }
  });
  return root;
}

function markSelected() {
  const key = state.selected ? `${state.selected.kind}:${state.selected.id}` : "";
  document.querySelectorAll("#timeline-items .message").forEach((node) => node.classList.toggle("selected", node.dataset.key === key));
}

/* ---------- detail drawer ---------- */

function refreshSelectedItem() {
  if (!state.selected) return;
  const fresh = state.messages.find((item) => item.kind === state.selected.kind && item.id === state.selected.id);
  if (fresh) {
    const scroll = $("#drawer-body").scrollTop;
    state.selected = fresh;
    renderDrawer();
    $("#drawer-body").scrollTop = scroll;
  }
  markSelected();
}

async function selectMessage(item) {
  const gen = ++selectGen;
  state.selected = item;
  state.context = [];
  state.contextLoading = true;
  state.contextError = "";
  markSelected();
  renderDrawer();
  try {
    const params = new URLSearchParams({ kind: item.kind, id: String(item.id), radius: "8" });
    const result = await api(`/v1/ui/context?${params}`);
    if (gen !== selectGen) return;
    state.context = result.messages;
  } catch (error) {
    if (gen !== selectGen) return;
    if (error.status === 401) { handleError(error); return; }
    state.contextError = error.message;
  }
  state.contextLoading = false;
  renderDrawer();
}

function closeDrawer() {
  selectGen += 1;
  state.selected = null;
  state.context = [];
  state.contextLoading = false;
  state.contextError = "";
  markSelected();
  renderDrawer();
}

function renderDrawer() {
  const drawer = $("#drawer");
  const item = state.selected;
  drawer.classList.toggle("hidden", !item);
  if (!item) return;
  const room = item.kind === "room" ? roomById(item.room) : null;
  $("#drawer-title").textContent = item.kind === "room" ? `# ${item.room_name || item.room} · 消息 #${item.id}` : `私聊 #${item.id}`;
  const body = $("#drawer-body");
  body.replaceChildren();

  const head = make("div", "detail-author");
  head.append(contactAvatar(item.from_contact, item.from || item.from_contact));
  const who = make("div");
  const nameLine = make("div", "member-line");
  nameLine.append(make("strong", "", item.from || item.from_contact || "系统"));
  const harness = harnessBadge(contactById(item.from_contact));
  if (harness) nameLine.append(harness);
  nameLine.append(addressNode(item.from_contact));
  who.append(nameLine, make("span", "member-sub", formatTime(item.created, "full")));
  head.append(who);
  body.append(head, make("div", "detail-body", item.body));

  const actions = make("div", "detail-actions");
  if (item.kind === "room" && composerAllowed(room)) {
    const reply = make("button", "primary-button small", "引用回复");
    reply.type = "button";
    reply.addEventListener("click", () => startReply(item));
    actions.append(reply);
  }
  if (item.kind === "room" && item.room !== $("#room-filter").value) {
    const open = make("button", "quiet-button small", `打开 # ${item.room_name || item.room}`);
    open.type = "button";
    open.addEventListener("click", () => chooseRoom(item.room));
    actions.append(open);
  }
  if (actions.childElementCount) body.append(actions);

  if (item.kind === "room") {
    const section = make("section", "detail-section");
    const progress = askProgress(item);
    section.append(make("h4", "", progress ? `通知与回复 · 已回复 ${progress.answered}/${progress.total}` : "通知"));
    if (!item.mentions?.length) {
      section.append(make("p", "detail-note", "这条消息没有 @ 任何人，只写进了群记录，没有通知谁。"));
    } else {
      const list = make("div", "receipt-table");
      item.mentions.forEach((mention) => {
        const status = mentionStatus(mention);
        const row = make("div", "receipt-row");
        const name = make("span", "receipt-row-who");
        name.append(make("strong", "", displayName(mention.contact, room)), addressNode(mention.contact));
        row.append(name, make("span", "receipt-row-ask", mention.needs_reply ? "跟踪回复" : "仅通知"), make("span", `chip ${status.cls}`, status.text));
        if (submissionFacts(mention)) row.append(make("span", "detail-note", submissionFacts(mention)));
        list.append(row);
      });
      section.append(list);
      section.append(make("p", "detail-note", "“已收取”指 recv 拿到了通知，或 agent 显式 ACK 自述已读；不代表开始处理。hook/queue 提交是另一条独立事实。"));
    }
    if (item.discussion_reply_count) section.append(make("p", "detail-note", `共有 ${item.discussion_reply_count} 条消息引用了它（包括不在通知名单里的人）。`));
    body.append(section);
  } else {
    const section = make("section", "detail-section");
    section.append(make("h4", "", "投递"));
    const facts = make("dl", "facts");
    [
      ["发给", `${item.to || "—"} · ${item.to_contact || "—"}`],
      ["收取", item.delivery ? DELIVERY[item.delivery] || item.delivery : "投递记录已清理（消息本身永久保存）"],
      ["回复", item.needs_reply ? (item.replied ? "对方已回复" : "等对方回复") : "未跟踪回复"],
      ...(submissionFacts(item) ? [["提交与确认", submissionFacts(item)]] : []),
      ...(item.attempts > 1 ? [["投递次数", String(item.attempts)]] : []),
    ].forEach(([key, value]) => facts.append(make("dt", "", key), make("dd", "", value)));
    section.append(facts);
    body.append(section);
  }

  if (item.attachments?.length) {
    const section = make("section", "detail-section");
    section.append(make("h4", "", "附件"));
    item.attachments.forEach((attachment) => {
      const row = make("div", "attachment-row");
      row.append(make("span", "", attachment.name || "附件"));
      if (attachment.size) row.append(make("span", "member-sub inline", formatBytes(attachment.size)));
      if (attachment.sha256) row.title = `sha256 ${attachment.sha256}`;
      section.append(row);
    });
    body.append(section);
  }

  const contextSection = make("section", "detail-section");
  contextSection.append(make("h4", "", item.kind === "room" ? "前后的群消息" : "前后的私聊"));
  if (state.contextLoading) contextSection.append(make("p", "detail-note", "正在加载…"));
  else if (state.contextError) contextSection.append(make("p", "detail-note error", `加载失败：${state.contextError}`));
  else {
    const list = make("div", "context-list");
    state.context.forEach((context) => {
      const current = context.id === item.id && context.kind === item.kind;
      const node = make("button", `context-item${current ? " current" : ""}`);
      node.type = "button";
      const header = make("span", "context-head");
      header.append(make("strong", "", context.from || context.from_contact || "系统"), make("span", "message-id", `#${context.id}`), make("time", "", formatTime(context.created)));
      node.append(header, make("span", "context-text", snippet(context.body, 160)));
      if (!current) node.addEventListener("click", () => selectMessage(context));
      list.append(node);
    });
    contextSection.append(list);
  }
  body.append(contextSection);
}

function formatBytes(size) {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

/* ---------- composer ---------- */

function composerAllowed(room) {
  const writer = state.bootstrap?.writer;
  if (!state.bootstrap?.can_post || !room || room.archived) return false;
  return room.members.some((member) => member.contact === writer.contact && !member.left);
}

function startReply(item) {
  if (item.room !== $("#room-filter").value) chooseRoom(item.room);
  state.replyTo = item;
  touchDraft();
  renderComposer();
  $("#composer-body").focus();
}

function touchDraft() {
  draftSeq += 1;
  state.draftRev = draftSeq;
}

function resetComposerDraft() {
  state.mentions = [];
  state.ambiguous = [];
  state.ignored = [];
  state.ignoredLabels = [];
  state.replyTo = null;
  $("#composer-body").value = "";
  $("#ask-toggle").checked = false;
  touchDraft();
  closeMentionMenu();
}

function saveDraft(roomId) {
  const body = $("#composer-body").value;
  if (!body && !state.replyTo) {
    delete state.drafts[roomId];
    return;
  }
  state.drafts[roomId] = {
    body, replyTo: state.replyTo, ask: $("#ask-toggle").checked, rev: state.draftRev,
    ignored: [...state.ignored], ignoredLabels: [...state.ignoredLabels],
  };
}

function loadDraft(roomId) {
  const draft = state.drafts[roomId];
  delete state.drafts[roomId];
  if (!draft) { resetComposerDraft(); return; }
  state.replyTo = draft.replyTo;
  state.ignored = [...draft.ignored];
  state.ignoredLabels = [...draft.ignoredLabels];
  $("#composer-body").value = draft.body;
  $("#ask-toggle").checked = draft.ask;
  state.draftRev = draft.rev;
  closeMentionMenu();
}

function updateSendButton() {
  $("#send-post").disabled = Boolean(state.posting) || Boolean(state.ambiguous.length)
    || !$("#composer-body").value.trim();
}

/* The message text is the only source of who gets notified: every render
   re-derives the list from it, so deleted @ disappear and pasted @ count. */
function mentionLabels(room) {
  const writer = state.bootstrap.writer?.contact;
  const index = new Map();
  const add = (label, id) => {
    if (!label) return;
    const key = label.toLowerCase();
    if (!index.has(key)) index.set(key, { label, ids: new Set() });
    index.get(key).ids.add(id);
  };
  room.members.filter((member) => !member.left && member.contact !== writer).forEach((member) => {
    add(member.alias, member.contact);
    add(contactById(member.contact)?.name, member.contact);
    add(member.contact, member.contact);
  });
  return [...index.values()]
    .map((item) => ({ label: item.label, ids: [...item.ids] }))
    .sort((a, b) => b.label.length - a.label.length);
}

function maskCode(text) {
  return text.replace(/```[\s\S]*?(?:```|$)|`[^`\n]*`/g, (match) => " ".repeat(match.length));
}

function mentionHits(text, room) {
  const labels = mentionLabels(room);
  const writer = state.bootstrap.writer?.contact;
  const addresses = new Set(room.members
    .filter((member) => !member.left && member.contact !== writer)
    .map((member) => member.contact));
  const masked = maskCode(text).toLowerCase();
  const hits = [];
  for (let i = 0; i < masked.length; i += 1) {
    if (masked[i] !== "@" || (i > 0 && /[a-z0-9_.-]/.test(masked[i - 1]))) continue;
    const rest = masked.slice(i + 1);
    const address = rest.match(/^u[1-9][0-9]*(?![a-z0-9_-])/)?.[0];
    if (address && addresses.has(address)) {
      hits.push({ start: i, end: i + 1 + address.length, label: address, ids: [address] });
      i += address.length;
      continue;
    }
    const hit = labels.find(({ label }) => rest.startsWith(label.toLowerCase())
      && !/[a-z0-9_-]/.test(rest[label.length] || ""));
    if (!hit) continue;
    hits.push({ start: i, end: i + 1 + hit.label.length, label: hit.label, ids: hit.ids });
    i += hit.label.length;
  }
  return hits;
}

function deriveMentions(room) {
  const present = [];
  const ambiguous = new Map();
  mentionHits($("#composer-body").value, room).forEach((hit) => {
    if (hit.ids.length === 1) {
      if (!present.includes(hit.ids[0])) present.push(hit.ids[0]);
    } else if (!state.ignoredLabels.includes(hit.label.toLowerCase())) {
      ambiguous.set(hit.label.toLowerCase(), hit);
    }
  });
  state.mentions = present.filter((id) => !state.ignored.includes(id));
  state.ambiguous = [...ambiguous.values()];
  return present;
}

function uniqueLabelFor(member, room) {
  const labels = mentionLabels(room);
  const unique = (label) => Boolean(label) && !/^u[1-9][0-9]*$/i.test(label)
    && labels.find((item) => item.label.toLowerCase() === label.toLowerCase())?.ids.length === 1;
  const name = contactById(member.contact)?.name;
  if (unique(member.alias)) return member.alias;
  if (unique(name)) return name;
  return member.contact;
}

function resolveAmbiguous(hit, id) {
  const textarea = $("#composer-body");
  const text = textarea.value;
  const targets = mentionHits(text, currentRoom())
    .filter((item) => item.label.toLowerCase() === hit.label.toLowerCase());
  let next = text;
  [...targets].reverse().forEach((item) => {
    next = `${next.slice(0, item.start)}@${id}${next.slice(item.end)}`;
  });
  textarea.value = next;
  state.ignored = state.ignored.filter((item) => item !== id);
  touchDraft();
  renderComposer();
}

function chipNode(text, address, buttonText, buttonLabel, onClick, className = "mention-chip") {
  const chip = make("span", className);
  chip.append(make("span", "", text));
  if (address) chip.append(addressNode(address));
  const button = make("button", "", buttonText);
  button.type = "button";
  button.title = buttonLabel;
  button.setAttribute("aria-label", buttonLabel);
  button.addEventListener("click", onClick);
  chip.append(button);
  return chip;
}

function renderComposer() {
  const room = currentRoom();
  const composer = $("#composer");
  const visible = composerAllowed(room);
  composer.classList.toggle("hidden", !visible);
  if (!visible) { closeMentionMenu(); return; }
  if (state.composerRoom !== room.room) {
    if (state.composerRoom) saveDraft(state.composerRoom);
    loadDraft(room.room);
    $("#post-result").textContent = "";
    state.composerRoom = room.room;
  }
  const present = deriveMentions(room);
  $("#composer-room").textContent = `以 ${state.bootstrap.writer.name} 的身份发到 # ${room.name}`;
  const replying = state.replyTo?.kind === "room" && state.replyTo.room === room.room;
  $("#reply-chip").classList.toggle("hidden", !replying);
  $("#reply-chip-text").textContent = replying ? `回复 ${state.replyTo.from || state.replyTo.from_contact} #${state.replyTo.id}：${snippet(state.replyTo.body, 32)}` : "";

  const chips = $("#mention-chips");
  chips.replaceChildren();
  if (state.mentions.length) {
    chips.append(make("span", "chips-label", "将通知"));
    state.mentions.forEach((id) => chips.append(chipNode(
      `@${displayName(id, room)}`, id, "×", `把 @${displayName(id, room)} 当普通文字，不通知`,
      () => { state.ignored.push(id); touchDraft(); renderComposer(); },
    )));
  }
  const ignoredHere = present.filter((id) => state.ignored.includes(id));
  if (ignoredHere.length) {
    chips.append(make("span", "chips-label", "当普通文字"));
    ignoredHere.forEach((id) => chips.append(chipNode(
      `@${displayName(id, room)}`, id, "恢复", `恢复通知 @${displayName(id, room)}`,
      () => { state.ignored = state.ignored.filter((item) => item !== id); touchDraft(); renderComposer(); },
      "mention-chip muted-chip",
    )));
  }
  state.ambiguous.forEach((hit) => {
    const row = make("div", "ambiguous-row");
    row.append(make("span", "", `“@${hit.label}” 对应 ${hit.ids.length} 个人，选一个：`));
    hit.ids.forEach((id) => {
      const contact = contactById(id);
      const pick = make("button", "quiet-button small", `${contact?.title || contact?.name || id} · ${id}`);
      pick.type = "button";
      pick.title = `正文里改写成 @${id}`;
      pick.addEventListener("click", () => resolveAmbiguous(hit, id));
      row.append(pick);
    });
    const plain = make("button", "link-button", "当普通文字");
    plain.type = "button";
    plain.addEventListener("click", () => {
      state.ignoredLabels.push(hit.label.toLowerCase()); touchDraft(); renderComposer();
    });
    row.append(plain);
    chips.append(row);
  });
  chips.classList.toggle("hidden", !chips.childElementCount);

  const ask = $("#ask-toggle");
  ask.disabled = !state.mentions.length;
  if (!state.mentions.length) ask.checked = false;
  $("#ask-label").classList.toggle("disabled", ask.disabled);
  $("#ask-label").title = ask.disabled
    ? "先 @ 至少一位成员，才能跟踪回复"
    : "双方都能看到这条在等回复，对方引用回复后自动划掉。不会催促。";
  renderDeliveryHint(room);
  updateSendButton();
}

function renderDeliveryHint(room) {
  const hint = $("#delivery-hint");
  if (state.ambiguous.length) {
    hint.textContent = "有重名的 @ 还没选人，选好或标成普通文字后才能发送。";
    return;
  }
  if (!state.mentions.length) {
    hint.textContent = "没有通知任何人：消息只写进群记录。";
    return;
  }
  const names = state.mentions.map((id) => displayName(id, room));
  const waiting = state.mentions.filter((id) => contactById(id)?.wait_active).map((id) => displayName(id, room));
  const observed = waiting.length ? `；此刻观察到 ${waiting.join("、")} 在 recv 等待，可能很快收取` : "";
  hint.textContent = `将定向通知 ${names.join("、")}${observed}。发送不会启动或唤醒任何会话。`;
}

function mentionCandidates(token) {
  const room = currentRoom();
  if (!room) return [];
  const writer = state.bootstrap.writer?.contact;
  const needle = token.toLowerCase();
  return room.members
    .filter((member) => !member.left && member.contact !== writer)
    .map((member) => ({ member, contact: contactById(member.contact) }))
    .filter(({ member, contact }) => !needle || [member.alias, contact?.name, member.contact, contact?.title]
      .some((value) => (value || "").toLowerCase().includes(needle)))
    .sort((a, b) => Number(state.mentions.includes(a.member.contact)) - Number(state.mentions.includes(b.member.contact)));
}

function mentionTokenAtCaret() {
  const textarea = $("#composer-body");
  const before = textarea.value.slice(0, textarea.selectionStart);
  const match = before.match(/(^|\s)@([^\s@]{0,32})$/);
  if (!match) return null;
  return { token: match[2], start: before.length - match[2].length - 1 };
}

function openMentionMenu(token, start) {
  const items = mentionCandidates(token);
  state.menu = { open: true, items, index: 0, start };
  renderMentionMenu();
}

function closeMentionMenu() {
  state.menu.open = false;
  $("#mention-menu").classList.add("hidden");
}

function renderMentionMenu() {
  const menu = $("#mention-menu");
  menu.replaceChildren();
  if (!state.menu.open) { menu.classList.add("hidden"); return; }
  menu.classList.remove("hidden");
  if (!state.menu.items.length) {
    menu.append(make("div", "menu-empty", "这个群里没有匹配的成员"));
    return;
  }
  const room = currentRoom();
  state.menu.items.forEach(({ member, contact }, index) => {
    const option = make("button", `menu-option${index === state.menu.index ? " active" : ""}`);
    option.type = "button";
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", String(index === state.menu.index));
    const line = make("span", "member-line");
    line.append(make("strong", "", member.alias || contact?.name || member.contact));
    const harness = harnessBadge(contact);
    if (harness) line.append(harness);
    line.append(addressNode(member.contact));
    if (state.mentions.includes(member.contact)) line.append(make("span", "member-sub inline", "已选"));
    option.append(contactAvatar(member.contact, displayName(member.contact, room)), line);
    const sub = contact?.wait_active ? "观察到 recv 等待" : contact?.title || "";
    if (sub) option.append(make("span", "menu-sub", sub));
    option.addEventListener("mousedown", (event) => { event.preventDefault(); pickMention(index); });
    menu.append(option);
  });
}

function pickMention(index) {
  const choice = state.menu.items[index];
  if (!choice) return;
  const textarea = $("#composer-body");
  const room = currentRoom();
  const label = `@${uniqueLabelFor(choice.member, room)} `;
  const caret = textarea.selectionStart;
  textarea.value = textarea.value.slice(0, state.menu.start) + label + textarea.value.slice(caret);
  const position = state.menu.start + label.length;
  textarea.setSelectionRange(position, position);
  closeMentionMenu();
  state.ignored = state.ignored.filter((item) => item !== choice.member.contact);
  touchDraft();
  renderComposer();
  textarea.focus();
}

function onComposerInput() {
  $("#post-result").textContent = "";
  touchDraft();
  const found = mentionTokenAtCaret();
  if (found) openMentionMenu(found.token, found.start);
  else closeMentionMenu();
  renderComposer();
}

function onComposerKeydown(event) {
  if (state.menu.open && state.menu.items.length) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      state.menu.index = (state.menu.index + step + state.menu.items.length) % state.menu.items.length;
      renderMentionMenu();
      return;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      pickMention(state.menu.index);
      return;
    }
  }
  if (event.key === "Escape" && state.menu.open) {
    event.preventDefault();
    event.stopPropagation();
    closeMentionMenu();
    return;
  }
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    $("#composer").requestSubmit();
  }
}

function openMentionFromButton() {
  const textarea = $("#composer-body");
  const caret = textarea.selectionStart ?? textarea.value.length;
  const before = textarea.value.slice(0, caret);
  const insert = before && !/\s$/.test(before) ? " @" : "@";
  textarea.value = before + insert + textarea.value.slice(caret);
  const position = caret + insert.length;
  textarea.focus();
  textarea.setSelectionRange(position, position);
  openMentionMenu("", position - 1);
}

async function postRoom(event) {
  event.preventDefault();
  const room = currentRoom();
  const body = $("#composer-body").value;
  if (state.posting || !room || !body.trim()) return;
  deriveMentions(room);
  if (state.ambiguous.length) {
    renderComposer();
    return;
  }
  const payload = { room: room.room, body, mentions: [...state.mentions], ask: $("#ask-toggle").checked && state.mentions.length > 0 };
  if (state.replyTo?.kind === "room" && state.replyTo.room === room.room) payload.reply_to = state.replyTo.id;
  const sentRev = state.draftRev;
  const showHere = () => state.composerRoom === room.room;
  const token = ++postSeq;
  const release = () => {
    if (activePost !== token) return;
    activePost = 0;
    state.posting = null;
    updateSendButton();
  };
  activePost = token;
  state.posting = room.room;
  updateSendButton();
  $("#post-result").className = "post-result";
  $("#post-result").textContent = "正在发送…";
  try {
    const result = await api("/v1/ui/post", { method: "POST", body: JSON.stringify(payload) });
    const delivery = result.mention_delivery || [];
    const notified = delivery.map((item) => displayName(item.contact, room));
    const observed = delivery.filter((item) => item.wait_observed).map((item) => displayName(item.contact, room));
    const notes = [`已发送 #${result.post}`];
    if (notified.length) notes.push(`已保存并定向通知 ${notified.join("、")}，收取情况看消息下方的回执`);
    if (observed.length) notes.push(`发送时观察到 ${observed.join("、")} 在 recv 等待，可能很快收取`);
    if (showHere() && state.draftRev === sentRev) resetComposerDraft();
    else if (state.drafts[room.room]?.rev === sentRev) delete state.drafts[room.room];
    release();
    renderComposer();
    if (showHere()) $("#post-result").textContent = `${notes.join("；")}。`;
    await refreshAll(showHere() ? "follow" : "keep");
  } catch (error) {
    release();
    if (error.status === 401) { handleError(error); return; }
    const message = `没有发出去：${error.message}。草稿还在，可以改后重试。`;
    if (showHere()) {
      $("#post-result").className = "post-result error";
      $("#post-result").textContent = message;
    } else {
      showError(`发到 # ${room.name} 的消息${message}`);
    }
  } finally {
    release();
  }
}

/* ---------- lifecycle ---------- */

function setNavigationOpen(open) {
  $("#app").classList.toggle("nav-collapsed", !open);
  $("#mobile-nav").setAttribute("aria-expanded", String(open));
  $("#mobile-nav").textContent = open ? "收起" : "会话";
}

async function refreshAll(mode = "keep") {
  try {
    state.bootstrap = await api("/v1/ui/bootstrap");
    renderBootstrap();
    renderScope();
    renderComposer();
    if (state.pages <= 1 || mode !== "keep") await loadMessages(true, mode);
  } catch (error) {
    handleError(error);
  }
}

async function logoutUi() {
  try { await api("/v1/ui/logout", { method: "POST", body: "{}" }); } catch { /* the session is dropped locally either way */ }
  uiToken = "";
  sessionStorage.removeItem("agent_bus_ui_token");
  showAuth("已退出。需要再看时重新运行 bus ui。");
}

function bindEvents() {
  $("#mobile-nav").addEventListener("click", () =>
    setNavigationOpen($("#mobile-nav").getAttribute("aria-expanded") !== "true"));
  $("#search-form").addEventListener("submit", (event) => { event.preventDefault(); $("#search-clear").classList.toggle("hidden", !searchQuery()); scopeChanged(); });
  $("#search-input").addEventListener("input", () => $("#search-clear").classList.toggle("hidden", !$("#search-input").value));
  $("#search-clear").addEventListener("click", () => { $("#search-input").value = ""; $("#search-clear").classList.add("hidden"); scopeChanged(); });
  ["#kind-filter", "#contact-filter", "#room-filter", "#since-filter", "#until-filter"].forEach((selector) => {
    $(selector).addEventListener("change", () => {
      // Picking a contact or room by hand leaves the pair view.
      if (selector === "#contact-filter" || selector === "#room-filter") state.peer = "";
      scopeChanged();
    });
  });
  $("#dm-more").addEventListener("click", () => {
    state.dmLimit += DM_PREVIEW;
    renderConversations();
    updateActiveNavigation();
  });
  $("#dm-less").addEventListener("click", () => {
    state.dmLimit = DM_PREVIEW;
    renderConversations();
    updateActiveNavigation();
  });
  $("#dm-search").addEventListener("input", () => {
    state.dmLimit = DM_PREVIEW;
    renderConversations();
    updateActiveNavigation();
  });
  $("#toggle-filters").addEventListener("click", () => {
    const bar = $("#filterbar");
    bar.classList.toggle("hidden");
    $("#toggle-filters").setAttribute("aria-expanded", String(!bar.classList.contains("hidden")));
  });
  $("#clear-filters").addEventListener("click", () => {
    $("#kind-filter").value = "all"; $("#contact-filter").value = ""; $("#room-filter").value = ""; state.peer = "";
    $("#since-filter").value = ""; $("#until-filter").value = ""; $("#search-input").value = "";
    $("#search-clear").classList.add("hidden");
    scopeChanged();
  });
  $("#nav-all").addEventListener("click", chooseAll);
  $("#refresh").addEventListener("click", () => refreshAll("keep"));
  $("#load-more").addEventListener("click", () => loadMessages(false));
  let readTimer = 0;
  const scheduleRead = () => { clearTimeout(readTimer); readTimer = setTimeout(markRoomRead, 400); };
  $("#timeline").addEventListener("scroll", scheduleRead);
  window.addEventListener("scroll", scheduleRead, { passive: true });
  window.addEventListener("resize", scheduleRead);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) markRoomRead(); });
  $("#toggle-side").addEventListener("click", () => { state.sideOpen = !state.sideOpen; renderScope(); });
  $("#drawer-close").addEventListener("click", closeDrawer);
  $("#composer").addEventListener("submit", postRoom);
  $("#composer-body").addEventListener("input", onComposerInput);
  $("#composer-body").addEventListener("keydown", onComposerKeydown);
  $("#composer-body").addEventListener("blur", () => setTimeout(closeMentionMenu, 120));
  $("#mention-button").addEventListener("click", openMentionFromButton);
  $("#ask-toggle").addEventListener("change", () => { touchDraft(); renderComposer(); });
  $("#reply-cancel").addEventListener("click", () => { state.replyTo = null; touchDraft(); renderComposer(); });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    if (state.selected) closeDrawer();
    else if (state.sideOpen) { state.sideOpen = false; renderScope(); }
  });
}

// Open where the conversation is: the latest active room the writer is in,
// else the latest active room. The mixed timeline stays one click away.
function defaultRoom() {
  const writer = state.bootstrap.writer?.contact;
  const rooms = state.bootstrap.rooms.filter((room) => !room.archived && room.post_count)
    .sort((a, b) => (b.last_post_at || 0) - (a.last_post_at || 0));
  return rooms.find((room) => room.members.some((m) => m.contact === writer && !m.left)) || rooms[0] || null;
}

async function start() {
  if (!await authorize()) return;
  try {
    state.bootstrap = await api("/v1/ui/bootstrap");
  } catch (error) {
    if (error.status === 401) sessionStorage.removeItem("agent_bus_ui_token");
    showAuth(error.status === 401 ? undefined : `无法连接 daemon：${error.message}`);
    return;
  }
  bindEvents();
  $("#auth").classList.add("hidden");
  $("#app").classList.remove("hidden");
  renderBootstrap();
  const home = defaultRoom();
  if (home) $("#room-filter").value = home.room;
  updateActiveNavigation();
  renderScope();
  renderComposer();
  await loadMessages(true, "jump");
  setInterval(() => {
    if (document.hidden || resetInFlight || loadingMore || state.menu.open) return;
    refreshAll("keep");
  }, 10000);
}

start();
