"""OpenDART에서 방산 5사의 최신 정기보고서(수주상황)와 공급계약 공시를 받아 dart/ 에 저장.
인증키는 환경변수 DART_API_KEY 로만 받고, 로그·파일에 남기지 않는다."""
import io, json, os, re, sys, time, zipfile, html, urllib.parse, urllib.request, urllib.error
import xml.etree.ElementTree as ET
from datetime import date

KEY = os.environ.get('DART_API_KEY', '').strip()
API = 'https://opendart.fss.or.kr/api/'
OUT = 'dart'
CO = {'064350': '현대로템', '012450': '한화에어로스페이스', '079550': 'LIG D&A', '047810': '한국항공우주', '272210': '한화시스템'}
SINCE = '20200101'


class DartError(Exception):
    pass


def call(path, **q):
    url = API + path + '?' + urllib.parse.urlencode({'crtfc_key': KEY, **q})
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            err = f'HTTP {e.code}'
        except Exception as e:                       # 예외 문구에 주소(키 포함)가 섞일 수 있어 종류만 남김
            err = type(e).__name__
        time.sleep(3 * (n + 1))
    raise DartError(f'{path} 접속 실패: {err}')


def unzip(b, path):
    if b[:2] != b'PK':
        m = re.search(rb'<status>(\d+)</status>\s*<message>(.*?)</message>', b, re.S)
        raise DartError(f"{path}: {m.group(1).decode()} {m.group(2).decode('utf-8', 'replace')}" if m else f'{path}: 알 수 없는 응답')
    z = zipfile.ZipFile(io.BytesIO(b))
    return {n: z.read(n) for n in z.namelist()}


def dec(b):
    for enc in ('utf-8', 'cp949'):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode('utf-8', 'replace')


def listing(corp, ty):
    rows, p = [], 1
    while True:
        j = json.loads(call('list.json', corp_code=corp, bgn_de=SINCE, end_de=date.today().strftime('%Y%m%d'),
                            pblntf_ty=ty, page_no=p, page_count=100))
        if j.get('status') == '013':
            return rows
        if j.get('status') != '000':
            raise DartError(f"list.json: {j.get('status')} {j.get('message')}")
        rows += j['list']
        if p >= int(j.get('total_page', 1)):
            return rows
        p += 1
        time.sleep(.15)


def text(x):
    """표는 ' | ' 로 칸을 나눈 줄글로"""
    x = re.sub(r'(?is)<(style|script)\b.*?</\1>', '', x)
    x = re.sub(r'(?i)\s*</(td|th|te|tu)>\s*', ' | ', x)
    x = re.sub(r'(?i)</?(tr|p|table|title|section-\d|div|br|li|h\d)\b[^>]*>', '\n', x)
    x = html.unescape(re.sub(r'<[^>]+>', '', x)).replace('\xa0', ' ')
    return '\n'.join(l for l in (re.sub(r'[ \t]+', ' ', l).strip() for l in x.split('\n')) if l.strip(' |'))


def orders(t):
    """정기보고서에서 수주 관련 부분만 (본문 + 상세표)"""
    L = t.split('\n'); keep = set()
    for i, l in enumerate(L):
        if '수주' in l:
            keep.update(range(max(0, i - 6), min(len(L), i + 140)))
    return '\n'.join(L[i] for i in sorted(keep))


def save(p, v):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        f.write(v)


def main():
    if not KEY:
        print('DART_API_KEY 가 등록돼 있지 않음 — 건너뜀'); return 0
    root = ET.fromstring(next(iter(unzip(call('corpCode.xml'), 'corpCode.xml').values())))
    codes = {(e.findtext('stock_code') or '').strip(): e.findtext('corp_code') for e in root.iter('list')}
    bad = 0
    for sc, nm in CO.items():
        try:
            corp = codes[sc]
            reg = [r for r in listing(corp, 'A') if re.search('분기|반기|사업보고서', r['report_nm'])]
            sup = [r for r in listing(corp, 'I') if '공급계약' in r['report_nm']]
            save(f'{OUT}/{sc}/list.json', json.dumps(dict(name=nm, regular=reg[:12], supply=sup), ensure_ascii=False, indent=1))
            if reg:
                p = f"{OUT}/{sc}/orders_{reg[0]['rcept_no']}.txt"
                if not os.path.exists(p):
                    t = '\n'.join(text(dec(b)) for b in unzip(call('document.xml', rcept_no=reg[0]['rcept_no']), 'document.xml').values())
                    save(p, f"{nm} {reg[0]['report_nm']} {reg[0]['rcept_no']}\n" + orders(t))
            p = f'{OUT}/{sc}/supply.json'
            done = json.load(open(p, encoding='utf-8')) if os.path.exists(p) else {}
            for r in sup:
                if r['rcept_no'] in done:
                    continue
                try:
                    d = unzip(call('document.xml', rcept_no=r['rcept_no']), 'document.xml')
                    done[r['rcept_no']] = dict(date=r['rcept_dt'], title=r['report_nm'].strip(), text='\n'.join(text(dec(b)) for b in d.values())[:6000])
                except DartError as e:
                    print(nm, r['rcept_no'], e)
                time.sleep(.15)
            save(p, json.dumps(dict(sorted(done.items(), reverse=True)), ensure_ascii=False, indent=1))
            print(f'{nm}: 정기보고서 {len(reg)}건, 공급계약 공시 {len(sup)}건 (저장 {len(done)}건)')
        except (DartError, KeyError) as e:
            bad += 1; print(f'{nm}: {type(e).__name__} {e}')
    return 1 if bad else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except DartError as e:
        print(e); sys.exit(1)
