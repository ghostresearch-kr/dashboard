"""
52주 신고가 (ATH 탭) — 코스피·코스닥·S&P 500·나스닥 100
- 한국: 히트맵 종목(보통주) × 네이버 일봉, 미국: 지수 구성종목 × Yahoo 일봉
- 오늘(가장 최근 거래일) 고가가 직전 52주 고가를 넘은 종목만 남긴다.
- 상장 1년이 안 된 종목은 52주 비교가 안 되므로 뺀다.
build_data.py 가 불러서 docs/data/ath.json 을 만든다.
"""
import csv
import datetime
import html as htmllib
import io
import json
import re
import ssl
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

KST = datetime.timezone(datetime.timedelta(hours=9))
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36')
_CTX = ssl.create_default_context()
MIN_BARS = 200            # 1년 가까운 이력이 있는 종목만
ATH_VER = 4               # 계산 방식이 바뀌면 올림 → 기준일이 같아도 다시 계산

SP500_CSV = 'https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv'
NDX_WIKI = 'https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies'

SECTOR_KO = {
    'Information Technology': 'IT', 'Technology': 'IT', 'Health Care': '헬스케어',
    'Financials': '금융', 'Consumer Discretionary': '경기소비재', 'Consumer Staples': '필수소비재',
    'Communication Services': '커뮤니케이션', 'Telecommunications': '커뮤니케이션',
    'Industrials': '산업재', 'Energy': '에너지', 'Utilities': '유틸리티',
    'Materials': '소재', 'Basic Materials': '소재', 'Real Estate': '부동산',
}


def _get(url, timeout=15, headers=None):
    h = {'User-Agent': UA}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        return r.read()


def _judge(bars, target):
    """bars: [(iso, high, close)] 오름차순. target 날짜 봉이 52주 신고가인지 판정"""
    bars = [b for b in bars if b[0] <= target]     # 장중에 받은 오늘 봉은 버림
    if len(bars) < MIN_BARS or bars[-1][0] != target:
        return None
    t = datetime.date.fromisoformat(target)
    start = (t - datetime.timedelta(days=365)).isoformat()
    prior = [b for b in bars[:-1] if b[0] > start]
    if len(prior) < MIN_BARS - 10 or bars[0][0] > (t - datetime.timedelta(days=355)).isoformat():
        return None
    ph = max(b[1] for b in prior)
    _, hi, cl = bars[-1]
    if not (hi and ph and hi > ph):
        return None
    prev_close = bars[-2][2]
    return {'high': hi, 'close': cl, 'prevHigh': ph,
            'chg': round((cl / prev_close - 1) * 100, 2) if prev_close else None,
            'vsHigh': round((cl / ph - 1) * 100, 2)}


def _parallel(fn, items, workers, limit):
    out, t0 = {}, time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fn, it): it for it in items}
        for f in as_completed(futs):
            try:
                out[futs[f]] = f.result()
            except Exception:
                out[futs[f]] = None
            if time.time() - t0 > limit:
                break
    return out


# ---------------- 한국 ----------------
def _kr_bars(code):
    url = (f'https://fchart.stock.naver.com/sise.nhn?symbol={code}'
           f'&timeframe=day&count=300&requestType=0')
    text = _get(url, 12, {'Referer': 'https://finance.naver.com/'}).decode('utf-8', 'ignore')
    bars = []
    for m in re.finditer(r'data="(\d{8})\|([\d.]*)\|([\d.]*)\|([\d.]*)\|([\d.]+)', text):
        d, hi, cl = m.group(1), m.group(3), m.group(5)
        try:
            h, c = float(hi or 0), float(cl)
        except ValueError:
            continue
        if c > 0:
            bars.append((f'{d[:4]}-{d[4:6]}-{d[6:]}', h or c, c))
    return bars


