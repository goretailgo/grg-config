# -*- coding: utf-8 -*-
"""Label designer APIs.

label-fields: every printable field of the API key's company, grouped (Prices / Product / Lot / Company). Built live
              from Odoo, so a new product attribute (RAM, Colour...) or custom field shows up without a code change.
label-data:   the values of those fields for one or more barcodes. The keys are the same in both APIs.
"""
import math
import re

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import MissingError, UserError
from odoo.tools import html2plaintext

from .grg_po_api import _js_parse_float, _n
from .grg_product_api import _txt

MAX_LABELS = 100

# Keys the phone designer already uses in saved designs (LD.FIELDS): never rename them. {key: label}
COMMON = {
    'prices': {
        'product.list_price': 'MRP',
        'product.discount': 'Discount',
        'product.offer_price': 'Offer Price',
        'product.standard_price': 'Cost Price',
    },
    'product': {
        'product.name': 'Product Name',
        'product.barcode': 'Barcode',
        'product.code': 'SKU / Internal Reference',
        'product.brand': 'Brand',
        'product.variant': 'Variant (all attributes)',
        'product.categ_id': 'Category',
        'product.hsn_code': 'HSN Code',
        'product.gst_rate': 'GST %',
        'product.weight': 'Weight',
        'product.description': 'Description',
        'product.url': 'Product URL',
    },
    'lot': {
        'lot.name': 'Lot / Serial Number',
        'lot.batch_no': 'Batch No',
        'lot.mfg_date': 'Mfg Date',
        'lot.expiration_date': 'Expiry Date',
        'lot.product_qty': 'Lot Quantity',
    },
    'company': {
        'company.name': 'Company Name',
        'company.phone': 'Phone',
        'company.email': 'Email',
        'company.website': 'Website',
        'company.address': 'Address',
        'company.gstin': 'GSTIN',
    },
}
CATEGORY_NAMES = {'prices': 'Prices', 'product': 'Product', 'lot': 'Lot / Serial', 'company': 'Company'}
MODELS = {'product': 'product.product', 'lot': 'stock.lot', 'company': 'res.company'}
# keys whose Odoo field may not exist in this database: first one found is used
OPTIONAL = {
    'product.brand': ('product.product', ('product_brand_id', 'brand_id', 'x_brand')),
    'product.hsn_code': ('product.product', ('l10n_in_hsn_code',)),
    'product.url': ('product.product', ('website_url', 'x_url')),
    'lot.mfg_date': ('stock.lot', ('production_date', 'mfg_date', 'x_mfg_date')),
}
TYPES = {'char': 'text', 'text': 'text', 'html': 'text', 'selection': 'text', 'many2one': 'text', 'many2many': 'text',
         'integer': 'number', 'float': 'number', 'monetary': 'number', 'boolean': 'boolean',
         'date': 'date', 'datetime': 'date'}
# not label material: chatter / activity plumbing, record ids, this module's own settings, and anything secret
SKIP = re.compile(r'^(id|has_message|parent_path|combination_indices|valid_product_template_attribute_line_ids'
                  r'|product_template_attribute_value_ids|product_template_variant_value_ids|import_attribute_values)$'
                  r'|^(message_|activity_|my_activity_|grg_|can_image_|show_)|_(placeholder|warning|warn_msg)$'
                  r'|passw|secret|token|api_?key|credential|private_key|certificate')


def _slug(name):
    """'IMEI / Serial' -> 'imei_serial' (non-English letters are kept)."""
    return re.sub(r'[\s!-/:-@\[-`{-~]+', '_', (name or '').strip().lower()).strip('_')


