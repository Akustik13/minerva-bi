"""email_assistant/views.py — Email клієнт інтерфейс."""
import json
import logging
import re
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone

from email_assistant.followups import DAYS as _FU_DAYS, DEFAULT_DAYS as _FU_DEFAULT_DAYS, stored as _fu_stored
from email_assistant.importance import folder_q as _imp_folder_q
from email_assistant.sync import set_read

logger = logging.getLogger('email_assistant')


def _imap_bg(account_pk: int, imap_folder: str, uid: int, action: str):
    """Run an IMAP flag/move operation in a background daemon thread."""
    import threading

    def _run():
        try:
            from django.db import close_old_connections
            close_old_connections()
            from email_assistant.models import EmailAccount
            from email_assistant.imap_client import IMAPClient
            acc = EmailAccount.objects.get(pk=account_pk)
            with IMAPClient(acc) as imap:
                if action == 'seen':
                    imap.mark_seen(imap_folder, uid)
                elif action == 'unseen':
                    imap.mark_unseen(imap_folder, uid)
                elif action == 'spam':
                    imap.move_to_spam(imap_folder, uid)
                elif action == 'trash':
                    imap.move_to_trash(imap_folder, uid)
        except Exception as ex:
            logger.warning('_imap_bg %s uid=%s: %s', action, uid, ex)

    threading.Thread(target=_run, daemon=True).start()


def _imap_bg_many(account, items, action: str):
    """Перемістити кілька листів [(папка, uid)] у Кошик/Спам на сервері — одне підключення, у фоні."""
    items = [(f, u) for f, u in items if f and u]
    if not items:
        return

    def _run():
        from email_assistant.imap_client import IMAPClient
        try:
            with IMAPClient(account) as imap:
                for folder, uid in items:
                    if action == 'trash':
                        imap.move_to_trash(folder, uid)
                    elif action == 'spam':
                        imap.move_to_spam(folder, uid)
        except Exception as ex:
            logger.warning('_imap_bg_many %s %s: %s', action, items[:3], ex)

    from email_assistant.sync import _start_background
    _start_background(_run)


def _get_account(request):
    from email_assistant.models import EmailAccount
    return (EmailAccount.objects
            .filter(user=request.user, is_active=True)
            .order_by('-is_primary').first())


def _ctx(request, ctx: dict) -> dict:
    """Inject is_nav_sidebar_enabled based on user's EmailSettings. У програмі «Пошта Minerva» для Windows
    (email_assistant/desktop.py) — лише пошта: без бокового меню адмінки."""
    from email_assistant import desktop
    from email_assistant.models import EmailSettings
    in_app = desktop.is_app(request)
    ctx['mv_mail_app'] = in_app
    ctx['is_nav_sidebar_enabled'] = False if in_app else EmailSettings.get_for_user(request.user).show_admin_sidebar
    ctx.update(_rag_flags(request.user))
    return ctx


def _rag_flags(user=None) -> dict:
    """Що з бази знань показувати в пошті: пошук RAG — лише якщо налаштований і людина має право «🔎 Пошук у базі
    знань» (rag_assistant/access.py); «🔒 Приватне» — якщо на цьому сервері є база знань (MINERVA_INSTANCE_ID),
    щоб приватні гілки можна було позначити до пілоту."""
    try:
        from rag_assistant import retrieval
        from rag_assistant.knowledge import instance_id
        rag = retrieval.available_for(user) if user is not None else retrieval.available()
        return {'rag_available': rag, 'knowledge_available': bool(instance_id())}
    except Exception as e:  # noqa: BLE001 — пошта працює й без бази знань
        logger.warning('rag flags: %s', e)
        return {'rag_available': False, 'knowledge_available': False}


def _get_signature(account) -> str:
    """Return rendered HTML signature for an account (account-level > UserProfile)."""
    try:
        sig = (account.signature or '').strip()
        if not sig:
            sig = (account.user.profile.smtp_signature or '').strip()
        if sig:
            name = (account.user.get_full_name() or account.display_name or account.user.username)
            sig = sig.replace('{name}', name)
        return sig
    except Exception:
        return ''


def _crm_contacts(user=None) -> list:
    """Merge CRM customers + user's EmailContact address book."""
    contacts = {}
    try:
        from crm.models import Customer
        for c in Customer.objects.exclude(email='').values('email', 'name')[:300]:
            contacts[c['email'].lower()] = {
                'email': c['email'], 'name': c['name'] or c['email']}
    except Exception:
        pass
    if user and user.is_authenticated:
        try:
            from email_assistant.models import EmailContact
            for ec in EmailContact.objects.filter(user=user).values('email', 'name')[:300]:
                key = ec['email'].lower()
                if key not in contacts:
                    contacts[key] = {'email': ec['email'], 'name': ec['name'] or ec['email']}
        except Exception:
            pass
    return list(contacts.values())


def _save_contacts(user, recipients: list):
    """Upsert EmailContact for every successfully used recipient address."""
    from email_assistant.models import EmailContact
    for raw in recipients:
        raw = (raw or '').strip()
        if not raw or '@' not in raw:
            continue
        name, email = '', raw
        if '<' in raw and '>' in raw:
            name  = raw.split('<')[0].strip().strip('"\'')
            email = raw.split('<')[1].rstrip('>')
        email = email.lower().strip()
        if not email:
            continue
        try:
            obj, created = EmailContact.objects.get_or_create(
                user=user, email=email, defaults={'name': name})
            if not created:
                if name and not obj.name:
                    obj.name = name
                obj.use_count += 1
                obj.save(update_fields=['use_count', 'name', 'last_used_at'])
        except Exception:
            pass


_STANDARD_FOLDERS = {'inbox', 'sent', 'drafts', 'starred', 'spam', 'archived', 'trash'}
DRAFTS_FOLDER = 'drafts'   # «📝 Чернетки» — не листи, а EmailDraft (drafts.py)


def _page_range(page, total_pages):
    """Return list of page numbers/None (None = ellipsis) for smart pagination."""
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages = []
    shown = set()

    def add(p):
        if 1 <= p <= total_pages and p not in shown:
            pages.append(p)
            shown.add(p)

    for p in [1, 2]:
        add(p)
    if page - 2 > 3:
        pages.append(None)  # ellipsis
    for p in range(max(1, page - 1), min(total_pages, page + 1) + 1):
        add(p)
    if page + 2 < total_pages - 1:
        pages.append(None)  # ellipsis
    for p in [total_pages - 1, total_pages]:
        add(p)
    return pages


ALL_FOLDERS = '__all__'


EML_FOLDER_PREFIX = 'eml:'   # імпортовані .eml (без UID) — кожен зі своєю «папкою», показуються у Вхідних


def _inbox_q(account):
    """Листи «Вхідних»: папка INBOX, старі листи без папки, імпортовані .eml і листи попереднього сервера."""
    from email_assistant.sync import inbox_q
    return inbox_q(account)


def _build_qs(account, folder, q=''):
    from email_assistant.models import EmailMessage, EmailThread

    if folder == 'spam':
        qs = EmailMessage.objects.filter(account=account, is_spam=True, is_deleted=False)
    elif folder == 'starred':   # ⭐ зірочка й ❗ / ‼️ (email_assistant/importance.py)
        from email_assistant.importance import folder_q
        qs = EmailMessage.objects.filter(folder_q(), account=account, is_deleted=False)
    elif folder == 'archived':
        archived_ids = EmailThread.objects.filter(
            account=account, is_archived=True
        ).values_list('id', flat=True)
        qs = EmailMessage.objects.filter(
            account=account, thread_id__in=archived_ids, is_deleted=False
        )
    elif folder == 'inbox':
        from django.db.models import Q
        archived_ids = EmailThread.objects.filter(
            account=account, is_archived=True
        ).values_list('id', flat=True)
        qs = EmailMessage.objects.filter(
            account=account, folder='inbox', is_deleted=False
        ).filter(_inbox_q(account)).exclude(thread_id__in=archived_ids)
    elif folder == ALL_FOLDERS:
        # Пошук/фільтр по всіх папках: усе, крім Спаму, Кошика й видаленого
        qs = EmailMessage.objects.filter(account=account, is_deleted=False, is_spam=False).exclude(
            folder__in=[EmailMessage.FOLDER_TRASH, EmailMessage.FOLDER_SPAM])
    elif folder not in _STANDARD_FOLDERS:
        # Custom IMAP folder (e.g. "Meine Order")
        qs = EmailMessage.objects.filter(
            account=account, imap_folder_name=folder, is_deleted=False
        )
    else:
        qs = EmailMessage.objects.filter(
            account=account, folder=folder, is_deleted=False
        )

    if q:
        from django.db.models import Q
        qs = qs.filter(
            Q(subject__icontains=q) |
            Q(from_email__icontains=q) |
            Q(from_name__icontains=q) |
            Q(to_emails__icontains=q) |
            Q(body_text__icontains=q)
        )

    return qs.order_by('-sent_at')


def _parse_mail_filter(request):
    """(категорія, клієнт) з ?cat=…&customer=<pk>."""
    from crm.models import Customer
    from email_assistant.models import EmailMessage

    cat = request.GET.get('cat', '')
    if cat not in dict(EmailMessage.CATEGORY_CHOICES):
        cat = ''
    customer = None
    if str(request.GET.get('customer', '')).isdigit():
        customer = Customer.objects.filter(pk=int(request.GET['customer'])).first()
    return cat, customer


NO_CATEGORY = 'none'   # ?wcat=0 — листи без своєї категорії


def _parse_work_filter(request):
    """Своя категорія з ?wcat=<pk>; ?wcat=0 — листи без своєї категорії (NO_CATEGORY)."""
    value = str(request.GET.get('wcat', ''))
    if value == '0':
        return NO_CATEGORY
    if not value.isdigit():
        return None
    from email_assistant.models import MailCategory
    return MailCategory.objects.filter(pk=int(value)).first()


def _nav_projects(account, limit=15):
    """Ліва колонка «📁 Проєкти»: відкриті проєкти з листами цієї скриньки, свіжі зверху."""
    from django.db.models import Count, Max
    from projects.models import Project, ProjectLink
    return list(ProjectLink.objects.filter(status=ProjectLink.CONFIRMED, thread__account=account,
                                           project__status__in=Project.OPEN_STATUSES)
                .values('project_id', 'project__code', 'project__name', 'project__icon', 'project__short_name')
                .annotate(n=Count('thread__messages', distinct=True), last=Max('thread__last_message_at'))
                .order_by('-last')[:limit])


def _mail_time_url() -> str:
    """«✉️ Час на пошту» (worktime) — для «⏱ Занести в askDANTE» з меню проєкту; без worktime — ''."""
    from django.urls import NoReverseMatch, reverse
    try:
        return reverse('admin:worktime_workday_mailtime')
    except NoReverseMatch:
        return ''


def _parse_project_filter(request):
    """Проєкт з ?project=<pk> (листи всіх підтверджених гілок проєкту)."""
    if not str(request.GET.get('project', '')).isdigit():
        return None
    from projects.models import Project
    return Project.objects.filter(pk=int(request.GET['project'])).first()


def _attach_project_tags(emails):
    """📁 мітки в рядку: підтверджені проєкти гілки."""
    from projects.services import tags_for_threads
    tags = tags_for_threads({m.thread_id for m in emails if m.thread_id})
    for m in emails:
        m.project_tags = tags.get(m.thread_id, [])


def _attach_work_cats(emails):
    """🏷 мітки в рядку: усі свої категорії листа, основна першою (data-wcats — для меню «Віднести до категорії»)."""
    from email_assistant.models import EmailMessage
    through = EmailMessage.work_categories.through
    by_msg = {}
    for row in (through.objects.filter(emailmessage_id__in=[m.pk for m in emails])
                .select_related('mailcategory').order_by('mailcategory__order', 'mailcategory__name')):
        by_msg.setdefault(row.emailmessage_id, []).append(row.mailcategory)
    for m in emails:
        cats = by_msg.get(m.pk, [])
        if m.work_category_id and all(c.pk != m.work_category_id for c in cats):
            cats = [m.work_category] + cats
        cats.sort(key=lambda c: c.pk != m.work_category_id)
        m.wcats = cats
        m.wcat_ids = ','.join(str(c.pk) for c in cats)


def _attach_quote_tags(emails):
    """📝 мітка в рядку: лист схожий на запит пропозиції (offers/detection.py), рішення ще немає."""
    from offers.detection import tags_for_messages
    tagged = tags_for_messages([m.pk for m in emails])
    for m in emails:
        m.quote_request_tag = m.pk in tagged


def _attach_kb_tags(emails):
    """🧠 у рядку: лист уже в базі знань RAG (in), передано й чекає RAG (wait), RAG не обробив (fail).
    Без позначки — не передано (чому — у прев'ю). Лише коли на сервері є база знань."""
    if not _rag_flags().get('knowledge_available'):
        return
    try:
        from rag_assistant.knowledge import tags_for
        tags = tags_for([m.pk for m in emails])
    except Exception as e:  # noqa: BLE001 — список листів не ламається через базу знань
        logger.warning('kb tags: %s', e)
        return
    for m in emails:
        m.kb_tag = tags.get(m.pk, '')


# «👤 Клієнт CRM з листа» — поля форми нового клієнта (crm_link.customer_draft)
CUSTOMER_FORM_FIELDS = [('name', 'Ім\'я'), ('company', 'Компанія'), ('email', 'Email'), ('phone', 'Телефон'),
                        ('addr_street', 'Вулиця, будинок'), ('addr_zip', 'Індекс'), ('addr_city', 'Місто'),
                        ('country', 'Країна (ISO 2, напр. UA)')]


def _quote_messages(account, with_done=False):
    """Листи скриньки з відкритим запитом пропозиції — для фільтра «📝 Запити пропозицій»;
    with_done — ще й оброблені (Angebot уже створено)."""
    from offers.models import QuoteRequest
    statuses = (QuoteRequest.NEW, QuoteRequest.DONE, QuoteRequest.ANSWERED) if with_done else (QuoteRequest.NEW,)
    return QuoteRequest.objects.filter(status__in=statuses, message__account=account).values('message_id')


def _category_counts(qs, with_no_category=False):
    """[(ключ, назва, листів, непрочитаних)] і клієнти з листами — для меню фільтра (усі папки).
    with_no_category — третім ще й скільки листів без своєї категорії (той самий прохід по листах)."""
    from django.db.models import Count, Q
    from email_assistant.models import EmailMessage

    base = qs.order_by()
    counts = {r['category']: r for r in base.values('category').annotate(
        n=Count('id'), unread=Count('id', filter=Q(is_read=False)),
        no_wc=Count('id', filter=Q(work_category=None)))}
    categories = [(key, label, counts.get(key, {}).get('n', 0), counts.get(key, {}).get('unread', 0))
                  for key, label in EmailMessage.CATEGORY_CHOICES]
    no_category = sum(r['no_wc'] for r in counts.values())
    customers = [
        {'id': r['thread__crm_customer'], 'name': r['thread__crm_customer__name'],
         'email': r['thread__crm_customer__email'], 'n': r['n'], 'unread': r['unread']}
        for r in (base.exclude(thread__crm_customer=None)
                  .values('thread__crm_customer', 'thread__crm_customer__name', 'thread__crm_customer__email')
                  .annotate(n=Count('id'), unread=Count('id', filter=Q(is_read=False)))
                  .order_by('-unread', '-n')[:1000])
    ]
    if with_no_category:
        return categories, customers, no_category
    return categories, customers


def _unread_counts(account) -> dict:
    """Непрочитані для лічильників папок — одним проходом по листах скриньки (раніше три окремі): Вхідні (як
    _build_qs 'inbox': без архівних гілок), ⭐ Важливі (зірочка або ❗ / ‼️), Спам."""
    from django.db.models import Count, Q
    from email_assistant.models import EmailMessage, EmailThread
    archived = EmailThread.objects.filter(account=account, is_archived=True).values('id')
    unread = Q(is_read=False)
    return EmailMessage.objects.filter(account=account, is_deleted=False).aggregate(
        inbox=Count('id', filter=unread & Q(folder='inbox') & _inbox_q(account) & ~Q(thread_id__in=archived)),
        starred=Count('id', filter=unread & _imp_folder_q()),
        spam=Count('id', filter=unread & Q(is_spam=True)),
    )


def _quote_counts(counts_qs) -> tuple:
    """(відкриті запити пропозицій, оброблені — з Angebot / відповів колега) серед листів counts_qs — один запит."""
    from django.db.models import Count, Q
    from offers.models import QuoteRequest
    row = (counts_qs.order_by()
           .filter(quote_request__status__in=(QuoteRequest.NEW, QuoteRequest.DONE, QuoteRequest.ANSWERED))
           .aggregate(new=Count('id', filter=Q(quote_request__status=QuoteRequest.NEW)), all=Count('id')))
    return row['new'], row['all'] - row['new']


CATEGORY_ICONS = ['🏷', '🟥', '🟧', '🟨', '🟩', '🟦', '🟪', '⬛', '⭐', '🛒', '📦', '🚚', '✈️', '🛃', '🧾', '💳', '💶', '🏭', '🔌', '📡', '📶', '🔋', '🛠️', '🧪', '📐', '🖥️', '📱', '🎛️', '🧲', '🏢', '👥', '🤝', '✉️', '🌐', '📢', '⚙️', '💡', '📄', '🗂️', '⚖️', '🎓', '🔔', '🧩', '🚀']   # палітра «Значок» своєї категорії (або будь-який емодзі)
CUSTOMER_SOURCE_CHIPS = 4   # джерел-перемикачів над «👤 Клієнти», решта — «інші»


