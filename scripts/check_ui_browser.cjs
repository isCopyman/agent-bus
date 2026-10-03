/* Optional visual smoke test. Requires Playwright; all HTTP uses synthetic data.
   Run: node scripts/check_ui_browser.cjs [screenshot-directory]
   Set PLAYWRIGHT_CHANNEL=chrome to use installed Chrome with an isolated profile. */
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');

(async () => {
  const output = process.argv[2] || fs.mkdtempSync(path.join(os.tmpdir(), 'agentbus-ui-'));
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ headless: true, channel: process.env.PLAYWRIGHT_CHANNEL || undefined });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
    const errors = [], requests = [];
    page.on('pageerror', error => errors.push(error.message));
    const now = Date.now() / 1000;
    const contacts = Array.from({ length: 31 }, (_, i) => ({
      contact: `u${i + 1}`, name: i === 0 ? 'Owner' : i < 3 ? 'opus-1' : `reviewer-${i}`,
      kind: i === 0 ? 'human' : 'agent', harness: i % 2 ? 'claude' : 'codex',
      title: i === 1 ? '设计评审 · AgentBus' : i === 2 ? '前端实现 · 群聊与私聊' : `测试会话 ${i}`,
      cwd: 'agent-bus', last_activity_at: now, retired: false, wait_active: i === 1,
    }));
    const conversations = Array.from({ length: 29 }, (_, i) => ({
      contacts: ['u2', `u${i + 3}`], message_count: 8, last_from: 'u2',
      last_at: now - i * 600, last_preview: '这条只在两位联系人之间，不是群消息的副本。',
    }));
    const room = { room: 'r1', name: 'codeg-relay', archived: false, post_count: 1,
      last_post_at: now, members: contacts.slice(0, 3).map(c => ({ contact: c.contact })) };
    const bootstrap = { ok: true, version: '0.8.2-preview', protocol: 8, schema: 6,
      writer: { contact: 'u1', name: 'Owner' }, can_post: true, rooms: [room], contacts,
      conversations, outgoing: [], stats: { room_posts: 1, direct_messages: 232, pending: 0 } };
    await page.route('http://agentbus.test/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/ui/')) {
        const file = url.pathname === '/ui/' ? 'index.html' : path.basename(url.pathname);
        const type = { html: 'text/html', css: 'text/css', js: 'application/javascript' }[file.split('.').at(-1)];
        return route.fulfill({ contentType: type, body: fs.readFileSync(path.join(__dirname, '../agent_bus/ui', file)) });
      }
      requests.push(url.pathname + url.search);
      let result = { ok: true };
      if (url.pathname === '/v1/ui/bootstrap') result = bootstrap;
      if (url.pathname === '/v1/ui/messages') {
        const dm = url.searchParams.has('peer');
        result = { ok: true, next: null, messages: [{ kind: dm ? 'dm' : 'room', id: 1,
          from_contact: 'u2', from: 'opus-1', to_contact: 'u3', to: 'opus-1', room: dm ? null : 'r1',
          body: dm ? '双人私聊：只有这两个联系人之间的消息。' : '群消息只保存一份。这里讨论 AgentBus 的界面与协作方式。',
          created: now, delivery: 'acked', mentions: [] }] };
      }
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(result) });
    });
    await page.goto('http://agentbus.test/ui/');
    await page.locator('.message').waitFor();
    assert.match(await page.locator('#scope-title').innerText(), /codeg-relay/);
    assert.equal(await page.locator('#dm-list > button').count(), 12);
    await page.screenshot({ path: path.join(output, 'rooms-desktop.png') });
    await page.locator('#dm-list > button').first().click();
    await page.waitForFunction(() => document.querySelector('.message-body')?.textContent.startsWith('双人私聊'));
    assert.match(await page.locator('#scope-title').innerText(), /u2.*u3/s);
    assert.ok(requests.some(url => url.includes('contact=u2') && url.includes('peer=u3')));
    const identity = await page.locator('#dm-list > button').first().evaluate(row => {
      const [a, b] = row.querySelectorAll('.contact-avatar');
      return { colours: [getComputedStyle(a).backgroundColor, getComputedStyle(b).backgroundColor],
        overlap: a.getBoundingClientRect().bottom > b.getBoundingClientRect().top,
        overflow: [...row.querySelectorAll('.pair-avatar .contact-avatar, .pair-avatar .avatar-initials')]
          .some(node => node.scrollWidth > node.clientWidth),
        icons: row.querySelectorAll('.harness-mark svg').length,
        wait: row.querySelector('.avatar-wait')?.title };
    });
    assert.notEqual(identity.colours[0], identity.colours[1]);
    assert.equal(identity.overlap, true); assert.equal(identity.icons, 2);
    assert.equal(identity.overflow, false, 'stacked avatar initials must fit without clipping');
    assert.match(identity.wait, /不代表在线/);
    await page.screenshot({ path: path.join(output, 'dm-desktop.png') });
    await page.locator('#dm-search').fill('前端实现');
    assert.equal(await page.locator('#dm-list > button').count(), 1);
    await page.locator('#dm-search').fill('missing');
    assert.equal(await page.locator('#dm-list > button').count(), 0);
    assert.match(await page.locator('#dm-status').innerText(), /没有匹配/);
    await page.locator('#dm-search').fill('');
    await page.locator('#dm-more').click();
    assert.equal(await page.locator('#dm-list > button').count(), 24);
    await page.locator('#dm-less').click();
    assert.equal(await page.locator('#dm-list > button').count(), 12);
    await page.locator('#directory > summary').click();
    await page.locator('#contact-list [data-contact="u2"]').click();
    assert.match(await page.locator('#scope-title').innerText(), /全部消息/);
    await page.locator('#dm-list > button').first().click();
    await page.setViewportSize({ width: 400, height: 760 });
    assert.equal(await page.locator('#conversation-nav').isVisible(), false);
    await page.screenshot({ path: path.join(output, 'dm-mobile.png'), fullPage: true });
    await page.locator('#mobile-nav').click();
    assert.equal(await page.locator('#conversation-nav').isVisible(), true);
    await page.locator('#dm-list > button').first().scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(output, 'nav-mobile.png'), fullPage: true });
    await page.locator('#dm-list > button').first().click();
    assert.equal(await page.locator('#conversation-nav').isVisible(), false);
    const widths = await page.evaluate(() => [document.documentElement.scrollWidth, window.innerWidth]);
    assert.ok(widths[0] <= widths[1], `horizontal overflow: ${widths}`);
    assert.deepEqual(errors, []);
    console.log(`Browser checks passed; screenshots: ${output}`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
