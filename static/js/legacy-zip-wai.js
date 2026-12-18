(() => {
  'use strict';
  const root = document.getElementById('legacy-wai');
  if (!root) return;
  const el = id => document.getElementById(`legacy-${id}`);
  let page = 1, pageSize = 100, total = 0, rows = [], busy = false, timer, loadVersion = 0;
  const initial = new URLSearchParams(window.location.search);
  if (['all', 'ambiguous', 'both_eyes'].includes(initial.get('laterality'))) el('laterality').value = initial.get('laterality');
  const selectedWorkflows = () => el('workflow').value === 'both' ? ['dr_dme', 'glaucoma'] : [el('workflow').value];
  const message = (text, error = false) => { el('message').textContent = text; el('message').className = `alert alert-${error ? 'danger' : 'info'}`; };
  function presence(cell, present) {
    const badge = document.createElement('span'); badge.textContent = present ? 'Present' : 'Absent';
    badge.className = `badge text-bg-${present ? 'success' : 'secondary'}`; cell.append(badge);
  }
  const api = async (url, options = {}) => {
    const response = await fetch(url, {credentials: 'same-origin', ...options, headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content, ...options.headers}});
    if (!response.headers.get('Content-Type')?.includes('application/json')) throw new Error('Session or security check failed. Reload the page and sign in again.');
    const data = await response.json();
    if (!response.ok || !data.success) throw new Error(data.error || `Request failed (${response.status})`);
    return data;
  };
  function render() {
    el('rows').replaceChildren();
    el('all').checked = false;
    let eligibleCount = 0;
    for (const row of rows) {
      const tr = document.createElement('tr');
      const cells = Array.from({length: 10}, () => tr.appendChild(document.createElement('td')));
      const check = document.createElement('input'); check.type = 'checkbox'; check.className = 'form-check-input legacy-choice'; check.value = row.id; check.setAttribute('aria-label', `Select ${row.uuid}`);
      const needed = selectedWorkflows().filter(w => !['success', ...(w === 'dr_dme' ? ['partial'] : [])].includes(row.workflows[w].status));
      check.disabled = !needed.length || !needed.every(w => row.workflows[w].eligible);
      if (!check.disabled) eligibleCount++;
      cells[0].append(check);
      const link = document.createElement('a'); link.href = `/verify_remedio/edit/${row.id}`; link.textContent = `MRN: ${row.patient_id || 'Unknown'}`;
      link.href = row.review_url || row.verify_url || link.href;
      link.target = '_blank'; link.rel = 'noopener';
      cells[1].append(link, document.createElement('br'), row.capture_date || 'Unknown date');
      cells[2].textContent = row.lab;
      const review = document.createElement('a'); review.href = row.review_url || row.verify_url; review.target = '_blank'; review.rel = 'noopener'; review.className = 'btn btn-sm btn-outline-primary mt-2'; review.textContent = row.ambiguous_image_count ? `Set OD/OS (${row.ambiguous_image_count})` : 'Open verification'; cells[1].append(document.createElement('br'), review);
      const missing = document.createElement('span'); missing.className = `badge text-bg-${row.ambiguous_image_count ? 'warning' : 'success'}`; missing.textContent = `${row.image_count} / ${row.ambiguous_image_count}`; cells[3].append(missing);
      cells[4].textContent = `Age: ${row.age ?? 'Unknown (request uses 120)'}; sex: ${row.sex || 'Unknown (omitted from request)'}.`;
      presence(cells[5], row.has_dr_report); presence(cells[6], row.has_wai_dr_result);
      presence(cells[7], row.has_glaucoma_report); presence(cells[8], row.has_wai_glaucoma_result);
      cells[9].textContent = `Total images: ${row.image_count} / Missing OD/OS: ${row.ambiguous_image_count}`;
      if (row.excluded_image_count) cells[9].append(` / Excluded: ${row.excluded_image_count}`);
      const ready = needed.filter(w => row.workflows[w].eligible && !['queued', 'presigning', 'uploading', 'submitting', 'processing', 'running'].includes(row.workflows[w].status));
      if (ready.length) {
        const submit = document.createElement('button'); submit.type = 'button';
        submit.className = 'btn btn-sm btn-primary mt-2'; submit.textContent = 'Submit';
        submit.title = `Submit ${ready.map(w => w === 'dr_dme' ? 'DR/DME' : 'glaucoma').join(' and ')}`;
        submit.addEventListener('click', () => queueSelection([row.id], ready, submit));
        cells[9].append(document.createElement('br'), submit);
      }
      el('rows').append(tr);
    }
    el('page').textContent = `Page ${page}`;
    el('total').textContent = `${total} ZIP encounters awaiting inference; select up to 100 per batch.`;
    el('run').disabled = !eligibleCount;
    el('all').disabled = !eligibleCount;
    if (!rows.length) tableMessage('No pending ZIP encounters match these filters.');
    el('prev').disabled = page === 1; el('next').disabled = page * pageSize >= total;
  }
  function tableMessage(text) {
    const tr = document.createElement('tr'), td = document.createElement('td');
    td.colSpan = 10; td.className = 'text-muted py-4'; td.textContent = text;
    tr.append(td); el('rows').replaceChildren(tr);
  }
  async function load() {
    const version = ++loadVersion;
    el('run').disabled = true; el('all').disabled = true;
    el('prev').disabled = true; el('next').disabled = true;
    el('total').textContent = 'Loading pending records…';
    tableMessage('Loading pending records…');
    el('message').className = 'alert d-none';
    try {
      const query = new URLSearchParams({page, workflow: el('workflow').value, status: 'outstanding', laterality: el('laterality').value, age_status: el('age').value});
      for (const [control, param] of [['dr-report', 'dr_report'], ['glaucoma-report', 'glaucoma_report'], ['wai-dr', 'wai_dr'], ['wai-glaucoma', 'wai_glaucoma']]) query.set(param, el(control).value);
      if (el('lab').value) query.set('lab_id', el('lab').value);
      if (el('start').value) query.set('start', el('start').value);
      if (el('end').value) query.set('end', el('end').value);
      const direct = el('source').value === 'direct';
      const data = await api(`${direct ? root.dataset.directUrl : root.dataset.candidatesUrl}?${query}`);
      if (version !== loadVersion) return;
      rows = data.rows; total = data.total; pageSize = data.page_size || (direct ? 25 : 100);
      const labValue = el('lab').value;
      el('lab').replaceChildren(new Option('All permitted labs', ''));
      for (const lab of data.labs) el('lab').append(new Option(lab.name, lab.id));
      el('lab').value = labValue;
      el('workflow').disabled = direct;
      if (direct) renderDirect(); else render();
    } catch (error) {
      if (version !== loadVersion) return;
      rows = []; total = 0;
      el('total').textContent = 'Pending records could not be loaded.';
      tableMessage('Unable to load records. Use Load encounters to retry.');
      message(error.message, true);
    }
  }
  function renderDirect() {
    el('rows').replaceChildren(); el('all').checked = false;
    for (const row of rows) {
      const tr = document.createElement('tr');
      const cells = Array.from({length: 10}, () => tr.appendChild(document.createElement('td')));
      const link = document.createElement('a'); link.href = row.verify_url; link.target = '_blank'; link.rel = 'noopener'; link.textContent = 'Open verification';
      cells[1].append(link);
      cells[2].textContent = row.lab;
      cells[3].textContent = '1 / Not recorded';
      cells[4].textContent = 'No encounter demographics';
      for (const index of [5, 6, 7, 8]) presence(cells[index], false);
      cells[9].textContent = 'Total images: 1 / Missing OD/OS: Not recorded';
      el('rows').append(tr);
    }
    el('total').textContent = `${total} direct uploads awaiting glaucoma inference.`;
    el('run').disabled = true; el('all').disabled = true;
    if (!rows.length) tableMessage('No pending direct uploads match these filters.');
    el('page').textContent = `Page ${page}`;
    el('prev').disabled = page === 1; el('next').disabled = page * pageSize >= total;
  }
  async function poll(url) {
    clearTimeout(timer);
    try {
      const {job} = await api(url);
      el('progress').classList.remove('d-none'); el('job-state').textContent = `${job.token}: ${job.status}${job.error ? ' — ' + job.error : ''}`;
      el('job-items').replaceChildren();
      for (const item of job.items) { const li = document.createElement('li'); const detail = item.detail; li.textContent = `${item.uuid} · ${item.workflow}: ${item.state}${detail.message ? ' — ' + detail.message : ''}${detail.report_id ? ' · Report ' + detail.report_id : ''}`; if (detail.images) { for (const image of detail.images) { const line = document.createElement('div'); line.className = 'small'; line.textContent = `Image ${image.image_id}: ${image.status} — ${image.message}${image.grade ? ": " + image.grade : ""}`; li.append(line); } } el('job-items').append(li); }
      if (['queued', 'processing'].includes(job.status)) timer = setTimeout(() => poll(url), 2500);
      else { sessionStorage.removeItem('legacy-wai-job'); await load(); }
    } catch (error) { message(error.message, true); }
  }
  el('load').addEventListener('click', () => { page = 1; load(); });
  el('workflow').addEventListener('change', () => {page = 1; load();});
  for (const id of ['dr-report', 'glaucoma-report', 'wai-dr', 'wai-glaucoma', 'source', 'age']) el(id).addEventListener('change', () => {if (el('source').value === 'direct') el('workflow').value = 'glaucoma'; page = 1; load();});
  el('laterality').addEventListener('change', () => { const url = new URL(window.location.href); url.searchParams.set('laterality', el('laterality').value); window.history.replaceState({}, '', url); page = 1; load(); });
  el('prev').addEventListener('click', () => { if (page > 1) {page--; load();} });
  el('next').addEventListener('click', () => {page++; load();});
  el('all').addEventListener('change', () => root.querySelectorAll('.legacy-choice:not(:disabled)').forEach(check => {check.checked = el('all').checked;}));
  async function queueSelection(ids, workflows, button = null) {
    if (busy) return;
    if (!ids.length) return message('Select at least one eligible encounter.', true);
    busy = true; el('run').disabled = true;
    if (button) button.disabled = true;
    try { const data = await api(root.dataset.jobsUrl, {method: 'POST', body: JSON.stringify({encounter_ids: ids, workflows})}); sessionStorage.setItem('legacy-wai-job', data.status_url); message('Manual inference queued. You can leave this page.'); poll(data.status_url); }
    catch (error) {message(error.message, true);}
    finally {busy = false; if (button) button.disabled = false; el('run').disabled = el('source').value === 'direct' || !rows.length;}
  }
  el('run').addEventListener('click', async () => {
    const ids = Array.from(root.querySelectorAll('.legacy-choice:checked')).map(check => Number(check.value));
    await queueSelection(ids, selectedWorkflows());
  });
  load();
  const active = sessionStorage.getItem('legacy-wai-job'); if (active && active.startsWith('/api/remote-inference/legacy-zips/jobs/')) poll(active);
})();
