"""알파벳 광고 지표 자동 수집 → docs/data/goog-ads.json (주가 Driver · Alphabet)

- 알파벳 투자자 자료(PDF): 실적 발표문에서 부문 매출·이익·현금흐름, 10-Q 에서 유료 클릭·클릭당 단가.
  발표문은 장 마감 직후, 10-Q 는 다음 날 올라온다. 4분기는 10-K 에 연간 증가율만 나와 클릭·단가를 비워 둔다.
- Tinuiti 분기 보고서: 발표 직후에는 본문이 이메일 입력 뒤에만 열려서, 기사로 확인한 값을 --tin 으로 넣는다(출처 press).
  나중에 공개 페이지가 열리면 그 값으로 확정한다(출처 official). robots.txt 가 막으면 받지 않는다.
- 이미 받은 분기는 접속 없이 바로 끝난다. 발표문의 전년 동기 숫자가 대시보드 값과 다르면 저장하지 않고 실패(메일)로 알린다.

  python ad_fetch.py                                          직전 분기 중 아직 없는 것만 수집
  python ad_fetch.py --check                                  과거 분기를 다시 읽어 대시보드 값과 비교 (저장 안 함)
  python ad_fetch.py --tin 4Q26 --clicks 9 --spend 14 --url URL   기사로 확인한 Tinuiti 값 저장
"""
import argparse
import datetime as dt
import gzip
import html
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import urllib.robotparser

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'docs', 'data', 'goog-ads.json')
PAGE = os.path.join(HERE, 'docs', 'index.html')
UA = 'GhostResearch ghostresearch-kr@users.noreply.github.com'
IR = 'https://s206.q4cdn.com/479360582/files/'
TIN = 'https://tinuiti.com/research-insights/research/digital-ads-benchmark-report-q{}-{}/'
GAP = 10                                                   # abc.xyz robots.txt 의 Crawl-delay
MONEY = ('rev', 'op', 'search', 'yt', 'network', 'subs', 'cloud', 'svcOp', 'cloudOp', 'ocf', 'capex', 'fcf')


class Later(Exception):
    """아직 안 나왔거나 일시적 접속 문제 — 다음 예약 시간에 다시"""


class Bad(Exception):
    """자료는 나왔는데 읽은 값이 이상함 — 사람이 확인해야 함"""


_at = {}


def get(url):
    """파일 바이트. 없으면 None"""
    host = url.split('/')[2]
    for i in range(3):
        time.sleep(max(0, _at.get(host, 0) + GAP - time.time()))
        _at[host] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': UA}), timeout=60) as r:
                b = r.read()
                return gzip.decompress(b) if b[:2] == b'\x1f\x8b' else b
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            err = f'HTTP {e.code}'
        except OSError as e:
            err = type(e).__name__
    raise Later(f'{err} {url}')


def text(h):
    h = re.sub(r'(?is)<(script|style)\b.*?</\1>', ' ', h)
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', h)).replace('\u200b', '')).strip()


def pdf(b):
    with tempfile.NamedTemporaryFile(suffix='.pdf') as f:
        f.write(b)
        f.flush()
        return subprocess.run(['pdftotext', '-layout', f.name, '-'], capture_output=True, text=True, check=True).stdout


def nums(s):
    """금액·퍼센트. 괄호는 음수, 주석 번호 (1) 은 뺀다"""
    s = re.sub(r'(?<=[a-zA-Z])\(\d\)', '', s).replace('−', '-')
    return [-float(a.replace(',', '')) if a else float(b.replace(',', '')) for a, b in re.findall(r'\(\s*(\d[\d,]*(?:\.\d+)?)\s*\)?|(-?\d[\d,]*(?:\.\d+)?)', s)]


def line(t, pat, n=2, after=None):
    """pat 으로 시작하는 첫 줄의 숫자들"""
    if after:
        i = re.search(after, t)
        if not i:
            return None
        t = t[i.end():]
    for m in re.finditer(r'(?m)^[ ]*' + pat + r'(?:\(\d\))?(?=[ ]{2,}|[ ]*\$)(.*)$', t):
        v = nums(m[1])
        if len(v) >= n:
            return v
    return None


def prev_q(d):
    """그날 기준 직전에 끝난 분기"""
    m = (d.month - 1) // 3
    return f'{m}Q{d.year % 100:02d}' if m else f'4Q{(d.year - 1) % 100:02d}'


