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
import socket
import sys
import time
import threading

socket.setdefaulttimeout(25)          # 응답 없는 서버 때문에 무한정 멈추지 않도록

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, 'docs')
DATA = os.path.join(DOCS, 'data')
HIST = os.path.join(DATA, 'history')
KST = datetime.timezone(datetime.timedelta(hours=9))

# 시장 카드·환율 (index.html 의 SYM 과 같음)
MARKET_SYMS = ['^KS11', '^KQ11', '^IXIC', '^GSPC', 'KRW=X']
# 매크로 탭 (index.html 의 MACRO 와 같음)
MACRO_SYMS = ['^VIX', 'CL=F', 'GC=F', 'SI=F', 'HG=F', 'NG=F', 'ZC=F', 'JPY=X', '^TNX', '^IRX']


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


def step(name, fn, limit=240):
    """한 단계가 limit 초를 넘기면 포기하고 다음 단계로 (이전 파일은 그대로 유지)"""
    t0 = time.time()
    print(f'[{name}] 시작', flush=True)
    box = {}

    def run():
        try:
            box['res'] = fn()
        except Exception as e:
            box['err'] = e

    th = threading.Thread(target=run, daemon=True)   # 단계마다 새 스레드 → 시간 초과된 단계가 다음 단계를 막지 않음
    th.start()
    th.join(limit)
    if th.is_alive():
        print(f'[{name}] 시간 초과 ({limit}s) → 건너뜀', flush=True)
        return None
    if 'err' in box:
        print(f'[{name}] 실패: {box["err"]}', flush=True)
        return None
    print(f'[{name}] 완료 ({time.time() - t0:.1f}s)', flush=True)
    return box.get('res')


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
    print('Yahoo 세션 준비', flush=True)
    dash = step('setup', load_dash, 90)
    if dash is None:
        sys.exit(1)
    tickers = coverage_tickers()
    print(f'커버리지 {len(tickers)}종목')
    status = {}

    # 1) 지수
    idx = step('indices', dash.fetch_index_ytd, 90)
    if has_data(idx):
        write_json(os.path.join(DATA, 'indices.json'), idx)
    status['indices'] = has_data(idx)

    # 3) 현재가 (커버리지 + 환율)
    px = step('prices', lambda: dash._parallel(dash.fetch_price_detail, tickers + ['KRW=X'] + MACRO_SYMS, 8, 180), 240)
    path = os.path.join(DATA, 'prices.json')
    write_json(path, merge_dict(path, px))
    status['prices'] = sum(1 for v in (px or {}).values() if v)

    # 4) 올해 수익률 기준가 (작년 마지막 종가)
    yb = step('ytd-base', lambda: dash._parallel(dash._ytd_base_close, tickers, 8, 180), 240)
    path = os.path.join(DATA, 'ytd-base.json')
    write_json(path, merge_dict(path, yb))
    status['ytd-base'] = sum(1 for v in (yb or {}).values() if v)

    # 5) 차트 팝업용 3년 종가 (종목·지수별 파일)
    syms = tickers + MARKET_SYMS + MACRO_SYMS
    hs = step('history', lambda: dash._parallel(lambda t: history_of(dash, t), syms, 6, 300), 360)
    n = 0
    for t, h in (hs or {}).items():
        if h and len(h.get('series') or []) >= 5:
            write_json(os.path.join(HIST, safe_name(t) + '.json'), h)
            n += 1
    status['history'] = n

    # 5-1) 공포·탐욕 지수 (CNN)
    fg = step('fear-greed', lambda: dash.fetch_fear_greed(force=True), 60)
    if fg and fg.get('score') is not None:
        write_json(os.path.join(DATA, 'fear-greed.json'), fg)
    status['fear-greed'] = bool(fg and fg.get('score') is not None)

    # 5-2) 밸류에이션: 지수 PER/PBR + 커버리지 컨센서스 EPS, 지수는 날짜별 기록을 쌓는다
    dash._FNGUIDE_OK = False        # FnGuide는 해외 접속 차단 → PC가 보낸 kr-consensus.json 으로 대신
    val = step('valuation', lambda: dash.fetch_valuation(tickers, force=True), 420)
    cpath = os.path.join(DATA, 'kr-consensus.json')
    if val and os.path.exists(cpath):
        try:
            kc = json.load(open(cpath, encoding='utf-8')).get('stocks') or {}
            for t, years in kc.items():
                if t in tickers:
                    st = val['stocks'].setdefault(t, {'eps': {}})
                    st.setdefault('eps', {}).update(years)     # 국내 종목은 FnGuide 값을 우선
            print(f'  FnGuide 컨센서스 반영: {len(kc)}종목')
        except Exception as e:
            print(f'  FnGuide 컨센서스 반영 실패: {e}')
    # 야후에 아직 없는 2년 뒤 추정치는 us-eps-extra.json 으로 보완 (같은 해 추정치가 야후와 10% 안으로 맞는 종목만)
    xpath = os.path.join(DATA, 'us-eps-extra.json')
    if val and os.path.exists(xpath):
        try:
            n = 0
            for t, x in (json.load(open(xpath, encoding='utf-8')).get('stocks') or {}).items():
                eps = (val['stocks'].get(t) or {}).get('eps') or {}
                k = dash._fx_rate(x['cur'], 'USD')
                ys = sorted(x['eps'])
                base = [y for y in ys if y in eps and eps[y]['eps'] and not eps[y].get('act')]
                if not base or abs(x['eps'][base[-1]]['eps'] * k / eps[base[-1]]['eps'] - 1) > 0.1:
                    continue
                for y in ys:
                    if y not in eps and y > base[-1]:
                        eps[y] = {**x['eps'][y], 'eps': round(x['eps'][y]['eps'] * k, 4), 'src': 'FMP'}
                        n += 1
            print(f'  FMP 추정치 보완: {n}개')
        except Exception as e:
            print(f'  FMP 추정치 보완 실패: {e}')
    if val and val.get('indices'):
        write_json(os.path.join(DATA, 'valuation.json'), val)
        hpath = os.path.join(DATA, 'valuation-history.json')
        hist = {}
        if os.path.exists(hpath):
            try:
                hist = json.load(open(hpath, encoding='utf-8'))
            except Exception:
                hist = {}
        today = datetime.datetime.now(KST).date().isoformat()
        hist[today] = {k: {m: v.get(m) for m in ('per', 'fper', 'pbr')} for k, v in val['indices'].items()}
        write_json(hpath, dict(sorted(hist.items())))
    status['valuation'] = bool(val and val.get('indices'))

    # 5-3) 밸류에이션 비교 (방산 13개사, 라면 3사). 이번에 못 받은 회사는 지난 값을 유지
    sy = (((val or {}).get('stocks') or {}).get('003230.KS') or {}).get('eps')
    for name, fn, peers in (('defense-val', dash.fetch_defense_valuation, dash.DEFENSE_PEERS),
                            ('ramen-val', lambda: dash.fetch_ramen_valuation(sy), dash.RAMEN_PEERS)):
        dv = step(name, fn, 120)
        dpath = os.path.join(DATA, name + '.json')
        if dv and dv['peers']:
            old = {}
            if os.path.exists(dpath):
                try:
                    old = {p['t']: p for p in json.load(open(dpath, encoding='utf-8'))['peers']}
                except Exception:
                    old = {}
            new = {p['t']: p for p in dv['peers']}
            dv['peers'] = [new.get(t) or old[t] for t, _, _ in peers if t in new or t in old]
            write_json(dpath, dv)
        status[name] = len((dv or {}).get('peers') or [])

    # 6) 한국 증시 수급 지표 / 투자자별 매매동향 / 외국인 보유 비중
    # 수급 지표(kr-market)는 금융투자협회가 해외 접속을 막아서 PC가 올린다 (start-dashboard.py --collect)
    jobs = [('kr-investor', lambda: dash.fetch_kr_investor_trend(force=True), 240),
            ('kr-foreign', lambda: dash.fetch_kr_foreign_ownership(force=True), 300)]
    if os.environ.get('KR_MARKET_FROM_PC') != '1':
        jobs.insert(0, ('kr-market', lambda: dash.fetch_kr_market_indicators(force=True), 300))
    else:
        status['kr-market'] = os.path.exists(os.path.join(DATA, 'kr-market.json'))
    for name, fn, lim in jobs:
        res = step(name, fn, lim)
        ok = has_data(res)
        if ok and name == 'kr-foreign':
            # PC(KRX 로그인)가 올린 값이 더 최신이면 덮어쓰지 않는다
            try:
                old = json.load(open(os.path.join(DATA, 'kr-foreign.json'), encoding='utf-8'))
                if dash._foreign_score(old)[:2] > dash._foreign_score(res)[:2]:
                    print(f'  kr-foreign: 저장소 값이 더 최신 {dash._foreign_score(old)[:2]} → 유지')
                    status[name] = True
                    continue
            except Exception:
                pass
        if ok:
            write_json(os.path.join(DATA, name + '.json'), res)
        status[name] = ok

    # 7) 히트맵 (전종목 시세·업종) — RS는 종목별 시계열 캐시가 있는 PC가 올린다 (start-dashboard.py)
    hm = step('kr-heatmap', lambda: dash.fetch_kr_heatmap(force=True), 240)
    ok = bool(hm and len(hm.get('stocks') or []) >= 500)
    if ok:
        write_json(os.path.join(DATA, 'kr-heatmap.json'), hm)
    status['kr-heatmap'] = ok
    status['kr-rs'] = os.path.exists(os.path.join(DATA, 'kr-rs.json'))

    # 8) 52주 신고가 (ATH 탭) — 기준일이 바뀐 시장만 다시 계산
    apath = os.path.join(DATA, 'ath.json')
    try:
        import ath
        if not ok:
            hm = json.load(open(os.path.join(DATA, 'kr-heatmap.json'), encoding='utf-8'))
        res = step('ath', lambda: ath.build(dash, hm, apath, os.path.join(DATA, 'ath-universe.json'),
                                            force=os.environ.get('ATH_FORCE') == '1'), 720)
        if res:
            write_json(apath, res)
    except Exception as e:
        print(f'[ath] 실패: {e}', flush=True)
    status['ath'] = os.path.exists(apath)

    # 9) 미국 히트맵 (S&P 500 · 나스닥 100)
    try:
        import ath
        uh = step('us-heatmap', lambda: ath.us_heatmap(dash, os.path.join(DATA, 'ath-universe.json')), 180)
        if uh and len(uh.get('stocks') or []) >= 400:
            write_json(os.path.join(DATA, 'us-heatmap.json'), uh)
    except Exception as e:
        print(f'[us-heatmap] 실패: {e}', flush=True)
    status['us-heatmap'] = os.path.exists(os.path.join(DATA, 'us-heatmap.json'))

    now = datetime.datetime.now(KST)
    write_json(os.path.join(DATA, 'meta.json'), {
        'updated': now.isoformat(timespec='minutes'),
        'updatedText': now.strftime('%m/%d %H:%M'),
        'tickers': len(tickers),
        'status': status,
    })
    print('상태:', json.dumps(status, ensure_ascii=False))

    # 핵심 데이터가 하나도 안 들어왔으면 실패로 끝내 Actions 에서 바로 보이게
    code = 1 if (not status.get('kr-market') and not status.get('prices')) else 0
    sys.stdout.flush()
    os._exit(code)          # 시간 초과로 남은 작업 스레드가 있어도 바로 끝낸다


if __name__ == '__main__':
    main()
