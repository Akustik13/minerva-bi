"""Скорочена назва проєкту (projects 0015 `Project.short_name`) — як проєкт називають між собою: колонка й пошук у
списку, назва картки, панель праворуч, мітки листів і ліва колонка пошти, портфель, агент (MCP / REST).
python manage.py test projects.tests_short_name --settings=tabele.settings_test"""
import json

from agent import decide, tools
from agent.models import AgentTask
from projects import services
from projects.models import Project
from projects.tests_cockpit import CockpitBase

LIST = "/admin/projects/project/"


class ShortNameTests(CockpitBase):
    def setUp(self):
        super().setUp()
        self.project.short_name = "Швейцарці"
        self.project.save()
        self.other = Project.objects.create(name="Antennenmodul Drohne", owner=self.user)

    def test_str_and_property(self):
        self.assertEqual(str(self.project), f"{self.project.code} · Швейцарці · {self.project.name}")
        self.assertEqual(self.project.short, "Швейцарці")
        self.assertEqual(str(self.other), f"{self.other.code} · Antennenmodul Drohne")
        self.assertEqual(self.other.short, "Antennenmodul Drohne")

    def test_list_column_and_search(self):
        r = self.client.get(LIST)
        self.assertContains(r, "Скорочено")
        self.assertContains(r, '<b translate="no">Швейцарці</b>', html=False)
        r = self.client.get(LIST, {"q": "Швейцар"})              # SQLite: кирилиця без регістру — ні, PostgreSQL — так
        self.assertContains(r, self.project.code)
        self.assertNotContains(r, self.other.code)
        r = self.client.get(f"{LIST}{self.project.pk}/change/")
        self.assertContains(r, 'name="short_name"')

    def test_side_panel_edit_updates_cell(self):
        r = self.client.post(f"/core/panel/projects.project/{self.other.pk}/edit/",
                             json.dumps({"key": "short", "value": "Дрон", "expect": ""}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        self.other.refresh_from_db()
        self.assertEqual(self.other.short_name, "Дрон")
        self.assertIn("Дрон", r.json()["cells"]["short_col"])

    def test_mail_tags_and_thread_state(self):
        tid = self.ask.thread_id
        self.assertEqual(services.tags_for_threads([tid])[tid][0][4], "Швейцарці")
        r = self.client.get(f"/projects/api/thread/{tid}/")
        self.assertEqual(r.json()["confirmed"][0]["project"]["short"], "Швейцарці")
        r = self.client.get("/email/")
        self.assertContains(r, ">Швейцарці<")

    def test_portfolio_shows_short_name(self):
        r = self.client.get("/admin/projects/project/portfolio/")
        self.assertContains(r, "<b>Швейцарці</b>")

    def test_agent_find_get_and_propose(self):
        task = AgentTask.objects.create(owner=self.user, title="t", instruction="t")
        ctx = tools.Context(task)
        out, err = tools.run(ctx, "find_projects", {"query": "Швейцарці"})
        self.assertFalse(err, out)
        self.assertIn(self.project.code, out)
        self.assertIn("«Швейцарці»", out)
        self.assertNotIn(self.other.code, out)
        out, err = tools.run(ctx, "get_project", {"project": "Швейцарці"})
        self.assertFalse(err, out)
        self.assertIn(self.project.code, out)
        out, err = tools.run(ctx, "propose_project", {"project": self.other.code, "short_name": "Дрон",
                                                      "evidence": "so nennen wir es"})
        self.assertFalse(err, out)
        ids = list(task.proposals.values_list("pk", flat=True))
        self.assertEqual(decide.apply_selected(task, ids, self.user), {"applied": 1, "failed": []})
        self.other.refresh_from_db()
        self.assertEqual(self.other.short_name, "Дрон")
