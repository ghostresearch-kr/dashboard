"""임시 점검: 밸류에이션 데이터 소스가 GitHub 서버에서 열리는지 확인 (확인 후 삭제)"""
import importlib.util, json, os, re, sys, urllib.request, urllib.parse, time

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
      'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.8'}
out = []


def get(url, headers=None, data=None, timeout=20):
    h = dict(UA); h.update(headers or {})
    req = urllib.request.Request(url, headers=h, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        enc = r.headers.get_content_charset() or 'utf-8'
        try:
            return r.status, raw.decode(enc, 'replace')
        except LookupError:
            return r.status, raw.decode('utf-8', 'replace')


def probe(name, fn):
    t0 = time.time()
    try:
        res = fn()
        out.append(f'### {name} OK ({time.time()-t0:.1f}s)\n{res}\n')
    except Exception as e:
        out.append(f'### {name} FAIL ({time.time()-t0:.1f}s): {e!r}\n')


def strip(html):
    html = re.sub(r'<script.*?</script>|<style.*?</style>', ' ', html, flags=re.S)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html))


def fnguide():
    s, h = get('https://comp.fnguide.com/SVO2/ASP/SVD_Main.asp?pGB=1&gicode=A005930')
    i = h.find('highlight_D_Y')
    seg = strip(h[i:i + 30000])[:2500] if i >= 0 else strip(h)[:800]
    return f'status {s} len {len(h)}\n{seg}'


def wisereport():
    s, h = get('https://navercomp.wisereport.co.kr/v2/company/c1010001.aspx?cmp_cd=005930')
    t = strip(h)
    i = t.find('Financial Summary')
    return f'status {s} len {len(h)}\n{t[i:i+2000] if i>=0 else t[:800]}'


def wise_ajax():
    url = ('https://navercomp.wisereport.co.kr/v2/company/ajax/cF1001.aspx?cmp_cd=005930&fin_typ=0&freq_typ=Y'
           '&encparam=&id=')
    s, h = get(url, {'Referer': 'https://navercomp.wisereport.co.kr/v2/company/c1010001.aspx?cmp_cd=005930'})
    return f'status {s} len {len(h)}\n{strip(h)[:2000]}'


def naver_main():
    s, h = get('https://finance.naver.com/item/main.naver?code=005930')
    t = strip(h)
    i = t.find('기업실적분석')
    j = t.find('추정PER')
    return f'status {s}\n{t[i:i+1500]}\n...\n{t[j-200:j+300]}'


def naver_sum():
    url = ('https://finance.naver.com/sise/field_submit.naver?menu=market_sum&returnUrl='
           + urllib.parse.quote('http://finance.naver.com/sise/sise_market_sum.naver?sosok=0&page=1')
           + '&fieldIds=market_sum&fieldIds=per&fieldIds=pbr&fieldIds=net_income&fieldIds=roe')
    s, h = get(url)
    t = strip(h)
    i = t.find('삼성전자')
    return f'status {s}\n{t[i-300:i+700]}'


def naver_index_api():
    s, h = get('https://m.stock.naver.com/api/index/KOSPI/integration')
    return f'status {s}\n{h[:1500]}'


def nasdaq():
    s, h = get('https://api.nasdaq.com/api/analyst/NVDA/earnings-forecast',
               {'Accept': 'application/json, text/plain, */*', 'Origin': 'https://www.nasdaq.com',
                'Referer': 'https://www.nasdaq.com/'})
    j = json.loads(h)
    return f'status {s}\n' + json.dumps(((j.get('data') or {}).get('yearlyForecast') or {}), ensure_ascii=False)[:1500]


def stockanalysis():
    s, h = get('https://stockanalysis.com/stocks/nvda/forecast/')
    t = strip(h)
    i = t.find('EPS')
    m = re.findall(r'eps[^\n]{0,400}', h[:400000], flags=re.I)[:3]
    return f'status {s} len {len(h)}\n{t[i:i+800]}\n--raw--\n' + '\n'.join(x[:400] for x in m)