def _customer_sources(customers) -> list:
    """Джерела замовлень клієнтів зі списку (як crm_link.customer_orders: ключ CRM або email) → c['src'];
    перемикачі над «👤 Клієнти»: [{key, label, n}] — найчастіші джерела + «інші» (без замовлень цих джерел)."""
    from collections import Counter, defaultdict
    from django.db.models import Q
    from crm.models import Customer
    from sales.models import SalesOrder, SalesSource
    ids = [c['id'] for c in customers]
    if not ids:
        return []
    by_key, by_mail = {}, {}
    for pk, key, mail in Customer.objects.filter(pk__in=ids).values_list('pk', 'external_key', 'email'):
        if key:
            by_key[key] = pk
        if mail:
            by_mail[mail.lower()] = pk
    src = defaultdict(set)
    for key, mail, source in (SalesOrder.objects.filter(Q(customer_key__in=list(by_key)) | Q(email__in=list(by_mail)))
                              .exclude(source='').values_list('customer_key', 'email', 'source').distinct()):
        pk = by_key.get(key) or by_mail.get((mail or '').lower())
        if pk:
            src[pk].add(source)
    used = Counter()
    for c in customers:
        c['src'] = sorted(src.get(c['id'], ()))
        used.update(c['src'])
    if not used:
        return []
    names = dict(SalesSource.objects.values_list('slug', 'name'))
    top = [s for s, _n in used.most_common(CUSTOMER_SOURCE_CHIPS)]
    chips = [{'key': s, 'label': names.get(s) or s, 'n': used[s]} for s in top]
    chips.append({'key': 'other', 'label': 'інші', 'n': sum(1 for c in customers if not set(c['src']) & set(top))})
    return chips


def _attach_folder_tags(account, emails):
    """У пошуку по всіх папках — де лежить лист."""
    from email_assistant.imap_client import decode_mutf7
    from email_assistant.sync import is_local_folder
    inbox = (account.imap_folder_inbox or 'INBOX').lower()
    for m in emails:
        if m.folder == 'sent':
            m.folder_tag = '📤 Надіслані'
        elif m.imap_folder_name and m.imap_folder_name.lower() != inbox and not is_local_folder(m.imap_folder_name):
            m.folder_tag = '📁 ' + decode_mutf7(m.imap_folder_name).replace('.', '/').rsplit('/', 1)[-1]
        else:
            m.folder_tag = '📥 Вхідні'


def _attach_trash_tags(account, emails):
    """У Кошику — куди «↩ Відновити» поверне лист."""
    from email_assistant.sync import trash_origin
    labels = {key: f'{icon} {label}' for key, label, icon in FOLDERS}
    for m in emails:
        m.folder_tag = '↩ ' + labels.get(trash_origin(account, m), '📥 Вхідні')


def _group_by_thread(qs):
    """Залишити по одному листу на гілку — найновіший серед листів поточного списку."""
    from django.db.models import OuterRef, Q, Subquery
    latest = qs.filter(thread_id=OuterRef('thread_id')).order_by('-sent_at', '-pk').values('pk')[:1]
    return qs.filter(Q(thread__isnull=True) | Q(pk=Subquery(latest)))


def _attach_crm_customers(emails):
    """Клієнт для мітки в рядку: клієнт гілки, інакше — з події CRM-хронології цього листа."""
    from crm.models import CustomerTimeline
    missing = [m.pk for m in emails if not (m.thread_id and m.thread.crm_customer_id)]
    by_message = {}
    if missing:
        for ev in CustomerTimeline.objects.filter(email_message_id__in=missing).select_related('customer'):
            by_message.setdefault(ev.email_message_id, ev.customer)
    for m in emails:
        m.crm_customer_tag = (m.thread.crm_customer if m.thread_id and m.thread.crm_customer_id
                              else by_message.get(m.pk))


def _attach_contacts(emails):
    """Співрозмовник рядка (для «Віднести до категорії» в меню правого кліку)."""
    from email_assistant.categorize import counterparts
    from email_assistant.crm_link import own_addresses
    own = own_addresses()
    for m in emails:
        contacts = counterparts(m, own)
        m.contact = contacts[0] if contacts else ''


def _attach_thread_stats(emails):
    """Скільки листів у гілці (усі, як у прев'ю: і Вхідні, і Надіслані), скільки непрочитаних, їхні pk."""
    from collections import defaultdict
    from email_assistant.models import EmailMessage
    thread_ids = {m.thread_id for m in emails if m.thread_id}
    pks, unread = defaultdict(list), defaultdict(int)
    for tid, pk, is_read in (EmailMessage.objects
                             .filter(thread_id__in=thread_ids, is_deleted=False)
                             .values_list('thread_id', 'pk', 'is_read')):
        pks[tid].append(pk)
        if not is_read:
            unread[tid] += 1
    for m in emails:
        if m.thread_id in pks:
            m.thread_total = len(pks[m.thread_id])
            m.thread_unread = unread[m.thread_id]
            m.thread_pks = ','.join(map(str, pks[m.thread_id]))


def _filter_qs(cat, customer, project=None, quote=False, wcat=None, fu=False, unread=False) -> str:
    from urllib.parse import urlencode
    params = {}
    if unread:
        params['unread'] = 1
    if cat:
        params['cat'] = cat
    if wcat:
        params['wcat'] = 0 if wcat == NO_CATEGORY else wcat.pk
    if customer:
        params['customer'] = customer.pk
    if project:
        params['project'] = project.pk
    if quote:
        params['quote'] = 1
    if fu:
        params['fu'] = 1
    return ('&' + urlencode(params)) if params else ''


def filter_messages(qs, account, *, cat='', work=None, customer=None, project=None, quote=False, quote_all=False,
                    fu=False):
    """Фільтри лівої колонки поверх _build_qs: тип співрозмовника, своя категорія (NO_CATEGORY — без своєї), клієнт
    CRM, проєкт, запити пропозицій (quote_all — ще й оброблені), «⏰ Чекаю реакції». Ті самі для скриньки й для
    📱 додатка «Minerva Пошта» (mail_app.messages)."""
    from email_assistant.models import EmailMessage
    if cat:
        qs = qs.filter(category=cat)
    if work == NO_CATEGORY:
        qs = qs.filter(work_category=None)
    elif work:   # лист у кількох категоріях — у кожній
        from email_assistant.work_categories import in_category
        qs = qs.filter(in_category([work.pk]))
    if customer:
        from django.db.models import Q
        qs = qs.filter(pk__in=EmailMessage.objects.filter(
            Q(thread__crm_customer_id=customer.pk) | Q(crm_events__customer_id=customer.pk)).values('pk'))
    if project:
        from projects.services import project_messages
        qs = qs.filter(pk__in=project_messages(project).values('pk'))
    if quote:
        qs = qs.filter(pk__in=_quote_messages(account, with_done=quote_all))
    if fu:
        from email_assistant import followups
        qs = qs.filter(pk__in=followups.message_pks(account))
    return qs


def _list_filters(request) -> dict:
    """Фільтри лівої колонки з адреси списку (?cat= &customer= &wcat= &project= &quote= &fu=)."""
    cat, customer = _parse_mail_filter(request)
    return {'cat': cat, 'customer': customer, 'work': _parse_work_filter(request),
            'project': _parse_project_filter(request),
            'quote': request.GET.get('quote') in ('1', 'all'),   # all — ще й оброблені (з Angebot)
            'quote_all': request.GET.get('quote') == 'all',
            'fu': request.GET.get('fu') == '1'}   # ⏰ надіслані листи, що чекають реакції (followups.py)


def _has_filter(filters) -> bool:
    return bool(filters['cat'] or filters['work'] or filters['customer'] or filters['project']
                or filters['quote'] or filters['fu'])


def _is_drafts_view(folder, filters) -> bool:
    """«📝 Чернетки»: список чернеток замість листів (пошук — по чернетках); фільтр лівої колонки — знову листи."""
    return folder == DRAFTS_FOLDER and not _has_filter(filters)


def _searches_all(folder, q, filters) -> bool:
    """Пошук і фільтри «Категорія / Клієнт / Проєкт / Запити» діють по всіх папках (у Спамі й Кошику — лише в них)."""
    return bool(q or _has_filter(filters)) and folder not in ('spam', 'trash') \
        and not _is_drafts_view(folder, filters)


def _list_qs(account, folder, q, filters):
    """Листи списку скриньки — папка, пошук і фільтри лівої колонки (без групування й «● непрочитаних»).
    Те саме для сторінки (inbox_view) і для «✓ Позначити всі прочитаними» (read_all_view)."""
    qs = _build_qs(account, ALL_FOLDERS if _searches_all(folder, q, filters) else folder, q)
    return filter_messages(qs, account, cat=filters['cat'], work=filters['work'], customer=filters['customer'],
                           project=filters['project'], quote=filters['quote'], quote_all=filters['quote_all'],
                           fu=filters['fu'])


def _unread_summary(unread_qs) -> dict:
    """Скільки непрочитаних у списку і скільки з них — листи попереднього сервера (після переїзду скриньки:
    `old:<pk>`, без UID). Їх «прочитано» новий сервер уже не оновлює — лишаються непрочитаними, доки їх не
    позначить людина (server_move.py)."""
    from email_assistant.sync import OLD_PREFIX
    return {'n': unread_qs.count(), 'old': unread_qs.filter(imap_folder_name__startswith=OLD_PREFIX).count()}


READ_ALL_CHUNK = 1000   # «✓ Позначити всі прочитаними» — пачками (sync.set_read читає листи в пам'ять)


def _open_projects():
    from projects.models import Project
    return list(Project.objects.filter(status__in=Project.OPEN_STATUSES).order_by('-updated_at')[:200])


LIST_DEFER = ('body_text', 'body_html', 'ai_summary', 'ai_reply_draft', 'ai_translated')   # рядок списку їх не показує
BODY_HEAD = 300   # символів тексту для рядка списку (шаблон обрізає до 220)

FOLDERS = [
    ('inbox',    'Вхідні',    '📥'),
    ('sent',     'Надіслані', '📤'),
    ('drafts',   'Чернетки',  '📝'),
    ('starred',  'Важливі',   '⭐'),
    ('spam',     'Спам',      '🚫'),
    ('archived', 'Архів',     '📦'),
    ('trash',    'Кошик',     '🗑️'),
]


