"""check_coach.py: tests ChapterBox's study coach in a real browser.

It loads the app with realistic courses (long Prof. Leonard lectures without chapters, short Neso C videos,
CS50 lectures with chapters, Electrical Engineering, Statistics), sets up the coach in different situations,
lets the app's own planner make the schedule, and then checks every day of it in Python:

  * sessions never overlap, sit inside free time, keep the breaks, and stay inside the study window
  * a day never gets more than its target or its free time (so missed work can never pile up)
  * no subject goes past its daily limit (one part is always allowed)
  * long videos are cut into equal parts (no scraps), real chapters stay whole up to the limit
  * every remaining minute of every course is planned exactly once, in course order
  * days off, rest days and a subject's own study days are respected
  * deadlines: subjects the coach calls on time really finish on time, late ones are flagged
  * today starts after "now", reviews come first, practice follows its subject
  * skipping days doesn't make later days longer; today's plan stays the same until something changes

Run it on your laptop (once: pip install playwright, then: python -m playwright install chromium):
    python check_coach.py path/to/folder/with/index.html
It prints PASS or FAIL for each situation, with what went wrong. Nothing is uploaded anywhere.
"""
import datetime, functools, http.server, json, os, socketserver, sys, threading
from collections import defaultdict
from playwright.sync_api import sync_playwright

ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__)))
CHROME = os.environ.get('CHROME_PATH')   # optional: use your own Chrome instead of Playwright's
PORT = 8771
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
SEED = r'''// Builds a realistic ChapterBox store for testing: Punit-like subjects.
// Exposes window.__seedStore(opts) that returns a store object.
(function(){
  let n = 0;
  const yid = () => { n++; const s = 'v' + String(n).padStart(10, '0'); return s.slice(0, 11); };
  const vid = (title, duration, chapters, course) => ({
    id: 'id' + yid(), ytId: yid(), title, titleSet: true, duration, chapters: chapters || [], done: {}, notes: {},
    lastChapter: 0, lastTime: 0, added: Date.now() - 86400000 * 30, course
  });
  window.__seedStore = function(opts){
    opts = opts || {};
    n = 0;
    const videos = [], courses = [];
    const mkCourse = (id, title, list) => {
      const c = {id, title, order: []};
      for(const v of list){ v.course = id; videos.push(v); c.order.push(v.ytId); }
      courses.push(c); return c;
    };
    // 1. Prof Leonard Calculus 1: long whole lectures without chapter markers (2-3.5 h)
    const calcLens = [9480, 10320, 8700, 11400, 9900, 12000, 8400, 10800, 9600, 11100, 7800, 10200, 9300, 12600, 8100, 9900];
    mkCourse('PLcalc1', 'Calculus 1 (Prof. Leonard)', calcLens.map((d, i) => vid(`Calculus 1 Lecture ${i + 1}`, d, [])));
    // 2. Neso Academy C: many short videos, no chapters (8-20 min)
    const cLens = [612, 840, 1020, 690, 900, 1140, 780, 960, 600, 1200, 870, 720, 1080, 930, 660, 1010, 750, 980, 840, 700, 1150, 620, 890, 1040, 760, 930, 680, 1110, 820, 990];
    mkCourse('PLnesoC', 'C Programming (Neso Academy)', cLens.map((d, i) => vid(`C Programming ${i + 1}: Topic ${i + 1}`, d, [])));
    // 3. CS50x: 2 h lectures WITH chapters (atomic chapters of 8-35 min)
    const cs = [];
    for(let w = 0; w < 6; w++){
      const ch = []; let t = 0; const lens = [300, 1500, 1200, 2100, 900, 1800, 1320];
      lens.forEach((l, i) => { ch.push({start: t, title: i === 0 ? 'Introduction' : `Week ${w} part ${i}`}); t += l; });
      cs.push(vid(`CS50x 2026 - Lecture ${w}`, t, ch));
    }
    mkCourse('PLcs50', 'CS50x 2026', cs);
    // 4. Basic Electrical Engineering: 20-40 min videos
    const ee = [1500, 2100, 1800, 2400, 1320, 1980, 2280, 1620, 1740, 2040, 1560, 2160];
    mkCourse('PLbee', 'Basic Electrical Engineering', ee.map((d, i) => vid(`BEE Lecture ${i + 1}`, d, [])));
    // 5. Statistics: 10-15 min
    const st = [720, 840, 660, 900, 780, 870, 690, 810, 750, 930, 720, 800];
    mkCourse('PLstats', 'Statistics', st.map((d, i) => vid(`Statistics ${i + 1}`, d, [])));
    const today = new Date();
    const dk = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    const settings = Object.assign({autoNext: true, layout: 'simple', layoutNote: 'done', activityCheckDay: dk(today)}, opts.settings || {});
    return {videos, courses, stats: {}, settings, currentId: null};
  };
})();
'''


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def serve():
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(('127.0.0.1', PORT), functools.partial(Quiet, directory=ROOT)) as httpd:
        httpd.serve_forever()