def kr_target(dash, now=None):
    """한국: 종가가 확정된 가장 최근 거래일 (15:45 이후면 오늘)"""
    now = now or datetime.datetime.now(KST)
    d = now.date()
    if not (_ok_day(dash, d) and (now.hour, now.minute) >= (15, 45)):
        d -= datetime.timedelta(days=1)
        while not _ok_day(dash, d):
            d -= datetime.timedelta(days=1)
    return d.isoformat()


def _ok_day(dash, d):
    try:
        return dash._is_krx_trading_day(d)
    except Exception:
        return d.weekday() < 5


def build_kr(dash, heatmap, target):
    stocks = [s for s in (heatmap or {}).get('stocks') or []
              if dash._rs_is_common_stock(s.get('code'), s.get('name'))]
    if len(stocks) < 500:
        raise RuntimeError(f'히트맵 종목이 {len(stocks)}개뿐')
    res = _parallel(_kr_bars, [s['code'] for s in stocks], 10, 420)
    ok = sum(1 for v in res.values() if v)
    if ok < len(stocks) * 0.7:
        raise RuntimeError(f'일봉 수집 {ok}/{len(stocks)}종목만 성공')
    lasts = {}
    for v in res.values():
        if v:
            lasts[v[-1][0]] = lasts.get(v[-1][0], 0) + 1
    latest = max(lasts, key=lasts.get) if lasts else None
    if latest != target:
        raise RuntimeError(f'일봉 최신일 {latest} ≠ 기준일 {target}')
    meta = {s['code']: s for s in stocks}
    out = {'KOSPI': [], 'KOSDAQ': []}
    uni = {'KOSPI': 0, 'KOSDAQ': 0}
    for code, bars in res.items():
        m = meta[code]
        if m.get('market') not in out or not bars:
            continue
        uni[m['market']] += 1
        j = _judge(bars, target)
        if not j:
            continue
        sec = m.get('sector') or ''
        out[m['market']].append({'code': code, 'name': m.get('name'), 'sector': sec or '기타',
                                 'cap': m.get('market_cap'), **j})
    for k in out:
        out[k].sort(key=lambda x: -(x.get('cap') or 0))
    return {k: {'date': target, 'n': uni[k], 'items': out[k]} for k in out}


# ---------------- 미국 ----------------
def _sp500():
    text = _get(SP500_CSV, 20).decode('utf-8', 'ignore')
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        sym = (r.get('Symbol') or '').strip()
        if sym:
            out[sym.replace('.', '-')] = {'name': (r.get('Security') or '').strip(),
                                          'sector': SECTOR_KO.get((r.get('GICS Sector') or '').strip(), '기타'),
                                          'sub': (r.get('GICS Sub-Industry') or '').strip()}
    if len(out) < 450:
        raise RuntimeError(f'S&P 500 구성종목 {len(out)}개')
    return out