@staff_member_required
def inbox_view(request):
    from email_assistant.models import EmailMessage

    account = _get_account(request)
    if not account:
        return render(request, 'email_assistant/no_account.html', _ctx(request, {'title': 'Email Асистент'}))

    folder   = request.GET.get('folder', 'inbox')
    q        = request.GET.get('q', '').strip()
    # /email/?msg=<pk> (посилання «✉️ лист» з усієї Minerva) — одразу відкрити цей лист; чужий / видалений — -1.
    # &solo=1 — «↗ Окремо»: лише цей лист (вся гілка) на всю ширину, з тими самими кнопками, AI і RAG, що в прев'ю
    open_msg, open_thread, solo_subject = 0, 0, ''
    if str(request.GET.get('msg', '')).isdigit():
        opened = EmailMessage.objects.filter(pk=int(request.GET['msg']), account=account) \
            .values('pk', 'thread_id', 'subject').first()
        open_msg = opened['pk'] if opened else -1
        if opened:
            open_thread, solo_subject = opened['thread_id'] or 0, opened['subject'] or ''
    solo = open_msg > 0 and request.GET.get('solo') == '1'
    page     = max(1, int(request.GET.get('page', 1)))
    per_page = 30

    filters = _list_filters(request)
    cat_filter, customer_filter = filters['cat'], filters['customer']
    work_filter, project_filter = filters['work'], filters['project']
    quote_filter, quote_all, fu_filter = filters['quote'], filters['quote_all'], filters['fu']
    # «● Тільки непрочитані» — на сервері: усі непрочитані папки / фільтра, а не лише ті 30 листів, що на сторінці
    # (раніше кнопка ховала прочитані рядки сторінки — лічильник «110», а список порожній)
    unread_only = request.GET.get('unread') == '1'
    drafts_view = _is_drafts_view(folder, filters)
    search_all = _searches_all(folder, q, filters)
    counts_qs = (_build_qs(account, folder, q) if folder in ('spam', 'trash')
                 else _build_qs(account, ALL_FOLDERS, '' if drafts_view else q))
    categories, mail_customers, no_category_count = _category_counts(counts_qs, with_no_category=True)
    from email_assistant.work_categories import counts as _work_counts
    work_categories = _work_counts(counts_qs)
    from email_assistant import nav_prefs
    from email_assistant.models import EmailSettings as _ES
    _es = _ES.get_for_user(request.user)
    hidden_wcats = set(_es.hidden_work_categories or [])
    # ⭐ обране зверху, решта — за вибраним порядком (вживання / листів / назва); так само в «Віднести до категорії»
    work_categories = nav_prefs.ordered(work_categories, _es, lambda r: f'wc:{r[0].pk}', n_of=lambda r: r[1],
                                        name_of=lambda r: r[0].name)
    categories = nav_prefs.ordered(categories, _es, lambda r: f'kind:{r[0]}', n_of=lambda r: r[2],
                                   name_of=lambda r: r[1])
    ctx_hidden = nav_prefs.ctx_hidden(_es)
    from email_assistant import layout as _layout
    mail_layout = _layout.get(_es)
    qs = _list_qs(account, folder, q, filters)
    read_all = None
    if unread_only:
        qs = qs.filter(is_read=False)
        if not drafts_view:   # «✓ Позначити всі прочитаними» над списком (read_all_view) — листів, не гілок
            read_all = _unread_summary(qs)
    quote_count, quote_done_count = _quote_counts(counts_qs)
    from email_assistant import followups as _followups
    # «Групувати по гілці» (⎘, cookie): один рядок на гілку — її найновіший лист у цьому списку
    grouped = request.COOKIES.get('em_group') == '1'
    if grouped:
        qs = _group_by_thread(qs)
    from email_assistant import drafts as _drafts
    drafts = []
    if drafts_view:
        qs = qs.none()
        try:   # чернетки агента побачили — «🤖 Доручення агента» в меню більше не пульсує (agent/badges.py)
            from agent import badges as _agent_badges
            _agent_badges.mark_seen(request.user, 'drafts')
        except ImportError:
            pass
        dqs = _drafts.for_account(account, q)
        total = dqs.count()
        start = (page - 1) * per_page
        drafts = list(dqs[start:start + per_page])
        for d in drafts:
            d.preview = _drafts.preview(d)
            d.n_attachments = len(d.attachments or [])
        _attach_agent_drafts(account, drafts)
    else:
        total = qs.count()
        start = (page - 1) * per_page
    # rename key to `emails` to avoid shadowing Django messages framework
    # тіла листів у списку не потрібні — лише початок тексту для рядка (body_head; truncatechars:220 дає те саме),
    # HTML і AI-тексти 30 листів не читаються з бази
    from django.db.models.functions import Substr
    emails = list(qs.select_related('thread', 'thread__crm_customer', 'work_category')
                  .defer(*LIST_DEFER).annotate(body_head=Substr('body_text', 1, BODY_HEAD))[start:start + per_page])
    if grouped:
        _attach_thread_stats(emails)
    _attach_crm_customers(emails)
    _attach_contacts(emails)
    _attach_project_tags(emails)
    _attach_work_cats(emails)
    _attach_quote_tags(emails)
    _followups.attach(emails)   # ⏰ / 📬 / ⚠️ на надісланих листах
    _attach_agent_marks(account, emails)
    _attach_importance(emails)
    _attach_kb_tags(emails)
    _attach_logos(emails)
    _attach_chips(emails)
    if search_all:
        _attach_folder_tags(account, emails)
    elif folder == 'trash':
        _attach_trash_tags(account, emails)

    _unread = _unread_counts(account)   # Вхідні, Важливі, Спам — одним проходом
    unread_inbox = _unread['inbox']
    unread_counts = {
        'inbox':    unread_inbox,
        'starred':  _unread['starred'],
        'spam':     _unread['spam'],
        'sent':     0,
        'archived': 0,
        'trash':    0,
    }
    unread_count = unread_inbox  # backwards-compat for template

    from email_assistant import logos
    from email_assistant.imap_client import decode_mutf7
    from email_assistant.models import EmailSettings
    return render(request, 'email_assistant/inbox.html', _ctx(request, {
        'title':                 'Email Асистент',
        'account':               account,
        'open_msg':              open_msg,
        'open_thread':           open_thread if solo else 0,
        'solo':                  solo,
        'solo_subject':          solo_subject,
        'latest_pk':             _latest_pk(account),
        'email_settings':        EmailSettings.get_for_user(request.user),
        'ctx_hidden':            ctx_hidden,
        'mail_layout':           mail_layout,
        'layout_classes':        _layout.classes(mail_layout),
        'layout_data':           {'values': mail_layout, 'preset': _layout.preset_of(mail_layout),
                                  'presets': _layout.presets(), 'options': _layout.OPTIONS},
        'sender_icons':          logos.STANDARD_ICONS,
        'sender_colors':         logos.STANDARD_COLORS,
        'ai_model_choices':      EmailSettings.AI_MODEL_CHOICES,
        'rag_mode_choices':      EmailSettings.RAG_MODE_CHOICES,
        'docs_choices':          EmailSettings.DOCS_CHOICES,
        'folder_label':          decode_mutf7(folder),
        'cat_filter':            cat_filter,
        'customer_filter':       customer_filter,
        'project_filter':        project_filter,
        'open_projects':         _open_projects(),
        'quote_filter':          quote_filter,
        # ті самі листи, що покаже фільтр (без Спаму, Кошика й видалених) — інакше «1», а список порожній
        'customer_form_fields':  CUSTOMER_FORM_FIELDS,
        'quote_count':           quote_count,
        'quote_all':             quote_all,
        'quote_done_count':      quote_done_count,
        'categories':            categories,
        'mail_customers':        mail_customers,
        'cust_sources':          _customer_sources(mail_customers),
        'filter_qs':             _filter_qs(cat_filter, customer_filter, project_filter, quote_filter, work_filter,
                                            fu_filter, unread_only),
        'unread_only':           unread_only,
        'read_all':              read_all,
        'fu_filter':             fu_filter,
        'fu_counts':             _followups.counts(account),
        'work_filter':           work_filter,
        'no_category':           work_filter == NO_CATEGORY,
        'no_category_count':     no_category_count if work_categories else 0,
        'nav_projects':          _nav_projects(account),
        'work_categories':       work_categories,
        'can_add_work_category': request.user.has_perm('email_assistant.add_mailcategory'),
        'hidden_wcats':          hidden_wcats,
        'n_hidden_wcats':        sum(1 for c, _n, _u in work_categories if c.pk in hidden_wcats),
        'can_change_work_category': request.user.has_perm('email_assistant.change_mailcategory'),
        'can_change_project':    request.user.has_perm('projects.change_project'),
        'category_icons':        CATEGORY_ICONS,
        'mail_time_url':         _mail_time_url(),
        'agent_can':             request.user.has_perm('agent.add_agentrule'),
        'agent_task_can':        request.user.has_perm('agent.add_agenttask'),
        'supplier_can':          request.user.has_perm('inventory.add_supplier') or request.user.has_perm('inventory.change_supplier'),
        'can_delete_work_category': request.user.has_perm('email_assistant.delete_mailcategory'),
        'grouped':               grouped,
        'category_choices':      EmailMessage.CATEGORY_CHOICES,
        'search_all':            search_all,
        'emails':                emails,
        'drafts_view':           drafts_view,
        'drafts':                drafts,
        'drafts_count':          _drafts.count(account),
        'folder':                folder,
        'folders':               FOLDERS,
        'q':                     q,
        'page':                  page,
        'total':                 total,
        'per_page':              per_page,
        'has_prev':              page > 1,
        'has_next':              start + per_page < total,
        'total_pages':           max(1, (total + per_page - 1) // per_page),
        'page_range':            _page_range(page, max(1, (total + per_page - 1) // per_page)),
        'unread_count':          unread_count,
        'unread_counts':         unread_counts,
        'crm_contacts':          json.dumps(_crm_contacts(request.user)),
        'sync_interval_minutes': max(1, account.sync_interval_minutes),
    }))


@staff_member_required
def thread_view(request, thread_pk):
    """«↗ Окремо» / посилання на гілку з CRM, проєктів, календаря — скринька з лише цією гілкою на всю ширину
    (той самий вигляд, що прев'ю: зв'язки, база знань, AI, RAG, кнопки)."""
    from email_assistant.models import EmailThread

    account = _get_account(request)
    thread  = get_object_or_404(EmailThread, pk=thread_pk, account=account)
    last = thread.messages.filter(is_deleted=False).order_by('-sent_at', '-pk').first()
    return redirect(f'/email/?msg={last.pk}&solo=1' if last else '/email/')


def _newest_first(request) -> bool:
    """Порядок листів у гілці: за замовчуванням нові зверху; перемикач «⇅» пише cookie em_thread_order."""
    return request.COOKIES.get('em_thread_order') != 'old'


def _thread_display_order(request, emails):
    return list(reversed(emails)) if _newest_first(request) else emails


@staff_member_required
def message_view(request, message_pk):
    """Посилання на лист (CRM, календар, джерела AI) — як «↗ Окремо»: лист і його гілка на всю ширину."""
    from email_assistant.models import EmailMessage

    account = _get_account(request)
    msg     = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    return redirect(f'/email/?msg={msg.pk}&solo=1')


def _latest_pk(account) -> int:
    """Найновіший лист скриньки (pk) — сторінка порівнює з /email/unread-count/ і сама підтягує нові листи."""
    from email_assistant.models import EmailMessage
    return EmailMessage.objects.filter(account=account).order_by('-pk').values_list('pk', flat=True).first() or 0


def _attach_chips(emails, limit=3):
    """Назви вкладень у рядку списку, як у Gmail (m.att_chips [(індекс, назва)], m.att_more) — без картинок,
    вбудованих у текст листа (cid: підпис, логотип)."""
    for m in emails:
        chips = []
        for i, a in enumerate(m.attachments or []):
            if not isinstance(a, dict) or a.get('is_inline') or (
                    a.get('content_id') and str(a.get('content_type') or '').startswith('image/')):
                continue
            chips.append((i, a.get('name') or 'file'))
        m.att_chips, m.att_more = chips[:limit], max(0, len(chips) - limit)


def _attach_logos(emails):
    """Логотип / свій значок відправника кожного листа (m.logo_domain, m.logo_v) — список і шапки листів у прев'ю."""
    from email_assistant import logos
    custom = logos.custom_map()   # свої значки (🖼 правий клік) — один перелік теки на сторінку
    for m in emails:
        m.logo_domain, m.logo_v = logos.logo_for(m.from_email, custom)


@staff_member_required
def thread_preview_view(request, thread_pk):
    """AJAX: HTML fragment loaded into panel-3 of 3-panel inbox."""
    from email_assistant.models import EmailSettings, EmailThread

    account = _get_account(request)
    thread  = get_object_or_404(EmailThread, pk=thread_pk, account=account)
    emails  = list(thread.messages.filter(is_deleted=False).order_by('sent_at'))
    for m in emails:
        m.fix_html_body()

    # Minerva → сервер у фоні: прев'ю відкривається без очікування IMAP
    set_read(account, emails, True)

    # вкладення, які ще не читались (PDF з диска або з IMAP), — окремим запитом після показу листа
    links, links_url = _preview_links(emails, reverse('email_assistant:thread_links', args=[thread.pk]))
    _attach_logos(emails)
    _attach_importance(emails)
    _attach_text_fold(emails)
    _attach_agent_marks(account, emails)
    reply_to_addr, reply_cc = _reply_addresses(account, emails[-1]) if emails else ('', [])
    return render(request, 'email_assistant/preview.html', _ctx(request, {
        'account':         account,
        'sender_logos':    EmailSettings.get_for_user(request.user).sender_logos,
        'projects_state':  _projects_state(thread, request.user),
        'quote_request':   _quote_request(thread),
        'agent_runs':      _agent_runs(emails),
        'followups':       _followups_for(emails),
        'meeting_invites': _meeting_invites(request.user, emails),
        'mail_suppliers':  _mail_suppliers(request.user, emails, thread),
        'links':           links,
        'links_url':       links_url,
        'attach_options':  _attach_options(emails, links, thread, request.user, account),
        'reply_to_addr':   reply_to_addr,
        'reply_cc':        ', '.join(reply_cc),
        'thread':          thread,
        'emails':          _thread_display_order(request, emails),
        'first_msg':       emails[0] if emails else None,
        'newest_first':    _newest_first(request),
        'last_msg':        emails[-1] if emails else None,
        'reply_signature': _get_signature(account),
    }))


def _agent_runs(emails) -> list:
    """Рядок «🤖 Агент …» у прев'ю: остання робота агента для кожного листа (agent/mail.py)."""
    try:
        from agent.mail import runs_for
        runs = runs_for(emails)
    except Exception as e:  # noqa: BLE001 — прев'ю відкривається й без агента
        logger.warning('agent runs for preview: %s', e)
        return []
    return [runs[m.pk][0] for m in emails if runs.get(m.pk)]


def _attach_agent_marks(account, emails):
    """msg.agent_mark — «🤖 агент»: лист написав агент Minerva (agent/letters.py; лише в Minerva, клієнт не бачить)."""
    try:
        from agent import letters
    except ImportError:
        return
    letters.attach(account, emails)


def _attach_agent_drafts(account, drafts):
    try:
        from agent import letters
    except ImportError:
        return
    letters.draft_marks(account, drafts)


def _attach_text_fold(emails):
    """Лист без HTML: msg.text_new і msg.text_quote — історію листування прев'ю показує згорнутою («··· Показати
    історію листування»). HTML-листи згортає сторінка (preview.html `_pvFold`)."""
    from email_assistant.quotes import split_quote
    for m in emails:
        m.text_new, m.text_quote = split_quote(m.body_text) if not m.body_html else (m.body_text, '')


def _attach_importance(emails):
    """msg.imp_text — підказка позначки ❗ / ‼️ («‼️ Дуже важливо — позначили ви»)."""
    from email_assistant.importance import describe
    for m in emails:
        m.imp_text = describe(m)


def _followups_for(emails) -> list:
    """Рядок «⏰ Чекаю реакції» у прев'ю: надіслані листи гілки з 📬 / ⏰ (email_assistant/followups.py)."""
    try:
        from email_assistant import followups
        found = followups.for_messages(emails)
    except Exception as e:  # noqa: BLE001 — прев'ю відкривається й без цього
        logger.warning('followups for preview: %s', e)
        return []
    return [{'msg': m, 'f': found[m.pk], 'state': followups.state(found[m.pk])} for m in emails if m.pk in found]


def _meeting_invites(user, emails) -> list:
    """Блок «📅 Запрошення» у прев'ю: ✅ Буду / ❔ Можливо / ✕ Відхилити (calendar_app/invites.py respond)."""
    try:
        from calendar_app.invites import catch_up, for_messages
        found = for_messages(user, emails)
    except Exception as e:  # noqa: BLE001 — прев'ю відкривається й без календаря
        logger.warning('meeting invites for preview: %s', e)
        return []
    try:   # лист з invite.ics, який синхронізація ще не зберігала (до 17.11.2026), — розпізнати зараз
        if catch_up(user, [m for m in emails if m.pk not in found]):
            found = for_messages(user, emails)
    except Exception as e:  # noqa: BLE001
        logger.warning('meeting invite catch-up for preview: %s', e)
    return [found[m.pk] for m in emails if m.pk in found]


@staff_member_required
def message_preview_view(request, message_pk):
    """AJAX: HTML fragment for a single message in panel-3."""
    from email_assistant.models import EmailMessage, EmailSettings

    account = _get_account(request)
    msg     = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    msg.fix_html_body()
    set_read(account, [msg], True)

    links, links_url = _preview_links([msg], reverse('email_assistant:message_links', args=[msg.pk]))
    _attach_logos([msg])
    _attach_importance([msg])
    _attach_text_fold([msg])
    _attach_agent_marks(account, [msg])
    reply_to_addr, reply_cc = _reply_addresses(account, msg)
    return render(request, 'email_assistant/preview.html', _ctx(request, {
        'account':         account,
        'sender_logos':    EmailSettings.get_for_user(request.user).sender_logos,
        'projects_state':  _projects_state(msg.thread, request.user),
        'agent_runs':      _agent_runs([msg]),
        'meeting_invites': _meeting_invites(request.user, [msg]),
        'followups':       _followups_for([msg]),
        'mail_suppliers':  _mail_suppliers(request.user, [msg], msg.thread),
        'links':           links,
        'links_url':       links_url,
        'attach_options':  _attach_options([msg], links, msg.thread, request.user, account),
        'reply_to_addr':   reply_to_addr,
        'reply_cc':        ', '.join(reply_cc),
        'thread':          msg.thread,
        'emails':          [msg],
        'last_msg':        msg,
        'reply_signature': _get_signature(account),
    }))


def _quote_request(thread):
    """Відкритий запит пропозиції гілки — підказка «📝 Схоже на запит пропозиції» в прев'ю."""
    try:
        from offers.detection import for_thread
        return for_thread(thread)
    except Exception as e:  # noqa: BLE001
        logger.warning('quote request: %s', e)
        return None


def _projects_state(thread, user=None) -> str:
    """JSON проєктів гілки для блоку «📁» у прев'ю (підтверджені + пропозиції системи; фаза й кроки — з правом
    бачити проєкти)."""
    if thread is None:
        return ''
    try:
        from projects.views import thread_state
        return json.dumps(thread_state(thread, user), ensure_ascii=False)
    except Exception as e:
        logger.warning('projects state: %s', e)
        return ''


def _attach_options(emails, links, thread=None, user=None, account=None):
    """Що можна вкласти у відповідь — за джерелом (файли запиту RFQ, документи замовлень, ця гілка по листах, проєкти
    гілки) для «📎» швидкої відповіді й «📂 З Minerva» сторінки «Написати»."""
    from email_assistant.attachments import reply_options
    try:
        return reply_options(emails, links, thread, user, account)
    except Exception as e:
        logger.warning('attach options: %s', e)
        return {'rfq_files': [], 'order_docs': [], 'thread_files': [], 'thread_letters': [], 'projects': [],
                'count': 0}


def _compose_attach_options(user, msg, account):
    """«📂 З Minerva» сторінки «Написати» для відповіді / пересилання: те саме, що «📎» швидкої відповіді в прев'ю
    (файли запиту RFQ гілки, документи замовлень, ця гілка по листах, проєкти гілки). Номери замовлень — лише з уже
    прочитаних вкладень, без читання PDF і IMAP: сторінка відкривається одразу."""
    if msg is None:
        return {}
    thread = msg.thread
    emails = list(thread.messages.filter(is_deleted=False).order_by('sent_at')) if thread else [msg]
    return _attach_options(emails, _mail_links(emails, read=False), thread, user, account)


def _mail_suppliers(user, emails, thread):
    """🏭 Постачальники серед співрозмовників гілки (і запити RFQ цієї гілки) — рядок у шапці листа;
    клік — коротко про постачальника праворуч (suppliers/services/mail_link.py)."""
    try:
        from suppliers.services.mail_link import for_messages
        return for_messages(emails, thread, user)
    except Exception as e:  # noqa: BLE001 — без розділу постачальників пошта працює як була
        logger.warning('mail suppliers: %s', e)
        return []


def _mail_links(emails, read=True):
    """Замовлення / клієнти / відправлення, згадані в листах гілки (номер замовлення, трек-номер).
    read=False — номери лише з уже прочитаних вкладень (без читання PDF і без IMAP)."""
    from email_assistant.links import PREVIEW_FETCH, allow_fetch, find_links
    texts = []
    for m in emails:
        texts += [m.subject or '', (m.body_text or '')[:50000]]
    try:
        with allow_fetch(PREVIEW_FETCH):    # PDF, якого синхронізація не зберегла, — з IMAP (раз)
            return find_links(texts, messages=emails, read=read)
    except Exception as e:
        logger.warning('mail links: %s', e)
        return []


def _preview_links(emails, url) -> tuple:
    """(зв'язки для прев'ю, адреса довантаження або ''). Є ще не прочитані вкладення-документи — прев'ю
    відкривається одразу зі зв'язками з тексту й уже прочитаних вкладень, а читання файлів (PDF з диска, з IMAP —
    секунди на першому відкритті листа) — окремим запитом preview_links_view, що доповнює блок «🔗»."""
    from email_assistant.links import needs_reading
    try:
        pending = needs_reading(emails)
    except Exception as e:  # noqa: BLE001 — як раніше: усе одразу
        logger.warning('mail links pending: %s', e)
        pending = False
    return _mail_links(emails, read=not pending), (url if pending else '')


def _links_response(request, account, emails):
    """JSON {html — блок «🔗», docs — «📄 Документи замовлення» для «📎 Вкладення» відповіді} після читання вкладень."""
    from django.template.loader import render_to_string
    links = _mail_links(emails)
    options = _attach_options(emails, links)
    return JsonResponse({
        'html': render_to_string('email_assistant/_preview_links.html', {'links': links}, request=request),
        'docs': render_to_string('email_assistant/_preview_order_docs.html', {'attach_options': options},
                                 request=request),
    })


@staff_member_required
def thread_links_view(request, thread_pk):
    """Довантаження прев'ю гілки: номери з ще не прочитаних вкладень (PDF / DOCX — з диска або з IMAP)."""
    from email_assistant.models import EmailThread
    account = _get_account(request)
    thread = get_object_or_404(EmailThread, pk=thread_pk, account=account)
    return _links_response(request, account, list(thread.messages.filter(is_deleted=False).order_by('sent_at')))


@staff_member_required
def message_links_view(request, message_pk):
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    return _links_response(request, account, [get_object_or_404(EmailMessage, pk=message_pk, account=account)])


# Лист — чужий HTML: його скрипти, плагіни й форми не діють (інакше лист виконав би код від імені Minerva);
# стилі й картинки — як є. Обробники Minerva (меню, виділення, посилання) додає сторінка ззовні — їх CSP не зупиняє.
EMAIL_CSP = "script-src 'none'; object-src 'none'; form-action 'none'; frame-src 'none'"


def _inject_email_css(html: str) -> str:
    """Inject normalization CSS so email body expands fully and scrolls horizontally.
    <base target="_blank"> першим у <head> — посилання листа відкриваються в новій вкладці, а не всередині
    маленького вікна листа (більшість сайтів туди себе не пускає — «посилання не відкривається»)."""
    css = (
        '<style>'
        'html,body{'
        'height:auto!important;min-height:0!important;max-height:none!important;'
        'overflow-x:auto!important;'
        '}'
        '</style>'
    )
    base = '<base target="_blank">'
    lower = html.lower()
    pos = lower.rfind('</head>')
    if pos != -1:
        html = html[:pos] + css + html[pos:]
        head = lower.find('<head')
        end = html.find('>', head) if head != -1 else -1
        if end != -1 and head < pos:
            return html[:end + 1] + base + html[end + 1:]
        return base + html
    pos = lower.find('<body')
    if pos != -1:
        end = html.find('>', pos)
        if end != -1:
            return html[:end + 1] + base + css + html[end + 1:]
    return base + css + html


def _email_response(html: str) -> HttpResponse:
    response = HttpResponse(html, content_type='text/html; charset=utf-8')
    response['Content-Security-Policy'] = EMAIL_CSP
    response['X-Content-Type-Options'] = 'nosniff'
    response['Referrer-Policy'] = 'no-referrer'   # сайт із посилання не бачить адрес Minerva
    return response


@staff_member_required
@xframe_options_exempt
def message_html_view(request, message_pk):
    """Serve raw HTML email body for sandboxed iframe display."""
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    msg.fix_html_body()
    if msg.body_html:
        html = msg.body_html
        if 'cid:' in html.lower():
            html = _resolve_cid_images(msg, html)
        html = _inject_email_css(html)
        return _email_response(html)
    from django.utils.html import urlize
    body = msg.body_text or ''
    if 'BEGIN:VCALENDAR' in body:
        return _email_response(_render_icalendar_card(body))
    txt = urlize(body or '(Лист порожній)', nofollow=True, autoescape=True)   # адреси в тексті — посиланнями
    return _email_response(
        f'<!DOCTYPE html><html><head><base target="_blank"></head><body style="font-family:sans-serif;'
        f'font-size:14px;line-height:1.7;white-space:pre-wrap;padding:12px;margin:0">{txt}</body></html>')


def _render_icalendar_card(ical_text: str) -> str:
    """Parse iCalendar VEVENT and return a styled HTML card."""
    import re, html as _h
    from datetime import datetime

    def _field(name, text):
        pattern = re.compile(
            r'^' + re.escape(name) + r'(?:;[^:]*)?:(.+)$',
            re.MULTILINE | re.IGNORECASE,
        )
        m = pattern.search(text)
        return m.group(1).strip() if m else ''

    def _fields(name, text):
        pattern = re.compile(
            r'^' + re.escape(name) + r'(?:;[^:]*)?:(.+)$',
            re.MULTILINE | re.IGNORECASE,
        )
        return [m.group(1).strip() for m in pattern.finditer(text)]

    def _fmt_dt(raw):
        raw = re.sub(r'Z$', '', raw.strip())
        for fmt in ('%Y%m%dT%H%M%S', '%Y%m%dT%H%M', '%Y%m%d'):
            try:
                dt = datetime.strptime(raw, fmt)
                if 'T' in raw:
                    return dt.strftime('%d.%m.%Y, %H:%M')
                return dt.strftime('%d.%m.%Y')
            except ValueError:
                continue
        return raw

    def _clean_desc(raw):
        raw = raw.replace('\\n', '\n').replace('\\,', ',').replace('\\;', ';')
        raw = re.sub(r'<[^>]+>', '', raw)
        return raw.strip()

    def _organizer_name(raw):
        m = re.search(r'CN="?([^":]+)"?', raw, re.IGNORECASE)
        return m.group(1).strip() if m else raw.split(':')[-1]

    def _attendee_name(raw):
        m = re.search(r'CN="?([^":]+)"?', raw, re.IGNORECASE)
        return m.group(1).strip() if m else raw.split(':')[-1]

    # unfold continuation lines (space/tab at start = continuation)
    unfolded = re.sub(r'\r?\n[ \t]', '', ical_text)

    vevent_m = re.search(r'BEGIN:VEVENT(.+?)END:VEVENT', unfolded, re.DOTALL | re.IGNORECASE)
    block = vevent_m.group(1) if vevent_m else unfolded

    summary   = _h.escape(_field('SUMMARY', block))
    location  = _h.escape(_field('LOCATION', block))
    organizer = _h.escape(_organizer_name(_field('ORGANIZER', block)))
    dt_start  = _fmt_dt(_field('DTSTART', block))
    dt_end    = _fmt_dt(_field('DTEND', block))
    desc_raw  = _clean_desc(_field('DESCRIPTION', block))
    attendees = [_h.escape(_attendee_name(a)) for a in _fields('ATTENDEE', block)]

    zoom_url = ''
    for line in desc_raw.splitlines():
        if 'zoom.us' in line and line.strip().startswith('http'):
            zoom_url = line.strip()
            break
    if not zoom_url and 'zoom.us' in location:
        zoom_url = location

    desc_lines = []
    for line in desc_raw.splitlines():
        if line.strip().startswith('http') and 'zoom.us' in line:
            continue
        if line.strip():
            desc_lines.append(_h.escape(line))
    desc_html = '<br>'.join(desc_lines[:8])

    attendees_html = ''.join(
        f'<span style="display:inline-block;background:#1e3a5f;border-radius:4px;'
        f'padding:2px 8px;margin:2px;font-size:12px">{a}</span>'
        for a in attendees
    ) if attendees else ''

    zoom_btn = (
        f'<a href="{_h.escape(zoom_url)}" target="_blank" '
        f'style="display:inline-block;margin-top:12px;padding:10px 20px;'
        f'background:#2d8cf0;color:#fff;border-radius:6px;text-decoration:none;'
        f'font-weight:600;font-size:14px">📹 Приєднатися до Zoom</a>'
    ) if zoom_url else ''

    return f'''<!DOCTYPE html><html><head><meta charset="utf-8">
<style>
  body{{margin:0;padding:12px;background:#10192a;color:#c9d8e4;font-family:sans-serif;font-size:14px;line-height:1.6}}
  .card{{background:#1a2535;border:1px solid #243347;border-radius:8px;padding:16px 20px;max-width:600px}}
  .badge{{display:inline-block;background:#7c3aed;color:#fff;border-radius:4px;padding:2px 8px;font-size:11px;font-weight:700;letter-spacing:.5px;margin-bottom:10px}}
  .title{{font-size:18px;font-weight:700;color:#fff;margin-bottom:12px}}
  .row{{display:flex;gap:8px;align-items:flex-start;margin-bottom:8px;font-size:13px}}
  .icon{{width:18px;flex-shrink:0;opacity:.7;margin-top:1px}}
  .label{{color:#9aafbe;min-width:90px;flex-shrink:0}}
  .val{{color:#c9d8e4}}
  .sep{{border:none;border-top:1px solid #243347;margin:12px 0}}
  .desc{{font-size:13px;color:#9aafbe;white-space:pre-wrap}}
</style></head><body>
<div class="card">
  <div class="badge">📅 Запрошення на зустріч</div>
  <div class="title">{summary or 'Зустріч'}</div>
  <div class="row"><span class="icon">🕐</span><span class="label">Початок:</span><span class="val">{dt_start}</span></div>
  <div class="row"><span class="icon">🕔</span><span class="label">Кінець:</span><span class="val">{dt_end}</span></div>
  {'<div class="row"><span class="icon">👤</span><span class="label">Організатор:</span><span class="val">' + organizer + '</span></div>' if organizer else ''}
  {'<div class="row"><span class="icon">📍</span><span class="label">Місце:</span><span class="val">' + location + '</span></div>' if location and 'zoom' not in location.lower() else ''}
  {'<hr class="sep"><div style="font-size:12px;color:#9aafbe;margin-bottom:6px">Учасники:</div><div>' + attendees_html + '</div>' if attendees_html else ''}
  {'<hr class="sep"><div class="desc">' + desc_html + '</div>' if desc_html else ''}
  {zoom_btn}
</div>
</body></html>'''


def _resolve_cid_images(msg_obj, html: str) -> str:
    """Replace cid: img references with real URLs or base64 data URIs."""
    import re, base64
    cid_pattern = re.compile(r'cid:([^\s"\'<>&]+)', re.IGNORECASE)

    # Phase 1: stored attachments with content_id field
    remaining = {m.group(1).lower() for m in cid_pattern.finditer(html)}
    for i, att in enumerate(msg_obj.attachments or []):
        raw_cid = att.get('content_id', '').strip('<>')
        if not raw_cid:
            continue
        key = raw_cid.lower()
        if key in remaining:
            html = re.sub(r'(?i)cid:' + re.escape(raw_cid),
                          f'/email/message/{msg_obj.pk}/attachment/{i}/', html)
            remaining.discard(key)
    if not remaining:
        return html

    # Phase 2: IMAP fallback — fetch raw email, extract CID parts as base64 data URIs
    try:
        import email as email_lib
        from email_assistant.imap_client import IMAPClient
        imap_uid = msg_obj.imap_uid
        if not imap_uid:
            return html
        account = msg_obj.account
        imap_folder = msg_obj.imap_folder_name or account.imap_folder_inbox
        cid_map = {}
        with IMAPClient(account) as imap:
            imap.select_folder(imap_folder)
            _, raw_data = imap.conn.uid('fetch', str(imap_uid).encode(), '(RFC822)')
        if raw_data and isinstance(raw_data[0], tuple):
            parsed = email_lib.message_from_bytes(raw_data[0][1])
            for part in parsed.walk():
                part_cid = str(part.get('Content-ID', '')).strip().strip('<>').lower()
                if part_cid and part.get_content_maintype() == 'image':
                    data = part.get_payload(decode=True)
                    if data:
                        ct = part.get_content_type()
                        cid_map[part_cid] = f'data:{ct};base64,{base64.b64encode(data).decode()}'
        if cid_map:
            html_new = cid_pattern.sub(
                lambda m: cid_map.get(m.group(1).lower(), m.group(0)), html)
            if html_new != html:
                html = html_new
                # Cache: avoid IMAP on subsequent views
                try:
                    msg_obj.body_html = html
                    msg_obj.save(update_fields=['body_html'])
                except Exception:
                    pass
    except Exception as e:
        logger.warning('CID resolve failed msg=%s: %s', msg_obj.pk, e)
    return html


def _sanitize_quote_html(raw_html):
    """Чужий HTML (цитата, чернетка) у формі листа — лише дозволені теги й атрибути (email_assistant/html_clean.py):
    форма — сторінка Minerva без CSP, `<img onerror>` / `<svg onload>` з листа виконались би від імені користувача."""
    from email_assistant.html_clean import clean_html
    return clean_html(raw_html)


def _build_quote_html(header_html, source_html, fallback_text):
    import html as _html
    inner = _sanitize_quote_html(source_html) if source_html else ''
    if not inner:
        inner = f'<pre style="white-space:pre-wrap;margin:0">{_html.escape(fallback_text[:4000])}</pre>'
    return (
        f'<div style="color:var(--text-dim);font-size:12px;margin:8px 0 4px">{header_html}</div>'
        f'<blockquote style="border-left:3px solid var(--border-strong);padding:6px 12px;'
        f'margin:0 0 0 4px;font-size:13px;background:rgba(128,128,128,.06);'
        f'border-radius:0 4px 4px 0;color:var(--text-muted)">'
        f'{inner}</blockquote>'
    )


@staff_member_required
def compose_view(request):
    import html as _html
    account     = _get_account(request)
    reply_to_pk = request.GET.get('reply_to')
    forward_pk  = request.GET.get('forward')
    offer_pk    = request.GET.get('offer')
    invoice_pk  = request.GET.get('invoice')
    draft_pk    = request.GET.get('draft')
    reply_to    = None
    initial     = {}
    draft       = None
    fwd         = None

    if draft_pk and request.method != 'POST':
        # «📝 Чернетки» → лист у формі: кому, копія, тема, текст, вкладення; відповідь — на свій лист
        from email_assistant import drafts as _drafts
        draft = _drafts.get(account, draft_pk)
        if draft is None:
            from django.http import Http404
            raise Http404('Чернетку не знайдено')
        reply_to = draft.reply_to if draft.reply_to and draft.reply_to.account_id == account.pk else None
        initial = {'to': ', '.join(draft.to_emails or []), 'cc': ', '.join(draft.cc_emails or []),
                   'subject': draft.subject, 'att_refs': _drafts.chips(draft),
                   'opts': dict(draft.send_options or {})}   # ❗ / 📬 / ⏰ з чернетки (і з доручення агента)
        if draft.body_html:   # збережено з форми листа — разом із підписом і цитатою
            initial['draft_html'] = _sanitize_quote_html(draft.body_html)
        else:                 # AI-чернетка (автовідповідь, нове замовлення) — лише текст; підпис і цитата — як завжди
            initial['body_html'] = _drafts.text_html(draft.body)
            if reply_to is not None:
                initial['quote'] = (f'\n\n--- Оригінальний лист ---\nВід: {reply_to.from_email}\n'
                                    f'{reply_to.body_text[:2000]}')
                initial['quote_html'] = _build_quote_html(
                    f'--- Оригінальний лист від {_html.escape(reply_to.from_email)} ---',
                    reply_to.body_html, reply_to.body_text)
    elif reply_to_pk:
        from email_assistant.models import EmailMessage
        reply_to = get_object_or_404(EmailMessage, pk=reply_to_pk, account=account)
        subj = _reply_subject(reply_to.subject)
        reply_to_addr, reply_cc = _reply_addresses(account, reply_to)
        initial = {
            'to':         reply_to_addr,
            'cc':         ', '.join(reply_cc),
            'subject':    subj,
            'quote':      f'\n\n--- Оригінальний лист ---\nВід: {reply_to.from_email}\n{reply_to.body_text[:2000]}',
            'quote_html': _build_quote_html(
                f'--- Оригінальний лист від {_html.escape(reply_to.from_email)} ---',
                reply_to.body_html,
                reply_to.body_text,
            ),
        }
        # «↩ Відповісти» з AI-панелі листа: текст AI — над підписом і цитатою; адресат — той, кого вибрала
        # Minerva (клієнт, якщо лист — внутрішнє пересилання)
        ai_text = (request.GET.get('body') or '')[:20000]
        if ai_text.strip():
            from email_assistant import drafts as _drafts
            initial['body_html'] = _drafts.text_html(ai_text)
        for key in ('to', 'cc'):
            value = (request.GET.get(key) or '').strip()[:1000]
            if value:
                initial[key] = value
        # 📎 файли, додані до запиту AI, — одразу у вкладеннях (лише свої, email_assistant/ai_files.py)
        from email_assistant import ai_files
        initial['att_refs'] = [{'ref': f'aifile:{f.pk}', 'name': f.name}
                               for f in ai_files.for_request(account, request.user, request.GET.getlist('att'))]
    elif forward_pk:
        from email_assistant.models import EmailMessage
        fwd  = get_object_or_404(EmailMessage, pk=forward_pk, account=account)
        subj = fwd.subject
        if not subj.lower().startswith('fwd:'):
            subj = f'Fwd: {subj}'
        to_str = _html.escape(', '.join(fwd.to_emails))
        initial = {
            'subject':    subj,
            'quote':      f'\n\n--- Переслано ---\nВід: {fwd.from_email}\nКому: {", ".join(fwd.to_emails)}\n{fwd.body_text[:2000]}',
            'quote_html': _build_quote_html(
                f'--- Переслано від {_html.escape(fwd.from_email)} / Кому: {to_str} ---',
                fwd.body_html,
                fwd.body_text,
            ),
        }

    if offer_pk and str(offer_pk).isdigit() and request.method != 'POST':
        # Angebot листом: клієнту / колезі, що переслав запит (тоді ще й відповідь у його гілку) / іншому.
        # Лише з правом бачити Angebote; документ формується (це зміна) — лише з правом змінювати (compose_initial)
        if not request.user.has_perm('offers.view_offer'):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('Немає доступу до Angebote')
        from offers.services import compose_initial
        extra = compose_initial(int(offer_pk), request.user, request.GET.get('audience', 'customer'))
        for key, value in extra.items():   # відповідь колезі: «Кому» й «Re: тема» — з його листа
            if key in ('to', 'subject') and initial.get(key):
                continue
            initial[key] = value

    if invoice_pk and str(invoice_pk).isdigit() and request.method != 'POST':
        # 🧾 рахунок листом покупцю (sales/invoice_service.compose_initial): кому, тема, текст, PDF
        if not request.user.has_perm('sales.view_salesinvoice'):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('Немає доступу до рахунків')
        from sales.invoice_service import compose_initial as invoice_compose
        initial.update(invoice_compose(int(invoice_pk), request.user))

    if not (reply_to_pk or forward_pk or offer_pk or invoice_pk or draft):   # посилання mailto: з листа — ?to=&cc=&subject=&body=
        for key in ('to', 'cc', 'subject'):
            if request.GET.get(key):
                initial[key] = request.GET[key][:500]
        if request.GET.get('body'):
            initial['body_html'] = _html.escape(request.GET['body'][:5000]).replace('\n', '<br>')

    if request.method == 'POST':
        return _handle_send(request, account, reply_to)

    sig = _get_signature(account)

    return render(request, 'email_assistant/compose.html', _ctx(request, {
        'title':        ('Чернетка' if draft else 'Новий лист') if not reply_to else 'Відповідь',
        'account':      account,
        'draft':        draft,
        'reply_to':     reply_to,
        'initial':      initial,
        'attach_options': _compose_attach_options(request.user, reply_to or fwd, account),
        'remind_choices': _FU_DAYS,
        'remind_sel':   (initial.get('opts') or {}).get('remind_days') or _FU_DEFAULT_DAYS,
        'signature':    sig,
        'addr_msg':     (reply_to or fwd).pk if (reply_to or fwd) else '',   # підказки адрес: учасники цього листа
    }))


def _reply_subject(subject):
    """Тема відповіді: наявне Re:/AW: лишається, інакше «Re: » — щоб програма клієнта лишила лист у тій самій розмові."""
    subject = (subject or '').strip()
    return subject if re.match(r'\s*(re|aw|antw|sv)\s*:', subject, re.IGNORECASE) else f'Re: {subject}'


def _handle_send(request, account, reply_to=None):
    from email_assistant.smtp_client import SMTPClient
    from email_assistant.models import EmailMessage

    to_raw  = request.POST.get('to', '')
    cc_raw  = request.POST.get('cc', '')
    subject = request.POST.get('subject', '').strip()
    if not subject and reply_to:     # відповідь без теми (напр. текст вставлено з AI) — тема листа, на який відповідаємо
        subject = _reply_subject(reply_to.subject)
    body      = request.POST.get('body', '')
    body_html = request.POST.get('body_html', '').strip()
    if reply_to is not None and request.POST.get('with_quote') == '1':
        # швидка відповідь (прев'ю листа, сторінка гілки): історія листування під текстом, як у формі «Написати»
        from email_assistant.reply_quote import with_quote
        body, body_html = with_quote(reply_to, body, body_html)

    to_list = [e.strip() for e in to_raw.split(',') if e.strip()]
    cc_list = [e.strip() for e in cc_raw.split(',') if e.strip()]

    if not to_list:
        return JsonResponse({'ok': False, 'error': 'Вкажіть отримувача'})
    if not subject:
        return JsonResponse({'ok': False, 'error': 'Вкажіть тему листа'})

    attachments = []
    for f in request.FILES.getlist('attachments'):
        attachments.append({'name': f.name, 'content': f.read(), 'content_type': f.content_type})
    # Документи замовлення / вкладення з гілки — браузер передає лише посилання, файли читаємо тут
    from email_assistant.attachments import load_ref
    refs, names = request.POST.getlist('att_ref'), request.POST.getlist('att_ref_name')
    for i, ref in enumerate(refs):   # draft:<pk>:<i> — файл, збережений у чернетці (attachments.load_ref)
        att = load_ref(account, ref)
        if att is None:
            name = (names[i] if len(names) == len(refs) else '') or ref.split(":")[-1]
            return JsonResponse({'ok': False, 'error': f'Вкладення недоступне: {name}'})
        attachments.append(att)

    from email_assistant import followups
    opts = followups.options(request.POST)   # ❗ Важливо / 📬 запит на прочитання / ⏰ нагадати, якщо без реакції
    result = SMTPClient(account).send(
        to_emails=to_list, subject=subject, body_text=body,
        body_html=body_html or '',
        cc_emails=cc_list, reply_to_message=reply_to, attachments=attachments,
        importance=opts['importance'], read_receipt=opts['read_receipt'],
    )

    if result['ok']:
        sent_copy = None
        try:
            from email_assistant.sync import get_or_create_thread
            now = timezone.now()
            # відповідь — у гілку листа; новий лист — у свою гілку, щоб відповідь клієнта лягла до нього
            thread = reply_to.thread if reply_to and reply_to.thread_id else get_or_create_thread(account, {
                'subject': subject, 'from_email': account.email_address,
                'to_emails': to_list, 'cc_emails': cc_list, 'sent_at': now,
                'message_id': result.get('message_id', ''),
                'in_reply_to': reply_to.message_id if reply_to else '',
            })
            if reply_to and not reply_to.thread_id:
                reply_to.thread = thread           # лист без гілки — тепер вони разом
                reply_to.save(update_fields=['thread'])
            sent_copy = EmailMessage.objects.create(
                account=account, thread=thread, folder='sent',
                # без UID поки копія з «Надісланих» не синхронізується (sync.save_message допише UID)
                imap_folder_name=('minerva:' + result.get('message_id', ''))[:200],
                in_reply_to=(reply_to.message_id if reply_to else '')[:500],
                message_id=result.get('message_id', ''),
                subject=subject, from_email=account.email_address,
                from_name=account.display_name, to_emails=to_list, cc_emails=cc_list,
                body_text=body, body_html=body_html or '', is_read=True, sent_at=now,
                importance=opts['importance'], importance_by='me' if opts['importance'] else '',
                attachments=[{'name': a['name'], 'content_type': a['content_type'],
                              'size': len(a['content'])} for a in attachments],
            )
            thread.message_count = thread.messages.count()
            thread.last_message_at = now
            thread.save(update_fields=['message_count', 'last_message_at'])
        except Exception as e:
            logger.warning('store sent message: %s', e)
        try:
            fu = followups.track(account, msg_id=result.get('message_id', ''), subject=subject,
                                 recipients=to_list + cc_list, message=sent_copy, user=request.user,
                                 read_receipt=opts['read_receipt'], remind_days=opts['remind_days'],
                                 until=opts['until'])
            if fu is not None:
                result['followup'] = followups.state(fu)['text']
        except Exception as e:  # noqa: BLE001 — лист уже пішов
            logger.warning('followup for sent message: %s', e)
        _save_contacts(request.user, to_list + cc_list)
        offer_refs = [r for r in request.POST.getlist('att_ref') if r.startswith('offer:')]
        if offer_refs:   # надіслано документ Angebot → версія «надіслана» (незмінна)
            from offers.services import mark_sent_refs
            mark_sent_refs(offer_refs, result.get('message_id', ''), user=request.user)
        invoice_refs = [r for r in request.POST.getlist('att_ref') if r.startswith('invoice:')]
        if invoice_refs:   # 🧾 рахунок надіслано → «✉️ надіслано» в рахунку
            from sales.invoice_service import mark_sent_refs as invoice_sent
            invoice_sent(invoice_refs, ', '.join(to_list), user=request.user)
        ai_refs = [r for r in refs if r.startswith('aifile:')]
        if ai_refs:   # 📎 файли до запиту AI вже в надісланому листі — у Minerva більше не потрібні
            from email_assistant import ai_files
            result['ai_files_gone'] = ai_files.forget_sent(account, ai_refs)
        if request.POST.get('draft_pk'):   # лист із чернетки пішов — чернетка (і її файли) більше не потрібна
            from email_assistant import drafts as _drafts
            _drafts.discard(account, request.POST['draft_pk'], how='sent', text=body,
                            message_id=result.get('message_id', ''))

    return JsonResponse(result)


@staff_member_required
@require_POST
def thread_knowledge_view(request, thread_pk):
    """🔒 Приватна переписка: не передавати гілку в базу знань RAG (або повернути). Сигнал гілки оновить журнал."""
    from email_assistant.models import EmailThread
    account = _get_account(request)
    thread = get_object_or_404(EmailThread, pk=thread_pk, account=account)
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        body = {}
    thread.knowledge_excluded = bool(body['excluded']) if 'excluded' in body else not thread.knowledge_excluded
    fields = ['knowledge_excluded']
    if thread.knowledge_excluded and thread.knowledge_forced:   # приватне сильніше за «🧠 Передати»
        thread.knowledge_forced = False
        fields.append('knowledge_forced')
    thread.save(update_fields=fields)
    return JsonResponse({'ok': True, 'excluded': thread.knowledge_excluded})


@staff_member_required
def message_knowledge_view(request, message_pk):
    """Лист (гілка) у базі знань RAG: GET — стан людською мовою (rag_assistant.knowledge.mail_state);
    POST {action: send} — «🧠 Передати в базу знань» (гілка поза правилами категорій / дат + повтор того, що RAG
    не обробив), {action: resend} — «🔄 Передати ще раз» (нова ревізія вже переданих листів)."""
    from email_assistant.models import EmailMessage
    from rag_assistant import knowledge
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    msgs = list(msg.thread.messages.filter(is_deleted=False)) if msg.thread_id else [msg]
    if request.method == 'POST':
        try:
            body = json.loads(request.body or b'{}')
        except ValueError:
            body = {}
        if not knowledge.get_scope().enabled:
            return JsonResponse({'ok': False, 'error': 'Індексацію пошти вимкнено — увімкніть на «🧠 База знань»'},
                                status=400)
        if body.get('action') == 'send':
            if not msg.thread_id:
                return JsonResponse({'ok': False, 'error': 'Лист без гілки листування'}, status=400)
            knowledge.send_thread(msg.thread)
        elif body.get('action') == 'resend':
            knowledge.resend(knowledge.DOC_TYPE, [m.pk for m in msgs])
        else:
            return JsonResponse({'ok': False, 'error': 'Невідома дія'}, status=400)
        msgs = list(EmailMessage.objects.filter(pk__in=[m.pk for m in msgs]).select_related('account', 'thread'))
    return JsonResponse({'ok': True, **knowledge.mail_state(msgs),
                         'attachments': {str(pk): {str(i): v for i, v in per.items()}
                                         for pk, per in knowledge.attachment_states(msgs).items()}})


@staff_member_required
@require_POST
def send_api(request):
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Email акаунт не налаштований'})

    reply_to = None
    reply_pk = request.POST.get('reply_to_pk')
    if reply_pk:
        from email_assistant.models import EmailMessage
        try:
            reply_to = EmailMessage.objects.get(pk=reply_pk, account=account)
        except EmailMessage.DoesNotExist:
            pass

    return _handle_send(request, account, reply_to)


def _form_reply_to(request, account):
    """Лист, на який відповідає форма (reply_to_pk) — лише з цієї скриньки."""
    from email_assistant.models import EmailMessage
    pk = request.POST.get('reply_to_pk')
    if not (pk and str(pk).isdigit()):
        return None
    return EmailMessage.objects.filter(pk=int(pk), account=account).first()


@staff_member_required
@require_POST
def draft_save_view(request):
    """«💾 Зберегти» у формі листа: нова чернетка або та сама (draft_pk) — лист НЕ надсилається."""
    from email_assistant import drafts as _drafts
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Email акаунт не налаштований'})
    draft = _drafts.get(account, request.POST.get('draft_pk'))   # видалена в іншій вкладці — нова чернетка
    try:
        draft = _drafts.save(
            account, draft=draft,
            to=request.POST.get('to', ''), cc=request.POST.get('cc', ''),
            subject=request.POST.get('subject', ''), body=request.POST.get('body', ''),
            body_html=request.POST.get('body_html', '').strip(), reply_to=_form_reply_to(request, account),
            refs=request.POST.getlist('att_ref'), names=request.POST.getlist('att_ref_name'),
            files=request.FILES.getlist('attachments'), options=_fu_stored(request.POST))
    except ValueError as e:
        return JsonResponse({'ok': False, 'error': str(e)})
    return JsonResponse({'ok': True, 'draft_pk': draft.pk, 'attachments': _drafts.chips(draft),
                         'saved_at': timezone.localtime(draft.updated_at).strftime('%H:%M')})


@staff_member_required
@require_POST
def draft_delete_view(request, draft_pk):
    """🗑 у «📝 Чернетках» — лише своя чернетка (скринька користувача)."""
    from email_assistant import drafts as _drafts
    if not _drafts.discard(_get_account(request), draft_pk):
        return JsonResponse({'ok': False, 'error': 'Чернетку не знайдено'}, status=404)
    return JsonResponse({'ok': True})


AI_PROMPT_MAX = 8000   # символів інструкції для AI-відповіді


@staff_member_required
def ai_suggest_reply(request, message_pk):
    from email_assistant.models import EmailMessage
    from email_assistant.ai_helper import generate_reply

    from email_assistant.context import build_context, context_text, used_summary

    account = _get_account(request)
    msg     = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    profile = getattr(request.user, 'profile', None)

    # Досьє з Minerva (замовлення, відправлення, клієнт, інші листування) + інструкція користувача
    ctx = build_context(msg)
    thread_messages = [m for m in ctx['thread_msgs'] if not m.sent_at or not msg.sent_at
                       or m.sent_at <= msg.sent_at] or [msg]
    to_email, to_label = _reply_recipient(thread_messages[-1], ctx)
    # інструкція — у тілі POST: довга (сотні слів кирилицею) в адресі не проходить ліміт рядка запиту gunicorn
    # (4094 байти → 400 не-JSON); ?prompt= — для старих сторінок
    instruction = (request.POST.get('prompt') or request.GET.get('prompt', ''))[:AI_PROMPT_MAX]
    # 📎 файли до запиту (фото, даташит…): лише свої; AI бачить картинки й тексти (email_assistant/ai_files.py)
    from email_assistant import ai_files
    files = ai_files.for_request(account, request.user, request.POST.getlist('file'))
    refused = ai_files.budget_error(request.user) if files else ''
    if refused:
        return JsonResponse({'ok': False, 'error': refused})
    material = ai_files.materials(files, attach=request.POST.get('attach') == '1')
    rag = _rag_for_ai(request.user, ctx, 'reply', instruction)
    facts = context_text(ctx) + (('\n\n' + rag['facts']) if rag['facts'] else '')
    reply = generate_reply(thread_messages, account, profile,
                           instruction=instruction, facts=facts, recipient=to_label,
                           **({'files': material} if files else {}))   # без файлів — виклик як і раніше
    msg.ai_reply_draft = reply
    msg.save(update_fields=['ai_reply_draft'])
    from email_assistant.ai_helper import last_model
    used = used_summary(ctx) + material.used + ([rag['note']] if rag['note'] else []) + \
        ([f'модель {_model_label(last_model())}'] if last_model() else [])
    _to, reply_cc = _reply_addresses(account, thread_messages[-1])
    if (to_email or '').lower() != (_to or '').lower():
        reply_cc = []   # внутрішнє пересилання → пишемо клієнту, колег у копію не тягнемо
    return JsonResponse({'ok': bool(reply), 'reply': reply, 'used': used,
                         'to': to_email, 'cc': reply_cc, 'subject': (ctx['thread_msgs'][0].subject if ctx['thread_msgs'] else msg.subject),
                         'error': '' if reply else 'AI не повернув відповідь'})


def _json_body(request) -> dict:
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@staff_member_required
@require_POST
def ai_prepare_view(request, message_pk):
    """«📋 Підготувати відповідь»: зібрати дані → бриф → лист у фоні; браузер опитує /email/brief/<id>/."""
    from email_assistant import reply_brief
    from email_assistant.context import build_context
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    thread_messages = reply_brief.thread_messages(msg)
    to_email, to_label = _reply_recipient(thread_messages[-1], build_context(msg))
    _to, cc = _reply_addresses(account, thread_messages[-1])
    if (to_email or '').lower() != (_to or '').lower():
        cc = []   # внутрішнє пересилання → пишемо клієнту, колег у копію не тягнемо
    body = _json_body(request)
    from email_assistant import ai_files
    files = ai_files.for_request(account, request.user, body.get('files') if isinstance(body.get('files'), list) else [])
    mode = str(body.get('mode') or 'letter')
    refused = ai_files.budget_error(request.user) if files and mode != 'data' else ''
    if refused:
        return JsonResponse({'ok': False, 'error': refused})
    brief = reply_brief.start(request.user, msg, wish=str(body.get('wish') or ''), recipient=to_label or '',
                              to_email=to_email or '', cc=cc, mode=mode, files=files, attach=bool(body.get('attach')))
    return JsonResponse(reply_brief.as_json(brief))


@staff_member_required
def ai_files_view(request, message_pk):
    """📎 Файли до запиту AI-відповіді на лист: GET — свої файли для цього листа, POST (multipart «file») — додати
    один (email_assistant/ai_files.py: тип за першими байтами, ліміти). Лише свій лист і своя скринька."""
    from email_assistant import ai_files
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    if request.method == 'POST':
        try:
            f = ai_files.store(account, request.user, msg, request.FILES.get('file'))
        except ai_files.FileError as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=400)
        return JsonResponse({'ok': True, 'file': ai_files.as_json(f)})
    return JsonResponse({'ok': True, 'files': [ai_files.as_json(f) for f in ai_files.listing(account, request.user, msg)],
                         'max': ai_files.MAX_FILES})


@staff_member_required
def ai_file_view(request, file_pk):
    """Показати / завантажити свій 📎 файл до запиту AI (картинка й PDF — у браузері; чужий → 404)."""
    from email_assistant import ai_files
    f = ai_files.get(_get_account(request), request.user, file_pk)
    data = ai_files.read_bytes(f) if f else None
    if data is None:
        return HttpResponse('Файл не знайдено', status=404)
    return _attachment_response(data, f.name, f.content_type, force_download=request.GET.get('download') == '1')


@staff_member_required
def att_preview_view(request, ref):
    """👁 Швидкий перегляд вкладення листа, що пишеться (чипи «Написати» й швидкої відповіді, «📂 З Minerva» —
    static/admin/js/mv_attview.js): ref — як att_ref (order: / msg: / offer: / draft: / rfq: / kb: / invoice: /
    aifile:…). Файл читає attachments.load_ref з тими самими правами, що й під час надсилання: лише власні скриньки
    людини (основна першою), документ Minerva — з правом бачити його. Сторінка — core/file_preview.respond
    (?embed=1 — у вікні, ?raw=1 — сам файл, ?download=1 — завантажити)."""
    import os
    from django.contrib import admin
    from core import file_preview
    from email_assistant import attachments
    from email_assistant.models import EmailAccount
    item = None
    for account in EmailAccount.objects.filter(user=request.user, is_active=True).order_by('-is_primary', 'pk'):
        item = attachments.load_ref(account, ref)
        if item:
            break
    context = admin.site.each_context(request)
    if not item:
        name = os.path.basename(ref.rsplit(':', 1)[-1]) or 'file'
        return file_preview.respond(request, name, b'', context=context,
                                    error='Файл не знайдено або немає права його бачити.')
    return file_preview.respond(request, item.get('name') or 'file', item.get('content') or b'', context=context)


@staff_member_required
@require_POST
def ai_file_delete_view(request, file_pk):
    """✕ у чипі файлу до запиту AI — лише свій."""
    from email_assistant import ai_files
    f = ai_files.get(_get_account(request), request.user, file_pk)
    if f is None:
        return JsonResponse({'ok': False, 'error': 'Файл не знайдено'}, status=404)
    ai_files.remove(f)
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def reply_brief_compose_view(request, brief_pk):
    """«📋 Скласти бриф» зі збережених даних — без повторного збору."""
    from email_assistant import reply_brief
    from email_assistant.models import ReplyBrief
    brief = get_object_or_404(ReplyBrief.objects.select_related('message'), pk=brief_pk, user=request.user)
    if brief.status == ReplyBrief.RUNNING:
        return JsonResponse({'ok': False, 'error': 'Ще готується'}, status=409)
    if not brief.sources:
        return JsonResponse({'ok': False, 'error': 'Даних немає — натисніть «📋 Підготувати»'}, status=400)
    wish = _json_body(request).get('wish')
    reply_brief.start_brief(brief, str(wish) if wish is not None else None)
    return JsonResponse(reply_brief.as_json(brief))


@staff_member_required
def reply_brief_view(request, brief_pk):
    """Стан підготовки — лише власник (чужий / невідомий → 404)."""
    from email_assistant import reply_brief
    from email_assistant.models import ReplyBrief
    brief = get_object_or_404(ReplyBrief.objects.select_related('message'), pk=brief_pk, user=request.user)
    return JsonResponse(reply_brief.as_json(brief))


@staff_member_required
@require_POST
def reply_brief_rewrite_view(request, brief_pk):
    """«↻ Переписати»: лише лист, за (виправленим) брифом."""
    from email_assistant import reply_brief
    from email_assistant.models import ReplyBrief
    brief = get_object_or_404(ReplyBrief.objects.select_related('message'), pk=brief_pk, user=request.user)
    if brief.status == ReplyBrief.RUNNING:
        return JsonResponse({'ok': False, 'error': 'Ще готується'}, status=409)
    body = _json_body(request)
    text = str(body.get('brief') or '').strip()
    if not text:
        return JsonResponse({'ok': False, 'error': 'Бриф порожній'}, status=400)
    wish = body.get('wish')
    reply_brief.start_rewrite(brief, text, str(wish) if wish is not None else None)
    return JsonResponse(reply_brief.as_json(brief))


@staff_member_required
def message_brief_view(request, message_pk):
    """Останній бриф користувача для гілки листа — щоб показати його під чернеткою без повторного збору.
    ?mode=answer | review — остання відповідь на запитання / огляд «що обіцяли» для «📜 Історії»."""
    from email_assistant import reply_brief
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    mode = request.GET.get('mode')
    modes = (mode,) if mode in ('answer', 'review') else reply_brief.REPLY_MODES
    brief = reply_brief.latest_for(request.user, msg, modes)
    return JsonResponse({'brief': reply_brief.as_json(brief) if brief else None})


@staff_member_required
@require_POST
def ai_ask_view(request, message_pk):
    """«❓ Запитати про лист» {question}: ті самі зібрані дані, що «📋 Підготувати», + RAG у всій пошті → відповідь."""
    from email_assistant import reply_brief
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    question = str(_json_body(request).get('question') or '').strip()
    if not question:
        return JsonResponse({'ok': False, 'error': 'Напишіть запитання'}, status=400)
    brief = reply_brief.start(request.user, msg, wish=question, mode='answer')
    return JsonResponse(reply_brief.as_json(brief))


@staff_member_required
@require_POST
def ai_review_view(request, message_pk):
    """«🧭 Що обіцяли / зробили»: обіцянки, виконане, відкриті питання й наступна дія по листуванню (без проєкту)."""
    from email_assistant import reply_brief
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    brief = reply_brief.start(request.user, msg, mode='review')
    return JsonResponse(reply_brief.as_json(brief))


def _rag_for_ai(user, ctx, purpose, instruction=''):
    """
    Пошук у базі знань RAG для AI (режим — EmailSettings.rag_mode). Ніколи не ламає AI-функцію:
    без RAG — лише дані Minerva і чесна примітка про охоплення.
    """
    from email_assistant.models import EmailSettings
    try:
        from rag_assistant import retrieval
        mode = EmailSettings.get_for_user(user).rag_mode
        res = retrieval.search_for_context(user, ctx, purpose=purpose, mode=mode, instruction=instruction)
    except Exception as e:  # noqa: BLE001
        logger.warning('RAG for AI (%s): %s', purpose, e)
        return {'facts': '', 'note': 'RAG недоступний — лише дані Minerva'}
    if not res['used']:
        return {'facts': '', 'note': ''}
    job = res['job']
    if job.status != job.COMPLETED:
        return {'facts': '', 'note': (job.message or 'RAG не встиг') + ' — лише дані Minerva'}
    return {'facts': retrieval.facts_text(job), 'note': retrieval.coverage(job)}


@staff_member_required
@require_POST
def rag_search_view(request, message_pk):
    """
    «🔎 Доповнити через RAG»: пошук в інших листуваннях (явний запит = розширений режим).
    Запит — retrieval.build_query: стандартна частина з листа + {"query": "…"} — що менеджер дописав чи виділив
    (воно першим); порожньо — лише стандартна. Зі своїм запитом — у всій пошті користувача, без — по клієнту.
    """
    from email_assistant.context import build_context
    from email_assistant.models import EmailMessage
    from rag_assistant import retrieval
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    wish = ' '.join(str(_json_body(request).get('query') or '').split())
    ctx = build_context(msg)
    customer_id = None if wish else retrieval.customer_filter(ctx)
    job = retrieval.start(request.user, retrieval.build_query(ctx, wish), purpose='history', thread=msg.thread,
                          customer_id=customer_id, exclude_thread_ids=[msg.thread_id] if msg.thread_id else [],
                          wait_ms=retrieval.WAIT_EXTENDED_MS)
    scope = f'по клієнту {ctx["customer"].name}' if customer_id else 'у всій вашій пошті'
    return JsonResponse(dict(retrieval.job_json(job), scope=scope))


@staff_member_required
def rag_search_poll_view(request, job_id):
    """Стан пошуку — лише власник (чужий / невідомий → 404)."""
    from rag_assistant import retrieval
    from rag_assistant.models import RetrievalJob
    job = get_object_or_404(RetrievalJob, pk=job_id, user=request.user)
    return JsonResponse(retrieval.job_json(retrieval.poll(job)))


def _reply_addresses(account, msg):
    """
    (кому, [копія]) для «Відповісти»: відправнику, а решту учасників листа — у копію
    (колега в копії лишається в копії). Відповідь на власний лист — тим самим отримувачам.
    """
    me = (account.email_address or '').lower()
    sender = (msg.from_email or '').lower()
    if sender == me or msg.folder == 'sent':
        to_list = [a for a in (msg.to_emails or []) if a.lower() != me]
        to_addr = to_list[0] if to_list else ''
        rest = to_list[1:] + list(msg.cc_emails or [])
    else:
        to_addr = msg.from_email or ''
        rest = list(msg.to_emails or []) + list(msg.cc_emails or [])
    cc, seen = [], {me, to_addr.lower()}
    for a in rest:
        if a and a.lower() not in seen:
            seen.add(a.lower())
            cc.append(a)
    return to_addr, cc


def _reply_recipient(msg, ctx):
    """(email, «Ім'я <email>») — кому відповідати: співрозмовник листа, а для внутрішнього пересилання — клієнт
    із досьє (колега переслав лист UPS про мито → пишемо клієнту), а якщо клієнта немає (чи його знайдено лише
    за адресою пересланого листа) — відправник пересланого листа (колега переслав FW запиту від нового клієнта)."""
    from email_assistant.categorize import counterparts
    from email_assistant.crm_link import own_addresses
    own = own_addresses()
    sender = (msg.from_email or '').lower()
    contacts = counterparts(msg, own)
    origin = ctx.get('origin')
    customer = ctx.get('customer')
    if contacts and (sender in contacts or msg.folder == 'sent'):
        email = contacts[0]
        name = msg.from_name if sender == email else ''
    elif customer is not None and customer.email and not (origin and ctx.get('customer_from_origin')):
        email, name = customer.email, customer.name
    elif origin:
        email, name = origin['from'], origin.get('name') or ''
    elif customer is not None and customer.email:
        email, name = customer.email, customer.name
    elif contacts:
        email, name = contacts[0], ''
    else:
        return '', ''
    return email, (f'{name} <{email}>' if name else email)


@staff_member_required
def history_view(request, message_pk):
    """GET: хронологія фактів по листу (замовлення, доставка, листи, CRM); ?ai=1 — ще й підсумок AI."""
    from email_assistant.ai_helper import summarize_history
    from email_assistant.context import build_context, context_text, history_events, state_lines
    from email_assistant.models import EmailMessage

    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    ctx = build_context(msg)
    data = {
        'ok':     True,
        'state':  state_lines(ctx),
        'events': [{'date': d.strftime('%d.%m.%Y') if d else '', 'icon': icon, 'text': text, 'scope': scope}
                   for d, icon, text, scope in history_events(ctx)],
        'links':  [{'label': l['label'], 'url': l['url']} for l in ctx['links']],
    }
    if request.GET.get('ai') == '1':
        rag = _rag_for_ai(request.user, ctx, 'history')
        data['rag'] = rag['note']
        facts = context_text(ctx) + (('\n\n' + rag['facts']) if rag['facts'] else '')
        data['summary'] = summarize_history(ctx['thread_msgs'], account, facts=facts)
        from email_assistant.ai_helper import last_model
        data['model'] = _model_label(last_model()) if last_model() else ''
        if not data['summary']:
            data['summary_error'] = 'AI не відповів — перевірте ключ Anthropic у налаштуваннях AI'
    return JsonResponse(data)


@staff_member_required
def ai_translate(request, message_pk):
    from email_assistant.models import EmailMessage, EmailSettings
    from email_assistant.ai_helper import translate_email

    account  = _get_account(request)
    msg      = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    settings = EmailSettings.get_for_user(request.user)
    target   = request.GET.get('lang', settings.ai_translate_to or 'uk')
    profile  = getattr(request.user, 'profile', None)

    translation = translate_email(msg.body_text or '', target, profile)
    if translation:
        msg.ai_translated   = translation
        msg.ai_translate_to = target
        msg.save(update_fields=['ai_translated', 'ai_translate_to'])
    return JsonResponse({'ok': bool(translation), 'translation': translation,
                         'lang': target})


@staff_member_required
@require_POST
def translate_text_view(request):
    """Translate arbitrary text (e.g. reply draft) to target language."""
    import json
    from email_assistant.ai_helper import translate_email
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    text   = (data.get('text') or '').strip()
    target = data.get('lang') or 'uk'
    if not text:
        return JsonResponse({'ok': False, 'error': 'Текст порожній'})
    profile = getattr(request.user, 'profile', None)
    translation = translate_email(text, target, profile)
    return JsonResponse({'ok': bool(translation), 'translation': translation or '', 'lang': target})


@staff_member_required
@require_POST
def sync_now(request):
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})

    full = request.POST.get('full') == '1'
    auto = request.POST.get('auto') == '1' and not full   # автооновлення відкритої сторінки пошти, не кнопка
    from email_assistant.sync import claim_sync, release_sync
    busy = claim_sync(account.pk, auto=auto, force=full)
    if busy:   # скриньку щойно синхронізували або синхронізують зараз (інша вкладка / програма «Пошта Minerva»)
        return JsonResponse({'ok': True, 'skipped': busy, 'output': ''})
    from django.core.management import call_command
    from io import StringIO
    out = StringIO()
    try:
        kwargs = {'account': account.pk, 'stdout': out, 'stderr': out}
        if full:
            kwargs['all'] = True
        call_command('sync_email', **kwargs)
        return JsonResponse({'ok': True, 'output': out.getvalue()})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})
    finally:
        release_sync(account.pk)


