/* 📷 Сторінка закупівлі: перетягнути фото плат, товару, коробок, упаковки й будь-які документи — вони одразу стають
 * документами закупівлі («📎 Документи»), без «Зберегти».
 *
 *   • зона «📷 Перетягніть сюди фото й файли» — угорі таблиці «📎 Документи» (#documents-group), клік / Enter —
 *     вибрати файли, на телефоні ще «📷 Камера»; файли можна кинути будь-де на сторінці (не в поле файлу);
 *     Ctrl+V — вставити знімок екрана чи скопійоване фото;
 *   • «Категорія»: «🤖 Автоматично» (фото → «📷 Фото», рахунок / оплата … — за назвою) або вибрана — для всіх файлів
 *     (вибір людини — localStorage `po-drop-cat`);
 *   • файли йдуть по одному: POST {file, category} → PurchaseOrderAdmin.docs_upload_view (той самий вміст уже є —
 *     «уже є», не дублюється); «✕» — прибрати щойно доданий (POST …/docs/<документ>/delete/);
 *   • після завантаження блок «📎 Документи» вгорі сторінки оновлюється сам; таблиця нижче — після «Зберегти» або
 *     оновлення сторінки (незбережені зміни форми не губляться).
 *
 * Налаштування — json_script #po-drop-cfg (inventory/services/po_documents.drop_config): є лише з правом змінювати.
 */
