#!/usr/bin/env python3
"""Compare a refreshed crawl with the previous one and report what changed on the live site
(policies/refreshing-from-source.md). Reads .crawl-cache/ only; never touches the live site or the Astro source.

Usage:
    python3 scripts/source_diff.py                    # the report: docs/source-changes-<when>.md, docs/source-changes.json
    python3 scripts/source_diff.py hold /a/ /b/       # keep these pages as they were at the previous crawl
    python3 scripts/source_diff.py hold --group G1    # ... every page in a shared-region group from the report
    python3 scripts/source_diff.py hold --all         # ... every change (the same as declining the refresh)
    python3 scripts/source_diff.py release /a/|--all  # undo a hold: the refreshed copy goes back into the cache
    python3 scripts/source_diff.py apply              # the user said yes: mark the affected phases stale in run-state
    python3 scripts/source_diff.py decline            # the user said no: hold everything and record it

What it compares. Pages (200 HTML, plus the themed 404 sample) by final URL; redirects by requested URL; the verbatim
robots.txt, sitemaps and feeds byte for byte. A page whose raw bytes differ is re-hashed on both sides under the
CURRENT config (pagehash.py: hosting layers reversed, volatile tokens masked, whitespace normalised), so a mask
added since the last crawl does not show up as a change. Pages that differ only in volatile tokens are counted,
not listed as changes. Changed regions (head, header, main, footer, chrome) are diffed token by token; the same
edit on three or more pages is reported once as a shared change.

Holding a page restores the previous crawl's copy in .crawl-cache/pages/ and moves the refreshed one to
.crawl-cache/held/, so the generators keep building the old version until it is released. Holds are per page:
holding a page reverts all of its changes, not only one region."""
import collections, datetime, difflib, hashlib, json, os, re, shutil, sys
from urllib.parse import urlsplit
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import CFG, HOST
from lib import ROOT, CACHE, O, mask, norm, seg
from pagehash import page_hashes
from seo_inventory import head_facts
from build_source import template_of
import deopt, stamp

INDEX = os.path.join(CACHE, 'crawl-index.json')
HELD = os.path.join(CACHE, 'held')
HELD_INDEX = os.path.join(HELD, 'held-index.json')
REPORT_JSON = os.path.join(ROOT, 'docs', 'source-changes.json')
RUN_STATE = os.path.join(ROOT, 'docs', 'run-state.json')
CHANGED_PATHS = os.path.join(CACHE, 'changed-paths.txt')
REGIONS = ('head', 'header', 'main', 'footer', 'chrome')
REGION_NAMES = {'head': '<head>', 'header': 'header', 'main': 'main content', 'footer': 'footer',
                'chrome': 'around the landmarks (body tag, skip links, popups, scripts)'}
SEO_KEYS = ('title', 'description', 'robots', 'canonical', 'hreflang', 'og', 'twitter', 'alternates', 'jsonld')
SHARED_MIN = 3
TOKEN = re.compile(r'(?=<)')


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def rel(url):
    return url[len(O):] or '/' if url.startswith(O) else url


# ---------------------------------------------------------------- loading the two crawls

def load_current():
    idx = json.load(open(INDEX))
    if idx.get('refreshInProgress'):
        raise SystemExit('the refresh crawl did not finish; run `python3 scripts/crawl.py --refresh` again to resume it')
    if not idx.get('previous'):
        raise SystemExit('this crawl is not a refresh (no previous snapshot recorded); run `python3 scripts/crawl.py --refresh` first')
    return idx


def load_held():
    return json.load(open(HELD_INDEX)) if os.path.exists(HELD_INDEX) else {}


def pages_of(idx, base):
    """final URL -> entry (with '_base' set) for the site's pages: 200 HTML, plus the themed 404 sample."""
    out, nf = {}, O + CFG['notFoundSample']
    for u, e in idx['pages'].items():
        if 'key' not in e or 'html' not in (e.get('content_type') or ''):
            continue
        if e.get('status') == 200 or (u == nf and e.get('status') == 404):
            out.setdefault(e['final'], dict(e, _base=base))
    return out


