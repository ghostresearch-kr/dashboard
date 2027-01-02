"""브랜드 주간 검색 관심도(Google Trends) 수집 → docs/data/brand-trends.json ('트렌드' 탭, 텔레그램 카드)

브랜드 추가·삭제는 brand_list.json 만 고치면 된다 (kw = 구글 트렌드 검색어).
season: true = 계절을 타는 브랜드 → 추세를 작년 같은 4주와 비교. false = 직전 12주와 비교. 안 적으면 5년치로 자동 판정.

- 전세계·최근 5년 주간 값을 받아 최근 1년(계절 브랜드는 작년 같은 주 포함)만 최고점 100으로 맞춰 싣는다.
  구글 지수는 받을 때마다 기준이 바뀌므로 이어 붙이지 않고 매번 통째로 새로 받는다.
- 한 주는 일요일 시작(UTC). 시작 4일이 지난 주부터 '집계 중'(partial)으로 싣고, 주가 끝나면 확정치로 다시 받는다.
- 받은 것은 trends/brand-raw.json 에 바로 저장. 막히면 그 자리에서 멈추고 다음 실행이 못 받은 브랜드만 이어 받는다.

  python brand_trends.py                수집 + 저장
  python brand_trends.py --season       저장된 5년치로 계절성 점수 출력 (0.55 이상이면 계절 브랜드)
  python brand_trends.py --kw "a,b;c,d"  검색어 후보끼리 검색량 비교 (세미콜론으로 묶음 구분)
  python brand_trends.py --out DIR      사이트 파일은 그대로 두고 DIR 에만 저장, 사이트 값과 비교 출력 (시험용)
"""
import datetime as dt
import http.client
import http.cookiejar
import json
import math
import os
import random
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
LIST = os.path.join(HERE, 'brand_list.json')
RAW = os.path.join(HERE, 'trends', 'brand-raw.json')
OUT = os.path.join(HERE, 'docs', 'data', 'brand-trends.json')
UTC = dt.timezone.utc
KST = dt.timezone(dt.timedelta(hours=9))
API = 'https://trends.google.com/trends/api/'
GAP = (8, 14)        # 브랜드 사이 쉬는 시간(초)
MIN_DAYS = 4         # 이만큼 지난 주부터 실음
SEASON_MIN = 0.55    # 계절성 점수가 이 이상이면 작년 대비로 비교
MIN_SHARE = 0.7      # 이번 회차에 이만큼은 받아야 사이트에 올림
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/131.0.0.0 Safari/537.36')


class Blocked(Exception):
    """구글이 요청을 제한함 (HTTP 429)"""


opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
opener.addheaders = [('User-Agent', UA), ('Accept-Language', 'en-US,en;q=0.9')]


def get(url):
    for i in range(3):
        try:
            with opener.open(url, timeout=30) as r:
                return r.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            if e.code == 429:
                if i == 2:
                    raise Blocked()
                time.sleep(45 * (i + 1))
            elif e.code >= 500 and i < 2:
                time.sleep(5)
            else:
                raise
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            if i == 2:
                raise
            time.sleep(5)


def api(path, req, **kw):
    q = {'hl': 'en-US', 'tz': '0', 'req': json.dumps(req), **kw}
    txt = get(API + path + '?' + urllib.parse.urlencode(q))
    return json.loads(txt[txt.index('{'):])


def compare_kw(groups):
    """검색어 후보끼리 검색량 비교 (묶음마다 같은 눈금, 5개까지). 브랜드를 추가할 때 kw 고르는 용도. 국가는 kw@CN 처럼"""
    for i, g in enumerate(groups):
        if i:
            time.sleep(random.uniform(*GAP))
        ex = api('explore', {'comparisonItem': [{'keyword': k.split('@')[0], 'geo': (k.split('@') + [''])[1], 'time': 'today 5-y'} for k in g],
                             'category': 0, 'property': ''})
        print('묶음:', ' / '.join(g))
        w = next((x for x in ex['widgets'] if x['id'] == 'TIMESERIES'), None)
        td = api('widgetdata/multiline', w['request'], token=w['token'])['default']['timelineData'] if w else []
        if not td:
            print('  비교할 값 없음 (전세계와 국가를 한 묶음에 섞으면 안 됨)')
            continue
        for j, k in enumerate(g):
            v = [x['value'][j] for x in td]
            yr = [statistics.fmean(v[max(0, len(v) - 52 * (n + 1)):len(v) - 52 * n]) for n in range(4, -1, -1)]
            c = season_score(v)
            print(f"  {k:<24} 연평균 {' → '.join(f'{y:.1f}' for y in yr)} · 최근 4주 {v[-4:]} · 최근 1년 0인 주 {v[-52:].count(0)} · 계절성 {'–' if c is None else f'{c:.2f}'}")


