#!/usr/bin/env python3
"""Rebuild bmstar-auto.com part pages from a Firebase backup.

Usage:
    python3 tools/build_site.py /path/to/bm-auto-backup-YYYY-MM-DD.json

Run from the repo root. Reads the backup (MASTER_DATA / LOCAL_ITEMS /
PURCHASE_LIST / STOCK), then rewrites:
    p/<slug>/index.html      one page per OE that has purchase history
    data/stock-status.json   {OE: "in"|"out"} from STOCK.STORE_1
    data/oe-slugs.json       {OE: slug}
    sm-87zsq08van.xml   home + shipping + cairo + delta + part pages
                             (opaque filename; /sitemap.xml is deliberately gone)

Never touched: index.html, shipping/, cairo/, delta/, assets/, photos/,
logo.png, CNAME, robots.txt. Add OEs to data/exclude.json to keep them off
the site for good (they are skipped even if they come back in the data).
"""
import base64
import hashlib
import html
import json
import os
import re
import shutil
import sys
from urllib.parse import quote

SITE = 'https://bmstar-auto.com'
WA = 'https://wa.me/201020074876?text='
FB = 'https://www.facebook.com/people/BM-Star-Auto/61579628433085/'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITEMAP_NAME = 'sm-87zsq08van.xml'
TODAY = None  # set from --date or today

WA_ICON = '<img class="ico" src="/assets/wa.svg" alt="" width="18" height="18" />'
FB_ICON = '<img class="ico" src="/assets/fb.svg" alt="" width="18" height="18" />'
BADGE_IN = ('<p class="stock-badge is-in" id="stock-badge" data-oe="%s" data-stock="in">متوفر</p>')
BADGE_OUT = ('<p class="stock-badge is-out" id="stock-badge" data-oe="%s" data-stock="out">غير متوفر حاليًا</p>')


def esc(s):
    return html.escape(s or '', quote=True)


def slug_for(oe):
    digest = hashlib.sha256(('bmstar:' + oe).encode()).digest()
    return base64.b32encode(digest).decode().lower().replace('=', '')[:10]


def trim(s, n):
    s = (s or '').strip()
    return s if len(s) <= n else s[:n - 1].rsplit(' ', 1)[0] + '…'


ALT_FILLER = {'also', 'and', 'or', 'too', 'al', 'alt', 'ref', 'no', 'extra'}


def alt_oe_tokens(s):
    """Numbers a description field was used to hold (e.g. "11157513903,11157503522 also")."""
    s = (s or '').strip()
    if not s or re.search(r'[\u0600-\u06FF]', s):
        return []
    toks, others = [], []
    for p in [p for p in re.split(r'[,;،/\s]+', s) if p]:
        if p.lower() in ALT_FILLER:
            continue
        if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]*', p) and re.search(r'\d', p) and len(p) >= 5:
            toks.append(p)
        else:
            others.append(p)
    if others or not toks:
        return []
    if len(toks) == 1 and not re.fullmatch(r'\d{6,}', toks[0]):
        return []
    return toks


def alt_oe_line(nums):
    if not nums:
        return ''
    return '<p class="alt-oe">أرقام بديلة: <span dir="ltr">%s</span></p>\n' % '، '.join(esc(n) for n in nums)


def fam_of(model):
    m = (model or '').upper()
    if 'MINI' in m:
        return 'MINI'
    if 'BMW' in m:
        return 'BMW'
    return 'BMW و MINI'


# ---------- backup parsing ----------

def pick_oe(record, fallback=None):
    """Find the OE number inside a LOCAL_ITEMS / PURCHASE_LIST row."""
    if isinstance(record, str):
        return record.strip()
    if isinstance(record, dict):
        for key in ('OE', 'oe', 'Oe', 'OE_NUMBER', 'PART_NO', 'ITEM_OE', 'ITEM_CODE'):
            v = record.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return fallback


def local_id_to_oe(backup):
    """LOCAL_ITEMS rows are keyed by an internal id; map id -> OE."""
    li = backup.get('LOCAL_ITEMS') or {}
    out = {}
    if isinstance(li, dict):
        for lid, row in li.items():
            oe = pick_oe(row) if isinstance(row, dict) else None
            if oe:
                out[str(lid).strip()] = oe
    return out


def purchased_oes(backup, id_map):
    """OE numbers that appear in at least one purchase invoice."""
    pl = None
    for key in ('PURCHASE_LIST', 'PURCHASES', 'purchase_list'):
        if isinstance(backup.get(key), (dict, list)) and backup[key]:
            pl = backup[key]
            break
    if pl is None:
        return set()
    oes, ids = set(), set()
    invoices = pl.values() if isinstance(pl, dict) else pl
    for inv in invoices:
        if not isinstance(inv, dict):
            if isinstance(inv, str):
                ids.add(inv.strip())
            continue
        items = inv.get('LIST_ITEMS') or inv.get('ITEMS') or inv.get('items')
        if isinstance(items, dict):
            ids.update(str(k).strip() for k in items.keys())
        elif isinstance(items, list):
            for row in items:
                if isinstance(row, dict):
                    lid = row.get('LOCAL_ID') or row.get('ID') or row.get('id')
                    if lid is not None:
                        ids.add(str(lid).strip())
                    oe = pick_oe(row)
                    if oe:
                        oes.add(oe)
        oe = pick_oe(inv)
        if oe:
            oes.add(oe)
    for i in ids:
        if i in id_map:
            oes.add(id_map[i])
    if not oes and not id_map:
        oes = set(ids)
    return {o for o in oes if o}


def stock_by_oe(backup, id_map):
    """STORE_1 quantities aggregated per OE (sum over local rows of the same OE)."""
    stock = backup.get('STOCK') or {}
    store1 = None
    if isinstance(stock, dict):
        for k, v in stock.items():
            if str(k).upper() == 'STORE_1' and isinstance(v, dict):
                store1 = v
                break
    if store1 is None:
        return {}
    by_oe = {}
    for key, qty in store1.items():
        key = str(key).strip()
        oe = id_map.get(key, key)
        try:
            q = float(qty)
        except (TypeError, ValueError):
            continue
        by_oe[oe] = by_oe.get(oe, 0.0) + q
    return by_oe


def load_backup(path):
    backup = json.load(open(path, encoding='utf-8'))
    master = backup.get('MASTER_DATA')
    if not isinstance(master, dict):
        for key in ('MASTER', 'master_data', 'MASTERDATA'):
            if isinstance(backup.get(key), dict):
                master = backup[key]
                break
    if not isinstance(master, dict):
        sys.exit('ERROR: MASTER_DATA not found in %s' % path)
    id_map = local_id_to_oe(backup)
    purchased = purchased_oes(backup, id_map)
    if not purchased:
        print('WARN: no PURCHASE_LIST found — every master item will get a page')
    stock = stock_by_oe(backup, id_map)
    print('backup: master=%d local_items=%d purchased_oes=%d stock_oes=%d'
          % (len(master), len(id_map), len(purchased), len(stock)))
    return master, purchased, stock


# ---------- page rendering ----------