def back(q, n=1):
    i = (2000 + int(q[2:])) * 4 + int(q[0]) - 1 - n
    return f'{i % 4 + 1}Q{i // 4 % 100:02d}'


def q_end(q):
    n, y = int(q[0]), 2000 + int(q[2:])
    return dt.date(y, n * 3, 31 if n in (1, 4) else 30)


def site():
    s = open(PAGE, encoding='utf-8').read()
    i = s.index("t:'GOOG', code:'GOOG'")
    return json.JSONDecoder().raw_decode(s[s.index('d: {', i) + 3:])[0]


def load():
    try:
        return json.load(open(OUT, encoding='utf-8'))
    except FileNotFoundError:
        return {'q': {}, 'tin': {}}


def known(d, J, q, k):
    """대시보드 원자료 또는 수집 파일에 있는 값"""
    if q in J['q'] and J['q'][q].get(k) is not None:
        return J['q'][q][k]
    return d[k][d['q'].index(q)] if q in d['q'] else None


def release(q, days):
    """실적 발표문에서 (이번 분기, 전년 동기, 환율 효과 %p, 발표일)"""
    for day in days:
        b = get(f'{IR}doc_news/{day.year}/{day:%b}/{day:%d}/attachments/{2000 + int(q[2:])}q{q[0]}-alphabet-earnings-release.pdf')
        if b:
            break
    else:
        raise Later(f'{q} 실적 발표문 아직 없음')
    t = pdf(b)
    want = {'rev': (r'Revenues', None), 'op': (r'Operating income', None), 'search': (r'Google Search & other', None), 'yt': (r'YouTube ads', None), 'network': (r'Google Network', None),
            'subs': (r'Google subscriptions, platforms, and devices', None), 'cloud': (r'Google Cloud', r'Google Services total'),
            'svcOp': (r'Google Services', r'Operating income \(loss\):'), 'cloudOp': (r'Google Cloud', r'Operating income \(loss\):'),
            'ocf': (r'Net cash provided by operating activities', None), 'capex': (r'Purchases of property and equipment', None)}
    now, ago = {}, {}
    for k, (p, a) in want.items():
        v = line(t, p, 2, a)
        if not v:
            raise Bad(f'{q} 발표문에서 {k} 를 찾지 못함')
        ago[k], now[k] = (int(abs(x)) if k == 'capex' else int(x) for x in v[:2])
    for o in (now, ago):
        o['fcf'] = o['ocf'] - o['capex']
    tot = line(t, r'Google Services total')
    if not tot or abs(sum(now[k] for k in ('search', 'yt', 'network', 'subs')) - tot[1]) > 3:
        raise Bad(f'{q} 발표문의 서비스 부문 합계가 맞지 않음')
    y, c = line(t, r'Change in revenues year over year'), line(t, r'Change in constant currency revenues year over year')
    return now, ago, (int(y[1] - c[1]) if y and c else None), day


def clicks(q):
    b = get(f'{IR}doc_financials/{2000 + int(q[2:])}/q{q[0]}/GOOG-10-Q-Q{q[0]}-{2000 + int(q[2:])}.pdf')
    if not b:
        raise Later(f'{q} 10-Q 아직 없음')
    t = pdf(b)
    a, c = line(t, r'Paid clicks change', 1), line(t, r'Cost-per-click change', 1)
    if not a or not c or max(abs(a[0]), abs(c[0])) > 50:
        raise Bad(f'{q} 10-Q 에서 유료 클릭·단가를 읽지 못함')
    return int(a[0]), int(c[0])


_rob = None


def allowed(url):
    global _rob
    if _rob is None:
        _rob = urllib.robotparser.RobotFileParser()
        _rob.parse((get('https://tinuiti.com/robots.txt') or b'').decode('utf-8', 'replace').splitlines())
    return _rob.can_fetch(UA, url)


