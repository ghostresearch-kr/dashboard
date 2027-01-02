"""
투자 대시보드 서버
실행: python start-dashboard.py
브라우저에서 http://localhost:8777 자동 오픈
종료: Ctrl+C

옵션:
  --collect   서버 없이 외국인 보유비율·매매동향만 1회 수집하고 종료 (--force: 캐시 무시)
              (작업 스케줄러에 평일 저녁으로 등록해 두면 대시보드를 안 연 날도 누적됨)
  --post-supply  한국 증시 수급 지표에 새 기준일이 있으면 카드 이미지+문구를 텔레그램으로 전송
                 (--force 이미 보낸 날도 전송 · --dry-run 전송 없이 supply_post 폴더에 저장)
  --test-rs   RS 데이터 소스 점검
"""
import http.server
import http.cookiejar
import json
import urllib.error
import urllib.request
import urllib.parse
import webbrowser
import threading
import os
import ssl
import re
import time
import datetime
import unicodedata
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

PORT = 8777
_STARTED_AT = time.time()   # /api/version 으로 알려 '코드 수정 뒤에 켠 서버인지' 판단
BUILD = '2026-10-01 정리판 (외국인비율 휴장일·이상치 보정, 죽은 경로 제거)'

# 금투협(KOFIA) 자료는 컬럼 이름이 TMPV3/TMPV4처럼 익명이라, 어느 쪽이 유가증권(코스피)이고
# 어느 쪽이 코스닥인지 '컬럼 순서'로 추정한다. 순서가 반대인 통계면 두 값이 뒤바뀐다.
# 화면의 코스피/코스닥 신용잔고가 서로 바뀌어 보이면 아래를 True로 바꾸면 즉시 교정된다.
# (환경변수 CREDIT_SPLIT_SWAP=1 로도 켤 수 있음)
CREDIT_SPLIT_SWAP = False

# ===== Yahoo Finance 인증 세션 =====

class YahooSession:
    """Yahoo Finance API 쿠키/크럼 인증 관리"""
    def __init__(self):
        self.crumb = None
        self.opener = None
        self.ctx = ssl.create_default_context()
        self._init_session()

    def _init_session(self):
        print("  Yahoo Finance 세션 초기화 중...")
        try:
            cj = http.cookiejar.CookieJar()
            self.opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(cj),
                urllib.request.HTTPSHandler(context=self.ctx)
            )
            self.opener.addheaders = [
                ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36')
            ]
            # 1단계: 쿠키 획득
            try:
                self.opener.open('https://fc.yahoo.com', timeout=10)
            except Exception:
                pass  # 404 에러가 나도 쿠키는 설정됨

            # 2단계: 크럼 획득
            r = self.opener.open('https://query2.finance.yahoo.com/v1/test/getcrumb', timeout=10)
            self.crumb = r.read().decode('utf-8')
            print(f"  Yahoo 세션 성공 (crumb: {self.crumb[:8]}...)")
        except Exception as e:
            print(f"  Yahoo 세션 실패: {e}")
            print("  → 크럼 없이 시도합니다")
            self.crumb = None
            if not self.opener:
                cj = http.cookiejar.CookieJar()
                self.opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(cj),
                    urllib.request.HTTPSHandler(context=self.ctx)
                )
                self.opener.addheaders = [
                    ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
                ]

    def fetch(self, url, timeout=15):
        """인증된 Yahoo Finance 요청"""
        if self.crumb and '?' in url:
            url += f'&crumb={urllib.parse.quote(self.crumb)}'
        elif self.crumb:
            url += f'?crumb={urllib.parse.quote(self.crumb)}'
        try:
            r = self.opener.open(url, timeout=timeout)
            return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401 or e.code == 403:
                print("  세션 만료, 재초기화...")
                self._init_session()
                try:
                    if self.crumb and '?' in url:
                        url2 = url.rsplit('&crumb=', 1)[0] + f'&crumb={urllib.parse.quote(self.crumb)}'
                    else:
                        url2 = url
                    r = self.opener.open(url2, timeout=timeout)
                    return json.loads(r.read())
                except Exception:
                    pass
            raise
        except Exception:
            raise


yahoo = None  # 전역 세션 (main에서 초기화)


# ===== 네이버 페이지 인코딩 자동 판별 =====
# 2026-09 네이버 금융이 EUC-KR → UTF-8로 전환하면서, euc-kr을 하드코딩한
# 모든 파서가 한꺼번에 깨졌다("날짜"가 "吏"로 읽히는 증상).
# 다시 바뀌어도 견디도록 선언된 charset과 실제 한글 복원율을 함께 보고 고른다.
_HANGUL_RE = re.compile(r'[가-힣]')
_NAVER_ENC_SEEN = {}


def _naver_decode(raw, resp=None, tag=''):
    """네이버 응답 바이트 → 문자열. 인코딩이 바뀌어도 자동으로 맞춘다.
       판별 기준은 '한글 음절이 가장 많이 살아나는 인코딩' — 틀린 인코딩으로 읽으면
       한글 대신 한자·깨진 문자가 나오므로 점수가 급락한다."""
    if isinstance(raw, str):
        return raw
    declared = None
    try:
        ct = (resp.headers.get('Content-Type') or '') if resp is not None else ''
        m = re.search(r'charset\s*=\s*["\']?([\w-]+)', ct, re.I)
        if m:
            declared = m.group(1).lower()
    except Exception:
        pass
    if not declared:
        try:
            head = raw[:4096].decode('ascii', errors='ignore')
            m = re.search(r'<meta[^>]+charset\s*=\s*["\']?([\w-]+)', head, re.I)
            if m:
                declared = m.group(1).lower()
        except Exception:
            pass

    order = []
    if declared:
        order.append({'euckr': 'euc-kr', 'ks_c_5601-1987': 'cp949',
                      'utf8': 'utf-8'}.get(declared, declared))
    for enc in ('utf-8', 'cp949', 'euc-kr'):
        if enc not in order:
            order.append(enc)

    best_txt, best_score, best_enc = None, -1, None
    for enc in order:
        try:
            txt = raw.decode(enc, errors='ignore')
        except Exception:
            continue
        score = len(_HANGUL_RE.findall(txt[:200000]))
        if score > best_score:
            best_txt, best_score, best_enc = txt, score, enc
    if best_txt is None:
        return raw.decode('utf-8', errors='ignore')

    # 인코딩이 바뀐 것을 눈치챌 수 있도록 태그별로 1회만 알린다
    if tag and _NAVER_ENC_SEEN.get(tag) != best_enc:
        _NAVER_ENC_SEEN[tag] = best_enc
        note = '' if not declared else f" (선언 charset={declared})"
        print(f"  [네이버 인코딩] {tag}: {best_enc} 사용 · 한글 {best_score}자{note}")
    return best_txt


# ===== 시세 조회 함수 =====

def _day_change_from_closes(closes, meta=None):
    """일간 변동률(%) 계산.
    Yahoo meta.previousClose는 미국 장 마감 시간대(한국 낮)에 마지막 종가와 같은 값을
    리턴하는 경우가 있어 등락률이 0%로 나오는 버그가 있음.
    → 차트 종가 배열의 마지막 두 유효값으로 직접 계산 (meta는 폴백)."""
    vals = [c for c in closes if c is not None] if closes else []
    if len(vals) >= 2 and vals[-2]:
        return (vals[-1] - vals[-2]) / vals[-2] * 100
    if meta:
        price = meta.get('regularMarketPrice')
        prev = meta.get('previousClose') or meta.get('chartPreviousClose')
        if price and prev and prev != price:
            return (price - prev) / prev * 100
    return 0