@staff_member_required
def list_imap_folders_view(request):
    """«Папки сервера» в лівій колонці (JSON). Скринька питає їх при кожному відкритті — тож перелік береться зі
    спільного кешу одразу, а сервер IMAP перепитується у фоні, якщо перелік старший за FOLDERS_FRESH (раніше кожне
    відкриття пошти логінилось на IMAP і на 1–3 с займало один із двох процесів gunicorn — перше відкриття листа
    чекало в черзі). Уперше й після створення / перейменування / видалення папки — як раніше, одразу з сервера."""
    account = _get_account(request)
    if not account:
        return JsonResponse({'folders': []})
    import time
    from core.shared_cache import cache
    cached = cache.get(_folders_key(account))
    if cached is not None:
        if time.time() - cached.get('at', 0) > FOLDERS_FRESH and cache.add(_folders_key(account) + ':busy', 1, 120):
            from email_assistant.sync import _start_background

            def _refresh(pk=account.pk):
                from email_assistant.models import EmailAccount
                try:
                    _fetch_imap_folders(EmailAccount.objects.get(pk=pk))
                except Exception as e:  # noqa: BLE001 — лишається попередній перелік
                    logger.warning('list_imap_folders (background) failed: %s', e)
                finally:
                    cache.delete(_folders_key(account) + ':busy')
            _start_background(_refresh)
        return JsonResponse({'folders': _mail_folders(account, cached.get('folders', []))})
    try:
        return JsonResponse({'folders': _mail_folders(account, _fetch_imap_folders(account))})
    except Exception as e:
        logger.warning('list_imap_folders failed: %s', e)
        return JsonResponse({'folders': [], 'error': str(e)})


