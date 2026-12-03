const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tag = tag; this.children = []; this.value = ''; this.dataset = {};
    this.handlers = {}; this.classList = {remove() {}};
  }
  append(...items) { this.children.push(...items); }
  appendChild(item) { this.append(item); return item; }
  replaceChildren(...items) { this.children = items; }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  querySelectorAll() { return []; }
}
const flush = () => new Promise(resolve => setImmediate(resolve));
function setup(fetch) {
  const ids = new Map();
  const get = id => {if (!ids.has(id)) ids.set(id, new Element()); return ids.get(id);};
  get('legacy-wai').dataset = {candidatesUrl: '/zip', directUrl: '/direct', jobsUrl: '/jobs'};
  get('legacy-source').value = 'zip'; get('legacy-workflow').value = 'both';
  const events = []; get.windowEvents = events;
  const context = {
    document: {getElementById: get, createElement: tag => new Element(tag), querySelector: () => ({content: 'token'})},
    window: {location: {search: '', href: 'https://example.test/'}, history: {replaceState() {}}, addEventListener(event) {events.push(event);}},
    fetch, URL, URLSearchParams, setTimeout, clearTimeout,
    Option: class extends Element {constructor(text, value) {super('option'); this.textContent = text; this.value = value;}},
    sessionStorage: {getItem() {return null;}, setItem() {}, removeItem() {}},
  };
  vm.runInNewContext(fs.readFileSync('static/js/legacy-zip-wai.js', 'utf8'), context);
  return get;
}
const response = rows => ({ok: true, headers: {get: () => 'application/json'}, json: async () => ({success: true, rows, total: rows.length, labs: [], diseases: []})});
const candidate = {id: 1, uuid: 'zip', patient_id: 'MRN', review_url: '/verify?image_id=2',
  lab: 'Lab', image_count: 2, eyes: {right: 1, left: 0}, ambiguous_image_count: 1,
  image_diseases: [], age: null, sex: null,
  workflows: {dr_dme: {status: 'pending', eligible: true, issues: []}, glaucoma: {status: 'pending', eligible: true, issues: []}}};

test('empty results are explicit and cannot trigger inference', async () => {
  let requested;
  const get = setup(async url => {requested = url; return response([]);});
  assert.equal(get('legacy-run').disabled, true);
  await flush();
  assert.match(requested, /workflow=both/);
  assert.match(get('legacy-rows').children[0].children[0].textContent, /No pending ZIP/);
  assert.equal(get('legacy-run').disabled, true);
});

test('API failure has an error state and keeps submission disabled', async () => {
  const get = setup(async () => {throw new Error('Network unavailable');});
  await flush();
  assert.match(get('legacy-total').textContent, /could not be loaded/);
  assert.equal(get('legacy-message').textContent, 'Network unavailable');
  assert.equal(get('legacy-run').disabled, true);
});

test('results expose missing-eye count and new-tab verification without patient editors', async () => {
  const get = setup(async () => response([candidate]));
  await flush();
  const cells = get('legacy-rows').children[0].children;
  assert.equal(cells.length, 10);
  assert.equal(cells[3].children[0].textContent, '2 / 1');
  assert.equal(cells[2].textContent, 'Lab');
  assert.equal(cells[6].children[0].textContent, 'Absent');
  assert.equal(cells[9].textContent, 'Total images: 2 / Missing OD/OS: 1');
  assert.match(cells[1].children[0].textContent, /MRN/);
  assert.equal(cells[9].children[1].textContent, 'Submit');
  assert(!get.windowEvents.includes('focus'));
  assert.equal(cells[1].children[0].target, '_blank');
  assert.equal(cells[1].children[0].href, candidate.review_url);
  assert.equal(get('legacy-run').disabled, false);
  assert(!cells.flatMap(cell => cell.children).some(node => node?.type === 'number' || node?.tag === 'select'));
});

test('an older response cannot overwrite newer filter results', async () => {
  const pending = [];
  const get = setup(() => new Promise(resolve => pending.push(resolve)));
  get('legacy-load').handlers.click();
  pending[1](response([])); await flush();
  pending[0](response([candidate])); await flush();
  assert.match(get('legacy-rows').children[0].children[0].textContent, /No pending ZIP/);
});

test('row Submit queues only ready unfinished workflows for that encounter', async () => {
  const calls = [];
  const row = {...candidate, workflows: {...candidate.workflows,
    dr_dme: {status: 'success', eligible: true, issues: []}}};
  const get = setup(async (url, options) => {
    if (options.method === 'POST') {
      calls.push(JSON.parse(options.body));
      return {ok: true, headers: {get: () => 'application/json'}, json: async () => ({success: true, status_url: '/job'})};
    }
    if (url === '/job') return {ok: true, headers: {get: () => 'application/json'}, json: async () => ({success: true, job: {token: 'job', status: 'done', items: []}})};
    return response([row]);
  });
  await flush();
  const button = get('legacy-rows').children[0].children[9].children[1];
  await button.handlers.click(); await flush();
  assert.deepEqual(calls, [{encounter_ids: [1], workflows: ['glaucoma']}]);
});

test('ZIP pagination uses100 records per page reported by the server', async () => {
  const get = setup(async () => ({ok: true, headers: {get: () => 'application/json'},
    json: async () => ({success: true, rows: [candidate], total: 100, page_size: 100, labs: [], diseases: []})}));
  await flush();
  assert.equal(get('legacy-next').disabled, true);
  assert.match(get('legacy-total').textContent, /up to 100 per batch/);
});

test('Select all checks only eligible encounters on the100-row page', async () => {
  const rows = Array.from({length: 100}, (_, index) => ({...candidate, id: index + 1,
    workflows: index === 0 ? {dr_dme: {...candidate.workflows.dr_dme, eligible: false},
      glaucoma: {...candidate.workflows.glaucoma, eligible: false}} : candidate.workflows}));
  const get = setup(async () => response(rows)); await flush();
  const choices = get('legacy-rows').children.map(tr => tr.children[0].children[0]);
  get('legacy-wai').querySelectorAll = () => choices.filter(choice => !choice.disabled);
  get('legacy-all').checked = true; get('legacy-all').handlers.change();
  assert.equal(choices.filter(choice => choice.checked).length, 99);
  assert.equal(Boolean(choices[0].checked), false);
});