def redirects_of(idx):
    return {u: [e['final'], e['status']] for u, e in idx['pages'].items() if len(e.get('chain') or []) > 1}


def body(e):
    return open(os.path.join(e['_base'], 'pages', e['key'] + '.html'), 'rb').read()


def text(e):
    return body(e).decode('utf8', 'replace')


def raw_hash(e):
    return (e.get('hash') or {}).get('raw') or hashlib.sha256(body(e)).hexdigest()


def comparison_regions(t):
    t = mask(deopt.deopt(t))
    try:
        s = seg(t)
    except (ValueError, AttributeError):
        return None, t
    return {'head': s['head'], 'header': s['header'], 'main': s['main'], 'footer': s['footer'],
            'chrome': '\x00'.join((s['bodyopen'], s['pre'], s['mid'], s['post'], s['tail']))}, t


def head_of(t):
    m = re.search(r'<body\b', t, re.I)
    return t[:m.start()] if m else t


def body_classes(t):
    m = re.search(r'<body\b[^>]*\bclass=["\']([^"\']*)', t, re.I)
    return m.group(1).split() if m else []


def seo_changes(old_t, new_t):
    a, b = head_facts(head_of(mask(deopt.deopt(old_t)))), head_facts(head_of(mask(deopt.deopt(new_t))))
    return [k for k in SEO_KEYS if a.get(k) != b.get(k)], a, b


def edit_signature(old, new):
    """Token-level edit of a region, as (signature, short excerpt). The same edit on different pages has the same
    signature even when the pages differ elsewhere (e.g. the current menu item)."""
    a, b = TOKEN.split(norm(old)), TOKEN.split(norm(new))
    ops = [(tag, ''.join(a[i1:i2]), ''.join(b[j1:j2]))
           for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if tag != 'equal']
    sig = hashlib.sha1(json.dumps(ops).encode()).hexdigest()[:12]
    if not ops:
        return sig, ''
    tag, x, y = ops[0]
    clip = lambda s: (s[:140] + '…') if len(s) > 140 else s
    ex = {'insert': f'added: {clip(y)}', 'delete': f'removed: {clip(x)}'}.get(tag, f'{clip(x)}  →  {clip(y)}')
    return sig, ex + (f' (+{len(ops) - 1} more edits)' if len(ops) > 1 else '')


def sitemap_lastmods(base):
    out = {}
    for dp, _, fs in os.walk(os.path.join(base, 'sitemaps')):
        for f in fs:
            t = open(os.path.join(dp, f), encoding='utf8', errors='replace').read()
            for block in t.split('<url>')[1:]:
                loc = re.search(r'<loc>\s*([^<]*?)\s*</loc>', block)
                lm = re.search(r'<lastmod>\s*([^<]*?)\s*</lastmod>', block)
                if loc:
                    out[loc.group(1)] = lm.group(1) if lm else None
    return out


def static_files(base):
    out = {}
    if os.path.exists(os.path.join(base, 'robots.txt')):
        out['robots.txt'] = os.path.join(base, 'robots.txt')
    for d in ('sitemaps', 'probes'):
        for dp, _, fs in os.walk(os.path.join(base, d)):
            for f in fs:
                p = os.path.join(dp, f)
                out[os.path.relpath(p, base).replace(os.sep, '/')] = p
    return out


def file_hash(p):
    return hashlib.sha256(open(p, 'rb').read()).hexdigest()


def asset_paths(t):
    prefixes = CFG['assets']['prefixes']
    pat = re.compile(r'(?:(?:https?:)?//%s)?((?:%s)[^"\'\s<>(),]+)' % (re.escape(HOST), '|'.join(map(re.escape, prefixes))))
    return {m.group(1).split('?')[0] for m in pat.finditer(t)}


# ---------------------------------------------------------------- the report

