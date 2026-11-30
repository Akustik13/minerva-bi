/*
 * 👁 Швидкий перегляд вкладень листа, який ще пишеться («Написати», швидка відповідь у листі, «📂 З Minerva»):
 * вікно поверх сторінки, лист лишається як був.
 *   • документ Minerva / файл чернетки (att_ref «order:…», «msg:…», «draft:…», «rfq:…», «offer:…»…) —
 *     /email/att-preview/<ref>/?embed=1 (email_assistant.views.att_preview_view → core/file_preview.py):
 *     PDF, картинки, Word, Excel, текст, архіви — з тими самими правами, що й під час надсилання;
 *   • файл з ПК, ще не надісланий, — прямо з браузера (PDF, картинки, текст); Word / Excel / архів — після
 *     «💾 Зберегти» (тоді файл уже на сервері) або на ПК.
 * Кнопка: <button class="mvav-eye" data-ref="…" data-name="…">👁</button> — клік тут обробляється сам;
 * файл з ПК — MVAttView.eye({file, name, onSave}). Пункти «📂 З Minerva» (.em-att-opt[data-ref]) отримують 👁 самі.
 */
(function () {
  'use strict';
  if (window.MVAttView) return;
  var dlg = null, frame = null, title = null, pageA = null, dlA = null, note = null, blobUrl = '';
  var LOCAL_OK = /^(application\/pdf|image\/(png|jpe?g|gif|webp|bmp)|text\/plain)$/i;
  var LOCAL_EXT = /\.(pdf|png|jpe?g|gif|webp|bmp|txt|csv|log)$/i;

  function css() {
    if (document.getElementById('mvav-css')) return;
    var s = document.createElement('style');
    s.id = 'mvav-css';
    s.textContent =
      '.mvav-eye{border:none;background:none;cursor:pointer;padding:0 2px;font-size:12px;line-height:1;opacity:.75}' +
      '.mvav-eye:hover{opacity:1}' +
      '.mvav-dlg{width:min(1100px,94vw);height:min(860px,90vh);padding:0;border:1px solid var(--border-strong,#889);' +
      'border-radius:10px;background:var(--bg-card,var(--body-bg,#fff));color:var(--text,var(--body-fg,#222));overflow:hidden}' +
      '.mvav-dlg[open]{display:flex;flex-direction:column}' +
      '.mvav-dlg::backdrop{background:rgba(0,0,0,.55)}' +
      '.mvav-head{display:flex;align-items:center;gap:8px;padding:8px 12px;border-bottom:1px solid var(--border,#ddd);font-size:13px}' +
      '.mvav-head b{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}' +
      '.mvav-head a,.mvav-head button{font-size:12px;padding:4px 10px;border:1px solid var(--border-strong,#ccc);border-radius:6px;' +
      'background:none;color:inherit;text-decoration:none;cursor:pointer;white-space:nowrap}' +
      '.mvav-frame{flex:1;width:100%;border:0;background:#f4f5f7}' +
      '.mvav-note{flex:1;padding:28px;font-size:14px;line-height:1.5}' +
      '.mvav-note .button{margin-top:12px}';
    document.head.appendChild(s);
  }

  function build() {
    if (dlg) return;
    css();
    dlg = document.createElement('dialog');
    dlg.className = 'mvav-dlg';
    var head = document.createElement('div'); head.className = 'mvav-head';
    title = document.createElement('b'); title.setAttribute('translate', 'no');
    pageA = document.createElement('a'); pageA.target = '_blank'; pageA.rel = 'noopener';
    pageA.textContent = '↗ Відкрити окремо';
    dlA = document.createElement('a'); dlA.textContent = '⬇ Завантажити';
    var x = document.createElement('button'); x.type = 'button'; x.textContent = '✕'; x.title = 'Закрити (Esc)';
    x.addEventListener('click', function () { dlg.close(); });
    head.appendChild(document.createTextNode('👁 ')); head.appendChild(title);
    head.appendChild(pageA); head.appendChild(dlA); head.appendChild(x);
    frame = document.createElement('iframe'); frame.className = 'mvav-frame'; frame.title = 'Перегляд файлу';
    note = document.createElement('div'); note.className = 'mvav-note'; note.hidden = true;
    dlg.appendChild(head); dlg.appendChild(frame); dlg.appendChild(note);
    dlg.addEventListener('click', function (e) { if (e.target === dlg) dlg.close(); });   // клік поза вікном
    dlg.addEventListener('close', function () {
      if (dlg.open) return;      // подія запізнилась: вікно вже відкрили з іншим файлом
      frame.removeAttribute('src');
      if (blobUrl) { URL.revokeObjectURL(blobUrl); blobUrl = ''; }
    });
    document.body.appendChild(dlg);
  }

  function refUrl(ref) { return '/email/att-preview/' + encodeURIComponent(ref) + '/'; }

  function show(name) {
    title.textContent = name || '';
    if (!dlg.open) dlg.showModal();
  }

  // opts: {ref, name} — документ Minerva / чернетки; {file, name, onSave} — файл з ПК
  function open(opts) {
    opts = opts || {};
    build();
    note.hidden = true; frame.hidden = false;
    if (opts.ref) {
      var url = refUrl(opts.ref);
      pageA.hidden = true; dlA.hidden = true;   // «↗ Відкрити окремо» і «⬇ Завантажити» — у самому перегляді
      frame.src = url + '?embed=1';
      show(opts.name || opts.ref);
      return;
    }
    var f = opts.file;
    if (!f) return;
    if (blobUrl) URL.revokeObjectURL(blobUrl);
    blobUrl = URL.createObjectURL(f);
    dlA.href = blobUrl; dlA.download = f.name || 'file'; dlA.hidden = false;
    if (LOCAL_OK.test(f.type || '') || LOCAL_EXT.test(f.name || '')) {
      pageA.href = blobUrl; pageA.hidden = false;
      frame.src = blobUrl;
    } else {                     // Word / Excel / архів з ПК браузер сам не покаже
      pageA.hidden = true;
      frame.hidden = true; frame.removeAttribute('src');
      note.hidden = false; note.innerHTML = '';
      var p = document.createElement('p');
      p.textContent = 'Цей файл ще на вашому ПК, тож браузер сам його не покаже. Word, Excel і архіви Minerva покаже, щойно файл буде на сервері: збережіть чернетку або відкрийте файл на ПК.';
      note.appendChild(p);
      if (typeof opts.onSave === 'function') {
        var b = document.createElement('button'); b.type = 'button'; b.className = 'button default';
        b.textContent = '💾 Зберегти чернетку й переглянути';
        b.addEventListener('click', function () { b.disabled = true; dlg.close(); opts.onSave(); });
        note.appendChild(b);
      }
    }
    show(opts.name || f.name);
  }

  function eye(opts) {           // кнопка 👁 для чипа вкладення
    css();
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'mvav-eye'; b.textContent = '👁'; b.title = 'Переглянути';
    if (opts.ref) { b.dataset.ref = opts.ref; b.dataset.name = opts.name || ''; }
    else b._mvavOpts = opts;
    return b;
  }

  function scan(root) {          // 👁 у пунктах «📂 З Minerva» (перед розміром)
    var list = (root || document).querySelectorAll('.em-att-opt[data-ref]:not([data-mvav])');
    if (list.length) css();
    [].forEach.call(list, function (o) {
      o.setAttribute('data-mvav', '1');
      var b = eye({ref: o.dataset.ref, name: o.dataset.name});
      var sz = o.querySelector('.sz');
      if (sz) o.insertBefore(b, sz); else o.appendChild(b);
    });
  }

  document.addEventListener('click', function (e) {
    var b = e.target && e.target.closest && e.target.closest('.mvav-eye');
    if (!b) return;
    e.preventDefault(); e.stopPropagation();   // клік по 👁 у пункті списку не додає файл
    if (b._mvavOpts) open(b._mvavOpts);
    else if (b.dataset.ref) open({ref: b.dataset.ref, name: b.dataset.name});
  }, true);

  var pending = false;
  function later() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(function () { pending = false; scan(); });
  }
  function start() {
    scan();
    if (window.MutationObserver) new MutationObserver(later).observe(document.body, {childList: true, subtree: true});
  }
  window.MVAttView = {open: open, eye: eye, scan: scan, url: refUrl};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
