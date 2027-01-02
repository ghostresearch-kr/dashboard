"""관세청 수출 확정치(매월 15일쯤 공개) 수집 → docs/data/ramen-export.json (삼양식품·에스앤디 주가 Driver)

- 라면(HS 1902301010) 국가별 수출, 지자체별 라면(190230)·소스(210390) 수출. 단위 천달러.
- 공공데이터포털 오픈API 를 쓰고, 인증키는 GitHub Secrets 의 DATA_GO_KR_KEY 에서만 읽으며 어디에도 출력하지 않는다.
- 지난달 값이 이미 있으면 바로 끝난다. 새 달이 나오면 최근 12개월을 함께 다시 받아 정정분도 반영한다.
- 실행 서버에 따라 관세청에 연결이 안 될 때가 있다 → 그 자리에서 끝내고 다음 예약 시간에 다시 시도.

  python customs_fetch.py                새 달이 있으면 수집
  python customs_fetch.py --months 24    지난 24개월을 다시 받음 (12개월씩 나눠 조회)
"""
import datetime as dt
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'docs', 'data', 'ramen-export.json')
BASE = 'https://apis.data.go.kr/1220000/'
KEY = urllib.parse.unquote(os.environ.get('DATA_GO_KR_KEY', '').strip())   # Encoding·Decoding 어느 쪽을 넣어도 되게
KST = dt.timezone(dt.timedelta(hours=9))
SEA = 'PH TH MY KH VN SG ID LA MM BN TL'.split()
EU = ('NL GB DE SE SI DK NO LV LT EE RO CH IE FR IT ES PL CZ BE MT UA FI RS AL PT AT GR HU BG HR SK IS LU CY MD BA MK ME '
      'AD LI MC SM GI FO XK').split()                       # 러시아·튀르키예는 기타
# (지역, 시도코드 후보, 시군구 이름) — 강원·전북은 특별자치도가 되며 코드가 바뀌어 둘 다 시도
CITY = {'WJ': (('51', '42'), '원주'), 'MY': (('48',), '밀양'), 'IS': (('52', '45'), '익산'), 'SB': (('11',), '성북')}


class NoRoute(Exception):
    """관세청 서버에 연결되지 않음"""


def call(path, **q):
    """항목 목록(dict). 주소에 키가 들어 있으므로 오류에도 주소는 출력하지 않는다"""
    url = BASE + path + '?' + urllib.parse.urlencode({'serviceKey': KEY, **q})
    for i in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                txt = r.read().decode('utf-8')
            break
        except urllib.error.HTTPError as e:
            txt = e.read().decode('utf-8', 'replace')
            if e.code < 500 or i == 2:
                break
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            if i == 2:
                raise NoRoute(f'{type(e).__name__} {getattr(e, "reason", "")}'.strip()) from None
        time.sleep(4 * (i + 1))
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        raise RuntimeError('응답 형식 오류: ' + txt[:120].replace(KEY, '***')) from None
    code = root.findtext('.//resultCode') or root.findtext('.//returnReasonCode')
    if code != '00':
        raise RuntimeError(f"{code} {root.findtext('.//resultMsg') or root.findtext('.//errMsg')}")
    time.sleep(.5)
    return [{c.tag: (c.text or '').strip() for c in it} for it in root.iter('item')]


num = lambda s: int((s or '0').replace(',', ''))
mon = lambda s: s[2:4] + '.' + s[5:7]                       # 2026.11 → 26.11


def shift(ym, n):
    k = int(ym[:4]) * 12 + int(ym[4:]) - 1 + n
    return f'{k // 12}{k % 12 + 1:02d}'