def compare():
    cur = load_current()
    snap = os.path.join(CACHE, cur['previous'])
    prev = json.load(open(os.path.join(snap, 'crawl-index.json')))
    old_p, new_p = pages_of(prev, snap), pages_of(cur, CACHE)
    held = load_held()
    for u, h in held.items():  # report the live site as it is, including changes being held back
        if h['kind'] == 'added' or h['kind'] == 'changed':
            new_p[u] = dict(h['entry'], _base=HELD)
        elif h['kind'] == 'removed':
            new_p.pop(u, None)

    added = sorted(set(new_p) - set(old_p))
    removed = sorted(set(old_p) - set(new_p))
    common = sorted(set(old_p) & set(new_p))
    changes, volatile_only, unchanged, region_edits = {}, [], 0, collections.defaultdict(list)
    for u in common:
        a, b = old_p[u], new_p[u]
        if raw_hash(a) == raw_hash(b):
            unchanged += 1; continue
        ta, tb = text(a), text(b)
        ha, hb = page_hashes(ta), page_hashes(tb)
        if ha['content'] == hb['content']:
            volatile_only.append(u); continue
        ra, _ = comparison_regions(ta)
        rb, _ = comparison_regions(tb)
        if ra is None or rb is None:
            regions = {'whole page': edit_signature(mask(deopt.deopt(ta)), mask(deopt.deopt(tb)))}
        else:
            regions = {r: edit_signature(ra[r], rb[r]) for r in REGIONS if ha['regions'][r] != hb['regions'][r]}
        for r, (sig, ex) in regions.items():
            region_edits[(r, sig)].append((u, ex))
        seo, fa, fb = seo_changes(ta, tb)
        changes[u] = {'path': rel(u), 'title': fb.get('title'), 'regions': regions, 'seo': seo,
                      'seoBefore': {k: fa.get(k) for k in seo if k in ('title', 'description', 'robots', 'canonical')},
                      'seoAfter': {k: fb.get(k) for k in seo if k in ('title', 'description', 'robots', 'canonical')},
                      'template': template_of(body_classes(tb)), 'held': u in held}

    # the same edit on several pages is one shared change
    groups, n = [], 0
    for (r, sig), hits in sorted(region_edits.items(), key=lambda kv: -len(kv[1])):
        if len(hits) >= SHARED_MIN and r != 'whole page':
            n += 1
            gid = f'G{n}'
            groups.append({'id': gid, 'region': r, 'pages': len(hits), 'paths': [rel(u) for u, _ in hits], 'edit': hits[0][1]})
            for u, _ in hits:
                changes[u]['regions'][r] = gid
    for c in changes.values():
        c['regions'] = {r: (v if isinstance(v, str) else v[1]) for r, v in c['regions'].items()}
        c['onlyShared'] = all(v.startswith('G') and v[1:].isdigit() for v in c['regions'].values())

    # pages that came and went
    new_req, old_req = cur['pages'], prev['pages']
    def fate(u):
        reqs = [e for r, e in new_req.items() if r == u or (old_req.get(r) or {}).get('final') == u]
        e = reqs[0] if reqs else None
        if not e: return 'not requested this time'
        if 'skipped' in e: return e['skipped']
        if 'error' in e: return 'request failed: ' + e['error']
        if e.get('final') != u: return f"now redirects ({e['status']}) to {rel(e['final'])}"
        return f"now answers {e.get('status')}"
    added_rows = [{'path': rel(u), 'title': (new_p[u].get('title') or ''), 'template': template_of(body_classes(text(new_p[u]))),
                   'foundBy': ', '.join((cur.get('discovered') or {}).get(u, [])[:2]) or 'link', 'held': u in held} for u in added]
    removed_rows = [{'path': rel(u), 'title': old_p[u].get('title') or '', 'now': 'held back' if u in held else fate(u), 'held': u in held} for u in removed]
    orphaned = [rel(u) for u in common if (cur.get('discovered') or {}).get(u) == ['previous crawl']]

    # redirects
    ro, rn = redirects_of(prev), redirects_of(cur)
    redirects = {'added': sorted(rel(u) + ' → ' + rel(rn[u][0]) for u in set(rn) - set(ro)),
                 'removed': sorted(rel(u) for u in set(ro) - set(rn)),
                 'changed': sorted(f'{rel(u)}: {rel(ro[u][0])} → {rel(rn[u][0])}' for u in set(ro) & set(rn) if ro[u] != rn[u])}

    # verbatim files
    fo, fn = static_files(snap), static_files(CACHE)
    files = {'added': sorted(set(fn) - set(fo)), 'removed': sorted(set(fo) - set(fn)),
             'changed': sorted(k for k in set(fo) & set(fn) if file_hash(fo[k]) != file_hash(fn[k]))}

    # sitemap dates against content
    lo, ln = sitemap_lastmods(snap), sitemap_lastmods(CACHE)
    content_changed = {u for u, c in changes.items() if set(c['regions']) & {'main', 'head', 'whole page'}}
    lastmod = {'contentChangedDateDidNot': sorted(rel(u) for u in content_changed if lo.get(u) and lo.get(u) == ln.get(u)),
               'dateChangedContentDidNot': sorted(rel(u) for u in common if u in lo and u in ln and lo[u] != ln[u] and u not in changes)}

    # new templates and assets
    old_templates = {template_of(body_classes(text(e))) for e in old_p.values()}
    new_templates = sorted({r['template'] for r in added_rows} - old_templates)
    old_assets = set().union(*(asset_paths(text(e)) for e in old_p.values())) if old_p else set()
    new_assets = sorted(set().union(*(asset_paths(text(new_p[u])) for u in list(changes) + added)) - old_assets) if (changes or added) else []

    # which phases to re-run, and why
    why = {}
    anything = bool(added or removed or changes or redirects['added'] or redirects['removed'] or redirects['changed'] or files['added'] or files['removed'] or files['changed'])
    if anything:
        why.update({'3': 'content and dates may have changed', '7': 'SEO facts, redirects or verbatim files changed',
                    '10': 'accessibility findings follow the markup', '11': 'error findings follow the links',
                    '5': 'page records and shared regions are regenerated from the refreshed cache',
                    '12': 'a new clean build, README check and index'})
        if os.path.exists(os.path.join(CACHE, 'extra-index.json')):
            why['2'] = 'the unlinked pages found in Phase 2 are not re-fetched by the crawler: re-fetch them'
    main_of = lambda e: (comparison_regions(text(e))[0] or {}).get('main', text(e))
    formy = [u for u in added if '<form' in main_of(new_p[u])] + [
        u for u, c in changes.items() if ('main' in c['regions'] and '<form' in main_of(new_p[u])) or any('<form' in v or '<input' in v for v in c['regions'].values())]
    if formy or any('form' in g['edit'] for g in groups):
        why['4'] = 'pages with forms were added or changed'
    if any(a.endswith('.css') for a in new_assets) or any(g['region'] == 'head' and 'stylesheet' in g['edit'] for g in groups):
        why['6'] = 'stylesheets were added or changed'
    listing = lambda u, t: template_of(body_classes(t)) in ('archive', 'home', 'search') or re.search(r'/page/\d+/', u)
    if any(listing(u, text(new_p[u])) for u in list(changes) + added) or any(listing(u, text(old_p[u])) for u in removed):
        why['8'] = 'listing or pagination pages were added, removed or changed'
    if new_assets:
        why['9'] = f'{len(new_assets)} new asset file(s) are referenced'

    if groups:
        changed_paths = sorted(rel(u) for u in new_p)  # a shared region moved: check every page
    else:
        changed_paths = sorted(rel(u) for u in list(changes) + added)

    return {
        'previousCrawl': prev.get('crawledAt'), 'thisCrawl': cur.get('crawledAt'), 'snapshot': cur['previous'],
        'counts': {'pagesBefore': len(old_p), 'pagesNow': len(new_p), 'added': len(added), 'removed': len(removed),
                   'changed': len(changes), 'changedSharedOnly': sum(1 for c in changes.values() if c['onlyShared']),
                   'volatileOnly': len(volatile_only), 'unchanged': unchanged,
                   'notModified304': sum(1 for e in cur['pages'].values() if e.get('notModified')),
                   'held': len(held)},
        'sharedChanges': groups, 'added': added_rows, 'removed': removed_rows,
        'changed': sorted(changes.values(), key=lambda c: c['path']), 'noLongerLinked': orphaned,
        'redirects': redirects, 'verbatimFiles': files, 'lastmod': lastmod,
        'newTemplates': new_templates, 'newAssets': new_assets,
        'suggestedPhases': dict(sorted(why.items(), key=lambda kv: int(kv[0]))), 'changedPaths': changed_paths,
        'notCovered': ['listing variants pre-rendered from query strings (Phase 8) are re-fetched by that phase, not by crawl.py',
                       'pages found only in Phase 2 (extra-index.json) are not re-fetched by crawl.py'],
    }