def multpl():
    s, h = get('https://www.multpl.com/s-p-500-pe-ratio/table/by-month')
    t = strip(h)
    i = t.find('Value')
    return f'status {s}\n{t[i:i+600]}'


def yahoo():
    spec = importlib.util.spec_from_file_location('dash', 'start-dashboard.py')
    d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)
    y = d.YahooSession()
    res = []
    for sym, mods in (('NVDA', 'earningsTrend,defaultKeyStatistics,financialData'),
                      ('SPY', 'summaryDetail,topHoldings'), ('QQQ', 'summaryDetail,topHoldings'),
                      ('005930.KS', 'earningsTrend,defaultKeyStatistics')):
        url = (f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}?modules={mods}'
               f'&crumb={urllib.parse.quote(y.crumb or "")}')
        try:
            j = y.fetch(url)
            r = j['quoteSummary']['result'][0]
            if 'earningsTrend' in r:
                tr = [(x.get('period'), x.get('endDate'), (x.get('earningsEstimate') or {}).get('avg', {}).get('raw'))
                      for x in r['earningsTrend'].get('trend', [])]
                res.append(f'{sym} trend {tr}')
            if 'summaryDetail' in r:
                sd = r['summaryDetail']
                res.append(f"{sym} trailingPE {sd.get('trailingPE')} forwardPE {sd.get('forwardPE')}")
            if 'topHoldings' in r:
                res.append(f"{sym} equityHoldings {json.dumps(r['topHoldings'].get('equityHoldings'))[:400]}")
            if 'defaultKeyStatistics' in r:
                k = r['defaultKeyStatistics']
                res.append(f"{sym} fwdEps {k.get('forwardEps')} bookValue {k.get('bookValue')} lastFY {k.get('lastFiscalYearEnd')}")
        except Exception as e:
            res.append(f'{sym} ERR {e!r}')
    return '\n'.join(res)



def naver_m_stock():
    s, h = get('https://m.stock.naver.com/api/stock/005930/integration')
    j = json.loads(h)
    keep = {k: v for k, v in j.items() if k in ('totalInfos', 'consensusInfo')}
    return f'status {s}\n' + json.dumps(keep, ensure_ascii=False)[:2500]


def naver_m_list():
    s, h = get('https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page=1&pageSize=5')
    return f'status {s}\n{h[:1500]}'


def yahoo_more():
    spec = importlib.util.spec_from_file_location('dash', 'start-dashboard.py')
    d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)
    y = d.YahooSession(); res = []
    for sym in ('EWY', '069500.KS', '229200.KS', '9992.HK', '448710.KQ'):
        url = (f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}?modules=summaryDetail,topHoldings,earningsTrend'
               f'&crumb={urllib.parse.quote(y.crumb or "")}')
        try:
            r = y.fetch(url)['quoteSummary']['result'][0]
            eh = (r.get('topHoldings') or {}).get('equityHoldings') or {}
            tr = [(x.get('period'), x.get('endDate'), (x.get('earningsEstimate') or {}).get('avg', {}).get('raw'),
                   (x.get('earningsEstimate') or {}).get('numberOfAnalysts', {}).get('raw'))
                  for x in (r.get('earningsTrend') or {}).get('trend', [])]
            res.append(f"{sym} trailingPE {(r.get('summaryDetail') or {}).get('trailingPE')} "
                       f"E/P {eh.get('priceToEarnings')} B/P {eh.get('priceToBook')} trend {tr}")
        except Exception as e:
            res.append(f'{sym} ERR {e!r}')
    return '\n'.join(res)


for n, f in (('naver_m_stock', naver_m_stock), ('naver_m_list', naver_m_list), ('yahoo_more', yahoo_more)):
    probe(n, f)

open('probe_result.txt', 'w', encoding='utf-8').write('\n'.join(out))