FOLDERS_FRESH = 300          # с: старіший перелік «Папок сервера» перепитується у фоні
FOLDERS_KEEP = 7 * 24 * 3600


def _folders_key(account) -> str:
    return f'email-imap-folders:{account.pk}'


def _fetch_imap_folders(account) -> list:
    """Папки з сервера IMAP → спільний кеш (list_imap_folders_view)."""
    import time
    from core.shared_cache import cache
    from email_assistant.imap_client import IMAPClient
    with IMAPClient(account) as imap:
        folders = imap.list_folders()
    cache.set(_folders_key(account), {'at': time.time(), 'folders': folders}, FOLDERS_KEEP)
    return folders


def _mail_folders(account, folders) -> list:
    """Без папок Exchange, де не листи (календар, контакти, завдання, нотатки — sync.is_nonmail_folder)."""
    from email_assistant.sync import is_nonmail_folder
    return [f for f in folders if not is_nonmail_folder(f.get('name'), account)]


def _forget_imap_folders(account):
    """Папку створено / перейменовано / видалено — наступний «Папки сервера» одразу з сервера."""
    from core.shared_cache import cache
    cache.delete(_folders_key(account))


@staff_member_required
@require_POST
def sync_imap_folder_view(request):
    """Sync messages from a specific IMAP folder name into DB, then return count."""
    from email_assistant.models import EmailMessage

    account    = _get_account(request)
    imap_folder = request.POST.get('imap_folder', '').strip()
    if not account or not imap_folder:
        return JsonResponse({'ok': False, 'error': 'Параметри відсутні'})
    from email_assistant.sync import is_nonmail_folder
    if is_nonmail_folder(imap_folder, account):   # календар / контакти Exchange: «листів» звідти не беремо
        return JsonResponse({'ok': True, 'created': 0, 'total': 0})

    try:
        from email_assistant.imap_client import IMAPClient
        from email_assistant.models import EmailSettings
        from email_assistant.sync import pull_read_flags, sync_folder
        _lim = None if account.sync_no_limit else account.sync_limit
        with IMAPClient(account) as client:
            new = sync_folder(client, account, imap_folder, limit=_lim)
            if new is None:
                return JsonResponse({'ok': False, 'error': f'Не вдалося відкрити папку {imap_folder}'})
            pull_read_flags(client, account, imap_folder,
                            two_way=EmailSettings.get_for_user(account.user).mark_read_on_server)
        created = len(new)

        count = EmailMessage.objects.filter(
            account=account, imap_folder_name=imap_folder, is_deleted=False,
        ).count()
        return JsonResponse({'ok': True, 'created': created, 'total': count})
    except Exception as e:
        logger.error('sync_imap_folder %s: %s', imap_folder, e)
        return JsonResponse({'ok': False, 'error': str(e)})