(function () {
  'use strict';
  var cfgEl = document.getElementById('po-drop-cfg');
  if (!cfgEl || window.PODrop) return;
  var cfg;
  try { cfg = JSON.parse(cfgEl.textContent); } catch (e) { return; }

  var CAT_KEY = 'po-drop-cat', IMG = /\.(png|jpe?g|gif|webp|bmp|avif)$/i;
  var zone, list, done, select, picker, camera, veil, queue = [], busy = false, added = 0, depth = 0;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = String(text);
    return e;
  }
  function csrf() {
    var i = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (i && i.value) return i.value;
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }
  function size(n) {
    return n >= 1048576 ? (n / 1048576).toFixed(1).replace('.', ',') + ' МБ' : Math.max(1, Math.round(n / 1024)) + ' КБ';
  }
  function labelOf(cat) {
    for (var i = 0; i < cfg.categories.length; i++) if (cfg.categories[i][0] === cat) return cfg.categories[i][1];
    return cat;
  }

  /* ── зона ── */
  function build() {
    zone = el('div', 'po-drop');
    zone.tabIndex = 0;
    zone.setAttribute('role', 'group');
    zone.setAttribute('aria-label', 'Додати фото й файли до закупівлі');
    var main = el('div', 'po-drop-main');
    main.appendChild(el('span', 'po-drop-ico', '📷'));
    var text = el('div', 'po-drop-text');
    text.appendChild(el('b', '', 'Перетягніть сюди фото й файли'));
    text.appendChild(document.createTextNode(' '));
    text.appendChild(el('span', '', '— плати, товар, коробки, упаковка, рахунки… Додаються одразу.'));
    text.appendChild(el('br'));
    text.appendChild(el('span', 'po-drop-sub', 'Можна кинути будь-де на сторінці або вставити знімок — Ctrl+V.'));
    main.appendChild(text);

    var pick = el('button', 'po-drop-btn', '📂 Вибрати файли');
    pick.type = 'button';
    pick.addEventListener('click', function (e) { e.stopPropagation(); picker.click(); });
    main.appendChild(pick);
    var cam = el('button', 'po-drop-btn po-drop-cam', '📷 Камера');
    cam.type = 'button';
    cam.addEventListener('click', function (e) { e.stopPropagation(); camera.click(); });
    main.appendChild(cam);

    var lab = el('label', 'po-drop-cat');
    lab.appendChild(el('span', '', 'Категорія'));
    select = el('select');
    var auto = el('option', '', '🤖 Автоматично (фото → 📷 Фото)');
    auto.value = 'auto';
    select.appendChild(auto);
    cfg.categories.forEach(function (c) { var o = el('option', '', c[1]); o.value = c[0]; select.appendChild(o); });
    try { var saved = localStorage.getItem(CAT_KEY); if (saved && select.querySelector('option[value="' + saved + '"]')) select.value = saved; }
    catch (e) { /* приватне вікно */ }
    select.addEventListener('change', function () { try { localStorage.setItem(CAT_KEY, select.value); } catch (e) { /* — */ } });
    lab.addEventListener('click', function (e) { e.stopPropagation(); });
    lab.appendChild(select);
    main.appendChild(lab);
    zone.appendChild(main);

    list = el('ul', 'po-drop-list');
    list.setAttribute('aria-live', 'polite');
    zone.appendChild(list);
    done = el('div', 'po-drop-done');
    done.hidden = true;
    zone.appendChild(done);

    picker = fileInput(false);
    camera = fileInput(true);
    zone.appendChild(picker);
    zone.appendChild(camera);

    zone.addEventListener('click', function (e) {
      if (e.target.closest('button, a, select, label, input, li')) return;
      picker.click();
    });
    zone.addEventListener('keydown', function (e) {
      if (e.target !== zone) return;
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); picker.click(); }
    });

    var group = document.getElementById('documents-group');
    var h2 = group && group.querySelector('h2');
    if (h2) h2.parentNode.insertBefore(zone, h2.nextSibling);
    else {
      var field = document.querySelector('.field-documents_view .readonly') || document.getElementById('content-main');
      if (!field) return false;
      field.appendChild(zone);
    }

    veil = el('div', 'po-drop-veil');
    var vt = el('div');
    vt.appendChild(el('span', '', '📷 Відпустіть — файли додадуться до закупівлі'));
    vt.appendChild(document.createTextNode(' '));
    var vc = el('span', '', cfg.code);
    vc.setAttribute('translate', 'no');
    vt.appendChild(vc);
    veil.appendChild(vt);
    document.body.appendChild(veil);
    return true;
  }
  function fileInput(cam) {
    var i = el('input');
    i.type = 'file';
    i.multiple = !cam;
    i.hidden = true;
    i.setAttribute('data-po-drop', '');
    i.accept = cam ? 'image/*' : cfg.accept;
    if (cam) i.setAttribute('capture', 'environment');
    i.addEventListener('change', function () { add(i.files); i.value = ''; });
    return i;
  }

  /* ── черга завантаження ── */
  function add(files) {
    [].forEach.call(files || [], function (f) {
      var row = el('li', 'wait');
      var pv;
      if (IMG.test(f.name) || /^image\//.test(f.type)) {
        pv = el('img', 'po-drop-pv');
        pv.alt = '';
        try { pv.src = URL.createObjectURL(f); pv.onload = function () { URL.revokeObjectURL(pv.src); }; }
        catch (e) { pv = el('span', 'po-drop-pv', '🖼'); }
      } else pv = el('span', 'po-drop-pv', '📄');
      row.appendChild(pv);
      var name = el('span', 'po-drop-name', f.name + ' · ' + size(f.size));
      name.setAttribute('translate', 'no');
      row.appendChild(name);
      var st = el('span', 'po-drop-st', '⏳ чекає…');
      row.appendChild(st);
      list.appendChild(row);
      if (f.size > cfg.max_mb * 1048576) { fail(row, 'Файл більший за ' + cfg.max_mb + ' МБ.'); return; }
      queue.push({ file: f, row: row, st: st, category: select.value });
    });
    next();
  }
  function status(st, parts) {                       // кожна частина — окремий вузол: переклад бере цілі фрази
    st.textContent = '';
    parts.forEach(function (p, i) {
      if (i) st.appendChild(document.createTextNode(' '));
      var s = el('span', '', p.text);
      if (p.data) s.setAttribute('translate', 'no');
      st.appendChild(s);
    });
  }
  function fail(row, text) {
    row.className = 'err';
    status(row.querySelector('.po-drop-st'), [{ text: '⚠️' }, { text: text }]);
  }
  function next() {
    if (busy) return;
    var job = queue.shift();
    if (!job) { finished(); return; }
    busy = true;
    job.st.textContent = '⬆️ завантажую…';
    var fd = new FormData();
    fd.append('file', job.file, job.file.name);
    fd.append('category', job.category || 'auto');
    fetch(cfg.upload, { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRFToken': csrf() } })
      .then(function (r) {
        return r.json().catch(function () { return { ok: false, error: 'Сервер відповів з помилкою ' + r.status }; });
      })
      .then(function (d) {
        if (!d.ok) { fail(job.row, d.error || 'не вдалося'); return; }
        var doc = d.doc;
        job.row.className = 'ok';
        status(job.st, [{ text: d.created ? '✓' : '✓ уже є:' }, { text: doc.category_label || labelOf(doc.category) }]);
        if (d.created) { added += 1; job.row.appendChild(removeBtn(job.row, doc.pk)); }
      })
      .catch(function () { fail(job.row, 'немає зв’язку із сервером'); })
      .then(function () { busy = false; next(); });
  }
  function removeBtn(row, pk) {
    var b = el('button', 'po-drop-x', '✕');
    b.type = 'button';
    b.title = 'Прибрати цей файл із закупівлі';
    b.setAttribute('aria-label', 'Прибрати цей файл із закупівлі');
    b.addEventListener('click', function (e) {
      e.stopPropagation();
      b.disabled = true;
      fetch(cfg['delete'].replace('{doc}', pk), {
        method: 'POST', credentials: 'same-origin', headers: { 'X-CSRFToken': csrf() }
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (!d.ok) { b.disabled = false; return; }
        row.className = '';
        row.querySelector('.po-drop-st').textContent = '↶ прибрано';
        b.remove();
        added = Math.max(0, added - 1);
        refreshDocs();
      }).catch(function () { b.disabled = false; });
    });
    return b;
  }
  function finished() {
    if (!added) return;
    done.hidden = false;
    done.textContent = '';
    done.appendChild(el('span', '', '✓ Додано файлів: ' + added));
    done.appendChild(document.createTextNode(' · '));
    done.appendChild(el('span', '', 'Блок «📎 Документи» вгорі вже оновлено, у таблиці нижче вони з’являться після «Зберегти» або'));
    done.appendChild(document.createTextNode(' '));
    var again = el('button', 'po-drop-btn', '🔄 Оновити сторінку');
    again.type = 'button';
    again.addEventListener('click', function (e) { e.stopPropagation(); location.reload(); });
    done.appendChild(again);
    refreshDocs();
  }
  function refreshDocs() {                           // лише блок «📎 Документи»: незбережені зміни форми лишаються
    var box = document.querySelector('.field-documents_view .readonly');
    if (!box) return;
    fetch(location.pathname + location.search, { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.text() : ''; })
      .then(function (html) {
        if (!html) return;
        var fresh = new DOMParser().parseFromString(html, 'text/html').querySelector('.field-documents_view .readonly');
        if (fresh) box.innerHTML = fresh.innerHTML;
      }).catch(function () { /* блок оновиться з наступним відкриттям */ });
  }

  /* ── файли над сторінкою, вставка ── */
  function hasFiles(e) {
    var t = e.dataTransfer && e.dataTransfer.types;
    return !!t && [].indexOf.call(t, 'Files') >= 0;
  }
  function nativeTarget(t) {                         // поле файлу в таблиці — як завжди (браузер ставить файл у нього)
    return !!(t && t.closest && t.closest('input[type="file"]:not([data-po-drop])'));
  }
  function veilOff() { depth = 0; document.body.classList.remove('po-dragging'); if (zone) zone.classList.remove('over'); }
  document.addEventListener('dragenter', function (e) {
    if (!hasFiles(e)) return;
    depth += 1;
    document.body.classList.add('po-dragging');
  });
  document.addEventListener('dragleave', function (e) {
    if (!hasFiles(e)) return;
    depth = Math.max(0, depth - 1);
    if (!depth) veilOff();
  });
  document.addEventListener('dragover', function (e) {
    if (!hasFiles(e) || nativeTarget(e.target)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    if (zone) zone.classList.toggle('over', zone.contains(e.target));
  });
  document.addEventListener('drop', function (e) {
    var files = e.dataTransfer && e.dataTransfer.files;
    veilOff();
    if (!files || !files.length || nativeTarget(e.target)) return;
    e.preventDefault();
    add(files);
    if (zone && zone.scrollIntoView) zone.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  });
  window.addEventListener('blur', veilOff);
  document.addEventListener('paste', function (e) {
    var t = e.target;
    if (t && t.closest && t.closest('input, textarea, select, [contenteditable=""], [contenteditable="true"]')) return;
    var files = [].slice.call((e.clipboardData && e.clipboardData.files) || []);
    if (!files.length) return;
    e.preventDefault();
    var stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, '').replace('T', '-');
    add(files.map(function (f, i) {
      if (f.name && !/^image\.\w+$/i.test(f.name)) return f;   // у буфері — файл зі своєю назвою
      var ext = (f.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
      try { return new File([f], 'Foto-' + stamp + (i ? '-' + (i + 1) : '') + '.' + ext, { type: f.type }); }
      catch (err) { return f; }
    }));
    if (zone && zone.scrollIntoView) zone.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  });

  function init() { if (!zone) build(); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();

  window.PODrop = { add: add, config: cfg };
})();
