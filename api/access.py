"""
api/access.py — хто може ключі REST API й MCP: два особливі права людини (core.utils.user_can):

  • 🔑 «Ключі API» (`can_api`) — створювати свої 🔒 ключі REST API й користуватися ними;
  • 🔌 «MCP (AI-агенти)» (`can_mcp`) — підключати Claude, ChatGPT та інших агентів: ключ з правами агента
    («🤖 Агент (MCP) — від імені кого» = людина) або OAuth «Дозволити».

За роллю — лише адміністратор; іншим дає адміністратор на сторінці «👁 Як бачить Minerva» (⭐ Особливі права).
Де діє: сторінка «API ключі» (APIKeyAdmin — хто додає, які права ключа, свої / усі ключі), REST-запит особистим
ключем (HasAPIKeyScope → `rest_refusal`: власник без 🔑 — відмова), MCP і інструменти агента через REST
(`mcp_refusal` у api/mcp.py і api/files._person), OAuth (api/oauth.can_authorize). Спільні ключі (сайт магазину,
RAG, інтеграції) працюють, як і раніше: їх веде адміністратор.

Людина з 🔑 / 🔌, але без розділу «REST API» у ролі, бачить на сторінці «API ключі» лише свої ключі й дає їм лише
права своїх розділів (замовлення — «Продажі», клієнти — «CRM»…); службові права (база знань, наради, кабінет
покупців, вебхуки) — лише з розділом «REST API».
"""
from core.utils import is_minerva_admin, user_can

AGENT_SCOPES = ("agent:read", "agent:write")
# Ресурс права ключа → розділ Minerva, без якого людина (без розділу «REST API») не дасть його своєму ключу
SCOPE_MODULES = {"orders": "sales", "products": "inventory", "customers": "crm", "stock": "inventory",
                 "shipments": "shipping", "purchases": "inventory", "packaging": "shipping", "shop": "shop"}
NO_API = "Немає права «🔑 Ключі API» — його дає адміністратор на сторінці «👁 Як бачить Minerva»."
NO_MCP = "Немає права «🔌 MCP (AI-агенти)» — його дає адміністратор на сторінці «👁 Як бачить Minerva»."


def can_api(user) -> bool:
    return bool(user is not None and user.is_active and user_can(user, "api"))


def can_mcp(user) -> bool:
    return bool(user is not None and user.is_active and user_can(user, "mcp"))


def module_access(user, app_label: str):
    """Хук ModuleAccessMiddleware (settings.MODULE_ACCESS_HOOKS): «API ключі» відкриваються тому, хто має 🔑 чи 🔌,
    навіть без розділу «REST API» у ролі (інші сторінки розділу — ні, див. `full_section`). None — не вирішує."""
    if app_label == "api" and (can_api(user) or can_mcp(user)):
        return True
    return None


def full_section(user) -> bool:
    """Розділ «REST API» відкрито роллю / пакетом / ручним списком (не лише правом на свої ключі): усі ключі,
    журнал API, вебхуки, програми OAuth."""
    if is_minerva_admin(user):
        return True
    from core.models import ModuleRegistry
    try:
        allowed = user.profile.get_allowed_modules()
    except Exception:  # noqa: BLE001
        return False
    return ModuleRegistry.check_active("api") and (allowed == "__all__" or "api" in (allowed or []))


def _module_ok(user, module: str, mode: str) -> bool:
    from core.permissions import module_allowed
    if not module_allowed(user, module):
        return False
    if mode == "read":
        return True
    try:
        ops = user.profile.get_allowed_operations(module)
    except Exception:  # noqa: BLE001
        return False
    return ops == "__all__" or "add" in (ops or []) or "change" in (ops or [])


def scope_allowed(user, scope: str) -> bool:
    """Чи може людина дати це право ключу."""
    if scope in AGENT_SCOPES:
        return can_mcp(user)
    if not can_api(user):
        return False
    if full_section(user):
        return True
    resource, _, mode = scope.partition(":")
    module = SCOPE_MODULES.get(resource)
    return bool(module) and _module_ok(user, module, mode)


def scope_choices(user) -> list:
    from api.models import SCOPE_CHOICES
    return [(value, label) for value, label in SCOPE_CHOICES if scope_allowed(user, value)]


def merge_scopes(user, current, selected) -> list:
    """Права ключа після збереження: вибране людиною (лише дозволене їй) + права, яких вона не може ні дати, ні
    зняти (їх ставив адміністратор) — лишаються як були."""
    allowed = {v for v, _l in scope_choices(user)}
    keep = [s for s in (current or []) if s not in allowed]
    return keep + [s for s in (selected or []) if s in allowed and s not in keep]


def rest_refusal(key) -> str:
    """Чому 🔒 особистий ключ не діє для REST: власник без 🔑 «Ключі API» або неактивний. '' — діє.
    Спільні ключі (магазин, RAG, інтеграції) і підключення OAuth тут не перевіряються."""
    if not key.private or not key.owner_id or key.oauth_client_id:
        return ""
    owner = key.owner
    if owner is None or not owner.is_active:
        return "Власник цього особистого ключа неактивний."
    return "" if can_api(owner) else "Власник ключа не має права «🔑 Ключі API» — ключ не діє."


def mcp_refusal(user) -> str:
    """Чому людина ключа не може працювати через MCP / інструменти агента. '' — може."""
    if user is None or not user.is_active:
        return "У ключа не вказано «🤖 Агент (MCP) — від імені кого»."
    if not can_mcp(user):
        return "Людина ключа не має права «🔌 MCP (AI-агенти)»."
    if not user.has_perm("agent.add_agenttask"):
        return "Людина ключа не має права на завдання агенту."
    return ""
