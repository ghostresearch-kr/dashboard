"""알파벳 광고 지표 자동 수집 → docs/data/goog-ads.json (주가 Driver · Alphabet)

- SEC EDGAR: 실적 발표문(8-K 99.1)에서 부문 매출·이익·현금흐름, 분기보고서(10-Q)에서 유료 클릭·클릭당 단가.
  연락처를 밝힌 User-Agent 를 쓰고 천천히 조회한다 (SEC 공정 이용 기준: 초당 10회 이하).
- Tinuiti 분기 보고서 공개 페이지: 미국 광고주의 구글 검색 지출·클릭·단가 증가율. robots.txt 가 막으면 받지 않는다.
- 이미 받은 분기는 접속 없이 바로 끝난다. 발표문의 전년 동기 숫자가 대시보드 값과 다르면 저장하지 않고 알린다.
- 4분기는 10-K 에 연간 증가율만 나와 유료 클릭·단가를 비워 둔다.

  python ad_fetch.py            직전 분기 중 아직 없는 것만 수집
  python ad_fetch.py --check    과거 분기를 다시 읽어 대시보드 값과 비교 (저장하지 않음)
"""
import datetime as dt
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'docs', 'data', 'goog-ads.json')
PAGE = os.path.join(HERE, 'docs', 'index.html')
UA = 'GhostResearch dashboard ghostresearch-kr@users.noreply.github.com'
CIK = '0001652044'
TIN = 'https://tinuiti.com/research-insights/research/digital-ads-benchmark-report-q{}-{}/'
TIN_NEW = 'https://tinuiti.com/research-insights/research/digital-ads-benchmark-report/'
ET = dt.timezone(dt.timedelta(hours=-5))


class Later(Exception):
    """아직 안 나왔거나 일시적 접속 문제 — 다음 예약 시간에 다시"""


class Bad(Exception):
    """자료는 나왔는데 읽은 값이 이상함 — 사람이 확인해야 함"""


def get(url):
    for i in range(3):
        time.sleep(0.4)
        try:
            rq = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Encoding': 'gzip, deflate'})
            with urllib.request.urlopen(rq, timeout=40) as r:
                b = r.read()
                enc = r.headers.get('Content-Encoding', '')
                return (gzip.decompress(b) if enc == 'gzip' else zlib.decompress(b) if enc == 'deflate' else b).decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise Later(f'아직 없음 (404) {url}')
            if '--check' in sys.argv and e.code == 403:
                b = e.read()
                print('    403 본문:', text((gzip.decompress(b) if b[:2] == b'\x1f\x8b' else b).decode('utf-8', 'replace'))[:700])
            if e.code in (401, 403) or i == 2:
                raise Later(f'HTTP {e.code} {url}')
        except OSError as e:
            if i == 2:
                raise Later(f'{type(e).__name__} {url}')
        time.sleep(4 * (i + 1))


def text(h):
    h = re.sub(r'(?is)<(script|style)\b.*?</\1>', ' ', h)
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', h)).replace('\u200b', '')).strip()


def rows(h):
    """표의 각 줄을 (이름, [숫자…]) 로. 괄호와 음수 기호는 음수로 읽는다"""
    out = []
    for tr in re.findall(r'(?is)<tr\b.*?</tr>', h):
        cells = [text(c) for c in re.findall(r'(?is)<t[dh]\b.*?</t[dh]>', tr)]
        cells = [c for c in cells if c]
        if not cells or re.match(r'^[\d$(−-]', cells[0]):
            continue
        s = ' '.join(cells[1:]).replace('−', '-').replace('( ', '(')
        nums = [-float(a.replace(',', '')) if a else float(b.replace(',', '')) for a, b in re.findall(r'\((\d[\d,]*\.?\d*)|(-?\d[\d,]*\.?\d*)', s)]
        out.append((re.sub(r'\s*\(\d\)$', '', cells[0]), nums))
    return out


def label(d):
    return f'{(d.month - 1) // 3 + 1}Q{d.year % 100:02d}'


def prev_q(today):
    """직전에 끝난 분기"""
    m = (today.month - 1) // 3 * 3
    return label(dt.date(today.year, m, 1)) if m else f'4Q{(today.year - 1) % 100:02d}'


def q_end(q):
    n, y = int(q[0]), 2000 + int(q[2:])
    return f'{y}-{n * 3:02d}-{31 if n in (1, 4) else 30}'


def site():
    s = open(PAGE, encoding='utf-8').read()
    i = s.index("t:'GOOG', code:'GOOG'")
    return json.JSONDecoder().raw_decode(s[s.index('d: {', i) + 3:])[0]


_sub = None