def fetch_yahoo_detail(ticker):
    """Yahoo Finance v8 chart API로 현재가 + 일간변동률 조회"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?interval=1d&range=5d"
    try:
        data = yahoo.fetch(url)
        result = data['chart']['result'][0]
        meta = result['meta']
        # 차트 데이터에서 실제 마지막 종가 사용 (regularMarketPrice보다 정확)
        closes = result.get('indicators', {}).get('quote', [{}])[0].get('close', [])
        # 마지막 유효 종가 찾기
        last_close = None
        for c in reversed(closes):
            if c is not None:
                last_close = c
                break
        price = last_close or meta.get('regularMarketPrice', 0)
        day_chg = _day_change_from_closes(closes, meta)
        if price and price > 0:
            return {'price': round(price, 4), 'dayChange': round(day_chg, 2)}
    except Exception:
        pass
    return None

def fetch_naver_detail(stock_code):
    """네이버 금융 API로 국내 주식 현재가 + 일간변동률 조회"""
    ctx = ssl.create_default_context()
    try:
        url = f"https://m.stock.naver.com/api/stock/{stock_code}/basic"
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X)',
            'Referer': 'https://m.stock.naver.com/'
        })
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            data = json.loads(r.read())
            price_str = data.get('closePrice', '') or data.get('currentPrice', '')
            if price_str:
                price = float(price_str.replace(',', ''))
                chg_rate = 0
                try:
                    chg_rate = float(data.get('compareToPreviousClosePrice', {}).get('rate', '0').replace(',',''))
                except Exception:
                    try:
                        chg_rate = float(data.get('fluctuationsRatio', '0').replace(',',''))
                    except Exception:
                        pass
                return {'price': price, 'dayChange': round(chg_rate, 2)}
    except Exception:
        pass
    # 방법 2: 시세 페이지 스크래핑 (변동률 없이 가격만)
    try:
        url2 = f"https://finance.naver.com/item/main.naver?code={stock_code}"
        req2 = urllib.request.Request(url2, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req2, timeout=10, context=ctx) as r:
            html = _naver_decode(r.read(), r, 'item/main')
            match = re.search(r'<dd>현재가.*?<span class="blind">([0-9,]+)</span>', html, re.DOTALL)
            if match:
                return {'price': float(match.group(1).replace(',', '')), 'dayChange': 0}
    except Exception:
        pass
    return None

def fetch_naver_price(stock_code):
    """하위 호환 — 가격만 리턴"""
    r = fetch_naver_detail(stock_code)
    return r['price'] if r else None




def fetch_price_detail(ticker):
    """티커로 현재가 + 일간변동률 조회"""
    if ticker.endswith('.KS') or ticker.endswith('.KQ'):
        code = ticker.split('.')[0]
        result = fetch_naver_detail(code)
        if result:
            return result
        return fetch_yahoo_detail(ticker)
    else:
        return fetch_yahoo_detail(ticker)

# ===== 발행주식수 (Shares Outstanding) =====

_SHARES_CACHE = {}  # {ticker: (timestamp, shares_raw_count)} - 24h cache


# 다중 클래스 주식: Yahoo의 sharesOutstanding은 특정 클래스만 카운트하는 경우가 있어
# 시총 계산에 직접 사용 시 부정확. 이런 종목은 marketCap/price 또는 알려진 총 발행주식수 우선.
_MULTI_CLASS_TICKERS = {
    # Alphabet (GOOG=Class C, GOOGL=Class A, 그 외 미상장 Class B 포함 총 발행주식 ~12.2B)
    'GOOG': 12_200_000_000,
    'GOOGL': 12_200_000_000,
    # Berkshire (BRK-B 1500주 = BRK-A 1주 환산. 총 시총 기준 BRK-B 환산 ~2.16B)
    'BRK-B': 2_160_000_000,
    'BRK.B': 2_160_000_000,
    # Meta (Class A + Class B). META는 sharesOutstanding이 보통 정확하지만 보강용
}


def fetch_shares_yahoo(ticker):
    """Yahoo Finance v10 quoteSummary → 전체 발행주식수 (raw count).
       multi-class 대응: impliedSharesOutstanding > sharesOutstanding > marketCap/price"""
    # 1순위: 명시적 override (Yahoo가 부정확한 ticker)
    override = _MULTI_CLASS_TICKERS.get(ticker.upper())
    if override:
        return override

    url = (f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/"
           f"{urllib.parse.quote(ticker)}?modules=defaultKeyStatistics,price")
    try:
        data = yahoo.fetch(url)
        result = data['quoteSummary']['result'][0]
        ks = result.get('defaultKeyStatistics') or {}
        price = result.get('price') or {}

        # 2순위: impliedSharesOutstanding (multi-class의 총 희석 발행수 — 가장 정확)
        implied = (ks.get('impliedSharesOutstanding') or {}).get('raw')
        # 3순위: sharesOutstanding (single-class에 한해 정확)
        regular = (ks.get('sharesOutstanding') or {}).get('raw')
        # 4순위: marketCap / price (전체 회사 가치 / 주가 = 전체 환산 주식수)
        mcap = (price.get('marketCap') or {}).get('raw')
        cur = (price.get('regularMarketPrice') or {}).get('raw')
        mcap_derived = int(mcap / cur) if (mcap and cur and cur > 0) else None

        # impliedShares가 있고 regular보다 충분히 크면 (>5% 차이) multi-class로 판단 → implied 사용
        if implied and implied > 0:
            if not regular or implied >= regular * 1.05:
                return int(implied)
        # 그 외에는 regular과 marketCap-derived 중 더 큰 값 선택
        # (Yahoo가 regularShares만 single-class로 줘도 marketCap은 종종 전체를 반영)
        candidates = [c for c in (regular, mcap_derived) if c and c > 0]
        if candidates:
            return int(max(candidates))
    except Exception as e:
        print(f"  Yahoo shares {ticker}: 실패 ({e})")
    return None


def fetch_shares_naver(stock_code):
    """네이버 금융에서 상장주식수 조회 (raw count).
       1) 통합 JSON API → 2) HTML 메인 페이지 스크래핑 (가장 신뢰도 높음)"""
    ctx = ssl.create_default_context()
    headers_json = {
        'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X)',
        'Referer': 'https://m.stock.naver.com/'
    }

    # 1) 통합 JSON API (basic + integration)
    for path in (f'/api/stock/{stock_code}/integration',
                 f'/api/stock/{stock_code}/basic'):
        try:
            url = f"https://m.stock.naver.com{path}"
            req = urllib.request.Request(url, headers=headers_json)
            with urllib.request.urlopen(req, timeout=8, context=ctx) as r:
                data = json.loads(r.read())
        except Exception:
            continue
        # 다양한 응답 구조에서 발행주식수 필드를 재귀 탐색
        target_keys = ('listedStockCount', 'listedStockCnt', 'totalListedStock',
                       'listingStockCnt', 'sharesOutstanding', 'numberOfShares',
                       'totalShares', 'issuedShareCnt')
        def find_in(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k in target_keys and v:
                        try:
                            s = str(v).replace(',', '').strip()
                            n = int(float(s))
                            if n > 1000:
                                return n
                        except Exception:
                            pass
                    found = find_in(v)
                    if found:
                        return found
            elif isinstance(obj, list):
                for item in obj:
                    found = find_in(item)
                    if found:
                        return found
            return None
        n = find_in(data)
        if n:
            return n

    # 2) HTML 메인 페이지 스크래핑 — 가장 안정적
    try:
        url = f"https://finance.naver.com/item/main.naver?code={stock_code}"
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
            'Referer': 'https://finance.naver.com/',
            'Accept-Language': 'ko-KR,ko;q=0.9',
        })
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            html = _naver_decode(r.read(), r, 'item/main')
        # 패턴 1: 시가총액 박스의 상장주식수 행
        # <th>상장주식수</th> ... <em>30,944,375</em>
        m = re.search(r'상장주식수[^<]*</[^>]+>[\s\S]{0,500}?<em[^>]*>\s*([\d,]+)\s*</em>',
                      html)
        if not m:
            # 패턴 2: 더 느슨한 매칭
            m = re.search(r'상장주식수[\s\S]{0,400}?<em[^>]*>\s*([\d,]+)\s*</em>',
                          html)
        if not m:
            # 패턴 3: 표 셀 형식
            m = re.search(r'상장주식수[^\d]+([\d,]{6,})', html)
        if m:
            try:
                n = int(m.group(1).replace(',', ''))
                if n > 1000:
                    return n
            except Exception:
                pass
    except Exception as e:
        print(f"  Naver HTML shares {stock_code}: 실패 ({e})")

    return None


def fetch_shares_pykrx(stock_code):
    """pykrx의 get_market_cap → 상장주식수 (가장 신뢰도 높음 - KRX 공식 데이터)."""
    try:
        from pykrx import stock
    except ImportError:
        return None
    try:
        # 영업일 기준 가장 최근 데이터 — 오늘부터 7일 전까지 시도
        today = datetime.date.today()
        for back in range(0, 8):
            d = (today - datetime.timedelta(days=back)).strftime('%Y%m%d')
            try:
                df = stock.get_market_cap(d, d, stock_code)
                if df is None or df.empty:
                    continue
                # 컬럼: ['시가총액', '거래량', '거래대금', '상장주식수']
                col = '상장주식수'
                if col in df.columns:
                    val = int(df[col].iloc[-1])
                    if val > 1000:
                        return val
            except Exception:
                continue
    except Exception as e:
        print(f"  pykrx shares {stock_code}: 실패 ({e})")
    return None


def _shares_from_heatmap(code):
    """네이버 시가총액 API(히트맵 데이터)의 시총÷현재가 → 상장주식수.
       네이버 시총 = 현재가 × 상장주식수(보통주·우선주 각각)이고 억원 단위라
       시총 1,000억 이상이면 오차 0.05% 미만. 2026-09 네이버 개편으로 상장주식수 칸이
       사라진 뒤 국내 종목이 전부 Yahoo 값(삼성전자는 우선주까지 합산)으로 떨어지던 문제 대응."""
    try:
        data = _KR_HEATMAP_CACHE.get('data')
        if not data or not data.get('stocks'):
            data = fetch_kr_heatmap()      # 첫 수집이면 20~40초 (락 공유)
    except Exception as e:
        print(f"  네이버 시총 기반 주식수 {code}: 실패 ({e})")
        return None
    for s in data.get('stocks') or []:
        if s.get('code') == code:
            cap, price = s.get('market_cap'), s.get('price')
            if cap and price and price > 0:
                n = int(round(cap * 1e8 / price))
                return n if n > 1000 else None
            return None
    return None


def fetch_shares_outstanding(ticker, use_cache=True):
    """티커의 발행주식수(raw count) 조회. 24시간 메모리 캐시.
       국내: pykrx(KRX 공식, 사용 가능할 때만) → 네이버 시총÷현재가 → Naver 개별 → Yahoo
       (Yahoo는 국내 종목에 우선주를 합치는 등 부정확한 경우가 많아 최후순위)
       해외: Yahoo."""
    if use_cache:
        cached = _SHARES_CACHE.get(ticker)
        if cached:
            ts, val = cached
            if time.time() - ts < 86400:
                return val
    shares = None
    source = ''
    if ticker.endswith('.KS') or ticker.endswith('.KQ'):
        code = ticker.split('.')[0]
        if _pykrx_ok():
            shares = fetch_shares_pykrx(code)
            if shares:
                source = 'pykrx'
        if not shares:
            shares = _shares_from_heatmap(code)
            if shares:
                source = 'naver시총'
        if not shares:
            shares = fetch_shares_naver(code)
            if shares:
                source = 'naver'
        if not shares:
            shares = fetch_shares_yahoo(ticker)
            if shares:
                source = 'yahoo'
    else:
        shares = fetch_shares_yahoo(ticker)
        if shares:
            source = 'yahoo'
    if shares:
        _SHARES_CACHE[ticker] = (time.time(), shares)
        # source 정보는 로그에서만 사용
        _SHARES_CACHE[ticker + '__src'] = source
    return shares


_FX_CACHE = {'ts': 0, 'rate': None}
_FX_TTL = 600  # 10분


def fetch_exchange_rate():
    """USD/KRW 환율 조회 (10분 캐시 — 매 요청마다 외부 API 호출하지 않음)"""
    now = time.time()
    if _FX_CACHE['rate'] and now - _FX_CACHE['ts'] < _FX_TTL:
        return _FX_CACHE['rate']
    rate = _fetch_exchange_rate_raw()
    _FX_CACHE['ts'] = now
    _FX_CACHE['rate'] = rate
    return rate


def _fetch_exchange_rate_raw():
    """USD/KRW 환율 실제 조회"""
    ctx = ssl.create_default_context()
    try:
        req = urllib.request.Request('https://open.er-api.com/v6/latest/USD',
                                     headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            data = json.loads(r.read())
            return data['rates']['KRW']
    except Exception:
        pass
    try:
        req = urllib.request.Request(
            'https://m.stock.naver.com/front-api/v1/marketIndex/prices?category=exchange&reutersCode=FX_USDKRW',
            headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://m.stock.naver.com/'})
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            data = json.loads(r.read())
            return float(data['result'][0]['closePrice'].replace(',', ''))
    except Exception:
        return 1380.0


# ===== 지수 YTD =====

def _fetch_one_index(name, ticker, year_start, now_ts):
    """지수 1종 조회: Yahoo → (국내 지수만) 네이버 백업"""
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?period1={year_start}&period2={now_ts}&interval=1d"
        data = yahoo.fetch(url)
        result = data['chart']['result'][0]
        closes = result['indicators']['quote'][0]['close']
        first_close = next((c for c in closes if c is not None), None)
        meta = result['meta']
        # 마지막 유효 종가를 현재가로 사용 (regularMarketPrice는 휴장 시 갱신 안 될 수 있음)
        last_close = next((c for c in reversed(closes) if c is not None), None)
        current = last_close or meta.get('regularMarketPrice')
        day_chg = _day_change_from_closes(closes, meta)
        if first_close and current:
            ytd = ((current - first_close) / first_close) * 100
            print(f"  지수 {name}: {current:,.2f} (일간 {day_chg:+.2f}% / YTD {ytd:+.2f}%)")
            return {'price': current, 'ytd': round(ytd, 2),
                    'dayChange': round(day_chg, 2)}
    except Exception:
        pass
    # 네이버 백업
    if name in ('KOSPI', 'KOSDAQ'):
        ctx = ssl.create_default_context()
        try:
            url2 = f"https://m.stock.naver.com/api/index/{name}/basic"
            req2 = urllib.request.Request(url2, headers={
                'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X)',
                'Referer': 'https://m.stock.naver.com/'
            })
            with urllib.request.urlopen(req2, timeout=10, context=ctx) as r:
                d = json.loads(r.read())
                price = float(d.get('closePrice', '0').replace(',', ''))
                ytd_val = float(d.get('ytdRateOfChange', '0').replace(',', ''))
                try:
                    day_val = float(str(d.get('fluctuationsRatio', '0')).replace(',', ''))
                except Exception:
                    day_val = 0
                print(f"  지수 {name} (네이버): {price:,.2f} (YTD {ytd_val:+.2f}%)")
                return {'price': price, 'ytd': round(ytd_val, 2),
                        'dayChange': round(day_val, 2)}
        except Exception:
            pass
    print(f"  지수 {name}: 조회 실패")
    return {'price': 0, 'ytd': 0, 'dayChange': 0}


def fetch_index_ytd():
    """주요 지수 YTD 수익률 조회 (4종 병렬)"""
    indices = {
        'KOSPI': '^KS11', 'KOSDAQ': '^KQ11',
        'NASDAQ': '^IXIC', 'S&P500': '^GSPC'
    }
    year_start = int(datetime.datetime(datetime.datetime.now().year, 1, 1).timestamp())
    now_ts = int(time.time())
    results = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        future_map = {ex.submit(_fetch_one_index, n, t, year_start, now_ts): n
                      for n, t in indices.items()}
        for fut in future_map:
            n = future_map[fut]
            try:
                results[n] = fut.result(timeout=35)
            except Exception:
                results[n] = {'price': 0, 'ytd': 0, 'dayChange': 0}
    return results


# ===== 글로벌 시가총액 Top 20 =====

def scrape_top20():
    """companiesmarketcap.com에서 Top 20 기업 리스트 스크래핑"""
    ctx = ssl.create_default_context()
    url = 'https://companiesmarketcap.com/'
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml',
        'Accept-Language': 'en-US,en;q=0.9',
    })
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            html = r.read().decode('utf-8', errors='ignore')

        companies = []
        # 테이블 행 파싱: 각 기업의 이름, 티커, 시가총액, 주가, 일간변동 추출
        rows = re.findall(r'<tr>(.*?)</tr>', html, re.DOTALL)
        for row in rows:
            if len(companies) >= 20:
                break
            # 기업명
            name_match = re.search(r'<div class="company-name">\s*(.*?)\s*</div>', row)
            # 티커
            ticker_match = re.search(r'<div class="company-code">\s*(.*?)\s*</div>', row)
            # 시가총액 (첫 번째 td.market-cap)
            mcap_match = re.search(r'<td[^>]*class="[^"]*td-right[^"]*"[^>]*>\s*\$([0-9,.]+)\s*(T|B|M)', row)
            # 주가
            price_match = re.search(r'<td[^>]*class="[^"]*td-right[^"]*"[^>]*>\s*\$([0-9,.]+)\s*</td>', row)
            # 일간 변동률
            chg_match = re.search(r'<span[^>]*class="[^"]*(?:positive|negative)[^"]*"[^>]*>\s*([0-9.]+)%', row)
            chg_sign_match = re.search(r'class="[^"]*negative[^"]*"', row)

            if name_match and ticker_match and mcap_match:
                name = re.sub(r'<[^>]+>', '', name_match.group(1)).strip()
                ticker = re.sub(r'<[^>]+>', '', ticker_match.group(1)).strip()
                mcap_val = float(mcap_match.group(1).replace(',', ''))
                mcap_unit = mcap_match.group(2)
                if mcap_unit == 'T':
                    mcap = mcap_val * 1e12
                elif mcap_unit == 'B':
                    mcap = mcap_val * 1e9
                else:
                    mcap = mcap_val * 1e6

                price = 0
                if price_match:
                    price = float(price_match.group(1).replace(',', ''))

                day_chg = 0
                if chg_match:
                    day_chg = float(chg_match.group(1))
                    if chg_sign_match:
                        day_chg = -day_chg

                print(f"  스크래핑 #{len(companies)+1}: {name} | 티커={ticker} | 가격=${price:,.2f} | 시총={mcap_val}{mcap_unit}")
                companies.append({
                    'rank': len(companies) + 1,
                    'name': name,
                    'ticker': ticker,
                    'price': price,
                    'currency': 'USD',
                    'dayChange': day_chg,
                    'ytd': 0,
                    'marketCap': mcap
                })

        if companies:
            print(f"  companiesmarketcap.com에서 {len(companies)}개 기업 스크래핑 성공")
            return companies
    except Exception as e:
        print(f"  companiesmarketcap.com 스크래핑 실패: {e}")
    return None


_TOP20_CACHE = {'ts': 0, 'data': None}
_TOP20_TTL = 300  # 5분
_TOP20_LOCK = threading.Lock()


def fetch_top_companies():
    """글로벌 시가총액 Top 20 (5분 캐시 + 동시 요청 직렬화).
       기존: 페이지를 열 때마다 풀 스크래핑 + Yahoo 20콜 → 캐시로 절약"""
    now = time.time()
    if _TOP20_CACHE['data'] and now - _TOP20_CACHE['ts'] < _TOP20_TTL:
        print(f"  Top20: 캐시 사용 ({int(now - _TOP20_CACHE['ts'])}초 전)")
        return _TOP20_CACHE['data']
    with _TOP20_LOCK:
        # 락 대기 중 다른 스레드가 채웠을 수 있음 → 재확인
        now = time.time()
        if _TOP20_CACHE['data'] and now - _TOP20_CACHE['ts'] < _TOP20_TTL:
            return _TOP20_CACHE['data']
        data = _fetch_top_companies_impl()
        if data:
            _TOP20_CACHE['ts'] = time.time()
            _TOP20_CACHE['data'] = data
        return data


def _fetch_top_companies_impl():
    """글로벌 시가총액 Top 20 — 사이트 스크래핑 우선, Yahoo 백업"""

    # 1단계: companiesmarketcap.com에서 스크래핑 시도
    print("  companiesmarketcap.com 스크래핑 시도...")
    scraped = scrape_top20()

    if scraped and len(scraped) >= 10:
        # 스크래핑 티커 → Yahoo Finance 티커 매핑 (현지 상장 → ADR 등)
        TICKER_MAP = {
            '2330': 'TSM',       # TSMC 대만 → ADR
            '2330.TW': 'TSM',
            '2330.TWO': 'TSM',
            'TSMC': 'TSM',
            '005930': '005930.KS',  # 삼성전자
            '000660': '000660.KS',  # SK하이닉스
            '2222': '2222.SR',      # Saudi Aramco
        }

        year_start = int(datetime.datetime(datetime.datetime.now().year, 1, 1).timestamp())
        now_ts = int(time.time())

        def enrich_from_yahoo(company):
            ticker = company['ticker']
            # 티커 매핑 적용
            yahoo_ticker = TICKER_MAP.get(ticker, ticker)
            try:
                url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_ticker)}?period1={year_start}&period2={now_ts}&interval=1d"
                data = yahoo.fetch(url, timeout=10)
                result = data['chart']['result'][0]
                meta = result['meta']
                closes = result['indicators']['quote'][0]['close']
                first_close = next((c for c in closes if c is not None), None)
                # 마지막 유효 종가 사용 (regularMarketPrice보다 정확)
                last_close = None
                for c in reversed(closes):
                    if c is not None:
                        last_close = c
                        break
                current = last_close or meta.get('regularMarketPrice', 0)
                currency = meta.get('currency', 'USD')
                # 티커 업데이트
                company['ticker'] = yahoo_ticker
                # 주가 보정
                if current and current > 0:
                    company['price'] = round(current, 2)
                    company['currency'] = currency
                    company['dayChange'] = round(_day_change_from_closes(closes, meta), 2)
                # YTD 보정
                if first_close and current:
                    company['ytd'] = round(((current - first_close) / first_close) * 100, 2)
                print(f"  Top20 보강 {ticker}→{yahoo_ticker}: {current:,.2f} {currency} (YTD {company['ytd']:+.2f}%)")
            except Exception as e:
                print(f"  Top20 보강 {ticker}: 실패 ({e})")
            return company

        with ThreadPoolExecutor(max_workers=5) as executor:
            scraped = list(executor.map(enrich_from_yahoo, scraped))

        # 신규 상장 보강: 소스 사이트가 아직 반영하지 못한 대형 신규상장 종목 주입
        # (SpaceX 2026-06-12 나스닥 상장, 주식수 13.076B — S-1/FactSet 기준)
        # (Anthropic 2026-11-19 나스닥 상장, 공모 후 전 클래스 발행주식수 13,219,642,276주 — 투자설명서 기준)
        NEW_LISTINGS = [('SPCX', 'SpaceX', 13.076e9),
                        ('ANT', 'Anthropic', 13.219642276e9)]
        existing_tickers = {c.get('ticker', '').upper() for c in scraped}
        existing_names = {c.get('name', '').lower() for c in scraped}
        for nl_ticker, nl_name, nl_shares in NEW_LISTINGS:
            if nl_ticker in existing_tickers or nl_name.lower() in existing_names:
                continue
            try:
                url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(nl_ticker)}"
                       f"?period1={year_start}&period2={now_ts}&interval=1d")
                data = yahoo.fetch(url, timeout=10)
                result = data['chart']['result'][0]
                meta = result['meta']
                closes = result['indicators']['quote'][0]['close']
                last_close = None
                for c in reversed(closes):
                    if c is not None:
                        last_close = c
                        break
                current = last_close or meta.get('regularMarketPrice', 0)
                first_close = next((c for c in closes if c is not None), None)
                if current and current > 0:
                    mcap = current * nl_shares
                    ytd = ((current - first_close) / first_close * 100) if first_close else 0
                    scraped.append({
                        'rank': 0,
                        'name': nl_name,
                        'ticker': nl_ticker,
                        'price': round(current, 2),
                        'currency': meta.get('currency', 'USD'),
                        'dayChange': round(_day_change_from_closes(closes, meta), 2),
                        'ytd': round(ytd, 2),
                        'marketCap': round(mcap)
                    })
                    print(f"  Top20 신규상장 주입: {nl_name}({nl_ticker}) ${current:,.2f} | 시총 ${mcap/1e12:.2f}T")
            except Exception as e:
                print(f"  Top20 신규상장 {nl_ticker} 주입 실패: {e}")

        # 시총순 재정렬 → 상위 20개 → 랭크 재부여
        scraped = sorted(scraped, key=lambda c: c.get('marketCap', 0), reverse=True)[:20]
        for i, c in enumerate(scraped):
            c['rank'] = i + 1

        return scraped

    # 2단계: 스크래핑 실패 시 Yahoo Finance 하드코딩 백업
    print("  스크래핑 실패 → Yahoo Finance 백업 사용")
    BACKUP = [
        ('SPCX','SpaceX',13.076e9), ('ANT','Anthropic',13.219642276e9),
        ('NVDA','NVIDIA',24.30e9), ('GOOG','Alphabet',12.11e9),
        ('AAPL','Apple',14.69e9), ('MSFT','Microsoft',7.43e9),
        ('AMZN','Amazon',10.76e9), ('TSM','TSMC',5.19e9),
        ('AVGO','Broadcom',4.73e9), ('2222.SR','Saudi Aramco',241.86e9),
        ('TSLA','Tesla',3.75e9), ('META','Meta',2.54e9),
        ('005930.KS','Samsung',6.57e9), ('WMT','Walmart',7.96e9),
        ('BRK-B','Berkshire',2.16e9), ('000660.KS','SK Hynix',0.71e9),
        ('LLY','Eli Lilly',0.892e9), ('MU','Micron',1.128e9),
        ('JPM','JPMorgan',2.679e9), ('AMD','AMD',1.631e9),
        ('INTC','Intel',5.026e9), ('ASML','ASML',0.386e9),
    ]
    year_start = int(datetime.datetime(datetime.datetime.now().year, 1, 1).timestamp())
    now_ts = int(time.time())
    fx_rate = fetch_exchange_rate()

    def fetch_one(item):
        ticker, name, shares_out = item
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?period1={year_start}&period2={now_ts}&interval=1d"
            data = yahoo.fetch(url, timeout=15)
            result = data['chart']['result'][0]
            meta = result['meta']
            closes = result['indicators']['quote'][0]['close']
            # 마지막 유효 종가 사용
            last_close = None
            for c in reversed(closes):
                if c is not None:
                    last_close = c
                    break
            current = last_close or meta.get('regularMarketPrice', 0)
            first_close = next((c for c in closes if c is not None), None)
            currency = meta.get('currency', 'USD')

            day_chg = _day_change_from_closes(closes, meta)
            ytd = ((current - first_close) / first_close * 100) if first_close else 0
            price_usd = current
            if currency == 'KRW':
                price_usd = current / fx_rate if fx_rate else current / 1380
            elif currency == 'SAR':
                price_usd = current * 0.2667
            market_cap = price_usd * shares_out
            print(f"  Top20 {ticker}: {current:,.2f} {currency} (YTD {ytd:+.2f}%)")
            return {
                'ticker': ticker, 'name': name,
                'price': round(current, 2), 'currency': currency,
                'dayChange': round(day_chg, 2), 'ytd': round(ytd, 2),
                'marketCap': round(market_cap)
            }
        except Exception as e:
            if ticker.endswith('.KS') or ticker.endswith('.KQ'):
                try:
                    code = ticker.split('.')[0]
                    price = fetch_naver_price(code)
                    if price:
                        price_usd = price / fx_rate if fx_rate else price / 1380
                        return {
                            'ticker': ticker, 'name': name,
                            'price': round(price, 2), 'currency': 'KRW',
                            'dayChange': 0, 'ytd': 0,
                            'marketCap': round(price_usd * shares_out)
                        }
                except Exception:
                    pass
            print(f"  Top20 {ticker}: 실패 ({e})")
            return {'ticker': ticker, 'name': name, 'price': 0, 'currency': 'USD',
                    'dayChange': 0, 'ytd': 0, 'marketCap': 0}

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(fetch_one, BACKUP))

    results.sort(key=lambda x: x['marketCap'], reverse=True)
    results = results[:20]   # 백업 목록이 20개를 넘으므로 상위 20개만 표시
    for i, r in enumerate(results):
        r['rank'] = i + 1
    return results


# ===== 한국 시장 지표: 투자자예탁금 + 신용잔고 =====

# 금투협 예탁금·신용잔고는 하루 중 아무 때나(보통 오후~저녁) 새 기준일이 올라온다.
# 예전엔 '당일 1회' 캐시라 아침에 열면 그날 저녁까지 갱신이 안 보였음 → 1시간 캐시
_KR_MARKET_CACHE = {'ts': 0, 'data': None}
_KR_MARKET_TTL = 3600

def _naver_dep_cache_files():
    """예탁금 누적 캐시 경로 (스크립트 폴더 우선, 문서 폴더 폴백)"""
    paths = [os.path.join(_SCRIPT_DIR, '.cache_naver_deposit.json')]
    try:
        paths.append(os.path.join(os.path.dirname(_KR_FOREIGN_CACHE_FALLBACK),
                                  '.cache_naver_deposit.json'))
    except Exception:
        pass
    return paths


def _naver_dep_merge_cache(rows, target_days=260):
    """네이버가 최근 N일만 내주더라도 과거를 잃지 않도록 실행마다 누적 저장.
       2026-09 리뉴얼 후 trendDeposit API가 startIdx/page를 무시하고
       최근 100일만 반환하는 것으로 보여, 부족분은 누적으로 메운다.
       (예탁금 본선은 KOFIA 286일 → 여기는 펀드잔액/힌트용 보조 계열)"""
    merged = {}
    for path in reversed(_naver_dep_cache_files()):
        try:
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    for r in (json.load(f) or []):
                        d = (r or {}).get('date')
                        if d:
                            merged[d] = r
        except Exception:
            pass
    before = len(merged)
    for r in (rows or []):
        if r.get('date'):
            merged[r['date']] = r
    out = [merged[d] for d in sorted(merged)][-target_days:]
    if out and len(merged) != before:          # 새 날짜가 생겼을 때만 저장
        try:
            body = json.dumps(out, ensure_ascii=False)
        except Exception:
            body = None
        if body:
            for path in _naver_dep_cache_files():
                try:
                    _safe_write_text(path, body)
                    break
                except Exception:
                    continue
    return out


def fetch_naver_deposit_history(target_days=260):
    """증시자금동향 (네이버 API). 실패하면 디스크 누적분으로 응답.
       2026-09 리뉴얼로 표 스크래핑이 불가능해졌고, 화면은 아래 API를 쓴다.
         https://stock.naver.com/api/domestic/market/trendDeposit?startIdx=N&pageSize=M
       필드명이 영문으로 바뀌었을 뿐 단위는 그대로 억원.
         customerDeposit           고객예탁금
         creditLoan                신용잔고
         beneficiaryCertificate*   수익증권(주식형/채권형/혼합형)
       반환 형식은 기존과 동일: [{'date','deposit','credit_total','fund_total'}, ...] 오름차순
    """
    url = 'https://stock.naver.com/api/domestic/market/trendDeposit'

    def collect(mode):
        rows, seen = [], set()
        idx = 0 if mode == 'startIdx' else 1
        guard = 0
        while len(rows) < target_days and guard < 40:
            guard += 1
            q = (f'?startIdx={idx}&pageSize=100' if mode == 'startIdx'
                 else f'?page={idx}&pageSize=100')
            data = _naver_api_json(url + q)
            items = (data or {}).get('content') or []
            if not items:
                break
            before = len(rows)
            for it in items:
                d = (it.get('bizdate') or '').strip()
                if len(d) != 8 or not d.isdigit():
                    continue
                iso = f'{d[:4]}-{d[4:6]}-{d[6:]}'
                if iso in seen:
                    continue
                dep = _napi_num(it.get('customerDeposit'))
                cred = _napi_num(it.get('creditLoan'))
                if dep is None and cred is None:
                    continue
                fund = sum(_napi_num(it.get(k)) or 0.0 for k in
                           ('beneficiaryCertificateStock', 'beneficiaryCertificateBond',
                            'beneficiaryCertificateMixing'))
                seen.add(iso)
                rows.append({'date': iso, 'deposit': dep or 0.0,
                             'credit_total': cred or 0.0, 'fund_total': fund})
            if len(rows) == before:      # 같은 구간이 반복되면 중단
                break
            # pageSize가 무시될 수 있으므로 실제 받은 건수만큼만 전진
            idx += len(items) if mode == 'startIdx' else 1
            if len(items) < 2:
                break
        return rows

    # startIdx / page 중 서버가 실제로 받는 쪽을 쓴다
    rows = []
    for mode in ('startIdx', 'page'):
        got = collect(mode)
        if len(got) > len(rows):
            rows = got
        if len(rows) >= target_days:
            break

    if rows:
        rows.sort(key=lambda x: x['date'])
        if len(rows) > target_days:
            rows = rows[-target_days:]
        merged = _naver_dep_merge_cache(rows, target_days)
        last = merged[-1] if merged else rows[-1]
        extra = f" · 누적 {len(merged)}일" if len(merged) > len(rows) else ""
        print(f"  네이버 예탁금: {len(rows)}일치 수집 [API]{extra} · 최신 {last['date']} "
              f"예탁금 {(last.get('deposit') or 0)/10000:.2f}조 / "
              f"신용 {(last.get('credit_total') or 0)/10000:.2f}조")
        return merged or rows

    merged = _naver_dep_merge_cache([], target_days)
    print("  네이버 예탁금: API 실패" + (f" → 누적 캐시 {len(merged)}일 사용 "
                                     f"(최신 {merged[-1]['date']})" if merged else ""))
    return merged

_PYKRX_STATE = {'ts': 0, 'ok': None}
_PYKRX_LOCK = threading.Lock()


def _pykrx_ok():
    """pykrx(=KRX 정보데이터시스템) 사용 가능 여부. 6시간 캐시.
       KRX가 비로그인 요청을 400/LOGOUT으로 막아 대부분의 환경에서 False →
       종목마다 실패할 호출을 반복하지 않도록 한 번만 확인한다."""
    with _PYKRX_LOCK:
        if (_PYKRX_STATE['ok'] is not None
                and time.time() - _PYKRX_STATE['ts'] < 6 * 3600):
            return _PYKRX_STATE['ok']
        ok = False
        try:
            from pykrx import stock
            d = _last_expected_krx_date(post_hour=24).replace('-', '')
            ok = bool(stock.get_market_ticker_list(d, market='KOSPI'))
        except ImportError:
            pass
        except Exception as e:
            print(f"  pykrx 사용 불가 ({str(e)[:80]}) → 6시간 동안 생략")
        _PYKRX_STATE.update(ts=time.time(), ok=ok)
        return ok

_KR_MARKET_FETCH_LOCK = threading.Lock()


def _kofia_parse_row(row):
    """
    KOFIA 행에서 날짜(YYYYMMDD류)와 숫자 필드들 추출.
    날짜 오인 방지: 8자리 숫자라도 월(01~12)/일(01~31) 범위와 실제 달력 유효성,
    그리고 '오늘 +1일 이내 / 2000년 이후'를 만족해야 날짜로 인정.
    (예: 신용융자 20,331,456백만원 → '2033-14-56' → 날짜 아님으로 올바르게 거부)
    """
    date_iso = None
    nums = {}
    today = datetime.date.today()
    for k, v in row.items():
        s = str(v).strip()
        d = re.sub(r'[^0-9]', '', s)
        if date_iso is None and len(d) == 8:
            try:
                dt = datetime.date(int(d[:4]), int(d[4:6]), int(d[6:]))
            except ValueError:
                dt = None
            if dt and datetime.date(2000, 1, 1) <= dt <= today + datetime.timedelta(days=1):
                date_iso = dt.isoformat()
                continue
        try:
            nums[k] = float(s.replace(',', ''))
        except ValueError:
            pass
    return date_iso, nums


def _kofia_col_no(key):
    m = re.search(r'(\d+)$', key)
    return int(m.group(1)) if m else 999


# 단위 스케일 후보: 억원(1)/백만원(0.01)/만원(1e-4)/천원(1e-5)/원(1e-8)/십억(10)/조(100)
_KOFIA_SCALES = (1, 0.01, 1e-4, 1e-5, 1e-8, 10, 100)


# ===== KOFIA freesis 공통 데이터셋 로더 (통계 1개 = 요청 1회, 프로세스 내 캐시) =====
_KOFIA_DATASET_CACHE = {}   # (obj_nm, start, end) -> [(date_iso, {key: float}), ...]


_KOFIA_OPENER = {'ts': 0, 'opener': None}
_KOFIA_OPENER_LOCK = threading.Lock()


def _kofia_opener():
    """freesis 세션 (10분 재사용 — 예전엔 100일 구간 요청마다 새 세션+메인 방문)"""
    with _KOFIA_OPENER_LOCK:
        if _KOFIA_OPENER['opener'] and time.time() - _KOFIA_OPENER['ts'] < 600:
            return _KOFIA_OPENER['opener']
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )
        opener.addheaders = [
            ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                           'AppleWebKit/537.36 (KHTML, like Gecko) '
                           'Chrome/131.0.0.0 Safari/537.36'),
            ('Accept-Language', 'ko-KR,ko;q=0.9'),
        ]
        try:
            opener.open('https://freesis.kofia.or.kr/', timeout=10).read(2048)
        except Exception:
            pass  # 메인 접속 실패해도 API는 시도
        _KOFIA_OPENER.update(ts=time.time(), opener=opener)
        return opener

def _kofia_request_window(obj_nm, start, end, label):
    """freesis 단일 구간 요청 → 원본 rows(list of dict). 실패 시 []."""
    body = json.dumps({
        "dmSearch": {
            "tmpV40": "1000000",
            "tmpV41": "1",
            "tmpV1": "02",       # 일별
            "tmpV45": start.strftime('%Y%m%d'),
            "tmpV46": end.strftime('%Y%m%d'),
            "OBJ_NM": obj_nm,
        }
    }).encode('utf-8')
    req = urllib.request.Request(
        'https://freesis.kofia.or.kr/meta/getMetaDataList.do',
        data=body,
        headers={
            'Content-Type': 'application/json; charset=UTF-8',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'X-Requested-With': 'XMLHttpRequest',
            'Origin': 'https://freesis.kofia.or.kr',
            'Referer': 'https://freesis.kofia.or.kr/stat/FreeSIS.do',
        },
        method='POST',
    )
    try:
        with _kofia_opener().open(req, timeout=20) as r:
            raw = r.read().decode('utf-8', errors='ignore')
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # freesis 응답이 잘리는 경우(대용량 구간) → 마지막 완결 행까지만 복구
            data = _kofia_salvage_json(raw)
            if data is None:
                raise
            print(f"  {label} {obj_nm} {start:%Y%m%d}~{end:%Y%m%d}: "
                  f"잘린 JSON 복구 (일부 구간 손실 가능)")
    except Exception as e:
        print(f"  {label} {obj_nm} {start:%Y%m%d}~{end:%Y%m%d}: "
              f"요청 실패 ({str(e)[:80]})")
        return []

    for key in ('ds1', 'DS1', 'list', 'data'):
        if isinstance(data.get(key), list) and data[key]:
            return data[key]
    return []


def fetch_kofia_dataset(obj_nm, days=260, label='KOFIA', chunk_days=100):
    """
    freesis 통계 1개를 받아 [(date_iso, {컬럼키: float})] 로 파싱 (최신순 정렬).
    - 응답이 길면 freesis가 JSON을 잘라 보내므로 구간을 chunk_days씩 나눠 요청 후 병합
      (한 번에 요청하면 오래된 구간이 통째로 누락됨 → 차트 왼쪽이 비는 원인)
    - 같은 (통계, 기간)은 프로세스 내 캐시 → 예탁금/신용잔고가 같은 통계를 공유해도 1회만 요청
    실패 시 [] 반환.
    """
    end = datetime.date.today()
    start = end - datetime.timedelta(days=int(days * 1.6) + 10)
    ck = (obj_nm, start.isoformat(), end.isoformat())
    if ck in _KOFIA_DATASET_CACHE:
        return _KOFIA_DATASET_CACHE[ck]

    by_date = {}
    no_date = 0
    first_row = None
    win_end = end
    while win_end >= start:
        win_start = max(start, win_end - datetime.timedelta(days=chunk_days))
        rows = _kofia_request_window(obj_nm, win_start, win_end, label)
        if rows:
            if first_row is None:
                first_row = rows[0]
            for row in rows:
                d, nums = _kofia_parse_row(row)
                if d:
                    by_date.setdefault(d, nums)
                else:
                    no_date += 1
        win_end = win_start - datetime.timedelta(days=1)

    if not by_date:
        if first_row is not None:
            print(f"  {label} {obj_nm}: 날짜 파싱 0행 (일별 아님?) "
                  f"— 첫 행: {dict(list(first_row.items())[:8])}")
        _KOFIA_DATASET_CACHE[ck] = []
        return []

    parsed = sorted(by_date.items(), key=lambda x: x[0], reverse=True)
    print(f"  {label} {obj_nm}: {len(parsed)}일 병합 "
          f"({parsed[-1][0]} ~ {parsed[0][0]}"
          f"{f', 날짜없는 행 {no_date}개 제외' if no_date else ''})")
    _KOFIA_DATASET_CACHE[ck] = parsed
    return parsed


def _kofia_salvage_json(raw):
    """잘린 JSON 응답에서 마지막으로 완결된 행까지 복구 (freesis 간헐적 truncation 대응)."""
    m = re.search(r'"(ds1|DS1|list|data)"\s*:\s*\[', raw)
    if not m:
        return None
    arr_start = m.end()
    depth = 0
    last_ok = None
    in_str = False
    esc = False
    for i in range(arr_start, len(raw)):
        c = raw[i]
        if in_str:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                last_ok = i
    if last_ok is None:
        return None
    try:
        rows = json.loads('[' + raw[arr_start:last_ok + 1] + ']')
    except Exception:
        return None
    return {m.group(1): rows}


# ===== KOFIA 신용융자 잔고 (유가/코스닥 분리) =====
# freesis '증시자금 추이'(...060BO)에 신용거래융자 유가/코스닥이 함께 들어있음.
# → 예탁금과 같은 통계를 재사용(요청 0회 추가). 실패 시 다른 통계 후보로 확장.
_KOFIA_OBJ_CANDIDATES = [
    'STATSCU0100000060BO',   # 증시자금 추이 (예탁금 + 신용거래융자 유가/코스닥)
    'STATSCU0100000070BO',
    'STATSCU0100000080BO',
    'STATSCU0100000090BO',
    'STATSCU0100000100BO',
]


def _kofia_credit_pair_candidates(nums, target, tol=0.02):
    """
    한 행의 숫자 필드에서 '합이 target(억원)과 일치하는' (유가, 코스닥, 스케일) 후보를 전부 생성.
    - 두 컬럼 각각이 합계의 15~85%여야 함 (유가/코스닥 현실적 비중)
    - 합계 컬럼 자신이 후보에 섞이지 않도록, 쌍의 합과 같은 값을 가진 컬럼은 제외
    """
    out = []
    if not target or target <= 0:
        return out
    keys = [k for k, v in nums.items() if v and v > 0]
    for scale in _KOFIA_SCALES:
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                a, b = keys[i], keys[j]
                tot = nums[a] + nums[b]
                if tot <= 0:
                    continue
                if abs(tot * scale - target) / target > tol:
                    continue
                frac = nums[a] / tot
                if not (0.15 <= frac <= 0.85):
                    continue
                pair = ((a, b, scale) if _kofia_col_no(a) <= _kofia_col_no(b)
                        else (b, a, scale))
                if pair not in out:
                    out.append(pair)
    return out


# --- 신용잔고 유가/코스닥 배정 검증 (컬럼 이름이 없어서 지수 흐름으로 판별) ---
_CREDIT_IDX_CACHE = {}


def _credit_index_series(symbol):
    if symbol not in _CREDIT_IDX_CACHE:
        _CREDIT_IDX_CACHE[symbol] = _fetch_yahoo_index_history(symbol, years=2)
    return _CREDIT_IDX_CACHE[symbol]


def _corr_daily(series, index_map):
    """두 시계열(날짜→값)의 '전일 대비 변화율' 상관계수. 공통일 30일 미만이면 None."""
    dates = sorted(set(series) & set(index_map))
    xs, ys = [], []
    for prev, cur in zip(dates, dates[1:]):
        a0, a1 = series.get(prev), series.get(cur)
        b0, b1 = index_map.get(prev), index_map.get(cur)
        if not a0 or not b0:
            continue
        xs.append(a1 / a0 - 1)
        ys.append(b1 / b0 - 1)
    n = len(xs)
    if n < 30:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / (sxx * syy) ** 0.5


def _credit_orientation(first, second):
    """
    (first, second)를 (유가, 코스닥)으로 볼지 뒤집을지 판정.
    반환: (swap 여부, 설명 문자열). 판단 불가면 (False, '판단 보류').
    근거 1) 신용잔고 일변화와 지수 일변화의 상관 — 자기 시장 지수와 더 붙는다
    근거 2) 기간 전체 증감 방향 — 지수가 오른 시장의 신용잔고가 늘어난다
    """
    ks, kq = _credit_index_series('^KS11'), _credit_index_series('^KQ11')
    if not ks or not kq:
        return False, '지수 시계열 없음 → 컬럼 순서 유지'
    c = {('a', 'ks'): _corr_daily(first, ks), ('a', 'kq'): _corr_daily(first, kq),
         ('b', 'ks'): _corr_daily(second, ks), ('b', 'kq'): _corr_daily(second, kq)}
    if all(v is not None for v in c.values()):
        keep = c[('a', 'ks')] + c[('b', 'kq')]
        flip = c[('a', 'kq')] + c[('b', 'ks')]
        if abs(keep - flip) >= 0.05:
            txt = (f"상관 유지안 {keep:.2f} vs 뒤집기 {flip:.2f}")
            return (flip > keep), txt

    def growth(m):
        d = sorted(m)
        return (m[d[-1]] / m[d[0]] - 1) if len(d) > 5 and m[d[0]] else None

    ga, gb = growth(first), growth(second)
    gk, gq = growth(ks), growth(kq)
    if None not in (ga, gb, gk, gq) and (gk - gq) != 0:
        # 지수 상승률 차이가 큰 쪽에 신용 증가율이 큰 쪽을 붙인다
        keep = (ga - gb) * (gk - gq)
        if abs(gk - gq) > 0.1 and keep != 0:
            txt = (f"기간증감 신용 {ga*100:+.0f}%/{gb*100:+.0f}% vs "
                   f"지수 {gk*100:+.0f}%/{gq*100:+.0f}%")
            return (keep < 0), txt
    return False, '판단 보류 → 컬럼 순서 유지'


def fetch_kofia_credit_balance(days=260, naver_credit_map=None):
    """
    금융투자협회(KOFIA) freesis 신용거래융자 잔고 — 코스피/코스닥 분리의 원천.
    컬럼/단위는 '같은 날짜의 네이버 신용잔고 합계'와 대조해 추론하고,
    추가로 다른 날짜 여러 개에서 재검증(교차검증) → 우연히 맞는 컬럼 오인 방지.
    반환: {'kospi': {date_iso: 억원}, 'kosdaq': {...}} 또는 None
    """
    if not naver_credit_map:
        print("  KOFIA 신용잔고: 네이버 합계 힌트 없음 → 스킵 (검증 불가)")
        return None

    for obj_nm in _KOFIA_OBJ_CANDIDATES:
        parsed = fetch_kofia_dataset(obj_nm, days=days, label='KOFIA신용')
        if not parsed:
            continue
        common = [(d, n) for d, n in parsed if naver_credit_map.get(d)]
        if len(common) < 3:
            print(f"  KOFIA신용 {obj_nm}: 네이버와 공통 날짜 {len(common)}일 "
                  f"→ 검증 불가, 다음 후보")
            continue

        # 최근 공통일 3개에서 후보 쌍 생성 → 공통일 20개로 교차검증
        cands = []
        for d, nums in common[:3]:
            for p in _kofia_credit_pair_candidates(nums, naver_credit_map[d]):
                if p not in cands:
                    cands.append(p)
        if not cands:
            print(f"  KOFIA신용 {obj_nm}: 검증 불일치 → 다음 후보 "
                  f"(공통일 {common[0][0]}, 네이버 {naver_credit_map[common[0][0]]:,.0f}억, "
                  f"행: {dict(list(common[0][1].items())[:8])})")
            continue

        best = None
        cands.sort(key=lambda p: (_kofia_col_no(p[0]) + _kofia_col_no(p[1])))  # 재현성
        for (ka, kb, sc) in cands:
            errs = []
            for d, nums in common[:20]:
                a, b = nums.get(ka), nums.get(kb)
                if not a or not b or a <= 0 or b <= 0:
                    errs.append(1.0)
                    continue
                errs.append(abs((a + b) * sc - naver_credit_map[d]) / naver_credit_map[d])
            if len(errs) < 3:
                continue
            mean_err = sum(errs) / len(errs)
            # 오차가 비슷하면(0.2%p 이내) 앞쪽 컬럼 쌍을 유지 → 실행할 때마다 쌍이 바뀌지 않게
            if mean_err <= 0.02 and (best is None or mean_err < best[0] - 0.002):
                best = (mean_err, ka, kb, sc)
        if not best:
            print(f"  KOFIA신용 {obj_nm}: 후보 {len(cands)}개 모두 교차검증 실패 → 다음 후보")
            continue

        mean_err, kospi_key, kosdaq_key, scale = best
        kospi, kosdaq = {}, {}
        for d, nums in parsed:
            a, b = nums.get(kospi_key), nums.get(kosdaq_key)
            if a and b and a > 0 and b > 0:
                kospi[d] = a * scale
                kosdaq[d] = b * scale
        if not kospi:
            print(f"  KOFIA신용 {obj_nm}: 컬럼({kospi_key}/{kosdaq_key})은 맞았으나 "
                  f"유효 행 0개 → 다음 후보")
            continue

        # 컬럼 이름이 없으므로 지수 흐름과 대조해 유가/코스닥 배정을 검증한다
        flip, why = _credit_orientation(kospi, kosdaq)
        print(f"  KOFIA 신용잔고 배정 검증: {why} → "
              f"{'뒤집음' if flip else '컬럼 순서 유지'}")
        if flip:
            kospi, kosdaq = kosdaq, kospi
            kospi_key, kosdaq_key = kosdaq_key, kospi_key

        if CREDIT_SPLIT_SWAP or os.environ.get('CREDIT_SPLIT_SWAP') in ('1', 'true', 'yes'):
            kospi, kosdaq = kosdaq, kospi
            kospi_key, kosdaq_key = kosdaq_key, kospi_key
            print("  KOFIA 신용잔고: CREDIT_SPLIT_SWAP=True → 유가/코스닥 배정을 바꿔서 사용")

        last_d = max(kospi.keys())
        # 배정 근거가 '컬럼 순서'뿐이라, 1년 변화율을 함께 찍어 눈으로 검증할 수 있게 한다
        first_d = min(kospi.keys())
        def _chg(m):
            a, b = m.get(first_d), m.get(last_d)
            return f'{(b / a - 1) * 100:+.0f}%' if a and b else 'n/a'
        print(f"  KOFIA 신용잔고 배정: 유가={kospi_key} / 코스닥={kosdaq_key} · "
              f"{first_d}→{last_d} 변화 유가 {_chg(kospi)} / 코스닥 {_chg(kosdaq)}")
        print(f"  KOFIA 신용잔고: {len(kospi)}일치 수집 [{obj_nm}] — "
              f"유가={kospi_key}, 코스닥={kosdaq_key}, 스케일={scale}, "
              f"교차검증 오차 {mean_err*100:.2f}% · 최신 {last_d}: "
              f"유가 {kospi[last_d]/1e4:.2f}조 / 코스닥 {kosdaq[last_d]/1e4:.2f}조")
        return {'kospi': kospi, 'kosdaq': kosdaq}

    print("  KOFIA 신용잔고: 모든 후보 실패")
    return None


# ===== KOFIA 투자자예탁금 (1차 소스 · 네이버보다 하루(T-1) 빠름) =====
# freesis '증시자금 추이' 데이터셋에 투자자예탁금이 포함됨(객체코드 ...060BO).
# 컬럼/단위는 네이버 예탁금과 '공통 날짜'를 매칭해 자동 추론 → 오인 시 None(네이버 폴백).
_KOFIA_DEPOSIT_OBJ_CANDIDATES = [
    'STATSCU0100000060BO',  # 증시자금 추이 (투자자예탁금 등) — 코드 주석에서 확인됨
    'STATSCU0100000050BO',
]


def _kofia_pick_deposit_column(nums, hint):
    """KOFIA 한 행의 숫자 필드 중, 네이버 예탁금(hint)과 일치하는 (컬럼키, 스케일) 추론.
       스케일 후보: 억원(1)/백만원→억(0.01)/천원→억(1e-5)/원→억(1e-8)/만원→억(1e-4)."""
    if not hint or hint <= 0:
        return None
    scales = [1, 0.01, 1e-4, 1e-5, 1e-8, 100]
    best = None
    for k, v in nums.items():
        if not v or v <= 0:
            continue
        for sc in scales:
            val = v * sc
            if hint * 0.9 <= val <= hint * 1.1:   # ±10% 허용
                err = abs(val - hint) / hint
                if best is None or err < best[2]:
                    best = (k, sc, err)
    return (best[0], best[1]) if best else None


def fetch_kofia_deposit_history(days=260, naver_deposit_map=None):
    """
    금융투자협회(KOFIA) freesis 투자자예탁금 일별 시계열 — 네이버보다 하루(T-1) 빠른 원천.
    네이버 예탁금과 공통 날짜를 매칭해 컬럼/단위를 자동 추론(오인 방지).
    데이터셋은 fetch_kofia_dataset 캐시를 사용 → 신용잔고와 같은 통계면 요청 1회로 공유.
    반환: {date_iso: 예탁금(억원)} 또는 None(실패 시 네이버 폴백).
    """
    if not naver_deposit_map:
        print("  KOFIA 예탁금: 네이버 힌트 없음 → 스킵 (컬럼 검증 불가)")
        return None

    for obj_nm in _KOFIA_DEPOSIT_OBJ_CANDIDATES:
        parsed = fetch_kofia_dataset(obj_nm, days=days, label='KOFIA예탁금')
        if not parsed:
            continue

        # 공통 날짜로 컬럼·스케일 보정 (네이버와 같은 날 값이 일치해야 함)
        col = None
        cal_date = None
        for d, nums in parsed:
            if naver_deposit_map.get(d):
                col = _kofia_pick_deposit_column(nums, naver_deposit_map[d])
                if col:
                    cal_date = d
                    break
        if not col:
            print(f"  KOFIA예탁금 {obj_nm}: 컬럼 검증 실패 → 다음 후보. "
                  f"[진단] 첫 행 필드: {dict(list(parsed[0][1].items())[:14])}")
            continue

        key, scale = col
        out = {}
        for d, nums in parsed:
            v = nums.get(key)
            if v and v > 0:
                out[d] = v * scale
        if out:
            last_d = max(out.keys())
            print(f"  KOFIA 예탁금: {len(out)}일치 수집 [{obj_nm}] — 컬럼 보정 {cal_date} "
                  f"(키={key}, 스케일={scale}) · 최신 {last_d} "
                  f"{out[last_d] / 1e4:.2f}조")
            return out

    print("  KOFIA 예탁금: 모든 후보 실패 → 네이버 사용")
    return None


def fetch_kr_market_indicators(force=False):
    """동시 요청 직렬화 래퍼"""
    with _KR_MARKET_FETCH_LOCK:
        return _fetch_kr_market_indicators_impl(force)


def _fetch_kr_market_indicators_impl(force=False):
    """
    한국 증시 4대 지표를 1년치 일별로 수집:
      1. 투자자예탁금
      2. 신용비율 (= 신용잔고 합계 / 투자자예탁금 × 100)
      3. 코스피 신용잔고
      4. 코스닥 신용잔고

    1시간 메모리 캐시. force=True면 캐시 무시하고 재조회.
    """
    today = datetime.date.today().isoformat()
    age = time.time() - _KR_MARKET_CACHE['ts']
    if not force and _KR_MARKET_CACHE.get('data') and age < _KR_MARKET_TTL:
        print(f"  KR 시장지표: 캐시 사용 ({int(age // 60)}분 전)")
        return _KR_MARKET_CACHE['data']

    print("  KR 시장지표 조회 시작...")
    _KOFIA_DATASET_CACHE.clear()   # 다시 받을 때는 금투협 원본도 새로 (새 기준일 반영)
    deposit_rows = fetch_naver_deposit_history(target_days=260)

    # KOFIA(금융투자협회) 예탁금 — 네이버보다 하루(T-1) 빠른 원천(1차). 실패 시 네이버(폴백).
    naver_dep_map = {r['date']: r.get('deposit')
                     for r in deposit_rows if r.get('deposit')}
    kofia_dep = fetch_kofia_deposit_history(days=260, naver_deposit_map=naver_dep_map)

    # 코스피/코스닥 신용잔고 분리: KOFIA(금투협) 원천.
    # (예전의 KRX/pykrx 경로는 KRX 비로그인 차단으로 동작하지 않아 제거)
    kospi_map, kosdaq_map = {}, {}
    split_ok = False
    split_source = None
    if deposit_rows:
        naver_credit_map = {r['date']: r['credit_total']
                            for r in deposit_rows if r.get('credit_total')}
        kofia = fetch_kofia_credit_balance(days=260, naver_credit_map=naver_credit_map)
        if kofia:
            kospi_map = kofia['kospi']
            kosdaq_map = kofia['kosdaq']
            split_ok = bool(kospi_map and kosdaq_map)
            split_source = 'kofia' if split_ok else None

    if split_ok:
        print(f"  → 시장별 분리값 사용 (source: {split_source})")
    else:
        print("  → KOFIA 분리 실패: 네이버 신용잔고 합계만 사용")

    # 날짜 = 네이버 ∪ KOFIA. 예탁금 값은 KOFIA(원천·하루 빠름) 우선, 없으면 네이버.
    naver_by_date = {r['date']: r for r in deposit_rows}
    date_set = set(naver_by_date)
    if kofia_dep:
        date_set |= set(kofia_dep)
    if split_ok:
        # 신용잔고 원천(KRX/KOFIA)이 네이버보다 최신일 수 있음 → 날짜 확장
        date_set |= (set(kospi_map) | set(kosdaq_map))
    deposit_source = 'kofia+naver' if kofia_dep else 'naver'

    series = []
    for d in sorted(date_set):
        r = naver_by_date.get(d, {})
        deposit = (kofia_dep.get(d) if kofia_dep else None) or r.get('deposit') or 0
        kospi_amt = kospi_map.get(d, 0)
        kosdaq_amt = kosdaq_map.get(d, 0)
        naver_total = r.get('credit_total', 0)
        if split_ok and (kospi_amt or kosdaq_amt):
            total_credit = kospi_amt + kosdaq_amt
        else:
            total_credit = naver_total
            kospi_amt = 0
            kosdaq_amt = 0
        # KOFIA로만 추가된 신규(최신) 일자인데 예탁금/신용 중 하나라도 없으면 스킵
        # (신용비율 그래프에 깨진 0 포인트가 찍히는 것 방지)
        if d not in naver_by_date and (not deposit or not total_credit):
            continue
        ratio = (total_credit / deposit * 100) if (deposit and total_credit) else 0
        series.append({
            'date': d,
            'deposit': deposit,
            'credit_kospi': kospi_amt,
            'credit_kosdaq': kosdaq_amt,
            'credit_total': total_credit,
            'credit_ratio': round(ratio, 2),
            'fund_total': r.get('fund_total', 0),
        })

    credit_asof = max((s['date'] for s in series if s.get('credit_total')),
                      default=None)
    deposit_asof = max((s['date'] for s in series if s.get('deposit')),
                       default=None)
    payload = {
        'asOf': today,
        'unit': '억원',
        'series': series,
        'credit_asof': credit_asof,      # 신용잔고 최신 기준일 (예탁금과 다를 수 있음)
        'deposit_asof': deposit_asof,
        'krx_split': split_ok,   # KOSPI/KOSDAQ 분리 데이터 사용 여부 (키 이름은 화면 호환용)
        'split_source': split_source,  # 'kofia' | None
        'deposit_source': deposit_source,  # 'kofia+naver' | 'naver'
    }
    _KR_MARKET_CACHE['ts'] = time.time()
    _KR_MARKET_CACHE['data'] = payload
    print(f"  KR 시장지표: 총 {len(series)}일치 완료 (시장별 분리={split_ok})")
    return payload


# ===== 투자자별 매매동향 (코스피/코스닥 · 개인/외국인/기관 순매수) =====

_KR_INVESTOR_CACHE = {'ts': 0, 'data': None}
_KR_INVESTOR_TTL = 600  # 10분 (장중 갱신 반영)
_KR_INVESTOR_LOCK = threading.Lock()

# 2026-09 네이버 개편 후 화면(stock.naver.com/market/stock/kr/trend/trader)이 쓰는
# 일자별 API(trend/daily)만 사용한다. 구 HTML 표(investorDealTrendDay 410 등)와
# JS 번들 스캔으로 API를 추측하던 탐색 코드는 trend/daily 확정 후 제거.
_INV_DIR = os.path.dirname(os.path.abspath(__file__))
_INV_DATA_CACHE_FILE = os.path.join(_INV_DIR, '.cache_kr_investor.json')
_INV_PAGE = 'https://stock.naver.com/market/stock/kr/trend/trader'
_INV_STATE = {'fail_ts': 0}
_INV_FAIL_BACKOFF = 1800          # 실패하면 30분간 재시도 생략 (디스크 캐시로 응답)
_INV_KEEP_DAYS = 400              # 디스크 누적 보관 기간 (옛 파서가 남긴 2022년 행 정리)


def _inv_http(url, timeout=10):
    """(status, text). 네트워크 오류면 (0, '')."""
    hdr = dict(_NAVER_API_HEADERS)
    hdr['Referer'] = _INV_PAGE
    if not url.endswith('.js') and '/api/' not in url and 'front-api' not in url:
        hdr['Accept'] = 'text/html,application/xhtml+xml,*/*;q=0.8'
    try:
        req = urllib.request.Request(url, headers=hdr)
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as r:
            return r.status, r.read().decode('utf-8', errors='ignore')
    except urllib.error.HTTPError as e:
        return e.code, ''
    except Exception:
        return 0, ''


def _inv_load_disk():
    try:
        with open(_INV_DATA_CACHE_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _inv_merge(old, new, keep=120):
    cutoff = (datetime.date.today()
              - datetime.timedelta(days=_INV_KEEP_DAYS)).isoformat()
    m = {r['date']: dict(r) for r in (old or []) if r.get('date', '') >= cutoff}
    for r in new or []:
        prev = m.get(r['date'], {})
        merged = dict(prev)
        for k, v in r.items():
            if v is not None or k not in prev:     # 새 값이 비어 있으면 기존 값 유지
                merged[k] = v
        m[r['date']] = merged
    return sorted(m.values(), key=lambda x: x['date'])[-keep:]


# 실제 화면이 쓰는 일자별 API (trader 페이지 JS 번들에서 확인, 2026-09)
#   /api/domestic/market/trend/daily?tradeType=KRX&marketType=KOSPI&bizdate=YYYYMMDD
#                                    &startIdx=0&pageSize=30
#   응답: [{bizdate, netAmounts:[{investorGubun, diffValue}, ...]}, ...]
#   investorGubun  8000=개인 · 9000=외국인 · 9999=기관계   diffValue 단위 = 억원
_INV_DAILY_PATH = '/api/domestic/market/trend/daily'
_INV_DAILY_HOSTS = ('https://stock.naver.com', 'https://m.stock.naver.com')
# 화면 코드의 코드표 (문자열). 9001(기타외국인)은 외국인에 합산, 3100·7000은 기관 세부라 무시
_INV_GUBUN = {'8000': 'individual', '9000': 'foreign', '9001': 'foreign',
              '9999': 'institution'}
_INV_ROLES = ('individual', 'foreign', 'institution')
_INV_DAILY_DEBUG = os.path.join(_INV_DIR, '.debug_naver_trend_daily.txt')
_INV_DAILY_STATE = {'variant': None}


def _inv_json(text):
    t = (text or '').lstrip('﻿').strip()
    if t.startswith(")]}'"):
        t = t.split('\n', 1)[-1]
    return json.loads(t)


def _inv_gubun(v):
    t = str(v if v is not None else '').strip()
    if re.fullmatch(r'\d+(\.0+)?', t):
        t = t.split('.')[0]
    return _INV_GUBUN.get(t)


def _inv_parse_daily(obj):
    items = []

    def walk(o, depth=0):
        if depth > 6:
            return
        if isinstance(o, list):
            for x in o:
                walk(x, depth + 1)
        elif isinstance(o, dict):
            na = o.get('netAmounts')
            if isinstance(na, (list, dict)):
                items.append(o)
            else:
                for v in o.values():
                    walk(v, depth + 1)
    walk(obj)

    out = {}
    for it in items:
        raw_d = it.get('bizdate') or it.get('bizDate') or it.get('date') or ''
        d = re.sub(r'\D', '', str(raw_d))[:8]
        if len(d) != 8 or not d.startswith(('19', '20')):
            continue
        na = it['netAmounts']
        if isinstance(na, dict):                      # {'8000': {...}} 형태 대비
            na = [dict(v, investorGubun=k) if isinstance(v, dict)
                  else {'investorGubun': k, 'diffValue': v} for k, v in na.items()]
        row, codes = {}, {}
        for e in na:
            if not isinstance(e, dict):
                continue
            gub = e.get('investorGubun')
            if gub is None:
                gub = e.get('investorCode')
            v = _napi_num(e.get('diffValue'))
            if v is None:
                v = _napi_num(e.get('value'))
            if v is None:
                continue
            code = str(gub).split('.')[0].strip()
            codes[code] = codes.get(code, 0.0) + v
            role = _inv_gubun(gub)
            if role is not None:
                row[role] = row.get(role, 0.0) + v
        # 기관계(9999)가 없으면 세부 기관 합으로, 개인(8000)이 없으면 '전체 순매수 합 = 0'으로 역산
        if 'institution' not in row:
            subs = [c for c in ('1000', '2000', '3000', '3100', '4000', '5000',
                                '6000', '7000') if c in codes]
            if subs:
                row['institution'] = sum(codes[c] for c in subs)
        if ('individual' not in row and 'foreign' in row and 'institution' in row
                and '7100' in codes):
            row['individual'] = -(row['foreign'] + row['institution'] + codes['7100'])
        if 'foreign' in row:
            iso = f'{d[:4]}-{d[4:6]}-{d[6:]}'
            out[iso] = {'date': iso, **{k: row.get(k) for k in _INV_ROLES}}
    rows = sorted(out.values(), key=lambda x: x['date'])
    mags = sorted(abs(r[k]) for r in rows for k in _INV_ROLES if r[k] is not None)
    if mags:
        med = mags[len(mags) // 2]
        div = 1e8 if med >= 1e9 else (100.0 if med >= 1e6 else 1.0)   # 안전장치
        for r in rows:
            for k in _INV_ROLES:
                if r[k] is not None:
                    r[k] = round(r[k] / div, 1)
    return rows, len(items)


def _inv_daily_variants(market, today):
    yday = (datetime.date.today() - datetime.timedelta(days=1)).strftime('%Y%m%d')
    base = {'marketType': market}
    for host in _INV_DAILY_HOSTS:
        yield (host, {'tradeType': 'KRX', **base, 'bizdate': today})
        yield (host, {'tradeType': 'KRX', **base})
        yield (host, {**base, 'bizdate': today})
        yield (host, {'tradeType': 'KRX', **base, 'bizdate': yday})


def _inv_fetch_daily(market, target_days=20):
    today = datetime.date.today().strftime('%Y%m%d')
    variants = list(_inv_daily_variants(market, today))
    saved = _INV_DAILY_STATE['variant']
    if saved:
        host, keys = saved
        variants.insert(0, (host, {k: v for k, v in
                                   {'tradeType': 'KRX', 'marketType': market,
                                    'bizdate': today}.items() if k in keys}))
    diag = []
    for host, q0 in variants:
        got, idx, page_size = {}, 0, 30
        for _ in range(6):
            q = dict(q0, startIdx=str(idx), pageSize=str(page_size))
            url = f'{host}{_INV_DAILY_PATH}?{urllib.parse.urlencode(q)}'
            status, text = _inv_http(url)
            rows, n_items, err = [], 0, ''
            if status == 200 and text:
                try:
                    rows, n_items = _inv_parse_daily(_inv_json(text))
                except Exception as e:
                    err = f'JSON 아님({e.__class__.__name__})'
            if idx == 0:
                diag.append(f'{url}\n  → HTTP {status} · {len(text or "")}자 · '
                            f'netAmounts 항목 {n_items} · 파싱 {len(rows)}일 {err}\n'
                            f'  {(text or "")[:800]}\n')
            if not rows:
                break
            before = len(got)
            for r in rows:
                got[r['date']] = r
            _INV_DAILY_STATE['codes_sample'] = n_items
            if len(got) >= target_days or len(got) == before or len(rows) < page_size:
                break
            idx += len(rows)
        if len(got) >= 2:
            _INV_DAILY_STATE['variant'] = (host, tuple(q0.keys()))
            return sorted(got.values(), key=lambda x: x['date'])

    # 전부 실패 → 원문을 파일로 남기고 콘솔에도 요약
    try:
        with open(_INV_DAILY_DEBUG, 'a', encoding='utf-8') as f:
            f.write(f'\n##### {datetime.datetime.now():%Y-%m-%d %H:%M:%S} {market}\n')
            f.write('\n'.join(diag))
    except Exception:
        pass
    first = diag[0].split('\n') if diag else ['(요청 없음)']
    print(f"  매매동향 {market} [trend/daily] 실패: {first[1].strip() if len(first) > 1 else ''}")
    if len(first) > 2 and first[2].strip():
        print(f"    응답 앞부분: {first[2].strip()[:200]}")
    print("    전체 기록 → .debug_naver_trend_daily.txt")
    return []


def fetch_kr_investor_trend(force=False):
    """코스피/코스닥 투자자별 순매수 동향 (최근 20일, 10분 캐시 + 디스크 누적)"""
    with _KR_INVESTOR_LOCK:
        now = time.time()
        if (not force and _KR_INVESTOR_CACHE['data']
                and now - _KR_INVESTOR_CACHE['ts'] < _KR_INVESTOR_TTL):
            age = int(now - _KR_INVESTOR_CACHE['ts'])
            print(f"  매매동향: 캐시 사용 ({age}초 전)")
            return _KR_INVESTOR_CACHE['data']

        disk = _inv_load_disk()
        # 직전에 실패했으면 30분 동안은 재시도하지 않고 디스크 캐시로 응답
        if (not force and _INV_STATE['fail_ts']
                and now - _INV_STATE['fail_ts'] < _INV_FAIL_BACKOFF):
            return _inv_stale_payload(disk, '최근 수집 실패 (30분 후 재시도)')

        print("  매매동향: 수집 시작 (KOSPI/KOSDAQ)")
        want = 60 if len(disk.get('kospi') or []) < 20 else 20   # 캐시가 얇으면 넉넉히 백필
        kospi = _inv_fetch_daily('KOSPI', want)
        kosdaq = _inv_fetch_daily('KOSDAQ', want)

        if not (kospi or kosdaq):
            _INV_STATE['fail_ts'] = now
            print("  매매동향: 수집 실패 → 디스크 캐시로 응답 "
                  "(.debug_naver_trend_daily.txt 참고)")
            return _inv_stale_payload(disk, '네이버 매매동향 수집 실패')
        print(f"  매매동향: 일자별 API 수집 KOSPI {len(kospi)}일 / KOSDAQ {len(kosdaq)}일")

        _INV_STATE['fail_ts'] = 0
        all_k = _inv_merge(disk.get('kospi'), kospi)
        all_q = _inv_merge(disk.get('kosdaq'), kosdaq)
        try:
            _safe_write_text(_INV_DATA_CACHE_FILE, json.dumps(
                {'saved': datetime.datetime.now().isoformat(timespec='seconds'),
                 'kospi': all_k, 'kosdaq': all_q}, ensure_ascii=False))
        except Exception as e:
            print(f"  매매동향: 디스크 캐시 저장 실패 ({e})")
        payload = {
            'asOf': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
            'unit': '억원',
            'build': BUILD,
            'kospi': all_k[-20:],
            'kosdaq': all_q[-20:],
        }

        def _fmt(v):
            return '-' if v is None else f'{v:+,.0f}억'
        f_k = all_k[-1] if all_k else None
        if f_k:
            print(f"  매매동향 완료: 최신 {f_k['date']} 코스피 외국인 {_fmt(f_k.get('foreign'))} "
                  f"/ 기관 {_fmt(f_k.get('institution'))} / 개인 {_fmt(f_k.get('individual'))}")
        for nm, ser in (('KOSPI', kospi), ('KOSDAQ', kosdaq)):
            miss = {k: sum(1 for r in ser if r.get(k) is None) for k in _INV_ROLES}
            if any(miss.values()):
                print(f"  [주의] 매매동향 {nm} 결측: " +
                      ', '.join(f'{k} {v}일' for k, v in miss.items() if v))
        _KR_INVESTOR_CACHE['ts'] = now
        _KR_INVESTOR_CACHE['data'] = payload
        return payload


def _inv_stale_payload(disk, reason):
    payload = {
        'asOf': disk.get('saved', ''),
        'unit': '억원',
        'kospi': (disk.get('kospi') or [])[-20:],
        'kosdaq': (disk.get('kosdaq') or [])[-20:],
        'stale': True,
        'error': reason,
    }
    return payload


# ===== 한국 증시 외국인 보유 비율 (KRX 일별, 디스크 누적 캐시) =====
# KRX MDCSTAT03601에서 시장 전체 외국인 보유 시총 비중을 일별로 수집.
# 최초 1회 5Y 백필, 이후 매일 최근 60일 증분 갱신. indexerGo 폴백.

_KR_FOREIGN_CACHE = {'date': None, 'data': None}
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_KR_FOREIGN_CACHE_FILE = os.path.join(_SCRIPT_DIR, '.cache_kr_foreign.json')

# 스크립트 폴더에 못 쓰면(윈도우 Read-only 속성 등) 누적 캐시가 저장되지 않아
# 재시작할 때마다 수집분이 날아간다 → 쓰기 가능한 대체 폴더로 폴백.
_KR_FOREIGN_CACHE_FALLBACK = os.path.join(
    os.environ.get('LOCALAPPDATA') or tempfile.gettempdir(),
    'investment-dashboard', '.cache_kr_foreign.json'
)


def _safe_write_text(path, text, encoding='utf-8'):
    """읽기전용(R) 속성이 걸린 파일에도 쓰기 시도.
       그냥 쓰기 → 실패 시 R 속성 해제 후 재시도.
       (폴더는 쓸 수 있는데 개별 파일에만 R이 걸린 케이스가 흔함)"""
    try:
        with open(path, 'w', encoding=encoding) as f:
            f.write(text)
        return path
    except PermissionError:
        import stat
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        with open(path, 'w', encoding=encoding) as f:
            f.write(text)
        print(f"    (읽기전용 속성 해제 후 저장: {os.path.basename(path)})")
        return path


def _load_foreign_disk_cache():
    """디스크 캐시 로드 (서버 재시작에도 유지)"""
    if _KR_FOREIGN_CACHE.get('data'):
        return _KR_FOREIGN_CACHE['data']
    best, best_path, best_score = None, None, ('', -1)
    for path in (_KR_FOREIGN_CACHE_FILE, _KR_FOREIGN_CACHE_FALLBACK):
        try:
            if not os.path.exists(path):
                continue
            with open(path, 'r', encoding='utf-8') as f:
                cached = json.load(f)
            # 점수 = (가장 최근 비율 날짜, 비율값이 들어 있는 날 수) — 최신·완전한 쪽 우선
            rated = [r for mk in ('kospi', 'kosdaq')
                     for r in (cached.get(mk) or []) if r.get('ratio') is not None]
            score = (max((r['date'] for r in rated), default=''), len(rated))
            if score > best_score:
                best, best_path, best_score = cached, path, score
        except Exception as e:
            print(f"  외국인보유: 캐시 로드 실패 ({os.path.basename(path)}: {e})")
    if best is not None:
        _KR_FOREIGN_CACHE['date'] = best.get('asOf')
        _KR_FOREIGN_CACHE['data'] = best
        where = '' if best_path == _KR_FOREIGN_CACHE_FILE else f' [{best_path}]'
        print(f"  외국인보유: 디스크 캐시 로드 ({best.get('asOf')}, "
              f"KOSPI {len(best.get('kospi', []))}일, 비율 {best_score[1]}건){where}")
        return best
    return None


def _save_foreign_disk_cache(data):
    try:
        # 재발 방지 가드: 기존 디스크 파일이 어떤 시장에서 더 긴 이력을 갖고 있으면 병합.
        # (KRX 일시 실패로 1일치만 계산된 payload가 정상 이력을 덮어쓰는 사고 방지)
        try:
            if os.path.exists(_KR_FOREIGN_CACHE_FILE):
                with open(_KR_FOREIGN_CACHE_FILE, 'r', encoding='utf-8') as f:
                    prev = json.load(f)
                for mk in ('kospi', 'kosdaq'):
                    new_list = data.get(mk) or []
                    old_list = prev.get(mk) or []
                    # 절반 이상 줄었을 때만 사고로 본다 (휴장일 행 정리처럼 몇 줄 줄어든 건 정상)
                    if len(new_list) < len(old_list) * 0.5:
                        merged = {r['date']: r for r in old_list
                                  if _is_krx_trading_day(r.get('date', ''))}
                        for r in new_list:          # 새 데이터로 갱신/추가
                            merged[r['date']] = r
                        data[mk] = [merged[d] for d in sorted(merged)]
                        print(f"  외국인보유: 저장 가드 — {mk} 기존 {len(old_list)}일 "
                              f"+ 신규 {len(new_list)}일 → 병합 {len(data[mk])}일")
        except Exception as e:
            print(f"  외국인보유: 저장 가드 스킵 ({e})")
        try:
            _safe_write_text(_KR_FOREIGN_CACHE_FILE,
                             json.dumps(data, ensure_ascii=False))
            return
        except PermissionError as e:
            print(f"  ⚠ 외국인보유: 캐시 저장 거부됨 ({e})")
        os.makedirs(os.path.dirname(_KR_FOREIGN_CACHE_FALLBACK), exist_ok=True)
        _safe_write_text(_KR_FOREIGN_CACHE_FALLBACK,
                         json.dumps(data, ensure_ascii=False))
        print(f"    → 대신 {_KR_FOREIGN_CACHE_FALLBACK} 에 저장 (누적 이력 유지)")
    except Exception as e:
        print(f"  외국인보유: 디스크 캐시 저장 실패 ({e})")


_YH_HIST_CACHE = {}       # (symbol, years) -> (ts, {date: close}) — 지수(^)만
_YH_HIST_TTL = 1800


def _fetch_yahoo_index_history(symbol, years=5):
    """
    Yahoo Finance 일별 종가 시계열. 반환: {date_iso: close, ...}
    지수(^KS11 등)는 30분 메모리 캐시 — 외국인비율·RS·신용잔고 검증이 같은 데이터를
    여러 번 받던 것을 1회로 줄인다.
    """
    key = (symbol, years)
    hit = _YH_HIST_CACHE.get(key)
    if hit and time.time() - hit[0] < _YH_HIST_TTL:
        return dict(hit[1])
    try:
        period2 = int(time.time())
        period1 = period2 - years * 366 * 86400
        url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}'
               f'?period1={period1}&period2={period2}&interval=1d')
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0',
            'Accept': 'application/json',
        })
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            data = json.loads(r.read().decode())
        result = data['chart']['result'][0]
        timestamps = result.get('timestamp', [])
        closes = result['indicators']['quote'][0].get('close', [])
        out = {}
        for ts, c in zip(timestamps, closes):
            if c is None:
                continue
            d = datetime.datetime.fromtimestamp(
                ts, datetime.timezone.utc).date().isoformat()
            out[d] = float(c)
        if out and symbol.startswith('^'):
            _YH_HIST_CACHE[key] = (time.time(), dict(out))
        return out
    except Exception as e:
        print(f"  Yahoo 지수 {symbol} 실패: {e}")
        return {}


def _closest_date(target_iso, sorted_dates):
    """
    target_iso 이하 가장 가까운 날짜 반환 (sorted_dates는 ISO 문자열 오름차순).
    """
    # 이진 탐색
    import bisect
    idx = bisect.bisect_right(sorted_dates, target_iso) - 1
    if idx < 0:
        return None
    return sorted_dates[idx]


_KRX_OPENER = None
_KRX_OPENER_LOCK = threading.Lock()


_KRX_LOGIN_FILE = os.path.join(_SCRIPT_DIR, 'krx_login.txt')
_KRX_LOGIN_STATE = {'ok': False, 'ts': 0.0, 'msg': ''}


def _krx_credentials():
    """KRX 회원 ID·비밀번호: 환경변수 KRX_ID/KRX_PW → 없으면 krx_login.txt (1줄 ID, 2줄 비밀번호)"""
    kid, kpw = os.environ.get('KRX_ID', '').strip(), os.environ.get('KRX_PW', '')
    if kid and kpw:
        return kid, kpw
    try:
        with open(_KRX_LOGIN_FILE, encoding='utf-8-sig') as f:
            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    except OSError:
        pass
    return None, None


def _krx_login(opener):
    """data.krx.co.kr 회원 로그인 (2025년 말부터 통계 조회에 로그인 필요).
       흐름: 로그인 페이지 → login.jsp → MDCCOMS001D1.cmd POST (CD011 중복 로그인이면 skipDup=Y)
       ID·비밀번호는 화면/로그에 출력하지 않는다."""
    kid, kpw = _krx_credentials()
    if not kid:
        _KRX_LOGIN_STATE.update(ok=False, msg='계정 정보 없음 (krx_login.txt)')
        return False
    page = 'https://data.krx.co.kr/contents/MDC/COMS/client/MDCCOMS001.cmd'
    try:
        with opener.open(page, timeout=15) as r:
            r.read(2048)
        req = urllib.request.Request(
            'https://data.krx.co.kr/contents/MDC/COMS/client/view/login.jsp?site=mdc',
            headers={'Referer': page})
        with opener.open(req, timeout=15) as r:
            r.read(2048)
        form = {'mbrNm': '', 'telNo': '', 'di': '', 'certType': '', 'mbrId': kid, 'pw': kpw}
        code, msg = '', ''
        for attempt in (1, 2):
            req = urllib.request.Request(
                'https://data.krx.co.kr/contents/MDC/COMS/client/MDCCOMS001D1.cmd',
                data=urllib.parse.urlencode(form).encode('utf-8'), method='POST',
                headers={'Referer': page, 'X-Requested-With': 'XMLHttpRequest',
                         'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                         'Accept': 'application/json, text/javascript, */*; q=0.01'})
            with opener.open(req, timeout=15) as r:
                j = json.loads(r.read().decode('utf-8', errors='ignore') or '{}')
            code, msg = j.get('_error_code', ''), j.get('_error_message', '')
            if code == 'CD011' and attempt == 1:      # 다른 곳에 로그인돼 있음 → 끊고 로그인
                form['skipDup'] = 'Y'
                continue
            break
    except Exception as e:
        _KRX_LOGIN_STATE.update(ok=False, ts=time.time(), msg=str(e))
        print(f"  KRX 로그인 요청 실패: {e}")
        return False
    ok = code == 'CD001'
    _KRX_LOGIN_STATE.update(ok=ok, ts=time.time(), msg=msg)
    if ok:
        print("  KRX 로그인 성공")
    elif code == 'CD010':
        print("  KRX 로그인 실패: 비밀번호 변경 필요 (krx.co.kr에서 변경 후 krx_login.txt 수정)")
    else:
        print(f"  KRX 로그인 실패: {code} {msg}")
    return ok


def _get_krx_opener(refresh=False):
    """
    data.krx.co.kr용 쿠키 유지 opener.
    KRX는 통계 메뉴 페이지를 방문해야 JSESSIONID + 세션 검증 통과.
    refresh=True 면 새로 만들기 (세션 만료 회복).
    """
    global _KRX_OPENER
    with _KRX_OPENER_LOCK:
        if _KRX_OPENER is not None and not refresh:
            return _KRX_OPENER
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )
        opener.addheaders = [
            ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) '
                          'Chrome/131.0.0.0 Safari/537.36'),
            ('Accept-Language', 'ko-KR,ko;q=0.9'),
            ('Accept', 'text/html,application/xhtml+xml,application/xml;'
                       'q=0.9,*/*;q=0.8'),
        ]
        # 1) 홈 페이지 (기본 쿠키)
        try:
            with opener.open('https://data.krx.co.kr/contents/MDC/MAIN/main/'
                             'index.cmd', timeout=10) as r:
                r.read(4096)
        except Exception as e:
            print(f"  KRX 홈 방문 실패 (계속): {e}")
        # 2) 통계 메뉴 페이지 (외국인 보유량 추이) → JSESSIONID + 메뉴 세션 활성화
        try:
            with opener.open(
                'https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/'
                'index.cmd?menuId=MDC0201020503', timeout=10
            ) as r:
                r.read(4096)
            print(f"  KRX 세션 확보 (쿠키 {len(jar)}개)")
        except Exception as e:
            print(f"  KRX 메뉴 방문 실패 (계속): {e}")
        if _krx_login(opener):
            try:      # 로그인 뒤 통계 메뉴를 다시 열어 메뉴 세션을 로그인 상태로
                with opener.open('https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/'
                                 'index.cmd?menuId=MDC0201020503', timeout=10) as r:
                    r.read(4096)
            except Exception:
                pass
        _KRX_OPENER = opener
        return opener


def _fetch_krx_foreign_ratio(mkt_id, market_label, start_dd, end_dd):
    """
    KRX MDCSTAT03601: 외국인 보유 시가총액 추이 (시장 단위)
    mkt_id: 'STK' (KOSPI) 또는 'KSQ' (KOSDAQ)
    start_dd / end_dd: 'YYYYMMDD'
    반환: [{'date': 'YYYY-MM-DD', 'ratio': float, 'mktcap_ratio': float}, ...]
      - ratio = MKTCAP_RTO (외국인 보유 시가총액 / 전체 시가총액 × 100)
    """
    url = 'https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd'
    # bld 파라미터의 슬래시는 raw '/' 로 보내야 KRX가 400을 안 냄
    payload = urllib.parse.urlencode({
        'bld': 'dbms/MDC/STAT/standard/MDCSTAT03601',
        'locale': 'ko_KR',
        'mktId': mkt_id,
        'strtDd': start_dd,
        'endDd': end_dd,
        'share': '2',
        'money': '3',
        'csvxls_isNo': 'false',
    }, safe='/', quote_via=urllib.parse.quote).encode('utf-8')

    opener = _get_krx_opener()
    headers = {
        'Accept': 'application/json, text/javascript, */*; q=0.01',
        'Accept-Language': 'ko-KR,ko;q=0.9',
        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'Origin': 'https://data.krx.co.kr',
        'Referer': 'https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?'
                   'menuId=MDC0201020503',
        'X-Requested-With': 'XMLHttpRequest',
    }
    # 사용자 제공 쿠키 파일이 있으면 우선 사용 (KRX 세션 우회용)
    cookie_file = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), '.krx_cookies.txt'
    )
    if os.path.exists(cookie_file) and not _KRX_LOGIN_STATE['ok']:
        try:
            # 오래된 쿠키는 오히려 세션을 깨뜨려 LOGOUT을 유발 → 7일 경과 시 무시
            age_days = (time.time() - os.path.getmtime(cookie_file)) / 86400
            if age_days > 7:
                print(f"  KRX 쿠키 파일이 {age_days:.0f}일 지남 → 무시하고 새 세션 사용 "
                      f"(브라우저 DevTools에서 복사해 .krx_cookies.txt 갱신 권장)")
                raise StopIteration
            with open(cookie_file, 'r', encoding='utf-8') as f:
                raw_cookie = f.read().strip()
            # "Cookie: ..." / "key=val; key2=val2" / 여러 줄 + "User-Agent: ..." 지원
            cookie_parts, ua = [], ''
            for line in raw_cookie.splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.lower().startswith('user-agent:'):
                    ua = line.split(':', 1)[1].strip()
                    continue
                if line.lower().startswith('cookie:'):
                    line = line.split(':', 1)[1].strip()
                cookie_parts.append(line.rstrip(';'))
            joined = '; '.join(x for x in cookie_parts if x)
            if joined:
                headers['Cookie'] = joined
                # 브라우저 세션 쿠키는 발급 당시 UA/클라이언트 힌트와 함께 보내야
                # KRX가 LOGOUT으로 끊지 않는다
                if ua:
                    headers['User-Agent'] = ua
                headers.update({
                    'sec-ch-ua': '"Not=A?Brand";v="99", "Microsoft Edge";v="151", '
                                 '"Chromium";v="151"',
                    'sec-ch-ua-mobile': '?0',
                    'sec-ch-ua-platform': '"Windows"',
                    'Sec-Fetch-Dest': 'empty',
                    'Sec-Fetch-Mode': 'cors',
                    'Sec-Fetch-Site': 'same-origin',
                })
                print(f"  KRX 쿠키 파일 사용 ({len(cookie_parts)}줄"
                      f"{', UA 지정' if ua else ''})")
        except StopIteration:
            pass
        except Exception as e:
            print(f"  KRX 쿠키 파일 읽기 실패: {e}")
    def _do_request(use_opener, to=35):
        req = urllib.request.Request(url, data=payload, headers=headers,
                                     method='POST')
        with use_opener.open(req, timeout=to) as r:
            return r.read()

    raw = None
    try:
        raw = _do_request(opener)
    except urllib.error.HTTPError as e:
        body = ''
        try:
            body = e.read().decode('utf-8', errors='ignore')[:300]
        except Exception:
            pass
        # LOGOUT → 세션 만료, 새로 발급 후 재시도
        if 'LOGOUT' in body.upper():
            # 핵심: .krx_cookies.txt의 스테일 쿠키 헤더가 새 세션을 덮어써 LOGOUT을
            #       유발하는 경우가 있음 → 재시도 때는 파일 쿠키를 떼고 순수 세션으로.
            had_file_cookie = headers.pop('Cookie', None) is not None
            print(f"  KRX {market_label}: LOGOUT 감지 → 세션 재발급"
                  f"{'(+파일쿠키 제거)' if had_file_cookie else ''} 후 재시도")
            opener = _get_krx_opener(refresh=True)
            try:
                raw = _do_request(opener)
            except urllib.error.HTTPError as e2:
                body2 = ''
                try:
                    body2 = e2.read().decode('utf-8', errors='ignore')[:300]
                except Exception:
                    pass
                print(f"  KRX {market_label} 재시도도 HTTP {e2.code}: {body2}")
                return []
            except Exception as e2:
                print(f"  KRX {market_label} 재시도 실패: {e2}")
                return []
        else:
            print(f"  KRX {market_label} HTTP {e.code} ({start_dd}~{end_dd}): {body}")
            return []
    except Exception as e:
        # 타임아웃 등 → 더 긴 타임아웃으로 1회 재시도 (KRX 1년치 응답이 느릴 때 흔함)
        print(f"  KRX {market_label} fetch 실패 ({start_dd}~{end_dd}): {e} → 70s 재시도")
        try:
            raw = _do_request(opener, to=70)
        except Exception as e2:
            print(f"  KRX {market_label} 재시도도 실패 ({start_dd}~{end_dd}): {e2}")
            return []

    try:
        data = json.loads(raw.decode('utf-8', errors='ignore'))
    except Exception as e:
        print(f"  KRX {market_label} JSON 파싱 실패: {e}")
        return []

    rows = data.get('block1') or data.get('output') or []
    if not rows:
        print(f"  KRX {market_label}: 빈 응답 ({start_dd}~{end_dd})")
        return []

    series = []
    for row in rows:
        date_raw = (row.get('TRD_DD') or '').replace('/', '').replace('-', '')
        if len(date_raw) != 8 or not date_raw.isdigit():
            continue
        date_iso = f'{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]}'
        ratio_raw = (row.get('MKTCAP_RTO') or '').replace(',', '').strip()
        if not ratio_raw:
            continue
        try:
            ratio = float(ratio_raw)
        except ValueError:
            continue
        series.append({'date': date_iso, 'ratio': round(ratio, 2)})
    series.sort(key=lambda x: x['date'])
    return series


_INDEXERGO_OPENER = None


def _get_indexergo_opener(refresh=False):
    """indexerGo 전용 쿠키 세션.
       (기존엔 KRX opener를 그대로 써서 KRX LOGOUT 쿠키가 섞였음)"""
    global _INDEXERGO_OPENER
    if _INDEXERGO_OPENER is not None and not refresh:
        return _INDEXERGO_OPENER
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    opener.addheaders = [
        ('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/131.0.0.0 Safari/537.36'),
        ('Accept-Language', 'ko-KR,ko;q=0.9'),
    ]
    try:
        with opener.open('https://www.indexergo.com/', timeout=10) as r:
            r.read(2048)
    except Exception as e:
        print(f"  indexerGo 홈 방문 실패 (계속): {e}")
    _INDEXERGO_OPENER = opener
    return opener


# indexerGo는 스크래핑 방지로 날짜에 제로폭 공백(U+200B)과 유사 마침표(U+2024)를
# 섞고, 차트 옵션을 JSON이 아닌 JS 객체 리터럴(백틱 문자열)로 내보낸다. (2026-08 구조 변경)
_INDEXERGO_ZERO_WIDTH = dict.fromkeys(
    map(ord, '\u200b\u200c\u200d\u2060\ufeff\u00ad'), None)
_INDEXERGO_DOT_ALIASES = {
    '\u2024': '.', '\uff0e': '.', '\u00b7': '.', '\u2027': '.', '\u30fb': '.',
    '\uff0f': '-', '\u2010': '-', '\u2011': '-', '\u2012': '-',
    '\u2013': '-', '\u2014': '-', '\u2212': '-',
}
# 시장별 비율 상식 범위 (엉뚱한 페이지를 받았는지 검증용)
_INDEXERGO_SANITY = {'KOSPI': (25.0, 55.0), 'KOSDAQ': (4.0, 20.0)}


def _indexergo_norm_date(raw):
    """제로폭 공백·유사 마침표를 제거해 'YYYY-MM-DD'로 정규화.
       /chart/ 조각 API는 날짜를 JSON 이스케이프 글자(백슬래시+u+16진수 4자리)로
       내보내므로 먼저 실제 문자로 풀어야 한다 (예전엔 여기서 전부 실패했다)."""
    s = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), str(raw))
    s = s.translate(_INDEXERGO_ZERO_WIDTH)
    s = ''.join(_INDEXERGO_DOT_ALIASES.get(ch, ch) for ch in s)
    s = unicodedata.normalize('NFKC', s).strip()
    m = re.match(r'^(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})$', s)
    if m:
        return '%04d-%02d-%02d' % tuple(int(x) for x in m.groups())
    digits = re.sub(r'\D', '', s)
    if len(digits) == 8:
        return f'{digits[0:4]}-{digits[4:6]}-{digits[6:8]}'
    return None


def _indexergo_iter_data_arrays(html):
    """HTML 안의 모든 `data:[ ... ]` 배열을 (시작위치, 원문) 으로 순회"""
    for m in re.finditer(r'["\']?data["\']?\s*:\s*\[', html):
        bracket_start = m.end() - 1
        depth, bracket_end = 0, -1
        for i in range(bracket_start, min(bracket_start + 800000, len(html))):
            c = html[i]
            if c == '[':
                depth += 1
            elif c == ']':
                depth -= 1
                if depth == 0:
                    bracket_end = i
                    break
        if bracket_end > 0:
            yield m.start(), html[bracket_start:bracket_end + 1]


def _indexergo_pairs_to_series(blob):
    """`[[날짜, 값], ...]` 원문 → [{'date','ratio'}] (날짜/숫자 쌍이 아니면 빈 리스트)"""
    pairs = re.findall(r'\[\s*[`"\']([^`"\']+)[`"\']\s*,\s*(-?[\d.]+)\s*\]', blob)
    if not pairs:
        try:
            arr = json.loads(blob.replace('`', '"'))
            pairs = [(a[0], a[1]) for a in arr
                     if isinstance(a, list) and len(a) >= 2 and a[1] is not None]
        except Exception:
            return []
    out = {}
    for date_raw, val_raw in pairs:
        d = _indexergo_norm_date(date_raw)
        if not d:
            continue
        try:
            out[d] = round(float(val_raw), 2)
        except (TypeError, ValueError):
            continue
    return [{'date': d, 'ratio': out[d]} for d in sorted(out)]


def _parse_indexergo_series(html, market_label='?', sanity=None):
    """indexerGo 페이지 HTML에서 '외국인보유비율' 시리즈 추출.

    1차: `name:'외국인보유비율...'` 뒤의 첫 data 배열
    2차: 페이지 안의 모든 data 배열을 훑어, 주변에 지표명이 있거나
         값 범위가 시장 상식과 맞는 것을 선택
         (ECharts 옵션에서 name 과 data 의 순서가 뒤바뀐 페이지 대응)
    """
    kor = '외국인보유비율'
    tokens = [kor,
              ''.join('\\u%04x' % ord(c) for c in kor),
              ''.join('\\u%04X' % ord(c) for c in kor)]

    def _is_ratio_name(label):
        return not ('전기대비' in label or '증감' in label)

    # --- 1차: 이름 → data ---
    name_idx = -1
    for tok in tokens:
        for m in re.finditer(
                r'["\']?name["\']?\s*:\s*[`"\']([^`"\']*' + re.escape(tok)
                + r'[^`"\']*)[`"\']', html):
            if _is_ratio_name(m.group(1)):
                name_idx = m.start()
                break
        if name_idx >= 0:
            break
    if name_idx >= 0:
        m = re.compile(r'["\']?data["\']?\s*:\s*\[').search(html, name_idx)
        if m and (m.start() - name_idx) < 4000:
            for pos, blob in _indexergo_iter_data_arrays(html[m.start():]):
                series = _indexergo_pairs_to_series(blob)
                if series:
                    return series
                break

    # --- 2차: 전수 스캔 ---
    lo, hi = sanity if sanity else (0.0, 100.0)
    best = []
    for pos, blob in _indexergo_iter_data_arrays(html):
        series = _indexergo_pairs_to_series(blob)
        if len(series) < 5:
            continue
        window = html[max(0, pos - 2000):pos + 200]
        names = re.findall(r'["\']?name["\']?\s*:\s*[`"\']([^`"\']*)[`"\']', window)
        named = any(any(t in n for t in tokens) and _is_ratio_name(n) for n in names)
        vals = sorted(r['ratio'] for r in series)
        med = vals[len(vals) // 2]
        in_range = lo <= med <= hi
        if not (named or (sanity and in_range)):
            continue
        if sanity and not in_range:
            continue
        if len(series) > len(best):
            best = series
    if best:
        print(f"  indexerGo {market_label}: 시리즈 위치 재탐색으로 {len(best)}일 확보")
    return best


# indexerGo 요청 공통 헤더 (브라우저 흉내)
_INDEXERGO_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,'
              'image/avif,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
    'Accept-Encoding': 'identity',
    'Referer': 'https://www.indexergo.com/',
    'Cache-Control': 'no-cache',
    'Pragma': 'no-cache',
    'Upgrade-Insecure-Requests': '1',
    'Connection': 'keep-alive',
}
# 한 번 성공한 URL을 기억해 다음 실행 때 바로 사용 (사이트 id 체계 변경 대응)
_INDEXERGO_URL_CACHE_FILE = os.path.join(
    os.path.dirname(_KR_FOREIGN_CACHE_FALLBACK), '.cache_indexergo_urls.json')
_INDEXERGO_URL_CACHE = None


def _indexergo_url_cache():
    global _INDEXERGO_URL_CACHE
    if _INDEXERGO_URL_CACHE is None:
        _INDEXERGO_URL_CACHE = {}
        for path in (os.path.join(_SCRIPT_DIR, '.cache_indexergo_urls.json'),
                     _INDEXERGO_URL_CACHE_FILE):
            try:
                if os.path.exists(path):
                    with open(path, 'r', encoding='utf-8') as f:
                        _INDEXERGO_URL_CACHE.update(json.load(f))
            except Exception:
                pass
    return _INDEXERGO_URL_CACHE


def _indexergo_remember_url(market_label, url):
    cache = _indexergo_url_cache()
    if cache.get(market_label) == url:
        return
    cache[market_label] = url
    for path in (os.path.join(_SCRIPT_DIR, '.cache_indexergo_urls.json'),
                 _INDEXERGO_URL_CACHE_FILE):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            _safe_write_text(path, json.dumps(cache, ensure_ascii=False))
            print(f"  indexerGo {market_label}: 동작하는 URL 기억 ({url})")
            return
        except Exception:
            continue


def _indexergo_cookie_header():
    """.indexergo_cookies.txt 가 있으면 로그인 세션 쿠키로 사용.
       (indexerGo가 2026-08부터 비로그인 사용자에게 시계열을 막아
        KOSPI는 최신 1포인트만 내려줌 → 로그인 쿠키가 있으면 전체 이력 수집)"""
    for base in (_SCRIPT_DIR, os.path.dirname(_KR_FOREIGN_CACHE_FALLBACK)):
        path = os.path.join(base, '.indexergo_cookies.txt')
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as f:
                raw = f.read().strip()
            # 'User-Agent: ...' 줄이 있으면 UA도 함께 사용.
            # (cf_clearance 같은 Cloudflare 토큰은 발급 당시 UA와 일치해야 유효)
            cookie_parts, ua = [], ''
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.lower().startswith('user-agent:'):
                    ua = line.split(':', 1)[1].strip()
                    continue
                if line.lower().startswith('cookie:'):
                    line = line.split(':', 1)[1].strip()
                cookie_parts.append(line)
            if ua:
                _INDEXERGO_HEADERS['User-Agent'] = ua
            joined = '; '.join(x.rstrip(';') for x in cookie_parts if x)
            if joined:
                return joined
        except Exception as e:
            print(f"  indexerGo 쿠키 파일 읽기 실패: {e}")
    return ''


def _indexergo_latest_point(html):
    """비로그인 페이지에서도 노출되는 '최신 1건'을 뽑아낸다.
       반환: {'date': 'YYYY-MM-DD', 'ratio': float} 또는 None"""
    txt = html.translate(_INDEXERGO_ZERO_WIDTH)
    txt = ''.join(_INDEXERGO_DOT_ALIASES.get(ch, ch) for ch in txt)
    pats = [
        # <h1>2026.08.13 마감 기준 외국인보유비율: 39.48%</h1>
        (r'(\d{4})[.\-](\d{1,2})[.\-](\d{1,2})\s*마감\s*기준\s*외국인보유비율\s*[:：]\s*'
         r'([\d]+\.?[\d]*)\s*%', 'dmy_v'),
        # meta description: 외국인보유비율은(는) 39.48%(2026.08.13 기준)
        (r'외국인보유비율[^%<]{0,20}?([\d]+\.?[\d]*)%\s*\(\s*(\d{4})[.\-](\d{1,2})'
         r'[.\-](\d{1,2})\s*기준', 'v_dmy'),
        # <title>외국인보유비율 (39.48%) | [2026-08-13 확인]
        (r'외국인보유비율\s*\(([\d]+\.?[\d]*)%\)[^<]*?\[(\d{4})-(\d{2})-(\d{2})', 'v_dmy'),
    ]
    for pat, order in pats:
        m = re.search(pat, txt)
        if not m:
            continue
        try:
            if order == 'dmy_v':
                y, mo, d, v = m.group(1), m.group(2), m.group(3), m.group(4)
            else:
                v, y, mo, d = m.group(1), m.group(2), m.group(3), m.group(4)
            return {'date': '%04d-%02d-%02d' % (int(y), int(mo), int(d)),
                    'ratio': round(float(v), 2)}
        except (TypeError, ValueError):
            continue
    return None


_INDEXERGO_BLOCK = {'ts': 0.0}
_INDEXERGO_BLOCK_TTL = 24 * 3600


def _indexergo_get(url, refresh=False):
    """indexerGo 페이지 GET (실패 시 빈 문자열). 403(Cloudflare 차단)을 받으면 24시간 쉰다."""
    if time.time() - _INDEXERGO_BLOCK['ts'] < _INDEXERGO_BLOCK_TTL:
        return ''
    try:
        op = _get_indexergo_opener(refresh=refresh)
        headers = dict(_INDEXERGO_HEADERS)
        ck = _indexergo_cookie_header()
        if ck:
            headers['Cookie'] = ck
        if '/chart' in url:
            # 사이트 내부에서 AJAX로 부르는 조각 API → 그에 맞는 헤더가 없으면 403
            headers.update({
                'X-Requested-With': 'XMLHttpRequest',
                'Accept': 'text/html, */*; q=0.01',
                'Referer': 'https://www.indexergo.com/insight?ctg=insight',
                'Sec-Fetch-Dest': 'empty',
                'Sec-Fetch-Mode': 'cors',
                'Sec-Fetch-Site': 'same-origin',
            })
        req = urllib.request.Request(url, headers=headers)
        with op.open(req, timeout=20) as r:
            raw = r.read()
        if raw[:2] == b'\x1f\x8b':
            import gzip
            raw = gzip.decompress(raw)
        return raw.decode('utf-8', errors='ignore')
    except urllib.error.HTTPError as e:
        if e.code == 403:
            _INDEXERGO_BLOCK['ts'] = time.time()
            print("  indexerGo: 403 차단 → 24시간 동안 indexerGo 요청 중지")
        else:
            print(f"  indexerGo fetch 실패 ({url.split('?')[-1][:60]}): {e}")
        return ''
    except Exception as e:
        print(f"  indexerGo fetch 실패 ({url.split('?')[-1][:60]}): {e}")
        return ''


def _indexergo_discover_urls(market_label):
    """사이트 검색 페이지에서 해당 시장의 '외국인보유비율' 지표 id를 찾아 URL 후보 생성.
       (indexerGo가 id 체계를 바꿔도 스스로 찾아내도록)"""
    kw = urllib.parse.quote('외국인보유비율')
    market_words = (['코스피', 'KOSPI', '유가증권'] if market_label == 'KOSPI'
                    else ['코스닥', 'KOSDAQ'])
    other_words = (['코스닥', 'KOSDAQ'] if market_label == 'KOSPI'
                   else ['코스피', 'KOSPI', '유가증권'])
    found = []
    group = 'realstock' if market_label == 'KOSPI' else 'kosdaq'
    for page_url in (f'https://www.indexergo.com/search/?kw={kw}',
                     f'https://www.indexergo.com/index?group={group}'
                     '&frq=D&select=simpleView',
                     f'https://www.indexergo.com/index?group={group}&frq=D',
                     f'https://www.indexergo.com/search/?kw={kw}&group={group}'):
        html = _indexergo_get(page_url)
        if not html:
            continue
        for m in re.finditer(r'(?:idxDetail|detailId|codeId)=(\d+)', html):
            idv = m.group(1)
            ctx = html[max(0, m.start() - 400):m.start() + 400]
            if '외국인보유비율' not in ctx:
                continue
            if any(w in ctx for w in other_words) and not any(w in ctx for w in market_words):
                continue
            if idv not in found:
                found.append(idv)
        if found:
            print(f"  indexerGo {market_label}: 검색에서 지표 id 후보 {found[:5]} 발견")
            break
    urls = []
    for idv in found[:5]:
        urls += [
            f'https://www.indexergo.com/chart/?frq=D&detailId={idv}&ranges=MAX&mobile=1',
            f'https://www.indexergo.com/series/?frq=D&idxDetail={idv}',
        ]
    return urls


_INDEXERGO_MODE = {}         # market_label -> 'full' | 'latest' | 'fail' (마지막 결과)
_INDEXERGO_GATED_TS = {}     # market_label -> 시계열 비공개(최신 1건만)를 확인한 시각
_INDEXERGO_GATED_TTL = 12 * 3600


def _fetch_indexergo_foreign_ratio(idx_detail, market_label, force=False, chart_range='1Y'):
    """
    indexerGo에서 시장별 외국인보유비율 일별 시계열을 수집.

    URL 후보 순서:
      1) /chart/?frq=D&detailId=XXXXX&ranges=1Y|10Y  (사이트 내부 차트 조각 API)
         → 비로그인으로도 1Y·5Y·10Y 일별 전체를 준다 (2026-10 확인, MAX만 유료)
      2) 지난 실행에서 성공한 /chart/ URL
      3) /series/?frq=D&idxDetail=XXXXX  (비로그인: 3개월 또는 '최신 1건'만)
      4) 검색 페이지에서 자동 탐색한 id 기반 URL
    받은 값의 중간값이 시장별 상식 범위를 벗어나면 다른 시장 페이지로 보고 폐기.

    시계열을 하나도 못 받으면 페이지에 노출된 '최신 1건'만 회수하고,
    그 상태가 확인되면 12시간 동안 자동 탐색(4)을 생략한다.

    반환: [{'date': 'YYYY-MM-DD', 'ratio': float}, ...]
    """
    lo, hi = _INDEXERGO_SANITY.get(market_label, (0.0, 100.0))
    pages = {'n': 0, 'last_len': 0}
    point = [None]          # 처음 발견한 유효 '최신 1건'

    def _try(u, refresh=False):
        page = _indexergo_get(u, refresh=refresh)
        if not page:
            return None
        pages['n'] += 1
        pages['last_len'] = len(page)
        if point[0] is None:
            p = _indexergo_latest_point(page)
            if p and lo <= p['ratio'] <= hi:
                point[0] = p
        cand = _parse_indexergo_series(page, market_label, sanity=(lo, hi))
        if not cand:
            return None
        vals = sorted(r['ratio'] for r in cand)
        med = vals[len(vals) // 2]
        if not (lo <= med <= hi):
            print(f"  indexerGo {market_label}: 값 범위 불일치 "
                  f"(중간값 {med}%, 기대 {lo}~{hi}%) → 다른 시장 페이지로 판단")
            return None
        if len(cand) < 5:
            # 1~4건짜리는 시계열이 아니라 최신값 노출 → '최신 1건' 경로로
            if point[0] is None:
                point[0] = cand[-1]
            return None
        return cand

    def _ok(u, series):
        _INDEXERGO_MODE[market_label] = 'full'
        _INDEXERGO_GATED_TS.pop(market_label, None)
        _indexergo_remember_url(market_label, u)
        print(f"  indexerGo {market_label}: {len(series)}일 파싱 "
              f"({series[0]['date']} ~ {series[-1]['date']})")
        return series

    has_cookie = bool(_indexergo_cookie_header())
    gated_recent = (not force and not has_cookie and
                    time.time() - _INDEXERGO_GATED_TS.get(market_label, 0)
                    < _INDEXERGO_GATED_TTL)

    # 평소엔 1Y(약 130KB)면 충분하고, 이력을 새로 쌓을 때만 10Y(약 1.2MB)
    candidates = [f'https://www.indexergo.com/chart/?frq=D&detailId={idx_detail}'
                  f'&ranges={chart_range}&mobile=1']
    cached_url = _indexergo_url_cache().get(market_label)
    if cached_url and '/chart/' in cached_url and cached_url not in candidates:
        candidates.append(cached_url)
    candidates.append(f'https://www.indexergo.com/series/?frq=D&idxDetail={idx_detail}')

    tried = set()
    for i, u in enumerate(candidates):
        if u in tried:
            continue
        tried.add(u)
        series = _try(u, refresh=(i > 0))
        if series:
            return _ok(u, series)
        if gated_recent and point[0]:
            break
        time.sleep(1.0)

    # 고정 URL이 모두 실패 → 사이트에서 직접 탐색 (최신 1건 모드가 확인된 동안은 생략)
    if not gated_recent:
        print(f"  indexerGo {market_label}: 고정 URL에서 시계열 없음 → 지표 id 자동 탐색")
        for u in _indexergo_discover_urls(market_label):
            if u in tried:
                continue
            tried.add(u)
            series = _try(u)
            if series:
                return _ok(u, series)
            time.sleep(1.0)

    # 전체 시계열이 막혀도 페이지에 노출된 '최신 1건'은 회수 (매일 1포인트씩 누적)
    if point[0]:
        _INDEXERGO_MODE[market_label] = 'latest'
        _INDEXERGO_GATED_TS[market_label] = time.time()
        print(f"  indexerGo {market_label}: 차트 API 실패 → 최신 1건만 "
              f"{point[0]['date']} {point[0]['ratio']}% (안 받은 날은 결측으로 남음)")
        return [point[0]]

    _INDEXERGO_MODE[market_label] = 'fail'
    _INDEXERGO_GATED_TS.pop(market_label, None)
    print(f"  ✗ indexerGo {market_label}: 모든 후보 실패 "
          f"(받은 페이지 {pages['n']}개, 마지막 {pages['last_len']}자)")
    return []


# ----- 거래일 캘린더 -----
# KRX 휴장일(주말 제외). 매년 12월 KRX가 다음 해 휴장일을 공지하면 여기에 한 줄 추가.
# 2025·2026은 실제 지수 데이터의 결측일과 대조해 확인, 2027은 공휴일 기준 예정치(공지 후 확인).
# 휴장일을 모르면 '어제 데이터가 아직 없다'고 오판해 하루 종일 재조회하거나,
# 야후가 휴장일에 찍어 두는 가짜 봉(예: 2026-07-17 제헌절)에 엉뚱한 값이 붙는다.
_KRX_HOLIDAYS = frozenset("""
2025-01-01 2025-01-27 2025-01-28 2025-01-29 2025-01-30 2025-03-03 2025-05-01
2025-05-05 2025-05-06 2025-06-03 2025-06-06 2025-08-15 2025-10-03 2025-10-06
2025-10-07 2025-10-08 2025-10-09 2025-12-25 2025-12-31
2026-01-01 2026-02-16 2026-02-17 2026-02-18 2026-03-02 2026-05-01 2026-05-05
2026-05-25 2026-06-03 2026-07-17 2026-08-17 2026-09-24 2026-09-25 2026-10-05
2026-10-09 2026-12-25 2026-12-31
2027-01-01 2027-02-08 2027-02-09 2027-03-01 2027-05-03 2027-05-05 2027-05-13
2027-07-19 2027-08-16 2027-09-14 2027-09-15 2027-09-16 2027-10-04 2027-10-11
2027-12-27 2027-12-31
""".split())
_KST = datetime.timezone(datetime.timedelta(hours=9))
# 당일 외국인 보유비율이 소스(indexerGo/KRX)에 올라오는 대략적 시각(KST).
# 이 시각 이후엔 '오늘 값'까지 있어야 최신으로 본다 → 저녁에만 여는 날도 그날 값을 잡는다.
_FOREIGN_POST_HOUR = 19


def _is_krx_trading_day(d):
    """d: date 또는 'YYYY-MM-DD'"""
    if isinstance(d, str):
        try:
            d = datetime.date.fromisoformat(d[:10])
        except ValueError:
            return False
    return d.weekday() < 5 and d.isoformat() not in _KRX_HOLIDAYS


def _last_expected_krx_date(now=None, post_hour=_FOREIGN_POST_HOUR):
    """데이터가 '있어야 하는' 가장 최근 거래일 (주말·휴장일 제외).
       post_hour(KST) 이후의 거래일이면 오늘, 아니면 직전 거래일.
       post_hour=24 → 항상 직전 거래일 (RS 캐시 판정용)."""
    now = now or datetime.datetime.now(_KST)
    d = now.date()
    if not (now.hour >= post_hour and _is_krx_trading_day(d)):
        d -= datetime.timedelta(days=1)
        while not _is_krx_trading_day(d):
            d -= datetime.timedelta(days=1)
    return d.isoformat()


# ----- 갱신 정책 -----
_KR_FOREIGN_LAST_TRY = {'ts': 0}   # 마지막 수집 시도 시각 (stale 재시도 간격 제한용)
_KR_FOREIGN_RETRY_SEC = 1800
_KR_FOREIGN_GAP_WINDOW = 120       # 자동 보정 대상 기간(일)
# (시장, 날짜) — 소스가 이미 더 최신 값으로 넘어가 다시는 받을 수 없는 결측일.
# 디스크 캐시에 함께 저장 → 재시작할 때마다 같은 날을 헛조회하지 않는다.
_KR_FOREIGN_UNFILLABLE = set()
# KRX는 비로그인 요청에 400/LOGOUT을 돌려준다 → 한 번 실패하면 6시간 동안 건너뜀
_KRX_FOREIGN_STATE = {'fail_ts': 0}
_KRX_FOREIGN_BACKOFF = 6 * 3600
# 시장 전체 비율이 하루만 1%p 넘게 튀었다가 바로 돌아오는 값은 원천 오류로 보고 버린다
# (예: 2024-01-12 KOSPI 34.23% — 앞뒤 32.5%대)
_FOREIGN_SPIKE_PP = 1.0


def _foreign_drop_spikes(ratio_map, label):
    """하루만 튀었다 복귀한 값을 ratio_map에서 제거하고 날짜 목록을 반환"""
    dates = sorted(ratio_map)
    bad = []
    for i in range(1, len(dates) - 1):
        span = (datetime.date.fromisoformat(dates[i + 1])
                - datetime.date.fromisoformat(dates[i - 1])).days
        if span > 10:          # 앞뒤가 긴 결측 구간이면 비교하지 않음
            continue
        p, c, n = (ratio_map[dates[i - 1]], ratio_map[dates[i]],
                   ratio_map[dates[i + 1]])
        if (abs(c - p) >= _FOREIGN_SPIKE_PP and abs(c - n) >= _FOREIGN_SPIKE_PP
                and (c - p) * (c - n) > 0 and abs(n - p) < _FOREIGN_SPIKE_PP / 2):
            bad.append(dates[i])
    for d in bad:
        print(f"  외국인보유: {label} {d} {ratio_map[d]}% 제거 (앞뒤 대비 하루만 튄 값)")
        del ratio_map[d]
    return bad


def _krx_foreign_fetch(start_dd, end_dd, force=False):
    """KRX 두 시장 조회 + 실패 백오프. 반환: ({date: ratio}, {date: ratio})"""
    if not force and time.time() - _KRX_FOREIGN_STATE['fail_ts'] < _KRX_FOREIGN_BACKOFF:
        return {}, {}
    kospi = {r['date']: r['ratio']
             for r in _fetch_krx_foreign_ratio('STK', 'KOSPI', start_dd, end_dd)}
    kosdaq = {r['date']: r['ratio']
              for r in _fetch_krx_foreign_ratio('KSQ', 'KOSDAQ', start_dd, end_dd)}
    if kospi or kosdaq:
        _KRX_FOREIGN_STATE['fail_ts'] = 0
    else:
        _KRX_FOREIGN_STATE['fail_ts'] = time.time()
        why = ('로그인 실패: ' + _KRX_LOGIN_STATE['msg']) if _krx_credentials()[0] and not _KRX_LOGIN_STATE['ok'] \
            else ('로그인 계정 없음 → krx_login.txt 필요' if not _krx_credentials()[0] else '로그인 상태에서도 응답 없음')
        print(f"  KRX: 응답 없음 ({why}) → 6시간 동안 KRX 생략")
    return kospi, kosdaq


_KR_FOREIGN_FETCH_LOCK = threading.Lock()


def fetch_kr_foreign_ownership(force=False):
    """동시 요청 직렬화 래퍼 — 같은 데이터를 병렬 중복 조회하지 않도록 락.
       (두 번째 요청은 첫 요청이 끝난 뒤 캐시를 바로 사용)"""
    with _KR_FOREIGN_FETCH_LOCK:
        return _fetch_kr_foreign_ownership_impl(force)


def _fetch_kr_foreign_ownership_impl(force=False):
    """
    KOSPI/KOSDAQ 외국인 보유 비중 일별 시계열 (디스크 누적).

    소스 우선순위
      1) KRX MDCSTAT03601 — 로그인 쿠키(.krx_cookies.txt)가 있을 때만 사실상 동작
      2) indexerGo /chart/ API — 비로그인으로 두 시장 1Y 일별 (백필 시 10Y).
         막히면 /series/ 페이지의 3개월치 또는 '최신 1건'으로 버틴다.
      지수 가격은 Yahoo(실패 시 디스크 캐시).
      ※ 예전의 '네이버 시총가중 추정' 폴백은 제거: 2026-09 네이버 개편 후 종목별
        외국인비율을 주지 않아 항상 실패했고, 동작하던 때도 공식값보다 2%p 이상 낮게
        나와(2026-07-17 37.97% vs 앞뒤 40.4%) 이력을 오염시켰다.

    갱신 정책
      - 기대 거래일(_last_expected_krx_date) 값이 두 시장 모두 있으면 fresh.
      - 최근 120일 안에 빠진 거래일이 있으면 보정 조회. 소스가 이미 더 최신 값으로
        넘어가 받을 수 없는 날은 unfillable로 기록(디스크 저장)하고 재시도하지 않는다.
      - stale 재시도는 30분 간격.
    """
    now_kst = datetime.datetime.now(_KST)
    today = now_kst.date()
    today_iso = today.isoformat()
    expected_date = _last_expected_krx_date(now_kst)

    # 1) 디스크 누적분 로드 (휴장일 행은 버림 — 야후 가짜 봉에 붙은 값 정리)
    accumulated = {'kospi': {}, 'kosdaq': {}}   # date → ratio
    disk_index = {'kospi': {}, 'kosdaq': {}}    # date → 지수 종가 (Yahoo 실패 시 폴백)
    src_info = {}
    disk = _load_foreign_disk_cache()
    if disk and isinstance(disk.get('kospi'), list):
        dropped = 0
        for mk in ('kospi', 'kosdaq'):
            for r in disk.get(mk) or []:
                d = r.get('date')
                if not d:
                    continue
                if not _is_krx_trading_day(d):
                    dropped += 1
                    continue
                if r.get('ratio') is not None:
                    accumulated[mk][d] = r['ratio']
                if r.get('index'):
                    disk_index[mk][d] = r['index']
        for mk, dates in (disk.get('unfillable') or {}).items():
            for d in dates or []:
                _KR_FOREIGN_UNFILLABLE.add((mk, d))
        src_info = dict(disk.get('sourceInfo') or {})
        print(f"  외국인보유: 누적 캐시 KOSPI {len(accumulated['kospi'])}일 / "
              f"KOSDAQ {len(accumulated['kosdaq'])}일 로드"
              + (f" (휴장일 행 {dropped}개 제외)" if dropped else ""))

    def _latest(m):
        return max(m) if m else ''

    # 2) 신선도 판정
    latest_cached = min(_latest(accumulated['kospi']), _latest(accumulated['kosdaq']))
    min_count = min(len(accumulated['kospi']), len(accumulated['kosdaq']))
    fresh = bool(latest_cached) and latest_cached >= expected_date and min_count >= 800
    if latest_cached >= expected_date and min_count < 800:
        print(f"  외국인보유: 한쪽 시장 누적량 부족(KOSPI {len(accumulated['kospi'])}일 / "
              f"KOSDAQ {len(accumulated['kosdaq'])}일) → 재백필 유도")

    gap_since = (today - datetime.timedelta(days=_KR_FOREIGN_GAP_WINDOW)).isoformat()

    def _missing_dates(mk, have, since_iso=None, before_iso=None):
        """지수(거래일)는 있는데 비율이 없는 날 — 기대 거래일까지만, 포기한 날 제외"""
        return sorted(
            d for d in disk_index[mk]
            if d not in have and d <= expected_date
            and (mk, d) not in _KR_FOREIGN_UNFILLABLE
            and (since_iso is None or d >= since_iso)
            and (before_iso is None or d < before_iso)
        )

    recent_holes = {(mk, d) for mk in ('kospi', 'kosdaq')
                    for d in _missing_dates(mk, accumulated[mk], since_iso=gap_since)}
    if recent_holes:
        fresh = False
        _h = sorted(d for _m, d in recent_holes)
        print(f"  외국인보유: 최근 {_KR_FOREIGN_GAP_WINDOW}일 결측 {len(recent_holes)}건 "
              f"({_h[0]} ~ {_h[-1]}) → 보정 조회")

    if not force and fresh:
        if _KR_FOREIGN_CACHE.get('date') == today_iso and _KR_FOREIGN_CACHE.get('data'):
            print("  외국인보유: 메모리 캐시 사용 (최신)")
            return _KR_FOREIGN_CACHE['data']

    # 3) 수집 여부 결정
    now_ts = time.time()
    recently_tried = (now_ts - _KR_FOREIGN_LAST_TRY['ts']) < _KR_FOREIGN_RETRY_SEC
    need_fetch = force or (not fresh and not recently_tried)
    if not fresh and recently_tried and not force:
        print(f"  외국인보유: stale (최신 {latest_cached or '없음'} < 기대 {expected_date}) "
              f"이나 최근 시도 후 30분 미경과 → 캐시 사용, 이후 자동 재시도")

    if need_fetch:
        _KR_FOREIGN_LAST_TRY['ts'] = now_ts
        dedup = {'kospi': {}, 'kosdaq': {}}
        responded = {'kospi': False, 'kosdaq': False}

        # 3-a) KRX
        if min_count < 800:
            print("  외국인보유: KRX 5Y 백필 시도...")
            for years_back in range(5, -1, -1):
                chunk_end = today - datetime.timedelta(days=years_back * 365)
                chunk_start = chunk_end - datetime.timedelta(days=400)
                if chunk_start.year < today.year - 5:
                    chunk_start = today - datetime.timedelta(days=5 * 365 + 30)
                kq, kd = _krx_foreign_fetch(chunk_start.strftime('%Y%m%d'),
                                            chunk_end.strftime('%Y%m%d'), force)
                dedup['kospi'].update(kq)
                dedup['kosdaq'].update(kd)
        else:
            kq, kd = _krx_foreign_fetch(
                (today - datetime.timedelta(days=60)).strftime('%Y%m%d'),
                today.strftime('%Y%m%d'), force)
            dedup['kospi'].update(kq)
            dedup['kosdaq'].update(kd)
        krx_got = {mk: bool(dedup[mk]) for mk in ('kospi', 'kosdaq')}
        krx_alive = krx_got['kospi'] or krx_got['kosdaq']
        for mk in ('kospi', 'kosdaq'):
            if krx_got[mk]:
                responded[mk] = True
                src_info[mk] = 'KRX'
        if krx_alive:
            print(f"    KRX 수신: KOSPI {len(dedup['kospi'])}일, KOSDAQ {len(dedup['kosdaq'])}일")

            # 오래된 구조적 결손 구간은 KRX가 살아 있을 때만 범위 지정 재백필
            for mk, mkt_id, label in (('kospi', 'STK', 'KOSPI'),
                                      ('kosdaq', 'KSQ', 'KOSDAQ')):
                have = set(accumulated[mk]) | set(dedup[mk])
                holes = _missing_dates(mk, have, before_iso=gap_since)
                if len(holes) < 5:
                    continue
                runs = []
                for d in holes:
                    cur = datetime.date.fromisoformat(d)
                    if runs and (cur - datetime.date.fromisoformat(runs[-1][1])).days <= 10:
                        runs[-1][1] = d
                        runs[-1][2] += 1
                    else:
                        runs.append([d, d, 1])
                for s_iso, e_iso, cnt in [r for r in runs if r[2] >= 5][:2]:  # 실행당 최대 2구간
                    s_dd = (datetime.date.fromisoformat(s_iso)
                            - datetime.timedelta(days=7)).strftime('%Y%m%d')
                    e_dd = (datetime.date.fromisoformat(e_iso)
                            + datetime.timedelta(days=7)).strftime('%Y%m%d')
                    print(f"  외국인보유: {label} 과거 결손 {cnt}일 ({s_iso}~{e_iso}) 재백필...")
                    got = _fetch_krx_foreign_ratio(mkt_id, label, s_dd, e_dd)
                    for r in got:
                        dedup[mk][r['date']] = r['ratio']
                    print(f"    → {len(got)}일 수신")

        # 3-b) indexerGo: KRX가 없거나, 최근 결측/기대일 값이 비어 있는 시장만
        for idx_detail, label, mk in ((20210, 'KOSPI', 'kospi'),
                                      (20310, 'KOSDAQ', 'kosdaq')):
            have = set(accumulated[mk]) | set(dedup[mk])
            gaps = _missing_dates(mk, have, since_iso=gap_since)
            behind = (max(have) if have else '') < expected_date
            if krx_alive and not gaps and not behind:
                continue
            got = _fetch_indexergo_foreign_ratio(
                idx_detail, label, force=force,
                chart_range='10Y' if len(accumulated[mk]) < 800 else '1Y')
            filled = 0
            for r in got:
                # KRX 값 우선(이번 수집분 유지), 누적 캐시 값은 갱신
                if r['date'] not in dedup[mk] and _is_krx_trading_day(r['date']):
                    dedup[mk][r['date']] = r['ratio']
                    filled += 1
            if got:
                responded[mk] = True
                if not krx_got[mk]:
                    src_info[mk] = ('indexerGo' if _INDEXERGO_MODE.get(label) == 'full'
                                    else 'indexerGo(최신 1건)')
            print(f"    {label}: indexerGo에서 {filled}일 반영")

        # 누적 캐시에 머지
        for mk in ('kospi', 'kosdaq'):
            accumulated[mk].update(dedup[mk])

        if recent_holes:
            still = sum(1 for mk, d in recent_holes if d not in accumulated[mk])
            print(f"  외국인보유: 결측 보정 {len(recent_holes) - still}/{len(recent_holes)}건")

        new_latest = min(_latest(accumulated['kospi']), _latest(accumulated['kosdaq']))
        if new_latest > (latest_cached or ''):
            print(f"  외국인보유: 최신 데이터 {latest_cached or '없음'} → {new_latest}")
        elif not fresh:
            print("  외국인보유: 아직 신규 데이터 없음 (게시 전일 수 있음 — 30분 후 자동 재시도)")

    # 4) 원천 오류(하루만 튄 값) 제거
    for mk, label in (('kospi', 'KOSPI'), ('kosdaq', 'KOSDAQ')):
        _foreign_drop_spikes(accumulated[mk], label)

    # 5) 지수 가격: Yahoo 5Y (30분 메모리 캐시, 실패 시 디스크 캐시 지수)
    def _index_with_fallback(symbol, label, cached):
        merged = dict(cached)
        got = _fetch_yahoo_index_history(symbol, years=5)
        if got:
            merged.update(got)
        elif cached:
            print(f"    ⚠ {label}({symbol}): Yahoo 실패 → 디스크 캐시 지수 {len(cached)}일 사용")
        else:
            print(f"    ✗ {label}({symbol}): Yahoo 실패 + 캐시 없음 → 지수 없음")
        return {d: v for d, v in merged.items() if _is_krx_trading_day(d)}

    kospi_index = _index_with_fallback('^KS11', 'KOSPI', disk_index['kospi'])
    kosdaq_index = _index_with_fallback('^KQ11', 'KOSDAQ', disk_index['kosdaq'])

    # 이번에 소스가 응답했는데도 비어 있고 그보다 최신 값이 이미 들어온 거래일
    # → 소스가 지나가 버려 다시는 못 받는 날. 기록해 두고 재조회하지 않는다.
    if need_fetch:
        given_up = []
        for mk, idx in (('kospi', kospi_index), ('kosdaq', kosdaq_index)):
            if not responded[mk]:
                continue
            newest = _latest(accumulated[mk])
            for d in idx:
                if (gap_since <= d < newest and d not in accumulated[mk]
                        and (mk, d) not in _KR_FOREIGN_UNFILLABLE):
                    _KR_FOREIGN_UNFILLABLE.add((mk, d))
                    given_up.append(f'{mk.upper()} {d}')
        if given_up:
            print(f"  외국인보유: 복구 불가 결측 기록 {len(given_up)}건 "
                  f"({', '.join(sorted(given_up)[:6])}{' …' if len(given_up) > 6 else ''})")

    # 6) 비율 + 지수 결합 — 축 = 지수 거래일 ∪ 비율 날짜. 비율이 없는 날은 null(선 끊김)
    def _combine(ratio_map, idx_dict):
        if not idx_dict:
            return [{'date': d, 'index': None, 'ratio': round(ratio_map[d], 2)}
                    for d in sorted(ratio_map)]
        idx_sorted = sorted(idx_dict)
        out = []
        for d in sorted(set(idx_dict) | set(ratio_map)):
            idxv = idx_dict.get(d)
            if idxv is None:
                cd = _closest_date(d, idx_sorted)
                idxv = idx_dict.get(cd) if cd else None
            if idxv is None:
                continue
            r = ratio_map.get(d)
            out.append({'date': d, 'index': round(idxv, 2),
                        'ratio': round(r, 2) if r is not None else None})
        return out

    def _gap_runs(series):
        """비율이 빈 거래일 구간 [[시작, 끝, 일수], ...] (기대 거래일까지)"""
        runs, cur = [], None
        for r in series:
            if r['date'] > expected_date:
                break
            if r['ratio'] is None:
                if cur:
                    cur[1] = r['date']
                    cur[2] += 1
                else:
                    cur = [r['date'], r['date'], 1]
            elif cur:
                runs.append(cur)
                cur = None
        if cur:
            runs.append(cur)
        return runs

    kospi_series = _combine(accumulated['kospi'], kospi_index)
    kosdaq_series = _combine(accumulated['kosdaq'], kosdaq_index)

    keep_since = (today - datetime.timedelta(days=200)).isoformat()
    payload = {
        'asOf': today_iso,
        'latestDate': min(_latest(accumulated['kospi']), _latest(accumulated['kosdaq'])),
        'latest': {mk: _latest(accumulated[mk]) for mk in ('kospi', 'kosdaq')},
        'expectedDate': expected_date,
        'kospi': kospi_series,
        'kosdaq': kosdaq_series,
        'source': ' / '.join(sorted(set(src_info.values()))) or 'cache',
        'sourceInfo': src_info,
        'gaps': {'kospi': _gap_runs(kospi_series), 'kosdaq': _gap_runs(kosdaq_series)},
        # KOSPI가 '최신 1건' 모드면 대시보드를 안 연 날의 값은 영구 결측 → 화면에 안내
        'kospiLatestOnly': src_info.get('kospi') == 'indexerGo(최신 1건)',
        'unfillable': {mk: sorted(d for m, d in _KR_FOREIGN_UNFILLABLE
                                  if m == mk and d >= keep_since)
                       for mk in ('kospi', 'kosdaq')},
    }

    _KR_FOREIGN_CACHE['date'] = today_iso
    _KR_FOREIGN_CACHE['data'] = payload
    _save_foreign_disk_cache(payload)
    miss_k = sum(g[2] for g in payload['gaps']['kospi'])
    miss_q = sum(g[2] for g in payload['gaps']['kosdaq'])
    print(f"  외국인보유 완료: 최신 KOSPI {payload['latest']['kospi']} / "
          f"KOSDAQ {payload['latest']['kosdaq']} (기대 {expected_date}) · "
          f"결측 KOSPI {miss_k}일 / KOSDAQ {miss_q}일 · 소스 {payload['source']}")
    return payload


# ===== 한국 증시 히트맵 (전종목 · 섹터별) =====

_KR_HEATMAP_CACHE = {'ts': 0, 'data': None}
_KR_HEATMAP_TTL = 300  # 5분 캐시


# ===== 네이버 신규 API (Npay 증권) =====
# 2026-09 네이버 금융이 Next.js SPA(stock.naver.com)로 리뉴얼되면서 HTML에서 <table>이
# 통째로 사라졌다. 화면이 실제로 쓰는 JSON API를 직접 호출한다.
#   전종목  : /api/stocks/marketValue/{KOSPI|KOSDAQ}?page=N&pageSize=100  (pageSize 최대 100)
#   업종목록: /api/stocks/industry
#   업종상세: /api/stocks/industry/{no}
_NAVER_API = 'https://m.stock.naver.com/api'
_NAVER_API_HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'),
    'Referer': 'https://stock.naver.com/',
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'ko-KR,ko;q=0.9',
    'Origin': 'https://stock.naver.com',
}
_UPJONG_COUNT = {}          # no -> totalCount (업종 상세 페이지 수 판단용)


def _naver_api_json(url, timeout=12, retries=2):
    """네이버 JSON API 호출. 실패하면 None."""
    ctx = ssl.create_default_context()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=_NAVER_API_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return json.loads(r.read().decode('utf-8', errors='ignore'))
        except Exception:
            if attempt >= retries:
                return None
            time.sleep(0.3)
    return None


def _napi_num(s):
    """'269,000' · '-0.19' · 'N/A' → float 또는 None."""
    if s is None:
        return None
    t = str(s).replace(',', '').replace('%', '').replace('+', '').strip()
    if t in ('', '-', 'N/A', 'NaN', 'null'):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _napi_stock_row(s, market_hint=None):
    """API 종목 객체 → 히트맵이 쓰는 표준 dict. 코넥스·ETF 등은 None으로 걸러낸다."""
    code = (s.get('itemCode') or '').strip()
    if len(code) != 6 or not code.isdigit():
        return None
    if (s.get('stockEndType') or 'stock') != 'stock':
        return None                      # konex / etf / etn 등
    ex = s.get('stockExchangeType') or {}
    mk = ex.get('nameEng') or ''
    if mk not in ('KOSPI', 'KOSDAQ'):
        if not mk and market_hint in ('KOSPI', 'KOSDAQ'):
            mk = market_hint
        else:
            return None
    price = _napi_num(s.get('closePrice'))
    cap = _napi_num(s.get('marketValue'))         # 단위: 억원
    if not price or price <= 0 or not cap or cap <= 0:
        return None
    return {
        'name': (s.get('stockName') or '').strip(),
        'code': code,
        'market': mk,
        'price': price,
        'change_pct': round(_napi_num(s.get('fluctuationsRatio')) or 0.0, 2),
        'market_cap': cap,
        # 새 API는 상장주식수·외국인비율을 주지 않는다.
        # 상장주식수는 fetch_shares_outstanding의 pykrx/Yahoo 경로가 이미 커버한다.
        'shares': None,
        'foreign_ratio': None,
    }


def _fetch_market_sosok(sosok, market_label, max_pages=45):
    """시가총액 순 전종목 (네이버 API)."""
    out, seen = [], set()
    dropped = 0
    for page in range(1, max_pages + 1):
        data = _naver_api_json(
            f'{_NAVER_API}/stocks/marketValue/{market_label}?page={page}&pageSize=100')
        rows = (data or {}).get('stocks') or []
        if not rows:
            break
        new = 0
        for s in rows:
            r = _napi_stock_row(s, market_label)
            if not r:
                dropped += 1
                continue
            if r['code'] in seen:
                continue
            seen.add(r['code'])
            out.append(r)
            new += 1
        if new == 0:                      # 같은 페이지 반복 → 중단
            break
        if len(rows) < 100:
            break
    if out:
        extra = f' · ETF/ETN/코넥스 등 {dropped} 제외' if dropped else ''
        print(f"  {market_label}: {len(out)}개 종목 수집 [API]{extra}")
        return out
    print(f"  {market_label}: 종목 API 실패")
    return []


def _fetch_upjong_list():
    """업종 목록 (신규 API) → [(no, name), ...]
       파라미터 없이 부르면 20개만 오므로 페이지네이션이 필요하다.
       page / startIdx 중 어느 쪽을 받는지 확실하지 않아 둘 다 시도하고
       더 많이 걷어오는 방식을 채택한다 (업종은 약 79개)."""
    def collect(mode):
        out, seen, page_len = [], set(), None
        for i in range(1, 12):
            if mode == 'page':
                q = f'?page={i}&pageSize=100'
            elif mode == 'startIdx':
                q = f'?startIdx={(i - 1) * 100}&pageSize=100'
            else:
                q = ''
            data = _naver_api_json(f'{_NAVER_API}/stocks/industry{q}')
            groups = (data or {}).get('groups') or []
            if not groups:
                break
            new = 0
            for g in groups:
                no, name = g.get('no'), (g.get('name') or '').strip()
                if no is None or not name or str(no) in seen:
                    continue
                seen.add(str(no))
                out.append((str(no), name, g.get('totalCount') or 0))
                new += 1
            if new == 0 or mode is None:      # 같은 페이지 반복 / 무페이지 방식
                break
            # 서버가 주는 실제 페이지 크기를 첫 응답에서 학습한다
            # (pageSize=100을 무시하고 20~50개씩 주는 경우가 있음)
            if page_len is None:
                page_len = len(groups)
            if len(groups) < page_len:        # 마지막 페이지
                break
        return out

    best = []
    for mode in ('page', 'startIdx', None):
        got = collect(mode)
        if len(got) > len(best):
            best = got
        if len(best) >= 60:                   # 업종 전체를 받았다고 볼 만한 수준
            break
    if best:
        for no, _name, tc in best:
            _UPJONG_COUNT[no] = tc
        return [(no, name) for no, name, _tc in best]
    print("  업종: API 실패 → 섹터 '기타'로 표시")
    return []


def _fetch_upjong_detail(no):
    """업종 소속 종목코드 (신규 API). 업종당 종목이 100개를 넘으면 페이지를 넘긴다."""
    expect = _UPJONG_COUNT.get(str(no), 0)
    codes, page, page_len = set(), 1, None
    while page <= 12:
        data = _naver_api_json(f'{_NAVER_API}/stocks/industry/{no}?page={page}&pageSize=100')
        rows = (data or {}).get('stocks') or []
        if not rows:
            break
        before = len(codes)
        for s in rows:
            c = (s.get('itemCode') or '').strip()
            if len(c) == 6 and c.isdigit():
                codes.add(c)
        if len(codes) == before:          # page 파라미터가 무시되는 경우
            break
        if expect and len(codes) >= expect:
            break
        # 서버가 pageSize를 무시하고 더 적게 주더라도 끝까지 넘긴다
        if page_len is None:
            page_len = len(rows)
        if len(rows) < page_len:          # 마지막 페이지
            break
        page += 1
    return list(codes)

_KR_HEATMAP_FETCH_LOCK = threading.Lock()


def fetch_kr_heatmap(force=False):
    """동시 요청 직렬화 래퍼"""
    with _KR_HEATMAP_FETCH_LOCK:
        return _fetch_kr_heatmap_impl(force)


def _fetch_kr_heatmap_impl(force=False):
    """
    한국 증시 전종목 히트맵 데이터 수집.
      1) KOSPI + KOSDAQ 시총 전 페이지 → 종목별 가격/등락률/시총
      2) 네이버 업종 분류 매핑 → 각 종목의 섹터
    5분 캐시.
    """
    now = time.time()
    if not force and _KR_HEATMAP_CACHE.get('data') and (now - _KR_HEATMAP_CACHE['ts'] < _KR_HEATMAP_TTL):
        age = int(now - _KR_HEATMAP_CACHE['ts'])
        print(f"  KR 히트맵: 캐시 사용 ({age}초 전)")
        return _KR_HEATMAP_CACHE['data']

    print("  KR 히트맵: 수집 시작 (전종목 + 섹터 매핑)")

    # 1) 네이버 시가총액 API에서 종목·가격·시총 수집
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_kospi = ex.submit(_fetch_market_sosok, 0, 'KOSPI')
        f_kosdaq = ex.submit(_fetch_market_sosok, 1, 'KOSDAQ')
        kospi_rows = f_kospi.result()
        kosdaq_rows = f_kosdaq.result()

    stocks = {}
    for s in kospi_rows + kosdaq_rows:
        stocks[s['code']] = s
    print(f"  통합 종목 수: {len(stocks)}")

    # 2) 업종 분류 매핑
    sector_of = {}
    try:
        upjong_list = _fetch_upjong_list()
        print(f"  업종 {len(upjong_list)}개 발견, 상세 수집 중...")
        with ThreadPoolExecutor(max_workers=12) as ex:
            futures = {ex.submit(_fetch_upjong_detail, no): name for no, name in upjong_list}
            for fut in futures:
                sector_name = futures[fut]
                try:
                    codes = fut.result()
                except Exception:
                    codes = []
                for code in codes:
                    if code in stocks and code not in sector_of:
                        sector_of[code] = sector_name
    except Exception as e:
        print(f"  업종 매핑 실패: {e}")

    # 3) 병합 + 정렬
    enriched = []
    for code, s in stocks.items():
        s['sector'] = sector_of.get(code, '기타')
        enriched.append(s)
    enriched.sort(key=lambda x: -x['market_cap'])

    # 섹터 집계
    sec_agg = {}
    for s in enriched:
        sec = s['sector']
        if sec not in sec_agg:
            sec_agg[sec] = {'name': sec, 'total_cap': 0, 'count': 0, 'avg_change': 0}
        sec_agg[sec]['total_cap'] += s['market_cap']
        sec_agg[sec]['count'] += 1
        sec_agg[sec]['avg_change'] += s['change_pct'] * s['market_cap']
    for sec in sec_agg.values():
        if sec['total_cap'] > 0:
            sec['avg_change'] = round(sec['avg_change'] / sec['total_cap'], 2)
    sectors = sorted(sec_agg.values(), key=lambda x: -x['total_cap'])

    payload = {
        'asOf': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'unit': '억원',
        'stocks': enriched,
        'sectors': sectors,
        'count': len(enriched),
    }
    _KR_HEATMAP_CACHE['ts'] = now
    _KR_HEATMAP_CACHE['data'] = payload
    print(f"  KR 히트맵 완료: {len(enriched)}종목 / {len(sectors)}섹터")
    return payload


# ===== 종합 RS (상대강도) — IBD 가중 + 기간별 백분위 =====
# 전종목의 기간 수익률을 시장 전체 백분위(1~99)로 환산 → "내 종목이 몇 등인가".
#   · RS(종합)  : 기간별 백분위(3M·6M·9M·12M)를 IBD 가중(40/20/20/20)으로 평균 → 다시 백분위
#   · RS(1M/3M/6M/12M) : 각 기간 수익률의 단순 백분위
#   · 섹터 RS   : 시총가중 합성수익률을 섹터끼리 1~99로 펼친 값 (종목 RS와 다른 척도)
#
# 데이터 경로 (KRX가 막혀도 동작하도록 3중화):
#   거래일 캘린더·지수 : Yahoo ^KS11/^KQ11  (외국인비율 모듈이 이미 쓰는 경로)
#   종목명·섹터·시총   : 히트맵 캐시 재사용 (네이버 시가총액 API)
#   종목 종가 시계열   : ① pykrx 전종목 스냅샷(가능할 때 6콜로 끝) → 실패 시
#                        ② 네이버 siseJson (종목당 1콜) → 실패 시 ③ Yahoo chart
# 종가 시계열은 디스크에 누적 캐시하고, 앵커가 캐시 범위 안에 있으면 재조회하지 않는다.
# (당일 종가는 히트맵의 현재가를 그대로 사용 → 매일 재조회가 필요 없음)

_KR_RS_CACHE = {'ts': 0, 'data': None}
_KR_RS_TTL = 1800  # 메모리 캐시 30분
_KR_RS_CACHE_FILE = os.path.join(_SCRIPT_DIR, '.cache_kr_rs.json')
_KR_RS_PX_FILE = os.path.join(_SCRIPT_DIR, '.cache_kr_rs_px.json')
_KR_RS_CACHE_FALLBACK = os.path.join(
    os.environ.get('LOCALAPPDATA') or tempfile.gettempdir(),
    'investment-dashboard', '.cache_kr_rs.json'
)
_KR_RS_PX_FALLBACK = os.path.join(
    os.environ.get('LOCALAPPDATA') or tempfile.gettempdir(),
    'investment-dashboard', '.cache_kr_rs_px.json'
)
_KR_RS_FETCH_LOCK = threading.Lock()
# 계산 방식이 바뀔 때마다 올린다. 저장된 캐시의 버전이 다르면 자동으로 버리고 다시 계산한다
# (사용자가 .cache_kr_rs.json을 수동으로 지워야 하는 일이 없도록).
#   1: 최초  2: 섹터 RS = 소속 종목 RS 중앙값 + ETF 제외 + 15개 대분류 + 스파크라인
#   3: 조선/해운과 기계를 분리
#   4: 시장 기준선을 '지수 수익률'이 아니라 '시장 종목 RS 중앙값'으로 (섹터와 같은 통계량)
#   5: 네이버 리뉴얼 대응 — 종목·업종을 신규 API로 수집 (업종 20개→79개 복구)
#   6: 종합 RS = 기간별 백분위(3M·6M·9M·12M)의 IBD 가중 평균을 다시 백분위로.
#      수익률(%)을 그대로 가중합하면 12개월 +500% 같은 값 하나가 합계를 지배해서
#      최근 3~6개월 급락한 종목도 98~99로 남았다. 기간마다 순위로 바꾼 뒤 합치면 기간별 영향이 가중치대로 유지된다.
#      종가 시계열의 하루짜리 튐(다음 날 원래 가격으로 복귀) 제거.
_RS_ALGO_VERSION = 6

# 앵커 = 며칠 전 거래일 종가와 비교할 것인가 (거래일 기준)
_RS_WINDOWS = {'m1': 21, 'm3': 63, 'm6': 126, 'm9': 189, 'm12': 252}
# IBD 가중: 최근 분기 40% + 직전 3개 분기 각 20%
_RS_IBD_WEIGHTS = (('m3', 0.4), ('m6', 0.2), ('m9', 0.2), ('m12', 0.2))
# 백분위 모집단에서 제외할 초소형주 (억원)
_RS_MIN_CAP_BASE = 500
# 시계열을 실제로 수집할 종목의 시총 하한 (억원).
# 낮출수록 커버리지가 넓어지지만 첫 수집 시간이 길어진다.
_RS_UNIVERSE_MIN_CAP = 1000
# 종가 시계열 전체 재수집 주기 (일). 수정주가 반영을 위해 주기적으로 다시 받는다.
_RS_PX_REFRESH_DAYS = 7
_RS_PX_WORKERS = 12


def _rs_percentile_map(raw_map):
    """{code: raw} → {code: 1~99 백분위}. 동점은 평균 순위로 처리."""
    items = sorted(raw_map.items(), key=lambda kv: kv[1])
    n = len(items)
    if n == 0:
        return {}
    if n == 1:
        return {items[0][0]: 50}
    out = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and items[j + 1][1] == items[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0
        pct = int(1 + round(avg_rank / (n - 1) * 98))
        for k in range(i, j + 1):
            out[items[k][0]] = pct
        i = j + 1
    return out


def _rs_percentile_of(value, sorted_values):
    """모집단(정렬된 raw 리스트) 대비 임의 값의 백분위 (지수·섹터용)."""
    import bisect
    n = len(sorted_values)
    if value is None or n < 2:
        return None
    lo = bisect.bisect_left(sorted_values, value)
    hi = bisect.bisect_right(sorted_values, value)
    rank = max(0.0, min((lo + hi - 1) / 2.0, n - 1))
    return int(1 + round(rank / (n - 1) * 98))


# 네이버 시가총액 페이지에는 ETF/ETN도 섞여 나온다.
# 이들은 종목이 아니라 바스켓이라 RS 랭킹에 들어가면 안 된다
# (특히 레버리지 ETF는 수익률이 구조적으로 증폭돼 상위권을 오염시킨다).
_RS_ETF_CACHE = {'ts': 0, 'codes': set()}
# 이름 폴백용 브랜드 접두어 — 실제 종목명과 충돌하지 않는 것만
# ('삼성'·'KB'·'한화' 같은 운용사명은 삼성전자·KB금융·한화에어로와 겹쳐서 제외)
_RS_ETF_PREFIXES = (
    'KODEX', 'TIGER', 'KBSTAR', 'ARIRANG', 'HANARO', 'KOSEF', 'KINDEX', 'KTOP',
    'SOL', 'ACE', 'PLUS', 'RISE', 'TIMEFOLIO', 'TREX', 'FOCUS', 'VITA',
    'UNICORN', 'KCGI', 'WON', 'BNK', '1Q', '히어로즈', '마이다스', '마이티',
    '에셋플러스', '파워', '프리미아', '흥국',
)


def _rs_etf_codes():
    """네이버 ETF 목록 API로 ETF 코드 집합 확보 (하루 1콜). 실패해도 이름 폴백이 있다."""
    now = time.time()
    if _RS_ETF_CACHE['codes'] and now - _RS_ETF_CACHE['ts'] < 86400:
        return _RS_ETF_CACHE['codes']
    codes = set()
    for url in ('https://finance.naver.com/api/sise/etfItemList.nhn',
                'https://finance.naver.com/api/sise/etfItemList.naver'):
        try:
            ctx = ssl.create_default_context()
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.naver.com/'})
            with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                txt = r.read().decode('utf-8', errors='ignore')
            codes |= set(re.findall(r'"itemcode"\s*:\s*"(\d{6})"', txt, re.IGNORECASE))
            if codes:
                break
        except Exception:
            continue
    if codes:
        _RS_ETF_CACHE['ts'] = now
        _RS_ETF_CACHE['codes'] = codes
        print(f"    ETF 목록 {len(codes)}개 확보 → RS 랭킹에서 제외")
    else:
        print("    ETF 목록 조회 실패 → 종목명 접두어로만 걸러냅니다")
    return codes


def _rs_looks_like_fund(name):
    if not name:
        return False
    n = name.strip()
    for p in _RS_ETF_PREFIXES:
        if n.upper().startswith(p.upper()):
            return True
    return 'ETN' in n.upper()


def _rs_is_common_stock(code, name, etf_codes=None):
    """우선주·스팩·신주인수권·ETF·ETN 제외 (보통주 코드는 끝자리가 0)."""
    if not code or len(code) != 6 or code[-1] != '0':
        return False
    if code[0] == '7':          # ETN은 7로 시작
        return False
    if etf_codes and code in etf_codes:
        return False
    if name and ('스팩' in name or name.endswith('워런트')):
        return False
    if _rs_looks_like_fund(name):
        return False
    return True


# 네이버 업종(GICS 세분류 78개)을 읽기 쉬운 15개 대분류로 묶는다.
# 세분류 그대로 두면 종목 2~3개짜리 섹터가 생겨 합성수익률이 한 종목에 휘둘리고,
# 바 차트도 스크롤해야 한다. 위에서부터 먼저 매칭되는 그룹을 쓴다(순서 중요).
_RS_SECTOR_GROUPS = (
    ('반도체',      ('반도체', '디스플레이')),
    ('전기·전자',   ('전기제품', '전기장비', '전자장비', '전자제품', '핸드셋',
                     '컴퓨터', '사무용전자', '전선')),
    ('IT/플랫폼',   ('소프트웨어', 'it서비스', 'IT서비스', '인터넷', '카탈로그',
                     '게임', '미디어', '방송', '엔터', '광고', '출판')),
    ('통신',        ('무선통신', '통신서비스', '통신장비')),
    ('바이오/제약', ('제약', '생물공학', '생명과학', '건강관리', '의료', '바이오')),
    ('자동차',      ('자동차', '타이어')),
    # 조선과 기계는 성격이 정반대로 움직이는 경우가 많아 반드시 분리한다.
    # (한 바구니에 넣으면 강한 쪽과 약한 쪽이 섞여 섹터 값이 의미를 잃는다)
    ('조선/해운',   ('조선', '해운')),
    ('기계',        ('기계', '공작', '중장비')),
    ('방산/항공우주', ('우주항공', '국방', '방위')),
    ('운송',        ('항공사', '항공화물', '운송', '도로와철도', '물류')),
    ('건설/인프라', ('건설', '건축자재', '부동산', '엔지니어링')),
    ('에너지/유틸', ('에너지', '석유', '가스', '정유', '전력', '유틸리티', '수도')),
    ('화학/소재',   ('화학', '철강', '금속', '비철', '종이', '포장재', '목재')),
    ('금융',        ('은행', '증권', '보험', '카드', '금융', '창업투자', '자산운용')),
    ('소비재/유통', ('식품', '음료', '담배', '화장품', '가정용품', '개인생활', '의류',
                     '백화점', '유통', '판매', '무역', '호텔', '레저', '교육', '식음료', '섬유', '신발',
                     '가정용', '섬유의복')),
    ('지주/서비스', ('복합기업', '지주', '상업서비스', '공급품', '서비스')),
)


def _rs_sector_group(naver_sector):
    """네이버 세분류 → 15개 대분류. 매칭 실패 시 '기타'."""
    if not naver_sector:
        return '기타'
    s = naver_sector.replace(' ', '')
    for group, keys in _RS_SECTOR_GROUPS:
        for k in keys:
            if k.replace(' ', '') in s:
                return group
    return '기타'


# ---------- 종가 시계열 소스 ----------

def _rs_naver_closes(code, start_yyyymmdd, end_yyyymmdd):
    """네이버 siseJson → {iso_date: close}. KRX 차단과 무관하게 동작."""
    url = ('https://api.finance.naver.com/siseJson.naver'
           f'?symbol={code}&requestType=1&startTime={start_yyyymmdd}'
           f'&endTime={end_yyyymmdd}&timeframe=day')
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'),
        'Referer': 'https://finance.naver.com/',
    })
    with urllib.request.urlopen(req, timeout=12, context=ctx) as r:
        text = r.read().decode('utf-8', errors='ignore')
    # 응답 형식이 순수 JSON이 아니라(작은따옴표) 정규식으로 안전하게 파싱
    out = {}
    for m in re.finditer(
            r"\[\s*[\"']?(\d{8})[\"']?\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)",
            text):
        d, close = m.group(1), m.group(5)
        try:
            c = float(close)
        except ValueError:
            continue
        if c > 0:
            out[f'{d[:4]}-{d[4:6]}-{d[6:]}'] = c
    return out


def _rs_yahoo_closes(code, market, years=2):
    """Yahoo chart 폴백 → {iso_date: close}. 네이버가 막혔을 때만 사용."""
    suffix = '.KQ' if market == 'KOSDAQ' else '.KS'
    return _fetch_yahoo_index_history(code + suffix, years=years)


def _rs_naver_fchart_closes(code, count=320):
    """네이버 fchart XML → {iso_date: close}. siseJson보다 오래됐지만 더 안정적."""
    url = (f'https://fchart.stock.naver.com/sise.nhn'
           f'?symbol={code}&timeframe=day&count={count}&requestType=0')
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'),
        'Referer': 'https://finance.naver.com/',
    })
    with urllib.request.urlopen(req, timeout=12, context=ctx) as r:
        text = r.read().decode('utf-8', errors='ignore')
    # <item data="20260904|55000|55500|54800|55200|12345678" />
    out = {}
    for m in re.finditer(r'data="(\d{8})\|([\d.]*)\|([\d.]*)\|([\d.]*)\|([\d.]+)', text):
        d, close = m.group(1), m.group(5)
        try:
            c = float(close)
        except ValueError:
            continue
        if c > 0:
            out[f'{d[:4]}-{d[4:6]}-{d[6:]}'] = c
    return out


# 소스별 실패 사유를 한 번씩만 찍기 위한 진단 기록
_RS_SRC_DIAG = {}


def _rs_diag(source, err):
    if source not in _RS_SRC_DIAG:
        _RS_SRC_DIAG[source] = str(err)[:160]
        print(f"    [진단] {source} 첫 실패 사유: {_RS_SRC_DIAG[source]}")


# siseJson이 연속으로 실패하면(성공 0건) 그 실행에서는 건너뛴다 — 종목마다 헛요청 1번씩 줄임
_RS_SISE_STATS = {'ok': 0, 'fail': 0}
_RS_SISE_SKIP_AFTER = 30


def _rs_fetch_one_series(code, market, start_yyyymmdd, end_yyyymmdd):
    """한 종목의 종가 시계열. 네이버 siseJson → 네이버 fchart → Yahoo 순서."""
    st = _RS_SISE_STATS
    if st['ok'] or st['fail'] < _RS_SISE_SKIP_AFTER:
        try:
            s = _rs_naver_closes(code, start_yyyymmdd, end_yyyymmdd)
            if len(s) >= 30:
                st['ok'] += 1
                return s, 'naver'
            st['fail'] += 1
            _rs_diag('naver-siseJson', f'{len(s)}건만 파싱됨')
        except Exception as e:
            st['fail'] += 1
            _rs_diag('naver-siseJson', e)
        if not st['ok'] and st['fail'] == _RS_SISE_SKIP_AFTER:
            print(f"    naver-siseJson {_RS_SISE_SKIP_AFTER}회 연속 실패 → 이번 수집에선 fchart로 바로 감")
    try:
        s = _rs_naver_fchart_closes(code)
        if len(s) >= 30:
            return s, 'naver-fchart'
        _rs_diag('naver-fchart', f'{len(s)}건만 파싱됨')
    except Exception as e:
        _rs_diag('naver-fchart', e)
    try:
        s = _rs_yahoo_closes(code, market)
        if len(s) >= 30:
            return s, 'yahoo'
        _rs_diag('yahoo', f'{len(s)}건만 파싱됨')
    except Exception as e:
        _rs_diag('yahoo', e)
    return {}, None


def _load_rs_px_cache():
    for path in (_KR_RS_PX_FILE, _KR_RS_PX_FALLBACK):
        try:
            if not os.path.exists(path):
                continue
            with open(path, 'r', encoding='utf-8') as f:
                c = json.load(f)
            if isinstance(c, dict) and isinstance(c.get('px'), dict):
                return c
        except Exception as e:
            print(f"  RS: 종가 캐시 로드 실패 ({os.path.basename(path)}: {e})")
    return {'updated': {}, 'px': {}}


def _save_rs_px_cache(cache):
    try:
        body = json.dumps(cache, ensure_ascii=False, separators=(',', ':'))
        try:
            _safe_write_text(_KR_RS_PX_FILE, body)
            return
        except PermissionError as e:
            print(f"  ⚠ RS: 종가 캐시 저장 거부됨 ({e})")
        os.makedirs(os.path.dirname(_KR_RS_PX_FALLBACK), exist_ok=True)
        _safe_write_text(_KR_RS_PX_FALLBACK, body)
    except Exception as e:
        print(f"  RS: 종가 캐시 저장 실패 ({e})")


def _rs_try_pykrx_snapshots(anchor_isos):
    """KRX가 열려 있으면 전종목 스냅샷 몇 콜로 끝낼 수 있다.
       막혀 있으면(현재 대부분의 환경) 빠르게 None을 돌려주고 네이버 경로로 넘어간다."""
    if not _pykrx_ok():
        return None
    try:
        from pykrx import stock
    except ImportError:
        return None
    fn = getattr(stock, 'get_market_ohlcv_by_ticker', None) or getattr(stock, 'get_market_ohlcv', None)
    if fn is None:
        return None

    def snap(iso):
        d = iso.replace('-', '')
        for call in (lambda: fn(d, market='ALL'), lambda: fn(d, 'ALL')):
            try:
                df = call()
            except TypeError:
                continue
            except Exception:
                return {}
            if df is None or len(df) == 0 or '종가' not in getattr(df, 'columns', []):
                return {}
            out = {}
            for c, v in df['종가'].items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if fv > 0:
                    out[str(c).zfill(6)] = fv
            return out
        return {}

    probe = snap(anchor_isos[-1])          # 가장 최근 앵커로 1회 탐색
    if len(probe) < 500:
        print("    pykrx 전종목 스냅샷 사용 불가 → 네이버 시계열 경로 사용")
        return None
    snaps = {anchor_isos[-1]: probe}
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(snap, d): d for d in anchor_isos[:-1]}
        for fut in futs:
            try:
                snaps[futs[fut]] = fut.result(timeout=120)
            except Exception:
                snaps[futs[fut]] = {}
    if any(len(v) < 500 for v in snaps.values()):
        return None
    print(f"    pykrx 전종목 스냅샷 사용 ({len(anchor_isos)}일)")
    return snaps


def _rs_collect_series(universe, oldest_needed, today_iso, force=False):
    """종목별 종가 시계열 확보 (캐시 우선). universe: [(code, market)]
       반환: {code: {iso: close}}"""
    _RS_SISE_STATS.update(ok=0, fail=0)      # 소스 회로차단기는 실행마다 초기화
    cache = _load_rs_px_cache()
    px, updated = cache.get('px', {}), cache.get('updated', {})
    end = today_iso.replace('-', '')
    start = (datetime.date.fromisoformat(oldest_needed)
             - datetime.timedelta(days=45)).strftime('%Y%m%d')

    def is_stale(code):
        s = px.get(code)
        if not s:
            return True
        u = updated.get(code)
        if not u:
            return True
        try:
            age = (datetime.date.fromisoformat(today_iso)
                   - datetime.date.fromisoformat(u)).days
        except Exception:
            return True
        if age >= _RS_PX_REFRESH_DAYS:
            return True
        # 최근에 받아왔는데도 이력이 짧은 종목(신규 상장 등)은 다시 받아도 똑같다.
        # age 검사를 먼저 해서 매번 재조회하는 것을 막는다.
        return False

    todo = [(c, mk) for c, mk in universe if force or is_stale(c)]
    print(f"    종가 시계열: 캐시 {len(px)}종목 · 신규/갱신 필요 {len(todo)}종목")
    if todo:
        if len(todo) > 300:
            print(f"    수집 중... {len(todo)}종목 — 첫 실행은 몇 분 걸립니다 "
                  f"(이후에는 캐시를 써서 즉시 로드됩니다)")
        done, failed, src_count = 0, 0, {}
        abort = False
        t0 = time.time()

        with ThreadPoolExecutor(max_workers=_RS_PX_WORKERS) as ex:
            futs = {ex.submit(_rs_fetch_one_series, c, mk, start, end): c for c, mk in todo}
            for fut in as_completed(futs):
                code = futs[fut]
                done += 1
                try:
                    series, source = fut.result()
                except Exception:
                    series, source = {}, None
                if series:
                    px[code] = {d: v for d, v in sorted(series.items())[-300:]}
                    updated[code] = today_iso
                    src_count[source] = src_count.get(source, 0) + 1
                else:
                    failed += 1
                # 회로차단기: 초반부터 대부분 실패하면 계속 두드리지 않고 중단
                if not abort and done >= 40 and failed >= done * 0.9:
                    abort = True
                    print("    ⚠ 초반 40건 중 90% 이상 실패 → 수집 중단 "
                          "(네이버/Yahoo 접근이 막혀 있는지 확인하세요)")
                    for f2 in futs:
                        f2.cancel()
                    break
                if done % 200 == 0:
                    rate = done / max(time.time() - t0, 0.1)
                    left = int((len(todo) - done) / max(rate, 0.1))
                    print(f"      {done}/{len(todo)} (실패 {failed}, 남은 시간 약 {left}초)")
        print(f"    수집 완료: 성공 {done - failed} / 실패 {failed} · 소스 {src_count} "
              f"· {int(time.time() - t0)}초")
        _save_rs_px_cache({'updated': updated, 'px': px})
    return px


# ---------- 메타 ----------


def _rs_despike(series):
    """하루만 튀었다가 다음 거래일에 원래 수준으로 돌아온 종가(데이터 오류)를 뺀다."""
    if not series or len(series) < 3:
        return series
    ks = sorted(series)
    drop = set()
    for i in range(1, len(ks) - 1):
        a, b, c = series[ks[i - 1]], series[ks[i]], series[ks[i + 1]]
        if a <= 0 or b <= 0:
            continue
        jump, back = b / a, c / a
        if (jump > 1.4 or jump < 1 / 1.4) and 0.85 <= back <= 1.18:
            drop.add(ks[i])
    return {k: v for k, v in series.items() if k not in drop} if drop else series


def _rs_spark(series, dates, points=30):
    """12개월 종가를 주간 간격 30점으로 줄이고 0~100으로 정규화.
       스파크라인은 절대가격이 아니라 '모양'만 보여주면 되므로 정수로 충분하다."""
    if not series or not dates:
        return None
    tail = dates[-252:] if len(dates) > 252 else dates
    if len(tail) < 20:
        return None
    step = max(1, len(tail) // points)
    picked = [series[d] for d in tail[::step]][-points:]
    if len(picked) < 5:
        return None
    lo, hi = min(picked), max(picked)
    if hi - lo < 1e-9:
        return [50] * len(picked)
    return [int(round((v - lo) / (hi - lo) * 100)) for v in picked]


def _rs_meta_and_universe():
    """종목명·섹터·시총·현재가를 히트맵 캐시에서 재사용 (추가 네트워크 0)."""
    meta = {}
    hm = fetch_kr_heatmap()
    for s in (hm.get('stocks') or []):
        code = s.get('code')
        if not code:
            continue
        meta[code] = {
            'name': s.get('name'),
            'sector': _rs_sector_group(s.get('sector')),
            'sectorRaw': s.get('sector') or '기타',
            'market': s.get('market'),
            'cap': s.get('market_cap'),      # 억원
            'change': s.get('change_pct'),
            'price': s.get('price'),
        }
    return meta


def _load_rs_disk_cache():
    for path in (_KR_RS_CACHE_FILE, _KR_RS_CACHE_FALLBACK):
        try:
            if not os.path.exists(path):
                continue
            with open(path, 'r', encoding='utf-8') as f:
                cached = json.load(f)
            if cached.get('baseDate') and cached.get('stocks'):
                return cached
        except Exception as e:
            print(f"  RS: 캐시 로드 실패 ({os.path.basename(path)}: {e})")
    return None


def _save_rs_disk_cache(data):
    try:
        body = json.dumps(data, ensure_ascii=False)
        try:
            _safe_write_text(_KR_RS_CACHE_FILE, body)
            return
        except PermissionError as e:
            print(f"  ⚠ RS: 캐시 저장 거부됨 ({e})")
        os.makedirs(os.path.dirname(_KR_RS_CACHE_FALLBACK), exist_ok=True)
        _safe_write_text(_KR_RS_CACHE_FALLBACK, body)
    except Exception as e:
        print(f"  RS: 디스크 캐시 저장 실패 ({e})")


# ---------- 본체 ----------

_RS_CLOSE_HOUR = 16   # 장 마감(15:30) 뒤 종가가 확정됐다고 보는 시각 (KST)


def _rs_expected_date(now=None):
    """RS가 '있어야 하는' 기준일: 거래일 16시 이후면 오늘, 아니면 직전 거래일"""
    return _last_expected_krx_date(now, post_hour=_RS_CLOSE_HOUR)


def _rs_in_session(now=None):
    """장중(거래일 09~16시)이면 True — 이때 계산한 값은 종가가 아니라 사이트에 올리지 않는다"""
    now = now or datetime.datetime.now(_KST)
    return _is_krx_trading_day(now.date()) and 9 <= now.hour < _RS_CLOSE_HOUR


def _rs_is_final(data):
    """계산 시각이 기준일 16시 이후(또는 다음 날 이후)면 종가 기준 확정값"""
    try:
        a = str(data.get('asOf', ''))
        b = str(data.get('baseDate', ''))
        ad, ah = a[:10], int(a[11:13])
        return bool(b) and (ad > b or (ad == b and ah >= _RS_CLOSE_HOUR))
    except Exception:
        return False


def _rs_is_fresh(data, now=None):
    return bool(data) and _rs_is_final(data) and str(data.get('baseDate', '')) >= _rs_expected_date(now)


def fetch_kr_rs(force=False):
    """동시 요청 직렬화 래퍼"""
    with _KR_RS_FETCH_LOCK:
        return _fetch_kr_rs_impl(force)


def _fetch_kr_rs_impl(force=False):
    now = time.time()

    if (not force and _KR_RS_CACHE.get('data')
            and _KR_RS_CACHE['data'].get('algo') == _RS_ALGO_VERSION
            and (now - _KR_RS_CACHE['ts'] < _KR_RS_TTL)
            and (_rs_in_session() or _rs_is_fresh(_KR_RS_CACHE['data']))):
        print(f"  RS: 메모리 캐시 사용 ({int(now - _KR_RS_CACHE['ts'])}초 전)")
        return _KR_RS_CACHE['data']

    if not force:
        cached = _load_rs_disk_cache()
        if cached and cached.get('algo') != _RS_ALGO_VERSION:
            print(f"  RS: 캐시가 이전 계산 방식(v{cached.get('algo', 1)}) → 버리고 재계산 "
                  f"(현재 v{_RS_ALGO_VERSION})")
            cached = None
        if cached and _rs_is_fresh(cached):
            _KR_RS_CACHE['ts'] = now
            _KR_RS_CACHE['data'] = cached
            print(f"  RS: 디스크 캐시 사용 (기준일 {cached['baseDate']}, "
                  f"{len(cached.get('stocks', []))}종목)")
            _rs_sanity_report(cached)   # 캐시를 쓸 때도 검증 결과는 보여준다
            return cached

    print("  RS: 수집 시작 (전종목 상대강도)")

    # 1) 거래일 캘린더 + 지수 종가 — Yahoo (KRX 차단과 무관)
    kospi_hist = _fetch_yahoo_index_history('^KS11', years=2)
    kosdaq_hist = _fetch_yahoo_index_history('^KQ11', years=2)
    # 야후는 휴장일에도 전일 종가를 복사한 봉을 넣기도 한다(예: 2026-07-17) → 거래일만
    cal = sorted(d for d in kospi_hist if _is_krx_trading_day(d))
    if len(cal) < 70:
        raise RuntimeError('지수 일봉(Yahoo ^KS11) 조회 실패 — 거래일 캘린더를 만들 수 없습니다')
    base_iso = cal[-1]

    anchors = {}
    for key, back in _RS_WINDOWS.items():
        if len(cal) > back:
            anchors[key] = cal[-1 - back]
    if 'm3' not in anchors:
        raise RuntimeError('거래일 이력이 3개월 미만입니다')
    anchor_isos = sorted(set(anchors.values()))
    oldest_needed = anchor_isos[0]
    print(f"    기준일 {base_iso} · 앵커 " + ', '.join(f"{k}={v}" for k, v in sorted(anchors.items())))

    # 2) 메타 + 수집 대상 유니버스 (히트맵 재사용)
    meta = _rs_meta_and_universe()
    if not meta:
        raise RuntimeError('히트맵 데이터를 사용할 수 없어 종목명·섹터를 확보하지 못했습니다')
    etf_codes = _rs_etf_codes()
    universe = [(c, m.get('market')) for c, m in meta.items()
                if _rs_is_common_stock(c, m.get('name'), etf_codes)
                and (m.get('cap') or 0) >= _RS_UNIVERSE_MIN_CAP]
    n_funds = sum(1 for c, m in meta.items()
                  if (m.get('cap') or 0) >= _RS_UNIVERSE_MIN_CAP
                  and not _rs_is_common_stock(c, m.get('name'), etf_codes))
    print(f"    유니버스: 시총 {_RS_UNIVERSE_MIN_CAP:,}억 이상 보통주 {len(universe)}종목 "
          f"(전체 {len(meta)}종목 중 · ETF/우선주 등 {n_funds}개 제외)")

    # 3) 앵커 종가 확보 — pykrx 스냅샷이 되면 그걸로, 아니면 종목별 시계열
    snaps = _rs_try_pykrx_snapshots(anchor_isos + [base_iso])
    spark_of = lambda code: None
    if snaps:
        def close_at(code, iso):
            return (snaps.get(iso) or {}).get(code)
        cur = {c: v for c, v in (snaps.get(base_iso) or {}).items()}
    else:
        series = _rs_collect_series(universe, oldest_needed, base_iso, force=force)
        series = {c: _rs_despike(s) for c, s in series.items()}
        date_index = {c: sorted(s.keys()) for c, s in series.items()}

        def close_at(code, iso):
            s = series.get(code)
            if not s:
                return None
            d = _closest_date(iso, date_index.get(code) or [])
            return s.get(d) if d else None

        def spark_of(code):
            return _rs_spark(series.get(code), date_index.get(code) or [])

        # 당일 종가는 히트맵 현재가 우선 (시계열 캐시가 하루 늦어도 정확)
        cur = {}
        for code, _m in universe:
            p = (meta.get(code) or {}).get('price')
            if not p:
                p = close_at(code, base_iso)
            if p and p > 0:
                cur[code] = p
    if not cur:
        raise RuntimeError('종목 종가를 한 건도 확보하지 못했습니다')

    # 4) 기간 수익률
    rets = {key: {} for key in anchors}
    elig, hist_map = [], {}
    skipped = 0
    for code, price in cur.items():
        m = meta.get(code) or {}
        if not _rs_is_common_stock(code, m.get('name'), etf_codes):
            skipped += 1
            continue
        for key, iso in anchors.items():
            past = close_at(code, iso)
            if past and past > 0:
                rets[key][code] = (price / past - 1.0) * 100.0
        if rets.get('m3', {}).get(code) is None:
            continue
        elig.append(code)
        hist_map[code] = sum(1 for k, _ in _RS_IBD_WEIGHTS if rets[k].get(code) is not None)

    if len(elig) < 30:
        raise RuntimeError(f'수익률을 계산할 수 있는 종목이 {len(elig)}개뿐입니다 — '
                           f'종가 시계열 수집이 실패했을 가능성이 큽니다')

    # 5) 기간별 백분위 → IBD 가중 평균(raw) → 다시 백분위
    base_set = set(c for c in elig
                   if (meta.get(c, {}).get('cap') is None
                       or meta[c]['cap'] >= _RS_MIN_CAP_BASE)) or set(elig)
    period_rs, sorted_period = {}, {}
    for key in anchors:
        sub = {c: v for c, v in rets[key].items() if c in base_set}
        pm = _rs_percentile_map(sub)
        sorted_sub = sorted(sub.values())
        for c, v in rets[key].items():
            if c not in pm:
                pm[c] = _rs_percentile_of(v, sorted_sub)
        period_rs[key] = pm
        sorted_period[key] = sorted_sub

    raw_map = {}
    for code in elig:
        parts = [(period_rs[k].get(code), w) for k, w in _RS_IBD_WEIGHTS if k in period_rs]
        parts = [(r, w) for r, w in parts if r is not None]
        if not parts:
            continue
        raw_map[code] = sum(r * w for r, w in parts) / sum(w for _, w in parts)

    base_raw = {c: raw_map[c] for c in raw_map if c in base_set} or raw_map
    rs_all = _rs_percentile_map(base_raw)
    sorted_base = sorted(base_raw.values())
    for c, v in raw_map.items():
        if c not in rs_all:
            rs_all[c] = _rs_percentile_of(v, sorted_base) or 1

    # 6) 종목 레코드
    stocks = []
    for code, rs in rs_all.items():
        m = meta.get(code) or {}
        stocks.append({
            'code': code,
            'name': m.get('name') or code,
            'sector': m.get('sector') or '기타',
            'market': m.get('market'),
            'price': m.get('price') or round(cur.get(code, 0), 2),
            'change_pct': m.get('change'),
            'market_cap': m.get('cap'),
            'rs': rs,
            'rs1m': period_rs.get('m1', {}).get(code),
            'rs3m': period_rs.get('m3', {}).get(code),
            'rs6m': period_rs.get('m6', {}).get(code),
            'rs12m': period_rs.get('m12', {}).get(code),
            'ret1m': _rs_round(rets.get('m1', {}).get(code)),
            'ret3m': _rs_round(rets.get('m3', {}).get(code)),
            'ret6m': _rs_round(rets.get('m6', {}).get(code)),
            'ret12m': _rs_round(rets.get('m12', {}).get(code)),
            'quarters': hist_map.get(code, 0),
            'rsRaw': _rs_round(raw_map.get(code), 4),
            'spark': spark_of(code),          # 12M 주가 추이 (0~100 정규화 30점)
        })
    stocks.sort(key=lambda s: (-(s['rs'] or 0), -(s['market_cap'] or 0)))

    # 7) 섹터 RS
    sorted_1m = sorted(v for c, v in rets.get('m1', {}).items() if c in base_raw)
    sec_agg = {}
    for s in stocks:
        if s['market_cap'] is None or s['market_cap'] < _RS_MIN_CAP_BASE or s.get('rsRaw') is None:
            continue
        a = sec_agg.setdefault(s['sector'], {'name': s['sector'], 'cap': 0.0, 'count': 0,
                                             'w_raw': 0.0, 'w_1m': 0.0, 'cap1m': 0.0,
                                             'rs_list': [], 'rs1m_list': []})
        cap = s['market_cap']
        a['cap'] += cap
        a['count'] += 1
        a['w_raw'] += s['rsRaw'] * cap
        if s['rs'] is not None:
            a['rs_list'].append(s['rs'])
        if s['rs1m'] is not None:
            a['rs1m_list'].append(s['rs1m'])
        r1 = rets.get('m1', {}).get(s['code'])
        if r1 is not None:
            a['w_1m'] += r1 * cap
            a['cap1m'] += cap
    #    섹터 RS 기본값은 '소속 종목 RS의 중앙값'.
    #      - 종목 RS·지수 RS와 같은 절대 척도라 바로 비교된다
    #        (섹터 67 = 그 섹터 종목의 절반이 시장 상위 33% 안에 있다는 뜻)
    #      - 한 섹터가 극단적으로 강해도 다른 섹터 값을 끌어내리지 않는다
    #      - 대형주 몇 개가 섹터 전체를 대표해버리지 않는다
    #    시총가중 관점(rsCapW)과 섹터끼리 펼친 값(rsRel)은 툴팁 참고용으로 함께 내려준다.
    import statistics as _stat
    raw_secs = []
    for a in sec_agg.values():
        if a['cap'] <= 0 or a['count'] < 2 or not a['rs_list']:
            continue
        raw_secs.append({
            'name': a['name'], 'count': a['count'], 'market_cap': round(a['cap'], 1),
            'rs': int(round(_stat.median(a['rs_list']))),
            'rs1m': int(round(_stat.median(a['rs1m_list']))) if a['rs1m_list'] else None,
            'ret': round(a['w_raw'] / a['cap'], 2),
            'ret1m': round(a['w_1m'] / a['cap1m'], 2) if a['cap1m'] > 0 else None,
            'rsCapW': _rs_percentile_of(a['w_raw'] / a['cap'], sorted_base),
        })
    sectors = _rs_scale_sectors(raw_secs)

    # 8) 시장 기준선
    #    주의: 지수 자체의 수익률을 종목 분포에 넣은 값(rsIdx)은 '시총가중 바구니'라
    #    섹터 RS(종목 중앙값)와 다른 통계량이다. 대형주가 끌어올린 지수는 종목 중앙값보다
    #    항상 높게 나오므로, 둘을 같은 축에 놓으면 "모든 섹터가 지수보다 약함"처럼 보인다.
    #    → 섹터와 비교할 기준선은 '그 시장 종목들의 RS 중앙값'(rs)을 쓴다.
    #      두 값의 격차 자체가 대형주 쏠림의 크기를 보여준다.
    import statistics as _st2
    mkt_med = {}
    for mk in ('KOSPI', 'KOSDAQ'):
        vals = [s['rs'] for s in stocks
                if s.get('market') == mk and s.get('rs') is not None
                and (s.get('market_cap') or 0) >= _RS_MIN_CAP_BASE]
        if len(vals) >= 5:
            mkt_med[mk] = int(round(_st2.median(vals)))
    mkt_med1m = {}
    for mk in ('KOSPI', 'KOSDAQ'):
        vals = [s['rs1m'] for s in stocks
                if s.get('market') == mk and s.get('rs1m') is not None
                and (s.get('market_cap') or 0) >= _RS_MIN_CAP_BASE]
        if len(vals) >= 5:
            mkt_med1m[mk] = int(round(_st2.median(vals)))

    indices = []
    for label, hist in (('코스피', kospi_hist), ('코스닥', kosdaq_hist)):
        try:
            if not hist:
                continue
            hdates = sorted(hist.keys())
            c_now = hist.get(_closest_date(base_iso, hdates))
            if not c_now:
                continue
            prs = {}
            for key, iso in anchors.items():
                past = hist.get(_closest_date(iso, hdates))
                if past and past > 0:
                    prs[key] = (c_now / past - 1.0) * 100.0
            wparts = [(_rs_percentile_of(prs[k], sorted_period.get(k) or []), w)
                      for k, w in _RS_IBD_WEIGHTS if k in prs]
            wparts = [(r, w) for r, w in wparts if r is not None]
            if not wparts:
                continue
            wsum = sum(w for _, w in wparts)
            mk = 'KOSPI' if label == '코스피' else 'KOSDAQ'
            indices.append({
                'name': label,
                'market': mk,
                # 섹터와 같은 척도 — 그 시장 종목들의 RS 중앙값
                'rs': mkt_med.get(mk),
                'rs1m': mkt_med1m.get(mk),
                # 지수 자체(시총가중 바구니)의 RS — 대형주 쏠림 정도를 읽는 값
                'rsIdx': _rs_percentile_of(sum(r * w for r, w in wparts) / wsum, sorted_base),
                'rsIdx1m': _rs_percentile_of(prs.get('m1'), sorted_1m),
                'ret3m': _rs_round(prs.get('m3')),
                'ret12m': _rs_round(prs.get('m12')),
            })
        except Exception as e:
            print(f"    지수 RS {label} 실패: {e}")

    payload = {
        'asOf': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'baseDate': base_iso,
        'algo': _RS_ALGO_VERSION,
        'method': '기간별 백분위의 IBD 가중 평균 (3M 40% + 6M/9M/12M 각 20%) · 백분위 1~99',
        'universe': len(base_raw),
        'minCapBase': _RS_MIN_CAP_BASE,
        'rsBreaks': [round(sorted_base[int(round(i / 98 * (len(sorted_base) - 1)))], 4)
                     for i in range(99)] if len(sorted_base) > 1 else [],
        'rs1mBreaks': [round(sorted_1m[int(round(i / 98 * (len(sorted_1m) - 1)))], 4)
                       for i in range(99)] if len(sorted_1m) > 1 else [],
        'stocks': stocks,
        'sectors': sectors,
        'indices': indices,
        'count': len(stocks),
    }
    _KR_RS_CACHE['ts'] = now
    _KR_RS_CACHE['data'] = payload
    _save_rs_disk_cache(payload)
    print(f"  RS 완료: {len(stocks)}종목 / {len(sectors)}섹터 "
          f"(모집단 {len(base_raw)}, 우선주·스팩 {skipped} 제외)")
    _rs_sanity_report(payload)
    return payload


def _rs_sanity_report(p):
    """계산 결과가 정의와 맞는지 매번 자가 점검해 로그로 남긴다.
       RS는 백분위이므로 전체 중앙값은 반드시 50 근처여야 하고, 여기서 벗어나면
       모집단 구성이나 백분위 계산에 문제가 생긴 것이다."""
    try:
        import statistics as _s
        rs = sorted(x['rs'] for x in p['stocks'] if x.get('rs') is not None)
        if len(rs) < 20:
            return
        n = len(rs)
        q1, med, q3 = rs[n//4], _s.median(rs), rs[3*n//4]
        print("  ── RS 자가점검 ──────────────────────────────")
        ok_med = 47 <= med <= 53
        print(f"     전체 RS 중앙값 {med:.0f}  (정의상 50이어야 정상) "
              f"{'OK' if ok_med else '⚠ 이상 — 백분위 계산 점검 필요'}")
        print(f"     RS 사분위       Q1 {q1} · 중앙 {med:.0f} · Q3 {q3}  "
              f"(대략 25/50/75여야 정상)")
        for mk in ('KOSPI', 'KOSDAQ'):
            v = [x['rs'] for x in p['stocks'] if x.get('market') == mk and x.get('rs') is not None]
            if v:
                print(f"     {mk:7s} 종목 {len(v):4d}개 · RS 중앙값 {_s.median(v):.0f}")
        for i in p.get('indices', []):
            if i.get('rs') is None or i.get('rsIdx') is None:
                continue
            gap = i['rsIdx'] - i['rs']
            tone = ('대형주 쏠림 큼' if gap >= 20 else
                    '대형주 쏠림 보통' if gap >= 8 else
                    '고르게 상승' if gap > -8 else '중소형주 우위')
            print(f"     {i['name']}: 종목중앙 {i['rs']} vs 지수자체 {i['rsIdx']} "
                  f"→ 격차 {gap:+d} ({tone})")
        sec = [x['rs'] for x in p.get('sectors', []) if x.get('rs') is not None]
        if sec:
            print(f"     섹터 RS 범위    {min(sec)} ~ {max(sec)} (중앙 {_s.median(sec):.0f}) · {len(sec)}개")
        q = [x.get('quarters', 0) for x in p['stocks']]
        print(f"     12개월 이력 온전 {sum(1 for x in q if x >= 4)}종목 / "
              f"부족 {sum(1 for x in q if x < 4)}종목")
        print("  ─────────────────────────────────────────────")
    except Exception as e:
        print(f"  RS 자가점검 실패: {e}")


def _rs_scale_sectors(raw_secs):
    """섹터 간 상대 위치(rsRel)를 덧붙인다 — 시총가중 합성수익률을 섹터 집합 안에서 1~99로 펼친 값.
       주의: 기본 표시용이 아니다. 한 섹터가 극단적으로 강하면 min-max 범위가 늘어나
       나머지 섹터가 전부 아래로 눌린다(반도체 하나에 15개 섹터가 눌리는 현상).
       기본 표시는 소속 종목 RS의 중앙값(rs)을 쓰고 이 값은 툴팁 참고용."""
    out = []
    if not raw_secs:
        return out
    rets = [s['ret'] for s in raw_secs]
    lo, hi = min(rets), max(rets)
    for s in raw_secs:
        rel = 50 if hi - lo < 1e-9 else int(1 + round((s['ret'] - lo) / (hi - lo) * 98))
        out.append({**s, 'rsRel': rel})
    out.sort(key=lambda x: -(x['rs'] or 0))
    return out


def _rs_round(v, nd=2):
    return None if v is None else round(v, nd)


# ===== HTTP 서버 =====

# ===== 화면 데이터(포트폴리오·밸류에이션·투자 노트) 파일 저장 =====
# 화면에서 고친 내용은 브라우저 저장소(localStorage)에 들어가는데, 그대로면 다른 PC·브라우저에서는
# HTML에 박힌 초기 데이터로 보인다. → 대시보드 폴더의 user_state.json 에 함께 저장하고,
# 페이지를 열 때 이 파일 내용을 HTML에 실어 보내 브라우저 저장소를 맞춘다.
_STATE_FILE = os.path.join(_SCRIPT_DIR, 'user_state.json')
_STATE_BACKUP_DIR = os.path.join(_SCRIPT_DIR, 'user_state_backups')
_STATE_LOCK = threading.Lock()
_STATE_MAX_BYTES = 30 * 1024 * 1024
_STATE_KEEP_BACKUPS = 40


def _state_load():
    try:
        with open(_STATE_FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get('keys'), dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"  화면 데이터 파일 읽기 실패 ({e}) — 백업 폴더 확인")
        return {}


def _state_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _state_backup(data, tag):
    """user_state_backups/<tag>_YYYYmmdd-HHMMSS.json 저장, 최근 40개만 유지"""
    try:
        os.makedirs(_STATE_BACKUP_DIR, exist_ok=True)
        name = f"{tag}_{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
        _state_write(os.path.join(_STATE_BACKUP_DIR, name), data)
        files = sorted((f for f in os.listdir(_STATE_BACKUP_DIR) if f.endswith('.json')),
                       key=lambda f: os.path.getmtime(os.path.join(_STATE_BACKUP_DIR, f)))
        for f in files[:-_STATE_KEEP_BACKUPS]:
            os.remove(os.path.join(_STATE_BACKUP_DIR, f))
        return name
    except Exception as e:
        print(f"  화면 데이터 백업 실패: {e}")
        return None


def _state_valid_keys(keys):
    return isinstance(keys, dict) and all(isinstance(k, str) and isinstance(v, str)
                                          for k, v in keys.items())


def _state_save(body):
    """브라우저가 보낸 저장 요청. 반환 (HTTP 상태, 응답)
       baseSavedAt: 그 브라우저가 마지막으로 맞춘 파일 시각 — 파일이 그보다 새로우면
       (다른 PC·다른 창이 먼저 저장) 덮어쓰지 않고 409로 알린다(force면 덮어씀)."""
    keys = body.get('keys')
    if not _state_valid_keys(keys):
        return 400, {'error': 'bad keys'}
    with _STATE_LOCK:
        cur = _state_load()
        cur_at = float(cur.get('savedAt') or 0)
        base = float(body.get('baseSavedAt') or 0)
        if cur_at and base < cur_at and not body.get('force'):
            return 409, {'error': 'conflict', 'savedAt': cur_at, 'savedBy': cur.get('savedBy')}
        if cur:
            today = datetime.date.today().strftime('%Y%m%d')
            have_today = os.path.isdir(_STATE_BACKUP_DIR) and any(
                f.startswith(f'daily_{today}') for f in os.listdir(_STATE_BACKUP_DIR))
            if not have_today:
                _state_backup(cur, 'daily')        # 하루 첫 저장 전 상태를 남김
            if body.get('force'):
                _state_backup(cur, 'before_overwrite')
        new = {'savedAt': float(body.get('savedAt') or time.time() * 1000),
               'savedBy': f"{socket.gethostname()} / {str(body.get('client', ''))[:20]}",
               'keys': keys}
        _state_write(_STATE_FILE, new)
    return 200, {'ok': True, 'savedAt': new['savedAt']}


def _dashboard_html_with_state(path):
    """대시보드 HTML에 파일의 화면 데이터를 실어 보낸다 (<!--SERVER_STATE--> 자리)"""
    with open(path, 'r', encoding='utf-8') as f:
        html = f.read()
    state = json.dumps(_state_load(), ensure_ascii=False)
    state = state.replace('</', '<\\/').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
    return html.replace('<!--SERVER_STATE-->',
                        f'<script>window.__SERVER_STATE__ = {state};</script>', 1)


def _q_force(params):
    return params.get('force', ['0'])[0] in ('1', 'true', 'yes')


def _q_tickers(params):
    return [t.strip() for t in params.get('tickers', [''])[0].split(',') if t.strip()]


_YTD_BASE_CACHE = {}   # {(ticker, year): close}
_FNG_CACHE = {'ts': 0, 'data': None}

# ===== 밸류에이션 (지수 PER/PBR · 종목 컨센서스 EPS) =====
VAL_HISTORY_URL = 'https://ghostresearch-kr.github.io/dashboard/data/valuation-history.json'
_VAL_CACHE = {}                     # {key: (ts, data)}
_VAL_TTL = 6 * 3600
_BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
               'Chrome/124.0 Safari/537.36')
_NO_CONSENSUS = {'SPCX', 'ANT'}     # 비상장·동명 티커


def _http_json(url, headers=None, timeout=20):
    h = {'User-Agent': _BROWSER_UA, 'Accept': 'application/json, text/plain, */*'}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def _num(v):
    """'6.00배' · '45,487원' · '1,116조 546억' 같은 표기를 숫자로 (없으면 None)"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).replace(',', '').replace('배', '').replace('원', '').replace('%', '').strip()
    try:
        return float(t)
    except ValueError:
        return None


