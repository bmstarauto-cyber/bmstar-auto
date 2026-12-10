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

def render_page(it, slug, rel, names, slugs, in_stock=True):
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
<link rel="stylesheet" href="/assets/part.css?v=7" />
<script type="application/ld+json">{ld}</script>
</head>
<body>
<div class="wrap">
<header class="sitehead"><a class="brand" href="/"><img src="/logo.png" alt="BM Auto" width="57" height="44" /><span>BM Auto — قطع غيار BMW و MINICOOPER</span></a></header>
<p class="topstrip">توصيل لكل محافظات مصر <svg class="flag-eg" viewBox="0 0 30 20" width="18" height="12" aria-hidden="true" focusable="false"><rect width="30" height="20" fill="#ffffff"/><rect width="30" height="6.667" fill="#ce1126"/><rect y="13.333" width="30" height="6.667" fill="#000000"/><g fill="#c8a03c"><path d="M14.35 8.5 L10.05 7.35 L11.55 8.55 L9.7 8.95 L11.35 9.85 L9.95 10.35 L11.75 11.05 L10.55 11.75 L12.55 12.05 L11.9 12.85 L14.05 12.15 Z"/><path d="M15.65 8.5 L19.95 7.35 L18.45 8.55 L20.3 8.95 L18.65 9.85 L20.05 10.35 L18.25 11.05 L19.45 11.75 L17.45 12.05 L18.1 12.85 L15.95 12.15 Z"/><path d="M14.2 8.35 C13.7 9.3 13.6 11.2 14.35 12.2 L14.15 13.55 L14.7 12.9 L15 13.7 L15.3 12.9 L15.85 13.55 L15.65 12.2 C16.4 11.2 16.3 9.3 15.8 8.35 Z"/><circle cx="14.5" cy="7.5" r="0.95"/><path d="M13.75 7.2 L12.6 7.55 L13.7 7.95 Z"/></g></svg></p>
<main class="card">
<h1><span class="oe" dir="ltr">{oe}</span> — {name}</h1>
{badge}
{en_line}{alt_line}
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
            qty = stock.get(it['oe'])
            f.write(render_page(it, slugs[it['oe']], rel_map[it['oe']], names, slugs,
                                in_stock=(qty is not None and qty > 0)))

    status = {}
    for it in items:
        qty = stock.get(it['oe'])
        status[it['oe']] = 'in' if (qty is not None and qty > 0) else 'out'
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
    open(os.path.join(ROOT, SITEMAP_NAME), 'w', encoding='utf-8').write('\n'.join(out) + '\n')

    print('pages: %d' % len(items))
    print('out of stock: %d' % sum(1 for v in status.values() if v == 'out'))
    print('excluded: %d' % len(exclude))
    print('sitemap urls: %d' % len(urls))


if __name__ == '__main__':
    TODAY = os.environ.get('BUILD_DATE') or __import__('datetime').date.today().isoformat()
    main()