def filings():
    global _sub
    if _sub is None:
        j = json.loads(get(f'https://data.sec.gov/submissions/CIK{CIK}.json'))
        blocks = [j['filings']['recent']]
        if '--check' in sys.argv:
            blocks += [json.loads(get('https://data.sec.gov/submissions/' + f['name'])) for f in j['filings'].get('files', [])[:1]]
        _sub = [dict(zip(('form', 'acc', 'date', 'rep', 'doc', 'items'), x)) for b in blocks
                for x in zip(b['form'], b['accessionNumber'], b['filingDate'], b['reportDate'], b['primaryDocument'], b['items'])]
    return _sub


def base(f):
    return f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}/{f['acc'].replace('-', '')}/"


def release(q):
    """실적 발표문: 금액은 백만 달러. {이름: (전년 동기, 이번 분기)}"""
    end = q_end(q)
    lim = (dt.date.fromisoformat(end) + dt.timedelta(days=75)).isoformat()
    fs = [f for f in filings() if f['form'] == '8-K' and '2.02' in f['items'] and end < f['date'] < lim]
    if not fs:
        raise Later(f'{q} 실적 발표문 아직 없음')
    f = fs[-1]
    names = [x['name'] for x in json.loads(get(base(f) + 'index.json'))['directory']['item']]
    ex = [n for n in names if re.search(r'(?i)ex.*99.*1.*\.htm', n)]
    if not ex:
        raise Bad(f'{q} 발표문 첨부(99.1)를 찾지 못함')
    h = get(base(f) + ex[0])
    rs, got = rows(h), {}
    want = {'search': r'^Google Search & other$', 'yt': r'^YouTube ads$', 'network': r'^Google Network$', 'subs': r'^Google subscriptions, platforms, and devices$',
            'cloud': r'^Google Cloud$', 'rev': r'^(Total r|R)evenues$', 'op': r'^(Operating income|Income from operations|Total income from operations)$',
            'ocf': r'^Net cash provided by operating activities$', 'capex': r'^Purchases of property and equipment$'}
    for k, p in want.items():
        hit = [n for nm, n in rs if re.match(p, nm) and len(n) >= 2 and abs(n[1]) > 100]
        if hit:
            got[k] = (abs(hit[0][0]), abs(hit[0][1])) if k == 'capex' else (hit[0][0], hit[0][1])
    for k, p in (('svcOp', r'^Google Services$'), ('cloudOp', r'^Google Cloud$')):   # 부문 영업이익 표
        i = next((i for i, (nm, n) in enumerate(rs) if re.match(r'^(Operating income|Operating income \(loss\)):?$', nm) and not n), None)
        if i is not None:
            hit = [n for nm, n in rs[i:i + 8] if re.match(p, nm) and len(n) >= 2]
            if hit:
                got[k] = (hit[0][0], hit[0][1])
    t = text(h)
    fc = re.search(r'Free cash flow\W+([(\-−]?\s*\$?\s*[(\-−]?[\d,]+)', t)
    yy = re.search(r'Change in revenues year over year\D*?\(?(\d+)\s*\)?\s*%\D*?\(?(\d+)', t)
    cc = re.search(r'Change in constant currency revenues year over year\s*(?:\(\s*1\s*\))?\D*?\(?(\d+)\s*\)?\s*%\D*?\(?(\d+)', t)
    return {'v': got, 'fx': (int(yy[2]) - int(cc[2])) if yy and cc else None, 'url': base(f) + ex[0], 'date': f['date'], 'fcf_txt': fc[1] if fc else None}


def clicks(q):
    end = q_end(q)
    fs = [f for f in filings() if f['form'] == '10-Q' and f['rep'] == end]
    if not fs:
        raise Later(f'{q} 10-Q 아직 없음')
    f = fs[0]
    rs = rows(get(base(f) + f['doc']))
    r = {}
    for k, p in (('pc', r'(?i)^Paid clicks change'), ('cpc', r'(?i)^Cost-per-click change'), ('imp', r'(?i)^Impressions change'), ('cpm', r'(?i)^Cost-per-impression change')):
        hit = [n for nm, n in rs if re.match(p, nm) and n]
        if hit:
            r[k] = hit[0][0]
    if 'pc' not in r or 'cpc' not in r:
        raise Bad(f'{q} 10-Q 에서 유료 클릭·단가 표를 찾지 못함')
    return r, base(f) + f['doc'], f['date']


_rob = None


def allowed(url):
    global _rob
    if _rob is None:
        _rob = urllib.robotparser.RobotFileParser()
        _rob.parse(get('https://tinuiti.com/robots.txt').splitlines())
    return _rob.can_fetch(UA, url)


