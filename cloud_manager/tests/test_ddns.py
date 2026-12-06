import base64
import json
from ast import literal_eval

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger
from werkzeug.exceptions import Forbidden


@tagged('post_install', '-at_install')
class TestDynamicDns(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.ref('cloud_manager.endpoint_cloudflare_dns').state = 'archived'
        cls.provider = cls.env['api.endpoint'].create({
            'name': 'DDNS Test Provider',
            'usage_field_id': cls.env.ref('cloud_manager.field_dns_zone__ns_endpoint_id').id,
            'role': 'active',
            'direction': 'inbound',
            'comm_method': 'http',
            'location': 'https://dns.example.invalid',
            'file_format': 'json',
            'auto_code': False,
            'auto_consume': False,
            'auto_commit': False,
            'producer': "obj = {'success': True}",
        })
        cls.zone = cls.env['dns.zone'].create({
            'name': 'ddns-test.example.com',
            'identifier': 'ddns-test-zone',
        })
        cls.Record = cls.env['dns.zone.record']
        cls.home, cls.other, cls.home6 = cls.Record.with_context(fetching=True).create([
            {
                'name': 'home.ddns-test.example.com',
                'identifier': 'ddns-test-home',
                'zone_id': cls.zone.id,
                'rtype': 'A',
                'content': '192.0.2.1',
                'ttl': 120,
                'ddns_password': 'home-secret',
            },
            {
                'name': 'other.ddns-test.example.com',
                'identifier': 'ddns-test-other',
                'zone_id': cls.zone.id,
                'rtype': 'A',
                'content': '192.0.2.2',
                'ttl': 300,
                'proxied': True,
                'ddns_password': 'other-secret',
            },
            {
                'name': 'home.ddns-test.example.com',
                'identifier': 'ddns-test-home6',
                'zone_id': cls.zone.id,
                'rtype': 'AAAA',
                'content': '2001:db8::1',
                'ttl': 120,
                'ddns_password': 'ipv6-secret',
            },
        ]).with_context(fetching=False)

    def _post(self, domain, password):
        credentials = base64.b64encode(f'{domain}:{password}'.encode()).decode()
        return self.url_open(
            '/api-v1/ddns',
            method='POST',
            headers={'Authorization': f'Basic {credentials}'},
            json={'ip': '203.0.113.99'},
        )

    def test_http_updates_multiple_domains(self):
        for record in (self.home, self.other):
            response = self._post(record.name.upper() + '.', record.ddns_password)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'status': 'updated', 'ip': '127.0.0.1'})
            self.assertEqual(record.content, '127.0.0.1')

        self.assertEqual(self.home6.content, '2001:db8::1')
        self.assertEqual(len(self.provider.msg_ids), 2)
        payload = literal_eval(self.provider.msg_ids[0].variables)['kwargs']
        self.assertEqual(payload, {
            'url': f'/zones/{self.zone.identifier}/dns_records/{self.other.identifier}',
            'method': 'PUT',
            'json': {
                'content': '127.0.0.1',
                'name': self.other.name,
                'proxied': True,
                'type': 'A',
                'id': self.other.identifier,
                'ttl': 300,
            },
        })

        response = self._post(self.home.name, self.home.ddns_password)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'unchanged', 'ip': '127.0.0.1'})
        self.assertEqual(len(self.provider.msg_ids), 2)

    def test_http_rejects_invalid_authentication(self):
        with mute_logger('odoo.addons.api_endpoint.controllers.api_controller'):
            for headers in ({}, {'Authorization': 'Bearer home-secret'}, {'Authorization': 'Basic !!!'}):
                response = self.url_open('/api-v1/ddns', method='POST', headers=headers)
                self.assertEqual(response.status_code, 403)
            for domain, password in (
                (self.home.name, ''),
                (self.home.name, 'wrong'),
                (self.home.name, self.other.ddns_password),
                ('unknown.ddns-test.example.com', 'home-secret'),
                ('%.ddns-test.example.com', 'home-secret'),
            ):
                response = self._post(domain, password)
                self.assertEqual(response.status_code, 403)

            self.home.ddns_password = False
            response = self._post(self.home.name, 'home-secret')
            self.assertEqual(response.status_code, 403)

        self.assertEqual(self.home.content, '192.0.2.1')
        self.assertEqual(self.other.content, '192.0.2.2')
        self.assertFalse(self.provider.msg_ids)

    def test_unicode_password_and_rotation(self):
        self.home.ddns_password = 'päss🔑'
        with mute_logger('odoo.addons.api_endpoint.controllers.api_controller'):
            response = self._post(self.home.name, 'home-secret')
        self.assertEqual(response.status_code, 403)
        response = self._post(self.home.name, 'päss🔑')
        self.assertEqual(response.status_code, 200)

    def test_ipv6_selection_and_normalization(self):
        response = self.Record._ddns_update(self.home6.name, 'ipv6-secret', '2001:0db8:0:0:0:0:0:2')
        self.assertEqual(response, {'status': 'updated', 'ip': '2001:db8::2'})
        self.assertEqual(self.home6.content, '2001:db8::2')
        self.assertEqual(self.home.content, '192.0.2.1')
        self.assertEqual(len(self.provider.msg_ids), 1)

        response = self.Record._ddns_update(self.home6.name, 'ipv6-secret', '2001:0db8::2')
        self.assertEqual(response, {'status': 'unchanged', 'ip': '2001:db8::2'})
        self.assertEqual(len(self.provider.msg_ids), 1)

        with self.assertRaises(Forbidden):
            self.Record._ddns_update(self.home6.name, 'home-secret', '2001:db8::3')

    def test_rejects_invalid_ip_and_record_configuration(self):
        with self.assertRaises(ValidationError):
            self.Record._ddns_update(self.home.name, 'home-secret', 'invalid')

        for values in ({'readonly': True}, {'identifier': False}):
            with self.subTest(values=values):
                old_values = {key: self.home[key] for key in values}
                self.home.write(values)
                with self.assertRaises(ValidationError):
                    self.Record._ddns_update(self.home.name, 'home-secret', '192.0.2.3')
                self.home.write(old_values)

        self.provider.state = 'archived'
        with self.assertRaises(ValidationError):
            self.Record._ddns_update(self.home.name, 'home-secret', '192.0.2.3')
        self.assertEqual(self.home.content, '192.0.2.1')
        self.assertFalse(self.provider.msg_ids)

    def test_rejects_ambiguous_records(self):
        self.home.with_context(fetching=True).copy({
            'identifier': 'ddns-test-duplicate',
            'ddns_password': 'duplicate-secret',
        })
        with self.assertRaises(ValidationError):
            self.Record._ddns_update(self.home.name, 'home-secret', '192.0.2.3')
        self.assertEqual(self.home.content, '192.0.2.1')
        self.assertFalse(self.provider.msg_ids)

    def test_http_provider_failure_preserves_local_address(self):
        self.provider.producer = "obj = {'success': False}"
        with mute_logger('odoo.addons.api_endpoint.controllers.api_controller'):
            response = self._post(self.home.name, 'home-secret')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.home.content, '192.0.2.1')

        self.provider.producer = "obj = {'success': True}"
        response = self._post(self.home.name, 'home-secret')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.home.content, '127.0.0.1')

    def test_write_sends_new_values_before_saving(self):
        self.provider.producer = """
record = self.env['dns.zone.record'].search([('identifier', '=', kwargs['json']['id'])])
obj = {'success': True, 'content': record.content, 'rtype': record.rtype}
"""
        records = self.home | self.other
        previous_values = {
            record.identifier: {'success': True, 'content': record.content, 'rtype': record.rtype}
            for record in records
        }
        values = {
            'content': 'target.example.com',
            'name': 'renamed.ddns-test.example.com',
            'proxied': True,
            'rtype': 'CNAME',
            'ttl': 600,
        }
        records.write(values)
        self.assertEqual(len(self.provider.msg_ids), 2)
        for record in records:
            for field, value in values.items():
                self.assertEqual(record[field], value)
        for message in self.provider.msg_ids:
            payload = literal_eval(message.variables)['kwargs']['json']
            self.assertEqual(json.loads(base64.b64decode(message.content)), previous_values[payload['id']])
            self.assertEqual(payload, {
                'content': values['content'],
                'name': values['name'],
                'proxied': True,
                'type': 'CNAME',
                'id': payload['id'],
                'ttl': 600,
            })

    def test_write_provider_failure_preserves_local_values(self):
        self.provider.producer = "obj = {'success': False}"
        with self.assertRaises(AssertionError):
            self.home.write({'content': '192.0.2.3', 'ttl': 600})
        self.assertEqual(self.home.content, '192.0.2.1')
        self.assertEqual(self.home.ttl, 120)

    def test_write_type_and_readonly(self):
        self.home.write({'rtype': 'TXT'})
        payload = literal_eval(self.provider.msg_ids[0].variables)['kwargs']['json']
        self.assertEqual(payload['type'], 'TXT')
        self.assertEqual(len(self.provider.msg_ids), 1)

        self.home.write({'readonly': True, 'content': 'readonly-content'})
        self.assertEqual(self.home.content, 'readonly-content')
        self.assertEqual(len(self.provider.msg_ids), 1)
        self.home.write({'readonly': False, 'content': 'updated-content'})
        self.assertEqual(len(self.provider.msg_ids), 2)
        self.assertEqual(self.home.content, 'updated-content')

    def test_write_checks_access_before_provider_update(self):
        with self.assertRaises(AccessError):
            self.home.with_user(self.env.ref('base.public_user')).write({'content': '192.0.2.3'})
        self.assertFalse(self.provider.msg_ids)
        self.assertEqual(self.home.content, '192.0.2.1')
