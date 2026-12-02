"""📊 Статистика пошуку на сайті магазину (ShopSearchEvent, записує search_assist.record) — лише читання.

  stats(shop, days)        — сторінка «📊 Статистика пошуку» (admin/shop/shopsearchquery/stats.html): скільки шукали,
                             без результатів, з кабінету / гості, по днях, найчастіші запити, що не знаходять, мови,
                             хто шукав (покупці з кабінетом і анонімні гості дня — що шукали підряд);
  who_counts(shop_qs)      — {(магазин, запит): (покупців, гостей)} для колонки «Хто шукав» журналу запитів;
  customer_searches(c, n)  — останні пошуки покупця (блок «🔎 Що шукав на сайті» в його картці).
Покупець — лише той, хто увійшов у кабінет сайту; гість — денний відбиток без особи (див. ShopSearchEvent.visitor).
"""
from datetime import datetime, timedelta

from django.db.models import Count, Max, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

PERIODS = (1, 7, 30, 90, 365)
TOP = 25
QUERIES_PER_PERSON = 8


def _events(shop=None, days=30):
    from .models import ShopSearchEvent
    qs = ShopSearchEvent.objects.filter(created_at__gte=timezone.now() - timedelta(days=days))
    return qs.filter(shop=shop) if shop is not None else qs


def _queries(qs, limit=QUERIES_PER_PERSON) -> list:
    """Запити по черзі (новіші першими, без повторів підряд): [{query, results, at}]."""
    out = []
    for q, n, at in qs.order_by("-created_at").values_list("query", "results", "created_at")[:limit * 3]:
        if out and out[-1]["query"] == q:
            continue
        out.append({"query": q, "results": n, "at": at})
        if len(out) >= limit:
            break
    return out


def stats(shop, days=30) -> dict:
    from .models import ShopCustomer
    days = days if days in PERIODS else 30
    qs = _events(shop, days)
    guests_qs = qs.filter(customer=None).exclude(visitor="")
    total = qs.count()
    zero = qs.filter(results=0).count()
    logged = qs.exclude(customer=None).count()
    per_day = {r["d"]: r for r in qs.annotate(d=TruncDate("created_at")).values("d").annotate(
        n=Count("id"), z=Count("id", filter=Q(results=0)), acc=Count("id", filter=Q(customer__isnull=False)))}
    today = timezone.localdate()
    span = min(days, 92)
    days_rows = []
    for i in range(span - 1, -1, -1):
        d = today - timedelta(days=i)
        r = per_day.get(d) or {}
        days_rows.append({"d": d, "n": r.get("n", 0), "z": r.get("z", 0), "acc": r.get("acc", 0)})
    peak = max([r["n"] for r in days_rows] + [1])
    for r in days_rows:
        r["pct"] = round(r["n"] * 100 / peak)
    top = list(qs.values("query").annotate(
        n=Count("id"), z=Count("id", filter=Q(results=0)), accounts=Count("customer", distinct=True),
        guests=Count("visitor", distinct=True, filter=Q(customer=None) & ~Q(visitor="")),
        last=Max("created_at")).order_by("-n", "query")[:TOP])
    top_zero = list(qs.filter(results=0).values("query").annotate(
        n=Count("id"), last=Max("created_at")).order_by("-n", "-last")[:TOP])
    langs = list(qs.values("lang").annotate(n=Count("id")).order_by("-n"))
    people = []
    rows = (qs.exclude(customer=None).values("customer").annotate(n=Count("id"), z=Count("id", filter=Q(results=0)),
                                                                     last=Max("created_at")).order_by("-last")[:TOP])
    customers = {c.pk: c for c in ShopCustomer.objects.filter(pk__in=[r["customer"] for r in rows])
                 .select_related("crm_customer")}
    for r in rows:
        c = customers.get(r["customer"])
        if c is not None:
            people.append({**r, "c": c, "queries": _queries(qs.filter(customer=c))})
    visits = []
    for r in (guests_qs.annotate(d=TruncDate("created_at")).values("visitor", "d")
              .annotate(n=Count("id"), z=Count("id", filter=Q(results=0)), last=Max("created_at"))
              .order_by("-last")[:TOP]):
        start = timezone.make_aware(datetime.combine(r["d"], datetime.min.time()))
        visits.append({**r, "queries": _queries(guests_qs.filter(visitor=r["visitor"], created_at__gte=start,
                                                                  created_at__lt=start + timedelta(days=1)))})
    guest_visits = guests_qs.annotate(d=TruncDate("created_at")).values("visitor", "d").distinct().count()
    return {"days": days, "periods": PERIODS, "total": total, "zero": zero, "logged": logged,
            "guests": total - logged, "zero_pct": round(zero * 100 / total) if total else 0,
            "logged_pct": round(logged * 100 / total) if total else 0,
            "accounts": qs.exclude(customer=None).values("customer").distinct().count(),
            "guest_visits": guest_visits, "queries": qs.values("query").distinct().count(),
            "per_day": days_rows, "top": top, "top_zero": top_zero, "langs": langs, "people": people,
            "visits": visits}


def who_counts(pairs) -> dict:
    """{(shop_id, query): (покупців, гостей дня)} за весь час зберігання — для колонки журналу запитів."""
    from .models import ShopSearchEvent
    pairs = list(pairs)
    if not pairs:
        return {}
    cond = Q()
    for shop_id, query in pairs:
        cond |= Q(shop_id=shop_id, query=query)
    out = {}
    for r in (ShopSearchEvent.objects.filter(cond).values("shop_id", "query")
              .annotate(acc=Count("customer", distinct=True),
                        guests=Count("visitor", distinct=True, filter=Q(customer=None) & ~Q(visitor="")))):
        out[(r["shop_id"], r["query"])] = (r["acc"], r["guests"])
    return out


def customer_searches(customer, limit=30) -> list:
    return list(customer.search_events.order_by("-created_at").values("query", "results", "lang", "created_at")[:limit])