def render_page(it, slug, rel, names, slugs, in_stock=True, cat_links=None, footer=''):
    oe, ar, en, model, photo, extra = it['oe'], it['ar'], it['en'], it['model'], it['photo'], it['extra']
    alt_nums = [t for t in alt_oe_tokens(en) if t != oe and t not in extra]
    if alt_nums:
        en = ''
    url = '%s/p/%s/' % (SITE, slug)
    name = ar or ('قطعة غيار %s' % oe)
    title = trim('%s — %s | BM Auto' % (name, oe), 70)
    desc = trim('%s — رقم القطعة %s. قطع غيار BMW و MINICOOPER، شحن لكل محافظات مصر. اطلب على واتساب.' % (name, oe), 158)
    placeholder = photo == '/assets/placeholder.webp'
    img_url = '' if placeholder else (photo if photo.startswith('http') else (SITE + photo if photo else ''))

    ld = {'@context': 'https://schema.org', '@type': 'Product', 'name': name, 'sku': oe,
          'mpn': oe, 'url': url, 'description': desc, 'inLanguage': 'ar'}
    if img_url:
        ld['image'] = [img_url]
    props = []
    if model:
        props.append({'@type': 'PropertyValue', 'name': 'الموديلات', 'value': model})
    if extra:
        props.append({'@type': 'PropertyValue', 'name': 'أرقام OE بديلة', 'value': ', '.join(extra)})
    if props:
        ld['additionalProperty'] = props

    facts = ['<div><dt>رقم القطعة</dt><dd class="oe" dir="ltr">%s</dd></div>' % esc(oe)]
    if model:
        facts.append('<div><dt>الموديلات</dt><dd>%s</dd></div>' % esc(model))
    if extra:
        facts.append('<div><dt>أرقام بديلة</dt><dd>%d</dd></div>' % len(extra))

    alt_html = ''
    if extra:
        alt_html = ('<h2>أرقام OE البديلة</h2><table><thead><tr><th>رقم OE</th></tr></thead><tbody>'
                    + ''.join('<tr><td class="oe">%s</td></tr>' % esc(e) for e in extra) + '</tbody></table>')

    chips = ''
    if model:
        parts = [p for p in re.split(r'[/,،\s]+', model) if p]
        chips = '<h2>الموديلات المتوافقة</h2><ul class="chips">' + ''.join(
            '<li>%s</li>' % esc(p) for p in parts[:30]) + '</ul>'

    body_html = ''
    if ar:
        body_html += '<p class="body">%s</p>' % esc(ar)
    if en:
        body_html += '<p class="body en">%s</p>' % esc(en)
    desc_section = ('<h2>الوصف</h2>' + body_html) if body_html else ''

    mdl = ('، ومتوافقة مع موديلات %s' % esc(model)) if model else ''
    intro = ('%s برقم OE %s لسيارات BMW و MINICOOPER%s. تحت تلاقي كل الأرقام البديلة والموديلات المتوافقة.'
             % (esc(name), esc(oe), mdl))


    rel_html = ''
    if rel:
        rel_html = '<h2>قطع قريبة</h2><ul class="rel">' + ''.join(
            '<li><a href="/p/%s/">%s<span>%s</span></a></li>' % (slugs[o], esc(names.get(o, '')), esc(o))
            for o in rel) + '</ul>'

    wa_txt = ('استفسار قطع غيار من موقع BM Auto\n\nالقطعة المطلوبة:\n%s — %s\n\nمحتاج أعرف التوفر والسعر والشحن.'
              % (oe, name))

    return '''<!doctype html>
<html lang="ar" dir="rtl">
<head>
<!-- Google tag (gtag.js) -->
<script async src="https://www.googletagmanager.com/gtag/js?id=G-8CGF47W5YD"></script>
<script>
window.dataLayer = window.dataLayer || [];
function gtag(){{dataLayer.push(arguments);}}
gtag('js', new Date());
gtag('config', 'G-8CGF47W5YD');
</script>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>{title}</title>
<meta name="description" content="{desc}" />
<meta name="robots" content="index, follow, max-image-preview:large" />
<link rel="canonical" href="{url}" />
<meta name="theme-color" content="#f5f3ef" />
<meta property="og:type" content="article" />
<meta property="og:site_name" content="BM Auto" />
<meta property="og:title" content="{title}" />
<meta property="og:description" content="{desc}" />
<meta property="og:url" content="{url}" />
{og_image}<meta property="og:locale" content="ar_EG" />
<link rel="icon" href="/logo.png" />
<link rel="stylesheet" href="/assets/part.css?v=10" />
<script type="application/ld+json">{ld}</script>
</head>
<body>
<div class="wrap">
<header class="sitehead"><a class="brand" href="/"><img src="/logo.png" alt="BM Auto" width="57" height="44" /><span>BM Auto — قطع غيار BMW و MINICOOPER</span></a></header>
<p class="topstrip">توصيل لكل محافظات مصر <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 600" width="24" height="16" class="flag-eg" aria-hidden="true" focusable="false"><style>.B{{fill:#c09300}}.C{{stroke:none}}.D{{stroke:#c09300}}.E{{stroke-linejoin:round}}.F{{stroke-width:5.448}}</style><defs><clipPath id="A"><path fill="#ffffff" stroke-width=".242" d="m-109.449 181.528-.224.007c-1.642 0-5.455-.842-6.925-2.105-1.54 1.167-5.416 2.105-7.032 2.105a1.2 1.2 0 0 1-.225-.023l.038 1.096c.085 1.297.313 2.598.658 3.85 1.087 3.941 3.312 7.29 6.501 9.831 3.192-2.543 5.42-5.895 6.509-9.839a19.4 19.4 0 0 0 .66-3.85 21 21 0 0 0 .039-1.073z" class="D"/></clipPath><path id="B" d="M-123.976 179.26h4.883v17.198h-4.883z"/></defs><path d="M0 0h900v600H0z"/><path fill="#ffffff" d="M0 0h900v400H0z"/><path fill="#C8102E" d="M0 0h900v200H0z"/><g fill="#ffffff" class="D" transform="translate(344.14 97.434)scale(.2331)"><path stroke-width="5.45" d="m457.602 879.344 293.822 272.762-20.918-495.38c-3.073-75.078-68.316-57.853-115.709-30.77-48.01 30.77-102.783 30.77-160.648 10.454-57.852 20.315-112.629 20.315-160.64-10.455-47.388-27.08-112.624-44.308-115.704 30.77l-20.931 495.381z" class="E"/><path id="C" d="m211.606 639.483-20.309 481.866-34.471 30.752 20.931-495.38c9.842-6.77 27.084-17.233 33.849-17.233zm41.271 34.493-17.233 403.078-34.458 35.265 20.923-465.435c6.774 6.766 27.088 23.381 30.769 27.071zm37.539 30.76-13.535 336.182-27.693 27.071 17.238-383.562c6.753 6.77 20.292 16.62 23.99 20.309m40.627 17.246-13.54 286.524-27.084 21.965 13.54-318.949c6.774 3.076 20.314 10.459 27.084 10.459zm37.539 0-9.854 238.775-27.693 27.084 10.468-262.778c6.757 0 23.995 0 27.079-3.08z" class="B C"/><use href="#C" transform="matrix(-1 0 0 1 908.254 0)"/><path stroke-width="4.607" d="m467.684 933.657 41.24 187.715-13.547 13.536-14.154-10.463-23.39-167.392 9.849 167.392-13.544 17.228-13.54-17.228 9.85-167.392-23.383 167.392-14.168 10.463-13.533-13.536 41.233-187.716z" class="B"/><g id="D" fill="none" class="D E"><path fill="#ffffff" stroke-width="5.101" d="m361.804 851.201-81.856 290.463 112.637 17.236 47.998-218.47z"/><g class="F"><path d="m334.733 950.303 9.848 23.994 53.219-50.83"/><path d="m371.585 890.156 11.136 104.447 33.851-44.309m-13.54 17.212 18.49 63.816m7.25-23.446-37.4 56.806m11.665 56.698-11.97-56.62-10.45-57.587-25.056 33.93-10.989-39.121-35.07 35.971 17.836 65.429 24.615-40.477 13.538 41.238 25.27-39.307m-86.831 70.071 22.736-31.934 14.813 49.152 20.31-34.46 13.547 41.244"/></g></g><use href="#D" transform="matrix(-1 0 0 1 908.254 0)"/><g class="E"><path stroke-width="10.202" d="M454.127 1271.505c85.558 0 167.418-6.769 215.42-20.31 20.316-3.684 20.316-14.147 20.316-27.694 20.315-6.768 9.845-30.762 24-30.762-14.155 3.7-17.228-24-34.462-20.299 0-24.01-24.006-27.083-44.317-20.325-40.626 13.546-112.637 16.625-180.958 16.625-68.316-3.079-139.716-3.079-180.953-16.625-20.31-6.758-44.304-3.685-44.304 20.325-17.239-3.7-20.315 24-34.467 20.3 14.152 0 3.687 23.993 24 30.761 0 13.547 0 24.01 20.926 27.694 47.385 13.541 129.253 20.31 214.798 20.31z"/><g class="F"><path d="M337.822 1141.642c27.69 3.695 58.466 6.769 82.478 3.695 13.528 0 23.378 23.383-3.701 27.083-23.995 3.068-61.542 0-81.856-3.7-17.233-3.078-54.776-9.844-78.783-16.625-24.003-10.452-6.762-30.751 6.766-27.68 20.931 6.765 48.015 13.54 75.099 17.228zm232.653 0c-27.7 3.695-58.466 6.769-81.86 3.695-14.16 0-24.008 23.383 3.077 27.083 24.005 3.068 61.55 0 81.847-3.7 17.242-3.078 54.78-9.844 78.784-16.625 24.01-10.452 6.78-30.751-6.767-27.68-20.926 6.765-48.006 13.54-75.081 17.228z"/><path d="M252.877 1128.129c-20.923-3.695-30.77 20.299-23.993 33.835 3.073-6.768 17.23-6.768 20.312-13.536 3.681-10.455-3.082-10.455 3.681-20.3zm81.856 62.936c0-13.526 13.533-11.863 13.533-25.404 0-6.766-3.685-17.234-10.454-17.234s-13.546 6.768-13.546 13.536c-3.08 13.544 10.467 15.578 10.467 29.102zm97.429-38.955c20.294 0 18.283 27.089 8.432 40.627 0-9.846-17.23-13.538-17.23-20.299 0-10.476 15.556-10.476 8.798-20.328zm223.215-23.981c20.926-3.695 30.778 20.299 24.004 33.835-3.08-6.768-17.233-6.768-20.31-13.536-3.694-10.455 3.08-10.455-3.694-20.3zm-81.855 62.936c0-13.526-13.528-11.863-13.528-25.404 0-6.766 3.687-17.234 10.459-17.234 6.766 0 13.54 6.768 13.54 13.536 3.08 13.544-10.471 15.578-10.471 29.102zm-97.43-38.955c-20.302 0-18.288 27.089-8.44 40.627 0-9.846 17.228-13.538 17.228-20.299.003-10.476-15.556-10.476-8.787-20.328z"/></g><path stroke-width="3.822" d="M259.656 1134.907c6.778 0 17.236 3.079 20.315 6.766l-20.335-6.779zm33.806 10.468c3.697 0 17.239 3.073 24.007 6.758l-24.025-6.779zm123.127 13.514c-6.769 0-20.31 0-23.994 3.068l23.982-3.089zm-37.539 0c-3.684-3.7-17.231-3.7-23.997 0h23.982zm269.592-23.982c-6.769 0-16.623 3.079-20.316 6.766zm-33.85 10.468c-3.69 0-17.234 3.073-24.004 6.758l24.024-6.779zm-123.126 13.514c6.776 0 20.314 0 24.004 3.068l-24.024-3.089zm37.538 0c3.69-3.7 17.24-3.7 24.005 0h-24.025z"/></g><path d="M253.95 1189.006c-2.291-.438-3.494-2.251-2.918-4.396.703-2.613 2.796-4.108 4.773-3.408 1.258.444 3.56 2.765 3.57 3.598.012.956-1.205 3.229-1.728 3.234-.226.002-.576.2-.778.437-.429.507-1.773.753-2.919.534zm235.656 16.817c-.852-.316-2.21-2.225-2.208-3.105.008-1.661 2.463-4.367 3.984-4.382.752-.005 2.81 1.064 3.579 1.864 1.394 1.45 1.09 3.83-.662 5.182-.862.666-3.433.907-4.692.44zm1.545 10.639c-1.803-.61-2.462-1.492-2.609-3.49-.152-2.083.05-2.407 2.25-3.607l1.569-.855 1.486.663c2.06.918 2.975 1.908 3.048 3.292.078 1.492-1.029 3.018-2.747 3.788-1.508.676-1.598.682-2.997.21zm-218.282-46.719c-1.485-.047-3.523 1.318-4.692 2.01-2.785.654-6.026 2.365-8.714.537-2.648-.818-6.17-.173-6.57 3.084.68 2.796 4.598 4.394 6.972 2.547 1.762-2.306 6.57-3.659 7.105.268-1.96 2.97-1.737 6.902-3.351 10.055-.263 1.964-1.08 3.829-2.145 5.497-1.983.199-4.092-.035-5.765 1.206-2.686.147-5.426 1.482-6.972 3.754-1.73 2.48-3.383 5-3.888 8.044.46 3.11 4.022 4.002 6.704 4.156 2.86.788 5.724 1.82 8.58 2.682 4.656 1.042 9.018 2.725 13.675 3.753 6.797 2.05 13.934 2.992 20.78 4.827.718.238 1.39.445 2.145.536 2.842.59 4.324-2.5 4.558-4.826 1.41-4.975 2.486-10.035 3.888-15.016.965-1.997 2.13-6.509-1.742-5.496-2.21 1.324-4.084 3.318-6.838 3.485-3.75.219-1.61 4.055-.134 5.631.326 2.52-.471 5.53-2.145 7.508-2.23 1.414-5.026-.24-7.374-.804-2.465.042-7.393-1.216-5.094-4.559.816-2.475.888-5.183 1.877-7.641 1.259-2.637 1.439-5.514 2.01-8.312-1.55-3.335-4.198 1.097-6.3 1.474-1.45 1.007-6.888 1.434-4.023 4.022 2.468 1.875.576 5.134.134 7.508-.158 3.304-3.594 4.093-6.301 3.352-2.693-.13-6.441-2.135-4.156-5.095.52-2.467 1.381-4.891 1.877-7.374l2.95-8.848c.465-2.66 1.42-5.182 2.68-7.508.075-2.94 2.05-5.47 2.011-8.446-.2-1.454-.851-1.983-1.742-2.011m-15.417 31.103c.35-.06.6-.008.938.134 1.071.456 1.103 1.327 0 2.28-.482.415-1.03.816-1.207.804-2.006-.173-2.598-.471-2.68-1.207-.075-.649.13-.835 1.474-1.475.667-.318 1.124-.475 1.475-.536m-4.446 21.537c-2.128-2-1.785-3.46 1.361-5.806 1.347-1.003 2.163-.89 3.703.515 2.37 2.162 2.465 3.53.373 5.383-1.034.916-1.486 1.104-2.69 1.116-1.259.013-1.616-.144-2.747-1.208m13.085 3.947a3.69 3.69 0 0 1-2.67-4.666c.55-1.865.87-2.048 3.604-2.076 3.067-.03 3.662.483 3.691 3.183.017 1.52-.1 1.872-.857 2.576-.888.826-2.596 1.271-3.768.982zm382.293.343c-.974-.81-1.17-1.177-1.181-2.209-.013-1.761 1.002-3.053 3.2-4.049 2.926-1.325 4.118-1.143 5.22.797 1.465 2.58 1.395 3.633-.36 5.371-.969.96-1.15 1.016-3.368 1.038-2.177.013-2.426-.045-3.511-.948m-364.918 4.933c-1.561-.416-2.37-1.588-2.39-3.46-.018-1.433.086-1.661 1.087-2.445.65-.508 1.674-.943 2.482-1.053 1.145-.157 1.564-.057 2.485.59 2.362 1.66 2.864 3.303 1.496 4.897-1.457 1.697-2.837 2.091-5.16 1.471m94.04 4.205c-.347-.432-1.112-.687-1.191-1.232.137-2.38.251-4.79 1.01-7.07.412-2.244.05-4.588.833-6.773.802-3.977.801-8.077 1.725-12.028.043-2.035.236-4.071.826-6.03.676-3.096.058-6.333.97-9.392-.098-1.15 1.225-4.218 2.387-2.4 1.687 2.473 3.91 4.483 6.096 6.5 1.878 1.084.154 2.68-1.144 3.217-1.781.702-2.214 2.664-2.088 4.385-.25 1.779-.963 3.462-1.036 5.277-.377 2.67-.303 5.383-.65 8.05-.781 2.613-.482 5.405-.743 8.098.034 1.71-.778 3.263-.666 4.979-.208 1.74-.286 3.836-1.747 5.03-1.41.712-3.45.589-4.583-.611zm127.416-42.044c-2.069 1.565-3.919 3.412-5.765 5.23-2.542 1.925 2.088 3.045 2.681 4.692.675 2.515.635 5.193.805 7.776.769 2.365 1.108 4.884.938 7.374-.222 2.67-3.704 2.107-5.228 3.62-2.11.888-2.952 2.962-4.559 4.423-1.056 2.071-1.339 4.618-1.474 6.972.151 1.921-1.298 4.072 0 5.765.167.239.365.566.536.804.434.623 1.47.126 2.145.268 2.16-.12 4.412.203 6.435-.67 5.191-.898 10.43-.97 15.686-1.207 3.214.103 6.307-1.016 9.519-.938 2.517.557 3.65-2.172 3.62-4.156-1.426-2.804-.194-6.129-1.341-8.983-1.008-2.885-.611-6.126-1.073-9.116-.063-2.353-3.049-3.225-4.558-1.475-1.465 1.48-3.83 1.776-4.96 3.62-1.273 2.584 2.691 2.587 3.351 4.558.755 1.992.508 4.207.67 6.301.49 2.542-2.27 2.687-4.021 2.95-2.303.863-5.535 1.44-6.838-1.34-.819-2.058-.707-4.26-.938-6.436-.057-3.826-.977-7.587-1.207-11.395-.22-4.706-1.033-9.381-1.34-14.077-.044-1.954-.304-5.14-3.084-4.558zm-2.681 35.394 1.34.134.134 1.609.134 1.608-1.743.537a14 14 0 0 1-1.742.402 11 11 0 0 1-.805-.537c-.942-.68-.701-1.651.536-2.949.698-.73 1.025-.872 2.145-.804zm-128.554-39.812c-1.63.579-3.7 2.973-5.362 2.95-3.776.266-3.249 3.943-.537 5.228.358 1.115.022 2.522.134 3.754.527 3.387-1.61 6.113-1.206 9.519-.19 3.733-1.317 7.369-1.475 11.127-1.06 3.876-1.072 7.86-1.743 11.798-.447 3.532-3.001 2.286-5.229 1.341-.017-1.531-.116-3.027-.134-4.558.929-3.506-1.892-4.529-4.692-4.96-2.944.278-4.388-2.245-3.754-4.827 1.265-1.506 4.445-1.087 6.435-1.34 4.21.872 4.04-4.77 1.877-6.704-1.479-2.727-5.14-3.9-6.167-6.703.41-3.717-2.058-7.432-5.094-9.25-4.67-.328-8.196 3.702-9.921 7.641-1.942.561-3.878 1.144-5.765 1.877-3.042.761-7.378 6.036-3.218 8.044 2.335.643 9.44 2.264 6.301 5.496-1.768 3.034-5.152 3.086-8.178 2.28-3.104.002-6.56-1.51-6.435-5.095-.633-3.217-.529-6.684-2.01-9.653-.638-3.6-4.723-2.758-4.961.536-3.146 2.292-2.727 5.997-.536 8.715 1.367 3.127.013 6.768-1.34 9.652-.82 3.754-4.96 3.882-7.911 5.095-1.448.562-6.986-.334-4.96 2.815 3.23 1.14 7.09 2.166 10.457 1.34 3.53-.437 6.596-2.851 8.312-5.898 2.371-2.403 6.444-1.145 9.519-1.207 3.315-.008 6.704 2.328 9.92.805.933-2.421 5.243-6.417 6.57-2.28-.226 3.702 3.043 5.688 6.435 5.23 3.706-.212 2.336 2.62 2.28 4.826.244 4.009 2.83 6.112 6.166 7.776 1.137.306 2.338.203 3.486 0 3.209-1.009 6.665-2.44 7.642-6.033 1.302-2.92 1.333-6.224 2.279-9.25.76-4.848 1.741-9.696 1.877-14.613 1.184-4.455.844-9.164 1.742-13.675.568-3.354.99-6.707 1.341-10.055-.393-1.79-1.166-2.09-2.145-1.743zm-29.092 17.83c.65.08 1.01.876 1.073 2.28.068 1.561.885 2.834 1.877 3.083.782.196.715 1.025-.134 1.609-.494.34-1.377.545-2.95.536-2.48-.013-4.017-.655-5.362-2.011l-.805-.804 1.207-.805a28 28 0 0 0 2.413-2.145c1.222-1.247 2.032-1.822 2.681-1.743m283.282-33.79a36 36 0 0 0-7.105 1.073c-4.463-.278-6.703 4.406-2.413 6.703 2.58 6.583 6.608-1.359 10.725-.804 6.167 1.2 6.688 7.86 7.642 12.87.347 4.963 1.777 9.789 3.217 14.48 4.128 4.588-3.092 7.465-6.167 3.887-2.622-2.85-8.239-6.347-11.395-2.413-3.877 1.642-4.036 6.823-7.24 8.312-5.187 1.58-5.84-4.8-8.58-7.507-2.52-3.537-7.338-3.846-11.262-5.095-1.84-3.727-.881-10.063-4.692-12.602-3.2 1.305-9.066 7.302-4.156 10.055 4.795 4.121-2.093 6.01-4.29 8.848-3.139 3.495-3.64 8.306-4.157 12.737-5.402 2.984-6.454-3.38-7.105-7.374-.42-4.768-4.444-3.369-7.24-1.609-4.086 1.656-6.126 5.536-8.982 8.58-.343 2.779.16 5.82.134 8.715.928 3.48 5.158 1.846 7.776 1.608 4.199-1.756 5.918 2.692 2.547 5.23-2.282 2.9-9.523 1.385-8.848 6.032 2.333.273 4.764.185 7.105 0 4.678-1.278 9.701-4.579 10.189-9.787.616-4.54 7.154-3.713 10.725-4.692 4.465-1.287 9.845-1.618 10.86 4.022 3.043 3.196 9.646 6.795 13.004 2.413 3.408-2.082 5.046-5.739 4.826-9.653-.695-3.366 5.443-3.488 6.971-1.609 2.237 3.681 9.228 2.595 12.603.537 3.587-2.648 4.365-7.315 9.519-7.374 7.646-2.29 15.59-3.61 23.059-6.435 6.05-1.319-.9-5.139-2.413-7.374-4.607-2.278-8.615 7.044-13.81 2.413-4.013-3.072-3.74-8.909-5.228-13.407-1.017-5.823-.76-12.538-4.96-17.16-2.885-3.067-6.804-3.806-10.86-3.62zm-29.226 40.623c.54-.013 1.148.254 2.145.804 1.88 1.038 3.22 2.758 3.217 4.156-.001.912-.233.974-1.608 1.609-.846.39-1.808.809-2.146.804-.776-.008-2.678-1.53-2.68-2.145-.004-.255-.25-1.229-.537-2.01-.505-1.376-.427-1.358.268-2.28.444-.59.801-.924 1.34-.938zm28.02 1.474c1.597-.104 2.546.394 3.217 1.61.78 1.41.25 2.492-1.743 3.35-.873.378-1.746.684-1.877.671s-.851-.44-1.609-.938c-1.158-.763-1.327-1.132-1.34-2.011-.013-1.353 1.498-2.56 3.351-2.682zm-38.344.402c.468-.072.894.172 1.475.67.772.664 1.016 1.197 1.207 2.548.134.939.113 2.153 0 2.681-.209.97-.229.926-2.413.939-2.747.026-3.002-.274-2.95-2.816.034-1.616.05-2.051.939-2.949.688-.696 1.275-1 1.742-1.073m-23.595 6.168c.856.2 1.664.847 1.877 1.876.281 1.363.034 1.983-1.073 2.548-.953.485-3.149.647-3.754.268-.196-.123-.6-.442-.804-.805-.292-.52-.238-.77.134-1.072.26-.211.538-.514.536-.67s.289-.7.67-1.207c.627-.832 1.558-1.14 2.413-.938zm39.683 5.094c.764-.004 1.41.261 1.877.67.795.697.768 1.718-.134 2.414-.58.447-3.74.406-4.826 0-.484-.181-.668-.424-.67-.939-.009-.604.16-.977 1.206-1.475.877-.418 1.784-.665 2.548-.67zm-73.666 20.673c-.411-.268-1.02-.502-.407-.95.741-1.298 2.222-1.747 3.537-2.23 2.35-1.018 4.379-2.747 5.893-4.798.214-1.429 1.818-2.204 1.811-3.697.013-2.038.134-4.126-.363-6.118-.55-1.826-1.937-3.226-3.546-4.178-1.1-.865-2.891-1.103-3.298-2.635-.225-1.47 1.088-2.59 1.547-3.9.958-1.81 1.764-3.706 2.793-5.47 1.111-1.235 2.826-.068 3.401 1.125.812 1.191 1.531 2.47 1.934 3.85 1.297 1.424 2.447 3.093 2.913 4.985.637 1.332 1.644 2.584 1.585 4.144 0 1.787 1.008 3.378.945 5.175.057 2.405.056 4.912-.823 7.182-.6 1.26-1.804 2.015-2.602 3.143-1.368 1.268-2.876 2.484-4.632 3.158-1.24.395-1.96 1.826-3.515 1.479-2.207.039-4.447.339-6.637-.017.138.232-.671-.393-.536-.246zm-29.387 1.931c-1.042-1.071-1.267-1.525-1.279-2.576-.012-1.062.192-1.483 1.211-2.513 1.88-1.899 2.8-1.945 6.045-.302 3.102 1.57 4.151 1.712 4.429.6.268-1.073 2.054-2.055 3.75-2.062 1.073-.009 1.68.205 2.54.874 1.078.84 1.13.97 1.158 2.914.017 1.987-.009 2.062-1.246 3.158-1.19 1.047-1.381 1.111-2.855.964-1.876-.189-3.001-1.047-3.307-2.525-.221-1.072-.598-1.328-.88-.6-.09.235-.552.524-1.025.643-.873.22-2.355 1.152-3.407 2.145-.398.375-1.095.552-2.225.563-1.526.013-1.738-.078-2.91-1.283zm-85.03-38.182c-2.852.03-5.923 2.429-6.302 5.228.652 3.228 3.333 6.39 1.609 9.787 1.19 4.346-3.267 5.995-6.302 3.486-1.832-4.167-2.76-8.734-5.496-12.468-3.45-.977-4.953 4.534-7.374 6.435 1.2 3.24 4.701 6.145 5.094 10.189.838 3.925-1.55 8.282-4.96 10.323-2.942 2.809-6.973 1.805-10.591 2.413-4.394 2.568 3.225 3.507 5.229 3.62 4.494.457 9.16-.136 12.467-3.486 3.3-1.575 3.045-7.281 6.972-7.91 6.814-.304 13.568 1.045 20.378 1.207 3.644.872 9.282-.434 11.798 2.279.008 4.751 4.036 7.681 7.91 9.519 2.14.595 4.394-2.057 6.569-2.548 4.141-1.32 2.882-6.443 5.363-8.446 7.08-.383 14.227-.302 21.316-.402 1.35.034 1.748-1.887 2.682-2.681-.156-2.74-.255-5.46-.67-8.178-1.366-3.46.22-7.914-2.28-10.86-3.56-.97-6.59 2.29-10.189 2.548-3.973 1.77-7.32 5.439-7.507 9.92-2.353 3.847-6.125-.684-4.827-3.887-.148-1.396.302-3.022-.134-4.29-2.175-2.61-5.983-1.757-8.982-2.145-4.37.174-8.635-.77-13.005-.67-3.83-.29-7.816.333-11.53-.67-4.425-.127-3.816-4.455-4.558-7.509-.785-.582-1.73-.814-2.68-.804m8.58 15.82c1.471.03 2.859.222 4.29.401 1.848.305 3.817-.635 5.63 0 4.19.713 8.381.545 12.603.939 1.114-.017 1.912.792 2.68 1.475v8.848c-.127 1.105.328 2.566-.67 3.352-.32.22-.679.46-1.072.536-1.161-.3-2.39-1.064-2.95-2.145-.177-1.534.077-3.02.134-4.558-.03-.398.174-1.017 0-1.341-.912-.647-1.947-1.068-3.083-1.073-3.644-.125-7.216-.393-10.86-.536-3.032-.191-6.148.26-9.116-.536-1.151-.419-2.65-.275-3.351-1.475-1.005-1.168.444-2.56 1.474-3.083 1.366-.621 2.819-.833 4.29-.805zm48.396 1.072c.681-.009.898.214 1.207 1.475l.536 2.145c.156.506-.093.67-.804.938-2.12.8-4.229.72-4.96-.268-.333-.448.055-1.864.67-2.413 1.242-1.11 2.616-1.875 3.351-1.877" class="B C"/><g transform="translate(-1476.428 -417.989)scale(4.29012)"><path stroke-width="1.218" d="M462.31 253.09c.667.04-.902-3.568-.902-3.568 1.765 1.804 8.43 2.235 8.43 2.235-4-1.766-7.998-15.096-7.528-25.721.432-10.664-1.528-14.86-3.097-16.428-2-2-8.43-3.764-12.664-4-2.392-.117-2 1.804-2 1.804-4.43-1.137-8.86-1.568-10.86-.235-1.883 1.255-2.275 7.528-.902 6.43 3.332-2.666 6.234-.235 8.233 2.666 1.764 2.549 1.647 9.763-.902 18.192-2.666 8.861-9.959 17.722-9.959 17.722 3.96 0 9.528-3.528 9.528-3.528l-1.333 5.528c4.195-2 7.528-5.097 7.528-5.097l3.999 4.195c1.333-1.764 4-4.195 4-4.195s3.332 3.529 8.429 4z"/><path fill="none" stroke-width="1.27" d="M446.12 227.57s-2.235 16.428-6.43 21.094m9.96-21.524s-.863 16.623-3.764 21.956m6.894-21.286s0 18.192 1.098 21.289m2.862-20.389s.902 15.291 4.666 20.819"/><path stroke-width=".354" d="M442.08 219.61c-.196-1.45-.549-2.588-1.059-3.333-2-2.901-4.9-5.332-8.233-2.666 0 0 1.137-3.529 3.568-3.646 1.882-.118 6.155 1.411 9.92 7.841 0 0-2.784-.627-3.45-.039-1.256 1.098-.746 1.843-.746 1.843zm-9.64-10.35c.274-.902.706-1.725 1.255-2.078 2-1.333 6.43-.902 10.86.235 0 0-.392-1.921 2-1.803 4.234.235 10.664 2 12.663 3.999.47.51 1.02 1.255 1.49 2.391h-.078c-.98-1.372-3.764-1.293-4.431-1.215-1.059.118-1.725.078-3.137.431-.666.157-1.686.353-2.235.784-.43.353-.784 1.647-1.45 1.647-1.059 0-.98-.274-1.255-.588-.353-.431-.549-1.059-.902-1.02-1.097.197-2.862-.666-5.096-2.43s-3.098-2.196-5.999-2c-2.862.235-3.764 1.843-3.764 1.843z" class="B"/><circle cx="448.824" cy="210.672" r="1.176" class="C"/></g><path stroke-width="4.934" d="M454.042 985.868C594.081 878.16 582.073 720.381 582.073 720.381c-3.695.739-7.205 1.108-10.9 1.108-29.375 0-99.437-16.805-115.782-38.151-17.509 19.32-89.106 38.151-118.296 38.151-3.695 0-7.39-.369-10.9-1.108 0 0-12.193 157.774 127.846 265.487z"/><path fill="none" stroke-width="3.93" d="m570.905 731.934-3.637.113c-26.622 0-88.458-13.659-112.294-34.138-24.966 18.917-87.823 34.138-114.015 34.138-1.228 0-2.442-.15-3.645-.371-.061 5.967.249 12.151.62 17.777 1.386 21.025 5.074 42.125 10.672 62.43 17.624 63.902 53.695 118.206 105.417 159.4 51.765-41.228 87.879-95.584 105.542-159.533 5.608-20.301 9.307-41.399 10.706-62.422.327-5.886.655-13.093.634-17.394z"/><g fill-rule="evenodd" class="C" clip-path="url(#A)" transform="translate(2325.464 -2179.285)scale(16.04207)"><use href="#B" class="B"/><path d="M-119.093 179.26h4.883v17.198h-4.883z"/><path d="M-114.21 179.26h4.883v17.198h-4.883z" class="B"/></g></g></svg></p>
<main class="card">
<h1><span class="oe" dir="ltr">{oe}</span> — {name}</h1>
{badge}
{en_line}{alt_line}
{photo_html}<p class="body intro">{intro}</p>
<dl class="facts">{facts}</dl>
{desc_section}
{alt_html}
{chips}
{rel_html}
<div class="actions">
<a class="btn btn-wa" href="{wa}">{wa_icon} اطلب على واتساب</a>
<a class="btn btn-fb" href="{fb}" target="_blank" rel="noopener noreferrer">{fb_icon} صفحتنا على فيسبوك</a>
</div>
</main>
{footer}
</div>
<script src="/assets/stock-badge.js?v=2" defer></script>
</body>
</html>
'''.format(
        title=esc(title), desc=esc(desc), url=url,
        og_image=('<meta property="og:image" content="%s" />\n' % esc(img_url)) if img_url else '',
        ld=json.dumps(ld, ensure_ascii=False, separators=(',', ':')),
        oe=esc(oe), name=esc(name),
        en_line=('<p class="en">%s</p>\n' % esc(en)) if en else '',
        alt_line=alt_oe_line(alt_nums),
        badge=(BADGE_IN if in_stock else BADGE_OUT) % esc(oe),
        photo_html=('<figure class="photo"><img src="%s" alt="%s — %s" width="900" height="%d" decoding="async" /></figure>\n'
                    % (esc(photo), esc(name), esc(oe), 900 if placeholder else 675)) if photo else '',
        intro=intro, facts=''.join(facts), desc_section=desc_section,
        alt_html=alt_html, chips=chips,
        wa=esc(WA + quote(wa_txt)), wa_icon=WA_ICON, fb=FB, fb_icon=FB_ICON,
        rel_html=rel_html, footer=footer)


