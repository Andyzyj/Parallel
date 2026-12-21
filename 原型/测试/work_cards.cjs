// 使用已安装 WebKit 的 Playwright 运行 node --test 原型/测试/work_cards.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { once } = require('node:events');
const fs = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { webkit } = require('playwright');

test('任务卡跨栏保存、取消和关联会话', async t => {
  const home = fs.mkdtempSync(join(tmpdir(), 'parallel-cards-'));
  const folder = join(home, 'parallel-board');
  const file = join(folder, 'work.json');
  const read = () => JSON.parse(fs.readFileSync(file, 'utf8'));
  let server, stopped, browser;
  t.after(async () => {
    try {
      await browser?.close();
    } finally {
      server?.stdin.end();
      await stopped;
      fs.rmSync(home, { recursive: true, force: true });
    }
  });

  const now = Date.now();
  const source = { id: randomUUID(), name: '设计' };
  const other = { id: randomUUID(), name: '文案' };
  const threads = ['初稿', '定稿', '标题', '另一任务的会话'].map((title, i) => ({
    id: randomUUID(), title, updatedAt: now - [3, 1, 2, 0][i],
    projectId: i < 2 ? source.id : other.id,
  }));
  const project = { id: randomUUID(), name: '发布', codexProjectIds: [source.id], threadIds: [] };
  const task = {
    id: randomUUID(), title: '交付', status: 'todo', projectId: project.id, codexProjectId: '',
    threadIds: [threads[0].id, threads[2].id], due: '', notes: '验收',
    createdAt: now, updatedAt: now, log: [{ text: '已排期', at: now }],
  };
  const sibling = { ...task, id: randomUUID(), title: '复核', threadIds: [threads[3].id], status: 'done' };
  fs.mkdirSync(folder, { mode: 0o700 });
  fs.writeFileSync(file, JSON.stringify({ revision: 1, projects: [project], tasks: [task, sibling] }), { mode: 0o600 });

  server = spawn('python3', ['-B', join(__dirname, '..', '本机联动', 'server.py'), '--watch-stdin', '--no-browser'], {
    env: { PATH: process.env.PATH, HOME: home, CODEX_HOME: home, PYTHONUTF8: '1' },
    stdio: ['pipe', 'pipe', 'inherit'],
  });
  stopped = once(server, 'exit');
  const output = await Promise.race([once(server.stdout, 'data'), stopped]);
  const url = String(output[0]).match(/http:\/\/127\.0\.0\.1:\d+\/#[-\w]+/)[0];
  browser = await webkit.launch();
  const page = await browser.newPage({ viewport: { width: 1312, height: 822 } });
  page.setDefaultTimeout(5000);
  // 仅替换 Codex 目录，个人任务仍通过实际的本机服务读写。
  await page.route('**/api/board', async route => {
    const response = await route.fetch();
    if (response.status() === 304) return route.fulfill({ response });
    const board = await response.json();
    await route.fulfill({ response, json: { ...board, projects: [source, other], threads } });
  });
  await page.goto(url);
  const card = page.locator('#surface .workCard').filter({ hasText: '交付' });
  const preview = card.locator('.workLatest');
  assert.match(await preview.innerText(), /定稿/);
  await preview.click();
  const links = page.locator('#workSessions [data-do=realDetail]');
  assert.deepEqual(await links.evaluateAll(nodes => nodes.map(n => n.dataset.key)),
    [threads[1].id, threads[2].id, threads[0].id]);
  await page.locator('.modalHead [data-do=close]').click();

  const title = card.locator('.workOpen');
  const target = page.locator('[data-lane=doing] .blankLane');
  await title.hover();
  await page.mouse.down();
  await target.hover();
  await page.locator('[data-lane=doing].dropHere').waitFor();
  await page.keyboard.press('Escape');
  await page.mouse.up();
  assert.equal(await page.locator('#shade').isVisible(), false);
  assert.equal(read().revision, 1);

  await title.dragTo(target);
  const moved = page.locator('[data-lane=doing] .workCard');
  await moved.waitFor();
  await page.reload();
  await moved.waitFor();
  const saved = read();
  assert.equal(saved.revision, 2);
  assert.deepEqual(saved.tasks, [{ ...task, updatedAt: saved.tasks[0].updatedAt, status: 'doing' }, sibling]);
  await title.click();
  assert.equal(await links.count(), 3);
});

test('跨电脑项目和任务按设备区分同名条目，改名后保留关联', async t => {
  const browser = await webkit.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const local = { id: randomUUID(), name: '设计' };
  const thread = { id: randomUUID(), projectId: local.id, title: '初稿', updatedAt: Date.now() };
  const group = { id: 'a'.repeat(20), name: local.name, source: 'directory' };
  const remote = { ...thread, id: 'b'.repeat(20), projectId: group.id, status: 'unknown' };
  const devices = ['工作站', '笔记本'].map((name, i) => ({
    id: String(i).repeat(20), name, alias: 'Lab-' + i, connection: 'cached',
    projects: [group], threads: [remote],
  }));
  const project = { id: randomUUID(), name: '交付', threadIds: [], codexProjectIds: [local.id] };
  const task = {
    id: randomUUID(), projectId: project.id, title: '校对', threadIds: [thread.id],
    codexProjectId: '', status: 'todo', due: '', notes: '', log: [],
    createdAt: thread.updatedAt, updatedAt: thread.updatedAt,
  };
  const work = { revision: 1, projects: [project], tasks: [task] };
  const board = {
    projects: [local], threads: [thread], work, warnings: [], remote: { devices, warning: '' },
    automatic: { status: 'off', events: [], issues: [] }, numbering: { active: [], failed: [] },
  };
  // HTTP 写入校验在 test_work_api.py 覆盖，这里检查实际表单提交的引用。
  const changes = [];
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ path: join(__dirname, '..', '任务看板.html'), contentType: 'text/html;charset=utf-8' });
    if (path === '/api/board') return route.fulfill({ json: board });
    if (path !== '/api/work') return route.abort();
    const change = route.request().postDataJSON();
    changes.push(change);
    if (change.op === 'project') project.codexProjectIds = change.codexProjectIds;
    else task.threadIds = change.threadIds;
    work.revision++;
    return route.fulfill({ json: { work, id: change.id } });
  });
  const save = async () => {
    await page.click('#workForm [type=submit]');
    await page.locator('#workForm').waitFor({ state: 'detached' });
  };
  await page.goto('http://127.0.0.1:39001/#test');
  await page.click('.personalPanel .panelTop');
  await page.click('[data-do=editProject]');
  await page.fill('#projectQuery', 'lab-0');
  assert.equal(await page.locator('#projectOptions input').count(), 1);
  await page.fill('#projectQuery', '');
  const groups = [local.id], sessions = [thread.id];
  for (const device of devices) {
    groups.push('rp:' + device.id + ':' + group.id);
    await page.selectOption('#projectSource', device.id);
    await page.check('#projectOptions input');
  }
  await save();
  assert.deepEqual(changes[0].codexProjectIds, groups);
  await page.click('.workCard .workOpen');
  await page.click('[data-do=editWork]');
  await page.click('.sessionPicker summary');
  for (const device of devices) {
    sessions.push('rt:' + device.id + ':' + remote.id);
    await page.selectOption('#sessionSource', device.id);
    await page.check('#sessionOptions input');
  }
  await save();
  assert.deepEqual(changes[1].threadIds, sessions);
  devices[0].name = '新工作站';
  devices[0].threads = [remote, { ...remote, id: 'c'.repeat(20), title: '新会话' }];
  devices.reverse();
  await page.reload();
  await page.click('.workCard .workLatest');
  const items = page.locator('#workSessions .sessionList');
  assert.equal(await items.locator('[data-do=realDetail]').count(), 1);
  assert.equal(await items.locator('[data-do=remoteDetail]').count(), 3);
  for (const label of ['新工作站', '笔记本', '新会话', '本机']) assert.ok((await items.innerText()).includes(label));
});