def _ndx():
    page = _get(NDX_WIKI, 20).decode('utf-8', 'ignore')
    m = re.search(r'<table[^>]*id="constituents".*?</table>', page, re.S)
    if not m:
        raise RuntimeError('나스닥 100 표를 찾지 못함')
    tbl = m.group(0)
    clean = lambda s: htmllib.unescape(re.sub(r'<[^>]+>', '', s)).strip()
    hdr = [clean(h) for h in re.findall(r'<th[^>]*>(.*?)</th>', tbl, re.S)]
    ti = next(i for i, h in enumerate(hdr) if h.lower().startswith('ticker') or h.lower() == 'symbol')
    ci = next(i for i, h in enumerate(hdr) if h.lower().startswith('company'))
    si = next((i for i, h in enumerate(hdr) if 'industry' in h.lower() or 'sector' in h.lower()), None)
    bi = next((i for i, h in enumerate(hdr) if 'subsector' in h.lower()), None)
    out = {}
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', tbl, re.S):
        cells = [clean(c) for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', row, re.S)]
        if len(cells) <= max(ti, ci) or not cells[ti] or cells[ti] == hdr[ti]:
            continue
        sym = cells[ti].replace('.', '-')
        out[sym] = {'name': cells[ci],
                    'sector': SECTOR_KO.get(cells[si], '기타') if si is not None and si < len(cells) else '기타',
                    'sub': cells[bi] if bi is not None and bi < len(cells) else ''}
    if len(out) < 90:
        raise RuntimeError(f'나스닥 100 구성종목 {len(out)}개')
    return out


def us_universe(cache_path):
    old = {}
    try:
        old = json.load(open(cache_path, encoding='utf-8'))
    except Exception:
        pass
    uni = {}
    for key, fn in (('SPX', _sp500), ('NDX', _ndx)):
        try:
            uni[key] = fn()
        except Exception as e:
            print(f'  {key} 구성종목 실패: {e} → 지난 목록 사용')
            uni[key] = old.get(key) or {}
    if uni.get('SPX') and uni.get('NDX'):
        with open(cache_path, 'w', encoding='utf-8') as f:
            json.dump(uni, f, ensure_ascii=False, separators=(',', ':'))
    return uni


def _us_bars(sym):
    last = None
    for host in ('query1', 'query2', 'query1'):
        try:
            raw = _get(f'https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d',
                       15, {'Accept': 'application/json'})
            r = json.loads(raw)['chart']['result'][0]
            q = r['indicators']['quote'][0]
            tz = datetime.timezone(datetime.timedelta(seconds=r['meta'].get('gmtoffset', -18000)))
            bars = []
            for ts, h, c in zip(r.get('timestamp') or [], q.get('high') or [], q.get('close') or []):
                if c is None:
                    continue
                d = datetime.datetime.fromtimestamp(ts, tz).date().isoformat()
                bars.append((d, h if h is not None else c, c))
            return {'bars': bars}
        except Exception as e:
            last = e
            time.sleep(1.5)
    raise last


def us_target():
    """미국: 정규장이 끝난 가장 최근 거래일 (S&P 500 지수 일봉 기준)"""
    raw = _get('https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=10d&interval=1d',
               15, {'Accept': 'application/json'})
    r = json.loads(raw)['chart']['result'][0]
    tz = datetime.timezone(datetime.timedelta(seconds=r['meta'].get('gmtoffset', -18000)))
    days = sorted({datetime.datetime.fromtimestamp(ts, tz).date().isoformat() for ts in r['timestamp']})
    end = ((r['meta'].get('currentTradingPeriod') or {}).get('regular') or {}).get('end')
    now = time.time()
    if end and days and days[-1] == datetime.datetime.fromtimestamp(end, tz).date().isoformat() and now < end + 900:
        return days[-2]           # 오늘 장이 아직 진행 중
    return days[-1]


def _us_caps(dash, syms):
    caps = {}
    for i in range(0, len(syms), 50):
        part = syms[i:i + 50]
        try:
            j = dash.yahoo.fetch('https://query1.finance.yahoo.com/v7/finance/quote?symbols=' + ','.join(part))
            for q in (j.get('quoteResponse') or {}).get('result') or []:
                if q.get('marketCap'):
                    caps[q['symbol']] = round(q['marketCap'] / 1e9, 1)       # $B
        except Exception as e:
            print(f'  시가총액 조회 실패: {e}')
    return caps


def build_us(dash, uni, target):
    syms = sorted(set(uni['SPX']) | set(uni['NDX']))
    res = _parallel(_us_bars, syms, 6, 420)
    ok = sum(1 for v in res.values() if v)
    if ok < len(syms) * 0.7:
        raise RuntimeError(f'Yahoo 일봉 {ok}/{len(syms)}종목만 성공')
    hits = {}
    for s, v in res.items():
        j = _judge(v['bars'], target) if v else None
        if j:
            hits[s] = j
    caps = _us_caps(dash, list(hits))
    out = {}
    for key in ('SPX', 'NDX'):
        items = []
        for s, info in uni[key].items():
            if s in hits:
                items.append({'code': s, 'name': info['name'], 'sector': info['sector'], 'sub': info.get('sub') or '',
                              'cap': caps.get(s), **hits[s]})
        items.sort(key=lambda x: -(x.get('cap') or 0))
        n = sum(1 for s in uni[key] if res.get(s))
        out[key] = {'date': target, 'n': n, 'items': items}
    return out


def build(dash, heatmap, path, uni_cache, force=False):
    """기존 ath.json 을 읽어, 기준일이 바뀐 시장만 다시 계산한다"""
    old = {}
    try:
        old = json.load(open(path, encoding='utf-8'))
    except Exception:
        pass
    mk = dict(old.get('markets') or {})
    force = force or old.get('ver') != ATH_VER
    changed = False
    try:
        kt = kr_target(dash)
        if force or any((mk.get(k) or {}).get('date') != kt or not (mk.get(k) or {}).get('n') for k in ('KOSPI', 'KOSDAQ')):
            kr = build_kr(dash, heatmap, kt)
            mk.update(kr)
            changed = True
            print(f"  한국 {kt}: 코스피 {len(kr['KOSPI']['items'])} · 코스닥 {len(kr['KOSDAQ']['items'])}종목")
        else:
            print(f'  한국 {kt}: 이미 계산됨')
    except Exception as e:
        print(f'  한국 실패: {e}')
    try:
        ut = us_target()
        if force or any((mk.get(k) or {}).get('date') != ut or not (mk.get(k) or {}).get('n') for k in ('SPX', 'NDX')):
            us = build_us(dash, us_universe(uni_cache), ut)
            mk.update(us)
            changed = True
            print(f"  미국 {ut}: S&P 500 {len(us['SPX']['items'])} · 나스닥 100 {len(us['NDX']['items'])}종목")
        else:
            print(f'  미국 {ut}: 이미 계산됨')
    except Exception as e:
        print(f'  미국 실패: {e}')
    if not changed:
        return None
    try:
        import os
        uni = json.load(open(uni_cache, encoding='utf-8')) if os.path.exists(uni_cache) else {}
        add_leads(mk, kr_themes(dash, os.path.join(os.path.dirname(path), 'kr-themes.json')), uni)
    except Exception as e:
        print(f'  주도 테마 계산 실패: {e}')
    return {'asOf': datetime.datetime.now(KST).strftime('%Y-%m-%d %H:%M'), 'ver': ATH_VER, 'markets': mk}


# ---------------- 미국 히트맵 (S&P 500 · 나스닥 100) ----------------
# 한 회사가 주식 두 종류로 들어간 경우: 야후는 종목마다 회사 전체 시총을 주므로 그대로 두면 두 번 더해진다
US_DUAL = {'GOOGL': ('GOOG', 'Alphabet'), 'FOXA': ('FOX', 'Fox Corporation'), 'NWSA': ('NWS', 'News Corp')}


def merge_dual(stocks):
    """클래스 A 한 칸으로 합침. 시총 = 전체 주식 수(두 값 중 작은 쪽) × 두 종류 평균 주가"""
    by = {x['code']: x for x in stocks}
    drop = set()
    for a, (b, name) in US_DUAL.items():
        x, y = by.get(a), by.get(b)
        if not x or not y:
            continue
        sh = min(x['market_cap'] / x['price'], y['market_cap'] / y['price'])
        x['market_cap'] = round(sh * (x['price'] + y['price']) / 2, 2)
        x['name'] = name
        for k in ('spx', 'ndx'):
            x[k] = x[k] or y[k]
        for k in ('secS', 'secN'):
            x[k] = x[k] or y[k]
        drop.add(b)
    return [x for x in stocks if x['code'] not in drop]


def us_heatmap(dash, uni_cache):
    try:
        uni = json.load(open(uni_cache, encoding='utf-8'))
        if not (uni.get('SPX') and uni.get('NDX')):
            raise ValueError
    except Exception:
        uni = us_universe(uni_cache)
    spx, ndx = uni.get('SPX') or {}, uni.get('NDX') or {}
    syms = sorted(set(spx) | set(ndx))
    if len(syms) < 400:
        raise RuntimeError(f'구성종목 {len(syms)}개')
    quotes = {}
    for i in range(0, len(syms), 50):
        part = syms[i:i + 50]
        for attempt in range(2):
            try:
                j = dash.yahoo.fetch('https://query1.finance.yahoo.com/v7/finance/quote?symbols=' + ','.join(part))
                for q in (j.get('quoteResponse') or {}).get('result') or []:
                    quotes[q.get('symbol')] = q
                break
            except Exception as e:
                print(f'  미국 시세 조회 실패({attempt + 1}): {e}')
                time.sleep(2)
    stocks, times = [], []
    live = any((q or {}).get('marketState') == 'REGULAR' for q in quotes.values())
    for s in syms:
        q = quotes.get(s) or {}
        cap, px, ch = q.get('marketCap'), q.get('regularMarketPrice'), q.get('regularMarketChangePercent')
        if not cap or not px or ch is None:
            continue
        info = spx.get(s) or ndx.get(s)
        stocks.append({'code': s, 'name': info.get('name') or q.get('shortName') or s,
                       'secS': (spx.get(s) or {}).get('sector'), 'secN': (ndx.get(s) or {}).get('sector'),
                       'spx': s in spx, 'ndx': s in ndx,
                       'price': round(px, 2), 'change_pct': round(ch, 2), 'market_cap': round(cap / 1e9, 2)})
        if q.get('regularMarketTime'):
            times.append(q['regularMarketTime'])
    if len(stocks) < len(syms) * 0.8:
        raise RuntimeError(f'시세 {len(stocks)}/{len(syms)}종목만 성공')
    stocks = merge_dual(stocks)
    t = max(times) if times else time.time()
    et = datetime.timezone(datetime.timedelta(hours=-5))
    return {'asOf': datetime.datetime.now(KST).strftime('%Y-%m-%d %H:%M'),
            'date': datetime.datetime.fromtimestamp(t, et).date().isoformat(),
            'live': live, 'unit': '$B', 'stocks': stocks, 'count': len(stocks)}


# ---------------- 주도 테마 / 업종 ----------------
THEME_TTL = 6 * 86400


def _themes_api(dash):
    groups, seen = [], set()
    for page in range(1, 15):
        d = dash._naver_api_json(f'{dash._NAVER_API}/stocks/theme?page={page}&pageSize=100')
        rows = (d or {}).get('groups') or []
        new = 0
        for g in rows:
            no, nm = g.get('no'), (g.get('name') or '').strip()
            if no is None or not nm or str(no) in seen:
                continue
            seen.add(str(no)); groups.append((str(no), nm)); new += 1
        if not rows or not new:
            break
    if len(groups) < 100:
        raise RuntimeError(f'테마 목록 {len(groups)}개')

    def members(no):
        codes = set()
        for page in range(1, 6):
            d = dash._naver_api_json(f'{dash._NAVER_API}/stocks/theme/{no}?page={page}&pageSize=100')
            rows = (d or {}).get('stocks') or []
            before = len(codes)
            codes |= {(r.get('itemCode') or '').strip() for r in rows if len((r.get('itemCode') or '').strip()) == 6}
            if not rows or len(codes) == before or len(rows) < 100:
                break
        return sorted(codes)
    res = _parallel(lambda g: members(g[0]), groups, 6, 300)
    return {no: {'name': nm, 'codes': res.get((no, nm)) or []} for no, nm in groups if res.get((no, nm))}


def _themes_html(dash):
    groups, seen = [], set()
    for page in range(1, 12):
        raw = _get(f'https://finance.naver.com/sise/theme.naver?&page={page}', 15)
        text = dash._naver_decode(raw, tag='theme')
        new = 0
        for no, nm in re.findall(r'sise_group_detail\.naver\?type=theme&(?:amp;)?no=(\d+)"[^>]*>([^<]+)</a>', text):
            if no not in seen:
                seen.add(no); groups.append((no, htmllib.unescape(nm).strip())); new += 1
        if not new:
            break
    if len(groups) < 100:
        raise RuntimeError(f'테마 목록(HTML) {len(groups)}개')

    def members(no):
        raw = _get(f'https://finance.naver.com/sise/sise_group_detail.naver?type=theme&no={no}', 15)
        text = dash._naver_decode(raw, tag='theme')
        return sorted(set(re.findall(r'/item/main\.naver\?code=(\d{6})', text)))
    res = _parallel(lambda g: members(g[0]), groups, 6, 300)
    return {no: {'name': nm, 'codes': res.get((no, nm)) or []} for no, nm in groups if res.get((no, nm))}


def kr_themes(dash, path):
    """네이버 테마 → {no: {name, codes}} (6일마다 새로 받음)"""
    old = {}
    try:
        old = json.load(open(path, encoding='utf-8'))
        if time.time() - old.get('ts', 0) < THEME_TTL and len(old.get('themes') or {}) >= 100:
            return old['themes']
    except Exception:
        pass
    for fn in (_themes_api, _themes_html):
        try:
            th = fn(dash)
            if len(th) >= 100:
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump({'ts': time.time(), 'asOf': datetime.datetime.now(KST).strftime('%Y-%m-%d'),
                               'themes': th}, f, ensure_ascii=False, separators=(',', ':'))
                print(f'  테마 {len(th)}개 ({fn.__name__})')
                return th
        except Exception as e:
            print(f'  테마 수집 실패({fn.__name__}): {e}')
    return (old or {}).get('themes') or {}


def lead_groups(items, groups, top=3):
    """groups: {name: set(codes) 전체 구성}. 신고가 종목이 2개 이상 몰린 묶음을 많은 순으로,
       같은 수면 구성 대비 비율이 높은 순으로. 이미 고른 묶음과 신고가 종목이 똑같은 묶음은 건너뜀"""
    hit = {x['code'] for x in items}
    cand = []
    for nm, codes in groups.items():
        h = hit & codes
        if len(h) >= 2:
            cand.append((len(h), len(h) / max(len(codes), 1), nm, h, len(codes)))
    cand.sort(key=lambda c: (-c[0], -c[1]))
    out, used = [], []
    for n, _r, nm, h, size in cand:
        # 같은 종목들을 대부분(60% 이상) 담은 더 좁은 묶음이 있으면 그쪽을 쓴다 (예: 소프트웨어 → 보안)
        alt = [c for c in cand if c[3] <= h and c[0] >= max(2, 0.6 * n) and c[4] < size]
        if alt:
            n, _r, nm, h, size = max(alt, key=lambda c: (c[1], c[0]))
        if any(h <= u for u in used):
            continue
        out.append({'name': nm, 'n': n, 'size': size})
        used.append(h)
        if len(out) >= top:
            break
    return out


def add_leads(markets, themes, uni):
    tg = {}
    for t in (themes or {}).values():
        tg.setdefault(t['name'], set()).update(t['codes'])
    for k in ('KOSPI', 'KOSDAQ'):
        m = markets.get(k)
        if m:
            m['lead'] = lead_groups(m['items'], tg)
            m['leadKind'] = '테마'
    for k in ('SPX', 'NDX'):
        m = markets.get(k)
        if not m:
            continue
        sg = {}
        for sym, info in ((uni or {}).get(k) or {}).items():
            if info.get('sub'):
                sg.setdefault(info['sub'], set()).add(sym)
        m['lead'] = lead_groups(m['items'], sg)
        m['leadKind'] = '업종'
    return markets
