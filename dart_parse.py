"""dart/*/supply.json 의 공급계약 공시를 계약 단위로 묶고(정정·해지 포함) 분기보고서 진행률 표를 읽어
docs/data/dart-orders.json 으로 저장. 화면은 이 파일로 수주 표를 갱신한다."""
import difflib, glob, json, os, re
from datetime import date, datetime

CODES = ['064350', '012450', '079550', '047810', '272210']


def fields(t):
    """정정공시는 뒤쪽의 '정정 후 전문'만 읽는다"""
    i = max(t.rfind(k) for k in ('판매ㆍ공급계약 구분', '판매·공급계약 구분', '판매ㆍ공급계약 해지내용', '1. 판매ㆍ공급계약'))
    b = t[max(i, 0):]

    def g(p):
        m = re.search(p, b, re.S)
        v = re.sub(r'\s+', ' ', m.group(1)).strip() if m else ''
        return '' if v in ('-', '- -') else v
    amt = g(r'계약금액\s*\(?원?\)?\s*\|\s*([\d,]+|-)') or g(r'해지금액\s*\(?원?\)?\s*\|\s*([\d,]+|-)')
    return dict(nm=g(r'(?:체결계약명|세부내용|계약내용)\s*\|\s*([^|]*?)\s*\|'), amt=round(int(amt.replace(',', '')) / 1e8) if amt.replace(',', '').isdigit() and int(amt.replace(',', '')) else None,
                cp=g(r'계약상대(?:방)?\s*\|\s*([^|]*?)\s*\|'), ar=g(r'공급지역\s*\|\s*([^|]*?)\s*\|'),
                st=g(r'시작일\s*\|\s*([\d-]+)'), en=g(r'종료일\s*\|\s*([\d-]+)'),
                dt=g(r'계약\s*\(수주\)\s*일자?\s*\|\s*([\d-]+)'))


def norm(s):
    return re.sub(r'[^0-9A-Za-z가-힣]', '', re.sub(r'\(Derivative Contract\)|\[수정계약\]', '', s))


def sim(a, b):
    a, b = norm(a), norm(b)
    return 1 if a and a == b else difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0


def contracts(sup):
    out = []
    for r, v in sorted(sup.items()):
        t = v['text']; f = fields(t); f.update(r=r, d=v['date'], x='해지' in v['title'], c='정정' in v['title'])
        prev = re.search(r'정정관련 공시서류제출일\s*\|\s*([\d.\-]+)', t)
        prev = re.sub(r'\D', '', prev.group(1)) if prev else ''
        best = None
        for g in out:
            l = g[-1]
            s = sim(f['nm'], l['nm']); same = f['dt'] and f['dt'] in {h['dt'] for h in g}
            linked = prev and any(abs((datetime.strptime(prev, '%Y%m%d') - datetime.strptime(h['d'], '%Y%m%d')).days) <= 4 for h in g) if len(prev) == 8 else False
            blank = not f['nm'] or not l['nm']
            if f['x']:
                sc = 3 if same and (s > .4 or blank) else 2.5 if f['st'] and f['st'] == l['st'] else 0
            elif s == 1 and same:
                sc = 4
            elif f['c'] and linked and (same or s > .6) and (s > .45 or blank):
                sc = 3 + s
            elif f['c'] and same and s > .6:
                sc = 2 + s
            elif f['c'] and same and not f['x'] and blank and not (f['nm'] == l['nm'] == ''):
                sc = 2
            else:
                sc = 0
            if sc > (best[0] if best else 0):
                best = (sc, g)
        (best[1] if best else out.append([]) or out[-1]).append(f)
    res = {}
    for g in out:
        l = g[-1]; pick = lambda k: next((h[k] for h in reversed(g) if h[k]), '')
        h = []
        for q in g:
            if not h or (q['amt'], q['en'], q['x']) != (h[-1][1], h[-1][2], h[-1][3]):
                h.append([q['d'], q['amt'], q['en'], q['x']])
        res[g[0]['r']] = dict(nm=pick('nm'), cp=pick('cp'), ar=pick('ar'), dt=pick('dt'), st=pick('st'), en=l['en'] or ('' if not l['x'] else pick('en')),
                              amt=pick('amt') or None, first=g[0]['d'], last=l['d'], lr=l['r'], new=not g[0]['c'], x=l['x'], h=[x[:3] for x in h])
    return res


def progress(code):
    """현대로템 분기보고서의 '진행률적용 수주 상황' (철도 계약별)"""
    fs = sorted(glob.glob(f'dart/{code}/orders_*.txt'))
    if not fs:
        return None
    return next((p for p in map(read_progress, reversed(fs)) if p), None)


def read_progress(f):
    t = open(f, encoding='utf-8').read(); num = lambda x: 0 if x == '-' else int(x.replace(',', ''))
    rows = {}
    for k, d0, d1, a, dl, bl in re.findall(r'^(철도\w+) \| (\S+) \| (\S+) \| - \| ([\d,]+) \| - \| ([\d,]+|-) \| - \| ([\d,]+|-)', t, re.M):
        rows[k[2:]] = [d0, d1, num(a), num(dl), num(bl), None, '']
    for k, cp, pr in re.findall(r'^현대로템 \| 철도(\w+) \| ([^|\n]+?) \| \S+ \| \S+ \| [\d,]+ \| (\d+) \|', t, re.M):
        if k in rows:
            rows[k][5], rows[k][6] = int(pr), cp
    asof = re.search(r'\((\d{4}\.\d{2})\)', t[:200])
    return dict(asof=asof.group(1), rcept=os.path.basename(f)[7:21], rows=rows) if asof and len(rows) >= 20 else None


def main():
    p = 'docs/data/dart-orders.json'; co = {}
    for c in CODES:
        f = f'dart/{c}/supply.json'
        if os.path.exists(f):
            co[c] = contracts(json.load(open(f, encoding='utf-8')))
    new = dict(co=co, prog=dict(filter(lambda x: x[1], [('064350', progress('064350'))])))
    old = json.load(open(p, encoding='utf-8')) if os.path.exists(p) else {}
    if {k: old.get(k) for k in new} != new:
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(dict(updated=date.today().isoformat(), **new), f, ensure_ascii=False, separators=(',', ':'))
    print({c: len(v) for c, v in co.items()}, '진행률', {k: (v['asof'], len(v['rows'])) for k, v in new['prog'].items()})


if __name__ == '__main__':
    main()