# ---------------------------------------------------------------- writing it out

def md_table(rows, cols):
    if not rows:
        return '_None._\n'
    esc = lambda v: str(v if v is not None else '').replace('|', '\\|').replace('\n', ' ')
    out = '| ' + ' | '.join(h for h, _ in cols) + ' |\n|' + '---|' * len(cols) + '\n'
    for r in rows:
        out += '| ' + ' | '.join(esc(f(r)) for _, f in cols) + ' |\n'
    return out


def render(rep):
    c = rep['counts']
    s = f"""### Summary

Previous crawl {rep['previousCrawl']} → this crawl {rep['thisCrawl']}.

| | Pages |
|---|---|
| Before / now | {c['pagesBefore']} / {c['pagesNow']} |
| Added | {c['added']} |
| Removed | {c['removed']} |
| Changed | {c['changed']} (of which only shared regions: {c['changedSharedOnly']}) |
| Differ only in per-request values (not a change) | {c['volatileOnly']} |
| Unchanged | {c['unchanged']} (answered 304 Not Modified: {c['notModified304']}) |
| Held back | {c['held']} |

### Shared changes (the same edit on {SHARED_MIN} or more pages)

{md_table(rep['sharedChanges'], [('Group', lambda r: r['id']), ('Region', lambda r: REGION_NAMES.get(r['region'], r['region'])), ('Pages', lambda r: r['pages']), ('First edit', lambda r: r['edit'])])}
### Pages added

{md_table(rep['added'], [('Path', lambda r: r['path']), ('Title', lambda r: r['title']), ('Template', lambda r: r['template'] + (' (new)' if r['template'] in rep['newTemplates'] else '')), ('Found by', lambda r: r['foundBy']), ('Held', lambda r: 'yes' if r['held'] else '')])}
### Pages removed

{md_table(rep['removed'], [('Path', lambda r: r['path']), ('Title', lambda r: r['title']), ('Now', lambda r: r['now'])])}
### Pages changed

{md_table(rep['changed'], [('Path', lambda r: r['path']), ('Regions', lambda r: '; '.join(f"{REGION_NAMES.get(k, k)}: {v}" for k, v in r['regions'].items())), ('SEO facts changed', lambda r: ', '.join(r['seo'])), ('Held', lambda r: 'yes' if r['held'] else '')])}
### SEO facts before and after

{md_table([dict(r, k=k) for r in rep['changed'] for k in r['seoAfter']], [('Path', lambda r: r['path']), ('Fact', lambda r: r['k']), ('Before', lambda r: r['seoBefore'].get(r['k'])), ('After', lambda r: r['seoAfter'].get(r['k']))])}
### Redirects

{md_table([{'k': k, 'v': v} for k in ('added', 'removed', 'changed') for v in rep['redirects'][k]], [('', lambda r: r['k']), ('Redirect', lambda r: r['v'])])}
### Verbatim files (robots.txt, sitemaps, feeds)

{md_table([{'k': k, 'v': v} for k in ('added', 'removed', 'changed') for v in rep['verbatimFiles'][k]], [('', lambda r: r['k']), ('File', lambda r: r['v'])])}
### Sitemap dates against content

Content changed but the sitemap `lastmod` did not: {', '.join(rep['lastmod']['contentChangedDateDidNot']) or 'none'}.
`lastmod` changed but the content did not: {', '.join(rep['lastmod']['dateChangedContentDidNot']) or 'none'}.

### Still linked?

Pages still on the site but no longer linked or in a sitemap (found only because the previous crawl had them): {', '.join(rep['noLongerLinked']) or 'none'}.

### New templates and assets

New templates: {', '.join(rep['newTemplates']) or 'none'}. New asset files referenced: {len(rep['newAssets'])}{(' (' + ', '.join(rep['newAssets'][:10]) + (', …' if len(rep['newAssets']) > 10 else '') + ')') if rep['newAssets'] else ''}.

### Phases to re-run if applied

{md_table([{'p': p, 'w': w} for p, w in rep['suggestedPhases'].items()], [('Phase', lambda r: r['p']), ('Why', lambda r: r['w'])])}
Then Stage 4 (verification) and Stage 5. Not covered by this report: {'; '.join(rep['notCovered'])}.
"""
    return s


