# -*- coding: utf-8 -*-
"""Product APIs (no purchase order): create, read, update and archive/restore products.

Same field names as parser-variants-v2 (product_name, category_name / pos_category_id, hsn_code,
gst_percent, cost_price, selling_price, price_list, variants[].attributes) plus product-only fields:
track_inventory, barcode, default_code, available_in_pos, sale_ok, purchase_ok.
"""
import json
import time

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError
from odoo.tools import html_escape

from .grg_po_api import _n

RIGHTS_HINT = ("Give the API-key user the 'Products / Create' right (Inventory or Sales administrator) "
               "to create or change products.")


def _bool(v, default=None):
    if v is None or v == '':
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ('1', 'true', 'yes', 'y', 'on'):
        return True
    if s in ('0', 'false', 'no', 'n', 'off'):
        return False
    raise UserError(_('"%s" is not a true/false value', v))


def _num(v, name, allow_none=True):
    if v is None or v == '':
        if allow_none:
            return None
        raise UserError(_('%s is required', name))
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise UserError(_('%s must be a number', name))
    if f < 0:
        raise UserError(_('%s cannot be negative', name))
    return f


def _txt(v):
    return None if v is None else str(v).strip()


class ProductProduct(models.Model):
    _inherit = 'product.product'

    grg_active_before_archive = fields.Boolean(copy=False, help='Set when the product is archived by the API, so a '
                                               'restore brings back exactly these variants.')


