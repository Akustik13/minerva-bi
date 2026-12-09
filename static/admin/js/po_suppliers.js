/* 🏭 Постачальник у списку закупівель /admin/inventory/purchaseorder/ (сервер — inventory/po_suppliers.py,
 * фільтр — templates/admin/inventory/purchaseorder/supplier_filter.html):
 *
 *   • пошук у фільтрі «Постачальник» (.po-sup-q): лишає назви, де є кожне введене слово (без регістру, повноширинні
 *     дужки й знаки — як звичайні: «HongRong（shenzhen）» знаходиться за «hongrong (shenzhen»); Enter — перший
 *     знайдений, Esc — очистити;
 *   • порядок «За кількістю» / «А–Я» ([data-po-sup-sort]) — вибір людини в localStorage `po-sup-sort`;
 *   • правий клік на назві постачальника — у рядку списку (.po-sup[data-po-sup]) і у фільтрі (li[data-po-sup]) — меню
 *     window.MVMenu: «Показати лише цього постачальника» (?supplier__id__exact=<pk>, інші фільтри лишаються),
 *     «Відкрити постачальника» (лише з #po-sup-card — право бачити постачальників), «Усі постачальники».
 *     Shift + правий клік і правий клік на виділеному тексті — меню браузера.
 *
 * Події — делеговані на document: фільтри можуть бути у висувній панелі нового вигляду (mv_desktop.js) чи в нижньому
 * аркуші телефона (mv_mobile.js).
 */
