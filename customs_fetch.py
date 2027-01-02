"""관세청 수출 확정치(매월 15일쯤 공개) 수집 → docs/data/ramen-export.json (삼양식품·에스앤디 주가 Driver)

- 라면(HS 1902301010) 국가별 수출, 지자체별 라면(190230)·소스(210390) 수출. 단위 천달러.
- 공공데이터포털 오픈API 를 쓰고, 인증키는 GitHub Secrets 의 DATA_GO_KR_KEY 에서만 읽으며 어디에도 출력하지 않는다.
- 지난달 값이 이미 있으면 바로 끝난다. 새 달이 나오면 최근 12개월을 함께 다시 받아 정정분도 반영한다.
- 실행 서버에 따라 관세청에 연결이 안 될 때가 있다 → 받은 것만 저장하고, 못 받은 것은 다음 예약 시간에 다시 시도.
- 실패(메일 알림)는 인증키 문제, 값 이상, 마지막 예약일(22일)까지 못 받은 경우에만 낸다.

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


LAST_DAY = 22                                              # 예약이 끝나는 날
KEY_ERR = {'20', '30', '31', '32'}                         # 키 없음·미등록·만료·미등록 IP
NO_DATA = {'03'}


class Later(Exception):
    """연결이 안 되거나 관세청 쪽 일시 오류 — 다음 시간대에 다시 시도"""


class KeyErr(Exception):
    """인증키를 확인해야 함"""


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
                raise Later(f'연결 안 됨: {type(e).__name__} {getattr(e, "reason", "")}'.strip()) from None
        time.sleep(4 * (i + 1))
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        raise Later('응답이 XML 이 아님: ' + ' '.join(txt[:120].split()).replace(KEY, '***')) from None
    code = (root.findtext('.//resultCode') or root.findtext('.//returnReasonCode') or '').strip()
    if code in NO_DATA:
        return []
    if code != '00':
        msg = f"{code or '코드 없음'} {root.findtext('.//resultMsg') or root.findtext('.//errMsg') or ''}".strip()
        raise (KeyErr if code in KEY_ERR else Later)(msg)
    time.sleep(.5)
    return [{c.tag: (c.text or '').strip() for c in it} for it in root.iter('item')]


num = lambda s: int((s or '0').replace(',', ''))
mon = lambda s: s[2:4] + '.' + s[5:7]                       # 2026.11 → 26.11


def shift(ym, n):
    k = int(ym[:4]) * 12 + int(ym[4:]) - 1 + n
    return f'{k // 12}{k % 12 + 1:02d}'


def m2(m, n):
    k = shift('20' + m.replace('.', ''), n)
    return k[2:4] + '.' + k[4:]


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
    """{월: {지역: 천달러}} — 그 시도의 다른 시군구는 나왔는데 해당 도시만 없으면 그 달 수출이 0인 것"""
    out = {}
    for k in keys:
        codes, name = CITY[k]
        for sd in codes:
            rows = [x for x in call('sigunguperprlstperacrs/getSigunguPerPrlstPerAcrs', strtYymm=a, endYymm=b, HsSgn=hs, sidoCd=sd)
                    if len(x.get('priodTitle', '')) == 7 and x.get('sggNm', '-') not in ('', '-')]
            for x in rows:
                out.setdefault(mon(x['priodTitle']), {}).setdefault(k, 0)
            for x in rows:
                if name in x['sggNm']:
                    out[mon(x['priodTitle'])][k] = num(x['expUsdAmt'])
            if rows:
                break
    return {m: v for m, v in out.items() if len(v) == len(keys) and any(v.values())}


PARTS = {'kx': ('국가별 라면', ramen),
         'sy': ('지자체 라면', lambda a, b: city('190230', ('MY', 'WJ', 'IS', 'SB'), a, b)),
         'sauce': ('소스', lambda a, b: city('210390', ('WJ', 'MY'), a, b))}
total = lambda v: v.get('T') or sum(v.values())


def update(old, last, n):
    """(새 자료, 못 받은 이유, 이상한 값). n = 다시 받을 개월 수 (0이면 지난달이 없는 항목만 12개월)"""
    want, new, why, bad = last[2:4] + '.' + last[4:], {p: dict(old.get(p) or {}) for p in PARTS}, [], []
    for p, (name, get) in PARTS.items():
        if not n and want in new[p]:
            continue
        for i in range(0, n or 12, 12):
            b = shift(last, -i)
            try:
                got = get(shift(b, -11), b)
            except Later as e:
                why.append(f'{name}: {e}')
                if 'timed out' in str(e):        # 이 서버에서는 아예 연결이 안 됨 → 나머지도 시도하지 않음
                    return {q: dict(sorted(new[q].items())) for q in new}, why, bad
                break
            for m, v in sorted(got.items()):
                o = new[p].get(m)
                if o and not .7 < total(v) / max(total(o), 1) < 1.3:
                    bad.append(f'{name} {m} 과거 값이 크게 바뀜: {o} → {v}')
                    continue
                if o and any(abs(v[k] - o[k]) > max(5, o[k] * .005) for k in v):
                    print(f'  정정 {name} {m}: {o} → {v}')
                prev = new[p].get(m2(m, -1)) or got.get(m2(m, -1))
                if not o and prev and not .3 < total(v) / max(total(prev), 1) < 3.5:
                    bad.append(f'{name} {m} 값이 전달과 너무 다름: {prev} → {v}')
                    continue
                new[p][m] = v
            print(f"  {name} {shift(b, -11)}~{b}: {len(got)}개월, 최신 {max(got) if got else '없음'}")
        new[p] = dict(sorted(new[p].items()))
    return new, why, bad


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
    lack = lambda d: [PARTS[p][0] for p in PARTS if want not in (d.get(p) or {})]
    if not n and not lack(old):
        print(f'{want} 확정치가 이미 있음')
        return 0
    if not KEY:
        print('DATA_GO_KR_KEY 가 없음 → GitHub Secrets 확인')
        return 1
    try:
        new, why, bad = update(old, last, n)
    except KeyErr as e:
        print(f'인증키 문제: {e} → 공공데이터포털에서 활용기간·승인 상태 확인')
        return 1
    for w in bad:
        print('확인 필요, 이 달은 원래 값 유지 —', w)
    for w in why:
        print('못 받음 —', w)
    if any(new[p] != (old.get(p) or {}) for p in PARTS):
        with open(OUT, 'w', encoding='utf-8') as f:
            json.dump({'updated': now.strftime('%Y-%m-%d %H:%M'), **new}, f, ensure_ascii=False, separators=(',', ':'))
        print('저장:', ' · '.join(f'{PARTS[p][0]} {max(new[p])} {new[p][max(new[p])]}' for p in PARTS if new[p]))
    else:
        print('새 값 없음')
    left = lack(new)
    print(f"{want} 아직 없음: {', '.join(left)} → 다음 시간대에 다시 시도" if left else f'{want} 모두 있음')
    return 1 if bad or (left and now.day >= LAST_DAY) else 0


if __name__ == '__main__':
    sys.exit(main())