def _cal_year(fiscal_end_year, fiscal_end_month):
    """회계연도를 달력 연도로 (1~5월 결산은 전년도 실적으로 본다: NVDA 2028.01 결산 → 2027)"""
    return fiscal_end_year - 1 if fiscal_end_month <= 5 else fiscal_end_year


def _val_base_year():
    """표의 첫 연도. 1~3월은 아직 전년도 실적 발표 전이라 전년도부터 보여 준다"""
    d = datetime.date.today()
    return d.year - 1 if d.month <= 3 else d.year


_FX_CACHE = {}


def _fx_rate(src, dst):
    """src 통화 1단위 = dst 몇 단위"""
    if not src or not dst or src == dst:
        return 1.0
    if dst == 'GBp':                      # 런던 상장사 주가는 펜스
        return _fx_rate(src, 'GBP') * 100
    if src == 'GBp':
        return _fx_rate('GBP', dst) / 100
    if dst == 'USD' and src in ('KRW', 'TWD', 'JPY', 'CNY', 'DKK', 'HKD'):
        return 1 / _fx_rate('USD', src)   # 값이 작은 통화는 야후가 소수점을 잘라 줘서 거꾸로 계산
    if (src, dst) not in _FX_CACHE:
        j = yahoo.fetch(f'https://query1.finance.yahoo.com/v8/finance/chart/{src}{dst}=X?range=5d&interval=1d')
        _FX_CACHE[(src, dst)] = float(j['chart']['result'][0]['meta']['regularMarketPrice'])
    return _FX_CACHE[(src, dst)]


