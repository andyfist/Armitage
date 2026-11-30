#!/usr/bin/env python3
"""Usage: python3 pipeline/chrome_brief.py <chid> [<chid> ...] [--name NAME] [--add LOT ...] [--max N]

Writes the Chrome pack for an Armitage sale: one combined prompt covering EVERY lot of the
given catalogues (Andy, 27 Nov 2026: "web searches happen in a browser only, not through the
cloud, with eBay seller history open, and all other accounts logged in"). It runs in a Claude
Desktop chat on Andy's PC with Claude in Chrome, on his own signed-in browser.

Everything goes in pipeline/sales/packs/<name>/ (and <name>.zip next to it):
  PROMPT.md      the one prompt Andy starts the chat with (for the main chat: run helpers, post updates)
  HELPER.md      the brief every helper follows: photo and Terapeak shortcuts, rules, what to save
  tools/run.py   bookkeeping for the run: save and check a lot, status line, next chunk, eBay pacing, hand-backs, zip
  index.json     every 5-lot chunk: id, part, helper model, lots
  chunks/*.json  5 lots each: photos, lot page, what the cloud photo scan read, database hints, depth (quick or full)
  left_out.md    lots left out (heavy or bulky, large furniture, whitegoods, vehicles), for Andy to check
PROMPT.md and HELPER.md come from the templates in pipeline/pack_tools/ (rewritten 30 Nov 2026 from the logs of
the first two every-lot runs: Andy asked for "as smart and fast as possible", books and art first, an update
about every ten minutes, and every single lot checked).

Parts, done in this order (each lot is in exactly one):
  A books   every book lot, every title searched                         helper on Opus
  B art     every art lot, every picture priced                          helper on Opus
  C flagged lots the photo scan flagged as possibly worth real money     helper on Opus
  D rest    every other lot: at least one sold search, deeper at $100+   helper on Sonnet
(Andy, 27 Nov 2026: "Opus for art, books, and anything else flagged as potentially high value".)
A Sonnet helper hands a lot back for an Opus helper when it turns out to be worth more.

--add puts left-out lots back in by lot number (Part D, or A/B/C if they qualify).
pipeline/sales/<chid>/parts.json, if present, moves lots between parts by hand: {"A": [364, 523], "B": [95], "C": [12]}.
The title rules miss book and art lots whose titles don't say so ("2 BOXES OF CLASSICAL LITERATURE", "FRAMED PEARS
PRINT"), so read the Part D list by eye each sale and put those lots in parts.json before building.
The results come back as results/<chunk>.json files; pipeline/chrome_import.py takes the folder.
"""
import argparse
import glob
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'pipeline'))
import rules  # noqa: E402

BASE = 'https://armitage.bidsonline.com.au'
CHUNK = 5
HIGH = 5          # rescored strength at which a flagged lot goes to an Opus helper (was 6 until 30 Nov 2026: on Sonnet,
                  # a third of strength-5 lots were handed back to Opus anyway, so they were being done twice)
HIGH_DB = 250     # or a database SOLD median at least this (AUD)
HOT_BID = 50      # a lot already bid to this, or with HOT_BIDS bids, or with a strong or specialist bidder on it, is "hot":
HOT_BIDS = 8      # it is never a quick check, and from Part D it moves to Part C (the lot 233 lesson, 10 Nov 2026)
PHOTO_CAP = {'A': 12}   # a book chunk also stops at this many photos, so a helper never gets several big book boxes at once
PC_DIR = r'C:\Users\Andy\Documents\claude'
TOOLS = os.path.join(ROOT, 'pipeline', 'pack_tools')
# the photo scan was unsure of something: such a lot always gets the full look in Chrome
DOUBT = re.compile(r'unread|illegible|not legible|not visible|not seen|not read|unconfirmed|not confirmed|unknown|unmarked|no mark|'
                   r'attributed|uncertain|unidentified|claimed|said to be|per catalogue|per title', re.I)