def fetch(kw):
    ex = api('explore', {'comparisonItem': [{'keyword': kw, 'geo': '', 'time': 'today 5-y'}], 'category': 0, 'property': ''})
    w = next(x for x in ex['widgets'] if x['id'] == 'TIMESERIES')
    td = api('widgetdata/multiline', w['request'], token=w['token'])['default']['timelineData']
    day = lambda x: dt.datetime.fromtimestamp(int(x['time']), UTC).strftime('%Y-%m-%d')
    v = [x['value'][0] for x in td]
    if len(v) < 200 or not any(v):
        raise ValueError(f'값이 비었거나 짧음 ({len(v)}주)')
    return {'x0': day(td[0]), 'v': v, 'part': [day(x) for x in td if x.get('isPartial')]}


def target(now):
    """이번 회차의 마지막 주(일요일)와 그 주가 끝났는지"""
    sun = (now - dt.timedelta(days=(now.weekday() + 1) % 7)).date()
    if (now.date() - sun).days >= MIN_DAYS:
        return sun.isoformat(), False
    return (sun - dt.timedelta(days=7)).isoformat(), True


def load(p, d):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def save(p, obj, **kw):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, **kw)
    os.replace(p + '.tmp', p)


def done(s, kw, wk, final):
    """이번 회차 값이 이미 있는지. 확정 회차인데 그 주가 아직 집계 중으로 나왔으면 다시 받는다"""
    if not s or 'x0' not in s or s['kw'] != kw or s['wk'] != wk:
        return False
    return s['final'] and wk not in s['part'] if final else True


def weeks(s):
    d0 = dt.date.fromisoformat(s['x0'])
    return {(d0 + dt.timedelta(days=7 * i)).isoformat(): v for i, v in enumerate(s['v'])}


def season_score(v):
    """해마다 같은 모양이 되풀이되는 정도: 52주씩 끊은 연도별 흐름끼리의 상관계수 중앙값 (3년 미만이면 None)"""
    ys = []
    for e in range(len(v), 51, -52):
        a = v[e - 52:e]
        if statistics.median(a) < 4 or a.count(0) > 3:
            continue
        a = [math.log(max(statistics.fmean(a[max(0, i - 2):i + 3]), .5)) for i in range(52)]
        k, c = statistics.linear_regression(range(52), a)
        ys.append([y - k * i - c for i, y in enumerate(a)])
    if len(ys) < 3:
        return None
    return statistics.median(statistics.correlation(p, q) for i, p in enumerate(ys) for q in ys[i + 1:])


def trend(v, ly=None):
    """(추세 %, TOP3에서 빼는지): 최근 4주 중앙값을 작년 같은 4주(ly가 있으면) 또는 직전 12주와 비교"""
    md = lambda a: statistics.median(a) if (a := [x for x in a if x is not None]) else None
    r, b = md(v[-4:]), md(ly[-4:] if ly else v[-16:-4])
    sparse = sum(x == 0 for x in v) > 8          # 검색량이 적어 받을 때마다 값이 크게 달라짐
    hi = max(r or 0, b or 0)
    ok = not sparse and r is not None and b is not None and hi >= 5
    return (round((r - b) / max(b, 10) * 100, 1) if ok else None), sparse or hi < 20


def build(brands, raw, wk, final, now):
    end = dt.date.fromisoformat(wk)
    x = [(end - dt.timedelta(days=7 * i)).isoformat() for i in range(52, -1, -1)]
    back = [(end - dt.timedelta(days=7 * (i + 52))).isoformat() for i in range(52, -1, -1)]
    out, stale = [], []          # stale = 확정 회차인데 아직 확정치를 못 받은 브랜드
    for b in brands:
        s = raw.get(b['k'])
        if not s or s['kw'] != b['kw'] or 'x0' not in s:
            continue
        w = weeks(s)
        season = b.get('season')
        if season is None:
            season = (season_score(s['v']) or 0) >= SEASON_MIN
        v, ly = [w.get(d) for d in x], [w.get(d) for d in back] if season else None
        top = max([a for a in v + (ly or []) if a is not None], default=0)
        if not top:
            continue
        fit = lambda a: [None if y is None else y / top * 100 for y in a]
        v, ly = fit(v), ly and fit(ly)
        m, thin = trend(v, ly)
        if final and not done(s, b['kw'], wk, final):
            stale.append(b['label'])
        rec = {**{k: b[k] for k in ('k', 'label', 'cat', 'kw')}, 'base': 'ly' if season else '12w', 'm': m, 'thin': thin,
               'v': [None if y is None else round(y) for y in v]}
        if season:
            rec['ly'] = [None if y is None else round(y) for y in ly]
        out.append(rec)
    return {'asOf': wk, 'run': now.astimezone(KST).strftime('%Y-%m-%d'), 'geo': '전세계', 'partial': not final or bool(stale), 'final': final, 'stale': stale,
            'updated': now.astimezone(KST).strftime('%Y-%m-%d %H:%M'), 'cats': list(dict.fromkeys(b['cat'] for b in brands)),
            'x': x, 'brands': out}


