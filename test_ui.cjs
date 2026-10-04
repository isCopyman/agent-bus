/* No browser dependency: exercise navigation and receipt guards in the real UI. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('submission facts do not claim read until explicit ACK', () => {
  const h = harness();
  const pending = h.run(`submissionFacts({urgent_delivery:{channel:'queue',submitted_at:1000,outcome:'ok',truncated:0}})`);
  assert.match(pending, /queue 已提交/);
  assert.match(pending, /不代表已读/);
  assert.doesNotMatch(pending, /显式确认已读/);
  assert.match(h.run(`submissionFacts({ack_method:'hook-shown'})`), /显式确认已读/);
  assert.match(h.run(`submissionFacts({urgent_delivery:{channel:'hook',submitted_at:1000,outcome:'uncertain',truncated:1}})`), /结果不确定.*正文截断/);
});

function harness() {
  class Element {
    constructor() {
      this.value = ''; this.children = []; this.dataset = {}; this.events = {};
      this.attrs = {}; this.textContent = ''; this.classes = new Set();
      this.classList = { toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name),
        add: name => this.classes.add(name), remove: name => this.classes.delete(name) };
    }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; this.textContent = ''; }
    setAttribute(k, v) { this.attrs[k] = v; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(k, fn) { this.events[k] = fn; }
    getBoundingClientRect() { return this.rect || { top: 10, bottom: 200, height: 190 }; }
  }
  const nodes = new Map();
  const document = { hidden: false, createElement: () => new Element(), createElementNS: () => new Element(),
    querySelector: key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); },
    querySelectorAll: () => [], addEventListener() {} };
  const context = vm.createContext({ document, window: { innerHeight: 800, addEventListener() {} },
    console, URLSearchParams, AbortController, Date, Intl, setTimeout, clearTimeout,
    sessionStorage: { getItem() { return ''; } } });
  const source = fs.readFileSync(require('node:path').join(__dirname, 'agent_bus/ui/app.js'), 'utf8');
  vm.runInContext(source.replace(/start\(\);\s*$/, ''), context);
  const run = code => vm.runInContext(code, context);
  run(`state.bootstrap = {writer:{contact:'u1'},can_post:true,contacts:[
    {contact:'u1',name:'Owner',kind:'human'},
    {contact:'u2',name:'opus-1',harness:'claude',title:'评审会话'},
    {contact:'u3',name:'opus-1',harness:'codex',title:'实现会话'}],
    rooms:[{room:'r1',name:'协作',members:[{contact:'u1'}],post_count:1}],
    conversations:[{contacts:['u2','u3'],last_from:'u2',last_preview:'review',last_at:1,message_count:1}]};
    $('#kind-filter').value='all';`);
  const text = node => [node.textContent, ...node.children.map(text)].join(' ');
  return { run, node: key => document.querySelector(key), text };
}

test('same-name DM participants show separate stable addresses and session context', () => {
  const h = harness(); h.run('renderConversations()');
  const row = h.node('#dm-list').children[0];
  assert.match(h.text(row), /opus-1 u2/); assert.match(h.text(row), /opus-1 u3/);
  assert.match(row.title, /Claude · 评审会话/); assert.match(row.title, /Codex · 实现会话/);
  assert.equal(row.children[0].children.length, 2);
  assert.equal(row.children[0].children[0].children[0].textContent, 'O');
  assert.equal(row.children[1].children.length, 2);
});

test('identity colour survives rename; avatar shows harness and factual wait marker', () => {
  const h = harness();
  const colour = h.run("contactTone('u2')");
  assert.notEqual(colour, h.run("contactTone('u3')"));
  h.run("state.bootstrap.contacts[1].name='renamed';state.bootstrap.contacts[1].wait_active=true");
  assert.equal(h.run("contactTone('u2')"), colour);
  const avatar = h.run("contactAvatar('u2')");
  assert.match(avatar.attrs['aria-label'], /Claude.*不代表在线/);
  assert.equal(avatar.children[1].children[0].attrs.viewBox, '0 0 16 16');
  assert.equal(h.run("contactTone('u1')"), 'contact-human');
});

test('priority badge and legacy urgent field work for continued messages', () => {
  const h = harness();
  for (const flag of ['priority', 'urgent']) {
    const node = h.run(`messageNode({kind:'dm',id:99,created:1,from_contact:'u2',to_contact:'u1',
      from:'opus-1',body:'stop',${flag}:true,attachments:[]}, {continued:true})`);
    assert.match(h.text(node), /PRIORITY · 优先关注/);
  }
});

test('DM search matches stable address, session title and harness; empty results are explicit', () => {
  const h = harness();
  for (const term of ['u3', '实现会话', 'CLAUDE']) {
    h.node('#dm-search').value = term; h.run('renderConversations()');
    assert.equal(h.node('#dm-list').children.length, 1);
  }
  h.node('#dm-search').value = 'missing'; h.run('renderConversations()');
  assert.equal(h.node('#dm-list').children.length, 0);
  assert.match(h.node('#dm-status').textContent, /没有匹配/);
  h.run('state.bootstrap.conversations=[];renderConversations()');
  assert.match(h.node('#dm-status').textContent, /还没有私聊记录/);
});

test('DM list expands in batches and keeps the selected older conversation when collapsed', () => {
  const h = harness();
  h.run(`state.bootstrap.conversations = Array.from({length:30}, (_,i)=>({contacts:['u2','u'+(i+3)],last_from:'u2'}));
    state.peer='u32'; $('#contact-filter').value='u2'; $('#kind-filter').value='dm';renderConversations();`);
  assert.equal(h.node('#dm-list').children.length, 13);
  assert.equal(h.node('#dm-list').children.at(-1).dataset.pair, 'u2|u32');
  h.run('state.dmLimit=24;renderConversations()');
  assert.equal(h.node('#dm-list').children.length, 25);
  h.run('state.dmLimit=36;renderConversations()');
  assert.equal(h.node('#dm-list').children.length, 30);
  assert.ok(h.node('#dm-more').classes.has('hidden'));
});

test('pair search stays scoped to both parties, while all-messages clears DM-only mode', () => {
  const h = harness(); h.run(`scopeChanged=()=>{};chooseConversation(['u2','u3']);`);
  let params = new URLSearchParams(h.run('queryParams().toString()'));
  assert.equal(params.get('contact'), 'u2'); assert.equal(params.get('peer'), 'u3');
  assert.equal(params.get('kind'), 'dm');
  h.run(`renderSidePanel=()=>{};$('#search-input').value='review';renderScope()`);
  assert.match(h.node('#scope-sub').textContent, /u2.*u3/);
  h.run('chooseAll()'); params = new URLSearchParams(h.run('queryParams().toString()'));
  assert.equal(params.get('kind'), 'all'); assert.equal(params.has('peer'), false);
  assert.equal(params.has('contact'), false);
});

test('contact view is explicitly an activity aggregate, not a DM pair', () => {
  const h = harness();
  h.run(`scopeChanged=()=>{};renderSidePanel=()=>{};chooseContact('u2');renderScope()`);
  assert.match(h.text(h.node('#scope-title')), /opus-1 的全部消息/);
  assert.match(h.text(h.node('#scope-sub')), /群发言.*不是与 TA 的单独私聊/);
  assert.equal(h.run('currentPair()'), null);
});

function readHarness() {
  const h = harness();
  h.run(`$('#room-filter').value='r1'; const requests=[];
    captureAnchor=()=>({});renderTimeline=()=>{};restoreAnchor=()=>{};refreshSelectedItem=()=>{};
    showError=()=>{};refreshBootstrapOnly=()=>{};
    api=async(path,options)=>{requests.push({path,options});return {messages:[{kind:'room',room:'r1',id:7}],next:null};};`);
  return h;
}

test('short visible room ACKs once after successful render without a scroll event', async () => {
  const h = readHarness(); await h.run('loadMessages(true)'); h.run('markRoomRead()');
  assert.equal(h.run('requests.filter(r=>r.path==="/v1/ui/read").length'), 1);
});

test('offscreen latest post and stale search scope cannot ACK', async () => {
  const h = readHarness();
  h.node('#timeline-items [data-key="room:7"]').rect = {top:900,bottom:1000,height:100};
  await h.run('loadMessages(true)');
  assert.equal(h.run('requests.filter(r=>r.path==="/v1/ui/read").length'), 0);
  h.node('#timeline-items [data-key="room:7"]').rect = {top:10,bottom:100,height:90};
  h.run(`state.loadedScope='q=old-search';markRoomRead()`);
  assert.equal(h.run('requests.filter(r=>r.path==="/v1/ui/read").length'), 0);
});