def write_report(rep):
    stamp.write_json(REPORT_JSON, rep, indent=1)
    when = re.sub(r'[^0-9T]', '', (rep['thisCrawl'] or now())[:16]).replace('T', '-')
    path = os.path.join(ROOT, 'docs', f'source-changes-{when}.md')
    block = '<!-- generated:start source-changes -->\n' + render(rep) + '<!-- generated:end -->'
    if os.path.exists(path):
        t = open(path, encoding='utf8').read()
        t = re.sub(r'<!-- generated:start source-changes -->.*?<!-- generated:end -->', lambda m: block, t, flags=re.S)
    else:
        t = (f'# Changes on the live site since {rep["previousCrawl"]}\n\n'
             '<!-- Plain-English summary for the user goes here (policies/refreshing-from-source.md, step 4). -->\n\n' + block + '\n')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, 'w', encoding='utf8').write(t)
    open(CHANGED_PATHS, 'w').write('\n'.join(rep['changedPaths']) + ('\n' if rep['changedPaths'] else ''))
    return os.path.relpath(path, ROOT)


def update_run_state(rep, report_path=None, status=None, **extra):
    if not os.path.exists(RUN_STATE):
        return
    st = json.load(open(RUN_STATE))
    rs = st.setdefault('sourceRefreshes', [])
    entry = next((r for r in rs if r.get('at') == rep['thisCrawl']), None)
    if entry is None:
        entry = {'at': rep['thisCrawl'], 'previous': rep['previousCrawl'], 'snapshot': rep['snapshot'], 'status': 'reported'}
        rs.append(entry)
    entry.update({'counts': rep['counts'], 'suggestedPhases': list(rep['suggestedPhases'])}, **extra)
    if report_path:
        entry['report'] = report_path
    if status:
        entry['status'] = status
    json.dump(st, open(RUN_STATE, 'w'), indent=2)


