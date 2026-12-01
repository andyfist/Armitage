#!/usr/bin/env python3
"""Bookkeeping for the Chrome price check. Lives in <pack>/tools/run.py; needs only python3.

Main chat:
  python3 tools/run.py status            numbers, speed, finish estimate, new finds; says when the 10-minute update is due
  python3 tools/run.py wait [SECONDS]    wait until a helper finishes a chunk or the next update is due (default 100 s)
  python3 tools/run.py next [N]          the next N chunks to start, in the right order (default 3)
  python3 tools/run.py start CHUNK       note that a helper has just been started on CHUNK
  python3 tools/run.py stopped CHUNK     its helper ended with lots unsaved: offer the chunk again
  python3 tools/run.py reset             after a restart: forget which chunks the last run's helpers had started
  python3 tools/run.py handbacks [--all] build hand-back chunks (E001...) from lots a helper flagged "escalate"
  python3 tools/run.py check [CHUNK]     re-check saved results (one chunk, or all)
  python3 tools/run.py summary A|B|C|D   plain-text summary of one finished part (books, art, ...)
  python3 tools/run.py note "text"       add a line to the run log
  python3 tools/run.py finish            write SUMMARY.csv and zip the results folder (safe to run at any time)

Helpers:
  python3 tools/run.py ebay CHUNK        run before EVERY eBay or Terapeak page load: waits its turn, prints GO or PAUSED
  python3 tools/run.py botcheck CHUNK    eBay showed "Pardon our interruption": pauses eBay for every helper for 10 minutes
  python3 tools/run.py save CHUNK <<'LOTJSON'
  { ...one finished lot... }
  LOTJSON                                checks the lot and saves it into the chunk's results file
"""
import csv
import datetime
import glob
import json
import os
import re
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PACK = os.path.dirname(HERE)
INDEX = json.load(open(os.path.join(PACK, 'index.json')))
RES_NAME = INDEX[0]['results'].split('/')[0]
RES = os.path.join(PACK, RES_NAME)
PROGRESS = os.path.join(RES, 'progress.txt')
STARTED = os.path.join(RES, 'started.txt')
SEEN = os.path.join(RES, 'finds_reported.txt')
MILE = os.path.join(RES, 'milestones.txt')
UPDATED = os.path.join(RES, 'last_update.txt')
ANNOUNCED = os.path.join(RES, 'announced.txt')
EBAY = os.path.join(RES, 'ebay.state')
LOCK = os.path.join(RES, 'ebay.lock')
GATELOG = os.path.join(RES, 'ebay_calls.txt')   # one line per eBay page a helper was cleared to load
ORDER = {'A': 0, 'B': 1, 'C': 2, 'E': 3, 'D': 4}      # books, art, flagged, hand-backs, then the rest
NAMES = {'A': 'books', 'B': 'art', 'C': 'flagged', 'D': 'the rest', 'E': 'hand-backs'}
QUIET_MIN = {'A': 60, 'B': 60}   # minutes with no save and no eBay page before a started chunk is called quiet
QUIET_DEFAULT = 40               # (book and art lots can take a long time each, so they get longer)
UPDATE_MIN = 10       # minutes between updates to Andy
STRONG = ('opus', 'fable')       # a result from one of these models is final: it is never handed back
WEIGHT = {'A': 3.0, 'B': 2.0, 'C': 1.5, 'E': 1.5}   # rough time a lot takes against an ordinary lot (1.0); quick lots 0.4
GAP = 6.0             # seconds between eBay page loads across ALL helpers
OWN_GAP = 10.0        # and between two loads by the same helper
PAUSE_MIN = 10        # eBay pause after a bot check
SEARCH_PAGE = re.compile(r'/sch/|sh/research|google\.[a-z.]+/search|bing\.com/search|SearchResults|[?&]_nkw=|past-auctions/q-', re.I)
DATE = re.compile(r'^\d{4}(-\d{2}(-\d{2})?)?$')


def now():
    return time.time()