@staff_member_required
@require_POST
def sync_all_folders_view(request):
    """Full historical sync: inbox+sent (all time) + all IMAP custom folders."""
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})

    from email_assistant.sync import claim_sync, release_sync
    claim_sync(account.pk, force=True)   # довга синхронізація: автооновлення вкладок чекають її, а не йдуть поруч
    try:
        return _sync_all_folders(account)
    finally:
        release_sync(account.pk)


def _sync_all_folders(account):
    from django.core.management import call_command
    from io import StringIO
    out = StringIO()
    try:
        call_command('sync_email', account=account.pk, stdout=out, stderr=out, **{'all': True})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})

    # Now also sync every selectable IMAP folder (уся історія, яких листів ще немає)
    folder_results = []
    try:
        from email_assistant.imap_client import IMAPClient
        from email_assistant.models import EmailSettings
        from email_assistant.sync import folders_to_sync, pull_read_flags, sync_folder
        two_way = EmailSettings.get_for_user(account.user).mark_read_on_server
        _lim = None if account.sync_no_limit else account.sync_limit
        with IMAPClient(account) as imap:
            for f in folders_to_sync(imap.list_folders(), account):
                try:
                    new = sync_folder(imap, account, f['name'], full=True, limit=_lim)
                    if new is None:
                        folder_results.append({'folder': f['path'], 'error': 'не вдалося відкрити'})
                        continue
                    pull_read_flags(imap, account, f['name'], two_way=two_way)
                    folder_results.append({'folder': f['path'], 'created': len(new)})
                except Exception as e:
                    folder_results.append({'folder': f['path'], 'error': str(e)})
                    logger.warning('sync_all_folders %s: %s', f['name'], e)
    except Exception as e:
        logger.warning('imap list_folders in sync_all: %s', e)

    return JsonResponse({'ok': True, 'output': out.getvalue(), 'folders': folder_results})


@staff_member_required
def unread_count_view(request):
    from email_assistant import desktop
    desktop.keep_session(request)   # програма для Windows опитує лічильник — лишається підключеною
    account = _get_account(request)
    if not account:
        return JsonResponse({'count': 0, 'inbox': 0, 'starred': 0, 'spam': 0})
    unread = _unread_counts(account)   # Вхідні, Важливі, Спам — одним проходом (опитує кожна сторінка Minerva)
    inbox, starred, spam = unread['inbox'], unread['starred'], unread['spam']
    from email_assistant import drafts as _drafts
    data = {'count': inbox, 'inbox': inbox, 'starred': starred, 'spam': spam,
            'drafts': _drafts.count(account), 'latest': _latest_pk(account)}
    if str(request.GET.get('new_after', '')).isdigit():   # програма для Windows: від кого й тема нових листів
        data['new'] = desktop.new_messages(account, int(request.GET['new_after']))
    return JsonResponse(data)


@staff_member_required
@require_POST
def read_all_view(request):
    """✓ Позначити прочитаними всі непрочитані листи списку — та сама папка, пошук і фільтри, що на сторінці
    (параметри адреси: ?folder= &q= &wcat= …), а не лише 30 рядків сторінки. На сервері — як «прочитано» вручну
    (sync.set_read, «Позначати прочитані на IMAP-сервері»); листи попереднього сервера — лише в Minerva."""
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'}, status=400)
    folder = request.GET.get('folder', 'inbox')
    filters = _list_filters(request)
    if _is_drafts_view(folder, filters):
        return JsonResponse({'ok': True, 'marked': 0})
    unread = _list_qs(account, folder, request.GET.get('q', '').strip(), filters).filter(is_read=False)
    marked = 0
    while True:
        chunk = list(unread.only('pk', 'is_read', 'thread_id', 'imap_uid', 'imap_folder_name', 'folder')
                     .order_by('pk')[:READ_ALL_CHUNK])
        if not chunk:
            break
        done = set_read(account, chunk, True)
        marked += done
        if not done:   # нічого не змінилось — не крутимось
            break
    return JsonResponse({'ok': True, 'marked': marked})


@staff_member_required
@require_POST
def toggle_star_view(request, message_pk):
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    msg.is_starred = not msg.is_starred
    msg.save(update_fields=['is_starred'])
    return JsonResponse({'ok': True, 'starred': msg.is_starred})


def _json_body(request) -> dict:
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


@staff_member_required
@require_POST
def importance_view(request, message_pk):
    """❗ Важливо / ‼️ Дуже важливо / звичайний — POST {level: important | urgent | ''} (email_assistant/importance.py)."""
    from email_assistant import importance
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    level = str(_json_body(request).get('level') or '')
    if level not in importance.LEVELS:
        return JsonResponse({'ok': False, 'error': 'Невідомий рівень важливості'}, status=400)
    importance.set_level([msg], level)
    return JsonResponse({'ok': True, 'level': level, 'icon': importance.ICONS.get(level, ''),
                         'label': importance.LABELS[level]})