def compare(old, new):
    """지금 사이트에 있는 값과 비교 (시험용 출력)"""
    o = {b['k']: b for b in old['brands']}
    pc = lambda m: '   –' if m is None else f'{m:+4.0f}%'
    print(f"비교: 사이트 {old['asOf']} ({old['updated']}) → 이번 {new['asOf']}")
    for b in sorted(new['brands'], key=lambda b: -1e9 if b['m'] is None else b['m'], reverse=True):
        a = o.get(b['k'], {})
        p = [(u, w) for u, w in zip(dict(zip(old['x'], a.get('v', []))).values(), b['v']) if u is not None and w is not None]
        cor = f'{statistics.correlation(*zip(*p)):.3f}' if old['x'] == new['x'] and len(p) > 40 else '–'
        print(f"  {b['label']:<13} {'작년 대비' if b['base'] == 'ly' else '12주 대비'} {pc(b['m'])} (사이트 {pc(a.get('m', trend(a['v'])[0] if a else None))})"
              f" · 1년 흐름 상관 {cor}{' · 검색량 적음' if b['thin'] else ''}")


def main():
    if '--kw' in sys.argv:
        get('https://trends.google.com/trends/explore?hl=en-US')
        return compare_kw([[k.strip() for k in g.split(',') if k.strip()][:5] for g in sys.argv[sys.argv.index('--kw') + 1].split(';')])
    if '--season' in sys.argv:
        raw = load(RAW, {})
        for b in load(LIST, []):
            c = season_score(raw[b['k']]['v']) if 'x0' in raw.get(b['k'], {}) else None
            print(f"  {b['label']:<13} {'자료 3년 미만' if c is None else f'{c:5.2f}'}  season: {b.get('season', '자동')}")
        return 0
    test = sys.argv[sys.argv.index('--out') + 1] if '--out' in sys.argv else None
    rawp, outp = (os.path.join(test, 'brand-raw.json'), os.path.join(test, 'brand-trends.json')) if test else (RAW, OUT)
    now = dt.datetime.now(UTC)
    wk, final = target(now)
    brands = load(LIST, [])
    raw = load(rawp, {})
    todo = [b for b in brands if not done(raw.get(b['k']), b['kw'], wk, final)]
    print(f"기준 주 {wk} ({'확정' if final else '집계 중'}) · 받을 브랜드 {len(todo)}/{len(brands)}")
    if not todo:
        return 0
    t0, got = time.time(), 0
    try:
        get('https://trends.google.com/trends/explore?hl=en-US')
    except Exception as e:
        print('첫 접속 실패:', type(e).__name__, e)
    for i, b in enumerate(todo):
        if i:
            time.sleep(random.uniform(*GAP))
        try:
            s = fetch(b['kw'])
        except Blocked:
            print(f"  {b['label']}: 구글이 요청을 제한함 → 여기서 멈추고 다음 실행 때 이어 받음")
            break
        except Exception as e:
            print(f"  {b['label']}: 실패 {type(e).__name__} {e}")
            continue
        raw[b['k']] = {'kw': b['kw'], 'wk': wk, 'final': final, 'at': now.strftime('%Y-%m-%dT%H:%M:%SZ'), **s}
        save(rawp, raw, separators=(',', ':'))
        got += 1
        print(f"  {b['label']}: {weeks(s).get(wk)}")
    miss = [b['label'] for b in brands if not done(raw.get(b['k']), b['kw'], wk, final)]
    print(f"{got}개 수집, {time.time() - t0:.0f}초" + (f" · 아직 못 받음: {', '.join(miss)}" if miss else ''))
    if len(brands) - len(miss) < len(brands) * MIN_SHARE:
        print('받은 브랜드가 적어 사이트 파일은 그대로 둠 → 다음 실행 때 이어 받음')
        return 1 if now.astimezone(KST).weekday() in (1, 5) else 0    # 회차의 마지막 시간대(화·토)에도 모자라면 실패로 알림
    if got:
        new = build(brands, raw, wk, final, now)
        if test:
            compare(load(OUT, None) or new, new)
        save(outp, new, separators=(',', ':'))
        print('저장:', os.path.relpath(outp, HERE))
    return 0


if __name__ == '__main__':
    sys.exit(main())
