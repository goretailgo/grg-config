# -*- coding: utf-8 -*-
"""Store Configuration per warehouse: the POS layout JSON (stores / categories / products / variants)
made with the POS Designer.

Every save creates a new numbered version; nothing goes live until a version is *applied*.
Applying shows warnings (removed products, price changes, rollback, empty layout...) that must be
confirmed. The live JSON is kept on the warehouse; default is blank ({}).
"""
import hashlib
import json

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError

MAX_CONFIG_BYTES = 5 * 1024 * 1024


def _canonical(cfg):
    return json.dumps(cfg, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN -> None


def _stores(cfg):
    """Both designer shapes: v2 {"stores": [...]} and v1 {"categories": [...]}"""
    if not isinstance(cfg, dict):
        return []
    if isinstance(cfg.get('stores'), list):
        return [s for s in cfg['stores'] if isinstance(s, dict)]
    if isinstance(cfg.get('categories'), list):
        return [{'id': 'main', 'name': 'Main store', 'categories': cfg['categories']}]
    return []


def _flatten(cfg):
    """{store_key: name}, {cat_key: name}, {product_key: info}, {variant_key: info}"""
    stores, cats, prods, variants = {}, {}, {}, {}
    for s in _stores(cfg):
        sk = str(s.get('id') or s.get('name'))
        stores[sk] = s.get('name') or sk
        for c in s.get('categories') or []:
            if not isinstance(c, dict):
                continue
            ck = (sk, str(c.get('id') or c.get('name')))
            cats[ck] = '%s / %s' % (stores[sk], c.get('name') or ck[1])
            for p in c.get('products') or []:
                if not isinstance(p, dict):
                    continue
                pk = (sk, str(p.get('id') or p.get('name')))
                prods[pk] = {
                    'name': p.get('name') or pk[1], 'store': stores[sk], 'price': _num(p.get('price')),
                    'cost': _num(p.get('cost')), 'odoo_id': p.get('odoo_id'), 'type_id': p.get('typeId') or '',
                    'has_variants': bool(p.get('variants')),
                }
                for v in p.get('variants') or []:
                    if not isinstance(v, dict):
                        continue
                    label = ' / '.join(str(a.get('value')) for a in (v.get('attrs') or [])
                                       if isinstance(a, dict) and a.get('value') not in (None, ''))
                    variants[pk + (str(v.get('id') or label),)] = {
                        'name': '%s (%s)' % (prods[pk]['name'], label) if label else prods[pk]['name'],
                        'price': _num(v.get('price')), 'cost': _num(v.get('cost')),
                    }
    return stores, cats, prods, variants


def _summary(cfg):
    stores, cats, prods, variants = _flatten(cfg)
    return {
        'stores': len(stores), 'categories': len(cats), 'products': len(prods), 'variants': len(variants),
        'types': len(cfg.get('types') or []) if isinstance(cfg, dict) and isinstance(cfg.get('types'), list) else 0,
        'currency': cfg.get('currency') if isinstance(cfg, dict) else None,
    }


def _fmt(v):
    return ('%g' % v) if isinstance(v, float) else str(v)


class GrgStoreConfigVersion(models.Model):
    _name = 'grg.store.config.version'
    _description = 'Store Configuration Version'
    _order = 'warehouse_id, version desc'
    _rec_name = 'display_label'

    warehouse_id = fields.Many2one('stock.warehouse', required=True, ondelete='cascade', index=True, readonly=True)
    company_id = fields.Many2one(related='warehouse_id.company_id', store=True, index=True)
    version = fields.Integer(required=True, readonly=True)
    config_json = fields.Text(required=True, readonly=True)
    config_hash = fields.Char(readonly=True, index=True)
    size_bytes = fields.Integer(readonly=True)
    summary_json = fields.Text(readonly=True)
    note = fields.Char()
    applied_at = fields.Datetime(readonly=True, help='Last time this version was made live.')
    applied_by_id = fields.Many2one('res.users', readonly=True)
    apply_count = fields.Integer(readonly=True)
    is_live = fields.Boolean(compute='_compute_is_live')
    display_label = fields.Char(compute='_compute_display_label')

    _warehouse_version_uniq = models.Constraint(
        'UNIQUE(warehouse_id, version)', 'Version numbers must be unique per warehouse.')

    @api.depends('warehouse_id.grg_store_config_version_id')
    def _compute_is_live(self):
        for rec in self:
            rec.is_live = rec.warehouse_id.grg_store_config_version_id == rec

    @api.depends('version', 'warehouse_id')
    def _compute_display_label(self):
        for rec in self:
            rec.display_label = '%s v%s' % (rec.warehouse_id.name or '', rec.version)

    def _grg_dict(self, with_config=False):
        self.ensure_one()
        try:
            summary = json.loads(self.summary_json or '{}')
        except ValueError:
            summary = {}
        out = {
            'version_id': self.id,
            'version': self.version,
            'note': self.note or None,
            'is_live': self.is_live,
            'created_at': fields.Datetime.to_string(self.create_date) if self.create_date else None,
            'created_by': self.create_uid.name or None,
            'applied_at': fields.Datetime.to_string(self.applied_at) if self.applied_at else None,
            'applied_by': self.applied_by_id.name or None,
            'apply_count': self.apply_count,
            'size_bytes': self.size_bytes,
            'hash': self.config_hash,
            'summary': summary,
        }
        if with_config:
            out['config'] = json.loads(self.config_json or '{}')
        return out


class StockWarehouse(models.Model):
    _inherit = 'stock.warehouse'

    grg_store_config = fields.Text(string='Live Store Configuration', copy=False, readonly=True,
                                   help='JSON currently live for this warehouse (blank by default).')
    grg_store_config_version_id = fields.Many2one('grg.store.config.version', string='Live Version',
                                                  copy=False, readonly=True, ondelete='set null')
    grg_store_config_applied_at = fields.Datetime(copy=False, readonly=True)
    grg_store_config_applied_by_id = fields.Many2one('res.users', copy=False, readonly=True)
    grg_store_config_version_ids = fields.One2many('grg.store.config.version', 'warehouse_id')
    grg_store_config_ui = fields.Integer(string='Store Configuration', compute='_compute_grg_store_config_ui')

    def _compute_grg_store_config_ui(self):
        for wh in self:
            wh.grg_store_config_ui = wh.grg_store_config_version_id.version or 0   # widget loads the rest

    # ------------------------------------------------------------ helpers
    def _grg_live_config(self):
        self.ensure_one()
        try:
            cfg = json.loads(self.grg_store_config) if self.grg_store_config else {}
        except ValueError:
            cfg = {}
        return cfg if isinstance(cfg, dict) else {}

    @api.model
    def _grg_parse_config(self, config):
        if config in (None, ''):
            return {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError as e:
                raise UserError(_('config is not valid JSON: %s', e))
        if not isinstance(config, dict):
            raise UserError(_('config must be a JSON object, e.g. {"version": 2, "currency": "₹", "stores": [...]}'))
        if 'stores' in config and not isinstance(config['stores'], list):
            raise UserError(_('"stores" must be a list.'))
        for i, s in enumerate(config.get('stores') or []):
            if not isinstance(s, dict):
                raise UserError(_('stores[%s] must be an object.', i))
            if 'categories' in s and not isinstance(s['categories'], list):
                raise UserError(_('stores[%s].categories must be a list.', i))
            for j, c in enumerate(s.get('categories') or []):
                if not isinstance(c, dict):
                    raise UserError(_('stores[%s].categories[%s] must be an object.', i, j))
                if 'products' in c and not isinstance(c['products'], list):
                    raise UserError(_('stores[%s].categories[%s].products must be a list.', i, j))
        if 'types' in config and not isinstance(config['types'], list):
            raise UserError(_('"types" must be a list.'))
        return config

    def _grg_version(self, version=None, version_id=None):
        self.ensure_one()
        Version = self.env['grg.store.config.version']
        if version_id:
            rec = Version.search([('id', '=', int(version_id)), ('warehouse_id', '=', self.id)], limit=1)
        elif version not in (None, '', 0, '0'):
            try:
                version = int(version)
            except (TypeError, ValueError):
                raise UserError(_('version must be a number.'))
            rec = Version.search([('warehouse_id', '=', self.id), ('version', '=', version)], limit=1)
        else:
            raise UserError(_('version is required.'))
        if not rec:
            raise MissingError(_('Version %s not found for warehouse %s.', version or version_id, self.name))
        return rec

    def _grg_check_manager(self):
        if not (self.env.user.has_group('stock.group_stock_manager') or self.env.user.has_group('base.group_system')):
            raise AccessError(_("Only an Inventory Administrator can apply a store configuration (user %s).",
                                self.env.user.name))

    def _grg_warnings(self, version):
        """What changes for the POS if `version` goes live (compared with the live JSON)."""
        self.ensure_one()
        new = json.loads(version.config_json or '{}')
        old = self._grg_live_config()
        live = self.grg_store_config_version_id
        so, co, po, vo = _flatten(old)
        sn, cn, pn, vn = _flatten(new)
        cur = (new.get('currency') or old.get('currency') or '₹') if isinstance(new, dict) else '₹'
        w = []

        def add(code, level, title, detail='', examples=None):
            w.append({'code': code, 'level': level, 'title': title, 'detail': detail,
                      'examples': (examples or [])[:6], 'count': len(examples or [])})

        if live:
            add('replace_live', 'info',
                _('Version %(new)s will replace live version %(old)s of %(wh)s.',
                  new=version.version, old=live.version, wh=self.name),
                _('Every POS using this warehouse gets the new layout the next time it loads.'))
        else:
            add('first_apply', 'info', _('This is the first configuration made live for %s.', self.name),
                _('Every POS using this warehouse starts showing this layout the next time it loads.'))
        if live and version.version < live.version:
            add('rollback', 'warning', _('You are going back to an older version (v%(new)s is older than live v%(old)s).',
                                         new=version.version, old=live.version),
                _('Changes made in the newer versions will no longer be live.'))
        if not pn:
            add('empty', 'danger', _('This version has no products.'),
                _('The POS will show an empty screen until another version is applied.'))
        removed = [so[k] for k in so if k not in sn]
        if removed:
            add('removed_stores', 'danger', _('%s store(s) will be removed.', len(removed)), '', removed)
        removed = [co[k] for k in co if k not in cn and k[0] in sn]
        if removed:
            add('removed_categories', 'warning', _('%s categor(ies) will be removed.', len(removed)), '', removed)
        removed = ['%s (%s)' % (po[k]['name'], po[k]['store']) for k in po if k not in pn]
        if removed:
            add('removed_products', 'danger', _('%s product(s) will no longer be sold on the POS.', len(removed)),
                '', removed)
        added = [pn[k]['name'] for k in pn if k not in po]
        if added and po:
            add('added_products', 'info', _('%s new product(s) will appear on the POS.', len(added)), '', added)
        changes = []
        for k in pn:
            if k in po and po[k]['price'] is not None and pn[k]['price'] is not None \
                    and po[k]['price'] != pn[k]['price'] and not pn[k]['has_variants']:
                changes.append('%s: %s %s → %s %s' % (pn[k]['name'], cur, _fmt(po[k]['price']), cur, _fmt(pn[k]['price'])))
        for k in vn:
            if k in vo and vo[k]['price'] is not None and vn[k]['price'] is not None and vo[k]['price'] != vn[k]['price']:
                changes.append('%s: %s %s → %s %s' % (vn[k]['name'], cur, _fmt(vo[k]['price']), cur, _fmt(vn[k]['price'])))
        if changes:
            add('price_changes', 'warning', _('%s selling price(s) will change.', len(changes)), '', changes)
        items = [(p['name'], p['price'], p['cost']) for p in pn.values() if not p['has_variants']] + \
                [(v['name'], v['price'], v['cost']) for v in vn.values()]
        below = ['%s: sells %s %s, costs %s %s' % (n, cur, _fmt(pr), cur, _fmt(co_))
                 for n, pr, co_ in items if pr is not None and co_ is not None and pr < co_]
        if below:
            add('below_cost', 'warning', _('%s item(s) sell below cost price.', len(below)), '', below)
        zero = [n for n, pr, _co in items if not pr]
        if zero:
            add('zero_price', 'warning', _('%s item(s) have no selling price (0 or empty).', len(zero)), '', zero)
        dup, seen = [], {}
        for p in pn.values():
            key = (p['store'], ' '.join(str(p['name']).lower().split()))
            if key in seen:
                dup.append('%s (%s)' % (p['name'], p['store']))
            seen[key] = True
        if dup:
            add('duplicate_names', 'warning', _('%s product name(s) are used twice in the same store.', len(dup)), '', dup)
        type_ids = {str(t.get('id')) for t in (new.get('types') or []) if isinstance(t, dict)}
        missing_type = [p['name'] for p in pn.values() if p['type_id'] and str(p['type_id']) not in type_ids]
        if missing_type:
            add('missing_type', 'warning', _('%s product(s) use a product type that is not defined.', len(missing_type)),
                '', missing_type)
        unlinked = [p['name'] for p in pn.values() if not p['odoo_id']]
        if unlinked:
            add('unlinked_products', 'info', _('%s product(s) are not linked to an Odoo product (odoo_id is empty).',
                                               len(unlinked)), '', unlinked)
        return w

    # ------------------------------------------------------------ public API (UI + REST)
    def grg_store_config_info(self, with_config=True, versions_limit=20):
        self.ensure_one()
        live = self.grg_store_config_version_id
        Version = self.env['grg.store.config.version']
        versions = Version.search([('warehouse_id', '=', self.id)], limit=int(versions_limit or 20))
        out = {
            'success': True,
            'warehouse_id': self.id,
            'warehouse_name': self.name,
            'company_id': self.company_id.id,
            'live_version': live.version if live else None,
            'applied_at': fields.Datetime.to_string(self.grg_store_config_applied_at) if self.grg_store_config_applied_at else None,
            'applied_by': self.grg_store_config_applied_by_id.name or None,
            'is_blank': not self.grg_store_config,
            'latest_version': versions[:1].version or None,
            'version_count': Version.search_count([('warehouse_id', '=', self.id)]),
            'can_apply': self.env.user.has_group('stock.group_stock_manager') or self.env.user.has_group('base.group_system'),
            'versions': [v._grg_dict() for v in versions],
        }
        if with_config:
            out['config'] = self._grg_live_config()
        return out

    def grg_store_config_get_version(self, version=None, version_id=None):
        self.ensure_one()
        rec = self._grg_version(version, version_id)
        return dict(rec._grg_dict(with_config=True), success=True, warehouse_id=self.id, warehouse_name=self.name)

    def grg_store_config_save(self, config, note=None):
        """New version from `config` (not live yet). Same JSON as the latest version -> that version is returned."""
        self.ensure_one()
        cfg = self._grg_parse_config(config)
        text = json.dumps(cfg, ensure_ascii=False, indent=1)
        size = len(text.encode('utf-8'))
        if size > MAX_CONFIG_BYTES:
            raise UserError(_('Configuration is too big (%(size)s KB, limit %(limit)s KB).',
                              size=size // 1024, limit=MAX_CONFIG_BYTES // 1024))
        digest = hashlib.sha1(_canonical(cfg).encode('utf-8')).hexdigest()
        Version = self.env['grg.store.config.version']
        # serialize version numbering per warehouse
        self.env.cr.execute('SELECT id FROM stock_warehouse WHERE id = %s FOR UPDATE', [self.id])
        latest = Version.search([('warehouse_id', '=', self.id)], limit=1)
        if latest and latest.config_hash == digest:
            if note and not latest.note:
                latest.note = note
            return dict(latest._grg_dict(), success=True, created=False, warehouse_id=self.id,
                        message=_('No changes: same as version %s.', latest.version))
        rec = Version.create({
            'warehouse_id': self.id,
            'version': (latest.version or 0) + 1,
            'config_json': text,
            'config_hash': digest,
            'size_bytes': size,
            'summary_json': json.dumps(_summary(cfg)),
            'note': (note or '').strip()[:250] or False,
        })
        return dict(rec._grg_dict(), success=True, created=True, warehouse_id=self.id,
                    message=_('Version %s saved. It is not live until you apply it.', rec.version))

    def grg_store_config_check(self, version=None, version_id=None):
        self.ensure_one()
        rec = self._grg_version(version, version_id)
        warnings = self._grg_warnings(rec)
        return {
            'success': True, 'warehouse_id': self.id, 'version': rec.version, 'is_live': rec.is_live,
            'live_version': self.grg_store_config_version_id.version or None,
            'warnings': warnings,
            'confirm_codes': [x['code'] for x in warnings if x['level'] in ('warning', 'danger')],
        }

    def grg_store_config_apply(self, version=None, version_id=None, confirm=False):
        """Make a version live. Without confirm=True only the warnings are returned (HTTP 409)."""
        self.ensure_one()
        self._grg_check_manager()
        rec = self._grg_version(version, version_id)
        if rec.is_live:
            return dict(rec._grg_dict(), success=True, applied=False, warehouse_id=self.id,
                        message=_('Version %s is already live.', rec.version))
        check = self.grg_store_config_check(version_id=rec.id)
        if not confirm:
            return dict(check, success=False, applied=False, requires_confirmation=True, _status=409,
                        error=_('Read the warnings and send "confirm": true to apply version %s.', rec.version))
        now = fields.Datetime.now()
        previous = self.grg_store_config_version_id.version or None
        self.write({
            'grg_store_config': rec.config_json,
            'grg_store_config_version_id': rec.id,
            'grg_store_config_applied_at': now,
            'grg_store_config_applied_by_id': self.env.uid,
        })
        rec.sudo().write({'applied_at': now, 'applied_by_id': self.env.uid, 'apply_count': rec.apply_count + 1})
        return dict(rec._grg_dict(), success=True, applied=True, warehouse_id=self.id, previous_version=previous,
                    warnings=check['warnings'],
                    message=_('Version %(v)s is now live for %(wh)s.', v=rec.version, wh=self.name))


class GrgPoApi(models.AbstractModel):
    _inherit = 'grg.po.api'

    @api.model
    def _grg_store_warehouse(self, warehouse_id=None):
        Warehouse = self.env['stock.warehouse']
        company = self.env.company
        if warehouse_id not in (None, '', 0, '0'):
            try:
                warehouse_id = int(warehouse_id)
            except (TypeError, ValueError):
                raise UserError(_('warehouse_id must be a number.'))
            wh = Warehouse.search([('id', '=', warehouse_id), ('company_id', '=', company.id)], limit=1)
            if not wh:
                raise MissingError(_('Warehouse %(id)s not found in company %(company)s.', id=warehouse_id, company=company.name))
            return wh
        whs = Warehouse.search([('company_id', '=', company.id)])
        if len(whs) == 1:
            return whs
        raise UserError(_('warehouse_id is required. Warehouses of %(company)s: %(list)s',
                          company=company.name, list=', '.join('%s: %s' % (w.id, w.name) for w in whs) or '-'))

    @api.model
    def grg_store_config_warehouses(self):
        whs = self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)])
        return {
            'success': True, 'company_id': self.env.company.id, 'count': len(whs),
            'warehouses': [{
                'warehouse_id': w.id, 'name': w.name, 'code': w.code,
                'live_version': w.grg_store_config_version_id.version or None,
                'is_blank': not w.grg_store_config,
                'applied_at': fields.Datetime.to_string(w.grg_store_config_applied_at) if w.grg_store_config_applied_at else None,
            } for w in whs],
        }

    @api.model
    def grg_store_config_get(self, warehouse_id=None, version=None):
        wh = self._grg_store_warehouse(warehouse_id)
        if version not in (None, '', 'live'):
            return wh.grg_store_config_get_version(version=version)
        info = wh.grg_store_config_info(with_config=True, versions_limit=1)
        info.pop('versions', None)
        return info

    @api.model
    def grg_store_config_versions(self, warehouse_id=None, limit=20):
        wh = self._grg_store_warehouse(warehouse_id)
        try:
            limit = min(max(int(limit or 20), 1), 200)
        except (TypeError, ValueError):
            limit = 20
        return wh.grg_store_config_info(with_config=False, versions_limit=limit)

    @api.model
    def grg_store_config_save_api(self, data):
        data = data if isinstance(data, dict) else {}
        if 'config' not in data:
            raise UserError(_('config is required (the store configuration JSON object; {} for blank).'))
        wh = self._grg_store_warehouse(data.get('warehouse_id'))
        res = wh.grg_store_config_save(data.get('config'), note=data.get('note'))
        if data.get('apply'):
            applied = wh.grg_store_config_apply(version_id=res['version_id'], confirm=bool(data.get('confirm')))
            applied['saved'] = res.get('created')
            return applied
        return res

    @api.model
    def grg_store_config_apply_api(self, data):
        data = data if isinstance(data, dict) else {}
        wh = self._grg_store_warehouse(data.get('warehouse_id'))
        return wh.grg_store_config_apply(version=data.get('version'), version_id=data.get('version_id'),
                                         confirm=bool(data.get('confirm')))
