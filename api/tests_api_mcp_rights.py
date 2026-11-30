"""🔑 «Ключі API» і 🔌 «MCP (AI-агенти)» — окремі права людини (api/access.py): хто створює ключі REST, хто
підключає агентів; особистий ключ без права власника не діє; сторінка «API ключі» — свої ключі для людини без
розділу «REST API».

python manage.py test api.tests_api_mcp_rights --settings=tabele.settings_test
"""
import json

from django.contrib.auth.models import User
from django.test import TestCase

from api import access
from api.models import APIKey
from core.models import ModuleRegistry, UserProfile
from core.utils import user_can

MCP = '/api/v1/mcp/'
INIT = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}}


def staff(username, role='manager', **profile):
    u = User.objects.create_user(username, f'{username}@firma.example', 'p', is_staff=True)
    UserProfile.objects.update_or_create(user=u, defaults={'role': role, **profile})
    return User.objects.get(pk=u.pk)


def fresh(user):
    return User.objects.get(pk=user.pk)


class Base(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={'is_onboarding_complete': True})
        for app, name in (('sales', 'Продажі'), ('crm', 'CRM'), ('inventory', 'Склад'), ('agent', 'Агент'),
                          ('api', 'REST API')):
            ModuleRegistry.objects.update_or_create(app_label=app, defaults={'name': name, 'is_active': True})
        self.root = User.objects.create_superuser('root', 'root@firma.example', 'p')
        self.anna = staff('anna')                       # менеджер: продажі, CRM, агент — без розділу «REST API»

    def grant(self, user, **rights):
        UserProfile.objects.filter(user=user).update(**rights)
        return fresh(user)


class RightsTests(Base):
    def test_defaults_by_role(self):
        self.assertTrue(user_can(self.root, 'api') and user_can(self.root, 'mcp'))
        boss = staff('boss', 'admin')
        self.assertTrue(access.can_api(boss) and access.can_mcp(boss))
        self.assertFalse(access.can_api(self.anna) or access.can_mcp(self.anna))
        anna = self.grant(self.anna, can_api=True)
        self.assertTrue(access.can_api(anna))
        self.assertFalse(access.can_mcp(anna))

    def test_scopes_follow_rights_and_sections(self):
        anna = self.grant(self.anna, can_api=True)
        values = {v for v, _l in access.scope_choices(anna)}
        self.assertIn('orders:read', values)            # продажі — так
        self.assertIn('customers:write', values)        # CRM — створює й змінює
        self.assertNotIn('stock:read', values)          # складу в ролі немає
        self.assertNotIn('knowledge:read', values)      # службові — лише з розділом «REST API»
        self.assertNotIn('agent:read', values)          # агент — лише з 🔌
        anna = self.grant(anna, can_api=False, can_mcp=True)
        self.assertEqual({v for v, _l in access.scope_choices(anna)}, {'agent:read', 'agent:write'})
        # чужі права ключа лишаються як були
        self.assertEqual(access.merge_scopes(anna, ['knowledge:read', 'agent:read'], ['agent:write']),
                         ['knowledge:read', 'agent:write'])


class UseTests(Base):
    def test_personal_rest_key_needs_api_right(self):
        key = APIKey.objects.create(name='мій', scopes=['orders:read'], private=True, owner=self.anna)
        auth = {'HTTP_AUTHORIZATION': f'Token {key.key}'}
        r = self.client.get('/api/v1/ping/', **auth)
        self.assertEqual(r.status_code, 403)
        self.assertIn('Ключі API', r.json()['detail'])
        self.grant(self.anna, can_api=True)
        self.assertEqual(self.client.get('/api/v1/ping/', **auth).status_code, 200)

    def test_shared_key_is_not_affected(self):
        key = APIKey.objects.create(name='сайт', scopes=['orders:read'], owner=self.anna)
        self.assertEqual(self.client.get('/api/v1/ping/', HTTP_AUTHORIZATION=f'Token {key.key}').status_code, 200)

    def test_mcp_needs_mcp_right(self):
        key = APIKey.objects.create(name='Claude', scopes=['agent:read'], agent_user=self.anna)
        post = lambda: self.client.post(MCP, json.dumps(INIT), content_type='application/json',  # noqa: E731
                                        HTTP_AUTHORIZATION=f'Bearer {key.key}')
        r = post()
        self.assertEqual(r.status_code, 403)
        self.assertIn('MCP', r.json()['detail'])
        r = self.client.get('/api/v1/agent/tools/', HTTP_AUTHORIZATION=f'Token {key.key}')
        self.assertEqual(r.status_code, 403)                # інструменти агента через REST — те саме право
        self.grant(self.anna, can_mcp=True)
        self.assertEqual(post().status_code, 200)
        self.assertEqual(self.client.get('/api/v1/agent/tools/', HTTP_AUTHORIZATION=f'Token {key.key}').status_code,
                         200)
        # 🔌 без 🔑: MCP-ключ працює, а REST особистим ключем — ні
        own = APIKey.objects.create(name='особистий', scopes=['agent:read', 'orders:read'], private=True,
                                    owner=self.anna, agent_user=self.anna)
        self.assertEqual(self.client.post(MCP, json.dumps(INIT), content_type='application/json',
                                          HTTP_AUTHORIZATION=f'Bearer {own.key}').status_code, 200)
        self.assertEqual(self.client.get('/api/v1/ping/', HTTP_AUTHORIZATION=f'Token {own.key}').status_code, 403)

    def test_oauth_allow_needs_mcp_right(self):
        from api.oauth import can_authorize
        self.assertFalse(can_authorize(self.anna))
        self.assertTrue(can_authorize(self.grant(self.anna, can_mcp=True)))
        self.assertTrue(can_authorize(self.root))