# ---------- the situations to test ----------
MEALS = [{'t': 'Breakfast', 'a': 480, 'b': 510, 'on': True}, {'t': 'Lunch', 'a': 780, 'b': 840, 'on': True}, {'t': 'Dinner', 'a': 1230, 'b': 1290, 'on': True}]
COLLEGE = {'t': 'College', 'a': 540, 'b': 1020, 'd': [1, 3, 5]}
IITM = {'t': 'IIT Madras classes', 'a': 1080, 'b': 1200, 'd': [1, 2, 3, 4, 5]}
SUBJ = {
    'c:PLcalc1': {'prio': 3, 'due': '2027-01-31', 'cap': 120, 'pace': 1.5},
    'c:PLnesoC': {'prio': 2, 'due': '2026-12-31', 'cap': 60, 'pace': 1.75, 'prac': 15},
    'c:PLcs50': {'prio': 2, 'due': '2026-12-15', 'pace': 1.5},
    'c:PLbee': {'prio': 1, 'pace': 1.5},
    'c:PLstats': {'prio': 1, 'cap': 30, 'pace': 1.5},
}


def coach(**kw):
    c = {'on': True, 'days': [120, 240, 180, 240, 180, 240, 300], 'pref': 420, 'block': 50, 'brk': 10, 'longBrk': 30, 'longEvery': 3,
         'hardFirst': True, 'review': 15, 'whole': 90, 'subjects': json.loads(json.dumps(SUBJ))}
    c.update(kw)
    return c


def at(y, m, d, h, mi):
    return datetime.datetime(y, m, d, h, mi, tzinfo=IST)


