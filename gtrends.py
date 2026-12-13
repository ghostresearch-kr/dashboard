"""구글 트렌드 주간 검색 관심도 수집 → docs/data/gtrends.json

키워드는 아래 GT 목록에 추가. 최근 5년 주간 데이터를 통째로 받아 덮어쓴다
(구글 트렌드 값은 기간 안 최고점을 100으로 다시 맞추기 때문에 이어 붙이지 않고 전체를 새로 받는다).
같은 키워드는 MIN_HOURS 안에 다시 받지 않는다 (하루 한 번). --force 로 무시.
"""
import datetime
import http.cookiejar
import json
import os
import sys
import time
import urllib.parse
import urllib.request

GT = [
    {'k': 'birk', 'kw': 'Birkenstock', 'geo': ''},
    {'k': 'buldak', 'kw': 'Buldak', 'geo': ''},
    {'k': 'gemini', 'kw': 'Google Gemini', 'geo': ''},
]
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs', 'data', 'gtrends.json')
MIN_HOURS = 20
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/131.0.0.0 Safari/537.36')

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
opener.addheaders = [('User-Agent', UA), ('Accept-Language', 'en-US,en;q=0.9')]


def get(url, tries=4):
    for i in range(tries):
        try:
            with opener.open(url, timeout=30) as r:
                return r.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < tries - 1:
                time.sleep(20 * (i + 1))
                continue
            raise


def strip(txt):
    return json.loads(txt[txt.index('{'):])


def fetch(item):
    req = {'comparisonItem': [{'keyword': item['kw'], 'geo': item['geo'], 'time': 'today 5-y'}], 'category': 0, 'property': ''}
    ex = strip(get('https://trends.google.com/trends/api/explore?hl=en-US&tz=0&req=' + urllib.parse.quote(json.dumps(req))))
    w = next(x for x in ex['widgets'] if x['id'] == 'TIMESERIES')
    ml = strip(get('https://trends.google.com/trends/api/widgetdata/multiline?hl=en-US&tz=0&req='
                   + urllib.parse.quote(json.dumps(w['request'])) + '&token=' + w['token']))
    td = ml['default']['timelineData']
    t = [datetime.datetime.fromtimestamp(int(x['time']), datetime.timezone.utc).strftime('%Y-%m-%d') for x in td]
    v = [x['value'][0] if x.get('hasData', [True])[0] else None for x in td]
    return {'kw': item['kw'], 'geo': item['geo'], 't': t, 'v': v, 'partial': bool(td and td[-1].get('isPartial')),
            'at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}


def main():
    force = '--force' in sys.argv
    try:
        cur = json.load(open(OUT, encoding='utf-8'))
    except Exception:
        cur = {'series': {}}
    now = datetime.datetime.now(datetime.timezone.utc)
    todo = []
    for it in GT:
        s = cur['series'].get(it['k'])
        fresh = s and s.get('kw') == it['kw'] and s.get('geo') == it['geo'] and \
            (now - datetime.datetime.strptime(s['at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)).total_seconds() < MIN_HOURS * 3600
        if force or not fresh:
            todo.append(it)
    if not todo:
        print('구글 트렌드: 모두 최신 → 건너뜀')
        return 0
    try:
        get('https://trends.google.com/trends/explore?geo=US&hl=en-US')
    except Exception as e:
        print('구글 트렌드: 첫 접속 실패', e)
    ok = 0
    for it in todo:
        try:
            cur['series'][it['k']] = fetch(it)
            ok += 1
            print(f"구글 트렌드: {it['kw']} {len(cur['series'][it['k']]['t'])}주 수집")
        except Exception as e:
            print(f"구글 트렌드: {it['kw']} 실패 → {e}")
        time.sleep(5)
    if ok:
        cur['updated'] = now.strftime('%Y-%m-%dT%H:%M:%SZ')
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, 'w', encoding='utf-8') as f:
            json.dump(cur, f, ensure_ascii=False, separators=(',', ':'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