PART_ORDER = [('تيل', 0), ('طنبورة', 0), ('ديسك', 0), ('فرامل', 0),
              ('فلتر', 1), ('مرشح', 1),
              ('ردياتير', 2), ('مبرد', 2), ('ثرموستات', 2), ('ترموستات', 2), ('خرطوم', 2),
              ('قربة', 2), ('سربنتينة', 2), ('تبريد', 2), ('طلمبة مياه', 2), ('مروحة', 2),
              ('مساعد', 3), ('مقص', 3), ('بارة', 3), ('صدادة', 3), ('سوستة', 3), ('بلية', 3),
              ('وش سلندر', 4), ('جوان', 4), ('كرتيرة', 4), ('بستم', 4), ('كرنك', 4), ('كامة', 4),
              ('صباب', 4), ('سير', 4), ('بلف', 4), ('بخاخ', 4), ('كويل', 4), ('بوجيه', 4),
              ('سيكلون', 4), ('تاكيهات', 4)]


def part_rank(ar_name):
    a = (ar_name or '').lower()
    for kw, r in PART_ORDER:
        if kw in a:
            return r
    return 5


def render_cat(cat, oes, slugs, names, stock, footer, doc_html=''):
    url = '%s/cat/%s/' % (SITE, cat['slug'])
    title, desc, h1 = cat['title'], cat['meta'], cat['h1']
    ld = {'@context': 'https://schema.org', '@type': 'CollectionPage', 'name': h1,
          'description': desc, 'url': url, 'inLanguage': 'ar'}
    shown = oes[:36]
    if shown:
        ld['mainEntity'] = {'@type': 'ItemList', 'numberOfItems': len(oes),
                            'itemListElement': [{'@type': 'ListItem', 'position': i + 1,
                                                 'url': '%s/p/%s/' % (SITE, slugs[o])}
                                                for i, o in enumerate(shown)]}
    body = '<p class="body">%s</p>' % esc(cat['intro'])
    body += doc_html
    for head, paras in cat['sections']:
        body += ''.join('<p class="body">%s</p>' % esc(x) for x in paras)
    items_html = ''.join(
        '<li><a href="/p/%s/">%s<span>%s</span></a></li>' % (slugs[o], esc(names.get(o, '')), esc(o))
        for o in shown)
    faq = cat.get('faq') or []
    faq_html = ''
    faq_ld = ''
    if faq:
        faq_html = '<h2>أسئلة بتتكرر</h2><div class="faq">' + ''.join(
            '<h3>%s</h3><p>%s</p>' % (esc(f['q']), esc(f['a'])) for f in faq) + '</div>'
        faq_ld = '<script type="application/ld+json">%s</script>' % json.dumps({
            '@context': 'https://schema.org', '@type': 'FAQPage',
            'mainEntity': [{'@type': 'Question', 'name': f['q'],
                            'acceptedAnswer': {'@type': 'Answer', 'text': f['a']}} for f in faq],
        }, ensure_ascii=False, separators=(',', ':'))
    more = ''
    if len(oes) > len(shown):
        more = ('<p class="body note">دي %d قطعة من أصل %d في القسم. لو مش لاقي حاجتك، ابعت رقم الـOE '
                'على واتساب وأنا أقولك المتوفر.</p>' % (len(shown), len(oes)))
    return '''<!doctype html>
<html lang="ar" dir="rtl">
<head>
<!-- Google tag (gtag.js) -->
<script async src="https://www.googletagmanager.com/gtag/js?id=G-8CGF47W5YD"></script>
<script>
window.dataLayer = window.dataLayer || [];
function gtag(){{dataLayer.push(arguments);}}
gtag('js', new Date());
gtag('config', 'G-8CGF47W5YD');
</script>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>{title}</title>
<meta name="description" content="{desc}" />
<meta name="robots" content="index, follow, max-image-preview:large" />
<link rel="canonical" href="{url}" />
<meta name="theme-color" content="#f5f3ef" />
<meta property="og:type" content="article" />
<meta property="og:site_name" content="BM Auto" />
<meta property="og:title" content="{title}" />
<meta property="og:description" content="{desc}" />
<meta property="og:url" content="{url}" />
<meta property="og:locale" content="ar_EG" />
<link rel="icon" href="/logo.png" />
<link rel="stylesheet" href="/assets/part.css?v=9" />
<script type="application/ld+json">{ld}</script>
{faq_ld}
</head>
<body>
<div class="wrap">
<header class="sitehead"><a class="brand" href="/"><img src="/logo.png" alt="BM Auto" width="57" height="44" /><span>BM Auto — قطع غيار BMW و MINICOOPER</span></a></header>
<p class="topstrip">توصيل لكل محافظات مصر 🇪🇬</p>
<main class="card">
<h1>{h1}</h1>
{body}
<h2>قطع متوفرة في القسم</h2>
<ul class="catlist">{items}</ul>
{more}
{faq}
<div class="actions">
<a class="btn btn-wa" href="{wa}">{wa_icon} اطلب على واتساب</a>
<a class="btn btn-fb" href="{fb}" target="_blank" rel="noopener noreferrer">{fb_icon} صفحتنا على فيسبوك</a>
</div>
</main>
{footer}
</div>
</body>
</html>
'''.format(title=esc(title), desc=esc(desc), url=url, h1=esc(h1), body=body,
              ld=json.dumps(ld, ensure_ascii=False, separators=(',', ':')),
              items=items_html, more=more, faq=faq_html, faq_ld=faq_ld,
              wa=esc(WA + quote('استفسار قطع غيار من موقع BM Auto\n\nمحتاج أعرف التوفر والسعر والشحن.')),
              wa_icon=WA_ICON, fb=FB, fb_icon=FB_ICON, footer=footer)