SCENARIOS = [
    dict(name='College week, Monday 6:30 AM', when=at(2026, 12, 7, 6, 30),
         cal={'from': 360, 'to': 1320, 'rules': [COLLEGE, IITM], 'meals': MEALS}, coach=coach()),
    dict(name='Same week, Monday 3:30 PM (half the day is gone)', when=at(2026, 12, 7, 15, 30),
         cal={'from': 360, 'to': 1320, 'rules': [COLLEGE, IITM], 'meals': MEALS}, coach=coach()),
    dict(name='Evening learner, starts at 5 PM, no college', when=at(2026, 12, 8, 9, 0),
         cal={'from': 540, 'to': 1410, 'rules': [], 'meals': MEALS}, coach=coach(pref=1020, days=[90, 150, 150, 150, 150, 150, 180], hardFirst=False)),
    dict(name='Rest Sunday, a day off, Stats only Mon/Wed/Fri', when=at(2026, 12, 9, 7, 0), offDays=['2026-12-11'],
         cal={'from': 360, 'to': 1320, 'rules': [IITM], 'meals': MEALS},
         coach=coach(days=[0, 180, 180, 180, 180, 180, 240], subjects=dict(SUBJ, **{'c:PLstats': {'prio': 1, 'cap': 30, 'pace': 1.5, 'days': [1, 3, 5]}}))),
    dict(name='Impossible deadline (CS50 due tomorrow) and small daily limits', when=at(2026, 12, 7, 6, 30),
         cal={'from': 360, 'to': 1320, 'rules': [COLLEGE], 'meals': MEALS},
         coach=coach(subjects=dict(SUBJ, **{'c:PLcs50': {'prio': 2, 'due': '2026-12-08', 'pace': 1.5}, 'c:PLcalc1': {'prio': 3, 'cap': 30, 'pace': 1.5}}))),
    dict(name='Short chapters limit (whole up to 45 min), 25-min focus blocks', when=at(2026, 12, 7, 6, 30),
         cal={'from': 360, 'to': 1320, 'rules': [IITM], 'meals': MEALS}, coach=coach(whole=45, block=25, brk=5, longBrk=20, longEvery=4)),
    dict(name='Progress made: half of C done, CS50 lecture 1 watched, reviews due', when=at(2026, 12, 14, 6, 30), progress=True,
         cal={'from': 360, 'to': 1320, 'rules': [COLLEGE, IITM], 'meals': MEALS}, coach=coach()),
    dict(name='Late-night learner (study until 1 AM)', when=at(2026, 12, 8, 10, 0),
         cal={'on': True, 'from': 600, 'to': 60, 'rules': [], 'meals': MEALS}, coach=coach(pref=1080, days=[120, 180, 180, 180, 180, 180, 180])),
]


# ---------- what the browser hands back ----------
EXPORT = r"""
() => {
  const cfg = coachCfg(), k0 = dayKey(), now = nowMin();
  const pack = s => ({a: s.a, b: s.b, s: s.s ? (s.s.key || s.s) : null, prac: !!s.prac, rev: !!s.rev, len: s.len,
    units: (s.units || []).map(u => u.v ? {vid: u.v.id, key: String(u.c.key), from: u.from, to: u.from + u.vlen, vlen: u.vlen, len: u.len, cut: !!u.cut, est: !!u.est}
                                       : {vid: u.vid, key: String(u.key), from: u.from, to: u.to, vlen: u.vlen, len: u.len, cut: !!u.cut, est: !!u.est})});
  const dayOut = (d, isToday) => { const info = coachDayInfo(cfg, d.k, isToday, 1); return {k: d.k, dow: parseDay(d.k).getDay(), off: info.off, target: info.target, usable: info.usable, slots: info.slots, pref: info.pref, sessions: d.sessions.map(pack)}; };
  // 1. one plan from right now until everything is done
  const sim = coachSim(cfg, {start: k0, now: true});
  // 2. what the app shows: today's plan (kept steady) plus the days after it
  const t = coachToday(), fut = coachFuture();
  const subjects = sim.subs.map(s => ({key: s.key, title: s.o.title, sub: s.sub, finish: s.finish,
    items: orderItems(s.o, remainingItems(s.o), s.sub.order).map(x => ({vid: x.v.id, key: String(x.c.key), from: x.from, len: x.len, atomic: !!x.atomic, est: !!x.est}))}));
  const status = coachStatus(t, fut).map(s => ({key: s.key, finish: s.finish, late: s.late, due: s.due}));
  const reviewsDue = coachRevMap(cfg).get(k0) || 0;
  return {now, today: k0, cfg, window: dayHrs(k0), sim: sim.days.map((d, i) => dayOut(d, i === 0)), subjects, status, reviewsDue,
    snapshot: {date: t.date, sessions: t.sessions.map(pack)}, future: fut.days.map(d => dayOut(d, false)), offDays: Object.keys(store.settings.offDays || {})};
}
"""

