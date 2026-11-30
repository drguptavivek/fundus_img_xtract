const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/js/encounter-set-browser.js', 'utf8');
class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.dataset = {}; this.isConnected = true; this.className = ''; this.open = false; }
  appendChild(child) { this.children.push(child); }
  replaceChildren() { this.children = []; }
}
function functionSource(start, end) {
  return source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
}
(async () => {
  let disabled = null;
  let scheduled = 0;
  let responseJob = null;
  const status = new Element('div');
  status.dataset.latestUrl = '/latest';
  const context = vm.createContext({
    document: {createElement: tag => new Element(tag), querySelector: () => status},
    window: {clearTimeout() {}, setTimeout() { scheduled++; return 1; }},
    verificationButtons(value) { disabled = value; },
    verificationJson: async () => responseJob,
    verificationPoller: null,
    verificationSubmitting: false,
    pollVerification() {},
  });
  vm.runInContext(functionSource('  function showVerificationJob(', '  async function pollVerification('), context);
  vm.runInContext(functionSource('  async function restoreVerificationJob(', "  document.addEventListener('click', async function (event) {\n    const button = event.target.closest('[data-date-verify-all]');"), context);
  const days = Array.from({length: 19}, (_, i) => ({date: '2026-11-' + (i + 1), verified: 12, skipped: 0, failed: 0, queued: 0, processing: 0}));
  const job = {status: 'done', verified: 229, skipped: 0, failed: 0, queued: 0, processing: 0, total: 229, dates: days, errors: []};
  const active = context.showVerificationJob(job, status);
  assert.equal(active, false);
  assert.equal(disabled, false);
  const details = status.children.find(child => child.tagName === 'details');
  assert.ok(details);
  assert.equal(details.open, false);
  assert.equal(details.children.length, 20);
  assert.equal(status.children.filter(child => child.tagName === 'div').length, 1, 'only the summary is expanded');
  responseJob = job;
  await context.restoreVerificationJob();
  assert.equal(status.children.length, 0);
  assert.match(status.className, /d-none/);
  assert.equal(scheduled, 0);
  responseJob = {...job, status: 'partial_error', failed: 1, verified: 228, errors: [{date: '2026-11-30', encounter_uuid: 'needs-attention', message: 'Missing laterality'}]};
  await context.restoreVerificationJob();
  assert.doesNotMatch(status.className, /d-none/);
  assert.equal(scheduled, 0);
  assert.match(status.className, /text-warning/);
  assert.equal(status.children.filter(child => child.tagName === 'details').length, 2);
  responseJob = {...job, sampling_requested: 0, sampling_selected: 0, sampling_shortfall: 0, sampling_unknown: 1};
  await context.restoreVerificationJob();
  assert.match(status.children[1].textContent, /unresolved quotas/);
  responseJob = {...job, status: 'processing' , queued: 10, verified: 219, status_url: '/job'};
  await context.restoreVerificationJob();
  assert.equal(disabled, true);
  assert.doesNotMatch(status.className, /d-none/);
  assert.equal(scheduled, 1);
  assert.match(status.children[0].textContent, /processing continues in the background/);
  console.log('Verification progress DOM checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