def render_doc(doc, slugs, names, cat_labels, members, footer):
    kind = doc.get('kind', 'problem')
    base = '/problems/%s/' % doc['slug'] if kind == 'problem' else '/guide/%s/' % doc['slug']
    url = SITE + base
    title, desc, h1 = doc['title'], doc['meta'], doc['h1']
    ld = {'@context': 'https://schema.org', '@type': 'Article', 'headline': h1,
          'description': desc, 'url': url, 'inLanguage': 'ar',
          'publisher': {'@type': 'Organization', 'name': 'BM Auto'}}
    body = '<p class="body">%s</p>' % esc(doc['intro'])
    for sec in doc['sections']:
        body += '<h2>%s</h2>' % esc(sec['h'])
        for para in sec.get('p', []):
            body += '<p class="body">%s</p>' % esc(para)
        if sec.get('ul'):
            body += '<ul class="doclist">%s</ul>' % ''.join('<li>%s</li>' % esc(x) for x in sec['ul'])
    m = doc.get('map')
    map_html = ''
    if m:
        rows = ''.join('<tr><td>%s</td><td>%s</td><td>%s</td></tr>' % tuple(esc(c) for c in r) for r in m['rows'])
        head_html = '' if kind == 'problem' else '<h2>%s</h2>' % esc(m['head'])
        map_html = (head_html + '<table class="maptable"><thead><tr><th>العَرَض</th><th>القطعة</th>'
                    '<th>ملاحظة</th></tr></thead><tbody>%s</tbody></table>') % rows
    picks = []
    if doc.get('pick'):
        seen = set()
        cat_members = members.get(doc.get('cat'), [])
        for token in doc['pick']:
            for o in cat_members:
                nm = names.get(o, '')
                if token in nm and o not in seen:
                    seen.add(o)
                    picks.append(o)
                    break
        for token in doc['pick']:
            for o in cat_members:
                nm = names.get(o, '')
                if token in nm and o not in seen and len(picks) < 6:
                    seen.add(o)
                    picks.append(o)
        picks = picks[:6]
    parts_html = ''
    if picks:
        parts_html = ('<h2>قطع بتصلح الحالة دي</h2><ul class="catlist">%s</ul>'
                      '<p class="body note">القطع دي أمثلة من القسم. ابعت رقم OE أو صورة القطعة وأنا أطابقها مع عربيتك.</p>'
                      % ''.join('<li><a href="/p/%s/">%s<span>%s</span></a></li>'
                                % (slugs[o], esc(names.get(o, '')), esc(o)) for o in picks if o in slugs))
    links_html = ''
    if doc.get('all_cats'):
        links_html = ('<h2>تصفح الأقسام</h2><ul class="chips">%s</ul>'
                      % ''.join('<li><a href="/cat/%s/">%s</a></li>' % (sl, esc(lbl)) for sl, lbl in cat_labels))
    elif doc.get('cat') in cat_labels:
        links_html = ('<p class="body note">شوف كل قطع القسم: <a href="/cat/%s/">%s</a></p>'
                      % (doc['cat'], esc(dict(cat_labels)[doc['cat']])))
    faq = doc.get('faq') or []
    faq_html = ''
    faq_ld = ''
    if faq:
        faq_html = '<h2>أسئلة بتتكرر</h2><div class="faq">' + ''.join(
            '<h3>%s</h3><p>%s</p>' % (esc(f['q']), esc(f['a'])) for f in faq) + '</div>'
        faq_ld = '<script type="application/ld+json">%s</script>' % json.dumps({
            '@context': 'https://schema.org', '@type': 'FAQPage',
            'mainEntity': [{'@type': 'Question', 'name': f['q'],
                            'acceptedAnswer': {'@type': 'Answer', 'text': f['a']}} for f in faq],
        }, ensure_ascii=False, separators=(',', ':'))
    return '''<!doctype html>
<html lang="ar" dir="rtl">
<head>
<!-- Google tag (gtag.js) -->
<script async src="https://www.googletagmanager.com/gtag/js?id=G-8CGF47W5YD"></script>
<script>
window.dataLayer = window.dataLayer || [];
function gtag(){{dataLayer.push(arguments);}}
gtag('js', new Date());
gtag('config', 'G-8CGF47W5YD');
</script>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>{title}</title>
<meta name="description" content="{desc}" />
<meta name="robots" content="index, follow, max-image-preview:large" />
<link rel="canonical" href="{url}" />
<meta name="theme-color" content="#f5f3ef" />
<meta property="og:type" content="article" />
<meta property="og:site_name" content="BM Auto" />
<meta property="og:title" content="{title}" />
<meta property="og:description" content="{desc}" />
<meta property="og:url" content="{url}" />
<meta property="og:locale" content="ar_EG" />
<link rel="icon" href="/logo.png" />
<link rel="stylesheet" href="/assets/part.css?v=9" />
<script type="application/ld+json">{ld}</script>
{faq_ld}
</head>
<body>
<div class="wrap">
<header class="sitehead"><a class="brand" href="/"><img src="/logo.png" alt="BM Auto" width="57" height="44" /><span>BM Auto — قطع غيار BMW و MINICOOPER</span></a></header>
<p class="topstrip">توصيل لكل محافظات مصر 🇪🇬</p>
<main class="card">
<h1>{h1}</h1>
{body}
{map}
{parts}
{links}
{faq}
<div class="actions">
<a class="btn btn-wa" href="{wa}">{wa_icon} اطلب على واتساب</a>
<a class="btn btn-fb" href="{fb}" target="_blank" rel="noopener noreferrer">{fb_icon} صفحتنا على فيسبوك</a>
</div>
</main>
{footer}
</div>
</body>
</html>
'''.format(title=esc(title), desc=esc(desc), url=url, h1=esc(h1), body=body, map=map_html,
              parts=parts_html, links=links_html, faq=faq_html, faq_ld=faq_ld,
              ld=json.dumps(ld, ensure_ascii=False, separators=(',', ':')),
              wa=esc(WA + quote('استفسار قطع غيار من موقع BM Auto\n\nمحتاج أعرف التوفر والسعر والشحن.')),
              wa_icon=WA_ICON, fb=FB, fb_icon=FB_ICON, footer=footer)


