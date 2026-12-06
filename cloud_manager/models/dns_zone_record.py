# -*- coding: utf-8 -*-

import logging
import secrets
from ipaddress import ip_address
from werkzeug.exceptions import Forbidden
from odoo import models, api, fields, _
from odoo.exceptions import ValidationError
from odoo.tools import escape_psql

_logger = logging.getLogger(__name__)

class DnsZoneRecord(models.Model):
    _name = 'dns.zone.record'
    _description = 'DNS Zone Record'
    _inherit = ['mail.thread']
    _order = "sequence, id"

    sequence = fields.Integer(
        tracking=True,
        copy=False,
    )

    name = fields.Char(
        required=True,
        tracking=True,
    )

    instance_id = fields.Many2one(
        comodel_name='cloud.instance',
        tracking=True,
        ondelete='set null',
    )

    content = fields.Char(
        required=True,
        tracking=True,
    )

    identifier = fields.Char(
        tracking=True,
    )

    proxied = fields.Boolean(
        tracking=True,
    )

    readonly = fields.Boolean(
        tracking=True,
    )

    ddns_password = fields.Char(
        string="DDNS Password",
        groups='cloud_manager.group_dns_manager',
        copy=False,
        help="Set a password to allow dynamic DNS updates for this record. Clear it to disable updates.",
    )

    ttl = fields.Integer(
        string="TTL",
        required=True,
        tracking=True,
    )

    rtype = fields.Char(
        string="Type",
        required=True,
        tracking=True,
    )

    zone_id = fields.Many2one(
        comodel_name='dns.zone',
        ondelete='restrict',
        required=True,
        tracking=True,
    )

    _uniq_identifier = models.Constraint('UNIQUE(identifier)', 'The zone record identifier must be unique!')

    @api.model
    def _ddns_update(self, domain, password, ip):
        if not domain or not password:
            raise Forbidden()
        try:
            address = ip_address(ip)
        except ValueError as error:
            raise ValidationError(_("Invalid caller IP address.")) from error

        record = self.search([
            ('name', '=ilike', escape_psql(domain.lower().rstrip('.'))),
            ('rtype', '=', 'A' if address.version == 4 else 'AAAA'),
            ('ddns_password', '!=', False),
        ], limit=2)
        if not record:
            raise Forbidden()
        if len(record) != 1:
            raise ValidationError(_("Multiple DNS records match this domain and address type."))
        if not secrets.compare_digest(record.ddns_password.encode(), password.encode()):
            raise Forbidden()
        if record.readonly or not record.identifier or not record.zone_id.ns_endpoint_id:
            raise ValidationError(_("The DNS record is readonly or has no provider configuration."))
        ip = str(address)
        if ip_address(record.content) == address:
            return {'status': 'unchanged', 'ip': ip}

        record.write({'content': ip})
        return {'status': 'updated', 'ip': ip}

    @api.model
    def upsert(self, vals):
        rec = self.search([('identifier', '=', vals['identifier'])])
        if not rec:
            rec = self.create(vals)
        else:
            rec.write(vals)
        return rec


    def write(self, vals):
        if not self.env.context.get('fetching') and any(f in vals for f in ['content', 'name', 'proxied', 'rtype', 'ttl']):
            self.check_access('write')
            for field in vals:
                self._check_field_access(self._fields[field], 'write')
            # Provider calls can commit, so update the local record only after success.
            self.cloudflare_update(**vals)
        return super().write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        Zone = self.env['dns.zone']
        for vals in vals_list:
            if not vals.get('zone_id'):
                zone = '.'.join(vals.get('name', '').split('.')[-2:])
                vals['zone_id'] = Zone.search([('name', '=', zone)], limit=1).id

        records = super().create(vals_list)

        if not self.env.context.get('fetching'):
            records.cloudflare_create()
        return records

    def unlink(self):
        if not self.env.context.get('fetching'):
            self.cloudflare_delete()
        return super().unlink()

    def cloudflare_update(self, **vals):
        for rec in self:
            if vals.get('readonly', rec.readonly): continue
            zone = self.env['dns.zone'].browse(vals['zone_id']) if 'zone_id' in vals else rec.zone_id
            identifier = vals.get('identifier', rec.identifier)
            globals_dict = zone.ns_endpoint_id.sudo().produce({'kwargs': {
                'url': f'/zones/{zone.identifier}/dns_records/{identifier}',
                'method': 'PUT',
                'json': {
                    "content": vals.get('content', rec.content),
                    "name": vals.get('name', rec.name),
                    "proxied": vals.get('proxied', rec.proxied),
                    "type": vals.get('rtype', rec.rtype),
                    # "comment": "Domain verification record",
                    "id": identifier,
                    # "tags": [
                    #     "owner:dns-team"
                    # ],
                    "ttl": vals.get('ttl', rec.ttl),
                }
            }})
            assert globals_dict['obj'].get('success'), f"Fail: {globals_dict['obj']}"


    def cloudflare_create(self):
        for rec in self:
            if rec.readonly: continue
            globals_dict = rec.zone_id.ns_endpoint_id.sudo().produce({'kwargs': {
                'url': f'/zones/{rec.zone_id.identifier}/dns_records',
                'method': 'POST',
                'json': {
                    "content": rec.content,
                    "name": rec.name,
                    "proxied": rec.proxied,
                    "type": rec.rtype,
                    "ttl": rec.ttl,
                }
            }})
            assert globals_dict['obj'].get('success'), f"Fail: {globals_dict['obj']}"
            rec.identifier = globals_dict['obj']['result']['id']

    def cloudflare_delete(self):
        for rec in self:
            if rec.readonly: continue
            globals_dict = rec.zone_id.ns_endpoint_id.sudo().produce({'kwargs': {
                'url': f'/zones/{rec.zone_id.identifier}/dns_records/{rec.identifier}',
                'method': 'DELETE',
            }})
            assert globals_dict['obj'].get('result', {}).get('id') == rec.identifier, f"Fail: {globals_dict['obj']}"
