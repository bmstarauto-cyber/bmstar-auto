#!/usr/bin/env python3
"""Rebuild bmstar-auto.com part pages from a Firebase backup.

Usage:
    python3 tools/build_site.py /path/to/bm-auto-backup-YYYY-MM-DD.json

Run from the repo root. Reads the backup (MASTER_DATA / LOCAL_ITEMS /
PURCHASE_LIST / STOCK), then rewrites:
    p/<slug>/index.html      one page per OE that has purchase history
    data/stock-status.json   {OE: "in"|"out"} from STOCK.STORE_1
    data/oe-slugs.json       {OE: slug}
    sitemap.xml              home + shipping + cairo + delta + part pages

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
TODAY = None  # set from --date or today

WA_ICON = '<img class="ico" src="/assets/wa.svg" alt="" width="18" height="18" />'
FB_ICON = '<img class="ico" src="/assets/fb.svg" alt="" width="18" height="18" />'
BADGE = '<p class="stock-badge" id="stock-badge" data-oe="%s" hidden>غير متوفر حاليًا</p>'


def esc(s):
    return html.escape(s or '', quote=True)


def slug_for(oe):
    digest = hashlib.sha256(('bmstar:' + oe).encode()).digest()
    return base64.b32encode(digest).decode().lower().replace('=', '')[:10]


def trim(s, n):
    s = (s or '').strip()
    return s if len(s) <= n else s[:n - 1].rsplit(' ', 1)[0] + '…'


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


def collect_oe_set(node, fallback_key=None):
    """Return the set of OE numbers found anywhere inside node."""
    found = set()
    if isinstance(node, dict):
        # {OE: {...}} shape
        if node and all(isinstance(k, str) for k in node.keys()):
            sample = next(iter(node.values()))
            if not isinstance(sample, (dict, list)) or 'OE' not in (sample if isinstance(sample, dict) else {}):
                found.update(k.strip() for k in node.keys() if isinstance(k, str))
        for k, v in node.items():
            if isinstance(v, (dict, list)):
                found |= collect_oe_set(v, fallback_key=k)
            else:
                oe = pick_oe({k: v} if not isinstance(v, str) else v)
                if oe:
                    found.add(oe)
    elif isinstance(node, list):
        for row in node:
            if isinstance(row, dict):
                oe = pick_oe(row)
                if oe:
                    found.add(oe)
                else:
                    found |= collect_oe_set(row)
            elif isinstance(row, str):
                found.add(row.strip())
    return {o for o in found if o}


def stock_store1(backup):
    """Return {OE: qty} for STORE_1 from the STOCK section."""
    stock = backup.get('STOCK') or {}
    out = {}

    def scan(node, store_hint=None):
        if isinstance(node, dict):
            keys = {k.upper() for k in node.keys()}
            if 'STORE_1' in keys:
                for k, v in node.items():
                    if k.upper() != 'STORE_1':
                        continue
                    if isinstance(v, dict):
                        for oe, qty in v.items():
                            try:
                                out[str(oe).strip()] = float(qty)
                            except (TypeError, ValueError):
                                pass
                    elif isinstance(v, (int, float, str)):
                        if store_hint:
                            try:
                                out[str(store_hint).strip()] = float(v)
                            except (TypeError, ValueError):
                                pass
                return
            if store_hint:
                # {OE: {STORE_1: qty}} shape
                for k, v in node.items():
                    if isinstance(v, dict) and any(str(kk).upper() == 'STORE_1' for kk in v.keys()):
                        for kk, vv in v.items():
                            if str(kk).upper() == 'STORE_1':
                                try:
                                    out[str(k).strip()] = float(vv)
                                except (TypeError, ValueError):
                                    pass
                return
            for k, v in node.items():
                scan(v, store_hint=k)
        elif isinstance(node, list):
            for row in node:
                if isinstance(row, dict):
                    oe = pick_oe(row)
                    qty = None
                    for k, v in row.items():
                        if str(k).upper() == 'STORE_1':
                            qty = v
                    if oe and qty is not None:
                        try:
                            out[oe] = float(qty)
                        except (TypeError, ValueError):
                            pass
                    else:
                        scan(row)
    scan(stock)
    return out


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
    purchased = set()
    for key in ('PURCHASE_LIST', 'PURCHASES', 'purchase_list'):
        if key in backup and backup[key]:
            purchased = collect_oe_set(backup[key])
            break
    if not purchased:
        print('WARN: no PURCHASE_LIST found — every master item will get a page')
    stock = stock_store1(backup)
    return master, purchased, stock


# ---------- page rendering ----------

def render_page(it, slug, rel, names, slugs):
    oe, ar, en, model, photo, extra = it['oe'], it['ar'], it['en'], it['model'], it['photo'], it['extra']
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
<link rel="stylesheet" href="/assets/part.css?v=3" />
<script type="application/ld+json">{ld}</script>
</head>
<body>
<div class="wrap">
<header class="sitehead"><a class="brand" href="/"><img src="/logo.png" alt="BM Auto" width="57" height="44" /><span>BM Auto — قطع غيار BMW و MINICOOPER</span></a></header>
<main class="card">
<h1><span class="oe" dir="ltr">{oe}</span> — {name}</h1>
{en_line}{badge}
{photo_html}<p class="body intro">{intro}</p>
<dl class="facts">{facts}</dl>
{desc_section}
{alt_html}
{chips}
<div class="actions">
<a class="btn btn-wa" href="{wa}">{wa_icon} اطلب على واتساب</a>
<a class="btn btn-fb" href="{fb}" target="_blank" rel="noopener noreferrer">{fb_icon} صفحتنا على فيسبوك</a>
</div>
{rel_html}
</main>
<footer>
<a href="/">الرئيسية</a> · <a href="/shipping/">الشحن والتوصيل</a><br />
BM Auto — قطع غيار BMW و MINICOOPER — المنصورة، الدقهلية
</footer>
</div>
<script src="/assets/stock-badge.js?v=1" defer></script>
</body>
</html>
'''.format(
        title=esc(title), desc=esc(desc), url=url,
        og_image=('<meta property="og:image" content="%s" />\n' % esc(img_url)) if img_url else '',
        ld=json.dumps(ld, ensure_ascii=False, separators=(',', ':')),
        oe=esc(oe), name=esc(name),
        en_line=('<p class="en">%s</p>\n' % esc(en)) if en else '',
        badge=BADGE % esc(oe),
        photo_html=('<figure class="photo"><img src="%s" alt="%s — %s" width="900" height="900" decoding="async" /></figure>\n'
                    % (esc(photo), esc(name), esc(oe))) if photo else '',
        intro=intro, facts=''.join(facts), desc_section=desc_section,
        alt_html=alt_html, chips=chips,
        wa=esc(WA + quote(wa_txt)), wa_icon=WA_ICON, fb=FB, fb_icon=FB_ICON,
        rel_html=rel_html)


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

    master, purchased, stock = load_backup(backup_path)

    items = []
    for oe, v in master.items():
        oe = str(oe).strip()
        if not oe or oe in exclude:
            continue
        if purchased and oe not in purchased:
            continue
        ar = (v.get('DESC_AR') or '').strip()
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

    # related links: last 8 already-generated items in the same family
    by_fam, rel_map = {}, {}
    for it in items:
        f = fam_of(it['model'])
        lst = by_fam.setdefault(f, [])
        rel_map[it['oe']] = [o for o in lst if o != it['oe']][-8:]
        lst.append(it['oe'])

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
            f.write(render_page(it, slugs[it['oe']], rel_map[it['oe']], names, slugs))

    status = {}
    for it in items:
        qty = stock.get(it['oe'])
        status[it['oe']] = 'out' if (qty is not None and qty <= 0) else 'in'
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
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u, pr, cf in urls:
        out.append('  <url><loc>%s</loc><lastmod>%s</lastmod><changefreq>%s</changefreq><priority>%s</priority></url>'
                   % (u, TODAY, cf, pr))
    out.append('</urlset>')
    open(os.path.join(ROOT, 'sitemap.xml'), 'w', encoding='utf-8').write('\n'.join(out) + '\n')

    print('pages: %d' % len(items))
    print('out of stock: %d' % sum(1 for v in status.values() if v == 'out'))
    print('excluded: %d' % len(exclude))
    print('sitemap urls: %d' % len(urls))


if __name__ == '__main__':
    TODAY = os.environ.get('BUILD_DATE') or __import__('datetime').date.today().isoformat()
    main()
