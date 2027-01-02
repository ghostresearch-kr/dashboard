"""브랜드 주간 검색 관심도(Google Trends) 수집 → docs/data/brand-trends.json ('트렌드' 탭)

브랜드 추가·삭제는 brand_list.json 만 고치면 된다 (kw = 구글 트렌드 검색어).

- 전세계·최근 12개월 주간 값. 값은 브랜드마다 1년 최고점을 100으로 맞춘 지수라 매번 통째로 새로 받는다.
- 한 주는 일요일 시작(UTC). 시작 4일이 지난 주부터 '집계 중'(partial)으로 싣고, 주가 끝나면 확정치로 다시 받는다.
- 받은 것은 trends/brand-raw.json 에 바로 저장. 막히면 그 자리에서 멈추고 다음 실행이 못 받은 브랜드만 이어 받는다.

  python brand_trends.py                수집 + 저장
  python brand_trends.py --out DIR      사이트 파일은 그대로 두고 DIR 에만 저장, 사이트 값과 비교 출력 (시험용)
"""
import datetime as dt
import http.cookiejar
import json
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
        except (urllib.error.URLError, TimeoutError):
            if i == 2:
                raise
            time.sleep(5)


def api(path, req, **kw):
    q = {'hl': 'en-US', 'tz': '0', 'req': json.dumps(req), **kw}
    txt = get(API + path + '?' + urllib.parse.urlencode(q))
    return json.loads(txt[txt.index('{'):])


def fetch(kw, span='today 12-m'):
    ex = api('explore', {'comparisonItem': [{'keyword': kw, 'geo': '', 'time': span}], 'category': 0, 'property': ''})
    w = next(x for x in ex['widgets'] if x['id'] == 'TIMESERIES')
    td = api('widgetdata/multiline', w['request'], token=w['token'])['default']['timelineData']
    day = lambda x: dt.datetime.fromtimestamp(int(x['time']), UTC).strftime('%Y-%m-%d')
    v = {day(x): x['value'][0] for x in td}
    if len(v) < 40 or not any(v.values()):
        raise ValueError(f'값이 비었거나 짧음 ({len(v)}주)')
    return {'v': v, 'part': [day(x) for x in td if x.get('isPartial')]}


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
    if not s or s['kw'] != kw or s['wk'] != wk:
        return False
    return s['final'] and wk not in s['part'] if final else True


def build(brands, raw, wk, final, now):
    have = [(b, raw[b['k']]) for b in brands if raw.get(b['k'], {}).get('kw') == b['kw']]
    x = sorted({d for _, s in have for d in s['v'] if d <= wk})[-53:]
    cats = list(dict.fromkeys(b['cat'] for b in brands))
    return {'asOf': x[-1], 'run': now.astimezone(KST).strftime('%Y-%m-%d'), 'geo': '전세계',
            'partial': not final or any(wk in s['part'] for _, s in have if s['wk'] == wk),
            'updated': now.astimezone(KST).strftime('%Y-%m-%d %H:%M'), 'cats': cats, 'x': x,
            'brands': [{**{k: b[k] for k in ('k', 'label', 'cat', 'kw')}, 'v': [s['v'].get(d) for d in x]} for b, s in have]}


def trend(v):
    """(추세 %, TOP3에서 빼는지) — 트렌드 탭 gtStats 와 같은 계산: 최근 4주 중앙값을 그 앞 12주 중앙값과 비교"""
    md = lambda a: statistics.median(a) if (a := [x for x in a if x is not None]) else None
    r, b = md(v[-4:]), md(v[-16:-4])
    sparse = sum(x == 0 for x in v) > 8          # 검색량이 적어 받을 때마다 값이 크게 달라짐
    hi = max(r or 0, b or 0)
    ok = not sparse and r is not None and b is not None and hi >= 5
    return ((r - b) / max(b, 10) * 100 if ok else None), sparse or hi < 20


def compare(old, new):
    """지금 사이트에 있는 값과 겹치는 주끼리 비교 (시험용 출력)"""
    o = {b['k']: b['v'] for b in old['brands']}
    print(f"비교: 사이트 {old['asOf']} ({old['updated']}) ↔ 이번 {new['asOf']}")
    rank = {'사이트': [], '이번': []}
    for b in new['brands']:
        if b['k'] not in o:
            continue
        a, c = dict(zip(old['x'], o[b['k']])), dict(zip(new['x'], b['v']))
        ds = [d for d in new['x'] if a.get(d) is not None and c.get(d) is not None]
        A, C = [a[d] for d in ds], [c[d] for d in ds]
        (m0, t0), (m1, t1) = trend(A), trend(C)
        pc = lambda m: '   –' if m is None else f'{m:+4.0f}%'
        rank['사이트'] += [] if t0 else [(m0, b['label'])]
        rank['이번'] += [] if t1 else [(m1, b['label'])]
        print(f"  {b['label']:<13} {len(ds)}주 상관 {statistics.correlation(A, C):.3f} 평균차 {sum(abs(x - y) for x, y in zip(A, C)) / len(ds):4.1f}"
              f" 마지막 {A[-1]:>3}→{C[-1]:>3} 추세 {pc(m0)}→{pc(m1)}{' (검색량 적음)' if t1 else ''}")
    for k, r in rank.items():
        r.sort(reverse=True)
        print(f"  {k}: 강세 {', '.join(n for _, n in r[:3])} / 약세 {', '.join(n for _, n in r[:-4:-1])}")


def dump5(brands):
    """최근 5년 주간 값을 기록에 출력 (계절성 확인용)"""
    for i, b in enumerate(brands):
        if i:
            time.sleep(random.uniform(*GAP))
        try:
            v = fetch(b['kw'], 'today 5-y')['v']
            print('5Y|' + b['k'] + '|' + min(v) + '|' + ','.join(str(v[d]) for d in sorted(v)))
        except Blocked:
            print('제한됨'); break
        except Exception as e:
            print('실패', b['k'], type(e).__name__, e)


def main():
    if '--dump5' in sys.argv:
        get('https://trends.google.com/trends/explore?hl=en-US')
        return dump5(load(LIST, []))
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
        print(f"  {b['label']}: {s['v'].get(wk)}")
    miss = [b['label'] for b in brands if raw.get(b['k'], {}).get('wk') != wk or raw[b['k']]['kw'] != b['kw']]
    print(f"{got}개 수집, {time.time() - t0:.0f}초" + (f" · 아직 못 받음: {', '.join(miss)}" if miss else ''))
    if len(brands) - len(miss) < len(brands) * MIN_SHARE:
        print('받은 브랜드가 적어 사이트 파일은 그대로 둠')
        return 1
    if got:
        new = build(brands, raw, wk, final, now)
        if test:
            compare(load(OUT, None) or new, new)
        save(outp, new, separators=(',', ':'))
        print('저장:', os.path.relpath(outp, HERE))
    return 0


if __name__ == '__main__':
    sys.exit(main())
