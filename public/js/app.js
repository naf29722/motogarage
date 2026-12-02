/* MotoGarage – frontend (semua data lewat API /api/*, tanpa LocalStorage) */
(() => {
  'use strict';

  /* ======================= Utilities ======================= */
  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (v) =>
    String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const state = {
    settings: { currency: 'IDR', owner_name: '', service_interval_km: '2000', service_interval_days: '90' },
    motos: [],
  };

  async function api(method, url, body) {
    const res = await fetch(url, {
      method,
      headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
      body: body !== undefined ? JSON.stringify(body) : undefined,
      credentials: 'same-origin',
    });
    if (res.status === 401) {
      location.href = '/login';
      throw new Error('Sesi berakhir, silakan login lagi.');
    }
    let data = null;
    try { data = await res.json(); } catch (_) { /* body kosong */ }
    if (!res.ok) throw new Error((data && data.error) || `Terjadi kesalahan (${res.status})`);
    return data;
  }

  const money = (n) => {
    const cur = state.settings.currency || 'IDR';
    return new Intl.NumberFormat('id-ID', {
      style: 'currency', currency: cur, maximumFractionDigits: cur === 'IDR' ? 0 : 2,
    }).format(Number(n) || 0);
  };
  const num = (n) => new Intl.NumberFormat('id-ID').format(Number(n) || 0);
  const compact = (n) => new Intl.NumberFormat('id-ID', { notation: 'compact' }).format(Number(n) || 0);
  const fdate = (d) =>
    d ? new Date(d + 'T00:00:00').toLocaleDateString('id-ID', { day: '2-digit', month: 'short', year: 'numeric' }) : '—';
  const toISO = (d) =>
    `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const today = () => toISO(new Date());

  // Format angka ribuan dengan titik (contoh: 1500000 -> "1.500.000")
  const formatDots = (val) => {
    if (val === null || val === undefined || val === '') return '';
    const digits = String(val).replace(/\D/g, '');
    return digits ? digits.replace(/\B(?=(\d{3})+(?!\d))/g, '.') : '';
  };
  const stripDots = (val) => String(val ?? '').replace(/\./g, '');

  function toast(message, type = 'success') {
    const box = $('#toasts');
    if (!box) return;
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.setAttribute('role', 'status');
    el.textContent = message;
    box.appendChild(el);
    requestAnimationFrame(() => el.classList.add('show'));
    setTimeout(() => {
      el.classList.remove('show');
      setTimeout(() => el.remove(), 300);
    }, 3200);
  }
  const fail = (err) => { console.error(err); toast(err.message || 'Terjadi kesalahan', 'error'); };

  /* ======================= Modal ======================= */
  function openModal(title, bodyHtml, onClose) {
    const root = $('#modal-root');
    root.innerHTML = `
      <div class="modal-backdrop">
        <div class="modal" role="dialog" aria-modal="true" aria-label="${esc(title)}">
          <div class="modal-head"><h3>${esc(title)}</h3><button class="icon-btn" data-close aria-label="Tutup">×</button></div>
          <div class="modal-body">${bodyHtml}</div>
        </div>
      </div>`;
    const backdrop = $('.modal-backdrop', root);
    const onKey = (e) => { if (e.key === 'Escape') close(); };
    function close() {
      document.removeEventListener('keydown', onKey);
      root.innerHTML = '';
      if (onClose) onClose();
    }
    document.addEventListener('keydown', onKey);
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop || e.target.closest('[data-close]')) close();
    });
    return { el: $('.modal', root), close };
  }

  function confirmDialog(message, okLabel = 'Hapus') {
    return new Promise((resolve) => {
      const m = openModal(
        'Konfirmasi',
        `<p class="muted-text">${esc(message)}</p>
         <div class="form-actions">
           <button class="btn ghost" data-close>Batal</button>
           <button class="btn danger" id="confirm-ok">${esc(okLabel)}</button>
         </div>`,
        () => resolve(false)
      );
      $('#confirm-ok', m.el).addEventListener('click', () => { resolve(true); m.close(); });
    });
  }

  /* ======================= Resource config ======================= */
  const CATEGORIES = ['Mesin', 'Knalpot', 'Suspensi', 'Pengereman', 'Kelistrikan', 'Body & Cat', 'Velg & Ban', 'Aksesoris', 'Lainnya'];
  const SERVICE_TYPES = ['Ganti Oli', 'Servis Berkala', 'Rem', 'Rantai & Gir', 'Ban', 'Aki', 'Kampas Kopling', 'Tune Up', 'Lainnya'];

  const rowActions = (id) =>
    `<button class="btn ghost sm" data-action="edit" data-id="${id}">Edit</button>
     <button class="btn ghost sm danger-text" data-action="delete" data-id="${id}">Hapus</button>`;

  const RESOURCES = {
    garage: {
      url: '/api/motorcycles',
      label: 'Motor',
      fields: [
        { name: 'brand', label: 'Merek', type: 'text', required: true },
        { name: 'model', label: 'Model', type: 'text', required: true },
        { name: 'year', label: 'Tahun', type: 'number', min: 1900, noFormat: true },
        { name: 'plate', label: 'Plat Nomor', type: 'text' },
        { name: 'color', label: 'Warna', type: 'text' },
        { name: 'engine_cc', label: 'Kapasitas Mesin (cc)', type: 'number', min: 0 },
        { name: 'odometer', label: 'Odometer (km)', type: 'number', min: 0 },
        { name: 'purchase_price', label: 'Harga Beli', type: 'number', min: 0 },
        { name: 'purchase_date', label: 'Tanggal Beli', type: 'date' },
        { name: 'notes', label: 'Catatan', type: 'textarea', wide: true },
      ],
    },
    modifications: {
      url: '/api/modifications',
      label: 'Modifikasi',
      needsMoto: true,
      colspan: 6,
      empty: 'Belum ada catatan modifikasi.',
      fields: [
        { name: 'motorcycle_id', label: 'Motor', type: 'moto', required: true, wide: true },
        { name: 'name', label: 'Nama Modifikasi', type: 'text', required: true },
        { name: 'category', label: 'Kategori', type: 'select', options: CATEGORIES },
        { name: 'cost', label: 'Biaya', type: 'number', min: 0 },
        { name: 'date', label: 'Tanggal', type: 'date', today: true },
        { name: 'shop', label: 'Toko / Bengkel', type: 'text', wide: true },
        { name: 'notes', label: 'Catatan', type: 'textarea', wide: true },
      ],
      row: (i, motoName) => `
        <tr>
          <td>${fdate(i.date)}</td>
          <td>${esc(motoName(i.motorcycle_id))}</td>
          <td><strong>${esc(i.name)}</strong>${i.category ? `<span class="badge">${esc(i.category)}</span>` : ''}
              ${i.notes ? `<div class="sub-line">${esc(i.notes)}</div>` : ''}</td>
          <td>${esc(i.shop || '—')}</td>
          <td class="num">${money(i.cost)}</td>
          <td class="actions">${rowActions(i.id)}</td>
        </tr>`,
    },
    maintenance: {
      url: '/api/maintenance',
      label: 'Servis',
      needsMoto: true,
      colspan: 8,
      empty: 'Belum ada riwayat servis.',
      fields: [
        { name: 'motorcycle_id', label: 'Motor', type: 'moto', required: true, wide: true },
        { name: 'service_type', label: 'Jenis Servis', type: 'select', options: SERVICE_TYPES, required: true },
        { name: 'cost', label: 'Biaya', type: 'number', min: 0 },
        { name: 'date', label: 'Tanggal Servis', type: 'date', today: true },
        { name: 'odometer', label: 'Odometer (km)', type: 'number', min: 0 },
        { name: 'workshop', label: 'Bengkel', type: 'text' },
        { name: 'next_service_odometer', label: 'Servis Berikutnya (km)', type: 'number', min: 0 },
        { name: 'notes', label: 'Catatan', type: 'textarea', wide: true },
      ],
      // Isi otomatis target km servis berikutnya dari odometer + interval km di Settings
      beforeSave: (data, isEdit) => {
        const intervalKm = parseInt(state.settings.service_interval_km, 10) || 0;
        const currentOdo = parseInt(data.odometer, 10);
        if (!isEdit && !data.next_service_odometer && !Number.isNaN(currentOdo) && intervalKm > 0) {
          data.next_service_odometer = String(currentOdo + intervalKm);
        }
      },
      row: (i, motoName) => `
        <tr>
          <td>${fdate(i.date)}</td>
          <td>${esc(motoName(i.motorcycle_id))}</td>
          <td><strong>${esc(i.service_type)}</strong>${i.notes ? `<div class="sub-line">${esc(i.notes)}</div>` : ''}</td>
          <td class="num">${i.odometer != null ? num(i.odometer) + ' km' : '—'}</td>
          <td>${esc(i.workshop || '—')}</td>
          <td>${i.next_service_odometer != null ? num(i.next_service_odometer) + ' km' : '—'}</td>
          <td class="num">${money(i.cost)}</td>
          <td class="actions">${rowActions(i.id)}</td>
        </tr>`,
    },
  };

  /* ======================= Data loaders ======================= */
  async function loadSettings() {
    try { state.settings = { ...state.settings, ...(await api('GET', '/api/settings')) }; }
    catch (err) { fail(err); }
  }
  async function loadMotos() {
    state.motos = await api('GET', '/api/motorcycles');
    return state.motos;
  }
  const motoLabel = (m) => `${m.brand} ${m.model}${m.plate ? ' · ' + m.plate : ''}`;
  const motoNameById = (id) => {
    const m = state.motos.find((x) => x.id === id);
    return m ? `${m.brand} ${m.model}` : '—';
  };

  /* ======================= Form builder ======================= */
  function fieldHtml(f, value) {
    const id = `f_${f.name}`;
    let v = value ?? (f.today ? today() : '');
    const isFormattedNum = f.type === 'number' && !f.noFormat;

    if (isFormattedNum && v !== '') {
      v = formatDots(Math.round(Number(v)));
    }

    const label = `<label for="${id}">${esc(f.label)}${f.required ? ' <i>*</i>' : ''}</label>`;
    const req = f.required ? 'required' : '';
    let input;

    if (f.type === 'textarea') {
      input = `<textarea id="${id}" name="${f.name}" rows="3">${esc(v)}</textarea>`;
    } else if (f.type === 'moto') {
      input = `<select id="${id}" name="${f.name}" ${req}>
        <option value="">Pilih motor…</option>
        ${state.motos.map((m) => `<option value="${m.id}" ${Number(v) === m.id ? 'selected' : ''}>${esc(motoLabel(m))}</option>`).join('')}
      </select>`;
    } else if (f.type === 'select') {
      const opts = [...f.options];
      if (v && !opts.includes(v)) opts.push(v);
      input = `<select id="${id}" name="${f.name}" ${req}>
        <option value="">Pilih…</option>
        ${opts.map((o) => `<option value="${esc(o)}" ${o === v ? 'selected' : ''}>${esc(o)}</option>`).join('')}
      </select>`;
    } else if (isFormattedNum) {
      input = `<input id="${id}" name="${f.name}" type="text" inputmode="numeric" data-num-format value="${esc(v)}" ${req}>`;
    } else {
      const extra = f.type === 'number' ? `min="${f.min ?? 0}" step="1" inputmode="numeric"` : '';
      input = `<input id="${id}" name="${f.name}" type="${f.type}" value="${esc(v)}" ${extra} ${req}>`;
    }
    return `<div class="field${f.wide ? ' wide' : ''}">${label}${input}</div>`;
  }

  async function openForm(key, item, onSaved) {
    const res = RESOURCES[key];
    if (res.needsMoto) {
      try { await loadMotos(); } catch (err) { return fail(err); }
      if (!state.motos.length) {
        toast('Tambahkan motor di My Garage terlebih dahulu.', 'warn');
        return;
      }
    }
    const isEdit = Boolean(item);
    const m = openModal(
      `${isEdit ? 'Edit' : 'Tambah'} ${res.label}`,
      `<form id="res-form" class="form-grid">
         ${res.fields.map((f) => fieldHtml(f, item ? item[f.name] : undefined)).join('')}
         <div class="form-actions wide">
           <button type="button" class="btn ghost" data-close>Batal</button>
           <button type="submit" class="btn primary">${isEdit ? 'Simpan Perubahan' : 'Tambah'}</button>
         </div>
       </form>`
    );
    const form = $('#res-form', m.el);

    // Pasang auto-format titik ribuan saat mengetik
    form.querySelectorAll('[data-num-format]').forEach((inp) => {
      inp.addEventListener('input', () => {
        inp.value = formatDots(inp.value);
      });
    });

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const data = Object.fromEntries(new FormData(form).entries());

      // Bersihkan titik ribuan menjadi angka murni sebelum dikirim ke backend
      form.querySelectorAll('[data-num-format]').forEach((inp) => {
        data[inp.name] = stripDots(data[inp.name]);
      });

      if (res.beforeSave) res.beforeSave(data, isEdit);
      const btn = $('button[type="submit"]', form);
      btn.disabled = true;
      try {
        await api(isEdit ? 'PUT' : 'POST', isEdit ? `${res.url}/${item.id}` : res.url, data);
      } catch (err) {
        toast(err.message, 'error');
        btn.disabled = false;
        return;
      }
      m.close();
      toast(`${res.label} berhasil ${isEdit ? 'diperbarui' : 'ditambahkan'}`);
      if (onSaved) await onSaved();
    });
    setTimeout(() => { const first = $('input, select, textarea', form); if (first) first.focus(); }, 40);
  }

  async function removeItem(key, item, message, reload) {
    const res = RESOURCES[key];
    if (!(await confirmDialog(message))) return;
    try {
      await api('DELETE', `${res.url}/${item.id}`);
      toast(`${res.label} berhasil dihapus`);
      await reload();
    } catch (err) { fail(err); }
  }

  /* ======================= Charts ======================= */
  const COLORS = { orange: '#ff6a00', slate: '#7f8da3' };
  const PALETTE = ['#ff6a00', '#ff8f40', '#ffb380', '#7f8da3', '#5b6779', '#3d4654', '#a9b4c4', '#ffd2b0', '#2a2f38'];

  function chartReady(canvas, hasData, emptyText) {
    const box = canvas.parentElement;
    if (!window.Chart) { box.innerHTML = '<p class="empty">Grafik tidak dapat dimuat.</p>'; return false; }
    if (!hasData) { box.innerHTML = `<p class="empty">${esc(emptyText)}</p>`; return false; }
    Chart.defaults.color = '#8b8f97';
    Chart.defaults.borderColor = '#27292d';
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    return true;
  }
  const monthLabel = (m) =>
    new Date(m + '-01T00:00:00').toLocaleDateString('id-ID', { month: 'short', year: '2-digit' });
  const tooltipMoney = { callbacks: { label: (c) => `${c.dataset.label}: ${money(c.parsed.y ?? c.parsed.x ?? c.parsed)}` } };

  function monthlyChart(canvas, monthly) {
    const rows = monthly.slice(-12);
    if (!chartReady(canvas, rows.length > 0, 'Belum ada data pengeluaran.')) return;
    new Chart(canvas, {
      type: 'bar',
      data: {
        labels: rows.map((r) => monthLabel(r.month)),
        datasets: [
          { label: 'Modifikasi', data: rows.map((r) => Number(r.modifications)), backgroundColor: COLORS.orange, borderRadius: 4 },
          { label: 'Servis', data: rows.map((r) => Number(r.maintenance)), backgroundColor: COLORS.slate, borderRadius: 4 },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        scales: { x: { stacked: true, grid: { display: false } }, y: { stacked: true, ticks: { callback: compact } } },
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 10 } }, tooltip: tooltipMoney },
      },
    });
  }

  function setStats(map) {
    Object.entries(map).forEach(([k, v]) => {
      const el = $(`[data-stat="${k}"]`);
      if (el) el.textContent = v;
    });
  }

  /* ======================= Pages ======================= */
  async function initDashboard() {
    const [sum, mods, mnts] = await Promise.all([
      api('GET', '/api/summary'), api('GET', '/api/modifications'), api('GET', '/api/maintenance'),
    ]);
    await loadMotos();
    const t = sum.totals;
    setStats({
      motorcycles: num(t.motorcycles),
      total_modifications: money(t.total_modifications),
      total_maintenance: money(t.total_maintenance),
      total_expenses: money(t.total_expenses),
    });
    monthlyChart($('#chart-monthly'), sum.monthly);

    const up = $('#upcoming');
    up.innerHTML = sum.upcoming_services.length
      ? sum.upcoming_services.map((u) => {
          const sisaKm = Number(u.next_service_odometer) - Number(u.current_odometer || 0);
          const badgeText = sisaKm <= 0 ? 'Waktunya servis!' : `${num(sisaKm)} km lagi`;
          return `<li class="list-item">
            <div><strong>${esc(u.service_type)}</strong><small>${esc(u.brand)} ${esc(u.model)} · Target ${num(u.next_service_odometer)} km</small></div>
            <span class="badge${sisaKm <= 300 ? ' warn' : ''}">${badgeText}</span></li>`;
        }).join('')
      : '<li class="empty">Belum ada jadwal servis mendatang.</li>';

    const recent = [
      ...mods.map((x) => ({ ...x, kind: 'Modifikasi', title: x.name })),
      ...mnts.map((x) => ({ ...x, kind: 'Servis', title: x.service_type })),
    ]
      .sort((a, b) => (b.date || '').localeCompare(a.date || '') || b.id - a.id)
      .slice(0, 6);
    $('#recent').innerHTML = recent.length
      ? recent.map((r) => `<li class="list-item">
          <div><strong>${esc(r.title)} <span class="badge">${r.kind}</span></strong>
          <small>${esc(motoNameById(r.motorcycle_id))} · ${fdate(r.date)}</small></div>
          <span class="right">${money(r.cost)}</span></li>`).join('')
      : '<li class="empty">Belum ada aktivitas. Mulai dengan menambahkan motor di My Garage.</li>';
  }

  async function initGarage() {
    const root = $('#garage-list');
    const res = RESOURCES.garage;

    const card = (m) => {
      const specs = [m.year, m.engine_cc ? `${num(m.engine_cc)} cc` : '', m.color]
        .filter(Boolean).map((s) => `<span>${esc(s)}</span>`).join('');
      return `<article class="moto-card">
        <div class="moto-top">
          <div><h3>${esc(m.brand)} ${esc(m.model)}</h3><div class="specs">${specs}</div></div>
          ${m.plate ? `<span class="plate">${esc(m.plate)}</span>` : ''}
        </div>
        <dl class="moto-stats">
          <div><dt>Odometer</dt><dd>${num(m.odometer)} km</dd></div>
          <div><dt>Harga Beli</dt><dd>${money(m.purchase_price)}</dd></div>
          <div><dt>Modifikasi</dt><dd>${money(m.total_modifications)}</dd></div>
          <div><dt>Servis</dt><dd>${money(m.total_maintenance)}</dd></div>
          <div><dt>Total Biaya</dt><dd class="accent">${money(m.total_spent)}</dd></div>
        </dl>
        ${m.notes ? `<p class="note">${esc(m.notes)}</p>` : ''}
        <div class="card-actions">
          <button class="btn ghost sm" data-action="edit" data-id="${m.id}">Edit</button>
          <button class="btn ghost sm danger-text" data-action="delete" data-id="${m.id}">Hapus</button>
        </div>
      </article>`;
    };

    async function load() {
      await loadMotos();
      root.innerHTML = state.motos.length
        ? state.motos.map(card).join('')
        : `<div class="empty-state"><h3>Garasi masih kosong</h3>
           <p>Tambahkan motor pertamamu untuk mulai mencatat modifikasi dan servis.</p>
           <button class="btn primary" data-action="add">+ Tambah Motor</button></div>`;
    }

    $('#btn-add').addEventListener('click', () => openForm('garage', null, load));
    root.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-action]');
      if (!btn) return;
      if (btn.dataset.action === 'add') return openForm('garage', null, load);
      const item = state.motos.find((m) => m.id === Number(btn.dataset.id));
      if (!item) return;
      if (btn.dataset.action === 'edit') openForm('garage', item, load);
      else removeItem('garage', item,
        `Hapus ${item.brand} ${item.model}? Semua catatan modifikasi dan servisnya juga akan terhapus.`, load);
    });
    await load();
  }

  async function initLog(key) {
    const res = RESOURCES[key];
    const filter = $('#filter-moto');
    const tbody = $('#log-body');
    const summary = $('#log-summary');
    let items = [];

    await loadMotos();
    filter.innerHTML = '<option value="">Semua motor</option>' +
      state.motos.map((m) => `<option value="${m.id}">${esc(m.brand)} ${esc(m.model)}</option>`).join('');

    function render() {
      const total = items.reduce((s, i) => s + Number(i.cost || 0), 0);
      summary.innerHTML =
        `<div class="mini"><span>Total Biaya</span><strong>${money(total)}</strong></div>
         <div class="mini"><span>Jumlah Catatan</span><strong>${num(items.length)}</strong></div>`;
      tbody.innerHTML = items.length
        ? items.map((i) => res.row(i, motoNameById)).join('')
        : `<tr><td colspan="${res.colspan}" class="empty-cell">${res.empty}</td></tr>`;
    }
    async function load() {
      const q = filter.value ? `?motorcycle_id=${filter.value}` : '';
      items = await api('GET', res.url + q);
      render();
    }

    filter.addEventListener('change', () => load().catch(fail));
    $('#btn-add').addEventListener('click', () => openForm(key, null, load));
    tbody.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-action]');
      if (!btn) return;
      const item = items.find((i) => i.id === Number(btn.dataset.id));
      if (!item) return;
      if (btn.dataset.action === 'edit') openForm(key, item, load);
      else removeItem(key, item, `Hapus catatan "${item.name || item.service_type}"?`, load);
    });
    await load();
  }

  async function initAnalytics() {
    const sum = await api('GET', '/api/summary');
    const t = sum.totals;
    setStats({
      total_expenses: money(t.total_expenses),
      total_modifications: money(t.total_modifications),
      total_maintenance: money(t.total_maintenance),
      average: money(t.motorcycles ? t.total_expenses / t.motorcycles : 0),
    });

    monthlyChart($('#chart-monthly'), sum.monthly);

    const perMoto = sum.per_motorcycle;
    const motoCanvas = $('#chart-moto');
    const hasMoto = perMoto.some((m) => Number(m.modifications) + Number(m.maintenance) > 0);
    if (chartReady(motoCanvas, hasMoto, 'Belum ada data pengeluaran.')) {
      new Chart(motoCanvas, {
        type: 'bar',
        data: {
          labels: perMoto.map((m) => `${m.brand} ${m.model}`),
          datasets: [
            { label: 'Modifikasi', data: perMoto.map((m) => Number(m.modifications)), backgroundColor: COLORS.orange, borderRadius: 4 },
            { label: 'Servis', data: perMoto.map((m) => Number(m.maintenance)), backgroundColor: COLORS.slate, borderRadius: 4 },
          ],
        },
        options: {
          indexAxis: 'y', responsive: true, maintainAspectRatio: false,
          scales: { x: { stacked: true, ticks: { callback: compact } }, y: { stacked: true, grid: { display: false } } },
          plugins: { legend: { position: 'bottom', labels: { boxWidth: 10 } }, tooltip: tooltipMoney },
        },
      });
    }

    const cats = sum.modification_by_category;
    const catCanvas = $('#chart-category');
    if (chartReady(catCanvas, cats.length > 0, 'Belum ada data modifikasi.')) {
      new Chart(catCanvas, {
        type: 'doughnut',
        data: {
          labels: cats.map((c) => c.category),
          datasets: [{ data: cats.map((c) => Number(c.total)), backgroundColor: PALETTE, borderColor: '#161719', borderWidth: 2 }],
        },
        options: {
          responsive: true, maintainAspectRatio: false, cutout: '62%',
          plugins: {
            legend: { position: 'bottom', labels: { boxWidth: 10 } },
            tooltip: { callbacks: { label: (c) => `${c.label}: ${money(c.parsed)}` } },
          },
        },
      });
    }

    $('#moto-breakdown').innerHTML = perMoto.length
      ? perMoto.map((m) => `<tr>
          <td><strong>${esc(m.brand)} ${esc(m.model)}</strong></td>
          <td class="num">${money(m.modifications)}</td>
          <td class="num">${money(m.maintenance)}</td>
          <td class="num"><strong>${money(Number(m.modifications) + Number(m.maintenance))}</strong></td></tr>`).join('')
      : '<tr><td colspan="4" class="empty-cell">Belum ada motor.</td></tr>';
  }

  async function initSettings() {
    const form = $('#settings-form');
    Object.entries(state.settings).forEach(([k, v]) => {
      if (form.elements[k]) {
        form.elements[k].value = k === 'service_interval_km' ? formatDots(v) : v;
      }
    });

    if (form.elements.service_interval_km) {
      form.elements.service_interval_km.addEventListener('input', (e) => {
        e.target.value = formatDots(e.target.value);
      });
    }

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const data = Object.fromEntries(new FormData(form).entries());
      if (data.service_interval_km !== undefined) {
        data.service_interval_km = stripDots(data.service_interval_km);
      }
      try {
        state.settings = { ...state.settings, ...(await api('PUT', '/api/settings', data)) };
        applyOwner();
        toast('Pengaturan berhasil disimpan');
      } catch (err) { fail(err); }
    });

    const file = $('#import-file');
    $('#btn-import').addEventListener('click', () => file.click());
    file.addEventListener('change', async () => {
      const f = file.files[0];
      file.value = '';
      if (!f) return;
      let payload;
      try { payload = JSON.parse(await f.text()); } catch (_) { return toast('File bukan JSON yang valid.', 'error'); }
      if (!(await confirmDialog('Import akan mengganti SEMUA data saat ini dengan isi file backup. Lanjutkan?', 'Import'))) return;
      try {
        await api('POST', '/api/import', payload);
        toast('Data berhasil diimpor');
      } catch (err) { fail(err); }
    });

    $('#btn-reset').addEventListener('click', async () => {
      if (!(await confirmDialog('Semua data motor, modifikasi, dan servis akan dihapus permanen. Lanjutkan?', 'Hapus Semua'))) return;
      try {
        await api('POST', '/api/reset');
        toast('Semua data berhasil dihapus');
      } catch (err) { fail(err); }
    });
  }

  /* ======================= Boot ======================= */
  function applyOwner() {
    const el = $('#owner-name');
    if (el) el.textContent = state.settings.owner_name || 'Pemilik garasi';
  }

  async function boot() {
    const toggle = () => document.body.classList.toggle('nav-open');
    const menu = $('#menu-btn');
    const overlay = $('#nav-overlay');
    if (menu) menu.addEventListener('click', toggle);
    if (overlay) overlay.addEventListener('click', () => document.body.classList.remove('nav-open'));

    await loadSettings();
    applyOwner();

    const pages = {
      dashboard: initDashboard,
      garage: initGarage,
      modifications: () => initLog('modifications'),
      maintenance: () => initLog('maintenance'),
      analytics: initAnalytics,
      settings: initSettings,
    };
    const init = pages[document.body.dataset.page];
    if (init) {
      try { await init(); } catch (err) { fail(err); }
    }
  }

  document.addEventListener('DOMContentLoaded', boot);
})();