def ramen(a, b):
    """{월: {T, CN, US, EU, JP, SEA, ETC}} 천달러"""
    got = {}
    for x in call('nitemtrade/getNitemtradeList', strtYymm=a, endYymm=b, hsSgn='1902301010'):
        if x.get('statCd', '-') != '-':
            got.setdefault(mon(x['year']), {})[x['statCd']] = num(x['expDlr'])
    out = {}
    for m, c in got.items():
        v = {k: c.get(k, 0) for k in ('CN', 'US', 'JP')}
        v['EU'], v['SEA'] = sum(c.get(k, 0) for k in EU), sum(c.get(k, 0) for k in SEA)
        t = sum(c.values())
        if t:
            out[m] = {'T': round(t / 1000), **{k: round(y / 1000) for k, y in v.items()}}
            out[m]['ETC'] = out[m]['T'] - sum(out[m][k] for k in v)
    return out


def city(hs, keys, a, b):
    """{월: {지역: 천달러}}"""
    out = {}
    for k in keys:
        codes, name = CITY[k]
        for sd in codes:
            rows = [x for x in call('sigunguperprlstperacrs/getSigunguPerPrlstPerAcrs', strtYymm=a, endYymm=b, HsSgn=hs, sidoCd=sd)
                    if name in x.get('sggNm', '')]
            for x in rows:
                out.setdefault(mon(x['priodTitle']), {})[k] = num(x['expUsdAmt'])
            if rows:
                break
    return {m: v for m, v in out.items() if len(v) == len(keys)}


def main():
    now = dt.datetime.now(KST)
    last = shift(now.strftime('%Y%m'), -1)
    want = last[2:4] + '.' + last[4:]
    n = int(sys.argv[sys.argv.index('--months') + 1]) if '--months' in sys.argv else 0
    try:
        with open(OUT, encoding='utf-8') as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {'kx': {}, 'sy': {}, 'sauce': {}}
    parts = ('kx', 'sy', 'sauce')
    if not n and all(want in old[p] for p in parts):
        print(f'{want} 확정치가 이미 있음')
        return 0
    if not KEY:
        print('DATA_GO_KR_KEY 가 없음')
        return 1
    new = {p: dict(old[p]) for p in parts}
    try:
        for i in range(0, n or 12, 12):
            b = shift(last, -i)
            a = shift(b, -11)
            got = {'kx': ramen(a, b), 'sy': city('190230', ('MY', 'WJ', 'IS', 'SB'), a, b), 'sauce': city('210390', ('WJ', 'MY'), a, b)}
            for p in parts:
                for m, v in got[p].items():
                    o = old[p].get(m)
                    if o and any(abs(v[k] - o[k]) > max(5, o[k] * .005) for k in v):
                        print(f'  정정 {p} {m}: {o} → {v}')
                    new[p][m] = v
            print(f"{a}~{b}: 라면 {len(got['kx'])}개월, 지자체 라면 {len(got['sy'])}개월, 소스 {len(got['sauce'])}개월")
    except NoRoute as e:
        print(f'이 서버에서는 관세청에 연결이 안 됨 ({e}) → 다음 시간대에 다시 시도')
        return 1 if now.day >= 19 else 0                    # 공개일이 지나도 못 받으면 실패로 알림
    new = {p: dict(sorted(new[p].items())) for p in parts}
    ms = list(new['kx'])
    if len(ms) > 1 and not .4 < new['kx'][ms[-1]]['T'] / new['kx'][ms[-2]]['T'] < 2.5:
        print(f"새 달 값이 비정상이라 저장하지 않음: {ms[-2:]} {[new['kx'][m]['T'] for m in ms[-2:]]}")
        return 1
    if new == {p: old[p] for p in parts}:
        print(f'새로 공개된 달 없음 (최신 {ms[-1]})')
        return 0
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump({'updated': now.strftime('%Y-%m-%d %H:%M'), **new}, f, ensure_ascii=False, separators=(',', ':'))
    print(f"저장: 최신 {ms[-1]} 라면 {new['kx'][ms[-1]]} 지자체 {list(new['sy'].items())[-1]} 소스 {list(new['sauce'].items())[-1]}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
