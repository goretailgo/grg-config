# -*- coding: utf-8 -*-
"""Mobile-shop bills for parse-bill-v8 (bill_type=mobile).

Garment bills keep the original flow (one Gemini call per page + the n8n JS validator).
Mobile bills (phones, tablets, laptops, accessories with IMEI / serial numbers) are read as ONE
document: a whole PDF goes to Gemini in a single call (chunks of N pages for very long files), so a
row that starts on one page and ends on the next stays one row. The PDF's text layer, when it has
one, is sent too so IMEI digits are copied exactly, and every IMEI is then checked here:
15 digits, check digit (Luhn), present in the PDF text, not repeated on the bill, not already in Odoo.
"""
import base64
import hashlib
import io
import json
import logging
import os
import random
import re
import string
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from odoo import api, models
from odoo.exceptions import AccessError

from .grg_bill_parser import (DEFAULT_BASE_URL, DEFAULT_MODEL, PARSER_DIR, PdfFileReader, PdfFileWriter,
                              _iso_now)

_logger = logging.getLogger(__name__)

MOBILE_TYPES = {'mobile', 'mobile_shop', 'mobile-shop', 'mobileshop', 'mobile shop', 'phone', 'phones',
                'electronics'}
GARMENT_TYPES = {'', 'garment', 'garments', 'textile', 'clothing', 'default'}
DEVICE_TYPES = {'phone', 'tablet', 'laptop', 'smart_watch', 'earbuds'}


def _luhn_ok(digits):
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = re.sub(r'[^0-9.\-]', '', str(v).replace('/-', ''))
    try:
        return float(t) if t not in ('', '-', '.') else None
    except ValueError:
        return None


def _txt(v):
    if v is None:
        return None
    t = re.sub(r'\s+', ' ', str(v)).strip()
    return t or None


def _r2(v):
    return None if v is None else round(v + 0.0, 2)