class GrgPoApi(models.AbstractModel):
    _inherit = 'grg.po.api'

    # ------------------------------------------------------------ attributes of this company
    @api.model
    def _grg_label_attributes(self):
        """{'product.attr.ram': {'label', 'ids', 'sample'}}: attributes used on this company's products (or on products
        shared by all companies), plus attributes not on any product yet that were created by a user of this company.
        Odoo attributes have no company of their own, hence the explicit filter."""
        company = self.env.company
        Line = self.env['product.template.attribute.line'].sudo()
        used = dict(Line._read_group(
            [('product_tmpl_id.company_id', 'in', [False] + company.parent_ids.ids)], ['attribute_id'], ['id:max']))
        attributes = self.env['product.attribute'].sudo().search([])
        used_anywhere = {a.id for [a] in Line._read_group([], ['attribute_id'])}
        out = {}
        for attr in attributes:
            if attr in used:
                sample = Line.browse(used[attr]).value_ids[:1].name
            elif attr.id not in used_anywhere and company in attr.create_uid.company_ids:
                sample = attr.value_ids[:1].name
            else:
                continue
            entry = out.setdefault('product.attr.%s' % (_slug(attr.name) or attr.id),
                                   {'label': attr.name.strip(), 'ids': [], 'sample': ''})
            entry['ids'].append(attr.id)   # same name twice in Odoo -> one label field
            entry['sample'] = entry['sample'] or sample or ''
        return out

    # ------------------------------------------------------------ field catalogue
    @api.model
    def _grg_label_catalogue(self):
        """{category: [field, ...]}, common fields first, then attributes, custom fields and every other Odoo field."""
        out = {}
        attributes = self._grg_label_attributes()
        for cat, common in COMMON.items():
            rows = []
            model = MODELS.get(cat)
            if model and not self.env[model].has_access('read'):
                out[cat] = rows   # e.g. lots need the Inventory / User right
                continue
            for key, label in common.items():
                kind = 'number' if key in ('product.list_price', 'product.offer_price', 'product.standard_price',
                                           'product.weight', 'lot.product_qty') else \
                    'date' if key.endswith('_date') else 'text'
                if key in OPTIONAL and not self._grg_label_optional(key) and \
                        not (key == 'product.brand' and 'product.attr.brand' in attributes):
                    continue
                if key == 'lot.expiration_date' and 'expiration_date' not in self.env['stock.lot']._fields:
                    continue
                rows.append({'key': key, 'label': label, 'type': kind, 'source': 'odoo', 'common': True})
            if cat == 'product':
                rows += [{'key': k, 'label': a['label'], 'type': 'text', 'source': 'attribute', 'common': True,
                          'sample': a['sample']} for k, a in attributes.items()]
            if model:
                prefix = cat + '.'
                done = {k for c in COMMON.values() for k in c}
                more = []
                for fname, info in self.env[model].fields_get(attributes=['type', 'string']).items():
                    key = prefix + fname
                    if key in done or info['type'] not in TYPES or SKIP.search(fname):
                        continue
                    field = self.env[model]._fields[fname]
                    custom = (field.inherited_field or field).manual   # made in Settings > Technical > Fields
                    more.append({'key': key, 'label': info['string'], 'type': TYPES[info['type']],
                                 'source': 'custom' if custom else 'odoo', 'common': bool(custom)})
                rows += sorted(more, key=lambda r: (not r['common'], r['label'].lower(), r['key']))
            out[cat] = rows
        return out

    @api.model
    def _grg_label_optional(self, key):
        model, names = OPTIONAL[key]
        Model = self.env[model]
        return next((n for n in names if n in Model._fields and Model._has_field_access(Model._fields[n], 'read')), None)

    @api.model
    def grg_label_fields(self):
        company = self.env.company
        catalogue = self._grg_label_catalogue()
        return {
            'success': True,
            'company_id': company.id,
            'company_name': company.name,
            'count': sum(len(rows) for rows in catalogue.values()),
            'categories': [{'key': cat, 'name': CATEGORY_NAMES[cat], 'count': len(rows), 'fields': rows}
                           for cat, rows in catalogue.items()],
        }

    # ------------------------------------------------------------ values
    @api.model
    def _grg_label_text(self, rec, fname):
        """Field value ready to print: empty -> '', dates DD/MM/YYYY, relations -> names, HTML -> plain text."""
        field = rec._fields[fname]
        try:
            with self.env.cr.savepoint(flush=False):   # one unreadable field must not fail the whole label
                value = rec[fname]
                if field.type == 'boolean':
                    return 'Yes' if value else 'No'
                if field.type in ('integer', 'float', 'monetary'):
                    return _n(round(float(value or 0), 3))
                if not value:
                    return ''
                if field.type == 'many2one':
                    return value.display_name or ''
                if field.type == 'many2many':
                    return ', '.join(x for x in value.mapped('display_name') if x)
                if field.type == 'selection':
                    return dict(field._description_selection(self.env)).get(value, value)
                if field.type == 'html':
                    return html2plaintext(value).strip()
                if field.type == 'datetime':
                    tz = pytz.timezone(self.env.user.tz or 'Asia/Kolkata')
                    return pytz.utc.localize(value).astimezone(tz).strftime('%d/%m/%Y')
                if field.type == 'date':
                    return value.strftime('%d/%m/%Y')
                return str(value)
        except Exception:  # noqa: BLE001
            return ''

    @api.model
    def _grg_label_offer(self, product):
        """MRP (this variant's own sales price), discount text and offer price. Same discount and rounding rule as
        print-label: discount from the price_list JSON in the product notes, else the Configuration Object."""
        cfg = self._grg_apply_odoo_overrides(self.env.company.grg_get_po_config()).get('config_user_rp1') or {}
        rule = self._grg_product_price_json(product)
        if not rule or rule.get('price_list_default') is True:
            raw = cfg.get('discount_percentage')
            raw = '' if raw is None or isinstance(raw, bool) else str(raw)
            steps = [float(x) for x in re.findall(r'\d+(?:\.\d+)?', raw)]   # '50% + 25%' -> 50 % off, then 25 % off
        else:
            part = next((rule[k] for k in ('percentage_profit', 'flat') if isinstance(rule.get(k), dict)), {})
            steps = [_js_parse_float(part.get('discount'))]
        steps = [x for x in steps if 0 < x < 100]
        mrp = offer = product.lst_price or 0.0
        for x in steps:
            offer *= 1 - x / 100
        round_by = cfg.get('mrp_roundof_by')
        if isinstance(round_by, (int, float)) and not isinstance(round_by, bool) and round_by > 0:
            offer = math.floor(offer / round_by + 0.5) * round_by
        else:
            offer = math.floor(offer * 100 + 0.5) / 100
        return {'mrp': _n(float(mrp)), 'offer': _n(float(offer)),
                'discount_text': ' + '.join('%s%%' % _n(x) for x in steps) or '0%'}

    @api.model
    def _grg_label_attr_value(self, product, attr_ids):
        """This variant's value; for attributes that make no variants, the values set on the product."""
        value = product.product_template_attribute_value_ids.filtered(lambda v: v.attribute_id.id in attr_ids)
        if not value:
            value = product.attribute_line_ids.filtered(lambda l: l.attribute_id.id in attr_ids).value_ids
        return ', '.join(value.mapped('name'))

    @api.model
    def _grg_label_lot(self, product, lot_name):
        Lot = self.env['stock.lot']
        if not Lot.has_access('read'):
            return Lot
        domain = [('product_id', '=', product.id), ('company_id', 'in', [False, self.env.company.id])]
        if lot_name:
            return Lot.search(domain + [('name', '=', lot_name)], limit=1)
        lots = Lot.search(domain, limit=2)
        return lots if len(lots) == 1 else Lot   # several lots: never guess which one is on the label

    @api.model
    def _grg_label_values(self, product, lot, keys, attributes):
        company = self.env.company
        prices, data = None, {}
        for key in keys:
            prefix, fname = key.split('.', 1)
            rec = {'product': product, 'lot': lot, 'company': company}[prefix]
            if key in attributes:
                value = self._grg_label_attr_value(product, attributes[key]['ids'])
            elif not rec:
                value = ''
            elif key in ('product.list_price', 'product.discount', 'product.offer_price'):
                prices = prices or self._grg_label_offer(product)
                value = {'product.list_price': prices['mrp'], 'product.discount': prices['discount_text'],
                         'product.offer_price': prices['offer']}[key]
            elif key in OPTIONAL:
                source = self._grg_label_optional(key)
                value = self._grg_label_text(rec, source) if source else ''
                if key == 'product.brand' and not value and 'product.attr.brand' in attributes:
                    value = self._grg_label_attr_value(product, attributes['product.attr.brand']['ids'])
            elif key == 'product.code':
                value = product.default_code or ''
            elif key == 'product.gst_rate':
                tax = product.supplier_taxes_id[:1] or product.taxes_id[:1]
                value = '%s%%' % _n(tax.amount) if tax else ''
            elif key == 'product.variant':
                value = ', '.join(product.product_template_attribute_value_ids.mapped('name'))
            elif key == 'product.categ_id':
                value = product.pos_categ_ids[:1].name or product.categ_id.name or ''   # shops use POS categories
            elif key == 'product.description':
                # the Notes field also holds the price_list JSON: never print that
                notes = re.sub(r'\{[\s\S]*\}', '', html2plaintext(product.description or ''))
                value = (product.description_sale or notes).strip()
            elif key == 'lot.batch_no':
                value = lot.name or ''
            elif key == 'company.gstin':
                value = company.vat or ''
            elif key == 'company.address':
                value = ', '.join(x for x in (company.street, company.street2, company.city, company.state_id.name,
                                              company.zip) if x)
            else:
                value = self._grg_label_text(rec, fname)
                if key in ('product.weight', 'product.volume'):
                    value = value or ''   # 0 = not set
            data[key] = value
        return data

    @api.model
    def grg_label_data(self, barcode=None, product_id=None, field_keys=None, lot=None):
        barcodes = list(dict.fromkeys(b for b in (_txt(x) for x in str(barcode or '').split(',')) if b))
        ids = self._grg_id_list(product_id, 'product_id')
        if not barcodes and not ids:
            raise UserError(_('Send ?barcode=<BARCODE> (or several, comma separated) or ?product_id=<VARIANT_ID>'))
        if len(barcodes) + len(ids) > MAX_LABELS:
            raise UserError(_('At most %s labels per call', MAX_LABELS))
        scope = [('company_id', 'in', [False] + self.env.company.parent_ids.ids)]
        Product = self.env['product.product'].with_context(active_test=False)
        by_barcode = {p.barcode: p for p in Product.search(scope + [('barcode', 'in', barcodes)])} if barcodes else {}
        by_id = {p.id: p for p in Product.search(scope + [('id', 'in', ids)])} if ids else {}
        products = [by_barcode[b] for b in barcodes if b in by_barcode] + [by_id[i] for i in ids if i in by_id]
        if not products:
            raise MissingError(_('No product found for %s', ', '.join(barcodes + [str(i) for i in ids])))

        attributes = self._grg_label_attributes()
        rows = [r for cat in self._grg_label_catalogue().values() for r in cat]
        wanted = list(dict.fromkeys(k for k in (_txt(x) for x in str(field_keys or '').split(',')) if k))
        known = {r['key'] for r in rows}
        keys = [k for k in wanted if k in known] if wanted else [r['key'] for r in rows if r['common']]
        missing = [k for k in wanted if k not in known]
        labels = []
        for p in products:
            data = self._grg_label_values(p, self._grg_label_lot(p, _txt(lot)), keys, attributes)
            data.update(dict.fromkeys(missing, ''))   # an old design must still print, with that field blank
            labels.append({'product_id': p.id, 'product_tmpl_id': p.product_tmpl_id.id, 'barcode': p.barcode or None,
                           'data': data})
        return {
            'success': True,
            'company_id': self.env.company.id,
            'company_name': self.env.company.name,
            'count': len(labels),
            'labels': labels,
            'not_found': [b for b in barcodes if b not in by_barcode] + [i for i in ids if i not in by_id],
            'missing_fields': missing,
        }
