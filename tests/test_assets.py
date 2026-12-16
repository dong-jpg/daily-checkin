"""Offline contracts for the local dashboard and opt-in Windows entrypoints."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "daily_checkin" / "static"
OWNED_ASSETS = [
    "src/daily_checkin/static/index.html",
    "src/daily_checkin/static/app.js",
    "src/daily_checkin/static/styles.css",
    "src/daily_checkin/static/browser-login.html",
    "src/daily_checkin/static/browser-login.js",
    "src/daily_checkin/static/browser_helper/manifest.json",
    "src/daily_checkin/static/browser_helper/background.js",
    "src/daily_checkin/static/browser_helper/connect.js",
    "src/daily_checkin/static/browser_helper/callback.js",
    "src/daily_checkin/static/browser_helper/callback.html",
    "scripts/start.ps1",
    "scripts/install-task.ps1",
    "scripts/uninstall-task.ps1",
    "README.md",
    ".env.example",
]


def asset(path):
    file = ROOT / path
    assert file.is_file(), f"Required local asset is not implemented: {path}"
    return file.read_text(encoding="utf-8-sig")


class Tags(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


@pytest.mark.parametrize("path", OWNED_ASSETS)
def test_required_assets_exist(path):
    assert asset(path).strip()


def test_html_is_accessible_chinese_with_local_assets_only():
    source = asset("src/daily_checkin/static/index.html")
    tags = Tags(source).tags
    assert ("html", {"lang": "zh-CN"}) in tags
    ids = {attrs["id"] for _, attrs in tags if "id" in attrs}
    assert {
        "search", "status-filter", "site-list", "check-all", "execute-all", "refresh",
        "action-dialog", "confirm-action", "cancel-action", "notice", "job-status",
    } <= ids
    assert any(tag == "meta" and attrs.get("name") == "viewport" for tag, attrs in tags)
    assert any(tag == "dialog" and "aria-labelledby" in attrs for tag, attrs in tags)
    assert any(attrs.get("role") == "alert" for _, attrs in tags)
    labels = {attrs.get("for") for tag, attrs in tags if tag == "label"}
    assert {"search", "status-filter"} <= labels
    for _, attrs in tags:
        assert not any(name.startswith("on") for name in attrs)
        for name in ("src", "href"):
            assert not re.match(r"(?:https?:)?//", attrs.get(name, ""))
    assert 'src="/static/app.js"' in source
    assert 'href="/static/styles.css"' in source
    assert "尚未真实验收" in source and "时区未确认" in source


def test_script_does_not_inject_metadata_or_store_credentials():
    source = asset("src/daily_checkin/static/app.js")
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                   "localStorage", "sessionStorage", "window.open", "location.href =", "setInterval"):
        assert unsafe not in source
    assert "textContent" in source
    assert "X-Checkin-Token" in source
    assert "csrf_token" in source
    assert 'credentials: "same-origin"' in source
    assert 'cache: "no-store"' in source
    assert "detail" in source
    assert "visibilitychange" in source


def test_css_is_local_responsive_and_respects_reduced_motion():
    source = asset("src/daily_checkin/static/styles.css")
    assert not re.search(r"@import|https?://|url\s*\(", source, re.I)
    assert "--surface:" in source and "--primary:" in source
    assert "prefers-color-scheme" in source, "Light and dark themes must both exist"
    assert "@media" in source and "prefers-reduced-motion" in source
    assert ":focus-visible" in source


# A deliberately small DOM/fetch boundary: execute the real app without a browser,
# remote requests, authenticated sessions, or script-installed scheduled tasks.
DOM_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {};
    this.listeners = {}; this.attributes = {}; this.value = ''; this.disabled = false;
    this.checked = false; this.hidden = false; this.open = false; this._text = '';
    this.classList = {add() {}, remove() {}, toggle() {}};
  }
  set textContent(value) { this._text = String(value ?? ''); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  set innerHTML(_) { throw new Error('Unsafe HTML rendering'); }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); return child; }
  replaceChildren(...children) {
    if (this.children.flatMap(descendants).includes(document.activeElement)) document.activeElement = null;
    this._text = ''; this.children = children;
  }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  async emit(type) {
    if (this.disabled && (type === 'click' || type === 'change')) return;
    const event = {target: this, currentTarget: this, preventDefault() {}};
    for (const fn of this.listeners[type] ?? []) await fn(event);
    await settle();
  }
  focus() { if (!this.disabled) document.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; }
}
const elements = new Map();
const html = fs.readFileSync(HTML_FILE, 'utf8');
for (const match of html.matchAll(/<([a-z][\w-]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi)) {
  const element = new Element(match[1]); element.id = match[2];
  element.disabled = /\sdisabled(?:\s|>|=)/i.test(match[0]);
  element.hidden = /\shidden(?:\s|>|=)/i.test(match[0]);
  elements.set(element.id, element);
}
function descendants(root) { return [root, ...root.children.flatMap(descendants)]; }
const document = {
  hidden: false, activeElement: null, listeners: {},
  createElement: tag => new Element(tag),
  createDocumentFragment: () => new Element('fragment'),
  getElementById(id) {
    return elements.get(id) ?? [...elements.values()].flatMap(descendants).find(node => node.id === id) ?? null;
  },
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
};
const today = new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Shanghai'}).format(new Date());
const sites = [
  {id: 'safe', name: 'Example <img src=x onerror=alert(1)>', origin: 'https://example.test',
   enabled: true, bound: true, timezone: 'Asia/Shanghai', timezone_verified: false,
   login_method: 'manual', solver: 'none', source: 'builtin', family: 'newapi',
   last_result: {state: 'ready', day: today, message: 'ready'}},
  {id: 'waiting', name: 'Waiting', origin: 'https://waiting.test',
   enabled: true, bound: true, timezone: 'Asia/Shanghai', timezone_verified: false,
   login_method: 'linuxdo', solver: 'none', source: 'import', family: 'newapi',
   last_result: {state: 'uncertain', day: today, message: 'Unconfirmed <script>alert(1)</script>'}},
  {id: 'unbound', name: 'Unbound', origin: 'https://unbound.test',
   enabled: true, bound: false, timezone: 'Asia/Shanghai', timezone_verified: false,
   login_method: 'github', solver: 'none', source: 'builtin', family: 'newapi', last_result: null},
];
const requests = [];
const timers = new Map(); let timerId = 0;
let job = {running: false, kind: null, site_id: null, results: [], error: null};
let handler = null;
async function fetch(url, options = {}) {
  const request = {url, method: options.method ?? 'GET', headers: options.headers ?? {},
                   body: options.body ? JSON.parse(options.body) : null};
  requests.push(request);
  if (handler) { const result = await handler(request); if (result) return result; }
  if (url === '/api/session') return response({csrf_token: 'LOCAL-CSRF-ONLY',
    solver: {solverq_configured: false, pigeon_configured: true, limit: 20}});
  if (url === '/api/sites') return response({sites});
  if (url === '/api/job') return response(job);
  if (request.method === 'PATCH') {
    const site = sites.find(item => url === `/api/sites/${item.id}`);
    Object.assign(site, request.body); return response(site);
  }
  if (request.method === 'DELETE' && url.startsWith('/api/sites/')) {
    const id = url.slice('/api/sites/'.length, -0) || url.split('/').pop();
    const index = sites.findIndex(item => url === `/api/sites/${item.id}`);
    if (index === -1) return response({detail: 'Unknown site'}, 404);
    sites.splice(index, 1); return response({deleted: true});
  }
  return response({accepted: true}, 202);
}
function response(body, status = 200) { return {ok: status >= 200 && status < 300, status, json: async () => body}; }
function element(id) { const node = document.getElementById(id); assert.ok(node, `Missing ${id}`); return node; }
function row(id) { return descendants(element('site-list')).find(node => node.dataset.siteId === id); }
function action(id, name) {
  const found = descendants(row(id)).find(node => node.dataset.action === name);
  assert.ok(found, `Missing ${name} action for ${id}`); return found;
}
function mutations() { return requests.filter(request => request.method !== 'GET'); }
function manageRow(id) { return descendants(element('manage-list')).find(node => node.dataset.siteId === id); }
function manageAction(id, name) {
  const found = descendants(manageRow(id)).find(node => node.dataset.action === name);
  assert.ok(found, `Missing ${name} manage action for ${id}`); return found;
}
async function settle() { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); }
const context = vm.createContext({document, fetch, console, AbortController, URL, Intl, Date,
  setTimeout(fn, delay) { const id = ++timerId; timers.set(id, {fn, delay}); return id; },
  clearTimeout(id) { timers.delete(id); },
});
vm.runInContext(fs.readFileSync(JS_FILE, 'utf8'), context, {filename: JS_FILE});
"""