def _eps_from_yahoo(r, fx=_fx_rate):
    """quoteSummary 결과 → {'2026': {...}, ...}. EPS는 주가 통화로 환산"""
    raw = lambda d, k: ((d or {}).get(k) or {}).get('raw')
    tr = {x.get('period'): x for x in (r.get('earningsTrend') or {}).get('trend', [])}
    t0, t1 = tr.get('0y') or {}, tr.get('+1y') or {}
    e0, e1 = t0.get('earningsEstimate') or {}, t1.get('earningsEstimate') or {}
    if not t0.get('endDate') or raw(e0, 'avg') is None:
        return {}
    y, mon = int(t0['endDate'][:4]), int(t0['endDate'][5:7])
    done = [(h.get('quarter') or {}).get('fmt') or '' for h in (r.get('earningsHistory') or {}).get('history', [])
            if raw(h, 'epsActual') is not None]
    if done and max(done)[:7] >= t0['endDate'][:7]:
        y += 1                            # 결산 실적이 나온 직후: 값은 다음 회계연도인데 날짜만 지난해로 남아 있음
    k = fx(e0.get('earningsCurrency'), (r.get('price') or {}).get('currency'))
    n0, n1 = int(raw(e0, 'numberOfAnalysts') or 0), int(raw(e1, 'numberOfAnalysts') or 0)
    cur, ya = raw(e0, 'avg'), raw(e1, 'yearAgoEps')
    if ya is not None and n1 > n0 and abs(ya - cur) > 0.15 * abs(cur):
        cur = ya                          # 올해 값만 기준(GAAP·조정)이 다른 종목은 내년 추정치와 같은 기준으로
    out = {}

    def put(fy, eps, n, act=0):
        if eps is not None:
            out[str(_cal_year(fy, mon))] = {'eps': round(float(eps) * k, 4), 'n': n, 'fe': f'{fy}-{mon:02d}', 'src': 'Yahoo'}
            if act:
                out[str(_cal_year(fy, mon))]['act'] = 1
    put(y - 1, raw(e0, 'yearAgoEps'), 0, 1)
    put(y, cur, n0)
    put(y + 1, raw(e1, 'avg'), n1)
    return out