def report():
    rep = compare()
    path = write_report(rep)
    update_run_state(rep, path)
    c = rep['counts']
    print(f"{c['added']} added, {c['removed']} removed, {c['changed']} changed ({len(rep['sharedChanges'])} shared change(s)), "
          f"{c['volatileOnly']} differ only in per-request values, {c['unchanged']} unchanged; "
          f"{sum(len(v) for v in rep['redirects'].values())} redirect change(s), {sum(len(v) for v in rep['verbatimFiles'].values())} verbatim file change(s)")
    print('report:', path, '| phases to re-run if applied:', ', '.join(rep['suggestedPhases']) or 'none')
    return rep


# ---------------------------------------------------------------- holding changes back

def _targets(args, rep):
    if '--all' in args:
        return [O + c['path'] for c in rep['changed']] + [O + r['path'] for r in rep['added']] + [O + r['path'] for r in rep['removed']]
    out = []
    for i, a in enumerate(args):
        if a == '--group':
            g = next((g for g in rep['sharedChanges'] if g['id'] == args[i + 1]), None)
            if not g: raise SystemExit(f'no shared change {args[i + 1]} in the report')
            out += [O + p for p in g['paths']]
        elif a.startswith('/') and (i == 0 or args[i - 1] != '--group'):
            out.append(O + a)
    return out


