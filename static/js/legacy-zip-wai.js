(() => {
  'use strict';
  const root = document.getElementById('legacy-wai');
  if (!root) return;
  const el = id => document.getElementById(`legacy-${id}`);
  let page = 1, total = 0, rows = [], busy = false, timer;
  const initial = new URLSearchParams(window.location.search);
  if (initial.get('laterality') === 'ambiguous') el('laterality').value = 'ambiguous';
  const selectedWorkflows = () => el('workflow').value === 'both' ? ['dr_dme', 'glaucoma'] : [el('workflow').value];
  const message = (text, error = false) => { el('message').textContent = text; el('message').className = `alert alert-${error ? 'danger' : 'info'}`; };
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
    for (const row of rows) {
      const tr = document.createElement('tr');
      const cells = Array.from({length: 5}, () => tr.appendChild(document.createElement('td')));
      const check = document.createElement('input'); check.type = 'checkbox'; check.className = 'form-check-input legacy-choice'; check.value = row.id; check.setAttribute('aria-label', `Select ${row.uuid}`);
      check.disabled = !selectedWorkflows().every(w => row.workflows[w].eligible);
      cells[0].append(check);
      const link = document.createElement('a'); link.href = `/verify_remedio/edit/${row.id}`; link.textContent = row.uuid;
      link.href = row.verify_url || link.href;
      cells[1].append(link, document.createElement('br'), row.capture_date || 'Unknown date');
      cells[2].textContent = `${row.lab}: ${row.image_count} images (${row.eyes.right} OD / ${row.eyes.left} OS${row.ambiguous_image_count ? ' / ' + row.ambiguous_image_count + ' unclear' : ''})`;
      const review = document.createElement('a'); review.href = row.verify_url; review.target = '_blank'; review.rel = 'noopener'; review.className = 'btn btn-sm btn-outline-primary mt-2'; review.textContent = row.ambiguous_image_count ? `Set OD/OS (${row.ambiguous_image_count})` : 'Open verification'; cells[1].append(document.createElement('br'), review);
      const age = document.createElement('input'); age.type = 'number'; age.min = 0; age.max = 120; age.value = row.age ?? ''; age.className = 'form-control form-control-sm mb-1'; age.placeholder = 'Age at encounter'; age.setAttribute('aria-label', `Age at encounter ${row.uuid}`);
      const sex = document.createElement('select'); sex.className = 'form-select form-select-sm mb-1'; sex.setAttribute('aria-label', `Sex for ${row.uuid}`);
      for (const value of ['', 'male', 'female', 'other']) { const option = document.createElement('option'); option.value = value; option.textContent = value || 'Select sex'; sex.append(option); } sex.value = row.sex || '';
      const save = document.createElement('button'); save.type = 'button'; save.className = 'btn btn-sm btn-outline-secondary'; save.textContent = 'Save metadata';
      save.addEventListener('click', async () => { save.disabled = true; try { if (!age.value || !sex.value) throw new Error('Enter the known age and sex.'); await api(root.dataset.metadataUrl.replace('/0/', `/${row.id}/`), {method: 'PATCH', body: JSON.stringify({age: Number(age.value), sex: sex.value})}); await load(); message('Patient metadata saved.'); } catch (error) {message(error.message, true);} finally {save.disabled = false;} });
      cells[3].append(age, sex, save);
      for (const workflow of ['dr_dme', 'glaucoma']) { const detail = row.workflows[workflow]; const p = document.createElement('p'); p.className = 'small mb-1'; p.textContent = `${workflow === 'dr_dme' ? 'DR/DME' : 'Glaucoma'}: ${detail.status}${detail.issues.length ? ' — ' + detail.issues.join('; ') : ' — eligible'}${detail.error ? ' — ' + detail.error : ''}`; cells[4].append(p); if (detail.results?.length) { const summary = document.createElement('p'); summary.className = 'small'; summary.textContent = detail.results.map(image => `${image.eye}: ${Object.entries(image.grades).map(([target, grade]) => `${target.toUpperCase()} ${grade}`).join(', ')}`).join('; '); cells[4].append(summary); } }
      el('rows').append(tr);
    }
    el('page').textContent = `Page ${page}`;
    el('total').textContent = `${total} verified ZIP encounters; select up to 25 per batch.`;
    el('prev').disabled = page === 1; el('next').disabled = page * 25 >= total;
  }
  async function load() {
    const query = new URLSearchParams({page, workflow: selectedWorkflows()[0], status: el('status').value, laterality: el('laterality').value});
    if (el('lab').value) query.set('lab_id', el('lab').value);
    if (el('start').value) query.set('start', el('start').value);
    if (el('end').value) query.set('end', el('end').value);
    try { const data = await api(`${root.dataset.candidatesUrl}?${query}`); rows = data.rows; total = data.total; const labValue = el('lab').value; el('lab').replaceChildren(new Option('All permitted labs', '')); for (const lab of data.labs) el('lab').append(new Option(lab.name, lab.id)); el('lab').value = labValue; render(); }
    catch (error) { message(error.message, true); }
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
  el('laterality').addEventListener('change', () => { const url = new URL(window.location.href); url.searchParams.set('laterality', el('laterality').value); window.history.replaceState({}, '', url); page = 1; load(); });
  el('prev').addEventListener('click', () => { if (page > 1) {page--; load();} });
  el('next').addEventListener('click', () => {page++; load();});
  el('all').addEventListener('change', () => root.querySelectorAll('.legacy-choice:not(:disabled)').forEach(check => {check.checked = el('all').checked;}));
  el('run').addEventListener('click', async () => {
    if (busy) return;
    const ids = Array.from(root.querySelectorAll('.legacy-choice:checked')).map(check => Number(check.value));
    if (!ids.length) return message('Select at least one eligible encounter.', true);
    busy = true; el('run').disabled = true;
    try { const data = await api(root.dataset.jobsUrl, {method: 'POST', body: JSON.stringify({encounter_ids: ids, workflows: selectedWorkflows()})}); sessionStorage.setItem('legacy-wai-job', data.status_url); message('Manual inference queued. You can leave this page.'); poll(data.status_url); }
    catch (error) {message(error.message, true);}
    finally {busy = false; el('run').disabled = false;}
  });
  load();
  const active = sessionStorage.getItem('legacy-wai-job'); if (active && active.startsWith('/api/remote-inference/legacy-zips/jobs/')) poll(active);
})();