def _eps_yahoo(sym):
    global yahoo
    if yahoo is None:
        yahoo = YahooSession()
    j = yahoo.fetch(f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(sym)}'
                    f'?modules=earningsTrend,earningsHistory,price')
    return _eps_from_yahoo(((j.get('quoteSummary') or {}).get('result') or [{}])[0])


# 방산 밸류에이션 비교 (한화에어로스페이스 화면)
DEFENSE_PEERS = [('012450.KS', '한화에어로', 'KR'), ('079550.KS', 'LIG D&A', 'KR'), ('064350.KS', '현대로템', 'KR'),
                 ('047810.KS', '한국항공우주', 'KR'), ('LMT', '록히드마틴', 'US'), ('RTX', 'RTX', 'US'),
                 ('NOC', '노스롭그루먼', 'US'), ('GD', '제너럴다이내믹스', 'US'), ('LHX', 'L3해리스', 'US'),
                 ('RHM.DE', '라인메탈', 'EU'), ('BA.L', 'BAE시스템스', 'EU'), ('HO.PA', '탈레스', 'EU'),
                 ('LDO.MI', '레오나르도', 'EU')]


def fetch_defense_valuation():
    """한국·미국·유럽 방산 13개사의 주가·시총($)·연도별 컨센서스 EPS와 PER (모두 Yahoo)"""
    def one(p):
        j = yahoo.fetch(f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(p[0])}'
                        f'?modules=earningsTrend,earningsHistory,price')
        r = ((j.get('quoteSummary') or {}).get('result') or [{}])[0]
        pr = r.get('price') or {}
        px, cap = (pr.get('regularMarketPrice') or {}).get('raw'), (pr.get('marketCap') or {}).get('raw')
        eps = _eps_from_yahoo(r)
        if not px or not eps:
            return None
        cur = pr.get('currency')
        # 시총은 런던 종목도 파운드로 온다
        return {'t': p[0], 'name': p[1], 'rg': p[2], 'px': px, 'cur': cur,
                'cap': round(cap * _fx_rate('GBP' if cur == 'GBp' else cur, 'USD') / 1e9, 2) if cap else None,
                'eps': {y: {'eps': e['eps'], 'n': e['n'], 'per': round(px / e['eps'], 2) if e['eps'] > 0 else None}
                        for y, e in eps.items()}}
    res = _parallel(one, DEFENSE_PEERS, 4, 90)
    return {'asOf': datetime.datetime.now().isoformat(timespec='minutes'), 'peers': [v for v in res.values() if v]}