PCT = r'(-?\d+(?:\.\d+)?)%'
TO = r'(?:[^%]{0,70}?from ' + PCT + r')?[^%]{0,110}?' + PCT          # "3%에서 4%로" 면 뒤의 값을 쓴다
P_CLICK = [r"\bGoogle(?:’s|'s)? (?:paid )?(?:search )?(?:ad )?click growth\b" + TO, r"\bclick growth for Google(?:’s|'s)? (?:paid )?search ads\b" + TO]
P_SPEND = [r"\bspending on Google (?:paid )?search ads\b(?:, including[^%]{0,90}?campaigns,)?" + TO, r"\bspending growth for Google search ads\b" + TO, r"\bGoogle search ad spending was up " + PCT]


def tin_parse(t):
    """본문에서 구글 검색 전체의 지출·클릭 증가율을 찾는다 (쇼핑·텍스트 광고만의 수치는 쓰지 않는다). 문장끼리 값이 다르면 Bad"""
    ss = re.split(r'(?<=[.!?])\s+(?=[A-Z])', t)
    last = lambda m: float([g for g in m.groups() if g is not None][-1])
    sp, ck = [], []
    for i, x in enumerate(ss):
        for p in P_SPEND:
            m = re.search(p, x, re.I)
            if m:
                sp.append(last(m))
                for y in ss[i:i + 3]:                              # 바로 뒤 문장의 "Click growth accelerated to 7%"
                    n = re.search(r'(?:^|, with |\bWhile )click growth\b' + TO, y, re.I)
                    if n and not re.search(r'(?i)shopping|text ad', y[:n.end()].split('click growth')[0]):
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
    name, t, url = f'Q{q[0]} {2000 + int(q[2:])}', None, None
    for u in (TIN.format(q[0], 2000 + int(q[2:])), TIN_NEW):          # 분기별 주소 → 최신 보고서 주소
        if not allowed(u):
            raise Later('Tinuiti robots.txt 가 자동 조회를 허용하지 않음')
        try:
            h = get(u)
        except Later as e:
            print('   ', e)
            continue
        ti = re.search(r'(?is)<title>(.*?)</title>', h)
        h1 = re.search(r'(?is)<h1\b.*?</h1>', h)
        if '--check' in sys.argv and u == TIN_NEW:
            print('    최신 주소 제목:', text(ti[1]) if ti else None, '|', text(h1[0]) if h1 else None)
        if name in (text(h1[0]) if h1 else '') + ' ' + (text(ti[1]) if ti else ''):
            t, url = text(h), u
            break
    if not t:
        raise Later(f'Tinuiti {name} 보고서 공개 페이지 아직 없음')
    r = tin_parse(t)
    if '--check' in sys.argv:
        r['_s'] = [s[:400] for s in re.split(r'(?<=[.!?])\s+(?=[A-Z])', t) if re.search(r'(?i)google', s) and re.search(r'(?i)click|CPC|spend', s) and '%' in s][:7]
    return r, url


def check():
    d = site()
    try:
        filings()
    except Later as e:
        print('SEC', e)
    for q in d['q'][-7:] if _sub else []:
        i = d['q'].index(q)
        try:
            R = release(q)
            bad = {k: (v[1], d[k][i]) for k, v in R['v'].items() if d[k][i] != v[1]}
            old = {k: (v[0], d[k][i - 4]) for k, v in R['v'].items() if i >= 4 and d[k][i - 4] != v[0]}
            print(q, '발표문', R['date'], f"{len(R['v'])}개 항목", '불일치' if bad else '일치', bad or '', '| 전년값 다름' if old else '', old or '', '| fx', R['fx'], '| FCF', R['fcf_txt'], d['fcf'][i])
        except (Later, Bad) as e:
            print(q, '발표문', type(e).__name__, e)
        if q[0] != '4':
            try:
                r, _, day = clicks(q)
                print(q, '10-Q', day, r, '일치' if (r['pc'], r['cpc']) == (d['pc'][i], d['cpc'][i]) else ('불일치', d['pc'][i], d['cpc'][i]))
            except (Later, Bad) as e:
                print(q, '10-Q', type(e).__name__, e)
    for q in d['q'][5:]:
        i = d['q'].index(q)
        try:
            r, _ = tinuiti(q)
            s = r.pop('_s', [])
            print(q, 'Tinuiti', r, '일치' if r.get('clicks') == d['tcl'][i] else ('불일치', d['tcl'][i]))
            if r.get('clicks') != d['tcl'][i] or 'spend' not in r or len(r['_clicks']) > 1:
                print('\n'.join('     · ' + x for x in s))
        except (Later, Bad) as e:
            print(q, 'Tinuiti', type(e).__name__, e)


if __name__ == '__main__':
    if '--check' in sys.argv:
        check()