@staff_member_required
@require_POST
def message_followup_view(request, message_pk):
    """«⏰ Нагадати, якщо немає реакції…» для свого надісланого листа — POST {days, until: reaction | reply}."""
    from email_assistant import followups
    from email_assistant.models import EmailMessage, MailFollowup
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    data = _json_body(request)
    until = MailFollowup.UNTIL_REPLY if data.get('until') == MailFollowup.UNTIL_REPLY else MailFollowup.UNTIL_REACTION
    try:
        f = followups.track_message(msg, int(data.get('days') or followups.DEFAULT_DAYS), until, user=request.user)
    except (TypeError, ValueError) as e:
        return JsonResponse({'ok': False, 'error': str(e) or 'Невірна кількість днів'}, status=400)
    return JsonResponse({'ok': True, 'id': f.pk, 'state': followups.state(f)})


@staff_member_required
@require_POST
def followup_action_view(request, pk):
    """Дії з очікуванням реакції: {action: done | snooze | stop, days}."""
    from email_assistant import followups
    from email_assistant.models import MailFollowup
    account = _get_account(request)
    f = get_object_or_404(MailFollowup, pk=pk, account=account)
    data = _json_body(request)
    try:
        followups.act(f, str(data.get('action') or ''), data.get('days'))
    except (TypeError, ValueError) as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)
    return JsonResponse({'ok': True, 'state': followups.state(f), 'status': f.status})


@staff_member_required
@require_POST
def delete_message_view(request, message_pk):
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)

    if msg.folder == EmailMessage.FOLDER_TRASH:
        msg.is_deleted = True
        msg.save(update_fields=['is_deleted'])
    else:
        # Папка на сервері — та, де лежить саме цей лист (UID унікальний лише в межах папки)
        from email_assistant.sync import default_imap_folder
        imap_folder = default_imap_folder(account, msg)
        msg.trashed_from = msg.folder   # «↩ Відновити» поверне саме сюди
        msg.folder = EmailMessage.FOLDER_TRASH
        msg.save(update_fields=['folder', 'trashed_from'])
        if msg.imap_uid and imap_folder:
            _imap_bg(account.pk, imap_folder, msg.imap_uid, 'trash')

    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def restore_message_view(request, message_pk):
    """«↩ Відновити» лист із Кошика — у папку, з якої його видалили (sync.restore_from_trash)."""
    from email_assistant.models import EmailMessage
    from email_assistant.sync import restore_from_trash
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    return JsonResponse(_restored_response(restore_from_trash(account, [msg])))


def _restored_response(restored: dict) -> dict:
    labels = {key: f'{icon} {label}' for key, label, icon in FOLDERS}
    return {'ok': True, 'restored': sum(restored.values()),
            'folders': [{'folder': f, 'label': labels.get(f, f), 'n': n} for f, n in restored.items()]}


@staff_member_required
@require_POST
def toggle_spam_view(request, message_pk):
    """Спам ↔ не спам. Спам: правило на відправника, решта його листів у Спам, з календаря прибрано (spam.py)."""
    from email_assistant import spam
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    if msg.is_spam:
        spam.unmark(account, [msg])
        return JsonResponse({'ok': True, 'spam': False, 'auto_rule': None})
    result = spam.mark(account, [msg])
    return JsonResponse({'ok': True, 'spam': True, 'auto_rule': ', '.join(result['keys']) or None,
                         'more': result['more'], 'calendar': result['calendar']})


@staff_member_required
@require_POST
def archive_thread_view(request, thread_pk):
    from email_assistant.models import EmailThread
    account = _get_account(request)
    thread = get_object_or_404(EmailThread, pk=thread_pk, account=account)
    thread.is_archived = True
    thread.save(update_fields=['is_archived'])
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def unarchive_thread_view(request, thread_pk):
    from email_assistant.models import EmailThread
    account = _get_account(request)
    thread = get_object_or_404(EmailThread, pk=thread_pk, account=account)
    thread.is_archived = False
    thread.save(update_fields=['is_archived'])
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def ai_grammar_check(request):
    """Check and fix grammar in email body."""
    import json as _json
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    text    = data.get('text', '').strip()
    profile = getattr(request.user, 'profile', None)
    from email_assistant.ai_helper import check_grammar
    return JsonResponse(check_grammar(text, profile))


@staff_member_required
def crm_contacts_view(request):
    """Return merged CRM + address-book contacts as JSON; ?q= — пошук для підказок у полях Кому/Копія."""
    q = request.GET.get('q', '').strip()
    if q:
        return JsonResponse({'contacts': _search_contacts(request, q)})
    return JsonResponse({'contacts': _crm_contacts(request.user)})


@staff_member_required
def address_suggest_view(request):
    """Підказки адрес для «Копія (CC)» / «Кому» групами (email_assistant/address_suggest.py): ?q= — частина або
    ціле слово, ?msg= — лист, до якого пишемо (лише з ваших скриньок), ?to= — адреси «Кому», ?exclude= — уже вписані."""
    from email_assistant import address_suggest
    from email_assistant.models import EmailMessage
    message = None
    pk = (request.GET.get('msg') or '').strip()
    if pk.isdigit():
        message = (EmailMessage.objects.filter(pk=int(pk), account__user=request.user)
                   .select_related('account').first())
    groups = address_suggest.suggest(request.user, request.GET.get('q', '')[:100], message,
                                     request.GET.get('to', '')[:4000], request.GET.get('exclude', '')[:4000])
    return JsonResponse({'groups': groups})


def _search_contacts(request, q: str, limit: int = 15) -> list:
    """
    Адреси для підказки: адресна книга (кому вже писали), клієнти CRM (ім'я, email, компанія)
    і всі, від кого приходили листи. Спершу ті, у кого email/ім'я починається з введеного.
    """
    from django.db.models import Q
    from email.utils import parseaddr
    from crm.models import Customer
    from email_assistant.models import EmailContact, EmailMessage

    found = {}

    def add(email, name, source):
        email = parseaddr(email or '')[1].strip()
        if '@' not in email:
            return
        key = email.lower()
        if key not in found:
            found[key] = {'email': email, 'name': (name or '').strip(), 'source': source}

    for c in (EmailContact.objects.filter(user=request.user)
              .filter(Q(email__icontains=q) | Q(name__icontains=q))
              .order_by('-use_count')[:limit]):
        add(c.email, c.name, 'адресна книга')
    for c in (Customer.objects.exclude(email='')
              .filter(Q(email__icontains=q) | Q(name__icontains=q) | Q(company__icontains=q))[:limit]):
        add(c.email, c.name if not c.company or c.company == c.name else f'{c.name} ({c.company})', 'клієнт CRM')
    account = _get_account(request)
    if account:
        for row in (EmailMessage.objects.filter(account=account, is_spam=False)
                    .filter(Q(from_email__icontains=q) | Q(from_name__icontains=q))
                    .values('from_email', 'from_name').order_by('-sent_at')[:limit * 4]):
            add(row['from_email'], row['from_name'], 'листувались')

    ql = q.lower()

    def rank(c):
        email, name = c['email'].lower(), c['name'].lower()
        return (0 if email.startswith(ql) or name.startswith(ql) else 1, email)
    return sorted(found.values(), key=rank)[:limit]


@staff_member_required
@require_POST
def ai_generate_email(request):
    """Generate email subject + body from a natural-language prompt."""
    import json as _json
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})

    prompt = data.get('prompt', '').strip()
    if not prompt:
        return JsonResponse({'ok': False, 'error': 'Введіть опис листа'})

    account = _get_account(request)
    profile = getattr(request.user, 'profile', None)

    from email_assistant.ai_helper import generate_from_prompt
    return JsonResponse(generate_from_prompt(prompt, account, profile))


@staff_member_required
@require_POST
def schedule_email_api(request):
    """«⏰ Пізніше»: лист у чергу send_scheduled. Форма листа (multipart, як «Відправити») — разом із вкладеннями:
    файли з комп'ютера зберігаються в MEDIA, документи Minerva (order:/msg:/offer:) — посиланням, файл читається
    під час відправки; файли чернетки (draft:) копіюються, а сама чернетка прибирається. JSON — без вкладень."""
    import json as _json
    from django.utils.dateparse import parse_datetime
    from django.utils import timezone
    from email_assistant import attachments
    from email_assistant.models import ScheduledEmail

    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})

    is_json = (request.content_type or '').startswith('application/json')
    if is_json:
        try:
            data = _json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
        reply_to = None
    else:
        data = request.POST
        reply_to = _form_reply_to(request, account)

    to_raw       = (data.get('to') or '').strip()
    subject      = (data.get('subject') or '').strip()
    if not subject and reply_to:   # як у «Відправити»: відповідь без теми — тема листа, на який відповідаємо
        subject = _reply_subject(reply_to.subject)
    body         = data.get('body') or ''
    body_html    = (data.get('body_html') or '').strip()
    scheduled_at = data.get('scheduled_at') or ''

    if not to_raw or not subject or not scheduled_at:
        return JsonResponse({'ok': False,
                             'error': 'Вкажіть отримувача, тему і час відправки'})

    dt = parse_datetime(scheduled_at)
    if not dt:
        return JsonResponse({'ok': False, 'error': 'Невірний формат дати'})
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    if dt <= timezone.now():
        return JsonResponse({'ok': False,
                             'error': 'Час відправки має бути в майбутньому'})

    to_list   = [e.strip() for e in to_raw.split(',') if e.strip()]
    cc_list   = [e.strip() for e in (data.get('cc') or '').split(',') if e.strip()]

    items = []
    if not is_json:
        items, error = attachments.from_form(account, request.POST.getlist('att_ref'),
                                             request.POST.getlist('att_ref_name'),
                                             request.FILES.getlist('attachments'), check=True)
        if error:
            return JsonResponse({'ok': False, 'error': error})

    from email_assistant.followups import stored as _followup_stored
    scheduled = ScheduledEmail.objects.create(
        account=account, subject=subject,
        to_emails=to_list, cc_emails=cc_list,
        body=body, body_html=body_html, attachments=items, reply_to=reply_to,
        scheduled_at=dt, trigger='manual',
        send_options=_followup_stored(data),   # ❗ / 📬 / ⏰ — застосує send_scheduled
    )
    _save_contacts(request.user, to_list + cc_list)
    if not is_json and request.POST.get('draft_pk'):   # чернетку заплановано — у листа свої копії файлів
        from email_assistant import drafts as _drafts
        _drafts.discard(account, request.POST['draft_pk'], how='scheduled', text=body, scheduled=scheduled)

    return JsonResponse({
        'ok':          True,
        'id':          scheduled.pk,
        'attachments': len(items),
        'scheduled_at': dt.strftime('%d.%m.%Y %H:%M'),
    })


# ── Attachment serving ─────────────────────────────────────────────────────

# Вкладення — чужий файл з адреси Minerva: у вкладці браузера (inline) — лише формати, що не виконують код.
# text/html, image/svg+xml, XML, JS і решта — лише завантаженням; текст — завжди як text/plain.
INLINE_TYPES = frozenset({'application/pdf', 'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'text/plain'})
ATTACHMENT_CSP = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
# Виняток — PDF у вкладці: Chrome / Edge не показують PDF у документі з sandbox («заблоковано Chrome»), а PDF з
# явним типом і nosniff HTML-ом не стане; переглядач PDF працює окремо від сторінок Minerva.


def _is_previewable(content_type: str) -> bool:
    return (content_type or '').split(';')[0].strip().lower() in INLINE_TYPES


def _attachment_response(data, name, content_type, force_download=False):
    """Відповідь з вкладенням листа: тип — лише з безпечного переліку для перегляду, решта — завантаженням;
    nosniff і CSP sandbox — браузер не вгадує HTML і нічого не виконує від імені Minerva. Тип відправника не з
    переліку (PDF надіслали як application/octet-stream) — за першими байтами файлу: лише PDF і картинки."""
    from django.utils.http import content_disposition_header
    from email_assistant.imap_client import safe_content_type, sniff_content_type
    ctype = safe_content_type(content_type)
    if not _is_previewable(ctype):
        ctype = sniff_content_type(data) or ctype
    inline = not force_download and _is_previewable(ctype)
    if ctype == 'text/plain':
        ctype = 'text/plain; charset=utf-8'
    elif not inline:
        ctype = 'application/octet-stream'
    resp = HttpResponse(data, content_type=ctype)
    resp['Content-Disposition'] = content_disposition_header(not inline, name or 'attachment')
    resp['X-Content-Type-Options'] = 'nosniff'
    if not (inline and ctype == 'application/pdf'):
        resp['Content-Security-Policy'] = ATTACHMENT_CSP
    resp['Referrer-Policy'] = 'no-referrer'
    return resp


@staff_member_required
def attachment_download_view(request, message_pk, index):
    """Serve an email attachment: from saved file or fetched live from IMAP."""
    from email_assistant.models import EmailMessage

    account = _get_account(request)
    msg     = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    atts    = msg.attachments or []
    if index >= len(atts):
        return HttpResponse('Вкладення не знайдено', status=404)

    att          = atts[index]
    name         = att.get('name', 'attachment')
    content_type = att.get('content_type', 'application/octet-stream')
    force_dl     = request.GET.get('download') == '1'

    from email_assistant.attachments import attachment_bytes
    try:
        data = attachment_bytes(account, msg, index)
    except Exception as e:
        logger.warning('attachment fetch msg=%s idx=%s: %s', message_pk, index, e)
        data = None
    if data:
        return _attachment_response(data, name, content_type, force_download=force_dl)

    return HttpResponse('Файл не знайдено. Пересинхронізуйте пошту.', status=404)


# ── IMAP folder management ──────────────────────────────────────────────────

@staff_member_required
@require_POST
def imap_create_folder_view(request):
    account = _get_account(request)
    name = request.POST.get('name', '').strip()
    if not account or not name:
        return JsonResponse({'ok': False, 'error': 'Вкажіть назву папки'})
    try:
        from email_assistant.imap_client import IMAPClient
        with IMAPClient(account) as imap:
            result = imap.create_folder(name)
        if result is True:
            _forget_imap_folders(account)
            return JsonResponse({'ok': True})
        return JsonResponse({'ok': False, 'error': str(result) if result else 'Сервер відхилив запит'})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


@staff_member_required
@require_POST
def imap_rename_folder_view(request):
    account = _get_account(request)
    old_name = request.POST.get('old_name', '').strip()
    new_name = request.POST.get('new_name', '').strip()
    if not account or not old_name or not new_name:
        return JsonResponse({'ok': False, 'error': 'Вкажіть стару і нову назву'})
    try:
        from email_assistant.imap_client import IMAPClient
        with IMAPClient(account) as imap:
            result = imap.rename_folder(old_name, new_name)
        if result is True:
            _forget_imap_folders(account)
            from email_assistant.models import EmailMessage
            EmailMessage.objects.filter(
                account=account, imap_folder_name=old_name
            ).update(imap_folder_name=new_name)
            return JsonResponse({'ok': True})
        return JsonResponse({'ok': False, 'error': str(result) if result else 'Сервер відхилив запит'})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


@staff_member_required
@require_POST
def imap_delete_folder_view(request):
    account = _get_account(request)
    name = request.POST.get('name', '').strip()
    if not account or not name:
        return JsonResponse({'ok': False, 'error': 'Вкажіть назву папки'})
    try:
        from email_assistant.imap_client import IMAPClient
        with IMAPClient(account) as imap:
            result = imap.delete_folder(name)
        if result is True:
            _forget_imap_folders(account)
            from email_assistant.models import EmailMessage
            EmailMessage.objects.filter(
                account=account, imap_folder_name=name
            ).update(imap_folder_name='')
            return JsonResponse({'ok': True})
        return JsonResponse({'ok': False, 'error': str(result) if result else 'Сервер відхилив запит'})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


# ── Email export / import ───────────────────────────────────────────────────

@staff_member_required
def export_emails_view(request):
    """Download all emails as .eml files in a zip archive."""
    import zipfile, io, email as email_lib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    from email_assistant.models import EmailMessage

    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})

    folder_filter = request.GET.get('folder')
    qs = EmailMessage.objects.filter(account=account, is_deleted=False)
    if folder_filter:
        qs = qs.filter(imap_folder_name=folder_filter)
    qs = qs.order_by('-sent_at')[:500]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for msg in qs:
            if msg.body_html:
                eml = MIMEMultipart('alternative')
                eml.attach(MIMEText(msg.body_text or '', 'plain', 'utf-8'))
                eml.attach(MIMEText(msg.body_html, 'html', 'utf-8'))
            else:
                eml = MIMEText(msg.body_text or '', 'plain', 'utf-8')
            eml['Subject'] = msg.subject or '(no subject)'
            eml['From']    = msg.from_email or ''
            eml['To']      = ', '.join(msg.to_emails or [])
            if msg.cc_emails:
                eml['Cc'] = ', '.join(msg.cc_emails)
            if msg.message_id:
                eml['Message-ID'] = msg.message_id
            if msg.sent_at:
                from email.utils import format_datetime
                eml['Date'] = format_datetime(msg.sent_at)
            safe = ''.join(c for c in (msg.subject or 'email')[:40] if c.isalnum() or c in ' -_')
            fname = f"{msg.pk}_{safe}.eml"
            zf.writestr(fname, eml.as_string())

    buf.seek(0)
    resp = HttpResponse(buf.read(), content_type='application/zip')
    resp['Content-Disposition'] = 'attachment; filename="emails_export.zip"'
    return resp