def page_key(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]  # as crawl.key()


def _copy_page(src_base, dst_base, key):
    for ext in ('.html', '.headers.json'):
        s = os.path.join(src_base, 'pages', key + ext)
        if os.path.exists(s):
            os.makedirs(os.path.join(dst_base, 'pages'), exist_ok=True)
            shutil.copy2(s, os.path.join(dst_base, 'pages', key + ext))


def hold(args):
    rep = json.load(open(REPORT_JSON))
    cur = load_current()
    snap = os.path.join(CACHE, cur['previous'])
    prev = json.load(open(os.path.join(snap, 'crawl-index.json')))
    held = load_held()
    kinds = {**{O + c['path']: 'changed' for c in rep['changed']}, **{O + r['path']: 'added' for r in rep['added']},
             **{O + r['path']: 'removed' for r in rep['removed']}}
    done = []
    for u in _targets(args, rep):
        if u in held or u not in kinds:
            continue
        kind = kinds[u]
        req_new = {r: e for r, e in cur['pages'].items() if e.get('final') == u or r == u}
        req_old = {r: e for r, e in prev['pages'].items() if e.get('final') == u}
        _copy_page(CACHE, HELD, page_key(u))  # the refreshed copy, kept for release
        held[u] = {'kind': kind, 'at': now(), 'requests': req_new, 'entry': next((e for e in req_new.values() if e.get('final') == u and 'key' in e), {})}
        for r in req_new:
            cur['pages'].pop(r, None)
        if kind == 'added':
            for r in req_new:
                cur['pages'][r] = {'skipped': 'held: added on the live site, not migrated yet (source_diff.py hold)'}
        else:  # changed or removed: back to the previous crawl's copy
            cur['pages'].update(req_old)
            _copy_page(snap, CACHE, page_key(u))
        done.append(rel(u))
    os.makedirs(HELD, exist_ok=True)
    json.dump(held, open(HELD_INDEX, 'w'), indent=1)
    json.dump(cur, open(INDEX, 'w'))
    print('held', len(done), 'page(s):', ', '.join(done[:20]) + (' …' if len(done) > 20 else ''))
    return done


def release(args):
    held = load_held()
    cur = load_current()
    targets = list(held) if '--all' in args else [O + a for a in args if a.startswith('/')]
    done = []
    for u in targets:
        h = held.pop(u, None)
        if not h:
            continue
        for r in [r for r, e in cur['pages'].items() if e.get('final') == u or r in h['requests']]:
            cur['pages'].pop(r)
        cur['pages'].update(h['requests'])
        _copy_page(HELD, CACHE, page_key(u))
        done.append(rel(u))
    json.dump(held, open(HELD_INDEX, 'w'), indent=1)
    json.dump(cur, open(INDEX, 'w'))
    print('released', len(done), 'page(s); the refreshed copies are back in the cache')


if __name__ == '__main__':
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else 'report'), sys.argv[2:]
    if cmd == 'report':
        report()
    elif cmd in ('hold', 'release', 'apply', 'decline'):
        if cmd == 'hold': hold(args)
        elif cmd == 'release': release(args)
        elif cmd == 'decline': hold(['--all'])
        rep = report()  # re-written so held pages are marked
        if cmd == 'apply':
            if os.path.exists(RUN_STATE):
                st = json.load(open(RUN_STATE))
                for p in rep['suggestedPhases']:
                    if st.setdefault('phases', {}).get(p) == 'done':
                        st['phases'][p] = 'stale'
                json.dump(st, open(RUN_STATE, 'w'), indent=2)
            update_run_state(rep, status='applying')
            print('phases marked stale:', ', '.join(rep['suggestedPhases']) or 'none', '(re-run them in stage order, then Stage 4 and 5)')
        elif cmd == 'decline':
            update_run_state(rep, status='declined', held=[rel(u) for u in load_held()])
        else:
            update_run_state(rep, held=[rel(u) for u in load_held()])
    else:
        raise SystemExit(__doc__)
