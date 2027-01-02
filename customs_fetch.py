"""관세청 수출 확정치(매월 15일쯤 공개) 수집 — 공공데이터포털 오픈API

인증키는 GitHub Secrets 의 DATA_GO_KR_KEY 에서만 읽고 어디에도 출력하지 않는다.
"""
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BASE = 'https://apis.data.go.kr/1220000/'
KEY = urllib.parse.unquote(os.environ.get('DATA_GO_KR_KEY', '').strip())   # Encoding·Decoding 어느 쪽을 넣어도 되게


def call(path, **q):
    """항목 목록(dict). 오류면 코드와 설명만 담아 예외 (주소에 키가 있으므로 주소는 절대 출력하지 않음)"""
    url = BASE + path + '?' + urllib.parse.urlencode({'serviceKey': KEY, **q})
    for i in range(3):
        try:
            with urllib.request.urlopen(url, timeout=25) as r:
                txt = r.read().decode('utf-8')
            break
        except urllib.error.HTTPError as e:
            txt = e.read().decode('utf-8', 'replace')
            if e.code < 500 or i == 2:
                break
        except (urllib.error.URLError, TimeoutError) as e:
            if i == 2:
                raise RuntimeError(f"접속 실패 {type(e).__name__} {getattr(e, 'reason', '')}") from None
        time.sleep(5 * (i + 1))
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        raise RuntimeError('응답 형식 오류: ' + txt[:120].replace(KEY, '***')) from None
    code = root.findtext('.//resultCode') or root.findtext('.//returnReasonCode')
    if code != '00':
        raise RuntimeError(f"{code} {root.findtext('.//resultMsg') or root.findtext('.//errMsg')} {root.findtext('.//returnAuthMsg') or ''}")
    return [{c.tag: (c.text or '').strip() for c in it} for it in root.iter('item')]


def probe(ym):
    print('키 등록:', '있음' if KEY else '없음')
    for name, path, q in [('품목·국가별 (국가 생략)', 'nitemtrade/getNitemtradeList', {'hsSgn': '1902301010'}),
                          ('품목·국가별 (미국)', 'nitemtrade/getNitemtradeList', {'hsSgn': '1902301010', 'cntyCd': 'US'})] + \
            [(f'시군구 {hs} {sd}', 'sigunguperprlstperacrs/getSigunguPerPrlstPerAcrs', {'HsSgn': hs, 'sidoCd': sd})
             for hs in ('190230', '210390') for sd in ('11', '42', '51', '45', '52', '48')]:
        try:
            it = call(path, strtYymm=ym, endYymm=ym, **q)
            print(f'== {name}: {len(it)}건', it[0] if it else '')
            if 'cntyCd' not in q and 'sidoCd' not in q:
                print(' / '.join('|'.join(x.get(k, '') for k in ('year', 'statCd', 'statCdCntnKor1', 'expDlr', 'expWgt')) for x in it))
            elif 'sidoCd' in q:
                print(' / '.join('|'.join(v for v in x.values()) for x in it if any(w in ' '.join(x.values()) for w in ('원주', '밀양', '익산', '성북', '총계'))))
        except RuntimeError as e:
            print(f'== {name}: 실패 {e}')
            if '접속 실패' in str(e):
                print('접속이 안 돼 여기서 멈춤')
                return 1
        time.sleep(1)


if __name__ == '__main__':
    if '--probe' in sys.argv:
        sys.exit(probe(sys.argv[sys.argv.index('--probe') + 1]))