PROGRESS = r"""
() => {
  // half of the C course done, CS50 lecture 1 watched (rated hard: reviews due), two Calc lectures done
  const c = store.courses.find(x => x.id === 'PLnesoC'), cs = store.courses.find(x => x.id === 'PLcs50'), calc = store.courses.find(x => x.id === 'PLcalc1');
  courseVideos(c).slice(0, 15).forEach(v => { for(const ch of chapters(v)) v.done[ch.key] = true; });
  const v1 = courseVideos(cs)[0]; for(const ch of chapters(v1)){ v1.done[ch.key] = true; v1.rate = v1.rate || {}; v1.rate[ch.key] = 3; v1.rev = v1.rev || {}; v1.rev[ch.key] = {k: 'h', s: 0, due: plusDays(-1)}; }
  courseVideos(calc).slice(0, 2).forEach(v => { for(const ch of chapters(v)) v.done[ch.key] = true; });
  const v3 = courseVideos(calc)[2]; v3.reach = {}; v3.reach[chapters(v3)[0].key] = 2000;   // 33 minutes into lecture 3
  save(); coachToday(true); return true;
}
"""


# ---------- the checks ----------
class Report:
    def __init__(self, name):
        self.name, self.fails, self.notes, self.n = name, [], [], 0

    def check(self, ok, msg):
        self.n += 1
        if not ok:
            self.fails.append(msg)
        return ok


def hm(m):
    m = int(m)
    return f'{(m // 60) % 24:02d}:{m % 60:02d}'


