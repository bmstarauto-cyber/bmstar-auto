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
<link rel="stylesheet" href="/assets/part.css?v=9" />
<script type="application/ld+json">{ld}</script>
</head>
<body>
<div class="wrap">
<header class="sitehead"><a class="brand" href="/"><img src="/logo.png" alt="BM Auto" width="57" height="44" /><span>BM Auto — قطع غيار BMW و MINICOOPER</span></a></header>
<p class="topstrip">توصيل لكل محافظات مصر 🇪🇬</p>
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
