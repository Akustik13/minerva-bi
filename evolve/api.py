"""🧬 Саморозвиток — REST: /api/v1/evolve/… (логіка — evolve/services.py).

• `GET /evolve/wishes/?q=&status=` і `POST /evolve/wishes/` {title, text, kind, area, where, example} — ключ з
  `evolve:read` (записати побажання — теж read: даних Minerva воно не змінює; так само suggest_improvement у MCP).
• Виконавець Claude Code (evolve/runner/evolve_runner.py) — ключ з `evolve:write`, власник або «🤖 Агент — від імені
  кого» — адміністратор Minerva; «Виконавець … може брати завдання» в «⚙️ Налаштування саморозвитку»:
  `POST /evolve/runner/claim/` {runner} → 200 {task} або 204 (черга порожня), `POST /evolve/runner/<id>/progress/`
  {runner, log, pick: {model, model_why}, model} → {model}, `POST /evolve/runner/<id>/report/` {ok, branch, commit, result, tests, diffstat, log, cost_usd},
  `POST /evolve/runner/sync/` {states: [{id, merged_commit, deployed}]} → {server_commit, branches} — чию гілку вже
  злито в main і чи вона на сервері (визначає git на ПК).
Ключ магазину — 403. Помилка — {code, message}.
"""
from rest_framework import status as http
from rest_framework.exceptions import PermissionDenied
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from api.authentication import APIKeyAuthentication
from api.models import APIKey
from api.permissions import HasAPIKeyScope
from api.throttling import APIKeyQuotaThrottle, APIKeyRateThrottle

from . import services
from .build_model import IDS, key_for
from .models import Wish


def _error(code, message, status=400):
    return Response({"code": code, "message": message}, status=status)


class EvolveView(APIView):
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [HasAPIKeyScope]
    throttle_classes = [APIKeyRateThrottle, APIKeyQuotaThrottle]
    renderer_classes = [JSONRenderer]
    resource_scope = "evolve"
    shop_key_forbidden = True
    shop_denied_text = "ключ магазину не має доступу до саморозвитку Minerva"

    def check_permissions(self, request):
        key = request.auth
        if not isinstance(key, APIKey):
            raise PermissionDenied("Потрібен ключ API (Authorization: Token <ключ>).")
        if key.shop_id:
            raise PermissionDenied(self.shop_denied_text)
        super().check_permissions(request)

    def _data(self, request) -> dict:
        data = request.data
        return data if isinstance(data, dict) else {}


class WishesView(EvolveView):
    action_scopes = {"list": "read", "create": "read"}

    def initial(self, request, *args, **kwargs):
        self.action = "create" if request.method == "POST" else "list"
        super().initial(request, *args, **kwargs)

    def get(self, request):
        rows = services.find_wishes(request.GET.get("q", ""), request.GET.get("status", ""),
                                    request.GET.get("limit", 30))
        return Response({"results": [{"id": w.pk, "title": w.title, "kind": w.kind, "status": w.status,
                                      "times": w.times, "area": w.area, "spec": w.spec_id,
                                      "updated_at": w.updated_at.isoformat()} for w in rows]})

    def post(self, request):
        d = self._data(request)
        key = request.auth
        author = key.agent_user or key.owner
        try:
            wish, created = services.add_wish(
                d.get("title"), d.get("text", ""), kind=str(d.get("kind") or Wish.IMPROVE), area=d.get("area", ""),
                where=d.get("where", ""), example=d.get("example", ""), source=Wish.API,
                client=str(d.get("client") or key.name)[:80], key=key, author=author)
        except services.EvolveError as e:
            return _error("rejected", str(e))
        return Response({"id": wish.pk, "created": created, "times": wish.times, "status": wish.status},
                        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class RunnerView(EvolveView):
    """Виконавець: лише ключ адміністратора Minerva з evolve:write."""
    action_scopes = {"runner": "write"}
    action = "runner"

    def check_permissions(self, request):
        super().check_permissions(request)
        from core.utils import is_minerva_admin
        key = request.auth
        people = [u for u in (key.owner, key.agent_user) if u is not None and u.is_active]
        if not any(is_minerva_admin(u) for u in people):
            raise PermissionDenied("Ключ виконавця має належати адміністратору Minerva (власник або «🤖 Агент — "
                                   "від імені кого»).")


class StatusView(RunnerView):
    """Перевірка зв'язку виконавця (--check): чи діє ключ, чи ввімкнено, скільки в черзі."""

    def get(self, request):
        s = services.settings_()
        services._seen(request.GET.get("runner", ""))
        c = services.counts()
        return Response({"runner_enabled": s.runner_enabled, "queue": c["specs"].get("approved", 0),
                         "running": c["specs"].get("running", 0), "budget_usd": float(s.runner_budget_usd or 0)})


class ClaimView(RunnerView):
    def post(self, request):
        d = self._data(request)
        services.note_usage(d.get("usage"))
        from . import analysis
        job = analysis.claim_run(d.get("runner", ""))      # аналіз побажань — першим і навіть з вимкненим
        if job:                                              # «може брати завдання»: код він не змінює
            return Response({"analysis": job})
        try:
            spec = services.claim(d.get("runner", ""))
        except services.EvolveError as e:
            return _error("runner_disabled", str(e), http.HTTP_409_CONFLICT)
        if spec is None:
            return Response(status=http.HTTP_204_NO_CONTENT)
        return Response({"task": services.task_payload(spec)})


class AnalysisReportView(RunnerView):
    """Відповідь Claude Code на аналіз: {ok, text (JSON завдань), error, cost_usd}."""
    def post(self, request, pk):
        from . import analysis
        d = self._data(request)
        try:
            run = analysis.finish_run(pk, bool(d.get("ok")), str(d.get("text") or ""), str(d.get("error") or ""),
                                      d.get("cost_usd"))
        except analysis.AnalysisError as e:
            return _error("analysis_state", str(e), http.HTTP_409_CONFLICT)
        return Response({"status": run.status, "specs": run.specs, "skipped": run.skipped, "error": run.error})


class SyncView(RunnerView):
    """Стадії «злито» й «на сервері»: Minerva каже, які гілки чекають і на якому коміті вона сама, — виконавець
    дивиться в git і повертає states."""
    def post(self, request):
        d = self._data(request)
        services._seen(d.get("runner", ""))
        changed = services.sync_states(d.get("states"))
        return Response({"server_commit": services.SERVER_COMMIT, "branches": services.merge_candidates(),
                         "changed": changed})


class ProgressView(RunnerView):
    def post(self, request, pk):
        d = self._data(request)
        services.note_usage(d.get("usage"))
        try:
            spec = services.progress(pk, d.get("runner", ""), d.get("log", ""), d.get("pick"), d.get("model", ""))
        except services.EvolveError as e:
            return _error("not_running", str(e), http.HTTP_409_CONFLICT)
        return Response({"id": spec.pk, "status": spec.status, "model": IDS.get(key_for(spec), "")})


class ReportView(RunnerView):
    def post(self, request, pk):
        d = self._data(request)
        try:
            spec = services.report(
                pk, ok=bool(d.get("ok")), runner=d.get("runner", ""), branch=d.get("branch", ""),
                commit=d.get("commit", ""), result=d.get("result", ""), tests=d.get("tests", ""),
                diffstat=d.get("diffstat", ""), log=d.get("log", ""), cost_usd=d.get("cost_usd", 0),
                paused=bool(d.get("paused")))
            services.note_usage(d.get("usage"))
        except services.EvolveError as e:
            return _error("not_running", str(e), http.HTTP_409_CONFLICT)
        return Response({"id": spec.pk, "status": spec.status})