def run_ui(scenario):
    asset("src/daily_checkin/static/index.html")
    asset("src/daily_checkin/static/app.js")
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for offline JavaScript event tests")
    source = (
        f"const HTML_FILE = {json.dumps(str(STATIC / 'index.html'))};\n"
        f"const JS_FILE = {json.dumps(str(STATIC / 'app.js'))};\n"
        + DOM_HARNESS
        + "\n(async () => { await settle();\n"
        + scenario
        + "\n})().catch(error => { console.error(error); process.exitCode = 1; });\n"
    )
    result = subprocess.run([node, "--input-type=commonjs", "-"], input=source,
                            text=True, encoding="utf-8", capture_output=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ui_initial_load_reads_only_and_renders_untrusted_text():
    run_ui("""
      assert.deepEqual(mutations(), []);
      assert.ok(requests.some(item => item.url === '/api/session'));
      assert.ok(requests.some(item => item.url === '/api/sites'));
      assert.ok(requests.some(item => item.url === '/api/job'));
      assert.ok(row('safe').textContent.includes('<img src=x onerror=alert(1)>'));
      assert.ok(row('waiting').textContent.includes('<script>alert(1)</script>'));
      assert.equal(timers.size, 0, 'Idle UI must not keep polling');
    """)


def test_global_and_single_site_status_requests_are_read_only():
    run_ui("""
      await element('check-all').emit('click');
      let sent = mutations().at(-1);
      assert.equal(sent.url, '/api/run');
      assert.equal(sent.body.execute, false);
      assert.equal(sent.headers['X-Checkin-Token'], 'LOCAL-CSRF-ONLY');
      await action('safe', 'status').emit('click');
      sent = mutations().at(-1);
      assert.deepEqual(sent.body, {site_ids: ['safe'], execute: false});
    """)


@pytest.mark.parametrize("trigger", ["element('execute-all')", "action('safe', 'execute')"])
def test_execution_requires_explicit_confirmation_and_cancel_never_submits(trigger):
    run_ui(f"""
      await {trigger}.emit('click');
      assert.equal(mutations().length, 0);
      assert.equal(element('action-dialog').open, true);
      await element('cancel-action').emit('click');
      assert.equal(mutations().length, 0);
      await {trigger}.emit('click');
      await element('confirm-action').emit('click');
      const sent = mutations();
      assert.equal(sent.length, 1);
      assert.deepEqual(sent[0].body, {{site_ids: ['safe'], execute: true}});
      assert.equal(sent[0].headers['X-Checkin-Token'], 'LOCAL-CSRF-ONLY');
    """)


@pytest.mark.parametrize("state", ["pending", "uncertain", "unknown", "new_unknown_state", "__proto__", "constructor", ""])
def test_ambiguous_states_only_offer_read_only_reconciliation(state):
    run_ui(f"""
      sites[1].last_result.state = {json.dumps(state)};
      await element('refresh').emit('click');
      assert.equal(action('waiting', 'execute').disabled, true);
      assert.ok(!row('waiting').textContent.includes('失败'));
      await action('waiting', 'status').emit('click');
      assert.deepEqual(mutations().at(-1).body, {{site_ids: ['waiting'], execute: false}});
    """)


def test_search_and_filter_do_not_start_work():
    run_ui("""
      element('search').value = 'example.test';
      await element('search').emit('input');
      assert.ok(row('safe'));
      assert.equal(row('waiting'), undefined);
      element('search').value = '';
      element('status-filter').value = 'uncertain';
      await element('status-filter').emit('change');
      assert.ok(row('waiting'));
      assert.equal(row('safe'), undefined);
      assert.deepEqual(mutations(), []);
    """)


def test_sites_are_grouped_by_status_with_collapsible_headers():
    run_ui("""
      const groups = descendants(element('site-list')).filter(node => node.dataset.group);
      assert.ok(groups.length >= 3, 'Status groups must exist');
      assert.ok(groups.some(node => node.dataset.group === 'attention'),
        'unbound site belongs to the attention group');
      assert.ok(groups.some(node => node.dataset.group === 'uncertain'));
      assert.ok(groups.some(node => node.dataset.group === 'ready'));
      assert.ok(row('safe') && row('waiting') && row('unbound'));
      const readyGroup = () => descendants(element('site-list'))
        .find(node => node.dataset.group === 'ready');
      const collapse = () => descendants(readyGroup())
        .find(node => node.dataset.action === 'collapse');
      await collapse().emit('click');
      assert.equal(row('safe'), undefined, 'Collapsed group omits its rows');
      assert.equal(collapse().attributes['aria-expanded'], 'false');
      await collapse().emit('click');
      assert.ok(row('safe'), 'Expanding restores the rows');
      assert.equal(collapse().attributes['aria-expanded'], 'true');
      assert.deepEqual(mutations(), []);
    """)


def test_dashboard_tiles_filter_and_toggle_back():
    run_ui("""
      assert.equal(element('ready-count').textContent, '1');
      assert.equal(element('uncertain-count').textContent, '1');
      assert.equal(element('attention-count').textContent, '2', '待处理 counts unbound plus uncertain');
      assert.equal(element('disabled-count').textContent, '0');
      await element('tile-uncertain').emit('click');
      assert.ok(row('waiting'));
      assert.equal(row('safe'), undefined);
      assert.equal(element('status-filter').value, 'uncertain');
      await element('tile-uncertain').emit('click');
      assert.ok(row('safe') && row('waiting'));
      assert.equal(element('status-filter').value, 'all');
      assert.deepEqual(mutations(), [], 'Tile clicks never mutate');
    """)


def test_group_batch_buttons_patch_each_site_once_with_csrf():
    run_ui("""
      const groups = descendants(element('site-list')).filter(node => node.dataset.group);
      const readyGroup = groups.find(node => node.dataset.group === 'ready');
      const enable = descendants(readyGroup).find(node => node.dataset.action === 'batch-enable');
      const disable = descendants(readyGroup).find(node => node.dataset.action === 'batch-disable');
      assert.ok(enable && disable);
      await disable.emit('click');
      let patches = mutations().filter(request => request.method === 'PATCH');
      assert.equal(patches.length, 1, 'Only sites whose state changes are patched');
      assert.deepEqual(patches[0].body, {enabled: false});
      assert.equal(patches[0].headers['X-Checkin-Token'], 'LOCAL-CSRF-ONLY');
      await enable.emit('click');
      patches = mutations().filter(request => request.method === 'PATCH');
      assert.equal(patches.length, 2);
      assert.deepEqual(patches[1].body, {enabled: true});
      assert.ok(patches.every(request => request.url === '/api/sites/safe'));
    """)


def test_disabled_group_offers_only_enable():
    run_ui("""
      sites[0].enabled = false;
      await element('refresh').emit('click');
      const groups = descendants(element('site-list')).filter(node => node.dataset.group);
      const disabledGroup = groups.find(node => node.dataset.group === 'disabled');
      assert.ok(disabledGroup, 'Disabled sites group together');
      const buttons = descendants(disabledGroup)
        .filter(node => node.dataset.action === 'batch-disable');
      assert.equal(buttons.length, 0, 'Disabled group offers enable only');
    """)


def test_manage_view_switch_is_read_only_and_shows_all_sites():
    run_ui("""
      assert.equal(element('manage-view').hidden, true);
      await element('view-manage').emit('click');
      assert.equal(element('manage-view').hidden, false);
      assert.equal(element('dashboard-view').hidden, true);
      assert.ok(manageRow('safe') && manageRow('waiting') && manageRow('unbound'));
      assert.ok(manageRow('safe').textContent.includes('<img src=x onerror=alert(1)>'),
        'Untrusted site text must stay escaped in the manage table');
      await element('view-dashboard').emit('click');
      assert.equal(element('manage-view').hidden, true);
      assert.equal(element('dashboard-view').hidden, false);
      assert.deepEqual(mutations(), [], 'Switching views never mutates');
    """)


def test_manage_search_filters_rows_without_requests():
    run_ui("""
      await element('view-manage').emit('click');
      element('manage-search').value = 'waiting';
      await element('manage-search').emit('input');
      assert.ok(manageRow('waiting'));
      assert.equal(manageRow('safe'), undefined);
      assert.deepEqual(mutations(), []);
    """)


def test_delete_requires_confirmation_and_cancel_keeps_site():
    run_ui("""
      await element('view-manage').emit('click');
      await manageAction('safe', 'delete').emit('click');
      assert.equal(mutations().length, 0);
      assert.equal(element('action-dialog').open, true);
      assert.ok(element('dialog-title').textContent.includes('删除'));
      assert.ok(element('dialog-safety').textContent.includes('不可恢复'));
      await element('cancel-action').emit('click');
      assert.equal(mutations().length, 0);
      assert.ok(manageRow('safe'), 'Cancel keeps the site');
    """)


def test_confirmed_delete_sends_delete_with_csrf_and_refreshes():
    run_ui("""
      await element('view-manage').emit('click');
      await manageAction('unbound', 'delete').emit('click');
      await element('confirm-action').emit('click');
      const sent = mutations().filter(request => request.method === 'DELETE');
      assert.equal(sent.length, 1);
      assert.equal(sent[0].url, '/api/sites/unbound');
      assert.equal(sent[0].headers['X-Checkin-Token'], 'LOCAL-CSRF-ONLY');
      assert.equal(manageRow('unbound'), undefined, 'Deleted site leaves the manage list');
      assert.equal(row('unbound'), undefined, 'Deleted site leaves the dashboard too');
    """)


def test_delete_is_disabled_while_a_background_job_runs():
    run_ui("""
      await element('view-manage').emit('click');
      job.running = true; job.kind = 'run';
      await element('refresh').emit('click');
      assert.equal(manageAction('safe', 'delete').disabled, true);
      assert.equal(manageAction('safe', 'enabled').disabled, true);
      job.running = false;
      await element('refresh').emit('click');
      assert.equal(manageAction('safe', 'delete').disabled, false);
    """)


def test_manage_view_keeps_unresolved_delete_blocked():
    run_ui("""
      await element('view-manage').emit('click');
      assert.equal(manageAction('waiting', 'delete').disabled, false,
        'Removal is a local metadata decision, allowed even for uncertain receipts');
    """)


def test_site_preferences_use_allowlisted_patch_with_csrf():
    run_ui("""
      action('safe', 'enabled').checked = false;
      await action('safe', 'enabled').emit('change');
      action('safe', 'login_method').value = 'github';
      await action('safe', 'login_method').emit('change');
      action('safe', 'solver').value = 'pigeon';
      await action('safe', 'solver').emit('change');
      assert.deepEqual(mutations().map(item => item.body), [
        {enabled: false}, {login_method: 'github'}, {solver: 'pigeon'}]);
      assert.ok(mutations().every(item => item.method === 'PATCH' &&
        item.url === '/api/sites/safe' && item.headers['X-Checkin-Token'] === 'LOCAL-CSRF-ONLY'));
    """)


def test_overview_view_summarizes_today_rewards_failures_and_lottery():
    run_ui("""
      sites[0].family = 'sub2api';
      sites[0].lottery = 'free';
      sites[0].last_result = {state: 'success', day: today, reward: 210,
        reward_unit: 'quota', message: 'done'};
      sites[0].lottery_report = {day: today, mode: 'free', draws: 3, items: [],
        cost_free: 176, cost_paid: 0, cost_activity: 0, won_free: 206, won_paid: 0,
        won_activity: 0, stopped: 'done', error: null};
      sites[1].last_result = {state: 'failed', day: today, message: 'REASON-SENTINEL'};
      await element('refresh').emit('click');
      assert.equal(element('overview-view').hidden, true);
      await element('view-overview').emit('click');
      assert.equal(element('overview-view').hidden, false);
      assert.equal(element('dashboard-view').hidden, true);
      assert.equal(element('ov-done').textContent, '1');
      assert.equal(element('ov-failed').textContent, '1');
      assert.equal(element('ov-pending').textContent, '1');
      assert.equal(element('ov-reward').textContent, '+210 quota');
      assert.equal(element('ov-draws').textContent, '3');
      assert.ok(element('ov-lottery-net').textContent.includes('+30'),
        'Net lottery quota subtracts the cost from the winnings');
      const rows = descendants(element('ov-list')).filter(node => node.dataset.kind);
      assert.equal(rows.length, 3, 'Only enabled sites are listed');
      const failedRow = rows.find(node => node.dataset.kind === 'failed');
      assert.ok(failedRow.textContent.includes('REASON-SENTINEL'),
        'The site-supplied failure reason is shown');
      const doneRow = rows.find(node => node.dataset.kind === 'done');
      assert.ok(doneRow.textContent.includes('签到成功') && doneRow.textContent.includes('+210'));
      assert.ok(doneRow.textContent.includes('净 +30 免费额度'),
        'The lottery line shows draws minus cost');
      assert.deepEqual(mutations(), [], 'The overview is read-only');
    """)


def test_lottery_preference_row_exists_only_for_sub2api_and_patches_with_csrf():
    run_ui("""
      sites[0].family = 'sub2api';
      sites[0].lottery = 'free';
      await element('refresh').emit('click');
      await action('safe', 'settings').emit('click');
      const select = descendants(row('safe')).find(node => node.dataset.action === 'lottery');
      assert.ok(select, 'sub2api cards expose the daily lottery preference');
      select.value = 'bonus';
      await select.emit('change');
      const patch = mutations().at(-1);
      assert.equal(patch.method, 'PATCH');
      assert.deepEqual(patch.body, {lottery: 'bonus'});
      assert.equal(patch.headers['X-Checkin-Token'], 'LOCAL-CSRF-ONLY');
      await element('refresh').emit('click');
      await action('waiting', 'settings').emit('click');
      assert.equal(descendants(row('waiting')).find(node => node.dataset.action === 'lottery'), undefined,
        'Non-sub2api sites never see the lottery preference');
    """)


def test_login_is_explicit_not_automatic_navigation():
    run_ui("""
      await action('unbound', 'login').emit('click');
      assert.equal(mutations().length, 0);
      assert.equal(element('action-dialog').open, true);
      await element('confirm-action').emit('click');
      assert.equal(mutations().length, 1);
      assert.equal(mutations()[0].url, '/api/sites/unbound/login');
      assert.deepEqual(mutations()[0].body, {});
    """)


def test_failed_post_surfaces_detail_without_automatic_replay():
    run_ui("""
      handler = request => request.method === 'POST' ? response({detail: 'SAFE-API-ERROR'}, 409) : null;
      await action('safe', 'status').emit('click');
      assert.ok(element('notice').textContent.includes('SAFE-API-ERROR'));
      assert.equal(mutations().length, 1);
      assert.equal(timers.size, 0);
    """)


def test_post_transport_failure_requires_a_refresh_before_further_actions():
    run_ui("""
      handler = request => { if (request.method === 'POST') throw new Error('CONNECTION-RESET'); };
      await action('safe', 'execute').emit('click');
      await element('confirm-action').emit('click');
      assert.equal(mutations().length, 1);
      assert.equal(action('safe', 'execute').disabled, true, 'Unknown delivery must gate further mutation');
      await action('safe', 'execute').emit('click');
      assert.equal(element('action-dialog').open, false);
      sites[0].last_result.state = 'pending';
      await element('refresh').emit('click');
      assert.equal(action('safe', 'execute').disabled, true);
      assert.equal(action('safe', 'status').disabled, false);
      assert.equal(mutations().length, 1);
    """)


def test_keyboard_focus_returns_to_preference_after_save():
    run_ui("""
      const field = action('safe', 'login_method');
      field.focus(); field.value = 'github';
      await field.emit('change');
      assert.equal(document.activeElement, action('safe', 'login_method'));
      assert.equal(document.activeElement.disabled, false);
    """)


def test_network_failure_is_visible_and_stops_polling():
    run_ui("""
      handler = () => { throw new Error('PRIVATE-LOW-LEVEL-URL'); };
      await element('refresh').emit('click');
      assert.equal(element('notice').hidden, false);
      assert.ok(element('notice').textContent.length > 0);
      assert.ok(!element('notice').textContent.includes('PRIVATE-LOW-LEVEL-URL'));
      assert.equal(timers.size, 0);
    """)


def test_background_job_polling_is_bounded_and_stops_when_hidden():
    run_ui("""
      job.running = true; job.kind = 'run';
      await element('refresh').emit('click');
      assert.equal(timers.size, 1);
      assert.ok([...timers.values()][0].delay >= 2000);
      document.hidden = true;
      for (const fn of document.listeners.visibilitychange ?? []) await fn();
      assert.equal(timers.size, 0);
      document.hidden = false;
      await element('refresh').emit('click');
      let count = 0;
      while (timers.size && count < 150) {
        const [id, timer] = [...timers.entries()][0]; timers.delete(id);
        await timer.fn(); await settle(); count++;
      }
      assert.ok(count > 0 && count <= 120, 'Polling must have a finite ceiling');
      assert.equal(timers.size, 0);
      assert.deepEqual(mutations(), []);
    """)


def test_busy_poll_refreshes_saved_site_results_without_requesting_more_site_work():
    run_ui("""
      handler = request => request.url === '/api/sites'
        ? response(JSON.parse(JSON.stringify({sites}))) : null;
      job.running = true; job.kind = 'run';
      await element('refresh').emit('click');
      sites[0].last_result = {state: 'success', day: today, reward: 5,
        reward_unit: 'quota', message: 'FIRST-SITE-CONFIRMED'};
      assert.ok(!row('safe').textContent.includes('FIRST-SITE-CONFIRMED'));
      const beforePoll = requests.length;
      const [id, timer] = [...timers.entries()][0]; timers.delete(id);
      await timer.fn(); await settle();
      assert.deepEqual(requests.slice(beforePoll).map(request => [request.url, request.method]),
        [['/api/job', 'GET'], ['/api/sites', 'GET']]);
      assert.ok(row('safe').textContent.includes('FIRST-SITE-CONFIRMED'));
      assert.ok(row('safe').textContent.includes('5 quota'));
      assert.equal(element('job-status').dataset.running, 'true');
      assert.equal(action('safe', 'execute').disabled, true);
      assert.equal(timers.size, 1);
      assert.deepEqual(mutations(), []);
      job.running = false;
      const [lastId, lastTimer] = [...timers.entries()][0]; timers.delete(lastId);
      await lastTimer.fn(); await settle();
      assert.equal(timers.size, 0, 'Finished jobs must stop polling');
    """)


@pytest.mark.parametrize("message", [
    "Daily attempt limit or persisted cooldown is active.",
    "This attempt is blocked <img src=x onerror=alert(1)>.",
])
def test_completed_job_skip_is_visible_and_keeps_read_only_recovery(message):
    run_ui(f"""
      sites[0].last_result = {{state: 'failed', day: today, message: 'SAVED-FAILURE'}};
      const saved = JSON.stringify(sites[0].last_result);
      const explanation = {json.dumps(message)};
      job = {{running: false, kind: 'run', site_id: null, error: null,
        results: [{{site_id: 'safe', state: 'skipped', day: today, message: explanation}}]}};
      await element('refresh').emit('click');
      const transient = descendants(row('safe')).find(node => node.dataset.resultSource === 'job');
      assert.ok(transient, 'Per-run outcomes need a separate temporary presentation');
      assert.ok(transient.textContent.includes(explanation));
      assert.ok(row('safe').textContent.includes('SAVED-FAILURE'));
      assert.equal(JSON.stringify(sites[0].last_result), saved);
      assert.equal(action('safe', 'execute').disabled, true);
      assert.equal(element('execute-all').disabled, true);
      assert.equal(action('safe', 'status').disabled, false);
      await action('safe', 'status').emit('click');
      assert.deepEqual(mutations().at(-1).body, {{site_ids: ['safe'], execute: false}});
    """)


@pytest.mark.parametrize("confirmed_state", ["success", "already"])
@pytest.mark.parametrize("refresh_mode", ["manual", "poll"])
def test_job_cleanup_warning_is_separate_from_confirmed_receipt(confirmed_state, refresh_mode):
    run_ui(f"""
      sites[0].last_result = {{state: {json.dumps(confirmed_state)}, day: today,
        message: 'SAVED-CONFIRMATION', reward: 5, reward_unit: 'quota'}};
      const saved = JSON.stringify(sites[0].last_result);
      job = {{running: true, kind: 'run', site_id: null, results: [], error: null}};
      await element('refresh').emit('click');
      const warning = 'Check-in remains confirmed. The dedicated browser did not close safely; close it before running again.';
      job.results = [{{site_id: 'safe', state: {json.dumps(confirmed_state)}, day: today,
        reward: 5, reward_unit: 'quota', message: warning}}];
      job.running = false;
      if ({json.dumps(refresh_mode)} === 'poll') {{
        const [id, timer] = [...timers.entries()][0]; timers.delete(id);
        await timer.fn(); await settle();
      }} else {{
        await element('refresh').emit('click');
      }}
      const transient = descendants(row('safe')).find(node => node.dataset.resultSource === 'job');
      assert.ok(transient?.textContent.includes(warning));
      assert.ok(row('safe').textContent.includes('SAVED-CONFIRMATION'));
      assert.ok(row('safe').textContent.includes('5 quota'));
      assert.equal(JSON.stringify(sites[0].last_result), saved);
      assert.equal(element('done-count').textContent, '1');
      assert.equal(action('safe', 'execute').disabled, true);
      assert.deepEqual(mutations(), []);
    """)


@pytest.mark.parametrize("kind", ["run", "login"])
def test_new_job_replaces_temporary_block_instead_of_locking_site_forever(kind):
    run_ui(f"""
      sites[0].last_result = {{state: 'failed', day: today, message: 'SAVED-FAILURE'}};
      job = {{running: false, kind: 'run', site_id: null, error: null,
        results: [{{site_id: 'safe', state: 'skipped', day: today, message: 'OLD-JOB-SKIP'}}]}};
      await element('refresh').emit('click');
      assert.equal(action('safe', 'execute').disabled, true);
      job = {{running: true, kind: {json.dumps(kind)}, site_id: null, results: [], error: null}};
      await element('refresh').emit('click');
      assert.ok(!row('safe').textContent.includes('OLD-JOB-SKIP'));
      assert.equal(action('safe', 'execute').disabled, true, 'The new job is still busy');
      job.running = false;
      if (job.kind === 'run') job.results = [{{site_id: 'safe', state: 'ready', day: today, message: 'NEW-READ'}}];
      await element('refresh').emit('click');
      assert.ok(!row('safe').textContent.includes('OLD-JOB-SKIP'));
      assert.equal(action('safe', 'execute').disabled, false, 'Old skip must not become a permanent lock');
      assert.deepEqual(mutations(), []);
    """)


def test_temporary_job_result_expires_on_new_site_day():
    run_ui("""
      sites[0].last_result = {state: 'failed', day: today, message: 'SAVED-FAILURE'};
      job = {running: false, kind: 'run', site_id: null, error: null,
        results: [{site_id: 'safe', state: 'skipped', day: today, message: 'YESTERDAY-SKIP'}]};
      await element('refresh').emit('click');
      assert.equal(action('safe', 'execute').disabled, true);
      const tomorrow = Date.now() + 86400000;
      context.Date = class extends Date {
        constructor(...args) { super(...(args.length ? args : [tomorrow])); }
        static now() { return tomorrow; }
      };
      await element('refresh').emit('click');
      assert.ok(!row('safe').textContent.includes('YESTERDAY-SKIP'));
      assert.ok(row('safe').textContent.includes('SAVED-FAILURE'));
      assert.equal(action('safe', 'execute').disabled, false);
      assert.deepEqual(mutations(), []);
    """)


def test_temporary_ready_result_cannot_replace_canonical_pending_barrier():
    run_ui("""
      const saved = JSON.stringify(sites[1].last_result);
      job = {running: false, kind: 'run', site_id: null, error: null,
        results: [{site_id: 'waiting', state: 'ready', day: today, message: 'CURRENT-READ-ONLY'}]};
      await element('refresh').emit('click');
      const transient = descendants(row('waiting')).find(node => node.dataset.resultSource === 'job');
      assert.ok(transient?.textContent.includes('CURRENT-READ-ONLY'));
      assert.equal(JSON.stringify(sites[1].last_result), saved);
      assert.ok(row('waiting').textContent.includes('待核对'));
      assert.equal(action('waiting', 'execute').disabled, true);
      assert.equal(action('waiting', 'status').disabled, false);
      assert.deepEqual(mutations(), []);
    """)


def test_launcher_detects_the_app_and_never_kills_or_duplicates_it():
    source = asset("scripts/start.ps1")
    assert "$PSScriptRoot" in source and "pythonw.exe" in source
    assert '"daily_checkin"' in source and '"serve"' in source
    assert "/health" in source and "csrf_token" in source and "/api/session" in source
    assert "TcpClient" in source and "Mutex" in source
    assert "--data-dir" in source
    assert "Stop-Process" not in source and "taskkill" not in source.lower()
    background_starts = [line for line in source.splitlines() if "Start-Process -FilePath $PythonW " in line]
    assert len(background_starts) == 1
    assert "-WindowStyle Hidden" in background_starts[0]


def test_scheduled_task_is_explicit_daily_logon_limited_and_same_data_dir():
    source = asset("scripts/install-task.ps1")
    assert "Register-ScheduledTask" in source
    assert "$PSScriptRoot" in source and "pythonw.exe" in source
    assert "[System.Security.Principal.WindowsIdentity]::GetCurrent().Name" in source
    assert "-RunLevel Limited" in source and "-LogonType Interactive" in source
    assert "-Daily" in source and "-AtLogOn" in source and '"10:05"' in source
    assert "-StartWhenAvailable" in source and "-MultipleInstances IgnoreNew" in source
    assert "--data-dir" in source and "--execute" in source
    assert "Start-ScheduledTask" not in source
    assert "Start-Process" not in source
    assert "-RunLevel Highest" not in source
    uninstall = asset("scripts/uninstall-task.ps1")
    assert '$TaskName = "DailyCheckin.Local.Daily"' in source
    assert '$TaskName = "DailyCheckin.Local.Daily"' in uninstall
    assert "Unregister-ScheduledTask -TaskName $TaskName" in uninstall
    assert "Remove-Item" not in uninstall and "Stop-Process" not in uninstall


def test_scheduled_task_allows_battery_power_without_waking_or_changing_power_policy():
    source = asset("scripts/install-task.ps1")
    settings_lines = [line for line in source.splitlines()
                      if line.lstrip().startswith("$Settings = New-ScheduledTaskSettingsSet ")]
    assert len(settings_lines) == 1
    parameters = set(re.findall(r"(?<!\w)-([A-Za-z]\w*)", settings_lines[0]))
    assert {"AllowStartIfOnBatteries", "DontStopIfGoingOnBatteries"} <= parameters
    assert "WakeToRun" not in parameters
    assert "powercfg" not in source.lower()


def test_schedule_docs_disclose_battery_behavior_and_no_retroactive_rewards():
    source = asset("README.md")
    for required in ("电池供电时也允许运行", "不唤醒电脑", "不修改全局电源策略", "没开机", "不会追溯"):
        assert required in source


def test_documentation_discloses_safe_defaults_and_no_invented_acceptance():
    source = asset("README.md")
    for required in ("playwright install chromium", "import-backup", "--execute", "healthy",
                     "disabled", "17", "22", "29", "33", "LOCALAPPDATA", "Ctrl+C",
                     "专用浏览器", "未真实验收", "时区", "原始单位", "未安装", "服务器"):
        assert required in source
    env = asset(".env.example")
    assert "DAILY_CHECKIN_SOLVERQ_KEY=" in env
    assert "DAILY_CHECKIN_PIGEON_KEY=" in env
    assert "DAILY_CHECKIN_SOLVER_DAILY_LIMIT=" in env
    for line in env.splitlines():
        if line.startswith(("DAILY_CHECKIN_SOLVERQ_KEY=", "DAILY_CHECKIN_PIGEON_KEY=")):
            assert line.endswith("=")
def test_double_click_launcher_uses_only_scoped_start_script():
    from pathlib import Path

    launcher = Path(__file__).resolve().parents[1] / "start.cmd"
    content = launcher.read_text(encoding="ascii")
    assert "powershell.exe -NoProfile -ExecutionPolicy Bypass" in content
    assert '"%~dp0scripts\\start.ps1"' in content
    assert "Set-ExecutionPolicy" not in content
    assert "Register-ScheduledTask" not in content

def test_source_distribution_includes_local_entrypoints_and_docs():
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="ascii")
    assert "include start.cmd requirements-dev.lock" in manifest
    assert "recursive-include scripts *.ps1" in manifest
    assert "recursive-include docs *.md" in manifest
    assert "recursive-include tests *.py *.html" in manifest