(function () {
  'use strict';
  if (window.POSuppliers) return;

  var PARAM = 'supplier__id__exact', NONE = 'none', SORT_KEY = 'po-sup-sort';

  function norm(s) {
    return String(s || '').normalize('NFKC').toLocaleLowerCase().replace(/\s+/g, ' ').trim();
  }
  function nameOf(el) {
    var n = el.querySelector('.po-sup-name');
    return ((n || el).textContent || '').replace(/\s+/g, ' ').trim();
  }
  function rows(box) {
    var ul = box.querySelector('[data-po-sup-list]');
    return ul ? [].slice.call(ul.children).filter(function (li) { return li.hasAttribute('data-po-sup'); }) : [];
  }

  /* ── пошук ── */
  function search(box) {
    var input = box.querySelector('.po-sup-q');
    var words = norm(input ? input.value : '').split(' ').filter(Boolean);
    var shown = 0;
    rows(box).forEach(function (li) {
      var name = norm(nameOf(li));
      var ok = words.every(function (w) { return name.indexOf(w) >= 0; });
      li.hidden = !ok;
      if (ok) shown += 1;
    });
    var none = box.querySelector('.po-sup-none');
    if (none) none.hidden = !words.length || shown > 0;
  }
  function firstShown(box) {
    var hit = rows(box).filter(function (li) { return !li.hidden; })[0];
    return hit ? hit.querySelector('a[href]') : null;
  }

  /* ── порядок ── */
  function savedSort() {
    try { return localStorage.getItem(SORT_KEY) === 'name' ? 'name' : 'count'; } catch (e) { return 'count'; }
  }
  function sortList(box, how) {
    var ul = box.querySelector('[data-po-sup-list]');
    if (!ul) return;
    var list = rows(box);
    list.sort(function (a, b) {
      var an = a.getAttribute('data-po-sup') === NONE, bn = b.getAttribute('data-po-sup') === NONE;
      if (an !== bn) return an ? 1 : -1;               // «— Без постачальника» — завжди в кінці
      var byName = nameOf(a).localeCompare(nameOf(b), undefined, { sensitivity: 'base', numeric: true });
      if (how === 'name') return byName;
      return (+b.getAttribute('data-po-sup-n') || 0) - (+a.getAttribute('data-po-sup-n') || 0) || byName;
    });
    list.forEach(function (li) { ul.appendChild(li); });
    [].forEach.call(box.querySelectorAll('[data-po-sup-sort]'), function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-po-sup-sort') === how ? 'true' : 'false');
    });
  }

  function init() {
    var how = savedSort();
    [].forEach.call(document.querySelectorAll('.po-sup-filter'), function (box) {
      if (box._poSup) return;
      box._poSup = true;
      if (how !== 'count') sortList(box, how);
    });
  }

  document.addEventListener('input', function (e) {
    var t = e.target;
    if (t && t.classList && t.classList.contains('po-sup-q')) search(t.closest('.po-sup-filter'));
  });
  document.addEventListener('keydown', function (e) {
    var t = e.target;
    if (!t || !t.classList || !t.classList.contains('po-sup-q') || e.isComposing) return;
    var box = t.closest('.po-sup-filter');
    if (e.key === 'Enter') {
      var a = firstShown(box);
      e.preventDefault();
      if (a && t.value.trim()) location.assign(a.href);
    } else if ((e.key === 'Escape' || e.key === 'Esc') && t.value) {
      e.preventDefault(); e.stopPropagation();          // спершу очистити поле, вдруге — закрити панель фільтрів
      t.value = ''; search(box);
    }
  });
  document.addEventListener('click', function (e) {
    var b = e.target && e.target.closest ? e.target.closest('[data-po-sup-sort]') : null;
    if (!b) return;
    var how = b.getAttribute('data-po-sup-sort') === 'name' ? 'name' : 'count';
    try { localStorage.setItem(SORT_KEY, how); } catch (err) { /* приватне вікно — лише на цій сторінці */ }
    [].forEach.call(document.querySelectorAll('.po-sup-filter'), function (box) { sortList(box, how); });
  });

  /* ── меню правого кліку ── */
  function current() { return new URLSearchParams(location.search).get(PARAM); }
  function listUrl(pk) {
    var u = new URL(location.href);
    u.searchParams.delete('p');                         // інша вибірка — з першої сторінки
    u.searchParams.delete('e');
    if (pk == null) u.searchParams.delete(PARAM); else u.searchParams.set(PARAM, pk);
    return u.pathname + u.search;                       // без #mvp=… — панель праворуч з іншого вибору
  }
  function cardUrl(pk) {
    var holder = document.getElementById('po-sup-card');
    var tpl = holder ? holder.getAttribute('data-po-sup-card') : '';
    return tpl && pk !== NONE && /^\d+$/.test(pk) ? tpl.replace('{pk}', pk) : '';
  }
  function items(pk) {
    var cur = current(), card = cardUrl(pk);
    var out = [{
      label: 'Показати лише цього постачальника', icon: '🔎', href: listUrl(pk),
      disabled: cur === pk, hint: cur === pk ? 'уже вибрано' : ''
    }];
    if (card) out.push({ label: 'Відкрити постачальника', icon: '🏭', href: card });
    out.push({ type: 'separator' });
    out.push({ label: 'Усі постачальники', icon: '↺', href: listUrl(null), disabled: !cur });
    return out;
  }
  function onContextMenu(e) {
    if (e.shiftKey || e.defaultPrevented || !window.MVMenu) return;
    var t = e.target;
    if (!t || !t.closest || t.closest('.mvm')) return;
    var hit = t.closest('.po-sup[data-po-sup], .po-sup-filter li[data-po-sup]');
    if (!hit) return;
    var sel = window.getSelection && getSelection();    // виділений текст — меню браузера («Копіювати»)
    if (sel && !sel.isCollapsed && String(sel).trim() && sel.containsNode && sel.containsNode(t, true)) return;
    var pk = hit.getAttribute('data-po-sup');
    if (!pk) return;
    e.preventDefault();
    window.MVMenu.open(e, items(pk), {
      title: nameOf(hit), titleData: pk !== NONE, label: 'Постачальник'
    });
  }
  document.addEventListener('contextmenu', onContextMenu);

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();

  window.POSuppliers = { items: items, listUrl: listUrl, search: search, sort: sortList };
})();