PARTS = {
    'A': ('books', 'opus', 'Every book lot. Read every spine and cover; every readable title gets its own search and verdict.'),
    'B': ('art', 'opus', 'Every art lot. Every picture in a group lot gets its own row and its own prices.'),
    'C': ('flagged', 'opus', 'Lots the photo scan flagged as possibly worth real money, best first.'),
    'D': ('everything else', 'sonnet', 'Every other lot, best first: at least one sold search each, the full treatment once a lot looks worth $100 or more.'),
}


def load(path, default):
    return json.load(open(path)) if os.path.exists(path) else default


def num(x):
    try:
        return float(str(x).replace(',', '').replace('$', '').strip())
    except (TypeError, ValueError):
        return None


def median(xs):
    xs = sorted(v for v in (num(x) for x in xs) if v is not None)
    return xs[len(xs) // 2] if xs else None


def sale_lots(chid, add):
    D = os.path.join(ROOT, 'pipeline', 'sales', chid)
    lots = load(os.path.join(D, 'lots.json'), [])
    cat = load(os.path.join(D, 'cat.json'), {})
    obs = {}
    for f in sorted(glob.glob(os.path.join(D, 'obs', '*.json'))):
        obs.update(load(f, {}))
    fr = load(os.path.join(D, 'funnel_result.json'), {})
    rescored = {c['cdid']: c for c in fr.get('candidates', []) if isinstance(c, dict) and c.get('cdid')}
    moved = {str(lot): part for part, ls in load(os.path.join(D, 'parts.json'), {}).items() if part in PARTS for lot in ls}
    bids = load(os.path.join(D, 'bids.json'), {})
    # pipeline/bidders.py flags lots by who is bidding; a typed "interstate" state is often wrong, so only real tags count
    smart = {}
    for x in load(os.path.join(D, 'bidders.json'), {}).get('flagged', []):
        tags = sorted({t for bd in x.get('bidders', []) for t in bd.get('tags', []) if not t.startswith('seen in') and t != 'interstate'})
        if tags:
            smart[x.get('cdid')] = tags
    keep, left = [], []
    for r in lots:
        excluded = r.get('cls') == 'exclude'
        if excluded and r.get('lot') not in add:
            left.append({'chid': chid, 'lot': r.get('lot'), 'cdid': r['cdid'], 'title': r.get('title'), 'why': r.get('cls_reason') or 'excluded'})
            continue
        o = obs.get(str(r['cdid']), {})
        m = load(os.path.join(D, 'market', f"{r['cdid']}.json"), {})
        c = rescored.get(r['cdid'], {})
        strength = num(c.get('strength', o.get('strength') if o.get('verdict') == 'CANDIDATE' else 0)) or 0
        hints = [e for e in m.get('entries', []) if e.get('kind') in ('SOLD', 'UNSOLD', 'ASKING')][:8]
        sold = [e.get('aud_price') for e in m.get('entries', []) if e.get('kind') == 'SOLD' and e.get('aud_price')
                and e.get('same_item') in ('yes', 'close') and not re.search(r'armitage|gowans', (e.get('venue') or '').lower())]
        title, desc = r.get('title') or '', r.get('description') or ''
        if rules.is_priority(title, desc):
            part = 'A'
        elif rules.is_art(title, desc):
            part = 'B'
        elif (o.get('verdict') == 'CANDIDATE' and strength >= HIGH) or (median(sold) or 0) >= HIGH_DB:
            part = 'C'
        else:
            part = 'D'
        part = moved.get(str(r.get('lot')), part)
        b = bids.get(str(r['cdid'])) or {}
        bid, nbids = num(b.get('current_bid')) or 0, num(b.get('bid_count')) or 0
        hot = bid >= HOT_BID or nbids >= HOT_BIDS or r['cdid'] in smart
        if hot and part == 'D':
            part = 'C'
        bidding = None
        if nbids:
            bidding = f"${bid:,.0f} with {nbids:.0f} bid{'s' if nbids != 1 else ''} when packed ({b.get('checked') or 'time unknown'})"
            if r['cdid'] in smart:
                bidding += '; a bidder on it is tagged: ' + ', '.join(smart[r['cdid']])
        # quick = the scan was confident this is an ordinary low-value lot: one look, one sold search (Part D only).
        # Of 793 such lots in the two 27-28 Nov runs, 10 ended with a max of $50 or more, and in every one the scan's
        # identification was right: the sold search found the value, not a second look at the photos.
        scan_text = ' '.join(str(o.get(k) or '') for k in ('identification', 'findings', 'marks_read'))
        quick = (part == 'D' and not hot and o.get('verdict') == 'SKIP' and (num(o.get('strength')) or 0) <= 2
                 and r.get('cls') != 'always_look' and not DOUBT.search(scan_text))
        n, pid = r.get('photo_count') or 0, r.get('photo_id')
        keep.append({
            'chid': chid, 'cdid': r['cdid'], 'lot': r.get('lot'), 'part': part, 'model': PARTS[part][1],
            'depth': 'quick' if quick else 'full',
            'title': title, 'catalogue': desc[:700], 'closes': r.get('close'),
            'estimate': b.get('estimate') or None, 'bid_when_packed': b.get('current_bid') or None,
            'bidding': bidding, 'hot': hot,
            'lot_page': f"{BASE}/catalogue_detail.aspx?cdid={r['cdid']}&chid={chid}&category=ALL&style=group",
            'photos': [f"{BASE}/images/products/{pid}_{i}.jpg" for i in range(1, n + 1)] if pid and n else [],
            'cloud_scan': {k: o.get(k) for k in ('identification', 'findings', 'marks_read', 'condition', 'verdict', 'strength',
                                                 'reason', 'search_terms', 'product') if o.get(k)} or 'no photo scan for this lot',
            'rescore': {'strength': c.get('strength'), 'note': c.get('rescore_note')} if c.get('rescore_note') else None,
            'database_hints': [{k: e.get(k) for k in ('kind', 'aud_price', 'date', 'venue', 'url', 'same_item', 'note')} for e in hints],
            'cloud_identification': m.get('identification') or None,
            'chrome_hint': m.get('chrome_hint') or None,
            'viewing_check': m.get('viewing_check') or None,
            '_strength': strength,
        })
    return keep, left, cat


def chunks_of(group, part):
    """Up to CHUNK lots each; a book chunk also closes once it holds PHOTO_CAP photos."""
    cap, out, cur, photos = PHOTO_CAP.get(part), [], [], 0
    for x in group:
        n = len(x.get('photos') or [])
        if cur and (len(cur) >= CHUNK or (cap and photos + n > cap)):
            out.append(cur)
            cur, photos = [], 0
        cur.append(x)
        photos += n
    return out + ([cur] if cur else [])


def fill(template, name, cats, index, counts, left_n, results_dir):
    """PROMPT.md and HELPER.md from the templates in pipeline/pack_tools/ (plain @@NAME@@ markers, as the
    helper brief is full of JavaScript braces)."""
    closes = sorted({c.get('close_first') or '' for c in cats if c.get('close_first')})
    lasts = sorted({c.get('close_last') or '' for c in cats if c.get('close_last')})
    text = open(os.path.join(TOOLS, template)).read()
    for k, v in {'NAME': name, 'RESULTS': results_dir, 'PCDIR': PC_DIR, 'TOTAL': sum(counts.values()), 'NCHUNKS': len(index),
                 'A': counts['A'], 'B': counts['B'], 'C': counts['C'], 'D': counts['D'], 'LEFT': left_n,
                 'CATS': 'Catalogues: ' + '; '.join(f"{c.get('name')} (lots {c.get('lot_min')} to {c.get('lot_max')})" for c in cats),
                 'CLOSE_FIRST': closes[0] if closes else '?', 'CLOSE_LAST': lasts[-1] if lasts else '?'}.items():
        text = text.replace(f'@@{k}@@', str(v))
    return text


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('chids', nargs='+')
    ap.add_argument('--name', help='pack name (default armitage_<chids joined by _>)')
    ap.add_argument('--add', type=int, nargs='*', default=[], help='left-out lot numbers to put back in')
    ap.add_argument('--max', type=int, default=0, help='limit the number of lots (0 = all), for testing')
    args = ap.parse_args()
    name = args.name or 'armitage_' + '_'.join(args.chids)
    results_dir = f'results_{name}'
    lots, left, cats = [], [], []
    for chid in args.chids:
        k, l, c = sale_lots(chid, set(args.add))
        lots += k
        left += l
        cats.append(c)
    order = {'A': 0, 'B': 1, 'C': 2, 'D': 3}
    lots.sort(key=lambda x: (order[x['part']], -(x['_strength'] or 0), x['lot'] or 0))
    if args.max:
        lots = lots[:args.max]
    P = os.path.join(ROOT, 'pipeline', 'sales', 'packs', name)
    if os.path.exists(P):
        shutil.rmtree(P)
    os.makedirs(os.path.join(P, 'chunks'))
    index, counts = [], {k: 0 for k in PARTS}
    for part in PARTS:
        group = [x for x in lots if x['part'] == part]
        counts[part] = len(group)
        for n, members in enumerate(chunks_of(group, part), 1):
            cid = f'{part}{n:03d}'
            chunk = [{k: v for k, v in x.items() if not k.startswith('_')} | {'chunk': cid} for x in members]
            json.dump(chunk, open(os.path.join(P, 'chunks', f'{cid}.json'), 'w'), indent=1)
            index.append({'chunk': cid, 'part': f'{part} ({PARTS[part][0]})', 'model': PARTS[part][1], 'file': f'chunks/{cid}.json',
                          'results': f'{results_dir}/{cid}.json',
                          'lots': [f"{x['lot']} {x['title'][:50]}" for x in members]})
    json.dump(index, open(os.path.join(P, 'index.json'), 'w'), indent=1)
    for template in ('PROMPT.md', 'HELPER.md'):
        open(os.path.join(P, template), 'w').write(fill(template, name, cats, index, counts, len(left), results_dir))
    os.makedirs(os.path.join(P, 'tools'))
    shutil.copy(os.path.join(TOOLS, 'run.py'), os.path.join(P, 'tools', 'run.py'))
    lo = [f'# Left out of the Chrome check: Armitage {name}', '',
          'Heavy or bulky lots, large furniture, whitegoods and vehicles (Andy, 21 Oct and 7 Nov 2026). '
          'To put one back, say "add lot <n> to the Chrome pack" in the Auction scans project.', '',
          '| Lot | Title | Why |', '|---|---|---|']
    lo += [f"| {x['lot']} | {(x['title'] or '').replace('|', '/')} | {x['why']} |" for x in sorted(left, key=lambda x: x['lot'] or 0)]
    open(os.path.join(P, 'left_out.md'), 'w').write('\n'.join(lo) + '\n')
    z = shutil.make_archive(P, 'zip', P, '.')  # unzips in place: PROMPT.md, HELPER.md, index.json, left_out.md, chunks/, tools/
    # the text under the note in the "Chrome pack ready" email (pipeline/stage.py --body), one per catalogue
    email = [f"The Chrome pack covers every lot: {sum(counts.values())} lots in {len(index)} chunks of up to 5 "
             f"(books {counts['A']}, art {counts['B']}, flagged {counts['C']}, everything else {counts['D']}). "
             f"{len(left)} heavy or bulky lots are left out; the list is in left_out.md, and any of them can be put back.", '',
             f"To run it: on your PC, open Claude Desktop with Claude in Chrome on, pick Opus, start a new chat, attach "
             f"{name}.zip and say \"Unzip this and run PROMPT.md\". Books and art are done first and it posts an update about "
             f"every ten minutes. It can run all night; stopping and restarting is fine, saved lots are never redone. Run only "
             f"one of these at a time: two at once set off eBay's bot check.", '',
             f"If the pack is not on your PC yet, say \"put the Armitage Chrome pack on my PC\" in the Auction scans project. "
             f"It is also at https://github.com/andyfist/armitage/tree/main/pipeline/sales/packs/{name}"]
    for chid in args.chids:
        open(os.path.join(ROOT, 'pipeline', 'sales', chid, 'chrome_email.txt'), 'w').write('\n'.join(email) + '\n')
    print(json.dumps({'pack': P, 'zip': z, 'lots': sum(counts.values()), 'chunks': len(index), 'parts': counts, 'left_out': len(left),
                      'quick': len([x for x in lots if x.get('depth') == 'quick']), 'hot': len([x for x in lots if x.get('hot')])}))


if __name__ == '__main__':
    sys.exit(main())
