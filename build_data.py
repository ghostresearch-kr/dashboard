"""
GhostResearch 공개 대시보드 데이터 생성기
- start-dashboard.py 의 수집 함수를 그대로 써서 docs/data/*.json 을 만든다.
- GitHub Actions 가 정해진 시간마다 실행하고, 결과를 저장소에 커밋한다.
- 커버리지 종목 목록은 docs/index.html 의 COV_DEFAULT 에서 읽는다 (목록 수정은 그 파일만 고치면 됨).
- 어떤 항목이 실패하면 그 항목은 이전 파일을 그대로 둔다 (빈 데이터로 덮어쓰지 않음).

로컬 실행: python build_data.py
"""
import datetime
import importlib.util
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, 'docs')
DATA = os.path.join(DOCS, 'data')
HIST = os.path.join(DATA, 'history')
KST = datetime.timezone(datetime.timedelta(hours=9))

# 시장 카드·환율 (index.html 의 SYM 과 같음)
MARKET_SYMS = ['^KS11', '^KQ11', '^IXIC', '^GSPC', 'KRW=X']


def load_dash():
    spec = importlib.util.spec_from_file_location('dash', os.path.join(HERE, 'start-dashboard.py'))
    dash = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dash)
    dash.yahoo = dash.YahooSession()
    return dash


def coverage_tickers():
    html = open(os.path.join(DOCS, 'index.html'), encoding='utf-8').read()
    block = re.search(r'const COV_DEFAULT = \[(.*?)\n\s*\];', html, re.S)
    if not block:
        raise SystemExit('index.html 에서 COV_DEFAULT 를 찾지 못했습니다')
    out = []
    for t in re.findall(r"\{t:'([^']+)'", block.group(1)):
        if t not in out:
            out.append(t)
    return out


def safe_name(t):
    return re.sub(r'[^\w.-]', '_', t)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def has_data(obj):
    if not obj:
        return False
    if isinstance(obj, dict) and obj.get('series') and 'deposit' in obj['series'][-1]:
        last = obj['series'][-1]   # 수급 지표: 예탁금·신용잔고가 실제로 들어왔을 때만
        return bool(last.get('deposit')) and bool(last.get('credit_kospi') or last.get('credit_kosdaq'))
    if isinstance(obj, dict) and obj and all(isinstance(v, dict) and 'price' in v for v in obj.values()):
        return any(v.get('price') for v in obj.values())   # 지수: 가격이 하나라도 있을 때만
    if isinstance(obj, dict):
        for k in ('series', 'kospi', 'kosdaq'):
            if k in obj:
                return bool(obj[k])
        return any(v for v in obj.values())
    return True


def step(name, fn):
    t0 = time.time()
    try:
        res = fn()
        print(f'[{name}] 완료 ({time.time() - t0:.1f}s)')
        return res
    except Exception as e:
        print(f'[{name}] 실패: {e}')
        return None


def merge_dict(path, new):
    """종목별 값: 이번에 실패한 종목은 지난 값을 유지"""
    old = {}
    if os.path.exists(path):
        try:
            old = json.load(open(path, encoding='utf-8'))
        except Exception:
            old = {}
    for k, v in (new or {}).items():
        if v:
            old[k] = v
    return old


def history_of(dash, t, years=3):
    hist = dash._fetch_yahoo_index_history(t, years=years)
    src = 'Yahoo Finance'
    if len(hist) < 20 and re.fullmatch(r'\d{6}\.(KS|KQ)', t, re.I):
        try:
            hist = dash._rs_naver_fchart_closes(t[:6], count=260 * years)
            src = '네이버 금융'
        except Exception:
            pass
    series = [{'date': d, 'close': round(v, 4)} for d, v in sorted(hist.items())]
    return {'ticker': t, 'source': src, 'series': series}


def main():
    os.chdir(HERE)
    dash = load_dash()
    tickers = coverage_tickers()
    print(f'커버리지 {len(tickers)}종목')
    status = {}

    # 1) 한국 증시 수급 지표 / 투자자별 매매동향 / 외국인 보유 비중
    for name, fn in (('kr-market', lambda: dash.fetch_kr_market_indicators(force=True)),
                     ('kr-investor', lambda: dash.fetch_kr_investor_trend(force=True)),
                     ('kr-foreign', lambda: dash.fetch_kr_foreign_ownership(force=True))):
        res = step(name, fn)
        ok = has_data(res)
        if ok:
            write_json(os.path.join(DATA, name + '.json'), res)
        status[name] = ok

    # 2) 지수
    idx = step('indices', dash.fetch_index_ytd)
    if has_data(idx):
        write_json(os.path.join(DATA, 'indices.json'), idx)
    status['indices'] = has_data(idx)

    # 3) 현재가 (커버리지 + 환율)
    px = step('prices', lambda: dash._parallel(dash.fetch_price_detail, tickers + ['KRW=X'], 8, 180))
    path = os.path.join(DATA, 'prices.json')
    write_json(path, merge_dict(path, px))
    status['prices'] = sum(1 for v in (px or {}).values() if v)

    # 4) 올해 수익률 기준가 (작년 마지막 종가)
    yb = step('ytd-base', lambda: dash._parallel(dash._ytd_base_close, tickers, 8, 180))
    path = os.path.join(DATA, 'ytd-base.json')
    write_json(path, merge_dict(path, yb))
    status['ytd-base'] = sum(1 for v in (yb or {}).values() if v)

    # 5) 차트 팝업용 3년 종가 (종목·지수별 파일)
    syms = tickers + MARKET_SYMS
    hs = step('history', lambda: dash._parallel(lambda t: history_of(dash, t), syms, 6, 300))
    n = 0
    for t, h in (hs or {}).items():
        if h and len(h.get('series') or []) >= 5:
            write_json(os.path.join(HIST, safe_name(t) + '.json'), h)
            n += 1
    status['history'] = n

    now = datetime.datetime.now(KST)
    write_json(os.path.join(DATA, 'meta.json'), {
        'updated': now.isoformat(timespec='minutes'),
        'updatedText': now.strftime('%m/%d %H:%M'),
        'tickers': len(tickers),
        'status': status,
    })
    print('상태:', json.dumps(status, ensure_ascii=False))

    # 핵심 데이터가 하나도 안 들어왔으면 실패로 끝내 Actions 에서 바로 보이게
    if not status.get('kr-market') and not status.get('prices'):
        sys.exit(1)


if __name__ == '__main__':
    main()
