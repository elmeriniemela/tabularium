from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import new_test_user


@tagged('post_install', '-at_install')
class TestCloudSecurity(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cloud_user = new_test_user(cls.env, login='cloud-admin', groups='cloud_manager.group_cloud_manager')
        cls.dns_user = new_test_user(cls.env, login='dns-admin', groups='cloud_manager.group_dns_manager')
        cls.internal_user = new_test_user(cls.env, login='cloud-outsider')
        cls.settings_user = new_test_user(cls.env, login='settings-only', groups='base.group_system')
        cls.env.ref('cloud_manager.endpoint_cloudflare_dns').state = 'archived'
        cls.dns_endpoint = cls.env['api.endpoint'].create({
            'name': 'Security DNS provider',
            'location': 'https://dns.example.invalid',
            'usage_field_id': cls.env.ref('cloud_manager.field_dns_zone__ns_endpoint_id').id,
            'comm_method': 'http',
            'file_format': 'json',
            'auto_code': False,
            'auto_commit': False,
            'auto_consume': False,
            'producer': """
if kwargs['method'] == 'POST':
    obj = {'success': True, 'result': {'id': 'security-record'}}
elif kwargs['method'] == 'DELETE':
    obj = {'result': {'id': 'security-record'}}
else:
    obj = {'success': True}
""",
        })
        cls.cloud_endpoint = cls.dns_endpoint.copy({
            'name': 'Security cloud provider',
            'usage_field_id': cls.env.ref('cloud_manager.field_cloud_server__endpoint_id').id,
            'producer': 'obj = True',
        })
        cls.unrelated_endpoint = cls.dns_endpoint.copy({'usage_field_id': False})

    def test_role_access(self):
        for model in (
            'cloud.server', 'cloud.server.disk', 'cloud.instance', 'cloud.module',
            'cloud.backup', 'cloud.backup.source', 'cloud.restore',
            'cloud.server.diff', 'cloud.server.module', 'dns.zone', 'dns.zone.record',
        ):
            for operation in ('read', 'write', 'create', 'unlink'):
                for user in (self.cloud_user, self.dns_user, self.internal_user, self.settings_user):
                    with self.subTest(model=model, operation=operation, user=user.login):
                        allowed = user == self.cloud_user or (user == self.dns_user and model.startswith('dns.'))
                        self.assertEqual(self.env[model].with_user(user).has_access(operation), allowed)
        for user in (self.cloud_user, self.dns_user):
            self.assertFalse(user.has_group('base.group_system'))
        for user in (self.env.ref('base.user_root'), self.env.ref('base.user_admin')):
            self.assertTrue(user.has_group('cloud_manager.group_cloud_manager'))
            self.assertTrue(user.has_group('cloud_manager.group_dns_manager'))
        for user in (self.cloud_user, self.dns_user, self.internal_user, self.settings_user):
            menus = self.env['ir.ui.menu'].with_user(user)._visible_menu_ids()
            self.assertEqual(self.env.ref('cloud_manager.dns_zone_menu').id in menus, user in (self.cloud_user | self.dns_user))
            self.assertEqual(self.env.ref('cloud_manager.cloud_server_menu').id in menus, user == self.cloud_user)

    def test_dns_operations_without_settings(self):
        zone = self.env['dns.zone'].with_user(self.dns_user).create({
            'name': 'security.example.com',
            'identifier': 'security-zone',
        })
        self.assertEqual(zone.ns_endpoint_id, self.dns_endpoint)
        domain = zone.fields_get(['ns_endpoint_id'])['ns_endpoint_id']['domain']
        self.assertEqual(self.env['api.endpoint'].with_user(self.dns_user).search(domain), self.dns_endpoint)
        record = self.env['dns.zone.record'].with_user(self.dns_user).create({
            'name': 'home.security.example.com',
            'zone_id': zone.id,
            'rtype': 'A',
            'content': '192.0.2.1',
            'ttl': 120,
            'ddns_password': 'secret',
        })
        self.assertEqual(record.identifier, 'security-record')
        self.assertEqual(record.ddns_password, 'secret')
        self.assertEqual(record._ddns_update(record.name, 'secret', '192.0.2.2')['status'], 'updated')
        self.assertEqual(record.content, '192.0.2.2')
        for user in (self.internal_user, self.settings_user):
            with self.assertRaises(AccessError):
                record.with_user(user).read(['ddns_password'])
        record.unlink()
        zone.unlink()

    def test_cloud_operations_without_settings(self):
        server = self.env['cloud.server'].with_user(self.cloud_user).create({
            'name': 'Security server',
            'endpoint_id': self.cloud_endpoint.id,
        })
        server.action_agent_restart()
        self.assertTrue(server.restarted)
        domain = server.fields_get(['endpoint_id'])['endpoint_id']['domain']
        self.assertIn(self.cloud_endpoint, self.env['api.endpoint'].with_user(self.cloud_user).search(domain))
        instance = self.env['cloud.instance'].with_user(self.cloud_user).create({
            'name': 'Security instance',
            'server_id': server.id,
        })
        instance.action_start()
        self.assertEqual(instance.state, 'running')
        instance.write({'is_self': True})
        instance.action_rebuild()
        self.assertEqual(len(self.cloud_endpoint.msg_ids), 3)
        self.cloud_endpoint.to_skip = 1
        server.action_agent_restart()
        self.assertEqual(self.cloud_endpoint.to_skip, 0)
        self.assertEqual(len(self.cloud_endpoint.msg_ids), 3)

    def test_endpoint_access(self):
        for user, visible in (
            (self.dns_user, self.dns_endpoint),
            (self.cloud_user, self.dns_endpoint | self.cloud_endpoint),
            (self.settings_user, self.dns_endpoint | self.cloud_endpoint | self.unrelated_endpoint),
        ):
            endpoints = self.env['api.endpoint'].with_user(user)
            candidates = self.dns_endpoint | self.cloud_endpoint | self.unrelated_endpoint
            self.assertEqual(set(endpoints.search([('id', 'in', candidates.ids)]).ids), set(visible.ids))
        for user in (self.dns_user, self.cloud_user):
            with self.assertRaises(AccessError):
                self.dns_endpoint.with_user(user).write({'producer': 'obj = False'})
            with self.assertRaises(AccessError):
                self.unrelated_endpoint.with_user(user).read(['authorization'])
