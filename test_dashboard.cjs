const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function dashboard() {
  const nodes = new Map();
  const timers = new Map();
  const storage = new Map();
  const handlers = new Map();
  let next = 0;
  const context = vm.createContext({
    Intl, Date, Map, Set, Promise,
    document: {
      addEventListener: (name, handler) => handlers.set(name, handler),
      getElementById(id) {
        if (!nodes.has(id)) nodes.set(id, {setAttribute(key, value) { this[key] = value; }});
        return nodes.get(id);
      },
      querySelector: () => ({content: 'test'}),
    },
    localStorage: {setItem: (key, value) => storage.set(key, value)},
    setInterval: (callback, delay) => { timers.set(++next, {callback, delay}); return next; },
    clearInterval: (id) => timers.delete(id),
  });
  const source = fs.readFileSync(__dirname + '/web/dashboard.js', 'utf8');
  vm.runInContext(source.slice(0, source.indexOf('byId("action-form").addEventListener')), context);
  vm.runInContext('renderQuota = () => {}; renderQuotaControls = () => {};', context);
  return {context, nodes, timers, storage, handlers, source, run: (code) => vm.runInContext(code, context)};
}

test('auto refresh has one 60-second timer and remembers on/off', () => {
  const app = dashboard();
  app.run('setAutoRefresh(true); setAutoRefresh(true);');
  assert.equal(app.timers.size, 1);
  assert.equal([...app.timers.values()][0].delay, 60_000);
  assert.equal(app.nodes.get('auto-refresh')['aria-checked'], 'true');
  app.run('setAutoRefresh(false);');
  assert.equal(app.timers.size, 0);
  assert.equal(app.storage.get('codex-accounts-auto-refresh'), 'false');
  assert.equal(app.nodes.get('auto-refresh')['aria-checked'], 'false');
});

test('background update check shows badge and banner and clears them when current', async () => {
  const app = dashboard();
  app.context.nextVersion = {available:true, latest:'a'.repeat(40)};
  app.run('request = async () => nextVersion;');
  await app.run('pollAppUpdate()');
  assert.equal(app.nodes.get('app-update-badge').hidden, false);
  assert.equal(app.nodes.get('app-update-banner').hidden, false);
  app.context.nextVersion = {available:false, latest:'a'.repeat(40)};
  await app.run('pollAppUpdate()');
  assert.equal(app.nodes.get('app-update-badge').hidden, true);
  assert.equal(app.nodes.get('app-update-banner').hidden, true);
});

test('background update failure preserves known badge and avoids overlapping checks', async () => {
  const app = dashboard();
  app.run('renderUpdateAvailability({available:true,latest:"abcdef0"}); request = async () => { throw new Error("offline"); };');
  await app.run('pollAppUpdate()');
  assert.equal(app.nodes.get('app-update-badge').hidden, false);
  assert.equal(app.run('state.updateChecking'), false);
  let resolve;
  let calls = 0;
  app.context.waitForVersion = () => { calls++; return new Promise(done => { resolve = done; }); };
  app.run('request = waitForVersion;');
  const first = app.run('pollAppUpdate()');
  await app.run('pollAppUpdate()');
  assert.equal(calls, 1);
  resolve({available:false,latest:'abcdef0'});
  await first;
});

test('post-action quota waits for an old read then requests fresh quota with polling off', async () => {
  const app = dashboard();
  const resolvers = [];
  app.context.fetchQuota = () => new Promise((resolve) => resolvers.push(resolve));
  app.run('state.profiles = [{name: "target"}]; request = fetchQuota; setAutoRefresh(false);');
  const old = app.run('checkQuota("target")');
  const fresh = app.run('refreshActionQuota("target")');
  assert.equal(resolvers.length, 1);
  resolvers[0]({five_hour: {remaining: 90}});
  await old;
  await Promise.resolve();
  assert.equal(resolvers.length, 2);
  resolvers[1]({five_hour: {remaining: 89}});
  await fresh;
  assert.equal(app.run('state.quota.get("target").five_hour.remaining'), 89);
  assert.equal(app.timers.size, 0);
});

test('overlapping quota reads share the in-flight request', async () => {
  const app = dashboard();
  let finish;
  let requests = 0;
  app.context.fetchQuota = () => { requests++; return new Promise((resolve) => { finish = resolve; }); };
  app.run('state.profiles = [{name: "target"}]; request = fetchQuota;');
  const first = app.run('checkQuota("target")');
  const second = app.run('checkQuota("target")');
  assert.equal(first, second);
  assert.equal(requests, 1);
  finish({credits: 0});
  await first;
  assert.equal(app.run('state.pending.size'), 0);
  assert.equal(app.run('state.quotaTasks.size'), 0);
});

test('clicking a quota cell selects its row instead of leaving the active account selected', async () => {
  const app = dashboard();
  app.run('renderProfiles = () => {}; renderDetails = () => {}; state.profiles = [{name:"erfan"},{name:"sepehr2"}]; state.selected = "sepehr2";');
  const start = app.source.indexOf('document.addEventListener("click",');
  app.run(app.source.slice(start, app.source.indexOf('\ndocument.querySelectorAll(".brand-icon', start)));
  await app.handlers.get('click')({target: {closest: (selector) => selector === '[data-row-profile]' ? {dataset:{rowProfile:'erfan'}} : null}});
  assert.equal(app.run('state.selected'), 'erfan');
});

test('delete button targets its bound account even if global selection has changed', async () => {
  const app = dashboard();
  app.run('state.selected = "sepehr2"; openDialog = (action, name) => { state.action = {type: action, name}; };');
  const start = app.source.indexOf('document.addEventListener("click",');
  app.run(app.source.slice(start, app.source.indexOf('\ndocument.querySelectorAll(".brand-icon', start)));
  const control = {dataset: {action:'remove', targetProfile:'erfan'}};
  await app.handlers.get('click')({target: {closest: (selector) => selector === 'button' ? control : null}});
  assert.equal(app.run('state.action.name'), 'erfan');
  assert.equal(app.run('state.action.type'), 'remove');
  assert.equal(app.run('state.selected'), 'sepehr2');
});