class KeysPageTests(Base):
    URL = '/admin/api/apikey/'

    def test_without_rights_no_page(self):
        self.client.force_login(self.anna)
        self.assertEqual(self.client.get(self.URL).status_code, 403)

    def test_own_keys_only(self):
        APIKey.objects.create(name='СПІЛЬНИЙ-МАГАЗИН', scopes=['orders:read'], owner=self.root)
        mine = APIKey.objects.create(name='МІЙ-КЛЮЧ', scopes=['orders:read'], private=True, owner=self.anna)
        anna = self.grant(self.anna, can_api=True)
        self.client.force_login(anna)
        r = self.client.get(self.URL)
        self.assertContains(r, 'МІЙ-КЛЮЧ')
        self.assertNotContains(r, 'СПІЛЬНИЙ-МАГАЗИН')
        self.assertEqual(self.client.get(f'{self.URL}{mine.pk}/change/').status_code, 200)
        for page in ('/admin/api/apirequestlog/', '/admin/api/webhook/', '/admin/api/oauthclient/',
                     '/admin/api/apirequestlog/analysis/'):
            self.assertEqual(self.client.get(page).status_code, 403, page)

    def test_add_key_with_rest_right(self):
        anna = self.grant(self.anna, can_api=True)
        self.client.force_login(anna)
        r = self.client.get(f'{self.URL}add/')
        self.assertContains(r, 'value="orders:read"')
        self.assertNotContains(r, 'value="agent:read"')
        self.assertNotContains(r, 'value="knowledge:read"')
        self.assertNotContains(r, 'name="shop"')
        data = {'name': 'Скрипт Анни', 'is_active': 'on', 'scopes_input': ['orders:read', 'knowledge:read'],
                'log_mode': 'all', 'allowed_ips': '', 'fields': ''}
        r = self.client.post(f'{self.URL}add/', data)             # підроблене службове право — відмова форми
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context['adminform'].form.errors.get('scopes_input'))
        self.assertFalse(APIKey.objects.filter(name='Скрипт Анни').exists())
        r = self.client.post(f'{self.URL}add/', {**data, 'scopes_input': ['orders:read']})
        self.assertEqual(r.status_code, 302, r.content[:2000])
        key = APIKey.objects.get(name='Скрипт Анни')
        self.assertEqual((key.owner, key.private, key.agent_user, key.scopes), (anna, True, None, ['orders:read']))

    def test_add_mcp_key_with_mcp_right(self):
        anna = self.grant(self.anna, can_mcp=True)
        self.client.force_login(anna)
        data = {'name': 'Claude Code', 'is_active': 'on', 'scopes_input': ['agent:read', 'orders:read'],
                'log_mode': 'all', 'allowed_ips': '', 'fields': ''}
        r = self.client.post(f'{self.URL}add/', data)             # REST без 🔑 — відмова форми
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context['adminform'].form.errors.get('scopes_input'))
        r = self.client.post(f'{self.URL}add/', {**data, 'scopes_input': ['agent:read']})
        self.assertEqual(r.status_code, 302, r.content[:2000])
        key = APIKey.objects.get(name='Claude Code')
        self.assertEqual((key.private, key.agent_user, key.scopes), (True, anna, ['agent:read']))

    def test_admin_cannot_make_mcp_key_for_person_without_right(self):
        self.client.force_login(self.root)
        data = {'name': 'Агент Анни', 'is_active': 'on', 'scopes_input': ['agent:read'], 'agent_user': self.anna.pk,
                'log_mode': 'all', 'allowed_ips': '', 'fields': '', 'default_source': ''}
        r = self.client.post(f'{self.URL}add/', data)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'MCP (AI-агенти)')
        self.grant(self.anna, can_mcp=True)
        self.assertEqual(self.client.post(f'{self.URL}add/', data).status_code, 302)


class AccessPageAndMigrationTests(Base):
    def test_rights_on_access_page(self):
        self.client.force_login(self.root)
        url = f'/admin/core/userprofile/{self.anna.profile.pk}/access/'
        r = self.client.get(url, {'edit': '1'})
        self.assertContains(r, 'data-ap-special="api"')
        self.assertContains(r, 'data-ap-special="mcp"')
        r = self.client.post(url, {'action': 'save', 'draft': json.dumps({'special': {'api': True}})})
        self.assertEqual(r.status_code, 302)
        anna = fresh(self.anna)
        self.assertTrue(access.can_api(anna))
        self.assertFalse(access.can_mcp(anna))

    def test_migration_keeps_current_users(self):
        import importlib
        from django.apps import apps
        mig = importlib.import_module('core.migrations.0017_userprofile_api_mcp_rights')
        bob, carl = staff('bob'), staff('carl')
        APIKey.objects.create(name='rest', scopes=['orders:read'], private=True, owner=self.anna)
        APIKey.objects.create(name='mcp', scopes=['agent:read'], agent_user=bob)
        APIKey.objects.create(name='off', scopes=['agent:read'], agent_user=carl, is_active=False)
        mig.keep_current_users(apps, None)
        rights = {p.user.username: (p.can_api, p.can_mcp) for p in UserProfile.objects.select_related('user')}
        self.assertEqual(rights['anna'], (True, None))
        self.assertEqual(rights['bob'], (None, True))
        self.assertEqual(rights['carl'], (None, None))           # вимкнений ключ — ні
        self.assertEqual(rights['root'][0], None)                # адміністратор — за роллю