PCT = r'(-?\d+(?:\.\d+)?)%'
TO = r'(?:[^%]{0,70}?from ' + PCT + r')?[^%]{0,110}?' + PCT          # "3%에서 4%로" 면 뒤의 값을 쓴다
P_CLICK = [r"\bGoogle(?:’s|'s)? (?:paid )?(?:search )?(?:ad )?click growth\b" + TO, r"\bclick growth for Google(?:’s|'s)? (?:paid )?search ads\b" + TO]
P_SPEND = [r"\bspending on Google (?:paid )?search ads\b(?:, including[^%]{0,90}?campaigns,)?" + TO, r"\bspending growth for Google search ads\b" + TO, r"\bGoogle search ad spending was up " + PCT]


def tin_parse(t):
    """본문에서 구글 검색 전체의 지출·클릭 증가율을 찾는다 (쇼핑·텍스트 광고만의 수치는 쓰지 않는다). 문장끼리 값이 다르면 Bad"""
    ss = [x for b in t.split('¶') for x in re.split(r'(?<=[.!?])\s+(?=[A-Z])', b.strip())]
    last = lambda m: float([g for g in m.groups() if g is not None][-1])
    sp, ck = [], []
    for i, x in enumerate(ss):
        for p in P_SPEND:
            m = re.search(p, x, re.I)
            if m:
                sp.append(last(m))
                for y in ss[i:i + 3]:                              # 바로 뒤 문장의 "Click growth accelerated to 7%"
                    n = re.search(r'(?:^|, with |\bWhile )click growth\b' + TO, y, re.I)
                    if n and not re.search(r'(?i)shopping|text ad', y[n.start():n.end()]):
                        ck.append(last(n))
                        break
                break
        for p in P_CLICK:
            m = re.search(p, x, re.I)
            if m:
                ck.append(last(m))
    r = {}
    for k, v in (('spend', sp), ('clicks', ck)):
        if v:
            r[k], r['_' + k] = v[0], sorted(set(v))
    return r


def tinuiti(q):
    url = TIN.format(q[0], 2000 + int(q[2:]))
    if not allowed(url):
        raise Later('Tinuiti robots.txt 가 자동 조회를 허용하지 않음')
    b = get(url)
    if not b:
        raise Later(f'Tinuiti {q} 공개 페이지 아직 없음')
    r = tin_parse(text(re.sub(r'(?i)</(?:p|h[1-6]|li|div|td|th|figcaption|section)>', ' ¶ ', b.decode('utf-8', 'replace'))))   # 제목과 본문이 한 문장으로 붙지 않게
    if 'clicks' not in r:
        raise Later(f'Tinuiti {q} 공개 페이지에 클릭 증가율이 없음')
    if len(r['_clicks']) > 1:
        raise Bad(f"Tinuiti {q} 클릭 증가율이 문장마다 다름 {r['_clicks']}")
    return {'clicks': r['clicks'], 'spend': r.get('spend'), 'src': 'official', 'url': url}


def save(J, now):
    J['updated'] = now.isoformat(timespec='minutes')
    key = lambda q: (q[2:], q[0])
    J['q'], J['tin'] = (dict(sorted(J[k].items(), key=lambda x: key(x[0]))) for k in ('q', 'tin'))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(J, f, ensure_ascii=False, indent=1)