class GrgBillParserMobile(models.AbstractModel):
    _inherit = 'grg.bill.parser'

    # ------------------------------------------------------------ entry
    @api.model
    def grg_bill_type(self, raw):
        """'mobile' or 'garment' from the request's bill_type; raises ValueError for anything else."""
        t = re.sub(r'\s+', ' ', str(raw or '')).strip().lower()
        if t in GARMENT_TYPES:
            return 'garment'
        if t in MOBILE_TYPES:
            return 'mobile'
        raise ValueError(t)

    @api.model
    def grg_parse_bill(self, files, shop_id=None, bill_type=None):
        try:
            kind = self.grg_bill_type(bill_type)
        except ValueError:
            return {'_status': 400, 'success': False, 'error': 'UNKNOWN_BILL_TYPE',
                    'message': 'bill_type "%s" is not known. Use "mobile" for mobile-shop bills, or leave it out '
                               '(or "garment") for garment bills.' % bill_type}
        if kind == 'mobile':
            return self.grg_parse_mobile_bill(files, shop_id=shop_id)
        res = super().grg_parse_bill(files, shop_id=shop_id)
        if isinstance(res, dict):
            res.setdefault('bill_type', 'garment')
        return res

    # ------------------------------------------------------------ input
    @api.model
    def _grg_pdf_text(self, reader, first, last):
        out = []
        for i in range(first, last):
            try:
                out.append('--- page %d ---\n%s' % (i + 1, reader.pages[i].extract_text() or ''))
            except Exception:  # noqa: BLE001 - a page without text is fine
                out.append('--- page %d ---' % (i + 1))
        return '\n'.join(out)

    @api.model
    def _grg_mobile_chunks(self, files):
        """Group the upload into Gemini calls. Returns (chunks, info) or (error_dict, None).
        A PDF of up to N pages (setting mobile_pages_per_call, default 10) is ONE call; longer PDFs are
        sent N pages at a time. Photos are sent together, N per call, in upload order."""
        per_call = max(1, int(self._grg_param('mobile_pages_per_call', '10')))
        limit = int(self._grg_param('pdf_max_pages', '20'))
        chunks, images, seen, dropped, pages_total = [], [], set(), 0, 0

        def flush_images():
            for i in range(0, len(images), per_call):
                part = images[i:i + per_call]
                chunks.append({'parts': [{'mime_type': m, 'data': d} for m, d, _ in part],
                               'label': 'photo %d to %d' % (part[0][2], part[-1][2]) if len(part) > 1
                               else 'photo %d' % part[0][2],
                               'text': ''})
            images.clear()

        for field, fname, declared, data in files:
            fp = hashlib.sha1(data).hexdigest()
            if fp in seen:
                dropped += 1
                continue
            seen.add(fp)
            mime = self._grg_sniff_mime(data, declared, fname)
            if not mime:
                return {'valid': False, 'error': 'UNSUPPORTED_FILE_TYPE',
                        'message': 'Unsupported file type in field "%s". Allowed: PDF, JPEG, PNG, WEBP.' % field}, None
            if mime != 'application/pdf':
                pages_total += 1
                images.append((mime, data, pages_total))
                continue
            flush_images()
            reader = None
            if PdfFileReader is not None:
                try:
                    reader = PdfFileReader(io.BytesIO(data), strict=False)
                    if reader.is_encrypted:
                        reader.decrypt('')
                    count = len(reader.pages)
                except Exception as e:  # noqa: BLE001
                    _logger.warning('grg mobile bill: cannot read PDF %s (%s), sending it whole', fname, e)
                    reader = None
            if reader is None:
                pages_total += 1
                chunks.append({'parts': [{'mime_type': mime, 'data': data}], 'label': 'the whole PDF', 'text': ''})
                continue
            count = min(count, limit)
            pages_total += count
            if count <= per_call and len(reader.pages) <= limit:
                chunks.append({'parts': [{'mime_type': mime, 'data': data}],
                               'label': 'all %d page%s' % (count, '' if count == 1 else 's'),
                               'text': self._grg_pdf_text(reader, 0, count)})
                continue
            for a in range(0, count, per_call):
                b = min(count, a + per_call)
                writer = PdfFileWriter()
                for i in range(a, b):
                    writer.add_page(reader.pages[i])
                buf = io.BytesIO()
                writer.write(buf)
                chunks.append({'parts': [{'mime_type': mime, 'data': buf.getvalue()}],
                               'label': 'pages %d to %d of %d' % (a + 1, b, count),
                               'text': self._grg_pdf_text(reader, a, b)})
        flush_images()
        if not chunks:
            return {'valid': False, 'error': 'NO_FILE',
                    'message': 'No file was received. Send the bill as a PDF or photos in multipart/form-data '
                               '(e.g. bill_file, bill_file_2, ...).'}, None
        return chunks, {'pages': pages_total, 'duplicate_files_dropped': dropped}

    # ------------------------------------------------------------ Gemini
    @api.model
    def _grg_mobile_gemini(self, chunks):
        key = self._grg_param('gemini_api_key')
        if not key:
            return [{'error': 'Gemini API key is not configured (Settings > GoRetailGo > Gemini API Key).'}]
        model = self._grg_param('gemini_model', DEFAULT_MODEL).replace('models/', '')
        base = self._grg_param('gemini_base_url', DEFAULT_BASE_URL).rstrip('/')
        timeout = int(self._grg_param('gemini_timeout', '120'))
        with open(os.path.join(PARSER_DIR, 'prompt_mobile.txt'), encoding='utf-8') as f:
            template = f.read()
        url = '%s/models/%s:generateContent' % (base, model)
        max_out = self._grg_param('gemini_max_output_tokens')

        def one(ch):
            text = (ch['text'] or '').strip()
            rule = ('The PDF text layer is given below between <<<TEXT and TEXT>>>. Copy IMEI, serial, barcode, '
                    'invoice numbers and amounts from it EXACTLY; use the PDF pages for layout.\n<<<TEXT\n%s\nTEXT>>>'
                    % text[:60000]) if len(re.sub(r'\W', '', text)) > 40 else \
                'There is no text layer: read the digits from the image carefully.'
            prompt = template.replace('{{PAGE_LABEL}}', ch['label']).replace('{{TEXT_LAYER_RULE}}', rule)
            parts = [{'text': prompt}] + [{'inline_data': {'mime_type': p['mime_type'],
                                                           'data': base64.b64encode(p['data']).decode()}}
                                          for p in ch['parts']]
            gen = {'temperature': 0, 'responseMimeType': 'application/json'}
            if max_out:
                gen['maxOutputTokens'] = int(max_out)
            body = {'contents': [{'role': 'user', 'parts': parts}], 'generationConfig': gen}
            try:
                r = requests.post(url, params={'key': key}, json=body, timeout=timeout)
                data = r.json() if r.content else {}
                if r.status_code >= 400 or 'error' in data:
                    err = (data.get('error') or {}).get('message') if isinstance(data.get('error'), dict) else data.get('error')
                    return {'error': err or 'Gemini HTTP %s' % r.status_code}
                cand = (data.get('candidates') or [{}])[0]
                out = ''.join(p.get('text', '') for p in (cand.get('content') or {}).get('parts') or [])
                if not out:
                    return {'error': 'Gemini returned no text (finishReason: %s)' % cand.get('finishReason')}
                if cand.get('finishReason') == 'MAX_TOKENS':
                    return {'error': 'Gemini stopped before the end of the bill (MAX_TOKENS). Set a lower '
                                     'mobile_pages_per_call or a higher gemini_max_output_tokens.'}
                return {'json': self._grg_json_from_text(out)}
            except requests.RequestException as e:
                return {'error': 'Gemini request failed: %s' % e}
            except ValueError as e:
                return {'error': 'Gemini returned unreadable JSON (%s)' % e}

        workers = max(1, min(len(chunks), int(self._grg_param('gemini_parallel', '4'))))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, chunks))

    @api.model
    def _grg_json_from_text(self, text):
        t = text.strip()
        t = re.sub(r'^```(?:json)?\s*|\s*```$', '', t)
        try:
            return json.loads(t)
        except ValueError:
            a, b = t.find('{'), t.rfind('}')
            if a < 0 or b <= a:
                raise
            return json.loads(t[a:b + 1])

    # ------------------------------------------------------------ pipeline
    @api.model
    def grg_parse_mobile_bill(self, files, shop_id=None):
        chunks, info = self._grg_mobile_chunks(files)
        if info is None:
            return dict(chunks, _status=400)
        request_id = 'req_%d_%s' % (int(time.time() * 1000),
                                    ''.join(random.choices(string.ascii_lowercase + string.digits, k=8)))
        received_at = _iso_now()
        responses = self._grg_mobile_gemini(chunks)
        failed = next((r for r in responses if r.get('error')), None)
        if failed:
            return {'_status': 502, 'success': False, 'error': 'GEMINI_API_ERROR', 'message': failed['error'],
                    'request_id': request_id, 'shop_id': shop_id or None, 'bill_type': 'mobile'}
        texts = '\n'.join(c['text'] for c in chunks)
        result = self._grg_mobile_build([r['json'] for r in responses], texts, info)
        result.update({'request_id': request_id, 'shop_id': shop_id or None, 'received_at': received_at,
                       'processed_at': _iso_now()})
        return result

    # ------------------------------------------------------------ checks + output
    @api.model
    def _grg_mobile_imei(self, raw, text_digits, notes, where):
        """-> (value, problems list). Keeps what was read; only reports problems."""
        if raw in (None, ''):
            return None, []
        v = re.sub(r'[\s/\-.]', '', str(raw)).upper()
        problems = []
        if not v.isdigit():
            problems.append('not only digits')
        elif len(v) != 15:
            problems.append('%d digits instead of 15' % len(v))
        elif not _luhn_ok(v):
            problems.append('check digit is wrong (likely a misread digit)')
        if text_digits and v.isdigit() and v not in text_digits:
            problems.append('not found in the PDF text')
        if problems:
            notes.append('%s IMEI %s: %s.' % (where, v, '; '.join(problems)))
        return v, problems

    @api.model
    def _grg_mobile_known(self, codes):
        """IMEIs / serials already in Odoo as a lot/serial number or as a product barcode."""
        found = {}
        if not codes:
            return found
        try:
            if 'stock.lot' in self.env:
                for lot in self.env['stock.lot'].search_read([('name', 'in', list(codes))], ['name', 'product_id']):
                    found[lot['name']] = {'as': 'serial_number', 'lot_id': lot['id'],
                                          'product': lot['product_id'] and lot['product_id'][1]}
            for prod in self.env['product.product'].with_context(active_test=False).search_read(
                    [('barcode', 'in', list(codes))], ['barcode', 'display_name']):
                found.setdefault(prod['barcode'], {'as': 'product_barcode', 'product_id': prod['id'],
                                                   'product': prod['display_name']})
        except AccessError:
            pass
        return found

    @api.model
    def _grg_mobile_build(self, pages, texts, info):
        notes = []
        text_digits = re.sub(r'\D', '', texts) if len(re.sub(r'\D', '', texts)) > 15 else ''

        # ---- header: first non-empty value across chunks; totals: last non-empty value
        head_keys = ['document_type', 'seller_name', 'seller_gstin', 'seller_pan', 'seller_cin', 'seller_phone',
                     'seller_email', 'seller_website', 'seller_address', 'invoice_number', 'order_number',
                     'lot_number', 'bill_date', 'payment_mode', 'buyer_name', 'buyer_gstin', 'buyer_pan',
                     'buyer_mobile', 'buyer_address', 'ship_to_name', 'ship_to_address', 'place_of_supply',
                     'buyer_state_code', 'amounts_include_gst', 'page_count']
        head = {k: next((p.get(k) for p in pages if p.get(k) not in (None, '')), None) for k in head_keys}
        head['itc_not_available'] = any(p.get('itc_not_available') for p in pages)
        tot_keys = ['total_quantity', 'items_total', 'discount', 'short_excess', 'round_off', 'taxable_total',
                    'grand_total', 'amount_in_words', 'prepaid_amount', 'cod_amount', 'cgst_percent', 'cgst_amount',
                    'sgst_percent', 'sgst_amount', 'igst_percent', 'igst_amount', 'total_tax']
        totals = {}
        for k in tot_keys:
            vals = [(p.get('totals') or {}).get(k) for p in pages]
            vals = [v for v in vals if v not in (None, '')]
            totals[k] = (vals[-1] if k == 'amount_in_words' else _num(vals[-1])) if vals else None
        charges = [c for p in pages for c in (p.get('other_charges') or []) if isinstance(c, dict)]
        for p in pages:
            if p.get('needs_review') and p.get('review_reason'):
                notes.append('Gemini: %s' % p['review_reason'])
        gstin = re.sub(r'\s', '', head['seller_gstin'] or '').upper() or None
        if gstin and not re.match(r'^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$', gstin):
            notes.append('Seller GSTIN %s does not look valid.' % gstin)
        head['seller_gstin'] = gstin
        margin = head['document_type'] == 'margin_scheme_invoice'
        inclusive = bool(head['amounts_include_gst']) or margin

        # ---- items
        items, seen_codes = [], {}
        for p in pages:
            for raw in p.get('items') or []:
                if not isinstance(raw, dict):
                    continue
                n = len(items) + 1
                where = 'Row %s' % (raw.get('sr_no') or n)
                qty = _num(raw.get('quantity'))
                amount = _num(raw.get('amount'))
                rate = _num(raw.get('rate'))
                units, unit_notes = [], []
                for u in raw.get('units') or []:
                    if not isinstance(u, dict):
                        continue
                    i1, p1 = self._grg_mobile_imei(u.get('imei_1'), text_digits, unit_notes, where)
                    i2, p2 = self._grg_mobile_imei(u.get('imei_2'), text_digits, unit_notes, where)
                    sn = _txt(u.get('serial_number'))
                    sn = re.sub(r'\s', '', sn).upper() if sn else None
                    if not (i1 or i2 or sn):
                        continue
                    units.append({'imei_1': i1, 'imei_2': i2, 'serial_number': sn,
                                  'imei_valid': not (p1 or p2), 'problems': p1 + p2})
                notes.extend(unit_notes)
                item_type = (raw.get('item_type') or 'other').lower()
                if qty is None and units:
                    qty = float(len(units))
                if units and qty is not None and len(units) != qty:
                    notes.append('%s: quantity %s but %d device(s) with IMEI/serial were read.' % (where, _r2(qty), len(units)))
                if item_type in DEVICE_TYPES and not units:
                    notes.append('%s: no IMEI or serial number was read for this %s.' % (where, item_type.replace('_', ' ')))
                if rate is not None and qty and amount is not None and abs(rate * qty - amount) > 1:
                    notes.append('%s: rate %s x quantity %s is not the amount %s.' % (where, rate, _r2(qty), amount))
                if raw.get('unclear') or raw.get('cut_off'):
                    notes.append('%s was hard to read or cut off; check it against the bill.' % where)
                for u in units:
                    for code in (u['imei_1'], u['imei_2'], u['serial_number']):
                        if code:
                            if code in seen_codes:
                                notes.append('%s: %s is also on %s.' % (where, code, seen_codes[code]))
                            seen_codes.setdefault(code, where)
                cond = (raw.get('condition') or '').lower() or None
                items.append({
                    'row': n, 'sr_no': raw.get('sr_no'), 'item_type': item_type,
                    'description': _txt(raw.get('description')), 'brand': _txt(raw.get('brand')),
                    'model': _txt(raw.get('model')), 'ram': _txt(raw.get('ram')), 'storage': _txt(raw.get('storage')),
                    'colour': _txt(raw.get('colour')), 'grade': _txt(raw.get('grade')),
                    'condition': cond if cond in ('new', 'used', 'refurbished') else None,
                    'units': units, 'supplier_barcode': _txt(raw.get('supplier_barcode')),
                    'hsn_code': re.sub(r'\D', '', str(raw.get('hsn_code') or '')) or None,
                    'quantity': qty, 'rate': rate, 'mrp': _num(raw.get('mrp')),
                    'discount_amount': _num(raw.get('discount_amount')), 'amount': amount,
                    'gst_percent': _num(raw.get('gst_percent')),
                    'unclear': bool(raw.get('unclear')), 'cut_off': bool(raw.get('cut_off')),
                    'raw_text': raw.get('raw_text'),
                })

        known = self._grg_mobile_known(set(seen_codes))
        for it in items:
            for u in it['units']:
                hits = {c: known[c] for c in (u['imei_1'], u['imei_2'], u['serial_number']) if c and c in known}
                u['already_in_odoo'] = hits or None
                for c, h in hits.items():
                    notes.append('Row %s: %s is already in Odoo (%s, %s).' % (it['sr_no'] or it['row'], c,
                                                                             h['as'].replace('_', ' '), h['product']))

        # ---- reconciliation
        sum_qty = sum(i['quantity'] or 0 for i in items)
        sum_amt = round(sum(i['amount'] or 0 for i in items), 2)
        sum_charges = round(sum(_num(c.get('amount')) or 0 for c in charges), 2)
        tax = totals['total_tax'] or round(sum(totals[k] or 0 for k in ('cgst_amount', 'sgst_amount', 'igst_amount')), 2)
        adj = -(totals['discount'] or 0) + (totals['short_excess'] or 0) + (totals['round_off'] or 0) + sum_charges
        computed = round(sum_amt + adj + (0 if inclusive else tax), 2)
        recon = {
            'quantity': {'read': _r2(sum_qty), 'printed': totals['total_quantity'],
                         'ok': totals['total_quantity'] is None or abs(sum_qty - totals['total_quantity']) < 0.01},
            'items_total': {'read': sum_amt, 'printed': totals['items_total'],
                            'ok': totals['items_total'] is None or abs(sum_amt - totals['items_total']) <= 1},
            'grand_total': {'computed': computed, 'printed': totals['grand_total'],
                            'ok': totals['grand_total'] is None or abs(computed - totals['grand_total']) <= 1},
        }
        if totals['prepaid_amount'] is not None and totals['cod_amount'] is not None and totals['grand_total']:
            paid = round(totals['prepaid_amount'] + totals['cod_amount'], 2)
            recon['payment'] = {'prepaid_plus_cod': paid, 'ok': abs(paid - totals['grand_total']) <= 1}
        for k, label in (('quantity', 'Total quantity'), ('items_total', 'Items total'), ('grand_total', 'Grand total'),
                         ('payment', 'Prepaid + COD')):
            if k in recon and not recon[k]['ok']:
                notes.append('%s does not match the rows read: %s.' % (label, json.dumps(recon[k])))
        if not items:
            notes.append('No item rows were read from the bill.')

        products = self._grg_mobile_products(items, inclusive, margin, totals)
        needs_review = bool(notes) or any(i['unclear'] or i['cut_off'] for i in items)
        bill_gst = next((totals[k] for k in ('igst_percent',) if totals[k]), None) or (
            (totals['cgst_percent'] or 0) + (totals['sgst_percent'] or 0) or None)
        return {
            'success': True,
            'bill_type': 'mobile',
            'schema_version': 'mobile_v1',
            'parser_version': 'mobile_v1',
            'pages_processed': info['pages'],
            'gemini_calls': len(pages),
            'needs_review': needs_review,
            'review_notes': notes,
            'document': {'type': head['document_type'] or 'unknown', 'page_count': head['page_count'],
                         'tax_scheme': 'margin' if margin else 'normal', 'amounts_include_gst': inclusive,
                         'itc_not_available': head['itc_not_available'], 'bill_gst_percent': bill_gst},
            'bill': {
                'seller': {k[7:]: head[k] for k in head_keys if k.startswith('seller_')},
                'invoice_number': head['invoice_number'], 'order_number': head['order_number'],
                'lot_number': head['lot_number'], 'bill_date': head['bill_date'], 'payment_mode': head['payment_mode'],
                'buyer': {k[6:]: head[k] for k in head_keys if k.startswith('buyer_')},
                'ship_to': {'name': head['ship_to_name'], 'address': head['ship_to_address']},
                'place_of_supply': head['place_of_supply'],
            },
            'totals': totals,
            'other_charges': charges,
            'reconciliation': recon,
            'duplicates_removed': {'identical_files': info['duplicate_files_dropped']},
            'items': items,
            'form': {'title': 'Bill Information', 'fields': [
                {'id': 'party_bill_number', 'label': 'Party Bill Number', 'type': 'text', 'required': True,
                 'value': head['invoice_number'] or ''},
                {'id': 'bill_date', 'label': 'Bill Date', 'type': 'date', 'required': True, 'value': head['bill_date'] or ''},
                {'id': 'party_name', 'label': 'Party Name', 'type': 'text', 'required': True, 'value': head['seller_name'] or ''},
                {'id': 'mobile_or_gst', 'label': 'Mobile Number or GST Number', 'type': 'text', 'required': True,
                 'value': gstin or re.sub(r'\D', '', head['seller_phone'] or '')[-10:] or '',
                 'helperText': 'Enter mobile number OR GST number - either one is accepted.'},
            ]},
            'products': products,
        }

    @api.model
    def _grg_mobile_products(self, items, inclusive, margin, totals):
        """Same form shape as garment bills, so the app and parser-variants-v2 take it as it is.
        One product per brand + model + RAM/storage + condition; one variant entry per device
        (quantity 1) carrying its IMEIs, so each device keeps its own cost and IMEI."""
        groups, order = {}, []
        for it in items:
            mem = '/'.join(x for x in (it['ram'], it['storage']) if x)
            if it['brand'] or it['model']:
                name = ' '.join(x for x in (it['brand'], it['model']) if x)
                if mem:
                    name += ' (%s)' % mem
            else:
                name = it['description'] or it['raw_text'] or 'Item %s' % it['row']
                name = re.sub(r'^(second\s*hand|used|pre-?owned|refurbished)\s+', '', name, flags=re.I)
            if it['condition'] in ('used', 'refurbished'):
                name += ' - %s' % it['condition'].capitalize()
            key = name.lower()
            if key not in groups:
                groups[key] = {'name': name, 'items': []}
                order.append(key)
            groups[key]['items'].append(it)

        bill_gst = totals.get('igst_percent') or ((totals.get('cgst_percent') or 0) + (totals.get('sgst_percent') or 0)) or None
        out = []
        for idx, key in enumerate(order):
            g = groups[key]
            variants, imeis, rows = [], [], []
            qty_total, cost_first = 0.0, None
            for it in g['items']:
                rows.append(it['sr_no'] or it['row'])
                q = it['quantity'] or 1.0
                unit_cost = None
                if inclusive or it['rate'] is None:
                    unit_cost = round((it['amount'] or 0) / q, 2) if it['amount'] is not None else it['rate']
                else:
                    unit_cost = it['rate']
                if cost_first is None:
                    cost_first = unit_cost
                attrs = [{'name': n, 'value': v} for n, v in (('Colour', it['colour']), ('Grade', it['grade'])) if v]
                devs = it['units'] or []
                for u in devs:
                    imeis += [c for c in (u['imei_1'], u['imei_2']) if c]
                    variants.append({'quantity': 1, 'cost_price': unit_cost, 'selling_price': None, 'attributes': attrs,
                                     'imei_1': u['imei_1'], 'imei_2': u['imei_2'], 'serial_number': u['serial_number'],
                                     'supplier_barcode': it['supplier_barcode']})
                rest = q - len(devs)
                if rest > 0 and (attrs or devs):
                    variants.append({'quantity': rest, 'cost_price': unit_cost, 'selling_price': None, 'attributes': attrs,
                                     'imei_1': None, 'imei_2': None, 'serial_number': None,
                                     'supplier_barcode': it['supplier_barcode']})
                qty_total += q
            first = g['items'][0]
            gst = 0 if inclusive else (first['gst_percent'] if first['gst_percent'] is not None else bill_gst)
            # a single device / accessory without colour or grade is saved as a plain product
            if len(variants) == 1 and not variants[0]['attributes']:
                single = variants[0]
                variants = []
            else:
                single = None
            notes = []
            if inclusive:
                notes.append('Amounts on this bill include GST%s, so GST %% is 0 and the cost is the full amount: '
                             'the PO total then matches the bill.' % (' (margin scheme, no input credit)' if margin else ''))
            out.append({
                'title': 'Product %d - %s' % (idx + 1, g['name']),
                'fields': [
                    {'id': 'product_name', 'label': 'Product Name', 'type': 'text', 'required': True, 'value': g['name']},
                    {'id': 'quantity', 'label': 'Quantity', 'type': 'number', 'required': True, 'value': _r2(qty_total)},
                    {'id': 'cost_price', 'label': 'Cost Price', 'type': 'number', 'required': True, 'value': cost_first},
                    {'id': 'gst_percent', 'label': 'GST %', 'type': 'number', 'required': False, 'value': gst},
                    {'id': 'hsn_code', 'label': 'HSN Code', 'type': 'text', 'required': False, 'value': first['hsn_code'] or ''},
                    {'id': 'po_id', 'label': 'PO ID', 'type': 'number', 'required': False, 'value': None},
                    {'id': 'product_id', 'label': 'Product ID', 'type': 'number', 'required': False, 'value': None},
                    {'id': 'category_name', 'label': 'Category Name', 'type': 'text', 'required': False, 'value': ''},
                    {'id': 'selling_price', 'label': 'Selling Price', 'type': 'number', 'required': False,
                     'value': first['mrp']},
                    {'id': 'price_list_default', 'label': 'Price List Default', 'type': 'boolean', 'required': False, 'value': False},
                    {'id': 'percentage_profit_percentage', 'label': 'Profit Percentage', 'type': 'number', 'required': False, 'value': None},
                    {'id': 'percentage_profit_discount', 'label': 'Discount', 'type': 'number', 'required': False, 'value': None},
                    {'id': 'imei_1', 'label': 'IMEI 1', 'type': 'text', 'required': False, 'value': single and single['imei_1'] or ''},
                    {'id': 'imei_2', 'label': 'IMEI 2', 'type': 'text', 'required': False, 'value': single and single['imei_2'] or ''},
                    {'id': 'serial_number', 'label': 'Serial Number', 'type': 'text', 'required': False,
                     'value': single and single['serial_number'] or ''},
                    {'id': 'supplier_barcode', 'label': 'Supplier Barcode', 'type': 'text', 'required': False,
                     'value': single and single['supplier_barcode'] or ''},
                    {'id': 'variants', 'label': 'Variants', 'type': 'array', 'required': False, 'value': variants,
                     'helperText': 'One entry per device (quantity 1) with its IMEI numbers. Colour and Grade are the attributes.',
                     'itemSchema': {'title': 'Device', 'fields': [
                         {'id': 'quantity', 'label': 'Quantity', 'type': 'number', 'required': True, 'value': 1},
                         {'id': 'cost_price', 'label': 'Cost Price', 'type': 'number', 'required': False, 'value': None},
                         {'id': 'selling_price', 'label': 'Selling Price', 'type': 'number', 'required': False, 'value': None},
                         {'id': 'imei_1', 'label': 'IMEI 1', 'type': 'text', 'required': False, 'value': None},
                         {'id': 'imei_2', 'label': 'IMEI 2', 'type': 'text', 'required': False, 'value': None},
                         {'id': 'serial_number', 'label': 'Serial Number', 'type': 'text', 'required': False, 'value': None},
                         {'id': 'supplier_barcode', 'label': 'Supplier Barcode', 'type': 'text', 'required': False, 'value': None},
                         {'id': 'attributes', 'label': 'Attributes', 'type': 'array', 'required': False, 'value': [],
                          'helperText': 'e.g. Colour + Grade.',
                          'itemSchema': {'title': 'Attribute', 'fields': [
                              {'id': 'name', 'label': 'Attribute Name', 'type': 'text', 'required': True, 'value': None},
                              {'id': 'value', 'label': 'Attribute Value', 'type': 'text', 'required': True, 'value': None}]}},
                     ]}},
                ],
                'meta': {
                    'brand': first['brand'], 'model': first['model'], 'ram': first['ram'], 'storage': first['storage'],
                    'condition': first['condition'], 'item_type': first['item_type'],
                    'description': first['description'], 'bill_rows': rows, 'imeis': imeis,
                    'total_quantity': _r2(qty_total),
                    'total_amount': _r2(sum(i['amount'] or 0 for i in g['items'])),
                    'needs_review': any(i['unclear'] or i['cut_off'] or any(not u['imei_valid'] or u.get('already_in_odoo')
                                                                           for u in i['units']) for i in g['items']),
                    'notes': notes,
                },
            })
        return out