# 라면 밸류에이션 비교 (삼양식품 화면)
RAMEN_PEERS = [('003230.KS', '삼양식품', 'KR'), ('2875.T', '도요스이산', 'JP'), ('2897.T', '닛신', 'JP')]


def _to_dec(eps):
    """3월 결산 연도별 EPS → 12월 기준: 해당 연도 1~3월분(직전 회계연도의 1/4) + 4~12월분(이번 회계연도의 3/4)"""
    out = {}
    for y, e in eps.items():
        b = eps.get(str(int(y) - 1))
        if b:
            out[y] = {'eps': round(b['eps'] * .25 + e['eps'] * .75, 4), 'n': e['n']}
    return out


_JP_EPS = {'2875.T': {'2026-03': 713.27}, '2897.T': {'2026-03': 157.33}}   # 결산단신 공시값


def _annual_eps(sym):
    """결산이 끝난 회계연도의 실제 EPS {'2026-03': 157.33, ...}. 추정치 쪽 '작년 EPS'는 틀린 값이 섞여 있어(닛신 235엔) 쓰지 않고,
    공시값이 없으면 지배주주 순이익 ÷ 기초·기말 평균 주식 수(자기주식 제외)로 계산 — 공시값과 1% 안쪽으로 맞음"""
    now = int(time.time())
    j = yahoo.fetch(f'https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{urllib.parse.quote(sym)}'
                    f'?type=annualNetIncomeCommonStockholders,annualOrdinarySharesNumber&period1={now - 5 * 365 * 86400}&period2={now}')
    d = {}
    for x in (j.get('timeseries') or {}).get('result') or []:
        k = x['meta']['type'][0]
        d[k] = {a['asOfDate'][:7]: (a.get('reportedValue') or {}).get('raw') for a in x.get(k) or [] if a}
    ni, sh, out = d.get('annualNetIncomeCommonStockholders') or {}, d.get('annualOrdinarySharesNumber') or {}, {}
    for m, v in ni.items():
        a, b = sh.get(f'{int(m[:4]) - 1}{m[4:]}'), sh.get(m)
        if v is not None and b:
            out[m] = round(v / ((a + b) / 2 if a else b), 2)
    return {**out, **_JP_EPS.get(sym, {})}


def fetch_ramen_valuation(kr=None):
    """삼양식품·도요스이산·닛신의 주가·시총(조원)·12월 기준 PER·EV/EBITDA·PBR·ROE (Yahoo)
    kr: 밸류에이션 탭의 삼양식품 값(FnGuide 컨센서스 EPS, PBR)이 있으면 그것을 쓴다"""
    kr = kr or {}
    global yahoo
    if yahoo is None:
        yahoo = YahooSession()

    def one(p):
        j = yahoo.fetch(f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(p[0])}'
                        f'?modules=earningsTrend,earningsHistory,price,defaultKeyStatistics,financialData')
        r = ((j.get('quoteSummary') or {}).get('result') or [{}])[0]
        g = lambda m, k: ((r.get(m) or {}).get(k) or {}).get('raw')
        px, cap, cur = g('price', 'regularMarketPrice'), g('price', 'marketCap'), (r.get('price') or {}).get('currency')
        fy = _eps_from_yahoo(r)
        if p[2] == 'JP':
            act = _annual_eps(p[0])
            for y in [y for y, e in fy.items() if e.get('act')]:
                if act.get(fy[y]['fe']):
                    fy[y]['eps'] = act[fy[y]['fe']]
                else:
                    del fy[y]                 # 확인된 실적이 없으면 쓰지 않는다
            eps = _to_dec(fy)
        else:
            eps = {y: {'eps': e['eps'], 'n': e['n']} for y, e in (kr.get('eps') or fy).items()}
        if not px or not eps:
            return None
        bps, roe, evx = g('defaultKeyStatistics', 'bookValue'), g('financialData', 'returnOnEquity'), g('defaultKeyStatistics', 'enterpriseToEbitda')
        print('   ', p[1], {'px': px, 'bps': bps, 'fy': {e['fe']: (e['eps'], e['n']) for e in fy.values()}})
        return {'t': p[0], 'name': p[1], 'rg': p[2], 'px': px, 'cur': cur,
                'cap': round(cap * _fx_rate(cur, 'KRW') / 1e12, 2) if cap else None,
                'eveb': round(evx, 2) if evx and evx > 0 else None,
                'pbr': round(px / bps, 2) if bps and bps > 0 else kr.get('pbr') if p[2] == 'KR' else None,
                'roe': round(roe * 100, 1) if roe is not None else None,
                'eps': {y: {**e, 'per': round(px / e['eps'], 2) if e['eps'] > 0 else None} for y, e in eps.items()}}
    res = _parallel(one, RAMEN_PEERS, 3, 60)
    return {'asOf': datetime.datetime.now().isoformat(timespec='minutes'), 'peers': [v for v in res.values() if v]}


def _naver_stock(code):
    j = _http_json(f'https://m.stock.naver.com/api/stock/{code}/integration')
    info = {i.get('code'): i.get('value') for i in (j.get('totalInfos') or [])}
    return {'per': _num(info.get('per')), 'fper': _num(info.get('cnsPer')), 'pbr': _num(info.get('pbr')),
            'feps': _num(info.get('cnsEps')), 'eps': _num(info.get('eps')), 'bps': _num(info.get('bps'))}


def _stock_consensus(t):
    """종목 하나의 연도별 컨센서스 EPS {'2026': {...}, '2027': {...}, ...}"""
    if t.upper() in _NO_CONSENSUS:
        return None
    eps = {}
    kr = re.fullmatch(r'(\d{6})\.(KS|KQ)', t, re.I)
    try:
        eps = _eps_yahoo(t)
    except Exception as e:
        print(f'    {t} 추정치 실패: {e}')
    if kr and _FNGUIDE_OK:
        try:
            with _FNG_LOCK:
                fg = fetch_fnguide_consensus(kr.group(1))
                time.sleep(0.6)
            if fg:
                for y, d in fg.items():
                    eps[y] = d
        except Exception:
            pass
    out = {'eps': eps}
    if kr:
        try:
            nv = _naver_stock(kr.group(1))
            out.update(pbr=nv['pbr'], per=nv['per'])
            y = str(_val_base_year())
            if y not in eps and nv['feps']:        # 야후에 없으면 네이버 올해 추정치로 보완
                eps[y] = {'eps': nv['feps'], 'n': 0, 'fe': f'{y}-12', 'src': 'Naver'}
        except Exception:
            pass
    return out


def _kr_index_val(market, top=100):
    """코스피/코스닥 시총 상위 종목 합산 PER·선행PER·PBR (흑자·추정치 있는 종목 기준)"""
    codes = []
    for page in (1, 2):
        j = _http_json(f'https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=50')
        for st in j.get('stocks') or []:
            code = st.get('itemCode', '')
            if st.get('stockEndType') == 'stock' and code.endswith('0'):
                codes.append((code, _num(st.get('marketValue')) or 0))
        if len(codes) >= top:
            break
    codes = codes[:top]
    info = _parallel(lambda c: _naver_stock(c[0]), codes, 8, 120)
    cap_all = sum(c for _, c in codes)
    agg = {'per': [0.0, 0.0], 'fper': [0.0, 0.0], 'pbr': [0.0, 0.0]}
    for (code, cap), key in ((c, c) for c in codes):
        d = info.get(key) or {}
        for k in agg:
            v = d.get(k)
            if v and v > 0 and cap > 0:
                agg[k][0] += cap           # 시가총액
                agg[k][1] += cap / v       # 이익(또는 자본)
    res = {k: (round(a / b, 2) if b else None) for k, (a, b) in agg.items()}
    res.update(n=len(codes), basis=f'시총 상위 {len(codes)}종목 합산',
               covPer=round(agg['per'][0] / cap_all * 100, 1) if cap_all else None)
    return res


def _us_index_val(etf):
    global yahoo
    if yahoo is None:
        yahoo = YahooSession()
    j = yahoo.fetch(f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{etf}?modules=summaryDetail,topHoldings')
    r = ((j.get('quoteSummary') or {}).get('result') or [{}])[0]
    pe = ((r.get('summaryDetail') or {}).get('trailingPE') or {}).get('raw')
    eh = (r.get('topHoldings') or {}).get('equityHoldings') or {}
    bp = (eh.get('priceToBook') or {}).get('raw')
    return {'per': round(pe, 2) if pe else None, 'fper': None,
            'pbr': round(1 / bp, 2) if bp else None, 'basis': f'{etf} 기준'}


def fetch_valuation(tickers, force=False):
    key = ','.join(sorted(tickers))
    hit = _VAL_CACHE.get(key)
    if hit and not force and time.time() - hit[0] < _VAL_TTL:
        return hit[1]
    idx = {}
    for name, fn in (('KOSPI', lambda: _kr_index_val('KOSPI')), ('KOSDAQ', lambda: _kr_index_val('KOSDAQ')),
                     ('S&P500', lambda: _us_index_val('SPY')), ('NASDAQ', lambda: _us_index_val('QQQ'))):
        try:
            idx[name] = fn()
        except Exception as e:
            print(f"  밸류에이션 {name} 실패: {e}")
    idx.get('NASDAQ', {}).update(basis='QQQ(나스닥100) 기준') if idx.get('NASDAQ') else None
    stocks = _parallel(_stock_consensus, tickers, 6, 240) if tickers else {}
    data = {'asOf': datetime.datetime.now().isoformat(timespec='minutes'), 'indices': idx,
            'stocks': {t: v for t, v in stocks.items() if v}}
    _VAL_CACHE[key] = (time.time(), data)
    return data


def fetch_fear_greed(force=False):
    """CNN Fear & Greed Index (0~100) 현재값·비교값·최근 1년 일별 시계열. 30분 캐시."""
    if not force and _FNG_CACHE['data'] and time.time() - _FNG_CACHE['ts'] < 1800:
        return _FNG_CACHE['data']
    start = (datetime.date.today() - datetime.timedelta(days=400)).isoformat()
    url = f'https://production.dataviz.cnn.io/index/fearandgreed/graphdata/{start}'
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                      'Chrome/124.0 Safari/537.36',
        'Accept': 'application/json, text/plain, */*',
        'Referer': 'https://edition.cnn.com/markets/fear-and-greed',
        'Origin': 'https://edition.cnn.com'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode('utf-8'))
    except Exception as e:
        print(f"  공포·탐욕 조회 실패: {e}")
        return _FNG_CACHE['data'] or {}
    fg = j.get('fear_and_greed') or {}
    if fg.get('score') is None:
        return _FNG_CACHE['data'] or {}
    by_day = {}
    for pt in ((j.get('fear_and_greed_historical') or {}).get('data') or []):
        try:
            d = datetime.datetime.fromtimestamp(pt['x'] / 1000, datetime.timezone.utc).date().isoformat()
            by_day[d] = round(float(pt['y']), 1)
        except Exception:
            continue
    ts = fg.get('timestamp') or ''
    data = {
        'score': round(float(fg['score']), 1),
        'rating': fg.get('rating', ''),
        'date': str(ts)[:10] if ts else (max(by_day) if by_day else ''),
        'prev': {k: (round(float(fg[f]), 1) if fg.get(f) is not None else None)
                 for k, f in (('close', 'previous_close'), ('week', 'previous_1_week'),
                              ('month', 'previous_1_month'), ('year', 'previous_1_year'))},
        'series': [{'date': d, 'value': v} for d, v in sorted(by_day.items())],
        'source': 'CNN Fear & Greed Index',
    }
    _FNG_CACHE.update(ts=time.time(), data=data)
    return data


def _ytd_base_close(ticker):
    """작년 마지막 거래일 종가 (YTD 계산 기준). Yahoo 일봉 → 국내 종목은 네이버 fchart 보조."""
    year = datetime.date.today().year
    key = (ticker, year)
    if key in _YTD_BASE_CACHE:
        return _YTD_BASE_CACHE[key]
    cutoff = f'{year}-01-01'
    base = None
    try:
        p1 = int(datetime.datetime(year - 1, 12, 10, tzinfo=datetime.timezone.utc).timestamp())
        p2 = int(datetime.datetime(year, 1, 10, tzinfo=datetime.timezone.utc).timestamp())
        url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}'
               f'?period1={p1}&period2={p2}&interval=1d')
        data = yahoo.fetch(url)
        res = data['chart']['result'][0]
        ts = res.get('timestamp', []) or []
        cl = res['indicators']['quote'][0].get('close', []) or []
        for t, c in zip(ts, cl):
            if c is None:
                continue
            d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).date().isoformat()
            if d < cutoff:
                base = float(c)
    except Exception:
        pass
    if not base and re.fullmatch(r'\d{6}\.(KS|KQ)', ticker, re.I):
        try:
            closes = _rs_naver_fchart_closes(ticker[:6], count=300)
            prev = [v for d, v in sorted(closes.items()) if d < cutoff]
            base = prev[-1] if prev else None
        except Exception:
            pass
    if base:
        _YTD_BASE_CACHE[key] = round(base, 4)
        return _YTD_BASE_CACHE[key]
    return None


def _parallel(fn, items, workers, timeout):
    """items 각각에 fn을 병렬 실행 → {item: 결과 또는 None} (입력 순서 유지)"""
    out = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fn, it): it for it in items}
        for fut, it in futs.items():
            try:
                out[it] = fut.result(timeout=timeout)
            except Exception as e:
                print(f"    {it}: 에러 ({e})")
                out[it] = None
    return out


# 한국 시장 데이터 API: 경로 → (로그 이름, 수집 함수, 실패 시 빈 응답 모양)
_KR_ENDPOINTS = {
    '/api/kr-market': ('KR 시장지표', lambda f: fetch_kr_market_indicators(force=f),
                       {'asOf': '', 'unit': '억원', 'series': []}),
    '/api/kr-foreign': ('외국인보유', lambda f: fetch_kr_foreign_ownership(force=f),
                        {'asOf': '', 'kospi': [], 'kosdaq': []}),
    '/api/kr-investor': ('매매동향', lambda f: fetch_kr_investor_trend(force=f),
                         {'asOf': '', 'unit': '억원', 'kospi': [], 'kosdaq': []}),
    '/api/kr-heatmap': ('KR 히트맵', lambda f: fetch_kr_heatmap(force=f),
                        {'asOf': '', 'stocks': [], 'sectors': [], 'count': 0}),
    '/api/kr-rs': ('RS', lambda f: fetch_kr_rs(force=f),
                   {'asOf': '', 'baseDate': '', 'stocks': [], 'sectors': [],
                    'indices': [], 'count': 0}),
}


class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        if '/api/' in str(args[0]):
            print(f"  API: {args[0]}")

    def end_headers(self):
        # HTML 등 정적 파일의 브라우저 캐시 방지 (수정 후 구버전 페이지가 뜨는 문제 예방)
        if not self.path.startswith('/api/'):
            self.send_header('Cache-Control', 'no-cache, must-revalidate')
        super().end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query)

        if path in _KR_ENDPOINTS:
            name, fn, empty = _KR_ENDPOINTS[path]
            force = _q_force(params)
            if force:
                print(f"  {name}: 강제 재조회 요청")
            try:
                self._json_response(fn(force))
            except Exception as e:
                print(f"  {name} 에러: {e}")
                self._json_response(dict(empty, error=str(e)))
            return

        handler = {
            '/api/prices': self._api_prices,
            '/api/shares': self._api_shares,
            '/api/top20': self._api_top20,
            '/api/indices': self._api_indices,
            '/api/fx': self._api_fx,
            '/api/version': self._api_version,
            '/api/history': self._api_history,
            '/api/ytd-base': self._api_ytd_base,
            '/api/fear-greed': self._api_fear_greed,
            '/api/valuation': self._api_valuation,
            '/api/valuation-history': self._api_valuation_history,
            '/api/state': lambda params: self._json_response(_state_load()),
        }.get(path)
        if handler:
            handler(params)
            return

        if path in ('/', '', '/investment-dashboard.html', '/investment-dashboard.html.html'):
            # 파일명이 investment-dashboard.html.html 로 저장된 경우도 지원
            base_dir = os.path.dirname(os.path.abspath(__file__))
            for c in ('investment-dashboard.html', 'investment-dashboard.html.html'):
                fp = os.path.join(base_dir, c)
                if os.path.exists(fp):
                    return self._send_html(_dashboard_html_with_state(fp))
        super().do_GET()

    def _send_html(self, html):
        try:
            body = html.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > _STATE_MAX_BYTES:
            return self._json_response({'error': 'bad length'}, 400)
        try:
            body = json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception:
            return self._json_response({'error': 'bad json'}, 400)
        if path == '/api/state':
            status, resp = _state_save(body)
            if status == 200:
                print(f"  화면 데이터 저장 → user_state.json ({len(body.get('keys') or {})}개 항목)")
            elif status == 409:
                print("  화면 데이터 저장 보류: 파일이 더 최신 (다른 PC·창에서 저장됨)")
            return self._json_response(resp, status)
        if path == '/api/state/backup':
            keys = body.get('keys')
            if not _state_valid_keys(keys):
                return self._json_response({'error': 'bad keys'}, 400)
            name = _state_backup({'savedAt': body.get('savedAt'), 'keys': keys},
                                 'browser_before_restore')
            print(f"  파일 내용으로 맞추기 전 브라우저 데이터 백업 → user_state_backups/{name}")
            return self._json_response({'ok': True, 'file': name})
        self._json_response({'error': 'not found'}, 404)

    # ----- 개별 API -----
    def _api_prices(self, params):
        results = _parallel(fetch_price_detail, _q_tickers(params), 8, 30)
        for t, d in results.items():
            print(f"  시세 {t}: {d['price']:,.0f} ({d['dayChange']:+.2f}%)" if d
                  else f"  시세 {t}: 실패")
        self._json_response(results)

    def _api_shares(self, params):
        tickers = _q_tickers(params)
        force = _q_force(params)
        if force:
            for t in tickers:          # 요청된 티커들의 캐시만 초기화
                _SHARES_CACHE.pop(t, None)
            print(f"  발행주식수 강제 재조회: {len(tickers)}개 (캐시 우회)")
        else:
            print(f"  발행주식수 조회: {len(tickers)}개")
        results = _parallel(lambda t: fetch_shares_outstanding(t, not force),
                            tickers, 6, 90)
        for t, shares in results.items():
            src = _SHARES_CACHE.get(t + '__src', '?')
            print(f"    {t}: {shares:,}주 [{src}]" if shares
                  else f"    {t}: 조회 실패 (pykrx/naver/yahoo 모두 실패)")
        self._json_response(results)

    def _api_top20(self, params):
        print("  Top 20 조회 시작...")
        try:
            self._json_response(fetch_top_companies())
        except Exception as e:
            print(f"  Top 20 에러: {e}")
            self._json_response([])

    def _api_indices(self, params):
        try:
            self._json_response(fetch_index_ytd())
        except Exception as e:
            print(f"  지수 에러: {e}")
            self._json_response({})

    def _api_fx(self, params):
        rate = fetch_exchange_rate()
        print(f"  환율: {rate:,.2f}")
        self._json_response({'rate': rate})

    def _api_history(self, params):
        """종가 이력 (수급 대시보드 차트 팝업용). ?ticker=^KS11|GOOG|012450.KS|KRW=X&years=1~5
           Yahoo 일봉 → 국내 종목은 실패 시 네이버 fchart로 대체."""
        t = (params.get('ticker', [''])[0] or '').strip()
        try:
            years = min(max(int(params.get('years', ['3'])[0] or 3), 1), 5)
        except ValueError:
            years = 3
        if not re.fullmatch(r'[\w.^=\-]{1,20}', t):
            return self._json_response({'error': 'bad ticker'}, 400)
        hist = _fetch_yahoo_index_history(t, years=years)
        src = 'Yahoo Finance'
        if len(hist) < 20 and re.fullmatch(r'\d{6}\.(KS|KQ)', t, re.I):
            try:
                hist = _rs_naver_fchart_closes(t[:6], count=260 * years)
                src = '네이버 금융'
            except Exception:
                pass
        if t.startswith('^') or re.fullmatch(r'\d{6}\.(KS|KQ)', t, re.I):
            hist = {d: v for d, v in hist.items() if _is_krx_trading_day(d)} if t in ('^KS11', '^KQ11') or t[:1].isdigit() else hist
        series = [{'date': d, 'close': round(v, 4)} for d, v in sorted(hist.items())]
        print(f"  이력 {t}: {len(series)}일 [{src}]")
        self._json_response({'ticker': t, 'source': src, 'series': series})

    def _api_valuation(self, params):
        tickers = [t for t in _q_tickers(params) if re.fullmatch(r'[\w.^=\-]{1,20}', t)]
        d = fetch_valuation(tickers, force=_q_force(params))
        print(f"  밸류에이션: 지수 {len(d.get('indices') or {})}개 · 종목 {len(d.get('stocks') or {})}개")
        self._json_response(d)

    def _api_valuation_history(self, params):
        # 기록은 공개 사이트(GitHub)가 매일 쌓는다 → PC 대시보드도 같은 기록을 읽는다
        try:
            req = urllib.request.Request(VAL_HISTORY_URL, headers={'User-Agent': 'ghostresearch-dashboard'})
            with urllib.request.urlopen(req, timeout=15) as r:
                self._json_response(json.loads(r.read().decode('utf-8')))
        except Exception as e:
            print(f"  밸류에이션 기록 조회 실패: {e}")
            self._json_response({})

    def _api_fear_greed(self, params):
        d = fetch_fear_greed(force=_q_force(params))
        print(f"  공포·탐욕: {d.get('score')} ({d.get('rating')})" if d else "  공포·탐욕: 조회 실패")
        self._json_response(d or {})

    def _api_ytd_base(self, params):
        """올해 수익률 기준가 = 작년 마지막 거래일 종가. ?tickers=GOOG,012450.KS,9992.HK
           연중에는 바뀌지 않으므로 해(year)별로 메모리 캐시."""
        tickers = [t for t in _q_tickers(params) if re.fullmatch(r'[\w.^=\-]{1,20}', t)]
        results = _parallel(_ytd_base_close, tickers, 8, 40)
        ok = sum(1 for v in results.values() if v)
        print(f"  YTD 기준가: {ok}/{len(tickers)}개")
        self._json_response(results)

    def _api_version(self, params):
        self._json_response({'build': BUILD, 'pid': os.getpid(),
                             'file': os.path.abspath(__file__), 'started': _STARTED_AT})

    def _json_response(self, data, status=200):
        # 브라우저가 응답 도중 탭을 닫거나 재요청하면 소켓이 끊긴다 → 정상 상황이라 무시
        try:
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()