def run(now):
    d, J, q, chg, bad = site(), load(), prev_q(now.date()), False, []
    today = now.date()
    if known(d, J, q, 'rev') is None and today > q_end(q) + dt.timedelta(days=15):
        try:
            days = [x for x in (today - dt.timedelta(days=i) for i in range(6)) if x.weekday() < 5]
            v, ago, fx, day = release(q, days)
            old = back(q, 4)
            dif = {k: (ago[k], known(d, J, old, k)) for k in MONEY if known(d, J, old, k) is not None and abs(ago[k] - known(d, J, old, k)) > 2}
            if dif:
                raise Bad(f'{q} 발표문의 {old} 숫자가 대시보드와 다름 (발표문, 대시보드): {dif}')
            J['q'][q] = {**v, 'fx': fx, 'date': day.isoformat()}
            chg = True
            print(f"{q} 실적 발표문 저장 ({day}) 검색 {v['search']:,} YouTube {v['yt']:,} 네트워크 {v['network']:,} 환율 {fx}%p")
        except Later as e:
            print(e)
        except Bad as e:
            bad.append(str(e))
    if q[0] != '4' and known(d, J, q, 'rev') is not None and known(d, J, q, 'pc') is None:
        try:
            a, c = clicks(q)
            J['q'].setdefault(q, {}).update(pc=a, cpc=c)
            chg = True
            print(f'{q} 10-Q 저장 유료 클릭 {a:+}% 단가 {c:+}%')
        except Later as e:
            print(e)
        except Bad as e:
            bad.append(str(e))
    for x in (q, back(q)):                                 # 공개 페이지가 열리면 기사 값을 확정
        if J['tin'].get(x, {}).get('src') != 'official':
            try:
                r = tinuiti(x)
                was = J['tin'].get(x, {}).get('clicks', d['tcl'][d['q'].index(x)] if x in d['q'] else None)
                J['tin'][x] = {**r, 'date': today.isoformat()}
                chg = True
                print(f"{x} Tinuiti 공개판 확정 클릭 {r['clicks']:+g}%" + (f' (기사 값 {was:+g}%)' if was is not None and was != r['clicks'] else ''))
            except Later as e:
                print(e)
            except Bad as e:
                bad.append(str(e))
    if chg:
        save(J, now)
    due = q_end(q) + dt.timedelta(days=50)                 # 이때까지 못 받으면 알린다
    if today >= due and known(d, J, q, 'rev') is None:
        bad.append(f'{q} 실적 발표문을 아직 받지 못함')
    if today >= due and q[0] != '4' and known(d, J, q, 'pc') is None:
        bad.append(f'{q} 유료 클릭을 아직 받지 못함')
    if bad:
        raise SystemExit('확인 필요: ' + ' / '.join(bad))


DAYS = {'1Q25': '2025-04-24', '2Q25': '2025-07-23', '3Q25': '2025-10-29', '4Q25': '2026-02-04', '1Q26': '2026-04-29', '2Q26': '2026-07-22', '3Q26': '2026-10-28'}


def check():
    d, ng = site(), 0
    for q, day in DAYS.items():
        try:
            v, ago, fx, _ = release(q, [dt.date.fromisoformat(day)])
            i = d['q'].index(q)
            x = {k: (v[k], d[k][i]) for k in MONEY if v[k] != d[k][i]}
            x.update({'전년 ' + k: (ago[k], d[k][i - 4]) for k in MONEY if ago[k] != d[k][i - 4]})
            print(q, '발표문', '일치 (이번·전년 24개)' if not x else f'불일치 {x}', f'환율 {fx}%p')
            ng += bool(x)
            if q[0] != '4':
                c = clicks(q)
                ok = c == (d['pc'][i], d['cpc'][i])
                print(q, '10-Q', c, '일치' if ok else '불일치')
                ng += not ok
        except Later as e:
            print(q, e)
        except Bad as e:
            print(q, 'Bad', e)
            ng += 1
    for q in d['q'][5:]:
        try:
            r = tinuiti(q)
            ok = r['clicks'] == d['tcl'][d['q'].index(q)]
            print(q, 'Tinuiti', r['spend'], r['clicks'], '일치' if ok else '불일치')
            ng += not ok
        except (Later, Bad) as e:
            print(q, type(e).__name__, e)
    print('불일치', ng, '건')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--tin')
    ap.add_argument('--clicks', type=float)
    ap.add_argument('--spend', type=float)
    ap.add_argument('--url')
    a = ap.parse_args()
    NOW = dt.datetime.now(dt.timezone(dt.timedelta(hours=-5)))        # 미국 동부(표준시) 날짜 기준
    if a.check:
        check()
    elif a.tin:
        if not re.fullmatch(r'[1-4]Q\d\d', a.tin) or a.clicks is None or abs(a.clicks) > 40 or not (a.url or '').startswith('https://'):
            raise SystemExit('예: --tin 4Q26 --clicks 9 --spend 14 --url https://…  (클릭 증가율은 ±40% 안)')
        if a.tin != prev_q(NOW.date()):
            raise SystemExit(f'직전 분기({prev_q(NOW.date())})만 넣을 수 있음')
        J = load()
        if J['tin'].get(a.tin, {}).get('src') == 'official':
            raise SystemExit('이미 공개판으로 확정된 값이 있음')
        J['tin'][a.tin] = {'clicks': a.clicks, 'spend': a.spend, 'src': 'press', 'url': a.url, 'date': NOW.date().isoformat()}
        save(J, NOW)
        print('저장', a.tin, J['tin'][a.tin])
    else:
        run(NOW)