def main():
    if len(sys.argv) < 2:
        sys.exit('usage: python3 tools/build_site.py /path/to/backup.json')
    global TODAY
    if not TODAY:
        TODAY = os.environ.get('BUILD_DATE') or __import__('datetime').date.today().isoformat()
    backup_path = sys.argv[1]
    if not os.path.isfile(backup_path):
        sys.exit('ERROR: backup not found: %s' % backup_path)

    exclude_path = os.path.join(ROOT, 'data', 'exclude.json')
    exclude = set()
    if os.path.isfile(exclude_path):
        data = json.load(open(exclude_path, encoding='utf-8'))
        exclude = set(data if isinstance(data, list) else data.get('exclude', []))

    # English descriptions live in the repo (data/desc-en.json), keyed by OE.
    # The database's DESC_ENG is only a fallback for OEs missing from the mapping.
    desc_en_path = os.path.join(ROOT, 'data', 'desc-en.json')
    desc_en = {}
    if os.path.isfile(desc_en_path):
        try:
            desc_en = json.load(open(desc_en_path, encoding='utf-8'))
        except Exception as e:
            sys.exit('ERROR: bad %s: %s' % (desc_en_path, e))

    master, purchased, stock = load_backup(backup_path)

    items = []
    for oe, v in master.items():
        oe = str(oe).strip()
        if not oe or oe in exclude:
            continue
        if purchased and oe not in purchased:
            continue
        ar = (v.get('DESC_AR') or '').strip()
        en = (desc_en.get(oe) or '').strip()
        if not en:
            en = (v.get('DESC_ENG') or '').strip()
        if en in ('-', '–', '—'):
            en = ''
        model = (v.get('MODEL') or '').strip()
        img = (v.get('IMG') or '').strip()
        extra = [e.strip() for e in re.split(r'[,،]', (v.get('OE_EXTRA') or '')) if e.strip()]
        if not ar and not img and not model:
            continue
        local = os.path.join(ROOT, 'photos', oe + '.webp')
        if os.path.exists(local):
            photo = '/photos/' + oe + '.webp'
        elif img.startswith('http'):
            photo = img
        else:
            photo = '/assets/placeholder.webp'
        items.append(dict(oe=oe, ar=ar, en=en, model=model, extra=extra, photo=photo))
    items.sort(key=lambda x: x['oe'])

    slugs, names = {}, {}
    for it in items:
        s = slug_for(it['oe'])
        while s in slugs.values():
            s += 'x'
        slugs[it['oe']] = s
        names[it['oe']] = it['ar']

    # related links: shared model codes first, then same family; deterministic,
    # 5-6 per page, and every page ends up with at least one inbound link
    def _mtoks(m):
        return [t.upper() for t in re.split(r'[/,،\s]+', (m or '')) if t]

    oes = sorted(it['oe'] for it in items)
    mt = {it['oe']: _mtoks(it['model']) for it in items}
    fam = {it['oe']: fam_of(it['model']) for it in items}
    ntok = {it['oe']: {w for w in re.split(r'\W+', (it['ar'] or '')) if len(w) >= 3} for it in items}
    post = {}
    for o in oes:
        for t in set(mt[o]):
            if any(c.isdigit() for c in t):
                post.setdefault(t, []).append(o)
    fam_list = {}
    for o in oes:
        fam_list.setdefault(fam[o], []).append(o)

    def _score(a, b):
        sb = set(mt[b])
        sc = 0
        for t in set(mt[a]):
            if t in sb:
                sc += 10 if any(c.isdigit() for c in t) else 2
        if fam[a] == fam[b]:
            sc += 5
        sc += min(5, len(ntok[a] & ntok[b]))
        return sc

    rel_map = {}
    for o in oes:
        cand = set(fam_list[fam[o]])
        for t in set(mt[o]):
            if any(c.isdigit() for c in t):
                cand.update(post.get(t, []))
        cand.discard(o)
        ranked = sorted(cand, key=lambda c: (-_score(o, c), c))[:5]
        if len(ranked) < 5:
            for c in oes:
                if c != o and c not in ranked:
                    ranked.append(c)
                    if len(ranked) == 5:
                        break
        rel_map[o] = ranked

    inbound = {}
    for lst in rel_map.values():
        for t in lst:
            inbound[t] = inbound.get(t, 0) + 1
    orphans = [o for o in oes if not inbound.get(o)]
    for x in orphans:
        donors = sorted((d for d in oes if d != x), key=lambda d: (-_score(d, x), d))
        placed = False
        for d in donors:
            if len(rel_map[d]) < 6 and x not in rel_map[d]:
                rel_map[d].append(x)
                inbound[x] = inbound.get(x, 0) + 1
                placed = True
                break
        if placed:
            continue
        for d in donors:
            if not rel_map[d]:
                continue
            weak = min(rel_map[d], key=lambda t: (_score(d, t), t))
            if inbound.get(weak, 0) >= 2:
                rel_map[d].remove(weak)
                inbound[weak] -= 1
                rel_map[d].append(x)
                inbound[x] = inbound.get(x, 0) + 1
                placed = True
                break
        if not placed:
            raise SystemExit('ERROR: could not give %s an inbound link' % x)

    # ---- category landing pages (content lives in data/cats.json)
    cats = []
    cats_path = os.path.join(ROOT, 'data', 'cats.json')
    if os.path.isfile(cats_path):
        try:
            cats = json.load(open(cats_path, encoding='utf-8'))
        except Exception as e:
            sys.exit('ERROR: bad %s: %s' % (cats_path, e))

    status = {}
    for it in items:
        qty = stock.get(it['oe'])
        status[it['oe']] = 'in' if (qty is not None and qty > 0) else 'out'

    part_cats = [c for c in cats if c.get('kind') == 'part']

    def _rank(name):
        n = (name or '').lower()
        for i, c in enumerate(part_cats):
            m = c.get('match') or {}
            kws = [k.lower() for k in (m.get('keywords') or [])]
            exc = [k.lower() for k in (m.get('exclude') or [])]
            if any(k in n for k in kws) and not any(k in n for k in exc):
                return i
        return len(part_cats)

    def _cat_members(cat):
        m = cat.get('match') or {}
        kind = m.get('kind')
        toks = {t.upper() for t in (m.get('tokens') or '').split()}
        kws = [k.lower() for k in (m.get('keywords') or [])]
        exc = [k.lower() for k in (m.get('exclude') or [])]
        out = []
        for it in items:
            model_ok = bool(set(mt[it['oe']]) & toks) if toks else True
            name = (it['ar'] or '').lower()
            part_ok = (any(k in name for k in kws) if kws else True) and not any(k in name for k in exc)
            if kind == 'model' and model_ok:
                out.append(it['oe'])
            elif kind == 'part' and part_ok:
                out.append(it['oe'])
            elif kind == 'combo' and model_ok and part_ok:
                out.append(it['oe'])
        out.sort(key=lambda o: (0 if status.get(o) == 'in' else 1,
                                _rank(names.get(o, '')), o))
        return out

    cat_members = {c['slug']: _cat_members(c) for c in cats}
    item_cats = {}
    for c in cats:
        if c.get('kind') == 'combo':
            continue
        for o in cat_members[c['slug']]:
            item_cats.setdefault(o, []).append((c['slug'], c['label']))
    for o in item_cats:
        lst = item_cats[o]
        lst.sort(key=lambda t: (0 if t[0] in {c['slug'] for c in cats if c.get('kind') == 'part'} else 1, t[0]))
        item_cats[o] = lst[:3]

    docs = []
    docs_path = os.path.join(ROOT, 'data', 'docs.json')
    if os.path.isfile(docs_path):
        try:
            docs = json.load(open(docs_path, encoding='utf-8'))
        except Exception as e:
            sys.exit('ERROR: bad %s: %s' % (docs_path, e))
    cat_labels = [(c['slug'], c['label']) for c in cats]
    doc_by_cat = {}
    for d in docs:
        if d.get('kind') == 'problem' and d.get('cat'):
            doc_by_cat.setdefault(d['cat'], []).append(d)

    footer = ('<footer>\n<a href="/">الرئيسية</a> · <a href="/shipping/">الشحن والتوصيل</a><br />\n'
              'BM Auto — قطع غيار BMW و MINICOOPER — المنصورة، الدقهلية\n</footer>')

    for rel_path in ('index.html', 'shipping/index.html', 'cairo/index.html', 'delta/index.html'):
        fp = os.path.join(ROOT, rel_path)
        if not os.path.isfile(fp):
            continue
        html = open(fp, encoding='utf-8').read()
        if '<span class="cats">' not in html:
            continue
        html = re.sub(r'\n?<span class="cats">.*?</span>', '', html, flags=re.S)
        open(fp, 'w', encoding='utf-8').write(html)

    pages_dir = os.path.join(ROOT, 'p')
    os.makedirs(pages_dir, exist_ok=True)
    wanted = {slugs[it['oe']] for it in items}
    for d in os.listdir(pages_dir):
        if d not in wanted:
            shutil.rmtree(os.path.join(pages_dir, d), ignore_errors=True)

    for it in items:
        d = os.path.join(pages_dir, slugs[it['oe']])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'index.html'), 'w', encoding='utf-8') as f:
            qty = stock.get(it['oe'])
            f.write(render_page(it, slugs[it['oe']], rel_map[it['oe']], names, slugs,
                                in_stock=(qty is not None and qty > 0),
                                cat_links=item_cats.get(it['oe']), footer=footer))

    if cats:
        cat_dir = os.path.join(ROOT, 'cat')
        os.makedirs(cat_dir, exist_ok=True)
        keep = {c['slug'] for c in cats}
        for d in os.listdir(cat_dir):
            if d not in keep:
                shutil.rmtree(os.path.join(cat_dir, d), ignore_errors=True)
        for c in cats:
            oes_c = cat_members[c['slug']]
            d = os.path.join(cat_dir, c['slug'])
            os.makedirs(d, exist_ok=True)
            dds = doc_by_cat.get(c['slug']) or []
            doc_html = ''
            if dds:
                links = ' · '.join('<a href="/problems/%s/">%s</a>' % (dd['slug'], esc(dd['h1']))
                                   for dd in dds)
                doc_html = ('<p class="body note">عندك مشكلة ومحتاج تعرف سببها؟ اقرا %s.</p>' % links)
            with open(os.path.join(d, 'index.html'), 'w', encoding='utf-8') as f:
                f.write(render_cat(c, oes_c, slugs, names, status, footer, doc_html))

    # ---- daily report: items that need a human (new purchases land here automatically)
    uncategorised = [it['oe'] for it in items if it['oe'] not in item_cats]
    no_english = [it['oe'] for it in items if not it['en']]
    no_photo = [it['oe'] for it in items if it['photo'] == '/assets/placeholder.webp']
    report = {'uncategorised': uncategorised, 'no_english': no_english, 'no_photo': no_photo}
    json.dump(report, open(os.path.join(ROOT, 'data', 'build-report.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, sort_keys=True, indent=0)
    print('build report: %d items, %d without a category, %d without an English description, %d without a photo'
          % (len(items), len(uncategorised), len(no_english), len(no_photo)))
    if uncategorised:
        print('  no category (first 15): ' + ', '.join(uncategorised[:15]))

    for d in docs:
        base = 'problems' if d.get('kind') == 'problem' else 'guide'
        out_dir = os.path.join(ROOT, base, d['slug'])
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, 'index.html'), 'w', encoding='utf-8') as f:
            f.write(render_doc(d, slugs, names, cat_labels, cat_members, footer))

    os.makedirs(os.path.join(ROOT, 'data'), exist_ok=True)
    json.dump(status, open(os.path.join(ROOT, 'data', 'stock-status.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, sort_keys=True, indent=0)
    json.dump(slugs, open(os.path.join(ROOT, 'data', 'oe-slugs.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, sort_keys=True, indent=0)

    urls = [(SITE + '/', '1.0', 'weekly'),
            (SITE + '/shipping/', '0.8', 'monthly'),
            (SITE + '/cairo/', '0.9', 'monthly'),
            (SITE + '/delta/', '0.9', 'monthly')]
    urls += [('%s/p/%s/' % (SITE, slugs[it['oe']]), '0.6', 'monthly') for it in items]
    urls += [('%s/cat/%s/' % (SITE, c['slug']), '0.7', 'weekly') for c in cats]
    urls += [('%s/%s/%s/' % (SITE, 'problems' if d.get('kind') == 'problem' else 'guide', d['slug']),
              '0.7', 'monthly') for d in docs]
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u, pr, cf in urls:
        out.append('  <url><loc>%s</loc><lastmod>%s</lastmod><changefreq>%s</changefreq><priority>%s</priority></url>'
                   % (u, TODAY, cf, pr))
    out.append('</urlset>')
    open(os.path.join(ROOT, SITEMAP_NAME), 'w', encoding='utf-8').write('\n'.join(out) + '\n')

    print('pages: %d' % len(items))
    print('out of stock: %d' % sum(1 for v in status.values() if v == 'out'))
    print('excluded: %d' % len(exclude))
    print('sitemap urls: %d' % len(urls))


if __name__ == '__main__':
    TODAY = os.environ.get('BUILD_DATE') or __import__('datetime').date.today().isoformat()
    main()