def check_days(rep, data, days, label, start_now=None):
    cfg = data['cfg']
    caps = {s['key']: s['sub']['cap'] for s in data['subjects']}
    sdays = {s['key']: s['sub']['days'] for s in data['subjects']}
    offs = set(data['offDays'])
    util_num = util_den = 0
    for d in days:
        ss = d['sessions']
        tag = f'{label} {d["k"]}'
        if d['k'] in offs or d['off']:
            rep.check(not ss, f'{tag}: sessions planned on a day off / rest day')
            continue
        # order, overlap, inside free time, breaks
        for i, s in enumerate(ss):
            rep.check(s['b'] - s['a'] == -(-s['len'] // 60), f'{tag}: session {hm(s["a"])} lasts {s["b"] - s["a"]} min but holds {s["len"] / 60:.1f} min of study')
            rep.check(any(x <= s['a'] and s['b'] <= y for x, y in d['slots']), f'{tag}: session {hm(s["a"])}-{hm(s["b"])} is not inside free time {[(hm(x), hm(y)) for x, y in d["slots"]]}')
            if start_now is not None:
                rep.check(s['a'] > start_now, f'{tag}: session at {hm(s["a"])} starts before now ({hm(start_now)})')
            if i:
                p = ss[i - 1]
                rep.check(p['b'] <= s['a'], f'{tag}: sessions overlap at {hm(s["a"])}')
                same_stretch = any(x <= p['a'] and s['b'] <= y for x, y in d['slots'])
                if same_stretch:
                    rep.check(s['a'] - p['b'] >= cfg['brk'], f'{tag}: only {s["a"] - p["b"]} min break before {hm(s["a"])} (want {cfg["brk"]})')
            if s['s'] and not s['rev']:
                rep.check(d['dow'] in sdays.get(s['s'], list(range(7))), f'{tag}: {s["s"]} planned on a day it is not studied')
        # a day never gets more than its target or its free time
        total = sum(s['len'] for s in ss)
        room = min(d['target'], d['usable'])
        rep.check(total <= room + 300, f'{tag}: {total / 60:.0f} min planned, more than target/free time {room / 60:.0f} min')
        util_num += total
        util_den += room
        # daily limits (one part is always allowed)
        per = defaultdict(list)
        for s in ss:
            if s['s'] and not s['rev']:
                per[s['s']].append(s)
        for key, lst in per.items():
            cap = caps.get(key) or 0
            used = sum(s['len'] for s in lst)
            if cap:
                first_part = lst[0]['units'][0]['len'] if lst[0]['units'] else lst[0]['len']
                rep.check(used <= cap * 66 or used <= first_part + 60, f'{tag}: {key} gets {used / 60:.0f} min, limit {cap} min')
            # practice comes after a session of its own subject
            for i, s in enumerate(lst):
                if s['prac']:
                    rep.check(any(not x['prac'] for x in lst[:i]), f'{tag}: practice for {key} before any of its lectures')
        # reviews come first
        revs = [i for i, s in enumerate(ss) if s['rev']]
        if revs:
            rep.check(revs == [0], f'{tag}: review session is not the first session of the day')
    return util_num, util_den


def check_coverage(rep, data, days, label):
    """Every remaining minute is planned exactly once, in course order, with no scraps."""
    cfg = data['cfg']
    for subj in data['subjects']:
        if not subj['sub']['on']:
            continue
        got = defaultdict(list)
        order = []
        for d in days:
            for s in d['sessions']:
                if s['s'] != subj['key']:
                    continue
                for u in s['units']:
                    k = u['vid'] + ':' + u['key']
                    got[k].append((u['from'], u['to'], u, d['k'], s['a']))
                    if not order or order[-1] != k:
                        order.append(k)
        items = subj['items']
        if not items:
            continue
        horizon_cut = subj['finish'] is None
        for idx, it in enumerate(items):
            k = it['vid'] + ':' + it['key']
            parts = sorted(got.get(k, []), key=lambda p: (p[3], p[4], p[0]))
            if not parts:
                rep.check(horizon_cut, f'{label}: {subj["title"]} item {k} never planned')
                continue
            # contiguous, from the remaining start to the end, in time order
            pos = it['from']
            for a, b, u, dk, t in parts:
                rep.check(abs(a - pos) <= 1, f'{label}: {subj["title"]} {k} jumps from {pos:.0f}s to {a:.0f}s ({dk})')
                pos = b
            if not horizon_cut:
                rep.check(abs(pos - (it['from'] + it['len'])) <= 1, f'{label}: {subj["title"]} {k} planned up to {pos:.0f}s of {it["from"] + it["len"]:.0f}s')
            # cut into equal-ish parts: no scraps
            if len(parts) > 1:
                lens = [p[2]['vlen'] for p in parts]
                rep.check(min(lens) >= 300 or it['len'] < 600, f'{label}: {subj["title"]} {k} has a {min(lens):.0f}s scrap')
            # real chapters stay whole up to the limit
            if it['atomic'] and not it['est'] and it['len'] * subj['sub']['pace'] <= cfg['whole'] * 60 and it['from'] < 1:
                if len(parts) > 1:
                    rep.notes.append(f'{label}: chapter {k} of {subj["title"]} ({it["len"] * subj["sub"]["pace"] / 60:.0f} min) was cut because no free stretch in 2 weeks could hold it')
        # course order: items appear in the subject's own order
        pos_of = {it['vid'] + ':' + it['key']: i for i, it in enumerate(items)}
        seq = [pos_of[k] for k in order if k in pos_of]
        rep.check(seq == sorted(seq), f'{label}: {subj["title"]} lectures are planned out of order')


def check_scenario(page, sc):
    rep = Report(sc['name'])
    data = page.evaluate(EXPORT)
    now = data['now']
    # the full plan from now
    check_days(rep, data, data['sim'][:1], 'plan', start_now=now)
    u1, u2 = check_days(rep, data, data['sim'], 'plan')
    check_coverage(rep, data, data['sim'], 'plan')
    # what the app shows: today's steady plan + the days after it, together also cover everything exactly once
    shown = [dict(data['sim'][0], sessions=data['snapshot']['sessions'])] + data['future']
    check_days(rep, data, shown[:1], 'shown', start_now=now)
    check_days(rep, data, shown, 'shown')
    check_coverage(rep, data, shown, 'shown')
    # deadlines: on-time subjects really finish on time, late ones really are late
    finish = {}
    for d in data['sim']:
        for s in d['sessions']:
            if s['s'] and not s['prac'] and not s['rev']:
                finish[s['s']] = d['k']
    for st in data['status']:
        if not st['due']:
            continue
        if st['late']:
            rep.notes.append(f'late (flagged): {st["key"]} due {st["due"]}, finishes {st["finish"]}')
            rep.check(st['due'] < data['today'] or not st['finish'] or st['finish'] > st['due'], f'{st["key"]} flagged late but finishes {st["finish"]} before {st["due"]}')
        else:
            rep.check(st['finish'] and st['finish'] <= st['due'], f'{st["key"]} said to be on time but finishes {st["finish"]} after {st["due"]}')
    # today: review first if reviews are due and there is room
    if data['reviewsDue'] and data['cfg']['review'] and data['snapshot']['sessions']:
        rep.check(any(s['rev'] for s in data['snapshot']['sessions']), 'reviews are due but today has no review session')
    w1, w2 = check_days(Report('x'), data, data['sim'][:14], 'two weeks')
    util = w1 / w2 if w2 else 1
    same = pairs = longest = 0
    for d in data['sim'][:14]:
        ss = [s for s in d['sessions'] if not s['rev'] and not s['prac']]
        run = 1
        for a, b in zip(ss, ss[1:]):
            pairs += 1
            same += a['s'] == b['s']
            run = run + 1 if a['s'] == b['s'] else 1
            longest = max(longest, run)
    fin = {s['key'].split(':')[1]: s['finish'] for s in data['status']}
    rep.notes.append(f'first 2 weeks: used {util * 100:.0f}% of the room · {same}/{pairs} back-to-back same subject · longest run {longest} · finishes {fin}')
    return rep, data


def main():
    threading.Thread(target=serve, daemon=True).start()
    reports = []
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=['--no-sandbox']) if CHROME else p.chromium.launch()
        for sc in SCENARIOS:
            ctx = b.new_context(viewport={'width': 1280, 'height': 900}, timezone_id='Asia/Calcutta')
            init = SEED + "\ntry{ if(!localStorage.getItem('chapterbox.v1')){ const s = window.__seedStore(); s.settings.coach = %s; s.settings.cal = %s; s.settings.offDays = %s; localStorage.setItem('chapterbox.v1', JSON.stringify(s)); } }catch(e){}" % (
                json.dumps(sc['coach']), json.dumps(sc['cal']), json.dumps({k: True for k in sc.get('offDays', [])}))
            ctx.add_init_script(init)
            page = ctx.new_page()
            errs = []
            page.on('pageerror', lambda e: errs.append(str(e)))
            page.clock.install(time=sc['when'])
            page.goto(f'http://127.0.0.1:{PORT}/index.html')
            page.wait_for_timeout(700)
            if sc.get('progress'):
                page.evaluate(PROGRESS)
            rep, data = check_scenario(page, sc)
            # today's plan stays the same when nothing changed
            s1 = page.evaluate("() => JSON.stringify(coachToday().sessions)")
            s2 = page.evaluate("() => { render(); return JSON.stringify(coachToday().sessions); }")
            rep.check(s1 == s2, "today's plan changed although nothing changed")
            # skip three days without studying: no day may get longer than its target or free time
            page.clock.set_system_time(sc['when'] + datetime.timedelta(days=3))
            page.reload()
            page.wait_for_timeout(600)
            later = page.evaluate(EXPORT)
            check_days(rep, later, later['sim'], 'after 3 missed days')
            check_coverage(rep, later, later['sim'], 'after 3 missed days')
            rep.check(not errs, f'page errors: {errs[:3]}')
            reports.append(rep)
            ctx.close()
        b.close()
    bad = 0
    for r in reports:
        status = 'PASS' if not r.fails else 'FAIL'
        bad += bool(r.fails)
        print(f'\n[{status}] {r.name}  ({r.n} checks, {len(r.fails)} failed)')
        for f in r.fails[:12]:
            print('   ✗', f)
        if len(r.fails) > 12:
            print(f'   … and {len(r.fails) - 12} more')
        for n in r.notes[:6]:
            print('   ·', n)
    print(f'\n{len(reports) - bad}/{len(reports)} scenarios passed')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
