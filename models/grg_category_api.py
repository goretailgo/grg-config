# -*- coding: utf-8 -*-
"""POS category APIs: get / list, create and delete (the categories used by products and the POS screen)."""
from odoo import _, api, models
from odoo.exceptions import AccessError, MissingError, UserError

RIGHTS = "Give the API-key user the Point of Sale 'Administrator' right to create or delete categories."


class GrgPoApi(models.AbstractModel):
    _inherit = 'grg.po.api'

    @api.model
    def _grg_cat_counts(self, cats):
        if not cats:
            return {}
        company = self.env.company
        rows = self.env['product.template']._read_group(
            [('pos_categ_ids', 'in', cats.ids), '|', ('company_id', '=', False), ('company_id', '=', company.id)],
            ['pos_categ_ids'], ['__count'])
        return {c.id: n for c, n in rows}

    @api.model
    def _grg_cat_dict(self, c, counts):
        return {
            'category_id': c.id,
            'name': c.name,
            'full_name': c.display_name,
            'parent_id': c.parent_id.id or None,
            'parent_name': c.parent_id.name or None,
            'sequence': c.sequence,
            'color': c.color,
            'child_count': len(c.child_ids),
            'product_count': counts.get(c.id, 0),
            'has_image': bool(c.image_128),
        }

    @api.model
    def _grg_find_cat(self, data, label='category'):
        Cat = self.env['pos.category']
        cid = data.get('category_id')
        if cid not in (None, ''):
            try:
                cat = Cat.browse(int(cid)).exists()
            except (TypeError, ValueError):
                raise UserError(_('category_id must be a number'))
            if not cat:
                raise MissingError(_('Category %s not found', cid))
            return cat
        name = str(data.get('name') or '').strip()
        if name:
            cats = Cat.search([('name', '=ilike', name)])
            if not cats:
                raise MissingError(_('Category "%s" not found', name))
            if len(cats) > 1:
                raise UserError(_('Several categories are named "%(name)s" (%(ids)s); send category_id',
                                  name=name, ids=', '.join(str(i) for i in cats.ids)))
            return cats
        raise UserError(_('Send category_id or name of the %s', label))

    # ------------------------------------------------------------ GET
    @api.model
    def grg_category_get(self, data):
        data = data or {}
        Cat = self.env['pos.category']
        if data.get('category_id') not in (None, '') or (data.get('name') and not data.get('q')):
            cat = self._grg_find_cat(data)
            counts = self._grg_cat_counts(cat | cat.child_ids)
            out = self._grg_cat_dict(cat, counts)
            out['children'] = [self._grg_cat_dict(ch, counts) for ch in cat.child_ids]
            return dict(out, success=True)
        domain = []
        if str(data.get('q') or '').strip():
            domain.append(('name', 'ilike', str(data['q']).strip()))
        if data.get('parent_id') not in (None, ''):
            pid = str(data['parent_id']).strip()
            domain.append(('parent_id', '=', False if pid in ('0', 'false', 'none') else int(pid)))
        cats = Cat.search(domain)
        counts = self._grg_cat_counts(cats)
        return {'success': True, 'count': len(cats), 'categories': [self._grg_cat_dict(c, counts) for c in cats]}

    # ------------------------------------------------------------ GET BY IDS
    @api.model
    def grg_category_by_ids(self, data):
        """{"category_ids": [3, 7, 9], "include_children": false} -> those categories in the order sent;
        ids that don't exist are listed in not_found (no error)."""
        data = data or {}
        raw = data.get('category_ids', data.get('ids'))
        if isinstance(raw, (int, float)):
            raw = [raw]
        elif isinstance(raw, str):
            raw = [x for x in raw.replace(';', ',').split(',') if x.strip()]
        if not isinstance(raw, (list, tuple)) or not raw:
            raise UserError(_('Send category_ids as a list, e.g. [3, 7, 9]'))
        ids, bad = [], []
        for x in raw:
            try:
                i = int(str(x).strip())
            except (TypeError, ValueError):
                bad.append(x)
                continue
            if i not in ids:
                ids.append(i)
        if bad:
            raise UserError(_('category_ids must be numbers (bad: %s)', ', '.join(str(b) for b in bad)))
        if len(ids) > 500:
            raise UserError(_('At most 500 category_ids per call'))
        found = self.env['pos.category'].browse(ids).exists()
        by_id = {c.id: c for c in found}
        kids = data.get('include_children') in (True, 1, '1', 'true', 'True', 'yes')
        counts = self._grg_cat_counts(found | found.child_ids if kids else found)
        out = []
        for i in ids:
            c = by_id.get(i)
            if not c:
                continue
            d = self._grg_cat_dict(c, counts)
            if kids:
                d['children'] = [self._grg_cat_dict(ch, counts) for ch in c.child_ids]
            out.append(d)
        return {'success': True, 'count': len(out), 'categories': out,
                'not_found': [i for i in ids if i not in by_id]}

    # ------------------------------------------------------------ CREATE
    @api.model
    def grg_category_create(self, body):
        body = body if isinstance(body, dict) else {}
        Cat = self.env['pos.category']
        name = ' '.join(str(body.get('name') or '').split())
        if not name:
            raise UserError(_('name is required'))
        parent = Cat
        if body.get('parent_id') not in (None, '') or str(body.get('parent_name') or '').strip():
            parent = self._grg_find_cat({'category_id': body.get('parent_id'), 'name': body.get('parent_name')},
                                        'parent category')
        dup = Cat.search([('name', '=ilike', name), ('parent_id', '=', parent.id or False)], limit=1)
        if dup:
            return {'_status': 409, 'success': False, 'duplicate_category': True,
                    'error': _('Category "%(name)s" already exists%(under)s (id %(id)s)', name=dup.name, id=dup.id,
                               under=(' under %s' % parent.name) if parent else ''),
                    'category_id': dup.id}
        vals = {'name': name, 'parent_id': parent.id or False}
        if body.get('sequence') not in (None, ''):
            try:
                vals['sequence'] = int(body['sequence'])
            except (TypeError, ValueError):
                raise UserError(_('sequence must be a whole number'))
        if body.get('color') not in (None, ''):
            try:
                color = int(body['color'])
            except (TypeError, ValueError):
                color = -1
            if not 0 <= color <= 11:
                raise UserError(_('color must be 0 to 11 (Odoo colour index)'))
            vals['color'] = color
        try:
            cat = Cat.create(vals)
        except AccessError:
            raise AccessError(_('User %(user)s cannot create categories. %(hint)s', user=self.env.user.name, hint=RIGHTS))
        out = self._grg_cat_dict(cat, {})
        return dict(out, success=True, created=True, message=_('Category %s created.', cat.display_name))

    # ------------------------------------------------------------ DELETE
    @api.model
    def grg_category_delete(self, body):
        """Deletes a category. If products use it: 409, unless "move_products_to" (category id) moves them to
        another category, or "force": true just removes it from those products. Sub-categories move up one level."""
        body = body if isinstance(body, dict) else {}
        cat = self._grg_find_cat(body)
        Tmpl = self.env['product.template'].with_context(active_test=False)
        products = Tmpl.search([('pos_categ_ids', 'in', cat.ids)])
        move_to = self.env['pos.category']
        if body.get('move_products_to') not in (None, ''):
            move_to = self._grg_find_cat({'category_id': body['move_products_to']}, 'target category')
            if move_to == cat:
                raise UserError(_('move_products_to must be another category'))
        force = str(body.get('force') or '').lower() in ('1', 'true', 'yes')
        if products and not move_to and not force:
            return {'_status': 409, 'success': False, 'in_use': True, 'category_id': cat.id,
                    'product_count': len(products),
                    'error': _('%(n)s product(s) use "%(name)s". Send "move_products_to": <category_id> to move them, '
                               'or "force": true to remove the category from them.', n=len(products), name=cat.name),
                    'products': [{'product_tmpl_id': p.id, 'name': p.name} for p in products[:20]]}
        name, cid, children = cat.display_name, cat.id, cat.child_ids
        try:
            if products:
                cmds = [(3, cat.id)] + ([(4, move_to.id)] if move_to else [])
                products.write({'pos_categ_ids': cmds})
            if children:
                children.write({'parent_id': cat.parent_id.id or False})
            cat.unlink()
        except AccessError:
            raise AccessError(_('User %(user)s cannot delete categories. %(hint)s', user=self.env.user.name, hint=RIGHTS))
        return {
            'success': True, 'deleted': True, 'category_id': cid, 'name': name,
            'products_updated': len(products),
            'products_moved_to': ({'category_id': move_to.id, 'name': move_to.display_name} if move_to else None),
            'children_moved': [{'category_id': c.id, 'name': c.name} for c in children],
            'message': _('Category %s deleted.', name),
        }
