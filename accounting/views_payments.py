"""💳 Підтвердження оплат — сторінки (поза /admin/: права перевіряються тут; пароль бухгалтерії — gate middleware).

Операції, аналіз, категорії й правила — лише коли розділ відкритий паролем ключа (vault.data_key). Сторінки
з даними не кешуються браузером. Налаштування — лише адміністратор Minerva.
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache

from core.utils import is_minerva_admin

from .confirmations import analysis, fetch, refs, store
from .confirmations import vault as vault_mod
from .models import ConfirmationCategory, ConfirmationEntry, ConfirmationFile, PaymentVault

VIEW = "accounting.view_confirmationentry"
CHANGE = "accounting.change_confirmationentry"
PAGE_ROWS = 300
HOME = "/accounting/payments/"


def _need(request, perm=VIEW):
    if not request.user.has_perm(perm):
        raise PermissionDenied


def _safe_next(request, default=HOME) -> str:
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if nxt.startswith("/") and url_has_allowed_host_and_scheme(nxt, {request.get_host()},
                                                                 require_https=request.is_secure()):
        return nxt
    return default


def _status(request, v, dek) -> dict:
    files = ConfirmationFile.objects
    return {
        "v": v, "hook": fetch.hook_for(v), "hooks": fetch.site_hooks(),
        "files_total": files.count(), "files_pending": files.filter(imported_at__isnull=True).count(),
        "files_error": list(files.exclude(error="").order_by("-name").values_list("name", "error")[:5]),
        "unlocked": dek is not None, "until": vault_mod.data_until(request) if dek else 0,
        "minutes": vault_mod._minutes(v), "is_admin": is_minerva_admin(request.user),
        "can_change": request.user.has_perm(CHANGE), "gate_set": bool(v.gate_hash),
        "cron_stale": not v.cron_seen_at or (timezone.now() - v.cron_seen_at).total_seconds() > 1800,
    }


def _page(request, template, ctx, dek=None):
    v = ctx.get("v") or PaymentVault.get()
    base = {"title": ctx.pop("page_title", "Підтвердження оплат"), "st": _status(request, v, dek),
            "presets": analysis.PRESETS, "now_ts": datetime.now().timestamp()}
    response = render(request, template, {**base, **ctx})
    response["Cache-Control"] = "no-store"
    return response


def _open(request):
    """Ключ даних (і занести нові файли) або None — розділ закритий."""
    dek = vault_mod.data_key(request)
    if dek is None:
        return None
    store.ensure_defaults(dek)
    if store.pending_count():
        r = store.import_pending(dek)
        if r["new"] or r["updated"]:
            messages.success(request, f"Занесено нових операцій: {r['new']}" +
                             (f", оновлено: {r['updated']}" if r["updated"] else "") + f" (файлів: {r['files']}).")
        for err in r["errors"][:3]:
            messages.warning(request, err)
    return dek


def _not_ready(request, v):
    """Ще не налаштовано: немає пароля бухгалтерії або ключа."""
    if not v.gate_hash or not v.has_key:
        return _page(request, "accounting/payments/not_ready.html", {"v": v})
    return None


# ── пароль бухгалтерії ─────────────────────────────────────────────────────────

@staff_member_required
@never_cache
def gate_view(request):
    v = PaymentVault.get()
    nxt = _safe_next(request, "/admin/accounting/")
    if not v.gate_hash:
        return redirect(nxt)
    if request.method == "POST":
        try:
            vault_mod.gate_open(request, request.POST.get("password", ""))
            return redirect(nxt)
        except vault_mod.VaultError as e:
            messages.error(request, str(e))
    return _page(request, "accounting/payments/gate.html", {"v": v, "next": nxt,
                                                          "page_title": "Пароль бухгалтерії"})


# ── операції ──────────────────────────────────────────────────────────────────

def _filtered(request, entries):
    preset = request.GET.get("p") or "90d"
    start, end, preset = analysis.period(preset, request.GET.get("from"), request.GET.get("to"), entries=entries)
    rows = analysis.in_period(entries, start, end)
    direction = request.GET.get("dir", "")
    if direction in ("in", "out"):
        rows = [e for e in rows if e.direction == direction]
    cat = request.GET.get("cat", "")
    if cat == "none":
        rows = [e for e in rows if not e.cat]
    elif cat.isdigit():
        rows = [e for e in rows if e.cat == int(cat)]
    who = (request.GET.get("who") or "").strip()[:120]
    if who:
        rows = analysis.by_who(rows, who)
    q = store.norm(request.GET.get("q", ""))
    if q:
        rows = [e for e in rows if q in store.norm(" ".join([e.text, e.iban, " ".join(e.refs), e.note,
                                                             str(e.amount or "")]))]
    return rows, {"preset": preset, "start": start, "end": end, "dir": direction, "cat": cat,
                  "q": request.GET.get("q", ""), "who": who}


@staff_member_required
@never_cache
def index_view(request):
    _need(request)
    v = PaymentVault.get()
    not_ready = _not_ready(request, v)
    if not_ready:
        return not_ready
    dek = _open(request)
    if dek is None:
        return _page(request, "accounting/payments/unlock.html", {"v": v, "next": request.get_full_path()})
    entries = store.load(dek)
    rows, flt = _filtered(request, entries)
    cats = store.categories()
    cur = analysis.main_currency(entries)
    t = analysis.totals(rows, cats, cur)
    shown = rows if request.GET.get("all") else rows[:PAGE_ROWS]
    return _page(request, "accounting/payments/index.html", {
        "v": v, "rows": shown, "count": len(rows), "more": len(rows) - len(shown), "flt": flt, "cats": cats,
        "cat_list": list(cats.values()), "totals": t, "currency": cur, "links": refs.links(shown, request.user),
        "all_count": len(entries), "who_list": analysis.counterparties(entries, flt["start"], flt["end"])}, dek)


@staff_member_required
@never_cache
def unlock_view(request):
    _need(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    nxt = _safe_next(request)
    try:
        value = vault_mod.data_open(request, request.POST.get("password", ""))
    except vault_mod.VaultError as e:
        messages.error(request, str(e))
        return redirect(nxt)
    response = redirect(nxt)
    vault_mod.set_cookie(response, request, value)
    return response


@staff_member_required
@never_cache
def lock_view(request):
    _need(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    vault_mod.close(request, gate=request.POST.get("all") == "1")
    response = redirect("/admin/" if request.POST.get("all") == "1" else HOME)
    response.delete_cookie(vault_mod.COOKIE, path="/")
    messages.info(request, "🔒 Закрито.")
    return response


@staff_member_required
@never_cache
def fetch_view(request):
    _need(request, CHANGE)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    r = fetch.run(force=True)
    if r is None:
        messages.info(request, "Забір уже йде — спробуйте за хвилину.")
    elif r.get("error"):
        messages.error(request, f"Не вдалося забрати з сайту: {r['error']}")
    else:
        messages.success(request, f"📥 З сайту: нових файлів {r['new']} (усього на сайті {r['site']})." +
                         (f" Пропущено: {r['skipped']}." if r.get("skipped") else ""))
    return redirect(_safe_next(request))


@staff_member_required
@never_cache
def entry_view(request, pk: int):
    """POST {cat: id | "" (без категорії) | "auto"} або {note} або {remember: name | iban} → JSON."""
    _need(request, CHANGE)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    dek = vault_mod.data_key(request)
    if dek is None:
        return JsonResponse({"ok": False, "message": "Розділ закрито — введіть пароль ключа."}, status=403)
    try:
        if "remember" in request.POST:
            rule = store.rule_from_entry(dek, pk, request.POST["remember"])
            if not rule:
                return JsonResponse({"ok": False, "message": "Спершу виберіть категорію."}, status=400)
            return JsonResponse({"ok": True, "message": f"📌 Правило: «{rule['has']}» → завжди так."})
        if "note" in request.POST:
            store.set_note(dek, pk, request.POST["note"])
            return JsonResponse({"ok": True})
        raw = request.POST.get("cat", "")
        value = "auto" if raw == "auto" else (int(raw) if raw.isdigit() else None)
        e = store.set_category(dek, pk, value)
    except ConfirmationEntry.DoesNotExist:
        return JsonResponse({"ok": False, "message": "Операцію не знайдено."}, status=404)
    except (ValueError, store.crypto.CryptoError):
        return JsonResponse({"ok": False, "message": "Не вдалося змінити."}, status=400)
    return JsonResponse({"ok": True, "cat": e.cat or "", "by": e.cat_by})


# ── аналіз ────────────────────────────────────────────────────────────────────

@staff_member_required
@never_cache
def analysis_view(request):
    _need(request)
    v = PaymentVault.get()
    not_ready = _not_ready(request, v)
    if not_ready:
        return not_ready
    dek = _open(request)
    if dek is None:
        return _page(request, "accounting/payments/unlock.html", {"v": v, "next": request.get_full_path()})
    entries = store.load(dek)
    start, end, preset = analysis.period(request.GET.get("p") or "this_year", request.GET.get("from"),
                                         request.GET.get("to"), entries=entries)
    cats = store.categories()
    who = (request.GET.get("who") or "").strip()[:120]
    s = analysis.summary(entries, cats, start, end, who=who)
    return _page(request, "accounting/payments/analysis.html", {
        "v": v, "s": s, "preset": preset, "chart_json": s["chart"], "page_title": "Аналіз оплат",
        "who_list": analysis.counterparties(entries, start, end),
        "flt": {"preset": preset, "start": start, "end": end, "who": who}}, dek)


# ── категорії й правила ────────────────────────────────────────────────────────

def _cat_from_post(request, cat=None):
    cat = cat or ConfirmationCategory()
    cat.name = (request.POST.get("name") or "").strip()[:80]
    cat.icon = (request.POST.get("icon") or "").strip()[:8]
    cat.kind = request.POST.get("kind") if request.POST.get("kind") in ConfirmationCategory.Kind.values else "expense"
    color = (request.POST.get("color") or "").strip()
    cat.color = color if len(color) == 7 and color.startswith("#") else ""
    try:
        cat.order = max(0, min(int(request.POST.get("order") or 100), 9999))
    except ValueError:
        cat.order = 100
    return cat


@staff_member_required
@never_cache
def rules_view(request):
    _need(request)
    v = PaymentVault.get()
    not_ready = _not_ready(request, v)
    if not_ready:
        return not_ready
    dek = _open(request)
    if dek is None:
        return _page(request, "accounting/payments/unlock.html", {"v": v, "next": request.get_full_path()})
    if request.method == "POST":
        _need(request, CHANGE)
        action = request.POST.get("action", "")
        rules = store.load_rules(dek)
        if action in ("add_cat", "save_cat"):
            cat = None
            if action == "save_cat":
                cat = ConfirmationCategory.objects.filter(pk=request.POST.get("pk")).first()
                if not cat:
                    return redirect("/accounting/payments/rules/")
            cat = _cat_from_post(request, cat)
            if not cat.name:
                messages.error(request, "Назва категорії порожня.")
            elif ConfirmationCategory.objects.filter(name=cat.name).exclude(pk=cat.pk).exists():
                messages.error(request, "Категорія з такою назвою вже є.")
            else:
                cat.save()
                store.recategorize(dek)
                messages.success(request, f"Збережено: {cat}.")
        elif action == "delete_cat":
            pk = request.POST.get("pk", "")
            if pk.isdigit():
                store.delete_category(dek, int(pk))
                messages.success(request, "Категорію видалено; її операції — знову за правилами.")
        elif action == "add_rule":
            cat = request.POST.get("cat", "")
            new = {"cat": int(cat) if cat.isdigit() else None, "field": request.POST.get("field", "text"),
                   "has": request.POST.get("has", ""), "dir": request.POST.get("dir", "any")}
            before = len(rules)
            pos = request.POST.get("position", "top")
            saved = store.save_rules(dek, [new] + rules if pos == "top" else rules + [new])
            if len(saved) == before:
                messages.error(request, "Правило не додано: виберіть категорію й напишіть, що шукати.")
            else:
                n = store.recategorize(dek)
                messages.success(request, f"Правило додано. Змінено категорію в операціях: {n}.")
        elif action in ("delete_rule", "up_rule", "down_rule"):
            i = request.POST.get("i", "")
            if i.isdigit() and int(i) < len(rules):
                i = int(i)
                if action == "delete_rule":
                    rules.pop(i)
                elif action == "up_rule" and i > 0:
                    rules[i - 1], rules[i] = rules[i], rules[i - 1]
                elif action == "down_rule" and i < len(rules) - 1:
                    rules[i + 1], rules[i] = rules[i], rules[i + 1]
                store.save_rules(dek, rules)
                n = store.recategorize(dek)
                messages.success(request, f"Правила збережено. Змінено категорію в операціях: {n}.")
        return redirect("/accounting/payments/rules/")
    cats = store.categories()
    entries = store.load(dek)
    counts = {}
    for e in entries:
        counts[e.cat] = counts.get(e.cat, 0) + 1
    rules = store.load_rules(dek)
    hits = {}
    for e in entries:
        if e.cat_by == store.RULE:
            _, i = store.match(e, rules, cats)
            if i is not None:
                hits[i] = hits.get(i, 0) + 1
    return _page(request, "accounting/payments/rules.html", {
        "v": v, "cats": list(cats.values()), "cat_map": cats, "counts": counts, "none_count": counts.get(None, 0),
        "rules": [dict(r, i=i, hits=hits.get(i, 0), cat_obj=cats.get(r.get("cat"))) for i, r in enumerate(rules)],
        "fields": store.FIELDS, "dirs": store.DIRECTIONS, "kinds": ConfirmationCategory.Kind.choices,
        "page_title": "Категорії й правила"}, dek)


# ── налаштування (адміністратор) ──────────────────────────────────────────────

@staff_member_required
@never_cache
def setup_view(request):
    if not is_minerva_admin(request.user):
        raise PermissionDenied
    v = PaymentVault.get()
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "gate":
                vault_mod.set_gate_password(request, request.POST.get("new1", ""), request.POST.get("new2", ""))
                messages.success(request, "🔐 Пароль бухгалтерії збережено.")
            elif action == "key":
                upload = request.FILES.get("key_file")
                text = upload.read(20000).decode("utf-8", "replace") if upload else request.POST.get("key_text", "")
                dek = vault_mod.install_key(request, text, request.POST.get("key_password", ""),
                                            request.POST.get("old_password", ""))
                store.ensure_defaults(dek)
                messages.success(request, "🔑 Ключ завантажено. Ключ даних бази закрито цим ключем.")
            elif action == "site":
                hook = request.POST.get("webhook", "")
                PaymentVault.objects.filter(pk=1).update(
                    webhook_id=int(hook) if hook.isdigit() and any(h.pk == int(hook) for h in fetch.site_hooks())
                    else None,
                    fetch_enabled=request.POST.get("fetch_enabled") == "1",
                    fetch_minutes=max(5, min(int(request.POST.get("fetch_minutes") or 30), 1440)),
                    unlock_minutes=max(5, min(int(request.POST.get("unlock_minutes") or 30), 480)))
                vault_mod._audit(request, "site", True)
                messages.success(request, "Збережено.")
        except vault_mod.VaultError as e:
            messages.error(request, str(e))
        except ValueError:
            messages.error(request, "Перевірте числа.")
        return redirect("/accounting/payments/setup/")
    return _page(request, "accounting/payments/setup.html", {"v": v, "page_title": "Налаштування підтверджень оплат",
                                                           "endpoint": fetch.endpoint(fetch.hook_for(v))
                                                           if fetch.hook_for(v) else ""},
                 vault_mod.data_key(request))

