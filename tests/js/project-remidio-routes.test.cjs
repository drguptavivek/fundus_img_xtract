const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Node {
  constructor(dataset = {}, children = []) { this.dataset = dataset; this.children = children; this.hidden = false; this.textContent = ''; this.parent = null; children.forEach(child => { child.parent = this; }); }
  all() { return this.children.flatMap(child => [child, ...child.all()]); }
  matches(selector) {
    const match = /^(?:tr)?\[data-([a-z-]+)(?:="([^"]*)")?\]$/.exec(selector);
    const key = match[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    return key in this.dataset && (match[2] === undefined || this.dataset[key] === match[2]);
  }
  querySelectorAll(selector) { return this.all().filter(node => node.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { let node = this; while (node) { if (node.dataset && node.matches(selector)) return node; node = node.parent; } return null; }
}

const total = key => new Node({remidioProfileTotal: key});
const row = (active, routed, recent, last) => new Node({remidioRouteActive: String(active), remidioRouteRouted: String(routed), remidioRouteRecent: String(recent), remidioRouteLastExam: last});
const profile = (active, rows) => new Node({remidioRouteProfile: '', remidioProfileActive: String(active)}, [total('routes'), total('routed'), total('recent'), total('last'), ...rows]);

function setup(profiles) {
  const count = new Node({remidioRouteProfileCount: ''});
  const empty = new Node({remidioRouteEmpty: ''});
  const input = value => new Node({remidioRouteFilterInput: ''});
  const activeInput = input(); activeInput.value = 'active';
  const allInput = input(); allInput.value = 'all';
  const section = new Node({remidioRouteFilter: 'active'}, [activeInput, allInput, count, empty, ...profiles]);
  const root = new Node({}, [section]);
  const handlers = {};
  const context = {
    Intl,
    document: {readyState: 'complete', querySelectorAll: selector => root.querySelectorAll(selector), addEventListener: (event, handler) => { handlers[event] = handler; }},
  };
  vm.runInNewContext(fs.readFileSync('static/js/project-remidio-routes.js', 'utf8'), context);
  const choose = target => handlers.change({target});
  return {section, count, empty, choose, activeInput, allInput};
}
const totals = node => Object.fromEntries(['routes', 'routed', 'recent', 'last'].map(key => [key, node.querySelector(`[data-remidio-profile-total="${key}"]`).textContent]));

test('active filter hides inactive profiles and totals only active routes', () => {
  const live = profile(true, [row(true, 1200, 40, '2026-12-08'), row(true, 300, 5, '2026-12-10'), row(false, 900, 0, '2026-12-11')]);
  const retired = profile(false, [row(false, 117, 0, '2026-04-20')]);
  const ui = setup([live, retired]);

  assert.equal(live.hidden, false);
  assert.equal(retired.hidden, true);
  assert.deepEqual(totals(live), {routes: '2', routed: '1,500', recent: '45', last: '2026-12-10'});
  assert.equal(ui.count.textContent, '1 active profile');
  assert.equal(ui.empty.hidden, true);

  ui.choose(ui.allInput);
  assert.equal(ui.section.dataset.remidioRouteFilter, 'all');
  assert.equal(retired.hidden, false);
  assert.deepEqual(totals(live), {routes: '3', routed: '2,400', recent: '45', last: '2026-12-11'});
  assert.deepEqual(totals(retired), {routes: '1', routed: '117', recent: '0', last: '2026-04-20'});
  assert.equal(ui.count.textContent, '2 profiles');
});

test('active profile with only inactive routes is hidden and empty state shows', () => {
  const stale = profile(true, [row(false, 25, 0, '')]);
  const ui = setup([stale]);
  assert.equal(stale.hidden, true);
  assert.equal(ui.empty.hidden, false);
  ui.choose(ui.allInput);
  assert.equal(stale.hidden, false);
  assert.equal(totals(stale).last, '—');
  assert.equal(ui.empty.hidden, true);
});