def stamp(t=None):
    return datetime.datetime.fromtimestamp(t or now(), datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def unstamp(s):
    try:
        return datetime.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def hobart_dt(t=None):
    d = datetime.datetime.fromtimestamp(t or now(), datetime.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return d.astimezone(ZoneInfo('Australia/Hobart'))
    except Exception:
        return d + datetime.timedelta(hours=11 if d.month >= 10 or d.month <= 3 else 10)


def hobart(t=None):
    """Clock time in Hobart, such as 9:42pm."""
    return hobart_dt(t).strftime('%I:%M%p').lstrip('0').lower()


def hobart_about(t):
    """A finish estimate: rounded to 15 minutes, with the day when it is not today."""
    d = hobart_dt(round(t / 900.0) * 900)
    day = '' if d.date() == hobart_dt().date() else ' ' + d.strftime('%a')
    return d.strftime('%I:%M%p').lstrip('0').lower().replace(':00', '') + day


def num(x):
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    m = re.fullmatch(r'\s*(?:A?\$)?\s*(\d[\d,]*(?:\.\d+)?)\s*', str(x or ''))
    return float(m.group(1).replace(',', '')) if m else None


def load(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def lines(path):
    try:
        return [l.rstrip('\n') for l in open(path, encoding='utf-8', errors='replace') if l.strip()]
    except OSError:
        return []


def append(path, text):
    os.makedirs(RES, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as f:
        f.write(text.rstrip('\n') + '\n')


def chunk_ids():
    ids = [c['chunk'] for c in INDEX]
    extra = sorted(os.path.basename(f)[:-5] for f in glob.glob(os.path.join(PACK, 'chunks', 'E*.json')))
    ids += [e for e in extra if e not in ids]
    return sorted(ids, key=lambda c: (ORDER.get(c[0], 9), c))


def chunk_lots(cid):
    return load(os.path.join(PACK, 'chunks', f'{cid}.json'), [])


def model_for(cid):
    for c in INDEX:
        if c['chunk'] == cid:
            return c.get('model') or 'opus'
    return 'opus'


def saved(cid):
    got = load(os.path.join(RES, f'{cid}.json'), [])
    if isinstance(got, dict):
        got = got.get('lots') or got.get('results') or [got]
    return [r for r in got if isinstance(r, dict)]


def truthy(v):
    return v is True or str(v).strip().lower() in ('true', 'yes', 'y', '1')


def sold_rows(r):
    out = []
    for e in r.get('entries') or []:
        if isinstance(e, dict) and str(e.get('kind') or '').strip().upper() == 'SOLD':
            out.append(e)
    return out


def same(e):
    s = str(e.get('same_item') or '').strip().lower()
    return s.startswith('yes') or s.startswith('close')


def floor5(x):
    return max(0, int(x // 5) * 5)


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def validate(r, lots, cid):
    """Returns (errors, warnings). Fills in chid, cdid, chunk and title from the pack."""
    errs, warns = [], []
    key = str(r.get('lot')).strip()
    if key not in lots:
        return [f"lot {r.get('lot')!r} is not in chunk {cid} (its lots: {', '.join(lots)})"], warns
    src = lots[key]
    r.update({'chid': src.get('chid'), 'cdid': src.get('cdid'), 'lot': src.get('lot'), 'chunk': cid})
    r.setdefault('title', src.get('title'))
    r.setdefault('model_used', src.get('model') or model_for(cid))
    cannot = str(r.get('cannot') or '').strip()
    if cannot and len(cannot) < 15:
        errs.append('"cannot": say in a full sentence why this lot could not be done properly')
    nph = len(src.get('photos') or [])
    ps = r.get('photos_seen')
    ps = len(ps) if isinstance(ps, list) else num(ps)
    if nph and not cannot and (ps is None or ps < 1):
        errs.append(f'photos_seen: give the number of photos you looked at (this lot has {nph}); look before you search')
    elif nph and ps is not None and ps < nph:
        warns.append(f'you looked at {int(ps)} of {nph} photos')
    if len(str(r.get('identification') or '').strip()) < 15:
        errs.append('identification: say what the lot is, from the photos')
    st = r.get('searches_tried')
    if isinstance(st, (list, tuple)):          # the importer wants one piece of text
        st = r['searches_tried'] = ' ; '.join(str(x) if not isinstance(x, dict) else json.dumps(x, ensure_ascii=False) for x in st)
    elif st is not None and not isinstance(st, str):
        st = r['searches_tried'] = json.dumps(st, ensure_ascii=False)
    if not cannot and not str(st or '').strip():
        errs.append('searches_tried: list the searches you ran (site and words), even when they found nothing')
    ents = r.get('entries')
    if ents is None:
        ents = r['entries'] = []
    if not isinstance(ents, list):
        errs.append('entries: must be a list (use [] when there are no prices)')
        ents = []
    for i, e in enumerate(ents, 1):
        if not isinstance(e, dict):
            errs.append(f'entries[{i}]: must be an object')
            continue
        kind = str(e.get('kind') or '').strip().upper()
        e['kind'] = kind
        if not kind:
            errs.append(f'entries[{i}]: no "kind" (SOLD, SOLD-UNLINKED, ASKING, UNSOLD, PAID LOCALLY, MELT)')
        ap = num(e.get('aud_price'))
        if ap is not None:                     # always a plain number, so the importer can add it up
            e['aud_price'] = int(ap) if ap == int(ap) else ap
        elif e.get('aud_price') not in (None, ''):
            if kind != 'SOLD':
                e.setdefault('price', str(e.get('aud_price')))
                e['aud_price'] = None
        if kind != 'SOLD':
            continue
        what = str(e.get('note') or e.get('venue') or '')[:40]
        url = str(e.get('url') or '')
        if num(e.get('aud_price')) is None or num(e.get('aud_price')) <= 0:
            errs.append(f'entries[{i}] ({what}): SOLD needs aud_price as a number')
        if not DATE.match(str(e.get('date') or '').strip()):
            errs.append(f'entries[{i}] ({what}): SOLD needs date as YYYY-MM-DD (or YYYY-MM); no date means relabel it ASKING or SOLD-UNLINKED')
        if not url.lower().startswith('http'):
            errs.append(f'entries[{i}] ({what}): SOLD needs the link to that one listing or lot page (eBay: https://www.ebay.com.au/itm/<item id>); with no link call it SOLD-UNLINKED')
        elif SEARCH_PAGE.search(url):
            errs.append(f'entries[{i}] ({what}): the link is a search-results page; give the single listing or lot page, or call it SOLD-UNLINKED')
        if not str(e.get('same_item') or '').strip():
            errs.append(f'entries[{i}] ({what}): same_item must be yes, close or category guide')
    mx = num(r.get('max_hammer'))
    if mx is None:
        errs.append('max_hammer: one number (0 when no max); put any "X if..., Y if..." wording in max_note')
    else:
        r['max_hammer'] = int(mx) if mx == int(mx) else mx
        good = sorted(num(e.get('aud_price')) for e in sold_rows(r) if same(e) and num(e.get('aud_price')))
        if mx > 0 and not good:
            errs.append('max_hammer is above 0 but there is no dated, linked SOLD of the same item (same_item yes or close); set it to 0 and put your working figure in max_note')
        elif mx > 0:
            med = median(good)
            m200, m100 = floor5((med * 0.85 - 200) / 1.22), floor5((med * 0.85 - 100) / 1.22)
            if mx > m100 + 5:
                warns.append(f'max_hammer {mx:g} is above the rule on your SOLD median A${med:g} (gives {m200} at $200 profit, {m100} for an easy flip). '
                             'Fine only if the lot is several items added together and doubts says so')
    part = str(src.get('part') or cid[0])[:1]
    if part in ('A', 'B') and not cannot:
        ts = r.get('titles')
        if not isinstance(ts, list) or not ts or not all(isinstance(t, dict) and str(t.get('title') or '').strip() and str(t.get('verdict') or '').strip() for t in ts):
            errs.append('titles: book and art lots need one row per book title or artwork, each with "title" and "verdict"')
    if part == 'B' and not cannot:
        ri = r.get('reverse_image')
        if not isinstance(ri, list) or not ri or not all(isinstance(x, dict) and str(x.get('engine') or '').strip() and str(x.get('kind') or '').strip() for x in ri):
            errs.append('reverse_image: every art lot needs a reverse image search of its front photo (Google Lens, then Bing, then Yandex); '
                        'one row per match with "engine", "match", "kind" and "url", or one row with "kind": "failed" saying why every engine failed')
    if not str(r.get('resale_estimate') or '').strip():
        errs.append('resale_estimate: give a figure or range in A$ (or "under A$50")')
    r['escalate'] = truthy(r.get('escalate'))
    if r['escalate'] and not str(r.get('escalate_why') or '').strip():
        errs.append('escalate_why: say why this lot needs the stronger helper')
    return errs, warns


def progress_line(r, cid):
    sold = sorted(num(e.get('aud_price')) for e in sold_rows(r) if num(e.get('aud_price')))
    rng = f"{len(sold)} SOLD A${sold[0]:g}-{sold[-1]:g}" if sold else 'no SOLD'
    bits = [f"{stamp()} {cid} lot {r.get('lot')} done: {str(r.get('identification'))[:70]}", rng,
            f"resale {str(r.get('resale_estimate'))[:40]}", f"max {r.get('max_hammer')}"]
    if r.get('escalate'):
        bits.append('ESCALATE')
    if r.get('cannot'):
        bits.append('CANNOT')
    return ' | '.join(bits).replace('\n', ' ')


def cmd_save(args):
    if not args:
        sys.exit('usage: python3 tools/run.py save CHUNK  (the lot JSON on standard input)')
    cid = args[0]
    lots = {str(x.get('lot')): x for x in chunk_lots(cid)}
    if not lots:
        sys.exit(f'NOT SAVED: there is no chunk file chunks/{cid}.json')
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError as e:
        sys.exit(f'NOT SAVED: the lot JSON does not parse ({e}). Fix it and run save again.')
    items = data if isinstance(data, list) else [data]
    os.makedirs(RES, exist_ok=True)
    out, bad = saved(cid), 0
    # Andy (27 Nov 2026): every lot gets at least one sold search. On 30 Nov 428 lots were saved with no search at all,
    # so a lot is only saved when this chunk has been cleared for an eBay page since its previous save.
    last = max([unstamp(str(o.get('saved_at') or '')) or 0 for o in out] + [0])
    calls = [l.split() for l in lines(GATELOG)]
    credit = sum(1 for c in calls if len(c) >= 2 and c[1] == cid and (unstamp(c[0]) or 0) > last)
    for r in items:
        if not isinstance(r, dict):
            bad += 1
            print('NOT SAVED: each lot must be a JSON object')
            continue
        errs, warns = validate(r, lots, cid)
        if not str(r.get('cannot') or '').strip():
            st = str(r.get('searches_tried') or '').strip().lower()
            if re.match(r'(none|no search|no price search|n/?a\b|cloud scan)', st):
                errs.append('searches_tried says no search was made: every lot needs at least one sold search (Terapeak), however cheap it looks')
            elif credit < 1:
                errs.append(f'no eBay search was made for this lot: run "python3 tools/run.py ebay {cid}", search Terapeak for it, then save')
            else:
                credit -= 1
        if errs:
            bad += 1
            print(f"NOT SAVED lot {r.get('lot')}: fix these and save again")
            for e in errs:
                print('  - ' + e)
            continue
        r['saved_at'] = stamp()
        out = [o for o in out if str(o.get('lot')) != str(r.get('lot'))] + [r]
        tmp = os.path.join(RES, f'{cid}.json.tmp')
        json.dump(out, open(tmp, 'w', encoding='utf-8'), indent=1, ensure_ascii=False)
        os.replace(tmp, os.path.join(RES, f'{cid}.json'))
        append(PROGRESS, progress_line(r, cid))
        have = {str(o.get('lot')) for o in out}
        left = [k for k in lots if k not in have]
        print(f"SAVED lot {r.get('lot')} ({len(lots) - len(left)} of {len(lots)} lots in {cid} done)" + ('' if left else f'. CHUNK {cid} COMPLETE'))
        for w in warns:
            print('  note: ' + w)
        if left:
            print('  still to do: ' + ', '.join(left))
    sys.exit(1 if bad else 0)


def all_results():
    """Final result per lot: a hand-back (E chunk) result replaces the first pass."""
    first, final = {}, {}
    for cid in chunk_ids():
        for r in saved(cid):
            k = (str(r.get('chid')), str(r.get('lot')))
            if cid.startswith('E'):
                final[k] = r
            else:
                first[k] = r
    return first, {**first, **final}


def started_map():
    """Chunk -> time a helper was last started on it. RESET clears everything; STOPPED clears one chunk."""
    m = {}
    for l in lines(STARTED):
        p = l.split()
        if len(p) < 2 or not unstamp(p[0]):
            continue
        if p[1] == 'RESET':
            m = {}
        elif len(p) >= 3 and p[2] == 'STOPPED':
            m.pop(p[1], None)
        else:
            m[p[1]] = unstamp(p[0])
    return m


def last_saves():
    """Chunk -> time of its latest saved lot, from the run log."""
    m = {}
    for l in lines(PROGRESS):
        p = l.split()
        if len(p) >= 4 and p[2] == 'lot' and ' done: ' in l and unstamp(p[0]):
            m[p[1]] = max(unstamp(p[0]), m.get(p[1], 0))
    return m


def chunk_state():
    """todo: nobody on it. running: a helper was started and is active. quiet: started, but no save and no eBay page
    for a long time (its helper has probably ended). done: every lot saved."""
    st, started, saves, t = [], started_map(), last_saves(), now()
    gate = load(EBAY, {}).get('per') or {}
    for cid in chunk_ids():
        lots = [str(x.get('lot')) for x in chunk_lots(cid)]
        have = {str(r.get('lot')) for r in saved(cid)}
        done = [l for l in lots if l in have]
        age = quiet = None
        if cid in started:
            age = (t - started[cid]) / 60
            quiet = (t - max(started[cid], saves.get(cid, 0), min(t, num(gate.get(cid)) or 0))) / 60
        state = ('done' if lots and len(done) == len(lots) else 'todo' if age is None
                 else 'quiet' if quiet >= QUIET_MIN.get(cid[0], QUIET_DEFAULT) else 'running')
        st.append({'chunk': cid, 'part': cid[0], 'lots': lots, 'done': done, 'state': state, 'age': age, 'quiet': quiet})
    return st


def pending_handbacks():
    in_e = {(str(x.get('chid')), str(x.get('lot'))) for f in glob.glob(os.path.join(PACK, 'chunks', 'E*.json')) for x in load(f, [])}
    first, _ = all_results()
    return [r for k, r in first.items() if r.get('escalate') and k not in in_e
            and not any(m in str(r.get('model_used') or '').lower() for m in STRONG)]


def cmd_next(args):
    n = int(args[0]) if args and args[0].isdigit() else 3
    st = chunk_state()
    todo = [c for c in st if c['state'] == 'todo']
    quiet = [c for c in st if c['state'] == 'quiet']
    run = [c['chunk'] for c in st if c['state'] == 'running']
    for c in quiet:
        print(f"{c['chunk']} was started {c['age']:.0f} min ago and has been quiet for {c['quiet']:.0f} min "
              f"({len(c['done'])} of {len(c['lots'])} lots saved). If its helper has ended, run: python3 tools/run.py stopped {c['chunk']}")
    if not todo:
        print('Nothing left to start.' + (f" Still running: {', '.join(run)}." if run else '' if quiet else
                                           ' Every chunk is done: run handbacks --all, then check, then finish.'))
        return
    for c in todo[:n]:
        extra = f"; lots already saved: {', '.join(c['done'])}; do only the rest" if c['done'] else ''
        print(f"{c['chunk']}  model {model_for(c['chunk'])}  chunk file chunks/{c['chunk']}.json  ({NAMES.get(c['part'], '')}{extra})")
    print('After starting each helper run: python3 tools/run.py start <CHUNK>' + (f"   (running now: {', '.join(run)})" if run else ''))


def cmd_start(args):
    for cid in args:
        if not chunk_lots(cid):
            print(f'there is no chunk {cid}')
            continue
        append(STARTED, f'{stamp()} {cid}')
        print(f'noted: helper started on {cid}')


def cmd_stopped(args):
    """A helper ended without finishing its chunk: offer the chunk again."""
    for cid in args:
        append(STARTED, f'{stamp()} {cid} STOPPED')
    print('noted: ' + ' '.join(args) + ' will be offered again by next (only its unsaved lots need doing)')


def cmd_reset(args):
    """After a restart of the whole chat: no helper from the last run is still alive."""
    append(STARTED, f'{stamp()} RESET')
    done = [c['chunk'] for c in chunk_state() if c['state'] == 'done']
    if done:
        append(ANNOUNCED, '\n'.join(done))
    print(f'reset: {len(done)} chunks are already complete; every other chunk will be offered by next.')


def cmd_note(args):
    append(PROGRESS, f"{stamp()} NOTE {' '.join(args)}")
    append(os.path.join(RES, 'PROGRESS.md'), f"- {hobart()} {' '.join(args)}")
    print('noted')


def with_lock(fn):
    os.makedirs(RES, exist_ok=True)
    t0 = now()
    while True:
        try:
            os.mkdir(LOCK)
            break
        except FileExistsError:
            if now() - t0 > 20:          # a crashed helper left the lock behind
                try:
                    os.rmdir(LOCK)
                except OSError:
                    pass
            time.sleep(0.1)
    try:
        return fn()
    finally:
        try:
            os.rmdir(LOCK)
        except OSError:
            pass


def ebay_state():
    s = load(EBAY, {})
    s.setdefault('last', 0)
    s.setdefault('per', {})
    s.setdefault('pause_until', 0)
    s.setdefault('gap', GAP)
    s.setdefault('gap_set', 0)
    s.setdefault('checks', [])
    if s['gap'] > GAP and now() - s['gap_set'] > 3600:      # an hour with no bot check: back to normal speed
        s['gap'] = GAP
    return s


def cmd_ebay(args):
    who = args[0] if args else 'main'

    def reserve():
        s = ebay_state()
        t = now()
        if s['pause_until'] > t:
            return ('PAUSED', s['pause_until'])
        slot = max(t, s['last'] + s['gap'], s['per'].get(who, 0) + OWN_GAP)
        s['last'] = slot
        s['per'][who] = slot
        json.dump(s, open(EBAY, 'w'))
        return ('GO', slot)
    kind, t = with_lock(reserve)
    if kind == 'PAUSED':
        mins = max(1, int((t - now()) / 60 + 0.99))
        print(f'PAUSED: eBay had a bot check. No eBay or Terapeak pages until {hobart(t)} (about {mins} min). '
              'Carry on with photos, identification, Google and auction-house sites; come back to the eBay searches after that.')
        return
    time.sleep(max(0, t - now()))
    append(GATELOG, f'{stamp()} {who}')
    print('GO: load one eBay or Terapeak page now.')


def cmd_botcheck(args):
    who = args[0] if args else 'main'

    def mark():
        s = ebay_state()
        t = now()
        if s['pause_until'] - t > (PAUSE_MIN - 2) * 60:     # the same bot check seen by a second helper
            return s
        s['checks'] = [c for c in s['checks'] if t - c < 3600] + [t]
        s['pause_until'] = t + PAUSE_MIN * 60 * (2 if len(s['checks']) >= 3 else 1)
        s['gap'] = min(20.0, max(s['gap'], GAP) * 1.5)
        s['gap_set'] = t
        json.dump(s, open(EBAY, 'w'))
        append(PROGRESS, f"{stamp()} EBAY BOT CHECK seen by {who}; eBay paused until {hobart(s['pause_until'])}, gap now {s['gap']:.0f}s")
        return s
    s = with_lock(mark)
    print(f"Noted. eBay and Terapeak are paused for every helper until {hobart(s['pause_until'])}. Use other sites until then; run 'ebay' again before the next eBay page.")


def short(text, n):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= n else text[:n].rsplit(' ', 1)[0].rstrip(' ,;:.') + '...'


def fmt_find(r):
    sold = sorted(num(e.get('aud_price')) for e in sold_rows(r) if same(e) and num(e.get('aud_price')))
    rng = '' if not sold else f", 1 sale ${sold[0]:,.0f}" if len(sold) == 1 else f", {len(sold)} sales ${sold[0]:,.0f}-{sold[-1]:,.0f}"
    return f"lot {r.get('lot')} {short(r.get('identification'), 60).rstrip(' ,;.')}{rng}, max ${num(r.get('max_hammer')) or 0:,.0f}"


def lot_weights():
    w = {}
    for cid in chunk_ids():
        for x in chunk_lots(cid):
            w[(cid, str(x.get('lot')))] = WEIGHT.get(cid[0]) or (0.4 if x.get('depth') == 'quick' else 1.0)
    return w


def since_update():
    ls = [unstamp(l.split()[0]) for l in lines(UPDATED)]
    ls = [x for x in ls if x]
    return now() - ls[-1] if ls else None


def cmd_wait(args):
    """Blocks until a helper completes a chunk or the next update is due, at most SECONDS (default 100)."""
    limit = float(args[0]) if args else 100.0
    t0 = now()
    while True:
        st = chunk_state()
        told = set(lines(ANNOUNCED))
        fresh = [c['chunk'] for c in st if c['state'] == 'done' and c['chunk'] not in told]
        run = [c['chunk'] for c in st if c['state'] == 'running']
        tail = f" Running now: {', '.join(run) or 'none'}."
        since = since_update()
        if fresh:
            append(ANNOUNCED, '\n'.join(fresh))
            print(f"CHUNK COMPLETE: {', '.join(fresh)}. Read that helper's last message, then run next and start the next chunk." + tail)
            if since is None or since >= (UPDATE_MIN - 3) * 60:
                print('An update is due as well: run status and post it.')
            return
        if since is None or since >= (UPDATE_MIN - 0.5) * 60:
            print('UPDATE DUE: run status and post the update to Andy.' + tail)
            return
        if now() - t0 >= limit:
            print(f'Nothing new in {limit:.0f} s (last update {since / 60:.0f} min ago).' + tail + ' Run wait again.')
            return
        time.sleep(5)


def cmd_status(args):
    st = chunk_state()
    first, final = all_results()
    tot, done = {}, {}
    for c in st:
        if c['part'] == 'E':
            continue
        tot[c['part']] = tot.get(c['part'], 0) + len(c['lots'])
        done[c['part']] = done.get(c['part'], 0) + len(c['done'])
    T, D = sum(tot.values()), sum(done.values())
    e_lots = sum(len(c['lots']) for c in st if c['part'] == 'E')
    e_done = sum(len(c['done']) for c in st if c['part'] == 'E')
    pend = pending_handbacks()
    # speed over the last hour; the finish time allows for books and art taking longer per lot than the rest
    ev = {}
    for l in lines(PROGRESS):
        q = l.split()
        if len(q) >= 4 and q[2] == 'lot' and ' done: ' in l and unstamp(q[0]):
            ev[(q[1], q[3])] = unstamp(q[0])
    rate = eta = None
    if ev:
        t = now()
        begun = min(list(started_map().values()) + list(ev.values()))
        window = min(3600.0, max(300.0, t - begun))
        w = lot_weights()
        recent = [k for k, ts in ev.items() if t - ts <= window]
        units = sum(w.get(k, 1.0) for k in recent)
        done_keys = {(c['chunk'], l) for c in st for l in c['done']}
        left = sum(v for k, v in w.items() if k not in done_keys) + WEIGHT['E'] * len(pend)
        if recent:
            rate = len(recent) * 3600.0 / window
        if len(recent) >= 8 and t - begun >= 900 and units > 0 and left > 0:
            eta = t + left * window / units
    seen = set(lines(SEEN))
    finds = sorted((r for r in final.values() if (num(r.get('max_hammer')) or 0) > 0), key=lambda r: -(num(r.get('max_hammer')) or 0))
    new = [r for r in finds if f"{r.get('chid')}:{r.get('lot')}" not in seen]
    parts = ', '.join(f"{NAMES[p]} {done.get(p, 0)}/{tot[p]}" for p in 'ABCD' if p in tot)
    line = f"{hobart()}: {D} of {T} lots done ({parts})."
    if rate:
        line += f" About {rate:.0f} lots an hour" + (f", on course to finish about {hobart_about(eta)}." if eta else ' so far; too early for a finish time.')
    if e_lots or pend:
        line += f" Hand-backs to the stronger helper: {e_done} done, {e_lots - e_done + len(pend)} waiting."
    if new:
        line += ' New: ' + '; '.join(fmt_find(r) for r in new[:4]) + ('.' if len(new) <= 4 else f'; and {len(new) - 4} more.')
    elif D:
        line += ' No new lots with a max since the last update.'
    since = since_update()
    due = since is None or since >= (UPDATE_MIN - 3) * 60 or '--post' in args
    if due:
        append(UPDATED, stamp())
        print('POST THIS UPDATE TO ANDY NOW (add a few words on what is running if useful):')
    else:
        print(f'No update due yet (the last one was {since / 60:.0f} min ago; the next is due at about {UPDATE_MIN} min). For your own use:')
    print(line)
    print()
    run = [f"{c['chunk']} ({c['age']:.0f} min, {len(c['done'])}/{len(c['lots'])} saved)" for c in st if c['state'] == 'running']
    print('Running: ' + (', '.join(run) or 'none'))
    for c in st:
        if c['state'] == 'quiet':
            print(f"QUIET: {c['chunk']} was started {c['age']:.0f} min ago and has saved nothing and loaded no eBay page for {c['quiet']:.0f} min "
                  f"({len(c['done'])}/{len(c['lots'])} saved). If its helper has ended, run: python3 tools/run.py stopped {c['chunk']}")
    cannot = [f"{r.get('chunk')} lot {r.get('lot')}" for r in final.values() if r.get('cannot')]
    if cannot:
        print('Lots a helper could not do properly (do them yourself, or give them to a new helper, before the end; saving again replaces them): ' + ', '.join(cannot))
    if len(pend) >= 5:
        print(f'{len(pend)} hand-backs waiting: run "python3 tools/run.py handbacks" now and give the new E chunk to the next free helper.')
    elif pend:
        print(f'{len(pend)} hand-backs waiting (a chunk is made at 5, or with handbacks --all at the end).')
    s = ebay_state()
    recent = [c for c in s['checks'] if now() - c < 3600]
    if s['pause_until'] > now():
        print(f"eBay is PAUSED until {hobart(s['pause_until'])} (bot check). Helpers carry on with other sites.")
    if recent:
        print(f"eBay bot checks in the last hour: {len(recent)}; gap between eBay pages now {s['gap']:.0f}s." + (' Three in an hour: run with 2 helpers for the next hour.' if len(recent) >= 3 else ''))
    miles = set(lines(MILE))
    for p in 'ABC':
        if p in tot and done.get(p, 0) == tot[p] and p not in miles:
            append(MILE, p)
            print(f'*** PART {p} ({NAMES[p].upper()}) IS FINISHED: run "python3 tools/run.py summary {p}" and post that summary now. ***')
    if T and D == T and not pend and e_done == e_lots:
        print('*** EVERYTHING IS DONE: run "python3 tools/run.py finish" and post the final summary. ***')
    if new and due:
        append(SEEN, '\n'.join(f"{r.get('chid')}:{r.get('lot')}" for r in new))
    if finds:
        print('Best so far: ' + '; '.join(fmt_find(r) for r in finds[:5]))


def cmd_handbacks(args):
    pend = pending_handbacks()
    if not pend:
        print('No hand-backs waiting.')
        return
    if len(pend) < 5 and '--all' not in args:
        print(f'{len(pend)} hand-backs waiting; a chunk is made at 5 (or now with --all).')
        return
    src = {(str(x.get('chid')), str(x.get('lot'))): x for cid in chunk_ids() if not cid.startswith('E') for x in chunk_lots(cid)}
    have = [int(os.path.basename(f)[1:-5]) for f in glob.glob(os.path.join(PACK, 'chunks', 'E*.json'))]
    n = max(have or [0])
    pend.sort(key=lambda r: -(num(r.get('max_hammer')) or 0))
    take = pend if '--all' in args else pend[:len(pend) // 5 * 5]
    for i in range(0, len(take), 5):
        n += 1
        cid = f'E{n:03d}'
        chunk = []
        for r in take[i:i + 5]:
            x = dict(src.get((str(r.get('chid')), str(r.get('lot'))), {}))
            x.update({'chunk': cid, 'model': 'opus', 'depth': 'full', 'first_pass': {k: r.get(k) for k in (
                'model_used', 'identification', 'marks_seen', 'resale_estimate', 'max_hammer', 'escalate_why', 'doubts', 'searches_tried', 'entries')}})
            chunk.append(x)
        json.dump(chunk, open(os.path.join(PACK, 'chunks', f'{cid}.json'), 'w'), indent=1)
        print(f"made {cid}: lots {', '.join(str(x.get('lot')) for x in chunk)}  (model opus; give it to the next free helper)")


def cmd_check(args):
    """Completeness and quality check: every lot saved, every saved lot passing."""
    ids = [a for a in args if not a.startswith('-')] or chunk_ids()
    bad, tot, got_n, e_tot, e_got, cannot, untouched = 0, 0, 0, 0, 0, [], []
    for cid in ids:
        lots = {str(x.get('lot')): x for x in chunk_lots(cid)}
        if not lots:
            print(f'{cid}: there is no such chunk')
            continue
        have = set()
        for r in saved(cid):
            errs, _ = validate(json.loads(json.dumps(r)), lots, cid)
            if str(r.get('lot')) in lots:
                have.add(str(r.get('lot')))
            if errs:
                bad += 1
                print(f"{cid} lot {r.get('lot')} FAILS: " + '; '.join(errs))
            if r.get('cannot'):
                cannot.append(f"{cid} lot {r.get('lot')}: {str(r.get('cannot'))[:140]}")
        miss = [k for k in lots if k not in have]
        if cid.startswith('E'):
            e_tot += len(lots)
            e_got += len(have)
        else:
            tot += len(lots)
            got_n += len(have)
        if miss and have:
            print(f"{cid}: not saved yet: lots {', '.join(miss)}")
        elif miss:
            untouched.append(cid)
        elif args:
            print(f'{cid}: all {len(lots)} lots saved')
    if untouched:
        print(f"No lot saved yet in {len(untouched)} chunks: {', '.join(untouched[:12])}{' ...' if len(untouched) > 12 else ''}")
    for c in cannot:
        print('COULD NOT BE DONE: ' + c)
    pend = pending_handbacks() if not args else []
    print(f'{got_n} of {tot} lots saved' + (f', {e_got} of {e_tot} hand-back lots redone' if e_tot else '') +
          f'; {bad} failing; {len(cannot)} could not be done' + (f'; {len(pend)} hand-backs not yet in a chunk' if pend else '') + '.')
    if not args and not bad and got_n == tot and e_got == e_tot and not pend:
        print('EVERY LOT IS SAVED AND PASSES.' + (' Look at the "could not be done" lots yourself before you finish.' if cannot else ''))


def cmd_summary(args):
    part = (args[0] if args else 'A').upper()[:1]
    _, final = all_results()
    src = {(str(x.get('chid')), str(x.get('lot'))): x for cid in chunk_ids() if cid.startswith(part) for x in chunk_lots(cid)}
    rows = [final[k] for k in src if k in final]
    rows.sort(key=lambda r: (-(num(r.get('max_hammer')) or 0), num(r.get('lot')) or 0))
    print(f'{NAMES.get(part, part).upper()}: {len(rows)} of {len(src)} lots done. Rewrite this as a short plain-text post for Andy (phone-friendly):')
    for r in rows:
        mx = num(r.get('max_hammer')) or 0
        worth = [t for t in r.get('titles') or [] if isinstance(t, dict) and re.search(r'worth|chas|check|view', str(t.get('verdict') or ''), re.I)
                 and not re.search(r'^\s*not\b|no value|not worth', str(t.get('verdict') or ''), re.I)]
        if mx > 0 or worth or r.get('viewing_check') and part in ('A', 'B') and re.search(r'unread|could not read|check|confirm', str(r.get('viewing_check')), re.I):
            print(f"- lot {r.get('lot')}: {short(r.get('identification'), 110)} | resale {short(r.get('resale_estimate'), 50)} | max ${mx:,.0f}")
            for t in worth[:6]:
                print(f"    * {str(t.get('title'))[:70]}: {str(t.get('value_note') or t.get('verdict'))[:90]}")
            if r.get('viewing_check'):
                print(f"    viewing: {str(r.get('viewing_check'))[:200]}")
    rest = [str(r.get('lot')) for r in rows if (num(r.get('max_hammer')) or 0) <= 0]
    print(f"No max: {len(rest)} lots ({', '.join(rest[:80])}{'...' if len(rest) > 80 else ''})")
    unread = [(r.get('lot'), len([t for t in r.get('titles') or [] if isinstance(t, dict) and re.match(r'\s*unread', str(t.get('title') or ''), re.I)])) for r in rows]
    unread = [f'lot {l} ({n})' for l, n in unread if n]
    if unread:
        print('Spines or signatures nobody could read: ' + ', '.join(unread))
    cannot = [f"lot {r.get('lot')}" for r in rows if r.get('cannot')]
    if cannot:
        print('Could not be done properly: ' + ', '.join(cannot))
    todo = [str(x.get('lot')) for k, x in src.items() if k not in final]
    if todo:
        print(f"Not done yet: {len(todo)} lots ({', '.join(todo[:60])}{'...' if len(todo) > 60 else ''})")


def cmd_finish(args):
    first, final = all_results()
    rows = sorted(final.values(), key=lambda r: (-(num(r.get('max_hammer')) or 0), num(r.get('lot')) or 0))
    os.makedirs(RES, exist_ok=True)
    with open(os.path.join(RES, 'SUMMARY.csv'), 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['lot', 'title', 'chunk', 'model', 'max_hammer', 'resale_estimate', 'sold_count', 'sold_low', 'sold_high', 'estimate', 'current_bid',
                    'identification', 'viewing_check', 'doubts', 'cannot', 'escalate', 'first_pass_max'])
        for r in rows:
            sold = sorted(num(e.get('aud_price')) for e in sold_rows(r) if num(e.get('aud_price')))
            fp = first.get((str(r.get('chid')), str(r.get('lot'))), {})
            w.writerow([r.get('lot'), r.get('title') or fp.get('title') or '', r.get('chunk'), r.get('model_used'), r.get('max_hammer'), r.get('resale_estimate'),
                        len(sold), f'{sold[0]:g}' if sold else '', f'{sold[-1]:g}' if sold else '', r.get('estimate') or fp.get('estimate') or '',
                        r.get('current_bid') or fp.get('current_bid') or '', str(r.get('identification'))[:200], str(r.get('viewing_check') or '')[:300],
                        str(r.get('doubts') or '')[:300], str(r.get('cannot') or '')[:200], r.get('escalate'), fp.get('max_hammer') if fp is not r else ''])
    z = os.path.join(PACK, RES_NAME + '.zip')
    with zipfile.ZipFile(z, 'w', zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(glob.glob(os.path.join(RES, '*'))):
            if os.path.isfile(f) and not f.endswith(('.tmp', '.lock')):
                zf.write(f, os.path.join(RES_NAME, os.path.basename(f)))
    st = chunk_state()
    T = sum(len(c['lots']) for c in st if c['part'] != 'E')
    D = sum(len(c['done']) for c in st if c['part'] != 'E')
    waiting = len(pending_handbacks()) + sum(len(c['lots']) - len(c['done']) for c in st if c['part'] == 'E')
    print(f'{D} of {T} lots saved; {len([r for r in rows if (num(r.get("max_hammer")) or 0) > 0])} have a max above 0; {waiting} hand-backs not yet redone.')
    print(f'Zip written: {z}  ({os.path.getsize(z) / 1e6:.1f} MB). SUMMARY.csv inside lists every lot, best first.')


def main():
    cmds = {'save': cmd_save, 'status': cmd_status, 'wait': cmd_wait, 'next': cmd_next, 'start': cmd_start, 'stopped': cmd_stopped,
            'reset': cmd_reset, 'note': cmd_note, 'ebay': cmd_ebay, 'botcheck': cmd_botcheck, 'handbacks': cmd_handbacks,
            'check': cmd_check, 'summary': cmd_summary, 'finish': cmd_finish}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    try:
        cmds[sys.argv[1]](sys.argv[2:])
        sys.stdout.flush()
    except BrokenPipeError:
        os._exit(0)


if __name__ == '__main__':
    main()