def rs_selftest():
    """`python start-dashboard.py --test-rs` — RS가 쓰는 데이터 소스만 빠르게 점검.
       서버를 띄우지 않고 어디가 막혔는지 한 번에 확인할 수 있다."""
    print("\n=== RS 데이터 소스 점검 ===\n")
    ok = True

    print("1) Yahoo 지수 (거래일 캘린더) ^KS11 / ^KQ11")
    for sym in ('^KS11', '^KQ11'):
        try:
            h = _fetch_yahoo_index_history(sym, years=2)
            if len(h) >= 200:
                last = max(h)
                print(f"   [OK]   {sym}: {len(h)}일 (최신 {last} = {h[last]:,.2f})")
            else:
                ok = False
                print(f"   [FAIL] {sym}: {len(h)}일뿐 — 200일 이상 필요")
        except Exception as e:
            ok = False
            print(f"   [FAIL] {sym}: {e}")

    print("\n2) 네이버 종목 시계열 (siseJson) — 주 소스")
    end = datetime.date.today().strftime('%Y%m%d')
    start = (datetime.date.today() - datetime.timedelta(days=420)).strftime('%Y%m%d')
    naver_ok = 0
    for code in ('005930', '000660', '012450'):
        try:
            s = _rs_naver_closes(code, start, end)
            if len(s) >= 200:
                naver_ok += 1
                last = max(s)
                print(f"   [OK]   {code}: {len(s)}일 (최신 {last} = {s[last]:,.0f}원)")
            else:
                print(f"   [WARN] {code}: {len(s)}일뿐")
        except Exception as e:
            print(f"   [FAIL] {code}: {e}")
    if naver_ok == 0:
        ok = False
        print("   → 네이버가 막혔습니다. Yahoo 폴백으로도 되지만 훨씬 느립니다.")

    print("\n3) Yahoo 종목 시계열 (폴백)")
    try:
        s = _rs_yahoo_closes('005930', 'KOSPI')
        print(f"   [{'OK  ' if len(s) >= 200 else 'WARN'}] 005930.KS: {len(s)}일")
    except Exception as e:
        print(f"   [FAIL] 005930.KS: {e}")

    print("\n4) 히트맵 (종목명·섹터·시총) — 네이버 시가총액 API")
    try:
        hm = fetch_kr_heatmap()
        n = len(hm.get('stocks') or [])
        big = sum(1 for s in hm['stocks'] if (s.get('market_cap') or 0) >= _RS_UNIVERSE_MIN_CAP
                  and _rs_is_common_stock(s['code'], s.get('name'), _rs_etf_codes()))
        print(f"   [{'OK  ' if n > 1000 else 'FAIL'}] {n}종목 수집 · "
              f"RS 유니버스(시총 {_RS_UNIVERSE_MIN_CAP:,}억 이상 보통주) {big}종목")
        if n <= 1000:
            ok = False
    except Exception as e:
        ok = False
        print(f"   [FAIL] {e}")

    print("\n5) pykrx 전종목 스냅샷 (있으면 훨씬 빠름 · 없어도 무방)")
    try:
        snaps = _rs_try_pykrx_snapshots([datetime.date.today().strftime('%Y-%m-%d')])
        print(f"   [{'OK' if snaps else 'SKIP'}] " +
              ("사용 가능" if snaps else "사용 불가 → 네이버 경로로 동작 (정상)"))
    except Exception as e:
        print(f"   [SKIP] {e}")

    print("\n=== 결과: " + ("RS 수집 가능 ✅" if ok else "필수 소스가 막혀 있습니다 ❌") + " ===\n")
    return ok


def _auto_update_loop():
    """백그라운드 자동 갱신 (데몬 스레드).
    30분마다 외국인 보유 데이터 신선도를 점검하고 stale이면 증분 조회.
    서버가 켜져 있으면 19시 이후 그날 값까지 자동으로 누적된다."""
    time.sleep(20)  # 서버 기동 직후 초기화와 겹치지 않게 대기
    while True:
        try:
            print("  [자동갱신] 외국인보유 신선도 점검...")
            fetch_kr_foreign_ownership()
        except Exception as e:
            print(f"  [자동갱신] 외국인보유 갱신 실패: {e}")
        try:
            # RS 예열: 첫 수집은 종목별 시계열을 받느라 몇 분 걸리므로
            # 브라우저 요청을 기다리지 않고 백그라운드에서 미리 만들어 둔다.
            print("  [자동갱신] RS 예열...")
            fetch_kr_rs()
        except Exception as e:
            print(f"  [자동갱신] RS 예열 실패: {e}")
        time.sleep(1800)  # 30분


class _DashServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    if os.name == 'nt':
        # Windows에서 SO_REUSEADDR는 '같은 포트 중복 점유'를 허용해 버린다 → 끄고 독점 바인딩
        allow_reuse_address = False

        def server_bind(self):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET,
                                       socket.SO_EXCLUSIVEADDRUSE, 1)
            except (AttributeError, OSError):
                pass
            super().server_bind()


def _port_in_use(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=1):
            return True
    except OSError:
        return False


def _running_server_info(port):
    """이미 떠 있는 대시보드 서버의 /api/version (없거나 옛 서버면 None)"""
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/version', timeout=3) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception:
        return None