@staff_member_required
@require_POST
def mark_read_api(request, message_pk):
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    set_read(account, [msg], True)
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def mark_unread_api(request, message_pk):
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    set_read(account, [msg], False)
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def set_category_view(request, message_pk):
    """POST {category, scope: sender|domain}: віднести лист до категорії й запам'ятати для контакту."""
    import json as _json
    from email_assistant.categorize import remember_category
    from email_assistant.models import EmailMessage
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    category = data.get('category') or ''
    if category and category not in dict(EmailMessage.CATEGORY_CHOICES):
        return JsonResponse({'ok': False, 'error': 'Невідома категорія'})
    key, changed = remember_category(msg, category, 'domain' if data.get('scope') == 'domain' else 'sender')
    if key is None:
        return JsonResponse({'ok': False, 'error': 'Внутрішній лист — немає зовнішнього співрозмовника'})
    msg.refresh_from_db(fields=['category'])
    return JsonResponse({'ok': True, 'key': key, 'changed': changed,
                         'category': msg.category, 'label': msg.get_category_display()})


@staff_member_required
@require_POST
def set_work_category_view(request, message_pk):
    """POST {category: pk | '' | 'new', name, scope: sender|domain|thread, mode: add|only|remove|primary|rules}:
    свої категорії (DigiKey, магазин…) — лист може бути в кількох. sender / domain — правило категорії для
    співрозмовника, thread — лише ця гілка; add — додати, only — «лише ця», remove — прибрати, primary —
    основна для гілки, rules — «↺ За правилами» (work_categories.py)."""
    import json as _json
    from email_assistant import work_categories
    from email_assistant.models import EmailMessage, MailCategory
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    value = str(data.get('category') or '')
    if value == 'new':
        name = (data.get('name') or '').strip()[:80]
        if not name:
            return JsonResponse({'ok': False, 'error': 'Вкажіть назву категорії'})
        if not request.user.has_perm('email_assistant.add_mailcategory'):
            return JsonResponse({'ok': False, 'error': 'Немає права створювати категорії'}, status=403)
        category = MailCategory.objects.filter(name__iexact=name).first() or MailCategory.objects.create(
            name=name, icon=(data.get('icon') or '🏷')[:8], order=MailCategory.objects.count())
    elif value.isdigit():
        category = get_object_or_404(MailCategory, pk=int(value))
    else:
        category = None
    scope = data.get('scope') if data.get('scope') in ('sender', 'domain', 'thread') else 'sender'
    mode = data.get('mode') if data.get('mode') in ('add', 'only', 'remove', 'primary', 'rules') else 'add'
    if mode == 'rules':
        result = work_categories.reset_thread(msg)
    elif category is None and mode in ('remove', 'primary'):
        return JsonResponse({'ok': False, 'error': 'Виберіть категорію'})
    elif mode == 'primary':
        result = work_categories.set_primary(msg, category)
    else:
        result = work_categories.set_for_message(msg, category, scope, mode)
    return JsonResponse({'ok': True, **result, 'id': msg.work_category_id,
                         'color': msg.work_category.color if msg.work_category_id else ''})


_SETTINGS_TOGGLES = {'mark_read_on_server', 'nav_project_codes', 'sender_logos', 'nav_icons'}
_SETTINGS_CHOICES = {'ai_model', 'rag_mode', 'nav_sort', 'attachments_to_docs'}


def _model_label(model_id: str) -> str:
    """Назва моделі для інтерфейсу: «Claude Opus 5.5» замість claude-opus-5-5."""
    from email_assistant.models import EmailSettings
    label = dict(EmailSettings.AI_MODEL_CHOICES).get(model_id, '')
    if label:
        return label.split(' — ')[0]
    # моделі роутера «Автоматично»: claude-haiku-4-5-20251001 → Claude Haiku 4.5
    import re as _re
    m = _re.match(r'claude-(opus|sonnet|haiku|fable)-(\d+)-(\d+)', model_id or '')
    return f'Claude {m.group(1).title()} {m.group(2)}.{m.group(3)}' if m else model_id


@staff_member_required
def sender_logo_view(request, domain):
    """Логотип відправника (email_assistant/logos.py): копія — одразу; ще немає — шукається у фоні, а поки 404
    (у кружку лишається буква)."""
    from django.http import FileResponse, Http404
    from email_assistant import logos
    from email_assistant.models import EmailSettings
    domain = (domain or '').lower()
    if not EmailSettings.get_for_user(request.user).sender_logos:
        raise Http404
    own = logos.custom_map().get(domain)   # свій значок адреси / домену
    if own is not None:
        if own[0] == logos.LETTER:
            raise Http404
        if own[0].endswith('.' + logos.ICON):   # стандартний значок — SVG малює Minerva (емодзі на кружку)
            response = HttpResponse(logos.icon_svg(own[0]), content_type='image/svg+xml')
            response['X-Content-Type-Options'] = 'nosniff'
            response['Cache-Control'] = 'private, max-age=604800'
            return response
        response = FileResponse(open(own[0], 'rb'), content_type=logos.content_type(own[0]))
        response['Cache-Control'] = 'private, max-age=604800'   # адреса з ?v=<час зміни>
        return response
    if logos.domain_for('x@' + domain) != domain:
        raise Http404
    found = logos.cached(domain)
    if found is None:
        logos.start(domain)
        raise Http404
    response = FileResponse(open(found[0], 'rb'), content_type=found[1])
    response['Cache-Control'] = 'private, max-age=604800'
    return response


@staff_member_required
@require_POST
def sender_logo_set_view(request):
    """🖼 «Значок відправника»: POST key (адреса або домен) + file — свій (round=1 — з редактора у вікні: кружок
    PNG) / action=icon — стандартний / letter — буква / auto — назад. Великий файл Minerva зменшує сама."""
    from email_assistant import logos
    try:
        if request.POST.get('action') == 'upload':
            f = request.FILES.get('file')
            if f is None:
                return JsonResponse({'ok': False, 'error': 'Виберіть зображення'})
            state = logos.set_custom(request.POST.get('key'), f.read(logos.UPLOAD_MAX + 1),
                                     round_=request.POST.get('round') == '1')
        elif request.POST.get('action') == 'icon':
            state = logos.set_custom(request.POST.get('key'), icon=request.POST.get('icon', ''),
                                     color=request.POST.get('color', ''))
            if state != 'icon':
                return JsonResponse({'ok': False, 'error': 'Виберіть значок'})
        else:
            state = logos.set_custom(request.POST.get('key'), letter=request.POST.get('action') == 'letter')
    except ValueError as e:
        return JsonResponse({'ok': False, 'error': str(e)})
    return JsonResponse({'ok': True, 'state': state})


@staff_member_required
@require_POST
def settings_toggle_view(request):
    """POST {field, value}: швидкі перемикачі EmailSettings з інтерфейсу пошти."""
    import json as _json
    from email_assistant.models import EmailSettings
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    field = data.get('field')
    es = EmailSettings.get_for_user(request.user)
    if field in _SETTINGS_CHOICES:
        value = str(data.get('value') or '')
        if value not in dict(es._meta.get_field(field).choices):
            return JsonResponse({'ok': False, 'error': 'Невідоме значення'})
        setattr(es, field, value)
        es.save(update_fields=[field])
        return JsonResponse({'ok': True, field: value})
    if field not in _SETTINGS_TOGGLES:
        return JsonResponse({'ok': False, 'error': 'Невідоме налаштування'})
    setattr(es, field, bool(data.get('value')))
    es.save(update_fields=[field])
    return JsonResponse({'ok': True, field: getattr(es, field)})


@staff_member_required
def attachments_to_docs_view(request):
    """«📥 Зберегти вкладення за 30 днів»: POST — запустити у фоні (листи своїх скриньок з документами → документи
    замовлень / проєктів, email_assistant/attachment_docs.py), GET — хід."""
    from email_assistant import attachment_docs
    from email_assistant.models import EmailSettings
    if request.method != 'POST':
        return JsonResponse({'ok': True, **attachment_docs.state(request.user)})
    if EmailSettings.get_for_user(request.user).attachments_to_docs == attachment_docs.OFF:
        return JsonResponse({'ok': False, 'error': 'Спершу виберіть, куди зберігати вкладення'})
    try:
        days = max(1, min(int(request.POST.get('days') or attachment_docs.RECENT_DAYS), 365))
    except ValueError:
        days = attachment_docs.RECENT_DAYS
    started = attachment_docs.start_recent(request.user, days)
    return JsonResponse({'ok': True, 'started': started, **attachment_docs.state(request.user)})


@staff_member_required
def rules_list(request):
    """Return JSON list of email rules for this account."""
    from email_assistant.models import EmailRule
    account = _get_account(request)
    if not account:
        return JsonResponse({'rules': []})
    rules = list(account.rules.filter(is_active=True).values(
        'id', 'name', 'condition_field', 'condition_op',
        'condition_value', 'action', 'action_value', 'is_active',
    ))
    return JsonResponse({'rules': rules})


@staff_member_required
@require_POST
def create_rule_api(request):
    """Create an EmailRule from POST data."""
    import json as _json
    from email_assistant.models import EmailRule
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    name = data.get('name', '').strip()
    cond_field = data.get('condition_field', 'from_email')
    cond_op    = data.get('condition_op',    'contains')
    cond_val   = data.get('condition_value', '').strip()
    action     = data.get('action',          'mark_read')
    action_val = data.get('action_value',    '').strip()
    if not name or not cond_val:
        return JsonResponse({'ok': False, 'error': 'Вкажіть назву і значення умови'})
    rule = EmailRule.objects.create(
        account=account, name=name,
        condition_field=cond_field, condition_op=cond_op, condition_value=cond_val,
        action=action, action_value=action_val,
    )
    # Retroactively apply spam rule to existing inbox messages
    if action == EmailRule.ACTION_MARK_SPAM:
        from email_assistant.models import EmailMessage
        for msg in EmailMessage.objects.filter(account=account, folder='inbox', is_spam=False, is_deleted=False).iterator():
            if rule.matches(msg):
                rule.apply_to(msg)
    return JsonResponse({'ok': True, 'id': rule.pk})


@staff_member_required
@require_POST
def bulk_action_view(request):
    """Bulk actions on multiple messages: read/unread/delete/archive/spam."""
    import json as _json
    from email_assistant.models import EmailMessage, EmailThread
    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'})
    action = data.get('action', '')
    pks = [int(p) for p in (data.get('pks') or []) if str(p).isdigit()]
    if not pks or action not in ('read', 'unread', 'delete', 'archive', 'spam', 'unspam', 'restore'):
        return JsonResponse({'ok': False, 'error': 'Невірні параметри'})
    msgs = EmailMessage.objects.filter(pk__in=pks, account=account)
    if action in ('read', 'unread'):
        set_read(account, list(msgs), action == 'read')
    elif action == 'delete':
        # Як одиночне видалення: спершу в Кошик (і в Кошик на сервері), з Кошика — назовсім
        from email_assistant.sync import default_imap_folder
        to_trash = list(msgs.exclude(folder=EmailMessage.FOLDER_TRASH))
        _imap_bg_many(account, [(default_imap_folder(account, m), m.imap_uid)
                                for m in to_trash if m.imap_uid], 'trash')
        msgs.filter(folder=EmailMessage.FOLDER_TRASH).update(is_deleted=True)
        from django.db.models import F
        EmailMessage.objects.filter(pk__in=[m.pk for m in to_trash]).update(   # trashed_from — стара папка
            folder=EmailMessage.FOLDER_TRASH, trashed_from=F('folder'))
    elif action == 'restore':   # «↩ Відновити» з Кошика — кожен лист у свою папку
        from email_assistant.sync import restore_from_trash
        return JsonResponse(_restored_response(restore_from_trash(account, list(msgs))))
    elif action == 'spam':
        from email_assistant import spam
        result = spam.mark(account, list(msgs))
        return JsonResponse({'ok': True, 'more': result['more'], 'calendar': result['calendar'],
                             'keys': result['keys']})
    elif action == 'unspam':
        from email_assistant import spam
        spam.unmark(account, list(msgs.filter(is_spam=True)))
    elif action == 'archive':
        tpk_set = set(msgs.exclude(thread=None).values_list('thread_id', flat=True))
        if tpk_set:
            EmailThread.objects.filter(pk__in=tpk_set, account=account).update(is_archived=True)
    if action in ('delete', 'spam', 'unspam'):
        from email_assistant.knowledge_hook import touch
        touch(pks)   # масовий .update() без сигналів → база знань
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def delete_rule(request, rule_pk):
    from email_assistant.models import EmailRule
    account = _get_account(request)
    rule = get_object_or_404(EmailRule, pk=rule_pk, account=account)
    rule.delete()
    return JsonResponse({'ok': True})


@staff_member_required
@require_POST
def create_rule_from_message(request, message_pk):
    """Quick-create a rule from a message's sender."""
    import json as _json
    from email_assistant.models import EmailMessage, EmailRule
    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        data = {}
    action     = data.get('action',     'mark_read')
    action_val = data.get('action_value','')
    cond_field = data.get('condition_field', 'from_email')
    cond_op    = data.get('condition_op',    'contains')
    cond_val   = data.get('condition_value', msg.from_email)
    name = data.get('name') or f'Від {msg.from_name or msg.from_email}'
    rule = EmailRule.objects.create(
        account=account, name=name[:200],
        condition_field=cond_field, condition_op=cond_op,
        condition_value=cond_val[:500],
        action=action, action_value=action_val[:200],
    )
    return JsonResponse({'ok': True, 'id': rule.pk, 'name': rule.name})


@staff_member_required
@require_POST
def create_task_from_email(request, message_pk):
    """Create a CalendarEvent task from an email."""
    import json as _json
    from email_assistant.models import EmailMessage
    from calendar_app.models import CalendarEvent
    from django.utils.dateparse import parse_datetime
    from django.utils import timezone as tz

    account = _get_account(request)
    msg = get_object_or_404(EmailMessage, pk=message_pk, account=account)
    try:
        data = _json.loads(request.body or b'{}')
    except ValueError:
        data = {}

    title = (data.get('title') or msg.subject or 'Завдання з листа')[:300]
    desc  = (data.get('description') or '')[:500]
    dt_str = data.get('start_at', '')
    try:
        dt = parse_datetime(dt_str)
        if dt is None:
            raise ValueError
        if tz.is_naive(dt):
            dt = tz.make_aware(dt)
    except Exception:   # без дати — завтра о 09:00 за місцевим часом (не UTC)
        from datetime import datetime as _dt, time as _time, timedelta
        dt = tz.make_aware(_dt.combine(tz.localdate() + timedelta(days=1), _time(9, 0)))

    ev = CalendarEvent.objects.create(
        user=request.user,
        title=title,
        description=desc,
        event_type=CalendarEvent.TYPE_EMAIL,
        start_at=dt,
        email_message=msg,
        remind_minutes_before=60,
    )
    return JsonResponse({'ok': True, 'event_id': ev.pk, 'title': ev.title,
                         'start': tz.localtime(ev.start_at).strftime('%d.%m.%Y %H:%M')})


@staff_member_required
@require_POST
def import_emails_view(request):
    """Import .eml files (or .zip of .emls) into the account."""
    import zipfile, io, email as email_lib
    from email.utils import parseaddr, parsedate_to_datetime
    from email.header import decode_header as _dh
    from email_assistant.models import EmailMessage

    account = _get_account(request)
    if not account:
        return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})

    def _ds(raw):
        if not raw:
            return ''
        parts = _dh(raw)
        result = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                result.append(chunk.decode(enc or 'utf-8', errors='replace'))
            else:
                result.append(str(chunk))
        return ' '.join(result).strip()

    def _save_eml(raw_bytes):
        try:
            msg = email_lib.message_from_bytes(raw_bytes)
            msg_id = (msg.get('Message-ID') or '').strip()
            subject = _ds(msg.get('Subject', ''))
            from_name, from_email = parseaddr(msg.get('From', ''))
            from_name  = _ds(from_name)
            from_email = from_email.lower()
            from email_assistant.imap_client import parse_addresses
            to_list    = parse_addresses(msg.get('To', ''))
            cc_list    = parse_addresses(msg.get('Cc', ''))
            try:
                from django.utils import timezone as tz
                from datetime import timezone as dt_tz
                sent_at = parsedate_to_datetime(msg.get('Date', ''))
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=dt_tz.utc)
            except Exception:
                from django.utils import timezone as tz
                sent_at = tz.now()
            if msg_id and EmailMessage.objects.filter(account=account, message_id=msg_id).exists():
                return False
            from email_assistant.imap_client import _get_body
            text_body, html_body = _get_body(msg)
            import hashlib
            import re as _re
            from email_assistant.sync import get_or_create_thread
            in_reply_to = (msg.get('In-Reply-To') or '').strip()
            thread = get_or_create_thread(account, {
                'subject': subject, 'from_email': from_email, 'to_emails': to_list, 'cc_emails': cc_list,
                'message_id': msg_id, 'in_reply_to': in_reply_to, 'sent_at': sent_at,
                'references': _re.findall(r'<[^<>\s]+>', str(msg.get('References', '') or '')),
            })
            EmailMessage.objects.create(
                account=account, thread=thread, folder='inbox',
                # без UID: унікальна «папка» на кожен файл (інакше другий імпорт конфліктує з першим)
                imap_folder_name=(EML_FOLDER_PREFIX + (msg_id or hashlib.sha1(raw_bytes).hexdigest()))[:200],
                message_id=msg_id, in_reply_to=in_reply_to[:500], subject=subject,
                from_email=from_email, from_name=from_name,
                to_emails=to_list, cc_emails=cc_list, body_text=text_body, body_html=html_body,
                is_read=True, sent_at=sent_at,
            )
            return True
        except Exception as e:
            logger.warning('import_eml failed: %s', e)
            return False

    uploaded = request.FILES.get('file')
    if not uploaded:
        return JsonResponse({'ok': False, 'error': 'Файл не вибрано'})

    created = 0
    name = uploaded.name.lower()
    raw = uploaded.read()

    if name.endswith('.zip'):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                for fname in zf.namelist():
                    if fname.lower().endswith('.eml'):
                        if _save_eml(zf.read(fname)):
                            created += 1
        except Exception as e:
            return JsonResponse({'ok': False, 'error': f'Помилка zip: {e}'})
    elif name.endswith('.eml'):
        if _save_eml(raw):
            created = 1
    else:
        return JsonResponse({'ok': False, 'error': 'Підтримуються файли .eml або .zip'})

    return JsonResponse({'ok': True, 'created': created})