class GrgPoApi(models.AbstractModel):
    _inherit = 'grg.po.api'

    # ------------------------------------------------------------ helpers
    def _grg_penv(self):
        return self.with_context(tracking_disable=True, mail_create_nolog=True, mail_notrack=True).env

    @api.model
    def _grg_find_tax(self, env, gst, use):
        Tax = env['account.tax']
        company = env.company
        cands = Tax.search([('amount', '=', gst), ('type_tax_use', '=', use),
                            *Tax._check_company_domain(company)], order='sequence, id')
        if not cands:
            return Tax
        # prefer the company's own, intra-state GST (not IGST / reverse charge)
        def rank(t):
            n = (t.name or '').upper()
            return (t.company_id != company, 'IGST' in n, ' RC' in n or 'REVERSE' in n, t.sequence, t.id)
        return sorted(cands, key=rank)[0]

    @api.model
    def _grg_categ(self, env, category_name=None, pos_category_id=None, required=False):
        Cat = env['pos.category']
        if category_name not in (None, ''):
            c = Cat.search([('name', '=ilike', str(category_name).strip())], limit=1)
            if c:
                return c
        if pos_category_id not in (None, ''):
            c = Cat.search([('id', '=', int(str(pos_category_id).strip()) if str(pos_category_id).strip().isdigit() else 0)], limit=1)
            if c:
                return c
        if category_name in (None, '') and pos_category_id in (None, '') and not required:
            return Cat
        cats = Cat.search([])
        raise UserError(_("Category not found. Pass 'category_name' or a valid 'pos_category_id'. Available: [%s]",
                          ', '.join('%s: %s' % (c.id, c.name) for c in cats)))

    @api.model
    def _grg_attr_values(self, env, attrs):
        """[{'name','value'}] -> [(attribute, value)] creating missing attributes / values."""
        Attr, AttrVal = env['product.attribute'], env['product.attribute.value']
        out = []
        for a in attrs:
            attr = Attr.search([('name', '=ilike', a['name'])], limit=1, order='id') or \
                Attr.create({'name': a['name'], 'create_variant': 'always'})
            val = AttrVal.search([('attribute_id', '=', attr.id), ('name', '=ilike', a['value'])], limit=1, order='id') or \
                AttrVal.create({'attribute_id': attr.id, 'name': a['value']})
            out.append((attr, val))
        return out

    @api.model
    def _grg_norm_attrs(self, raw, where):
        attrs = []
        for ai, a in enumerate(raw if isinstance(raw, list) else []):
            a = a if isinstance(a, dict) else {}
            if not _txt(a.get('name')) or not _txt(a.get('value')):
                raise UserError(_('%s.attributes[%s] needs "name" and "value"', where, ai))
            attrs.append({'name': _txt(a['name']), 'value': _txt(a['value'])})
        names = [a['name'].lower() for a in attrs]
        if len(names) != len(set(names)):
            raise UserError(_('%s.attributes has the same attribute twice', where))
        return attrs

    @api.model
    def _grg_check_barcodes(self, env, barcodes, exclude_ids=()):
        barcodes = [b for b in barcodes if b]
        if len(barcodes) != len(set(barcodes)):
            raise UserError(_('The same barcode is used twice in the request.'))
        if not barcodes:
            return
        clash = env['product.product'].with_context(active_test=False).search(
            [('barcode', 'in', barcodes), ('id', 'not in', list(exclude_ids))])
        if clash:
            return {
                '_status': 409, 'success': False, 'duplicate_barcode': True,
                'error': _('Barcode already used: %s',
                           ', '.join('%s (%s)' % (p.barcode, p.display_name) for p in clash)),
                'existing': [{'product_id': p.id, 'product_tmpl_id': p.product_tmpl_id.id, 'name': p.display_name,
                              'barcode': p.barcode, 'active': p.active} for p in clash],
            }

    @api.model
    def _grg_find_variant(self, tmpl, value_ids):
        want = sorted(tmpl.attribute_line_ids.product_template_value_ids.filtered(
            lambda x: x.product_attribute_value_id.id in value_ids).ids)
        if len(want) != len(value_ids):
            return tmpl.env['product.product']
        for c in tmpl.with_context(active_test=False).product_variant_ids:
            if sorted(c.product_template_attribute_value_ids.ids) == want:
                return c
        return tmpl.env['product.product']

    @api.model
    def _grg_set_variant_prices(self, tmpl, rows, rebase=False):
        """rows: [(variant, selling)]. Odoo variant price = template price + price_extra of its values.

        rebase: no product-level price was sent, so the template price becomes the lowest variant price.
        A price difference goes on the Size value; without Size (or when one Size has two prices) on the
        attribute that can hold it: IMEI / serial first, then the one with the most values.
        Returns warnings for prices that could not be set exactly."""
        rows = list({var: sell for var, sell in rows if sell is not None}.items())
        if not rows:
            return []
        off = lambda x: abs(x) > 0.005
        if rebase and (all(off(sell - tmpl.list_price) for _v, sell in rows)
                       or any(off(sell - var.lst_price) for var, sell in rows)):
            tmpl.list_price = min(sell for _v, sell in rows)
        if not any(off(sell - var.lst_price) for var, sell in rows):
            return []
        lines = tmpl.attribute_line_ids
        if not lines:
            tmpl.list_price = rows[-1][1]
            return []

        asked = {var.id for var, _s in rows}
        others = tmpl.product_variant_ids.filtered(lambda x: x.id not in asked)

        def plan(line):
            """-> ({ptav: price_extra}, every asked price fits, prices of other variants change)"""
            wanted, fits = {}, True
            for var, sell in rows:
                ptavs = var.product_template_attribute_value_ids
                ptav = ptavs.filtered(lambda x: x.attribute_line_id == line)[:1]
                if not ptav:
                    fits = False
                    continue
                extra = sell - tmpl.list_price - sum((ptavs - ptav).mapped('price_extra'))
                fits = fits and not (ptav in wanted and off(wanted[ptav] - extra))
                wanted[ptav] = extra
            changed = {x.id for x, extra in wanted.items() if off(x.price_extra - extra)}
            return wanted, fits, any(changed & set(o.product_template_attribute_value_ids.ids) for o in others)

        name = lambda l: (l.attribute_id.name or '').strip().lower()
        ordered = lines.sorted(lambda l: (name(l) != 'size', not ('imei' in name(l) or 'serial' in name(l)),
                                          -len(l.value_ids), l.id))
        plans = [(line, *plan(line)) for line in ordered]
        best = next((p for p in plans if p[2] and name(p[0]) == 'size'), None) \
            or next((p for p in plans if p[2] and not p[3]), None) \
            or next((p for p in plans if p[2]), None) or plans[0]
        for ptav, extra in best[1].items():
            if off(ptav.price_extra - extra):
                ptav.price_extra = extra
        return [_('%(p)s: selling price %(s)s could not be set, saved as %(n)s (its attribute values are shared with '
                  'variants that have another price)', p=var.display_name, s=_n(sell), n=_n(round(var.lst_price, 2)))
                for var, sell in rows if off(sell - var.lst_price)]

    @api.model
    def _grg_product_dict(self, tmpl):
        tmpl = tmpl.with_context(active_test=False)
        shown = tmpl.with_context(active_test=True).product_variant_ids if tmpl.active else tmpl.product_variant_ids
        hsn = tmpl.l10n_in_hsn_code if 'l10n_in_hsn_code' in tmpl._fields else None
        return {
            'product_tmpl_id': tmpl.id,
            'product_name': tmpl.name,
            'active': tmpl.active,
            'track_inventory': bool(tmpl.is_storable),
            'available_in_pos': tmpl.available_in_pos,
            'sale_ok': tmpl.sale_ok,
            'purchase_ok': tmpl.purchase_ok,
            'category_name': tmpl.pos_categ_ids[:1].name or None,
            'pos_category_id': tmpl.pos_categ_ids[:1].id or None,
            'hsn_code': hsn or None,
            'gst_percent': _n(tmpl.supplier_taxes_id[:1].amount) if tmpl.supplier_taxes_id else
            (_n(tmpl.taxes_id[:1].amount) if tmpl.taxes_id else None),
            'sales_taxes': tmpl.taxes_id.mapped('name'),
            'purchase_taxes': tmpl.supplier_taxes_id.mapped('name'),
            'cost_price': _n(shown[:1].standard_price) if len(shown) == 1 else None,
            'selling_price': _n(tmpl.list_price),
            'default_code': tmpl.default_code or None,
            'barcode': tmpl.barcode or None,
            'uom': tmpl.uom_id.name,
            'company_id': tmpl.company_id.id or None,
            'variant_count': len(shown),
            'qty_available': _n(tmpl.qty_available) if tmpl.is_storable else None,
            'variants': [{
                'variant_id': v.id,
                'barcode': v.barcode or None,
                'default_code': v.default_code or None,
                'active': v.active,
                'attributes': [{'name': x.attribute_id.name, 'value': x.name}
                               for x in v.product_template_attribute_value_ids],
                'cost_price': _n(v.standard_price),
                'selling_price': _n(v.lst_price),
                'qty_available': _n(v.qty_available) if tmpl.is_storable else None,
            } for v in shown.sorted('id')],
        }

    @api.model
    def _grg_get_template(self, env, data, active_test=True):
        Tmpl = env['product.template'].with_context(active_test=active_test)
        Prod = env['product.product'].with_context(active_test=active_test)
        company = env.company
        scope = ['|', ('company_id', '=', False), ('company_id', '=', company.id)]
        if data.get('product_tmpl_id') not in (None, ''):
            t = Tmpl.search(scope + [('id', '=', int(data['product_tmpl_id']))], limit=1)
            if not t:
                raise MissingError(_('Product %s not found', data['product_tmpl_id']))
            return t, Prod
        if data.get('product_id') not in (None, ''):
            p = Prod.search(scope + [('id', '=', int(data['product_id']))], limit=1)
            if not p:
                raise MissingError(_('Product variant %s not found', data['product_id']))
            return p.product_tmpl_id, p
        if _txt(data.get('barcode')):
            p = Prod.search(scope + [('barcode', '=', _txt(data['barcode']))], limit=1)
            if not p:
                raise MissingError(_('No product with barcode %s', data['barcode']))
            return p.product_tmpl_id, p
        raise UserError(_('Send product_tmpl_id, product_id or barcode'))

    @api.model
    def _grg_product_taxes(self, env, vals, name, gst, warnings):
        """Taxes of a product created by parser-variants-v2 from gst_percent: purchase tax only, no sales tax (for now).
        0 = no taxes. Purchase: the company default when it has this rate, else the matching GST tax; when there is
        no such tax the default stays, with a warning."""
        vals['taxes_id'] = [(5, 0, 0)]
        default = env.company.account_purchase_tax_id
        if not gst:
            vals['supplier_taxes_id'] = [(5, 0, 0)]
        elif not default or default.amount != gst:
            tax = self._grg_find_tax(env, gst, 'purchase')
            if tax:
                vals['supplier_taxes_id'] = [(6, 0, tax.ids)]
            else:
                warnings.append(_('%(p)s: no active %(g)s%% purchase tax found, product keeps %(d)s',
                                  p=name, g=_n(gst), d=default.name or _('no tax')))

    @api.model
    def _grg_apply_taxes(self, env, vals, gst, warnings):
        if not gst:  # 0 % = no taxes on the product
            vals.update(taxes_id=[(5, 0, 0)], supplier_taxes_id=[(5, 0, 0)])
            return
        sale = self._grg_find_tax(env, gst, 'sale')
        purchase = self._grg_find_tax(env, gst, 'purchase')
        vals['taxes_id'] = [(6, 0, sale.ids)]
        vals['supplier_taxes_id'] = [(6, 0, purchase.ids)]
        if not sale:
            warnings.append(_('No active %s%% sales tax found; sales tax left empty', _n(gst)))
        if not purchase:
            warnings.append(_('No active %s%% purchase tax found; purchase tax left empty', _n(gst)))

    # ------------------------------------------------------------ stock helpers
    @api.model
    def _grg_stock_warehouse(self, env, warehouse_id=None):
        return self._grg_store_warehouse(warehouse_id)

    @api.model
    def _grg_set_stock(self, env, product, warehouse, quantity=None, add=None, reason=None):
        """On-hand quantity of `product` in `warehouse` (all its stock locations) set to `quantity`, or changed by
        `add`. Done as an Odoo inventory adjustment (stock move), so stock history and valuation stay right."""
        if not product.is_storable:
            raise UserError(_('%s does not track inventory (track_inventory is false); its quantity cannot be set.',
                              product.display_name))
        if not self.env.user.has_group('stock.group_stock_user'):
            raise AccessError(_("User %s needs the Inventory / User right to change stock quantities.", self.env.user.name))
        loc = warehouse.lot_stock_id
        before = product.with_context(warehouse_id=warehouse.id).qty_available
        target = quantity if quantity is not None else before + (add or 0.0)
        if target < 0:
            raise UserError(_('%(p)s: quantity cannot go below 0 (now %(now)s, change %(add)s)',
                              p=product.display_name, now=_n(before), add=_n(add)))
        diff = target - before
        if abs(diff) > 1e-9:
            Quant = env['stock.quant'].with_context(inventory_mode=True, inventory_name=reason or 'GRG API stock update')
            top = Quant._gather(product, loc, strict=True)
            top_qty = sum(top.mapped('quantity'))
            quant = Quant.create({'product_id': product.id, 'location_id': loc.id,
                                  'inventory_quantity': top_qty + diff})
            quant.with_context(inventory_name=reason or 'GRG API stock update')._apply_inventory()
            quant.inventory_quantity_set = False
            env.flush_all()
            env.invalidate_all()
        after = product.with_context(warehouse_id=warehouse.id).qty_available
        return before, after

    # ------------------------------------------------------------ GET product
    @api.model
    def grg_product_get(self, data):
        env = self._grg_penv()
        data = data or {}
        tmpl, _var = self._grg_get_template(env, data, active_test=False)
        out = {}
        if data.get('warehouse_id') not in (None, ''):
            wh = self._grg_stock_warehouse(env, data['warehouse_id'])
            tmpl = tmpl.with_context(warehouse_id=wh.id)
            out = {'warehouse_id': wh.id, 'warehouse_name': wh.name}
        return dict(self._grg_product_dict(tmpl), success=True, **out)

    # ------------------------------------------------------------ BULK GET
    @api.model
    def _grg_id_list(self, raw, name):
        if raw in (None, '', []):
            return []
        if isinstance(raw, (int, float, str)):
            raw = [x for x in str(raw).replace(';', ',').split(',') if x.strip()]
        if not isinstance(raw, (list, tuple)):
            raise UserError(_('%s must be a list, e.g. [12, 15, 31]', name))
        out, bad = [], []
        for x in raw:
            try:
                i = int(str(x).strip())
            except (TypeError, ValueError):
                bad.append(str(x))
                continue
            if i not in out:
                out.append(i)
        if bad:
            raise UserError(_('%(name)s must be numbers (bad: %(bad)s)', name=name, bad=', '.join(bad)))
        return out

    @api.model
    def grg_product_bulk(self, body):
        """Many products in one call: {"product_tmpl_ids": [..], "product_ids": [..variant ids..],
        "barcodes": [..], "warehouse_id": 1, "include_variants": true}. Read in one batch (no query per product)."""
        t0 = time.time()
        body = body if isinstance(body, dict) else {}
        env = self._grg_penv()
        tmpl_ids = self._grg_id_list(body.get('product_tmpl_ids'), 'product_tmpl_ids')
        var_ids = self._grg_id_list(body.get('product_ids'), 'product_ids')
        raw_bc = body.get('barcodes') or []
        if isinstance(raw_bc, str):
            raw_bc = raw_bc.split(',')
        barcodes = list(dict.fromkeys(b for b in (_txt(x) for x in raw_bc) if b))
        if not (tmpl_ids or var_ids or barcodes):
            raise UserError(_('Send product_tmpl_ids, product_ids (variant ids) or barcodes as a list'))
        if len(tmpl_ids) + len(var_ids) + len(barcodes) > 500:
            raise UserError(_('At most 500 ids and barcodes per call'))
        with_variants = _bool(body.get('include_variants'), True)
        scope = ['|', ('company_id', '=', False), ('company_id', '=', env.company.id)]
        ctx = {'active_test': False}
        out = {}
        if body.get('warehouse_id') not in (None, ''):
            wh = self._grg_stock_warehouse(env, body['warehouse_id'])
            ctx['warehouse_id'] = wh.id
            out = {'warehouse_id': wh.id, 'warehouse_name': wh.name}
        Tmpl = env['product.template'].with_context(**ctx)
        Prod = env['product.product'].with_context(**ctx)
        tmpls = Tmpl.search(scope + [('id', 'in', tmpl_ids)]) if tmpl_ids else Tmpl
        vars_ = Prod.search(scope + [('id', 'in', var_ids)]) if var_ids else Prod
        bc_vars = Prod.search(scope + [('barcode', 'in', barcodes)]) if barcodes else Prod
        # one recordset in request order -> Odoo reads every field (and stock) for all of them in batch
        order = [t for t in tmpl_ids if t in set(tmpls.ids)]
        by_var = {v.id: v.product_tmpl_id.id for v in vars_}
        by_bc = {v.barcode: v.product_tmpl_id.id for v in bc_vars}
        for t in [by_var[i] for i in var_ids if i in by_var] + [by_bc[b] for b in barcodes if b in by_bc]:
            if t not in order:
                order.append(t)
        records = Tmpl.browse(order)
        records.mapped('product_variant_ids')  # prefetch variants of all templates at once
        products = []
        for t in records:
            d = self._grg_product_dict(t)
            if not with_variants:
                d.pop('variants', None)
            products.append(d)
        return dict(out, **{
            'success': True,
            'count': len(products),
            'products': products,
            'variant_map': {str(i): by_var[i] for i in var_ids if i in by_var},
            'barcode_map': {b: by_bc[b] for b in barcodes if b in by_bc},
            'not_found': {
                'product_tmpl_ids': [i for i in tmpl_ids if i not in set(tmpls.ids)],
                'product_ids': [i for i in var_ids if i not in by_var],
                'barcodes': [b for b in barcodes if b not in by_bc],
            },
            'duration_ms': int((time.time() - t0) * 1000),
        })

    # ------------------------------------------------------------ CREATE
    @api.model
    def grg_product_create(self, body):
        t0 = time.time()
        body = body if isinstance(body, dict) else {}
        env = self._grg_penv()
        company = env.company
        warnings = []
        name = _txt(body.get('product_name'))
        if not name:
            raise UserError(_('product_name is required'))
        cost = _num(body.get('cost_price'), 'cost_price')
        sell = _num(body.get('selling_price'), 'selling_price')
        gst = _num(body.get('gst_percent'), 'gst_percent')
        track = _bool(body.get('track_inventory'), True)
        categ = self._grg_categ(env, body.get('category_name'), body.get('pos_category_id'))
        top_qty = _num(body.get('quantity'), 'quantity')

        raw_vars = body.get('variants') if isinstance(body.get('variants'), list) and body.get('variants') else []
        variants = []
        for vi, v in enumerate(raw_vars):
            v = v if isinstance(v, dict) else {}
            attrs = self._grg_norm_attrs(v.get('attributes'), 'variants[%s]' % vi)
            if not attrs:
                raise UserError(_('variants[%s].attributes is required (e.g. [{"name": "Size", "value": "M"}])', vi))
            variants.append({
                'attributes': attrs,
                'cost': _num(v.get('cost_price'), 'variants[%s].cost_price' % vi),
                'selling': _num(v.get('selling_price'), 'variants[%s].selling_price' % vi),
                'barcode': _txt(v.get('barcode')) or None,
                'default_code': _txt(v.get('default_code')) or None,
                'quantity': _num(v.get('quantity'), 'variants[%s].quantity' % vi),
            })
        wants_stock = (top_qty is not None and not variants) or any(v['quantity'] is not None for v in variants)
        if top_qty is not None and variants:
            raise UserError(_('With variants, send "quantity" inside each variant'))
        if wants_stock and not track:
            raise UserError(_('quantity needs "track_inventory": true (stock is not counted for untracked products)'))
        stock_wh = self._grg_stock_warehouse(env, body.get('warehouse_id')) if wants_stock else None
        keys = [tuple(sorted((a['name'].lower(), a['value'].lower()) for a in v['attributes'])) for v in variants]
        if len(keys) != len(set(keys)):
            raise UserError(_('Two variants have the same attributes'))
        if variants:
            names = [sorted(a['name'].lower() for a in v['attributes']) for v in variants]
            if any(n != names[0] for n in names):
                raise UserError(_('Every variant must use the same attribute names (e.g. all have Size and Colour)'))

        # duplicates: same name in this company / shared, barcodes
        Tmpl = env['product.template']
        dup = Tmpl.with_context(active_test=False).search(
            [('name', '=ilike', name), '|', ('company_id', '=', False), ('company_id', '=', company.id)], limit=1)
        if dup:
            return {
                '_status': 409, 'success': False, 'duplicate_product': True,
                'error': _('A product named "%(name)s" already exists (id %(id)s%(arch)s). Use /grg/api/product-update to change it.',
                           name=dup.name, id=dup.id, arch=', archived' if not dup.active else ''),
                'product_tmpl_id': dup.id, 'active': dup.active,
            }
        given_bc = [v['barcode'] for v in variants] if variants else [_txt(body.get('barcode')) or None]
        clash = self._grg_check_barcodes(env, given_bc)
        if clash:
            return clash
        auto_barcode = _bool(body.get('auto_barcode'), True)

        vals = {
            'name': name,
            'type': 'consu',
            'is_storable': track,
            'sale_ok': _bool(body.get('sale_ok'), True),
            'purchase_ok': _bool(body.get('purchase_ok'), True),
            'available_in_pos': _bool(body.get('available_in_pos'), True),
            'company_id': company.id,
            'tracking': 'none',
            'pos_categ_ids': [(6, 0, categ.ids)],
        }
        if cost is not None:
            vals['standard_price'] = cost
        if sell is not None:
            vals['list_price'] = sell
        if body.get('price_list') is not None:
            vals['description'] = '<pre>%s</pre>' % html_escape(json.dumps(body['price_list'], indent=2, ensure_ascii=False))
        if _txt(body.get('hsn_code')) and 'l10n_in_hsn_code' in Tmpl._fields:
            vals['l10n_in_hsn_code'] = _txt(body['hsn_code'])
        if gst is not None:
            self._grg_apply_taxes(env, vals, gst, warnings)
        if not variants:
            if _txt(body.get('barcode')):
                vals['barcode'] = _txt(body['barcode'])
            if _txt(body.get('default_code')):
                vals['default_code'] = _txt(body['default_code'])
        try:
            if variants:
                pairs = [self._grg_attr_values(env, v['attributes']) for v in variants]
                lines = {}
                for pl in pairs:
                    for attr, val in pl:
                        lines.setdefault(attr.id, [])
                        if val.id not in lines[attr.id]:
                            lines[attr.id].append(val.id)
                vals['attribute_line_ids'] = [(0, 0, {'attribute_id': aid, 'value_ids': [(6, 0, vids)]})
                                              for aid, vids in lines.items()]
            tmpl = Tmpl.create(vals)
            if variants:
                # attributes create every combination; keep only the requested ones
                keep = env['product.product']
                rows = []
                for v, pl in zip(variants, pairs):
                    var = self._grg_find_variant(tmpl, [val.id for _a, val in pl])
                    if not var:
                        raise UserError(_('Could not build variant %s', v['attributes']))
                    keep |= var
                    wv = {}
                    if v['cost'] is not None or cost is not None:
                        wv['standard_price'] = v['cost'] if v['cost'] is not None else cost
                    if v['barcode']:
                        wv['barcode'] = v['barcode']
                    elif auto_barcode:
                        wv['barcode'] = '3000000000000' + str(var.id)
                    if v['default_code']:
                        wv['default_code'] = v['default_code']
                    if wv:
                        var.write(wv)
                    rows.append((var, v['selling'] if v['selling'] is not None else sell))
                extra = tmpl.product_variant_ids - keep
                if extra:
                    extra.write({'active': False})
                warnings += self._grg_set_variant_prices(tmpl, rows, rebase=sell is None)
            else:
                var = tmpl.product_variant_ids[:1]
                if not var.barcode and auto_barcode:
                    var.barcode = '3000000000000' + str(var.id)
        except AccessError as e:
            raise AccessError('%s\n\n%s' % (e.args[0], RIGHTS_HINT))
        if stock_wh:
            reason = _txt(body.get('reason')) or 'Opening stock (GRG API)'
            if variants:
                for v, (var, _sell) in zip(variants, rows):
                    if v['quantity'] is not None:
                        self._grg_set_stock(env, var, stock_wh, quantity=v['quantity'], reason=reason)
            else:
                self._grg_set_stock(env, tmpl.product_variant_ids[:1], stock_wh, quantity=top_qty, reason=reason)
            tmpl = tmpl.with_context(warehouse_id=stock_wh.id)
        out = self._grg_product_dict(tmpl)
        if stock_wh:
            out.update(warehouse_id=stock_wh.id, warehouse_name=stock_wh.name)
        out.update(success=True, created=True, warnings=warnings,
                   message=_('Product %(name)s created with %(n)s variant(s).', name=tmpl.name, n=out['variant_count']),
                   stats={'duration_ms': int((time.time() - t0) * 1000)})
        return out

    # ------------------------------------------------------------ UPDATE
    @api.model
    def grg_product_update(self, body):
        """Changes only the fields that are sent. Variants are matched by variant_id, barcode or attributes;
        a variant with new attributes is added."""
        t0 = time.time()
        body = body if isinstance(body, dict) else {}
        env = self._grg_penv()
        company = env.company
        warnings = []
        tmpl, one_var = self._grg_get_template(env, body, active_test=False)
        if tmpl.company_id and tmpl.company_id != company:
            raise AccessError(_('Product %s belongs to another company', tmpl.id))
        vals = {}
        if 'product_name' in body:
            name = _txt(body.get('product_name'))
            if not name:
                raise UserError(_('product_name cannot be empty'))
            if name.lower() != (tmpl.name or '').lower():
                dup = env['product.template'].with_context(active_test=False).search(
                    [('name', '=ilike', name), ('id', '!=', tmpl.id),
                     '|', ('company_id', '=', False), ('company_id', '=', company.id)], limit=1)
                if dup:
                    return {'_status': 409, 'success': False, 'duplicate_product': True,
                            'error': _('Another product is already named "%(name)s" (id %(id)s)', name=dup.name, id=dup.id),
                            'product_tmpl_id': dup.id}
            vals['name'] = name
        if 'category_name' in body or 'pos_category_id' in body:
            categ = self._grg_categ(env, body.get('category_name'), body.get('pos_category_id'))
            vals['pos_categ_ids'] = [(6, 0, categ.ids)]
        if 'hsn_code' in body and 'l10n_in_hsn_code' in tmpl._fields:
            vals['l10n_in_hsn_code'] = _txt(body.get('hsn_code')) or False
        if body.get('gst_percent') not in (None, ''):
            self._grg_apply_taxes(env, vals, _num(body['gst_percent'], 'gst_percent'), warnings)
        # product_id / barcode of one variant of a multi-variant product: prices apply to that variant only
        variant_scope = bool(one_var) and not body.get('variants') and \
            len(tmpl.with_context(active_test=True).product_variant_ids) > 1
        sell = _num(body.get('selling_price'), 'selling_price') if 'selling_price' in body else None
        if sell is not None and not variant_scope:
            vals['list_price'] = sell
        cost = _num(body.get('cost_price'), 'cost_price') if 'cost_price' in body else None
        for key in ('track_inventory', 'available_in_pos', 'sale_ok', 'purchase_ok'):
            if key in body and body[key] is not None:
                vals['is_storable' if key == 'track_inventory' else key] = _bool(body[key])
        if 'price_list' in body:
            vals['description'] = ('<pre>%s</pre>' % html_escape(json.dumps(body['price_list'], indent=2, ensure_ascii=False))) \
                if body['price_list'] is not None else False
        if vals.get('is_storable') is False and tmpl.is_storable and tmpl.qty_available:
            warnings.append(_('Inventory tracking turned off while %s units are on hand', _n(tmpl.qty_available)))

        raw_vars = body.get('variants') if isinstance(body.get('variants'), list) else []
        single = len(tmpl.with_context(active_test=False).product_variant_ids) == 1 and not raw_vars
        target = one_var if one_var and not raw_vars else (tmpl.product_variant_ids[:1] if single else env['product.product'])
        new_bc = []
        by_id = body.get('product_tmpl_id') not in (None, '') or body.get('product_id') not in (None, '')
        top_bc = _txt(body.get('new_barcode')) or (_txt(body.get('barcode')) if by_id else None)
        if top_bc and not target:
            raise UserError(_('This product has several variants: change barcodes inside "variants"'))
        if top_bc and top_bc != target.barcode:
            new_bc.append((target, top_bc))
        var_rows = [(one_var, sell)] if variant_scope and sell is not None else []
        for vi, v in enumerate(raw_vars):
            v = v if isinstance(v, dict) else {}
            var = env['product.product']
            if v.get('variant_id') not in (None, ''):
                var = tmpl.with_context(active_test=False).product_variant_ids.filtered(lambda x: x.id == int(v['variant_id']))
                if not var:
                    raise MissingError(_('variants[%s]: variant %s is not a variant of product %s', vi, v['variant_id'], tmpl.id))
            attrs = self._grg_norm_attrs(v.get('attributes'), 'variants[%s]' % vi) if v.get('attributes') else []
            if not var and attrs:
                pl = self._grg_attr_values(env, attrs)
                var = self._grg_find_variant(tmpl, [val.id for _a, val in pl])
                if not var:
                    # new variant: add missing values to the template's attribute lines
                    cmds = []
                    have = {l.attribute_id.id: l for l in tmpl.attribute_line_ids}
                    if have and set(have) != {a.id for a, _v in pl}:
                        raise UserError(_('variants[%(i)s]: send the same attributes as the product has (%(names)s)',
                                          i=vi, names=', '.join(tmpl.attribute_line_ids.attribute_id.mapped('name'))))
                    for attr, val in pl:
                        line = have.get(attr.id)
                        if not line:
                            cmds.append((0, 0, {'attribute_id': attr.id, 'value_ids': [(6, 0, [val.id])]}))
                        elif val not in line.value_ids:
                            cmds.append((1, line.id, {'value_ids': [(4, val.id)]}))
                    all_before = tmpl.with_context(active_test=False).product_variant_ids
                    inactive_before = all_before.filtered(lambda x: not x.active)
                    if cmds:
                        tmpl.write({'attribute_line_ids': cmds})
                    var = self._grg_find_variant(tmpl, [val.id for _a, val in pl])
                    if not var:
                        raise UserError(_('variants[%s]: could not create the variant', vi))
                    # only the requested combination becomes active; combinations Odoo adds or re-activates go back
                    others = (tmpl.with_context(active_test=False).product_variant_ids - all_before) | inactive_before
                    others = (others - var).filtered('active')
                    if others:
                        others.write({'active': False})
                    if not var.active:
                        var.active = True
                    if not var.barcode and _bool(body.get('auto_barcode'), True) and not _txt(v.get('barcode')):
                        var.barcode = '3000000000000' + str(var.id)
            if not var and _txt(v.get('barcode')):
                var = tmpl.with_context(active_test=False).product_variant_ids.filtered(lambda x: x.barcode == _txt(v['barcode']))
            if not var:
                raise UserError(_('variants[%s]: send variant_id, attributes or barcode', vi))
            wv = {}
            vc = _num(v.get('cost_price'), 'variants[%s].cost_price' % vi)
            if vc is not None:
                wv['standard_price'] = vc
            if 'default_code' in v:
                wv['default_code'] = _txt(v.get('default_code')) or False
            if 'active' in v:
                wv['active'] = _bool(v['active'])
            if wv:
                var.write(wv)
            nb = _txt(v.get('new_barcode'))
            if not nb and (v.get('variant_id') not in (None, '') or attrs) and _txt(v.get('barcode')):
                nb = _txt(v['barcode'])
            if nb and nb != var.barcode:
                new_bc.append((var, nb))
            vs = _num(v.get('selling_price'), 'variants[%s].selling_price' % vi)
            if vs is not None:
                var_rows.append((var, vs))
        if new_bc:
            clash = self._grg_check_barcodes(env, [b for _v, b in new_bc], exclude_ids=[v.id for v, _b in new_bc])
            if clash:
                return clash
        try:
            if vals:
                tmpl.write(vals)
            if cost is not None:
                (target or tmpl.product_variant_ids).write({'standard_price': cost})
            if target and 'default_code' in body:
                target.default_code = _txt(body.get('default_code')) or False
            for var, bc in new_bc:
                var.barcode = bc
            if var_rows:
                warnings += self._grg_set_variant_prices(tmpl, var_rows)
        except AccessError as e:
            raise AccessError('%s\n\n%s' % (e.args[0], RIGHTS_HINT))
        out = self._grg_product_dict(tmpl)
        out.update(success=True, updated=True, warnings=warnings,
                   fields_changed=sorted(set(list(vals)) | ({'standard_price'} if cost is not None else set())
                                         | ({'barcode'} if new_bc else set()) | ({'variants'} if raw_vars else set())),
                   message=_('Product %s updated.', tmpl.name),
                   stats={'duration_ms': int((time.time() - t0) * 1000)})
        return out

    # ------------------------------------------------------------ ARCHIVE / RESTORE
    @api.model
    def grg_product_archive(self, body):
        """Archive ("delete") a product, or one variant when product_id / a variant barcode is sent and the product
        has other active variants. "restore": true brings it back."""
        body = body if isinstance(body, dict) else {}
        env = self._grg_penv()
        restore = _bool(body.get('restore'), False)
        tmpl, var = self._grg_get_template(env, body, active_test=False)
        if tmpl.company_id and tmpl.company_id != env.company:
            raise AccessError(_('Product %s belongs to another company', tmpl.id))
        whole = _bool(body.get('whole_product'), False)
        active_vars = tmpl.with_context(active_test=True).product_variant_ids
        try:
            if var and not whole and (restore or len(active_vars - var) > 0):
                scope = 'variant'
                if restore and not tmpl.active:
                    tmpl.active = True
                    (tmpl.with_context(active_test=False).product_variant_ids - var).write({'active': False})
                var.active = restore
            else:
                scope = 'product'
                allv = tmpl.with_context(active_test=False).product_variant_ids
                if restore:
                    tmpl.active = True
                    # bring back the variants that were active when it was archived
                    back = allv if _bool(body.get('restore_all_variants'), False) else \
                        (allv.filtered('grg_active_before_archive') or allv.filtered('barcode') or allv)
                    back.filtered(lambda v: not v.active).write({'active': True})
                    allv.filtered('grg_active_before_archive').write({'grg_active_before_archive': False})
                else:
                    allv.write({'grg_active_before_archive': False})
                    allv.filtered('active').write({'grg_active_before_archive': True})
                    tmpl.active = False
        except AccessError as e:
            raise AccessError('%s\n\n%s' % (e.args[0], RIGHTS_HINT))
        out = self._grg_product_dict(tmpl)
        out.update(success=True, archived=not restore, restored=restore, scope=scope,
                   message=(_('%s restored.') if restore else _('%s archived. It no longer shows in POS, sales or purchase.'))
                   % (var.display_name if scope == 'variant' else tmpl.name))
        return out

    # ------------------------------------------------------------ STOCK COUNT
    @api.model
    def grg_product_stock(self, body):
        """Set ("quantity") or change ("add", may be negative) the on-hand count of one or many products in a
        warehouse. All items succeed or none do."""
        t0 = time.time()
        body = body if isinstance(body, dict) else {}
        env = self._grg_penv()
        items = body.get('items') if isinstance(body.get('items'), list) else None
        if items is None:
            items = [{k: body.get(k) for k in ('product_tmpl_id', 'product_id', 'barcode', 'quantity', 'add')}]
        if not items:
            raise UserError(_('items must be a non-empty array'))
        if len(items) > 500:
            raise UserError(_('At most 500 items per call'))
        wh = self._grg_stock_warehouse(env, body.get('warehouse_id'))
        reason = _txt(body.get('reason')) or 'Stock count (GRG API)'
        done, seen = [], set()
        for i, it in enumerate(items):
            it = it if isinstance(it, dict) else {}
            qty = _num(it.get('quantity'), 'items[%s].quantity' % i)
            add = it.get('add')
            if add not in (None, ''):
                try:
                    add = float(add)
                except (TypeError, ValueError):
                    raise UserError(_('items[%s].add must be a number', i))
            else:
                add = None
            if (qty is None) == (add is None):
                raise UserError(_('items[%s]: send either "quantity" (set to) or "add" (change by)', i))
            tmpl, var = self._grg_get_template(env, it)
            if not var:
                actives = tmpl.product_variant_ids
                if len(actives) != 1:
                    raise UserError(_('items[%(i)s]: %(name)s has %(n)s variants; send product_id or the variant barcode',
                                      i=i, name=tmpl.name, n=len(actives)))
                var = actives
            if var.id in seen:
                raise UserError(_('items[%s]: %s is listed twice', i, var.display_name))
            seen.add(var.id)
            before, after = self._grg_set_stock(env, var, wh, quantity=qty, add=add, reason=reason)
            done.append({
                'product_id': var.id, 'product_tmpl_id': tmpl.id, 'name': var.display_name,
                'barcode': var.barcode or None, 'before': _n(before), 'after': _n(after),
                'change': _n(after - before),
            })
        return {
            'success': True, 'warehouse_id': wh.id, 'warehouse_name': wh.name, 'reason': reason,
            'count': len(done), 'items': done,
            'message': _('Stock updated for %s product(s) in %s.', len(done), wh.name),
            'stats': {'duration_ms': int((time.time() - t0) * 1000)},
        }