def _wait_port_free(port, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if not _port_in_use(port):
            return True
        time.sleep(0.5)
    return False


def _handle_existing_server(port):
    """포트가 이미 쓰이고 있을 때. 반환 True = 이어서 새 서버 시작, False = 종료.
       - 같은 파일을 '코드 수정 뒤에' 켠 서버면 → 브라우저만 열고 끝 (다시 켤 필요 없음)
       - 그 밖(코드가 바뀐 뒤 아직 재시작 안 한 서버 등) → Enter 한 번으로 끄고 새로 시작"""
    me = os.path.abspath(__file__)
    info = _running_server_info(port)
    same_file = bool(info) and os.path.normcase(str(info.get('file', ''))) == os.path.normcase(me)
    up_to_date = same_file and float(info.get('started') or 0) >= os.path.getmtime(me)
    url = f'http://localhost:{port}'
    if up_to_date:
        print(f"\n  ✓ 대시보드 서버가 이미 최신 코드로 실행 중입니다 (PID {info.get('pid')}).")
        print(f"    브라우저로 {url} 를 엽니다. 이 창은 곧 닫힙니다.")
        webbrowser.open(url)
        time.sleep(3)
        return False

    if info:
        why = ('코드가 바뀌기 전에 켠 서버' if same_file
               else f"다른 위치의 서버 ({info.get('file')})")
        desc = f"PID {info.get('pid')} · {why}"
    else:
        desc = '버전 정보가 없는 옛 서버이거나 다른 프로그램'
    print(f"\n  포트 {port}에 이미 서버가 떠 있습니다 ({desc}).")
    try:
        ans = input("  Enter = 그 서버를 끄고 지금 버전으로 다시 시작 / n + Enter = 그대로 두고 브라우저만 열기 : ")
    except Exception:
        ans = 'n'
    if ans.strip().lower().startswith('n'):
        webbrowser.open(url)
        return False

    pid = info.get('pid') if info else None
    if pid:
        try:
            os.kill(int(pid), signal.SIGTERM)       # Windows에서는 강제 종료(TerminateProcess)
            print(f"  기존 서버(PID {pid}) 종료 중...")
        except Exception as e:
            print(f"  기존 서버 종료 실패: {e}")
    if pid and _wait_port_free(port):
        print("  기존 서버 종료 완료 → 새로 시작합니다.")
        return True
    print(f"""
  ✖ 기존 서버를 자동으로 끄지 못했습니다. 명령 프롬프트에서:
      netstat -ano | findstr :{port}
      taskkill /PID <위에서 나온 PID 숫자> /F
    그 다음 이 파일을 다시 실행하세요.""")
    try:
        input('  Enter를 누르면 창이 닫힙니다...')
    except Exception:
        pass
    return False


def main():
    global yahoo
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    print("""
╔══════════════════════════════════════════╗
║       📊 투자 대시보드 서버 시작          ║
╚══════════════════════════════════════════╝
    """)
    print(f"  [버전] {BUILD}")
    print(f"  [파일] {os.path.abspath(__file__)}  (PID {os.getpid()})")

    # 이미 8777을 잡고 있는 서버가 있으면 새 서버가 떠도 브라우저 요청은 옛 서버로 간다
    # (Windows는 같은 포트 중복 바인딩이 허용됨) → 최신이면 브라우저만, 아니면 교체 여부 확인
    if _port_in_use(PORT) and not _handle_existing_server(PORT):
        return

    # Yahoo Finance 인증 세션 초기화
    yahoo = YahooSession()

    # 백그라운드 자동 갱신 스레드 (외국인 보유 등 일별 데이터)
    threading.Thread(target=_auto_update_loop, daemon=True).start()
    print("   자동 갱신: 30분 주기로 외국인 보유 데이터 신선도 점검")

    # ThreadingHTTPServer: 요청을 병렬 처리 — 무거운 API(top20, 히트맵)가
    # 다른 API(시세, 지수)를 블로킹하지 않음
    try:
        server = _DashServer(('', PORT), DashboardHandler)
    except OSError as e:
        print(f"\n  ✖ 포트 {PORT} 바인딩 실패: {e}")
        _handle_existing_server(PORT)
        return
    print(f"""
   http://localhost:{PORT}
   종료: Ctrl+C
    """)

    threading.Timer(1, lambda: webbrowser.open(f'http://localhost:{PORT}')).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 종료합니다.")
        server.shutdown()


# ===== 한국 증시 수급 지표 → 텔레그램 자동 전송 =====
# `python start-dashboard.py --post-supply` (작업 스케줄러가 평일 16~19시 30분마다 실행)
#   1) 금투협(KOFIA) 최신 기준일만 가볍게 확인 → 지난번 보낸 날짜와 같으면 바로 종료
#   2) 새 기준일이면 대시보드와 같은 방식으로 지표 계산
#   3) GhostResearch 브랜드 카드(세로 1080px) 이미지를 Edge 헤드리스로 캡처
#   4) 텔레그램으로 '나에게' 사진+문구 전송 (채널에는 직접 전달) → 상태 파일에 기준일 기록
# 설정·상태·이미지는 모두 supply_post 폴더에 둔다.
#   telegram_config.json : {"bot_token": "...", "chat_id": "..."}
#   state.json           : {"last_sent": "YYYY-MM-DD", ...}
# 옵션: --force (이미 보낸 기준일도 다시 전송) · --dry-run (이미지·문구만 만들고 전송 안 함)
#       --log (출력을 supply_post/post.log 에 기록 — 숨김 실행용)

SUPPLY_DIR = os.path.join(_SCRIPT_DIR, 'supply_post')
_SUPPLY_CONFIG = os.path.join(SUPPLY_DIR, 'telegram_config.json')
_SUPPLY_STATE = os.path.join(SUPPLY_DIR, 'state.json')
_SUPPLY_PA_CONFIG = os.path.join(SUPPLY_DIR, 'pythonanywhere_config.json')
_SUPPLY_LAST_CHECK = {}       # 이번 확인에서 본 금투협 최신 날짜 (PythonAnywhere 상태 파일용)
_CHARTJS_URL = 'https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js'
_SUPPLY_CARD_W = 1080     # 카드 이미지 폭 (휴대폰 세로 화면용). 캡처는 2배 해상도


def _supply_read_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8-sig') as f:
            return json.load(f)
    except Exception:
        return default


def _supply_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _supply_quick_latest():
    """금투협 증시자금 통계의 최신 날짜만 한 번 요청으로 확인 (없으면 '')"""
    end = datetime.date.today()
    rows = _kofia_request_window('STATSCU0100000060BO',
                                 end - datetime.timedelta(days=20), end, 'KOFIA확인')
    dates = [d for d, _ in (_kofia_parse_row(r) for r in rows) if d]
    return max(dates) if dates else ''


def _supply_complete_rows(series):
    """네 지표(예탁금·신용비율·코스피·코스닥 신용)가 모두 있는 날만, 날짜 오름차순"""
    return [r for r in series
            if r.get('deposit') and r.get('credit_kospi') and r.get('credit_kosdaq')
            and r.get('credit_ratio')]


def _supply_pick(series):
    """완성된 최근 두 날 (last, prev)"""
    full = _supply_complete_rows(series)
    return (full[-1], full[-2]) if len(full) >= 2 else (None, None)


def _supply_numbers(last, prev):
    def pct(k):
        return (last[k] - prev[k]) / prev[k] * 100 if prev.get(k) else 0.0
    return {
        'deposit_jo': last['deposit'] / 1e4, 'deposit_pct': pct('deposit'),
        'deposit_diff': last['deposit'] - prev['deposit'],
        'ratio': last['credit_ratio'], 'ratio_pp': last['credit_ratio'] - prev['credit_ratio'],
        'kospi_jo': last['credit_kospi'] / 1e4, 'kospi_pct': pct('credit_kospi'),
        'kosdaq_jo': last['credit_kosdaq'] / 1e4, 'kosdaq_pct': pct('credit_kosdaq'),
    }


def _supply_caption(n):
    """채널에 올리던 형식 그대로"""
    return ("한국 증시 수급 지표\n\n"
            f"투자자 예탁금 : {n['deposit_jo']:.1f}조원, {n['deposit_pct']:+.2f}%\n\n"
            f"신용 비율 : {n['ratio']:.2f}%, {n['ratio_pp']:+.2f}%p\n\n"
            f"코스피 신용잔고 : {n['kospi_jo']:.2f}조원, {n['kospi_pct']:+.2f}%\n\n"
            f"코스닥 신용잔고 : {n['kosdaq_jo']:.2f}조원, {n['kosdaq_pct']:+.2f}%")


def _supply_checks(n, payload, last):
    """채널에 올리기 전에 눈으로 볼 만한 이상 신호"""
    warn = []
    if payload.get('split_source') != 'kofia':
        warn.append('코스피/코스닥 신용잔고 분리가 금투협 기준이 아님')
    if abs(n['deposit_pct']) > 15:
        warn.append(f"예탁금 하루 변화 {n['deposit_pct']:+.1f}% (이례적)")
    for k, nm in (('kospi_pct', '코스피'), ('kosdaq_pct', '코스닥')):
        if abs(n[k]) > 8:
            warn.append(f"{nm} 신용잔고 하루 변화 {n[k]:+.1f}% (이례적)")
    if abs(n['ratio_pp']) > 3:
        warn.append(f"신용비율 하루 변화 {n['ratio_pp']:+.2f}%p (이례적)")
    if not (15 <= n['ratio'] <= 60):
        warn.append(f"신용비율 {n['ratio']:.2f}% — 평소 범위 밖")
    age = (datetime.date.today() - datetime.date.fromisoformat(last['date'])).days
    if age > 6:
        warn.append(f"기준일이 {age}일 전 데이터")
    return warn


def _chartjs_source():
    """Chart.js 본문 (supply_post에 한 번 받아 두고 재사용). 실패하면 None → CDN 태그"""
    path = os.path.join(SUPPLY_DIR, 'chart.umd.min.js')
    if not os.path.exists(path) or os.path.getsize(path) < 50000:
        try:
            req = urllib.request.Request(_CHARTJS_URL, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=20,
                                        context=ssl.create_default_context()) as r:
                body = r.read()
            if len(body) > 50000:
                os.makedirs(SUPPLY_DIR, exist_ok=True)
                with open(path, 'wb') as f:
                    f.write(body)
        except Exception as e:
            print(f"  Chart.js 내려받기 실패 ({e}) → CDN에서 직접 불러옴")
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception:
        return None


_SUPPLY_CARD_HTML = r'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>수급 지표</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
html,body{width:1080px;background:#F3F4F7;color:#0D1117;overflow:hidden;
  font-family:'Pretendard','Noto Sans KR','Malgun Gothic','Apple SD Gothic Neo','Segoe UI',sans-serif;
  -webkit-font-smoothing:antialiased}
.wrap{padding:56px;display:flex;flex-direction:column;gap:28px}
.head{display:flex;align-items:center;gap:22px}
.logo{width:92px;height:92px;border-radius:50%;background:#0D1117;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.ttl{flex:1;display:flex;flex-direction:column;gap:6px}
.ttl h1{font-size:44px;font-weight:800;letter-spacing:-0.02em;line-height:1.15}
.ttl .d{font-size:24px;color:#5B6472}
.brand{font-size:24px;letter-spacing:-0.01em;font-family:'Segoe UI','Pretendard','Malgun Gothic',sans-serif}
.brand b{font-weight:800}
.say{background:#FFF1E7;border-radius:24px;padding:24px 28px;display:flex;align-items:center;gap:20px}
.say .k{font-size:21px;font-weight:700;color:#B4470E;margin-bottom:6px}
.say p{font-size:27px;line-height:1.5}
.say b{font-weight:700}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}
.card{background:#fff;border-radius:24px;padding:26px;display:flex;flex-direction:column;gap:10px;
  box-shadow:0 1px 3px rgba(13,17,23,.08);min-width:0}
.nm{font-size:28px;font-weight:700}
.ds{font-size:21px;color:#5B6472;margin-top:4px}
.vr{display:flex;flex-direction:column;align-items:flex-start;gap:12px;margin-top:4px}
.v{font-size:58px;font-weight:800;letter-spacing:-0.02em;line-height:1;font-family:'Segoe UI','Pretendard','Malgun Gothic',sans-serif}
.v small{font-size:30px;margin-left:3px;font-weight:700}
.pill{font-size:21px;font-weight:700;border-radius:999px;padding:5px 12px;white-space:nowrap}
.up{color:#D92D3A;background:#FDECEE}.down{color:#2563D9;background:#E8F0FE}.flat{color:#5B6472;background:#EEF0F3}
.hd{display:flex;align-items:center;justify-content:space-between;gap:10px}
.cdot{display:inline-block;width:14px;height:14px;border-radius:50%;margin-right:10px;vertical-align:3px}
.meta{font-size:18px;color:#5B6472;white-space:nowrap}
.meta i{display:inline-block;width:22px;border-top:2px dashed #9AA3B2;vertical-align:middle;margin-right:6px}
svg.ch{display:block;width:100%;height:auto;margin-top:10px;overflow:visible}
svg.ch text{font-size:17px;fill:#5B6472;font-family:'Pretendard','Noto Sans KR','Malgun Gothic','Segoe UI',sans-serif}
.foot{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;font-size:19px;color:#5B6472}
.foot .l{display:flex;gap:16px;flex-wrap:wrap}
.foot .r{font-weight:800;letter-spacing:.12em;color:#0D1117;font-family:'Segoe UI',sans-serif}
.cu{color:#D92D3A;font-weight:700}.cd{color:#2563D9;font-weight:700}
</style></head><body><div class="wrap" id="wrap">
<div class="head">
  <div class="logo"><svg viewBox="-4 -4 128 148" width="55" height="64" aria-hidden="true">
    <path d="M10,60 A50,50 0 0 1 110,60 L110,120 A16.667,16.667 0 0 1 76.667,120 A16.667,16.667 0 0 1 43.333,120 A16.667,16.667 0 0 1 10,120 Z" fill="#F2F4F8"/><ellipse cx="40" cy="62" rx="7" ry="10" fill="#0D1117"/><line x1="87" y1="72" x2="102" y2="88" stroke="#FF8A3D" stroke-width="9" stroke-linecap="round"/><circle cx="77" cy="61" r="15" fill="#0D1117" stroke="#FF8A3D" stroke-width="6"/><polyline points="68,67 74,60 79,64 86,55" fill="none" stroke="#FF8A3D" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/>
  </svg></div>
  <div class="ttl"><h1>한국 증시 수급 체크</h1><div class="d" id="asof"></div></div>
  <div class="brand"><b>Ghost</b>Research</div>
</div>
<div class="say">
  <svg viewBox="-4 -4 128 148" width="58" height="67" aria-hidden="true" style="flex-shrink:0">
    <path d="M10,60 A50,50 0 0 1 110,60 L110,120 A16.667,16.667 0 0 1 76.667,120 A16.667,16.667 0 0 1 43.333,120 A16.667,16.667 0 0 1 10,120 Z" fill="#0D1117"/>
    <ellipse cx="40" cy="62" rx="7" ry="10" fill="#fff"/>
    <line x1="87" y1="72" x2="102" y2="88" stroke="#FF8A3D" stroke-width="9" stroke-linecap="round"/>
    <circle cx="77" cy="61" r="15" fill="#fff" stroke="#FF8A3D" stroke-width="6"/>
    <polyline points="68,67 74,60 79,64 86,55" fill="none" stroke="#FF8A3D" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/>
  </svg>
  <div><div class="k">오늘의 한 줄</div><p id="say"></p></div>
</div>
<div class="grid" id="grid"></div>
<div class="foot">
  <div class="l"><span><span class="cu">▲ 빨강</span> 증가 · <span class="cd">▼ 파랑</span> 감소</span></div>
  <div class="r">G·H·O·S·T</div>
</div>
</div>
<script>
const D = __DATA__;
const rows = D.rows, L = rows.length - 1, last = rows[L], prev = rows[L - 1];
const M = [
  {k:'deposit',       nm:'투자자예탁금',    ds:'주식을 사려고 증권계좌에 넣어 둔 돈', amt:true, c:'#4F46E5', f:'rgba(79,70,229,0.08)'},
  {k:'credit_ratio',  nm:'신용비율',        ds:'예탁금 대비 신용잔고 비중',     amt:false, c:'#F2780C', f:'rgba(242,120,12,0.08)'},
  {k:'credit_kospi',  nm:'코스피 신용잔고', ds:'코스피에서 돈을 빌려 산 주식 규모',   amt:true, c:'#0F9D8A', f:'rgba(15,157,138,0.08)'},
  {k:'credit_kosdaq', nm:'코스닥 신용잔고', ds:'코스닥에서 돈을 빌려 산 주식 규모',   amt:true, c:'#8B5CF6', f:'rgba(139,92,246,0.08)'},
];
const MINUS = '−';
// 억원 → '1조 2,457억' / '477억'
function eok(a){ a = Math.round(Math.abs(a));
  if (a >= 10000) { const j = Math.floor(a / 10000), r = a % 10000;
    return j + '조' + (r ? ' ' + r.toLocaleString() + '억' : ''); }
  return a.toLocaleString() + '억'; }
// 받침 유무로 은/는
function josa(w){ const c = w.charCodeAt(w.length - 1);
  return (c >= 0xAC00 && c <= 0xD7A3 && (c - 0xAC00) % 28) ? '은' : '는'; }
const W = 422, H = 230, PL = 54, PR = 10, PT = 10, PB = 34;   // 카드 안쪽 폭에 맞춘 차트 크기

// 보기 좋은 눈금 (사이트 차트처럼 4~5칸)
function nice(lo, hi){
  const raw = (hi - lo) / 4 || Math.abs(hi) * 0.1 || 1;
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map(x => x * p).find(x => x >= raw - 1e-9);
  return {step, lo: Math.floor(lo / step) * step, hi: Math.ceil(hi / step) * step};
}

// 사이트 '흐름' 차트와 같은 형식: 지표 색 선 + 옅은 면 + 기간 평균 점선 + 축 눈금
function chart(m, pts){
  const vs = pts.map(p => p.v), n = pts.length;
  const avg = vs.reduce((a, b) => a + b, 0) / n;
  const ax = nice(Math.min(...vs), Math.max(...vs));
  const X = i => PL + i * (W - PL - PR) / (n - 1);
  const Y = v => PT + (1 - (v - ax.lo) / ((ax.hi - ax.lo) || 1)) * (H - PT - PB);
  const dec = ax.step % 1 ? 1 : 0, unit = m.amt ? '조' : '%';
  let g = '';
  const steps = Math.round((ax.hi - ax.lo) / ax.step);
  for (let k = 0; k <= steps; k++){
    const v = ax.lo + k * ax.step, y = Y(v).toFixed(1);
    g += `<line x1="${PL}" x2="${W - PR}" y1="${y}" y2="${y}" stroke="rgba(13,17,23,0.07)" stroke-width="1"/>`
       + `<text x="${PL - 8}" y="${y}" text-anchor="end" dominant-baseline="middle">${v.toFixed(dec)}${unit}</text>`;
  }
  // x축: 분기 첫 달(01·04·07·10)이 시작하는 지점
  const ms = [];
  for (let i = 1; i < n; i++)
    if (pts[i].d.slice(0, 7) !== pts[i - 1].d.slice(0, 7) && +pts[i].d.slice(5, 7) % 3 === 1) ms.push(i);
  let xl = '', lastX = -1e9;
  ms.forEach(i => {
    const x = Math.max(PL + 22, Math.min(W - PR - 22, X(i)));
    if (x - lastX < 50) return;
    lastX = x;
    xl += `<text x="${x.toFixed(1)}" y="${H - 6}" text-anchor="middle">${pts[i].d.slice(2, 4)}.${pts[i].d.slice(5, 7)}</text>`;
  });
  const line = pts.map((p, i) => X(i).toFixed(1) + ',' + Y(p.v).toFixed(1)).join(' ');
  const base = (H - PB).toFixed(1);
  const area = `M${X(0).toFixed(1)},${base} L` + line.split(' ').join(' L') + ` L${X(n - 1).toFixed(1)},${base} Z`;
  const ya = Y(avg).toFixed(1);
  return `<svg class="ch" viewBox="0 0 ${W} ${H}" aria-hidden="true">${g}
    <path d="${area}" fill="${m.f}"/>
    <line x1="${PL}" x2="${W - PR}" y1="${ya}" y2="${ya}" stroke="#9AA3B2" stroke-width="1.6" stroke-dasharray="6 6"/>
    <polyline points="${line}" fill="none" stroke="${m.c}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${X(n - 1).toFixed(1)}" cy="${Y(vs[n - 1]).toFixed(1)}" r="6.5" fill="${m.c}" stroke="#fff" stroke-width="2.5"/>
    ${xl}</svg>`;
}

const cards = M.map(m => {
  const pts = rows.slice(-250).filter(r => r[m.k] > 0)
                  .map(r => ({d: r.date, v: m.amt ? r[m.k] / 10000 : r[m.k]}));
  const cur = last[m.k], pv = prev[m.k], d = cur - pv;
  const cls = Math.abs(d) < 1e-9 ? 'flat' : (d > 0 ? 'up' : 'down');
  const arrow = cls === 'flat' ? '–' : (d > 0 ? '▲' : '▼');
  const sign = d > 0 ? '+' : (d < 0 ? MINUS : '');
  let val, unit, chg;
  if (m.amt) {
    val = (cur / 10000).toFixed(2); unit = '조';
    chg = `${arrow} ${sign}${eok(d)} (${sign}${Math.abs(pv ? d / pv * 100 : 0).toFixed(2)}%)`;
  } else {
    val = cur.toFixed(2); unit = '%';
    chg = `${arrow} ${sign}${Math.abs(d).toFixed(2)}%p`;
  }
  return `<div class="card">
    <div><div class="hd"><div class="nm"><i class="cdot" style="background:${m.c}"></i>${m.nm}</div>
      <span class="meta"><i></i>1년 평균</span></div><div class="ds">${m.ds}</div></div>
    <div class="vr"><div class="v">${val}<small>${unit}</small></div><div class="pill ${cls}">${chg}</div></div>
    ${chart(m, pts)}
  </div>`;
});
document.getElementById('grid').innerHTML = cards.join('');

// 날짜 + 요일
const [y, mo, da] = last.date.split('-').map(Number);
const wd = '일월화수목금토'[new Date(y, mo - 1, da).getDay()];
document.getElementById('asof').textContent =
  `${y}.${String(mo).padStart(2,'0')}.${String(da).padStart(2,'0')} (${wd}) 기준 · 최근 1년 흐름`;

// 오늘의 한 줄 — 예탁금 하루 변화 · 신용잔고 시장별 변화 · 5거래일 평균으로 본 유동성
const dd = last.deposit - prev.deposit;
const ck = last.credit_kospi - prev.credit_kospi, cq = last.credit_kosdaq - prev.credit_kosdaq;
const tone = v => Math.round(v) === 0 ? '' : (v > 0 ? 'cu' : 'cd');
const move = (v, end) => Math.round(v) === 0 ? '변화 없' + (end ? '었어요' : '고')
  : `<b class="${tone(v)}">${eok(v)} ${v > 0 ? '늘' : '줄'}${end ? '었어요' : '고'}</b>`;
let s = `예탁금은 하루 새 ${move(dd, false)}, 신용잔고는 코스피 ${move(ck, false)}, 코스닥 ${move(cq, true)}.`;
// 유동성: 최근 5거래일 평균 예탁금 vs 직전 5거래일 평균 — 많으면 늘고(빨강), 적으면 줄고(파랑)
if (rows.length >= 10){
  const avg = a => a.reduce((x, r) => x + r.deposit, 0) / a.length;
  const now5 = avg(rows.slice(-5)), prev5 = avg(rows.slice(-10, -5));
  const ch = now5 - prev5, pct = ch / prev5 * 100;
  const gap = `${eok(ch)}(${ch > 0 ? '+' : (ch < 0 ? MINUS : '')}${Math.abs(pct).toFixed(1)}%)`;
  if (Math.round(ch) > 0)      s += ` 최근 5거래일 평균 예탁금이 직전 5거래일보다 ${gap} 많아 <b class="cu">증시 유동성은 늘고 있어요.</b>`;
  else if (Math.round(ch) < 0) s += ` 최근 5거래일 평균 예탁금이 직전 5거래일보다 ${gap} 적어 <b class="cd">증시 유동성은 줄고 있어요.</b>`;
  else                         s += ' 최근 5거래일 평균 예탁금이 직전 5거래일과 같아 증시 유동성은 그대로예요.';
}
document.getElementById('say').innerHTML = s;

document.title = 'READY ' + Math.ceil(document.getElementById('wrap').getBoundingClientRect().height) + ' ' + window.innerHeight;
</script></body></html>'''


def _supply_card_html(series, last):
    """GhostResearch 브랜드 카드 (밝은 배경 · 유령 로고 · 오늘의 한 줄 · 1년 중 위치).
       차트는 SVG로 직접 그려서 Chart.js를 더 이상 받지 않는다."""
    rows = [{k: r.get(k) for k in ('date', 'deposit', 'credit_ratio', 'credit_kospi',
                                   'credit_kosdaq')}
            for r in _supply_complete_rows(series) if r['date'] <= last['date']]
    data = json.dumps({'rows': rows}, ensure_ascii=False).replace('</', '<\\/')
    return _SUPPLY_CARD_HTML.replace('__DATA__', data)


def _find_browser():
    """헤드리스 캡처용 브라우저 (Edge 우선 — Windows 기본 탑재). DASH_BROWSER 로 지정 가능"""
    env = os.environ.get('DASH_BROWSER')
    if env and os.path.exists(env):
        return env
    pf86 = os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)')
    pf = os.environ.get('PROGRAMFILES', r'C:\Program Files')
    local = os.environ.get('LOCALAPPDATA', '')
    for p in (os.path.join(pf86, r'Microsoft\Edge\Application\msedge.exe'),
              os.path.join(pf, r'Microsoft\Edge\Application\msedge.exe'),
              os.path.join(pf, r'Google\Chrome\Application\chrome.exe'),
              os.path.join(pf86, r'Google\Chrome\Application\chrome.exe'),
              os.path.join(local, r'Google\Chrome\Application\chrome.exe')):
        if p and os.path.exists(p):
            return p
    for name in ('msedge', 'chrome', 'chromium', 'google-chrome'):
        p = shutil.which(name)
        if p:
            return p
    return None


def _supply_render_png(html, png_path):
    """HTML을 헤드리스 브라우저로 캡처 (2배 해상도). 성공하면 True.
       헤드리스는 창 높이보다 실제 보이는 영역이 조금 작아(브라우저마다 다름) 아래가 잘린다
       → 1차로 DOM을 덤프해 '창 높이 − 보이는 높이'와 내용 높이를 재고, 2차에 딱 맞춰 캡처."""
    browser = _find_browser()
    if not browser:
        print("  ✗ 캡처용 브라우저(Edge/Chrome)를 찾지 못함")
        return False
    html_path = os.path.join(SUPPLY_DIR, 'card.html')
    with open(html_path, 'w', encoding='utf-8') as f:
        f.write(html)
    if os.path.exists(png_path):
        os.remove(png_path)
    url = 'file:///' + os.path.abspath(html_path).replace('\\', '/').lstrip('/')
    # 실행마다 새 프로필 — 같은 프로필을 두 실행이 함께 쓰면 한쪽 브라우저가 빈 결과를 돌려준다
    profile = tempfile.mkdtemp(prefix='dashboard_supply_')
    base = [browser, '--headless=new', '--disable-gpu', '--hide-scrollbars', '--mute-audio',
            '--no-first-run', '--no-default-browser-check', '--disable-extensions',
            f'--user-data-dir={profile}', '--force-device-scale-factor=2',
            '--virtual-time-budget=15000'] + os.environ.get('DASH_BROWSER_ARGS', '').split()

    def run(extra, capture=False):
        try:
            r = subprocess.run(base + extra + [url], timeout=120, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            return r.stdout.decode('utf-8', 'ignore') if capture else ''
        except subprocess.TimeoutExpired:
            print("  ⚠ 브라우저 응답 시간 초과")
        except Exception as e:
            print(f"  ✗ 브라우저 실행 실패: {e}")
        return ''

    probe_h, ok = 1200, False
    for attempt in range(3):
        if attempt:
            time.sleep(5)
        m = re.search(r'READY (\d+) (\d+)', run([f'--window-size={_SUPPLY_CARD_W},{probe_h}', '--dump-dom'], True))
        if not m:
            print(f"  ⚠ 카드 높이를 재지 못함 ({attempt + 1}/3)")
            continue                        # 높이를 모르면 잘린 카드가 되므로 찍지 않는다
        content_h, inner_h = int(m.group(1)), int(m.group(2))
        run([f'--window-size={_SUPPLY_CARD_W},{content_h + (probe_h - inner_h)}', f'--screenshot={png_path}'])
        if not (os.path.exists(png_path) and os.path.getsize(png_path) > 20000):
            continue
        _png_crop_height(png_path, content_h * 2)    # 아래 빈 띠 제거 (2배 해상도)
        with open(png_path, 'rb') as f:
            got = int.from_bytes(f.read(24)[20:24], 'big')
        if got >= content_h * 2:
            ok = True
            break
        print(f"  ⚠ 카드가 잘려서 찍힘 ({got}/{content_h * 2}px, {attempt + 1}/3)")
    shutil.rmtree(profile, ignore_errors=True)
    if not ok and os.path.exists(png_path):
        os.remove(png_path)
    print(f"  카드 이미지 {'생성' if ok else '생성 실패'}: {png_path}"
          + (f" ({os.path.getsize(png_path) // 1024}KB)" if ok else ''))
    return ok


def _png_crop_height(path, new_h):
    """PNG 아래쪽을 잘라 높이를 new_h 픽셀로 (추가 라이브러리 없이).
       PNG 필터는 윗줄만 참조하므로 아래 줄을 버리기만 하면 된다. 실패하면 원본 유지."""
    import struct
    import zlib
    try:
        with open(path, 'rb') as f:
            data = f.read()
        if data[:8] != b'\x89PNG\r\n\x1a\n':
            return False
        pos, chunks = 8, []
        while pos < len(data):
            ln = struct.unpack('>I', data[pos:pos + 4])[0]
            chunks.append((data[pos + 4:pos + 8], data[pos + 8:pos + 8 + ln]))
            pos += 12 + ln
        ihdr = chunks[0][1]
        w, h, depth, ctype, _, _, interlace = struct.unpack('>IIBBBBB', ihdr)
        bpp = {2: 3, 6: 4, 0: 1, 4: 2}.get(ctype)
        if depth != 8 or interlace or not bpp or new_h >= h or new_h < 100:
            return False
        raw = zlib.decompress(b''.join(c for t, c in chunks if t == b'IDAT'))
        raw = raw[:(1 + w * bpp) * new_h]

        def chunk(t, c):
            return (struct.pack('>I', len(c)) + t + c
                    + struct.pack('>I', zlib.crc32(t + c) & 0xffffffff))
        out = [data[:8], chunk(b'IHDR', struct.pack('>II', w, new_h) + ihdr[8:])]
        out += [chunk(t, c) for t, c in chunks[1:] if t not in (b'IDAT', b'IEND')]
        out += [chunk(b'IDAT', zlib.compress(raw, 9)), chunk(b'IEND', b'')]
        with open(path, 'wb') as f:
            f.write(b''.join(out))
        return True
    except Exception as e:
        print(f"  (이미지 자르기 생략: {e})")
        return False


def _tg_request(token, method, fields, files=None, timeout=60):
    """텔레그램 Bot API 호출 (multipart). 토큰은 오류 메시지에 남기지 않는다."""
    boundary = '----dash' + os.urandom(8).hex()
    parts = []
    for k, v in fields.items():
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                      f'{v}\r\n').encode('utf-8'))
    for k, (fname, data, ctype) in (files or {}).items():
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                      f'filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n').encode('utf-8')
                     + data + b'\r\n')
    body = b''.join(parts) + f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}', data=body,
                                 headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as r:
            resp = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            resp = json.loads(e.read().decode('utf-8'))
        except Exception:
            raise RuntimeError(f'텔레그램 HTTP {e.code}') from None
    except Exception as e:
        raise RuntimeError(f'텔레그램 연결 실패 ({e.__class__.__name__})') from None
    if not resp.get('ok'):
        raise RuntimeError(f"텔레그램 오류: {resp.get('description')}")
    return resp.get('result')


_SUPPLY_MAX_CATCHUP = 3      # 확인 시간대를 놓쳐 밀린 기준일은 최대 3개까지 순서대로 보냄


def post_supply(force=False, dry_run=False):
    """수급 지표 확인·전송 후, 설정돼 있으면 최신 카드를 PythonAnywhere에도 올려 둔다
       (텔레그램 봇의 '수급 지표' 버튼이 PC가 꺼져 있어도 이 카드를 보여 준다)."""
    if not _supply_lock():
        print("  다른 수급 지표 전송이 실행 중 — 이번 실행은 건너뜀")
        return True
    try:
        ok = _post_supply_run(force, dry_run)
        if not dry_run:
            _supply_sync_pa()
        return ok
    finally:
        try:
            os.remove(_SUPPLY_LOCK)
        except OSError:
            pass


_SUPPLY_LOCK = os.path.join(SUPPLY_DIR, 'running.lock')


def _supply_lock():
    """동시에 두 번 돌면 카드가 두 장 가므로 한 번에 하나만. 15분 넘은 잠금은 죽은 실행으로 보고 무시"""
    for _ in range(2):
        try:
            os.close(os.open(_SUPPLY_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(_SUPPLY_LOCK) < 900:
                    return False
                os.remove(_SUPPLY_LOCK)
            except OSError:
                return False
    return False


def _pa_config():
    """supply_post/pythonanywhere_config.json → {url, key}. 비어 있으면 None.
       텔레그램 봇(Sector price bot, PythonAnywhere 웹앱)의 /supply_upload 주소와 업로드 키."""
    cfg = _supply_read_json(_SUPPLY_PA_CONFIG, None)
    if not isinstance(cfg, dict):
        return None
    url = str(cfg.get('upload_url', '')).strip()
    key = str(cfg.get('upload_key', '')).strip()
    if not url.startswith('https://') or not key:
        return None
    return {'url': url, 'key': key}


def _pa_upload(pa, meta, png=None, timeout=30):
    """카드 상태(meta)와 (바뀐 경우) 이미지를 봇 웹앱으로 보낸다. 키는 오류 메시지에 남기지 않는다."""
    boundary = '----dash' + os.urandom(8).hex()
    parts = [(f'--{boundary}\r\nContent-Disposition: form-data; name="meta"\r\n'
              f'Content-Type: application/json; charset=utf-8\r\n\r\n').encode('utf-8')
             + json.dumps(meta, ensure_ascii=False).encode('utf-8') + b'\r\n']
    if png:
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                      f'filename="supply_latest.png"\r\nContent-Type: image/png\r\n\r\n')
                     .encode('utf-8') + png + b'\r\n')
    body = b''.join(parts) + f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(pa['url'], data=body, method='POST', headers={
        'Content-Type': f'multipart/form-data; boundary={boundary}',
        'X-Upload-Key': pa['key'], 'User-Agent': 'dashboard-supply'})
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as r:
            r.read()
    except urllib.error.HTTPError as e:
        hint = {403: ' (업로드 키 불일치)', 404: ' (봇 코드에 업로드 기능이 아직 없음 — 웹앱 Reload 확인)'}
        raise RuntimeError(f'봇 업로드 HTTP {e.code}{hint.get(e.code, "")}') from None
    except Exception as e:
        raise RuntimeError(f'봇 업로드 연결 실패 ({e.__class__.__name__})') from None


def _supply_sync_pa():
    """가장 최근 카드(supply_YYYY-MM-DD.png/.txt)를 PythonAnywhere의 봇에 올려 둔다.
       → 봇의 '📊 수급 지표' 버튼이 PC가 꺼져 있어도 이 카드를 보여 준다.
       카드가 바뀐 경우에만 이미지를 보내고, 상태(확인 시각 등)는 확인할 때마다 갱신."""
    pa = _pa_config()
    if not pa:
        return
    try:
        dates = sorted(m.group(1) for m in (re.match(r'^supply_(\d{4}-\d{2}-\d{2})\.png$', n)
                                            for n in os.listdir(SUPPLY_DIR)) if m)
    except OSError:
        return
    dates = [d for d in dates if os.path.exists(os.path.join(SUPPLY_DIR, f'supply_{d}.txt'))]
    if not dates:
        return
    latest = dates[-1]
    state = _supply_read_json(_SUPPLY_STATE, {})
    now = datetime.datetime.now().isoformat(timespec='seconds')
    with open(os.path.join(SUPPLY_DIR, f'supply_{latest}.txt'), encoding='utf-8') as f:
        caption = f.read().strip()
    new_card = state.get('pa_date') != latest
    meta = {'date': latest, 'caption': '',
            'sent': latest <= state.get('last_sent', ''),
            'uploaded_at': now if new_card else state.get('pa_uploaded_at', ''),
            'checked_at': now,
            'kofia_latest': _SUPPLY_LAST_CHECK.get('kofia_latest', '')}
    try:
        png = None
        if new_card:
            with open(os.path.join(SUPPLY_DIR, f'supply_{latest}.png'), 'rb') as f:
                png = f.read()
        _pa_upload(pa, meta, png)
        if new_card:
            state = _supply_read_json(_SUPPLY_STATE, {})
            state.update(pa_date=latest, pa_uploaded_at=now)
            _supply_write_json(_SUPPLY_STATE, state)
            print(f"  봇(PythonAnywhere)에 {latest} 카드 올림")
    except Exception as e:
        print(f"  ⚠ 봇 업로드 실패: {e}")


def _post_supply_run(force=False, dry_run=False):
    """새 기준일의 수급 지표를 텔레그램으로 전송. 성공(또는 보낼 것 없음)이면 True.
       확인 시간대(평일 16~19시)에 PC가 꺼져 있었거나 금투협 게시가 늦어 기준일이
       여러 개 밀렸으면, 다음 확인 때 오래된 것부터 차례로 보낸다(최대 3개)."""
    os.makedirs(SUPPLY_DIR, exist_ok=True)
    state = _supply_read_json(_SUPPLY_STATE, {})
    last_sent = state.get('last_sent', '')
    print(f"  [수급 지표 전송] {datetime.datetime.now():%Y-%m-%d %H:%M} · 마지막 전송 기준일 "
          f"{last_sent or '없음'}")

    if not force:
        try:
            newest = _supply_quick_latest()
            _SUPPLY_LAST_CHECK['kofia_latest'] = newest
        except Exception as e:
            newest = ''
            print(f"  금투협 빠른 확인 실패 ({e}) → 전체 조회로 확인")
        if newest and newest <= last_sent:
            print(f"  금투협 최신 {newest} — 이미 보낸 기준일이라 종료")
            # 텔레그램은 보냈는데 공개 사이트 전송이 빠졌던 날이면 지금 채운다
            if not dry_run and _site_token():
                remote = _site_remote_last_date()
                if remote and remote < last_sent:
                    print(f"  [사이트] 사이트 기준일 {remote} < {last_sent} → 사이트만 갱신")
                    push_site_kr_market()
            return True

    payload = fetch_kr_market_indicators(force=True)
    full = _supply_complete_rows(payload.get('series') or [])
    if len(full) < 2:
        print("  ✗ 네 지표가 모두 있는 날이 2일 미만 — 데이터 확인 필요")
        return False
    if force:
        targets = [len(full) - 1]
    else:
        targets = [i for i in range(1, len(full)) if full[i]['date'] > last_sent]
        if not targets:
            print(f"  완성된 최신 기준일 {full[-1]['date']} — 이미 보냄 (신용잔고 갱신 대기)")
            return True
        if len(targets) > _SUPPLY_MAX_CATCHUP:
            skipped = len(targets) - _SUPPLY_MAX_CATCHUP
            print(f"  밀린 기준일 {len(targets)}개 → 오래된 {skipped}개는 건너뛰고 최근 "
                  f"{_SUPPLY_MAX_CATCHUP}개만 전송")
            targets = targets[-_SUPPLY_MAX_CATCHUP:]

    # 새 기준일이 나왔으니 공개 사이트에도 같은 자료를 올린다 (텔레그램 성공 여부와 무관)
    if not dry_run and _site_token():
        try:
            push_site_kr_market(payload)
        except Exception as e:
            print(f"  [사이트] 전송 중 오류: {e}")

    cfg = _supply_read_json(_SUPPLY_CONFIG, {})
    token, chat_id = str(cfg.get('bot_token', '')).strip(), str(cfg.get('chat_id', '')).strip()
    cfg_ok = ':' in token and chat_id.lstrip('-').isdigit()
    _supply_cleanup()

    for i in targets:
        last, prev = full[i], full[i - 1]
        n = _supply_numbers(last, prev)
        caption = _supply_caption(n)
        warn = _supply_checks(n, payload, last)
        print(f"  기준일 {last['date']} (비교 {prev['date']})\n    "
              + caption.replace('\n\n', '\n    '))
        for w in warn:
            print(f"  ⚠ {w}")

        png = os.path.join(SUPPLY_DIR, f"supply_{last['date']}.png")
        has_png = _supply_render_png(_supply_card_html(payload['series'], last), png)
        with open(os.path.join(SUPPLY_DIR, f"supply_{last['date']}.txt"), 'w',
                  encoding='utf-8') as f:
            f.write(caption + '\n')
        if dry_run:
            print("  (dry-run) 전송하지 않음")
            continue
        if not cfg_ok:
            print(f"  ✗ 텔레그램 설정이 비어 있음 → {_SUPPLY_CONFIG} 에 bot_token·chat_id 입력 필요 "
                  "(이미지·문구는 supply_post 폴더에 저장됨)")
            return False
        try:
            if has_png:
                with open(png, 'rb') as f:
                    _tg_request(token, 'sendPhoto', {'chat_id': chat_id},
                                {'photo': (os.path.basename(png), f.read(), 'image/png')})
            else:
                _tg_request(token, 'sendMessage', {'chat_id': chat_id, 'text': caption})
            note = []
            if not has_png:
                note.append('이미지 생성 실패 — 문구만 보냄')
            note += warn
            if note:
                _tg_request(token, 'sendMessage', {
                    'chat_id': chat_id,
                    'text': f"⚠ {last['date']} 수급 지표 확인 필요\n- " + '\n- '.join(note)})
        except Exception as e:
            print(f"  ✗ 전송 실패: {e}")
            return False
        if last['date'] > state.get('last_sent', ''):
            state.update(last_sent=last['date'],
                         sent_at=datetime.datetime.now().isoformat(timespec='seconds'))
            _supply_write_json(_SUPPLY_STATE, state)
        print(f"  ✓ 텔레그램 전송 완료 ({last['date']} 기준)")
    return True


def _supply_cleanup(keep_days=30):
    """supply_post 안의 지난 카드 이미지·문구(supply_YYYY-MM-DD.*)는 30일만 보관"""
    cut = (datetime.date.today() - datetime.timedelta(days=keep_days)).isoformat()
    try:
        for name in os.listdir(SUPPLY_DIR):
            m = re.match(r'^supply_(\d{4}-\d{2}-\d{2})\.(png|txt)$', name)
            if m and m.group(1) < cut:
                os.remove(os.path.join(SUPPLY_DIR, name))
    except OSError:
        pass


def _redirect_log(path, max_bytes=1_000_000):
    """숨김 실행 시 출력을 로그 파일로 (1MB 넘으면 .old 로 돌림)"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.exists(path) and os.path.getsize(path) > max_bytes:
            os.replace(path, path + '.old')
    except OSError:
        pass
    f = open(path, 'a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stderr = f
    print('\n' + '=' * 60)


def collect_once(force=False):
    """`python start-dashboard.py --collect` — 서버 없이 일별 누적 데이터만 1회 수집.
       Windows 작업 스케줄러에 평일 19:30쯤 등록해 두면 대시보드를 안 연 날도
       KOSPI 외국인 보유비율(하루 1건만 공개)이 빠지지 않는다."""
    global yahoo
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    print(f"  [수집 모드] {datetime.datetime.now():%Y-%m-%d %H:%M} · {BUILD}")
    ok = True

    # 대시보드 서버가 켜져 있으면 같은 캐시 파일을 동시에 쓰지 않도록 서버에 맡긴다
    if _port_in_use(PORT):
        print("  서버 실행 중 → 서버 API로 수집 요청")
        for ep in ('kr-foreign', 'kr-investor'):
            try:
                q = '?force=1' if force else ''
                with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/{ep}{q}',
                                            timeout=300) as r:
                    p = json.loads(r.read().decode('utf-8'))
                if ep == 'kr-foreign':
                    print(f"  → 외국인보유 최신 {p.get('latest') or p.get('latestDate')} "
                          f"(기대 {p.get('expectedDate', '?')})")
                else:
                    print(f"  → 매매동향 {p.get('asOf')}")
            except Exception as e:
                ok = False
                print(f"  ✗ {ep} 요청 실패: {e}")
        return ok

    yahoo = YahooSession()
    for name, fn in (('외국인보유', fetch_kr_foreign_ownership),
                     ('매매동향', fetch_kr_investor_trend)):
        try:
            p = fn(force=force)
            if name == '외국인보유':
                print(f"  → 외국인보유 최신 {p.get('latest')} (기대 {p.get('expectedDate')}) "
                      f"· 소스 {p.get('source')}")
        except Exception as e:
            ok = False
            print(f"  ✗ {name} 수집 실패: {e}")
    return ok


# ===== 공개 사이트(GitHub Pages)로 수급 지표 보내기 =====
# 금융투자협회 사이트는 해외(GitHub 서버)에서 막혀서, 코스피/코스닥 신용잔고가 들어간
# 수급 지표(kr-market)만은 이 PC가 받아 저장소에 올린다. 나머지 자료는 GitHub가 직접 수집.
# 설정: 이 폴더에 github_token.txt (GitHub 토큰 한 줄). 저장소 바꾸려면 SITE_REPO 수정.
SITE_REPO = 'ghostresearch-kr/dashboard'
SITE_PATH = 'docs/data/kr-market.json'
_SITE_TOKEN_FILE = os.path.join(_SCRIPT_DIR, 'github_token.txt')


def _dedupe_token(tok):
    """붙여넣기가 여러 번 들어간 토큰(같은 문자열 반복)을 하나로"""
    tok = ''.join(tok.split())
    for n in range(20, len(tok) // 2 + 1):
        if len(tok) % n == 0 and tok[:n] * (len(tok) // n) == tok:
            return tok[:n]
    return tok


def _site_token():
    try:
        with open(_SITE_TOKEN_FILE, encoding='utf-8-sig') as f:
            tok = _dedupe_token(f.read().strip().strip('"').strip())
        return tok or None
    except OSError:
        return None


def _gh_api(method, url, token, body=None):
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(body).encode('utf-8') if body is not None else None)
    req.add_header('Authorization', f'Bearer {token}')
    req.add_header('Accept', 'application/vnd.github+json')
    req.add_header('X-GitHub-Api-Version', '2022-11-28')
    req.add_header('User-Agent', 'ghostresearch-dashboard')
    if body is not None:
        req.add_header('Content-Type', 'application/json')
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode('utf-8') or '{}')


def _site_remote_last_date():
    """공개 사이트에 올라가 있는 수급 지표의 마지막 기준일 ('' = 없음/확인 실패)"""
    import base64
    token = _site_token()
    if not token:
        return ''
    try:
        cur = _gh_api('GET', f'https://api.github.com/repos/{SITE_REPO}/contents/{SITE_PATH}?ref=main', token)
        rows = json.loads(base64.b64decode(cur.get('content', '')).decode('utf-8')).get('series') or []
        return rows[-1].get('date', '') if rows else ''
    except Exception:
        return ''


def _site_put_json(path, data, message, label):
    """공개 사이트 저장소의 파일 하나를 JSON으로 덮어쓴다 (내용이 같으면 그대로)"""
    import base64
    token = _site_token()
    if not token:
        return False
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    url = f'https://api.github.com/repos/{SITE_REPO}/contents/{path}'
    for attempt in (1, 2):
        sha, same = None, False
        try:
            cur = _gh_api('GET', url + '?ref=main', token)
            sha = cur.get('sha')
            old = base64.b64decode(cur.get('content', '')).decode('utf-8', 'replace')
            same = old.strip() == text.strip()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                print("  [사이트] 토큰이 틀렸거나 만료됨 → github_token.txt 확인")
                return False
            if e.code != 404:
                print(f"  [사이트] 기존 파일 확인 실패: HTTP {e.code}")
                return False
        except Exception as e:
            print(f"  [사이트] GitHub 연결 실패: {e}")
            return False
        if same:
            print(f"  [사이트] {label} 변동 없음")
            return True
        body = {'message': message, 'content': base64.b64encode(text.encode('utf-8')).decode('ascii'), 'branch': 'main'}
        if sha:
            body['sha'] = sha
        try:
            _gh_api('PUT', url, token, body)
            print(f"  [사이트] {label} 전송 완료 → 몇 분 뒤 사이트 반영")
            return True
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt == 1:
                time.sleep(3)
                continue
            msg = {401: '토큰이 틀렸거나 만료됨', 403: '토큰 권한 부족(Contents 쓰기 필요)',
                   404: '저장소를 찾을 수 없음(토큰의 저장소 선택 확인)'}.get(e.code, '')
            print(f"  [사이트] {label} 전송 실패: HTTP {e.code} {msg}")
            return False
        except Exception as e:
            print(f"  [사이트] {label} 전송 실패: {e}")
            return False
    return False


# ===== FnGuide 컨센서스 (국내 종목 26E·27E·28E) =====
# FnGuide 스냅샷 페이지의 PER 밴드 차트 데이터 = 월별 EPS × 배수. 12월 값이 그 해 컨센서스 EPS이고
# 다음 해 12월까지 직선으로 이어지므로, 마지막 달(11월) 값에서 그다음 해 EPS를 되짚을 수 있다.
# FnGuide는 해외 접속을 막아서 GitHub 서버에서는 안 되고, 이 PC가 받아 사이트로 보낸다.
SITE_KR_CONS_PATH = 'docs/data/kr-consensus.json'
SITE_KR_RS_PATH = 'docs/data/kr-rs.json'
_SITE_RS_MARK = os.path.join(_SCRIPT_DIR, '.site_rs_pushed.txt')
_FNGUIDE_OK = True


_FNGUIDE_URLS = ['https://wcomp.fnguide.com/CompanyInfo/Snapshot?cmp_cd={code}',
                  'https://wcomp.fnguide.com/CompanyInfo/Snapshot?gicode=A{code}',
                  'https://wcomp.fnguide.com/CompanyInfo/Snapshot?gicode={code}',
                  'https://wcomp.fnguide.com/SVO2/ASP/SVD_Main.asp?pGB=1&gicode=A{code}']
_FNGUIDE_URL_OK = {'i': None}


def _fnguide_page(code):
    """FnGuide 스냅샷 HTML (주소 형식이 바뀐 적이 있어 되는 형식을 찾아 기억)"""
    order = list(range(len(_FNGUIDE_URLS)))
    if _FNGUIDE_URL_OK['i'] is not None:
        order.remove(_FNGUIDE_URL_OK['i']); order.insert(0, _FNGUIDE_URL_OK['i'])
    html = ''
    for i in order:
        url = _FNGUIDE_URLS[i].format(code=code)
        req = urllib.request.Request(url, headers={'User-Agent': _BROWSER_UA, 'Accept-Language': 'ko-KR,ko;q=0.9',
                                                   'Referer': 'https://wcomp.fnguide.com/'})
        with urllib.request.urlopen(req, timeout=20) as r:
            html = r.read().decode('utf-8', 'replace')
        if 'snapshot.init' in html or 'snpBandChartPER' in html:
            _FNGUIDE_URL_OK['i'] = i
            return html
        if _FNGUIDE_URL_OK['i'] is not None:     # 되던 형식인데 이 종목은 내용 없음 → 다른 형식은 안 시도
            return html
    return html


_FNG_WHY = {}
_FNG_LOCK = threading.Lock()          # FnGuide 요청은 한 번에 하나씩


def fetch_fnguide_consensus(code, tries=2):
    html = ''
    for k in range(tries):
        html = _fnguide_page(code)
        if 'snpBandChartPER' in html:
            break
        time.sleep(1.5)                   # 막혔거나 빈 화면이면 잠깐 쉬고 한 번 더
    if 'snpBandChartPER' not in html:
        _FNG_WHY[code] = '페이지 못 받음' if 'snapshot.init' not in html else 'PER 밴드 없음'
        return {}
    out = {}
    for key, field in (('snpBandChartPER', 'eps'), ('snpBandChartPBR', 'bps')):
        m = re.search(key + r'\s*:\s*(\{"header".*?\]\})\s*,\s*\w+\s*:', html, re.S)
        if not m:
            continue
        j = json.loads(m.group(1))
        # 밴드 배수 중 가장 큰 선을 쓴다 (맨 아래 선이 0.00x 인 종목이 있고, 큰 배수일수록 반올림 오차가 작다)
        cols = []
        for h in j.get('header') or []:
            if str(h.get('ID', '')).startswith('VAL'):
                try:
                    cols.append((float(str(h.get('NM', '')).rstrip('x')), h['ID']))
                except ValueError:
                    pass
        cols = [c for c in cols if c[0] > 0]
        if not cols:
            continue
        mult, col = max(cols)
        pts = {}
        for row in j.get('data') or []:
            if row.get(col) is not None and row.get('TRD_DT'):
                pts[row['TRD_DT'][:7]] = row[col] / mult
        if not pts:
            continue
        this_year = _val_base_year()
        last_ym = max(pts)
        if last_ym <= datetime.date.today().strftime('%Y/%m'):
            continue                      # 미래 구간이 없으면 컨센서스가 없는 종목 (실적치만 있음)
        for y in (this_year, this_year + 1, this_year + 2):
            v = pts.get(f'{y}/12')
            if v is None and last_ym.startswith(f'{y}/') and pts.get(f'{y - 1}/12') is not None:
                mon = int(last_ym[5:7])            # 12월이 아직 없으면 마지막 달에서 직선으로 연장
                base = pts[f'{y - 1}/12']
                v = base + (pts[last_ym] - base) * 12 / mon
            if v is not None:
                out.setdefault(str(y), {'fe': f'{y}-12', 'src': 'FnGuide', 'n': 0})[field] = round(v, 2)
    res = {y: d for y, d in out.items() if d.get('eps') is not None}
    if len(res) > 1 and len({d['eps'] for d in res.values()}) == 1:
        res = {}                          # 추정치가 없어 과거 실적이 그대로 이어진 종목
    if not res:
        _FNG_WHY[code] = '추정치 없음'
    return res


def _kr_coverage_tickers():
    try:
        html = open(os.path.join(_SCRIPT_DIR, 'supply-dashboard.html'), encoding='utf-8').read()
        block = re.search(r'const COV_DEFAULT = \[(.*?)\n\s*\];', html, re.S).group(1)
        return sorted({t for t in re.findall(r"\{t:'(\d{6}\.(?:KS|KQ))'", block)})
    except Exception:
        return []


def push_site_kr_consensus():
    """국내 커버리지 종목의 FnGuide 컨센서스를 공개 사이트로 보낸다"""
    if not _site_token():
        return False
    tickers = _kr_coverage_tickers()
    if not tickers:
        print("  [사이트] 국내 커버리지 종목을 찾지 못함 (supply-dashboard.html)")
        return False
    errs = []

    def one(t):
        try:
            return fetch_fnguide_consensus(t[:6])
        except Exception as e:
            errs.append(f'{t}: {e!r}')
            return None
    res = {}
    for t in tickers:                     # 한꺼번에 여러 개 요청하면 FnGuide가 빈 화면을 줘서 한 종목씩
        res[t] = one(t)
        time.sleep(0.6)
    stocks = {t: v for t, v in res.items() if v}
    if errs:
        print(f"  [사이트] FnGuide 오류 {len(errs)}건 (예: {errs[0][:200]})")
    miss = [f"{t[:6]}({_FNG_WHY.get(t[:6], '?')})" for t in tickers if t not in stocks]
    if miss:
        print(f"  [사이트] FnGuide 못 받은 종목: {', '.join(miss)}")
    if not stocks:
        print("  [사이트] FnGuide 컨센서스를 하나도 받지 못함 → 전송 안 함")
        return False
    data = {'asOf': datetime.datetime.now().isoformat(timespec='minutes'), 'source': 'FnGuide', 'stocks': stocks}
    return _site_put_json(SITE_KR_CONS_PATH, data, f"국내 컨센서스 업데이트 {datetime.date.today()} (PC)",
                          f"국내 컨센서스 {len(stocks)}/{len(tickers)}종목")


def _site_rs_count():
    """사이트에 올라가 있는 RS 종목 수 (확인 못 하면 0)"""
    import base64
    try:
        cur = _gh_api('GET', f'https://api.github.com/repos/{SITE_REPO}/contents/{SITE_KR_RS_PATH}?ref=main', _site_token())
        return len(json.loads(base64.b64decode(cur.get('content', '')).decode('utf-8')).get('stocks') or [])
    except Exception:
        return 0


def push_site_kr_rs(only_if_new=False):
    """전종목 RS(상대강도)를 공개 사이트로 보낸다 — 종목별 시계열이 PC 캐시에 있어서 PC에서 계산.
       only_if_new=True 면 이미 보낸 기준일일 때 계산 없이 건너뛴다 (매시간 작업용)"""
    global yahoo
    if not _site_token():
        return False
    if only_if_new:
        import importlib.util
        if importlib.util.find_spec('pykrx') is None:     # 수급 지표만 보내는 PC — 전종목 RS를 계산할 수 없음
            return True
    os.chdir(_SCRIPT_DIR)
    try:
        sent = open(_SITE_RS_MARK, encoding='utf-8').read().strip()
    except Exception:
        sent = ''
    expected = _rs_expected_date()
    if sent and sent >= expected:
        if only_if_new:
            return True
    if _rs_in_session():
        print(f"  [사이트] RS: 장중이라 종가 확정(16시) 뒤에 전송 (마지막 전송 기준일 {sent or '없음'})")
        return True
    try:
        if _port_in_use(PORT):
            with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/kr-rs', timeout=900) as r:
                data = json.loads(r.read().decode('utf-8'))
        else:
            if yahoo is None:
                yahoo = YahooSession()
            data = fetch_kr_rs()
    except Exception as e:
        print(f"  [사이트] RS 계산 실패: {e}")
        return False
    if not data or data.get('error') or len(data.get('stocks') or []) < 100:
        print("  [사이트] RS 데이터가 비어 있음 → 전송 안 함")
        return False
    if not _rs_is_fresh(data):
        print(f"  [사이트] RS: 기준일 {data.get('baseDate')} (계산 {data.get('asOf')}) — "
              f"{expected} 종가 기준 값이 아직 아님 → 다음 실행 때 다시 시도")
        return False
    if only_if_new and sent and sent >= str(data.get('baseDate', '')):
        return True
    n_site = _site_rs_count()
    if len(data['stocks']) < n_site * 0.8:     # KRX 전종목 조회가 안 된 결과로 사이트를 덮어쓰지 않는다
        print(f"  [사이트] RS: {len(data['stocks'])}종목만 계산됨 (사이트 {n_site}종목) → 전송 안 함")
        return False
    ok = _site_put_json(SITE_KR_RS_PATH, data, f"RS 업데이트 {data.get('baseDate', '')} (PC)",
                        f"RS (기준일 {data.get('baseDate')} · {len(data['stocks'])}종목)")
    if ok:
        _safe_write_text(_SITE_RS_MARK, str(data.get('baseDate', '')))
    return ok


def _foreign_score(d):
    rated = [r for mk in ('kospi', 'kosdaq') for r in ((d or {}).get(mk) or []) if r.get('ratio') is not None]
    return (min((max((r['date'] for r in ((d or {}).get(mk) or []) if r.get('ratio') is not None), default='')
                 for mk in ('kospi', 'kosdaq'))),
            max((r['date'] for r in rated), default=''), len(rated))


def push_site_kr_foreign():
    """외국인 보유 비중: GitHub 서버는 KRX 로그인 계정이 없어서 PC가 받은 값을 올린다.
       공개 사이트 값보다 최신일 때만 docs/data/kr-foreign.json + 서버 누적 캐시(.cache_kr_foreign.json) 전송."""
    import base64
    token = _site_token()
    if not token:
        return False
    best = None
    for path in (_KR_FOREIGN_CACHE_FILE, _KR_FOREIGN_CACHE_FALLBACK):
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
            if best is None or _foreign_score(d) > _foreign_score(best):
                best = d
        except Exception:
            pass
    if not best:
        print("  [사이트] 외국인 보유 비중 캐시 없음 → 전송 안 함")
        return False
    try:
        cur = _gh_api('GET', f'https://api.github.com/repos/{SITE_REPO}/contents/docs/data/kr-foreign.json?ref=main', token)
        remote = json.loads(base64.b64decode(cur.get('content', '')).decode('utf-8'))
    except Exception:
        remote = None
    mine, theirs = _foreign_score(best), _foreign_score(remote)
    if remote and mine[:2] <= theirs[:2]:
        print(f"  [사이트] 외국인 보유 비중 사이트가 최신 (사이트 {theirs[1]}, PC {mine[1]})")
        return True
    label = f"외국인 보유 비중 (최신 {mine[1]})"
    ok = _site_put_json('.cache_kr_foreign.json', best, f"외국인 보유 비중 누적 캐시 {mine[1]} (PC)", label + ' 캐시')
    return _site_put_json('docs/data/kr-foreign.json', best, f"외국인 보유 비중 {mine[1]} (PC)", label) and ok


def push_site_kr_market(data=None):
    """수급 지표를 공개 사이트 저장소의 docs/data/kr-market.json 으로 올린다.
       data 를 주면 그걸 그대로 쓰고(텔레그램 전송 때 받은 자료 재사용), 없으면 새로 받는다.
       반환 True = 올림(또는 바뀐 게 없음), False = 실패/설정 없음"""
    global yahoo
    import base64
    token = _site_token()
    if not token:
        print(f"  [사이트] github_token.txt 없음 → 공개 사이트 전송 건너뜀")
        return False
    os.chdir(_SCRIPT_DIR)
    try:
        if data is not None:
            pass
        elif _port_in_use(PORT):      # 서버가 켜져 있으면 서버에게 받아온다 (캐시 충돌 방지)
            with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/kr-market?force=1', timeout=300) as r:
                data = json.loads(r.read().decode('utf-8'))
        else:
            if yahoo is None:
                yahoo = YahooSession()
            data = fetch_kr_market_indicators(force=True)
    except Exception as e:
        print(f"  [사이트] 수급 지표 수집 실패: {e}")
        return False
    rows = (data or {}).get('series') or []
    last = rows[-1] if rows else {}
    if not (last.get('deposit') and (last.get('credit_kospi') or last.get('credit_kosdaq'))):
        print("  [사이트] 수급 지표가 비었거나 코스피/코스닥 신용잔고가 없음 → 전송 안 함")
        return False
    return _site_put_json(SITE_PATH, data, f"수급 지표 업데이트 {last.get('date', '')} (PC)",
                          f"수급 지표 (최신 {last.get('date')})")


def _krx_test_fetch():
    """KRX 로그인 + 최근 2주 외국인 보유 비중 조회 → ({시장: 일수}, 최신 날짜들)"""
    global _KRX_OPENER
    _KRX_OPENER = None
    _KRX_FOREIGN_STATE['fail_ts'] = 0
    end = datetime.date.today()
    got = {}
    for mkt, lb in (('STK', 'KOSPI'), ('KSQ', 'KOSDAQ')):
        rows = _fetch_krx_foreign_ratio(mkt, lb, (end - datetime.timedelta(days=14)).strftime('%Y%m%d'),
                                        end.strftime('%Y%m%d'))
        got[lb] = rows
        last = rows[-1] if rows else None
        print(f"  {lb}: {len(rows)}일" + (f" · 최신 {last['date']} {last['ratio']}%" if last else ''))
    return all(got.values())


def _gh_set_secrets(pairs):
    """GitHub Actions Secrets 저장 (github_token.txt에 Secrets 쓰기 권한이 있어야 함). 값은 출력하지 않는다."""
    token = _site_token()
    if not token:
        print("  github_token.txt 없음")
        return False
    try:
        from nacl import encoding, public
    except ImportError:
        import subprocess
        print("  암호화 모듈(PyNaCl) 설치 중...")
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'pynacl'], check=False)
        try:
            from nacl import encoding, public
        except ImportError:
            print("  PyNaCl 설치 실패")
            return False
    import base64
    try:
        key = _gh_api('GET', f'https://api.github.com/repos/{SITE_REPO}/actions/secrets/public-key', token)
    except urllib.error.HTTPError as e:
        print(f"  GitHub Secrets 접근 불가 (HTTP {e.code}) — 토큰에 Secrets 권한이 없음")
        return False
    box = public.SealedBox(public.PublicKey(key['key'].encode('utf-8'), encoding.Base64Encoder()))
    for name, val in pairs:
        enc = base64.b64encode(box.encrypt(val.encode('utf-8'))).decode('ascii')
        try:
            _gh_api('PUT', f'https://api.github.com/repos/{SITE_REPO}/actions/secrets/{name}', token,
                    {'encrypted_value': enc, 'key_id': key['key_id']})
        except urllib.error.HTTPError as e:
            print(f"  {name} 저장 실패 (HTTP {e.code}) — 토큰에 Secrets 쓰기 권한이 없음")
            return False
    print("  GitHub Secrets 저장 완료 (KRX_ID, KRX_PW) → PC가 꺼져 있어도 GitHub 서버가 직접 수집")
    return True


if __name__ == '__main__':
    if '--test-rs' in sys.argv:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        yahoo = YahooSession()
        rs_selftest()
    elif '--collect' in sys.argv:
        ok = collect_once(force='--force' in sys.argv)
        if _site_token():
            for fn in (push_site_kr_market, push_site_kr_foreign, push_site_kr_consensus, push_site_kr_rs):
                try:
                    fn()
                except Exception as e:
                    print(f"  [사이트] 전송 중 오류: {e}")
        sys.exit(0 if ok else 1)
    elif '--setup-site' in sys.argv:
        # 처음 한 번: GitHub 토큰 저장 + 바로 전송 테스트
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        import getpass
        print("\n  공개 사이트 전송 설정 (저장소: " + SITE_REPO + ")")
        print("  GitHub에서 만든 토큰을 붙여넣고 Enter (붙여넣어도 화면에는 안 보이는 게 정상)")
        try:
            tok = getpass.getpass('  토큰: ').strip()
        except Exception:
            tok = input('  토큰: ').strip()
        tok = _dedupe_token(tok)
        if tok:
            _safe_write_text(_SITE_TOKEN_FILE, tok + '\n')
            print("  → github_token.txt 저장 완료. 바로 전송해 봅니다...\n")
            yahoo = None
            ok = push_site_kr_market()
            print("\n  ✓ 설정 완료! 이제 매일 19:30 수집 때 자동으로 전송됩니다." if ok
                  else "\n  ✗ 전송 실패 — 위 메시지를 확인하세요.")
        else:
            print("  토큰이 비어 있어 취소했습니다.")
        try:
            input('\n  Enter를 누르면 창이 닫힙니다...')
        except Exception:
            pass
        sys.exit(0)
    elif '--test-fnguide' in sys.argv:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        for code in ('005930', '000660', '329180'):
            try:
                html = _fnguide_page(code)
                _safe_write_text(os.path.join(_SCRIPT_DIR, f'fnguide_{code}.html'), html)
                cons = fetch_fnguide_consensus(code)
                calc = ', '.join(f"{y}: {d.get('eps')}" for y, d in cons.items()) or '없음'
                print(f"  {code}: {len(html)}자 · 밴드 {'snpBandChartPER' in html} · 계산 {calc} → fnguide_{code}.html 저장")
            except Exception as e:
                print(f"  {code}: 실패 {e!r}")
            time.sleep(0.6)
        try:
            input('\n  Enter를 누르면 창이 닫힙니다...')
        except Exception:
            pass
        sys.exit(0)
    elif '--test-krx' in sys.argv:
        # krx_login.txt 확인용: 로그인 → 최근 2주 외국인 보유 비중 조회
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        ok = _krx_test_fetch()
        print("\n  ✓ KRX 로그인 수집 정상" if ok else "\n  ✗ KRX 수집 실패 — 위 메시지 확인")
        try:
            input('\n  Enter를 누르면 창이 닫힙니다...')
        except Exception:
            pass
        sys.exit(0)
    elif '--setup-krx' in sys.argv:
        # KRX 계정 입력 → krx_login.txt 저장 → 수집 테스트 → GitHub Secrets 저장 → 사이트 전송
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        import getpass
        print("\n  KRX 정보데이터시스템 계정 설정 (data.krx.co.kr 아이디 — 카카오 계정 아님)")
        kid = input('  KRX 아이디: ').strip()
        try:
            kpw = getpass.getpass('  KRX 비밀번호 (입력해도 화면에 안 보이는 게 정상): ')
        except Exception:
            kpw = input('  KRX 비밀번호: ')
        if kid and kpw:
            _safe_write_text(_KRX_LOGIN_FILE, kid + '\n' + kpw + '\n')
            print("  → krx_login.txt 저장\n")
            ok = _krx_test_fetch()
            if ok:
                print("\n  ✓ KRX 로그인 수집 정상\n")
                _gh_set_secrets([('KRX_ID', kid), ('KRX_PW', kpw)])
                try:
                    yahoo = YahooSession()
                    fetch_kr_foreign_ownership(force=True)
                    push_site_kr_foreign()
                except Exception as e:
                    print(f"  [사이트] 전송 중 오류: {e}")
            else:
                print("\n  ✗ KRX 수집 실패 — 아이디/비밀번호를 확인하고 다시 실행하세요")
        else:
            print("  아이디나 비밀번호가 비어 있어 취소했습니다.")
        try:
            input('\n  Enter를 누르면 창이 닫힙니다...')
        except Exception:
            pass
        sys.exit(0)
    elif '--push-site' in sys.argv:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        yahoo = None
        ok = push_site_kr_market()
        for fn in (push_site_kr_foreign, push_site_kr_consensus, push_site_kr_rs):
            try:
                fn()
            except Exception as e:
                print(f"  [사이트] 전송 중 오류: {e}")
        if '--pause' in sys.argv:
            try:
                input('\n  Enter를 누르면 창이 닫힙니다...')
            except Exception:
                pass
        sys.exit(0 if ok else 1)
    elif '--post-supply' in sys.argv:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        if '--log' in sys.argv:
            _redirect_log(os.path.join(SUPPLY_DIR, 'post.log'))
        try:
            ok = post_supply(force='--force' in sys.argv, dry_run='--dry-run' in sys.argv)
        except Exception:
            import traceback
            traceback.print_exc()
            ok = False
        if '--dry-run' not in sys.argv and _site_token():
            try:
                push_site_kr_rs(only_if_new=True)     # 19:30에 PC가 꺼져 있었던 날 보충
            except Exception as e:
                print(f"  [사이트] RS 전송 중 오류: {e}")
        sys.exit(0 if ok else 1)
    else:
        main()
