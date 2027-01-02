"""
한국 시장 거래대금 리포트 (GitHub Actions용)
네이버 금융 수집 → 텔레그램 전송 + 52주 신고가 데이터를 PythonAnywhere에 업로드
열쇠(토큰)는 전부 GitHub Secrets에서 환경변수로만 받는다. 이 저장소와 실행 기록은 공개이므로
토큰·계정 이름·수신자 번호를 코드나 출력에 남기지 않는다.

  python krx_flow.py          시험: 수집해서 화면에만 출력 (전송·업로드 안 함)
  python krx_flow.py --send   실제 전송 (한국 거래일이 아니면 보내지 않음)
  python krx_flow.py --now    휴일이어도 지금 전송 (마지막 거래일 값)
"""

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

# ⚙️ 설정
BOT_TOKEN = os.environ.get("KRX_BOT_TOKEN", "").strip()
CHAT_IDS = os.environ.get("KRX_CHAT_IDS", "").strip()       # 쉼표로 구분. 비우면 watchlist에서 읽음
FALLBACK_CHAT = os.environ.get("TG_CHAT_ID", "").strip()    # watchlist를 못 읽었을 때만 사용
PYTHONANYWHERE_USER = os.environ.get("PYTHONANYWHERE_USER", "").strip()
PYTHONANYWHERE_TOKEN = os.environ.get("PYTHONANYWHERE_TOKEN", "").strip()
PA_FILES = (f"https://www.pythonanywhere.com/api/v0/user/{PYTHONANYWHERE_USER}"
            f"/files/path/home/{PYTHONANYWHERE_USER}")

# 상승/하락 표시
ARROW_UP = "🔺"
ARROW_DOWN = "▼"

# ETF/우선주/스팩 제외 키워드 (거래대금 상위·52주 신고가 공용)
ETF_KEYWORDS = [
    "KODEX", "TIGER", "KOSEF", "KBSTAR", "ARIRANG",
    "ACE ", "SOL ", "HANARO", "KINDEX", "PLUS ",
    "파워", "TRUE", "FOCUS", "RISE ", "VITA",
    "스팩", "SPAC", "ETN",
]

MOBILE_UA = {"User-Agent": "Mozilla/5.0"}

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
})


# ─── 네이버 JSON API 공통 (2026-09 리뉴얼 대응) ────────────────────────────────
# finance.naver.com/sise/* 의 표 스크래핑이 'Npay 증권' SPA로 바뀌며 전부 죽었다.
# (sise_index / sise_quant / sise_group → table 0개)
# 화면이 실제로 호출하는 JSON API로 갈아탄다. 필드명은 바뀔 수 있으므로
# 이름을 하드코딩하지 않고 '키 이름 패턴'으로 찾는다.

_NAPI_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile Safari/604.1"),
    "Referer": "https://m.stock.naver.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

_TRDVAL_PAT = r"(accumulated)?trad(e|ing)_?value|거래대금"
_TRDVOL_PAT = r"(accumulated)?trad(e|ing)_?volume|거래량"
_RATIO_PAT = r"fluctuationsratio|changerate|rateofchange|등락"
_NAME_PAT = r"(group|industry|sector|stock)?name$|^name$"


def napi(url, timeout=10, retries=2):
    """네이버 JSON API 조회. 실패하면 None."""
    for attempt in range(retries + 1):
        try:
            r = session.get(url, headers=_NAPI_HEADERS, timeout=timeout)
            if r.status_code != 200:
                continue
            return r.json()
        except Exception:
            pass
    return None


def _as_num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip().replace(",", "").replace("+", "").replace("%", "")
        if re.fullmatch(r"-?\d+(\.\d+)?", t):
            return float(t)
    return None


def _scan(obj, pattern, want="num", depth=6):
    """중첩 JSON에서 키 이름이 pattern과 맞는 첫 값을 찾는다.
       네이버가 필드명을 바꿔도 따라가도록 이름 하드코딩을 피한다."""
    rx = re.compile(pattern, re.I)

    def walk(o, d):
        if d > depth:
            return None
        if isinstance(o, dict):
            for k, v in o.items():
                if rx.search(str(k)):
                    if want == "num":
                        n = _as_num(v)
                        if n is not None:
                            return n
                    elif isinstance(v, str) and v.strip():
                        return v.strip()
            # 네이버가 자주 쓰는 {"code": "필드명", "value": "값"} 형태도 인식
            label = next((str(o[k]) for k in ("code", "key", "name", "field", "type")
                          if isinstance(o.get(k), str)), None)
            if label and rx.search(label):
                for vk in ("value", "amount", "val", "text"):
                    v = o.get(vk)
                    if want == "num":
                        n = _as_num(v)
                        if n is not None:
                            return n
                    elif isinstance(v, str) and v.strip():
                        return v.strip()
            for v in o.values():
                got = walk(v, d + 1)
                if got is not None:
                    return got
        elif isinstance(o, list):
            for v in o[:50]:
                got = walk(v, d + 1)
                if got is not None:
                    return got
        return None

    return walk(obj, 0)


def _to_million(raw, lo=200000, hi=300000000):
    """거래대금 원시값 → 백만원 환산.
       네이버가 어떤 단위로 주는지 문서화돼 있지 않아, 하루 거래대금이
       0.2조~300조 범위에 들어오는 배율을 택한다(단위 오인 방지)."""
    if not raw or raw <= 0:
        return None, None
    for mult, label in ((1 / 1000000, "원"), (1 / 1000, "천원"),
                        (1, "백만원"), (100, "억원"), (1000000, "조원")):
        m = raw * mult
        if lo <= m <= hi:
            return m, label
    return None, None


def _naver_text(resp):
    """네이버 레거시 HTML: 한글이 가장 많이 살아나는 인코딩으로 디코드."""
    raw = resp.content
    best, best_score = None, -1
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            txt = raw.decode(enc, errors="ignore")
        except Exception:
            continue
        score = len(re.findall(r"[가-힣]", txt[:200000]))
        if score > best_score:
            best, best_score = txt, score
    return best or ""


def is_excluded_name(name):
    """ETF/스팩/우선주 등 제외 대상 여부"""
    if any(kw in name for kw in ETF_KEYWORDS):
        return True
    return name.endswith(("우", "우B", "우C"))


def parse_number(text):
    try:
        return int(str(text).strip().replace(",", ""))
    except (ValueError, TypeError):
        return 0


def parse_float(text):
    try:
        cleaned = str(text).strip().replace(",", "").replace("%", "").replace("+", "")
        return float(cleaned)
    except (ValueError, TypeError):
        return 0.0


# ─── 시장 전체 거래대금 ───────────────────────────────────────────────────────

_KR_UNIT_TO_MILLION = {"조": 1000000, "억": 100, "백만": 1, "천": 0.001, "": 0.000001}


def _kr_amount_to_million(text):
    """'19,389,565백만' / '1조 9,389억' / '5344273000000' 같은 금액 문자열 → 백만원."""
    if text is None:
        return None
    t = str(text).replace(",", "").replace(" ", "").replace("원", "")
    parts = re.findall(r"(\d+(?:\.\d+)?)(조|억|백만|천)?", t)
    if not parts:
        return None
    return sum(float(n) * _KR_UNIT_TO_MILLION[u] for n, u in parts)


def get_market_total(code):
    """시장 전체 거래대금(백만원).
       index/{code}/integration 응답의 totalInfos 중 code='accumulatedTradingValue'
       (예: '19,389,565백만')만 읽는다.
       ※ 응답 안의 enrollStocks(구성종목 목록)에도 같은 이름의 필드가 있어서
         키 이름 패턴으로 찾으면 1위 종목(삼성전자·알테오젠) 거래대금을 잘못 집는다."""
    url = f"https://m.stock.naver.com/api/index/{code}/integration"
    data = napi(url)
    if isinstance(data, dict) and str(data.get("itemCode", code)).upper() == code:
        infos = {i.get("code"): i.get("value") for i in (data.get("totalInfos") or [])
                 if isinstance(i, dict)}
        million = _kr_amount_to_million(infos.get("accumulatedTradingValue"))
        if million and million > 0:
            vol_text = str(infos.get("accumulatedTradingVolume") or "")
            vol = _as_num(re.sub(r"[^\d.]", "", vol_text)) or 0
            if "천주" in vol_text:
                vol *= 1000
            print(f"  {code}: {million / 1000000:.2f}조원 [지수 API totalInfos · {infos.get('accumulatedTradingValue')}]")
            return {"volume": int(vol), "trdval_million": int(million)}
    print(f"  {code}: 지수 API에서 시장 거래대금을 읽지 못함 → 종목 합계로 대체")
    return {"volume": 0, "trdval_million": 0}


# ─── 투자자별 매매동향 ───────────────────────────────────────────────────────

def _inv_cells(tag, tr):
    return [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", c))
            for c in re.findall(rf"<{tag}[^>]*>(.*?)</{tag}>", tr, re.DOTALL)]


def _parse_investor_first_row(html, label=""):
    """일별 매매동향 표의 최근 1행. 헤더에서 개인/외국인/기관 컬럼 위치를 찾고,
       못 찾으면 숫자 순서(개인/외국인/기관)로 되돌아간다."""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.DOTALL)

    colmap = {}
    for tr in rows:
        head = _inv_cells("th", tr)
        if not head:
            continue
        for idx, h in enumerate(head):
            if "개인" in h:
                colmap.setdefault("individual", idx)
            elif "외국인" in h and "기타" not in h:
                colmap.setdefault("foreign", idx)
            elif "기관" in h:
                colmap.setdefault("institution", idx)
        if len(colmap) == 3:
            break

    for tr in rows:
        if not re.search(r"\d{2,4}[.\-/]\d{2}[.\-/]\d{2}", tr):
            continue
        tds = _inv_cells("td", tr)
        if len(tds) < 4:
            continue
        vals = []
        for t in tds:
            t2 = t.replace(",", "").replace("+", "")
            vals.append(float(t2) if re.fullmatch(r"-?\d+(\.\d+)?", t2) else None)
        nums = [v for v in vals if v is not None]
        if len(nums) < 3:
            continue

        data, how = {}, "헤더"
        if len(colmap) == 3 and max(colmap.values()) < len(vals) \
                and all(vals[c] is not None for c in colmap.values()):
            for k, c in colmap.items():
                data[k] = int(vals[c])
        else:
            how = "순서추정"
            data = {"individual": int(nums[0]), "foreign": int(nums[1]),
                    "institution": int(nums[2])}
        date_m = re.search(r"(\d{2,4})[.\-/](\d{2})[.\-/](\d{2})", tr)
        date_s = ".".join(date_m.groups()) if date_m else "?"
        print(f"    [{label}] {date_s} {how} · 원시 {nums[:6]}")
        return data
    return {}


def _investor_from_index(code, label):
    """지수 API의 투자자별 순매수(억원). 반환 (값, 기준일)"""
    for path in ("integration", "trend"):
        data = napi(f"https://m.stock.naver.com/api/index/{code}/{path}")
        d = data.get("dealTrendInfo") if isinstance(data, dict) and data.get("dealTrendInfo") else data
        if isinstance(d, list):
            d = d[0] if d else None
        if not isinstance(d, dict):
            continue
        v = {k: _as_num(d.get(f)) for k, f in (("individual", "personalValue"),
                                               ("foreign", "foreignValue"),
                                               ("institution", "institutionalValue"))}
        if all(x is not None for x in v.values()):
            day = str(d.get("bizdate") or "")
            print(f"    [{label}] 지수 API({path}) {day} {v}")
            return {k: int(x) for k, x in v.items()}, day
    return {}, ""


def _investor_from_table(sosok, label, day):
    """기존 '일별 매매동향' 표 (예비 경로)"""
    url = ("https://finance.naver.com/sise/investorDealTrendDay.naver"
           f"?bizdate={day}&sosok={sosok}&page=1")
    try:
        r = session.get(url, timeout=10)
        html = _naver_text(r)
        row = _parse_investor_first_row(html, label)
        if not row:
            print(f"    [{label}] 표 {day}: HTTP {r.status_code} · {len(html)}자 · 표 행 {html.count('<tr')}")
        return row
    except Exception as e:
        print(f"    [{label}] 표 {day}: {type(e).__name__}")
        return {}


def get_investor_flow(day=None, compare=False):
    """투자자별 매매동향(억원)."""
    day = day or datetime.now().strftime("%Y%m%d")
    result = {}
    for key, code, sosok in (("kospi", "KOSPI", "01"), ("kosdaq", "KOSDAQ", "02")):
        row, _ = _investor_from_index(code, code)
        if compare or not row:
            old = _investor_from_table(sosok, code, day)
            row = row or old
        result[key] = row
    return result


# ─── 거래대금 상위 종목 ───────────────────────────────────────────────────────

def _stock_row(s, market):
    code = str(s.get("itemCode") or s.get("stockCode") or s.get("code") or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return None
    if s.get("stockEndType") and s.get("stockEndType") != "stock":
        return None          # ETF/ETN/코넥스 등 제외
    name = (s.get("stockName") or s.get("itemName") or "").strip()
    if not name or is_excluded_name(name):
        return None
    return {
        "code": code, "name": name, "market": market,
        "price": int(_as_num(s.get("closePrice")) or 0),
        "change_pct": float(_as_num(s.get("fluctuationsRatio")) or 0.0),
        "_raw": _scan(s, _TRDVAL_PAT, depth=2),
    }


def fetch_market_stocks(market, max_pages=30):
    """전 종목 수집 (m.stock.naver.com JSON). sise_quant.naver HTML 대체.
       반환: (리포트용 종목 rows[ETF·우선주·스팩 제외], 시장 전체 주식 코드[ETF·ETN만 제외])
       ※ 시장 전체 코드는 NXT 거래대금을 시장 합계에 더할 때 쓴다."""
    out, all_codes, seen, page_len = [], [], set(), None
    for page in range(1, max_pages + 1):
        url = (f"https://m.stock.naver.com/api/stocks/marketValue/{market}"
               f"?page={page}&pageSize=100")
        data = napi(url)
        items = (data or {}).get("stocks") if isinstance(data, dict) else data
        if not items:
            break
        new = 0
        for it in items:
            code = str(it.get("itemCode") or it.get("stockCode") or it.get("code") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            new += 1
            if (it.get("stockEndType") or "stock") == "stock":
                all_codes.append(code)
            row = _stock_row(it, market)
            if row:
                out.append(row)
        if new == 0:
            break
        if page_len is None:
            page_len = len(items)
        if len(items) < page_len:
            break
    return out, all_codes


def scale_trdval(rows, label=""):
    """종목 거래대금 원시값 → 백만원.
       단위가 문서화돼 있지 않아, '합계가 시장 거래대금 범위'에 들어오는
       배율을 골라 전 종목에 동일 적용한다."""
    raws = [r["_raw"] for r in rows if r.get("_raw")]
    if not raws:
        print(f"  {label}: 거래대금 필드를 찾지 못함")
        return 0
    total_m, unit = _to_million(sum(raws))
    if total_m is None:
        print(f"  {label}: 거래대금 단위 판별 실패 (합계 원시값 {sum(raws):,.0f})")
        return 0
    mult = total_m / sum(raws)
    for r in rows:
        r["trdval_million"] = int((r.get("_raw") or 0) * mult)
    print(f"  {label}: {len(rows)}종목 · 합계 {total_m / 1000000:.2f}조원 "
          f"[원시단위 {unit}]")
    return int(total_m)


def get_top_stocks(sosok, pages=6):
    """반환: (종목 rows[KRX 거래대금], 시장 전체 주식 코드). NXT는 main에서 더한다."""
    market = "KOSPI" if sosok == 0 else "KOSDAQ"
    rows, all_codes = fetch_market_stocks(market)
    scale_trdval(rows, market)
    rows = [r for r in rows if r.get("trdval_million", 0) > 0]
    for r in rows:
        r["krx_million"] = r["trdval_million"]
    rows.sort(key=lambda x: x["trdval_million"], reverse=True)
    return rows, all_codes


# ─── NXT(넥스트레이드) 거래대금 ───────────────────────────────────────────────

POLLING_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/"


def fetch_nxt_values(codes, label="", batch=100):
    """종목별 NXT 거래대금(백만원) {code: 값}.
       polling API의 integratedPriceInfo(KRX+NXT 통합) − KRX 거래대금으로 계산한다.
       NXT에서 거래되지 않는 종목은 integratedPriceInfo가 없어 0.
       한 번에 최대 100종목까지 조회된다(2026-09 확인)."""
    out, failed, with_nxt = {}, 0, 0
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        data = napi(POLLING_URL + ",".join(chunk))
        datas = data.get("datas") if isinstance(data, dict) else None
        if not datas:
            failed += len(chunk)
            continue
        for d in datas:
            code = str(d.get("itemCode") or "").strip()
            if not code:
                continue
            krx = _as_num(d.get("accumulatedTradingValueRaw")) or 0
            integ = _as_num((d.get("integratedPriceInfo") or {}).get("accumulatedTradingValueRaw"))
            nxt_million = max((integ or krx) - krx, 0) / 1000000   # 원 → 백만원
            out[code] = int(nxt_million)
            if nxt_million > 0:
                with_nxt += 1
    total = sum(out.values())
    msg = (f"  {label}: NXT 거래 {with_nxt}/{len(codes)}종목 · "
           f"NXT 합계 {total / 1000000:.2f}조원")
    if failed:
        msg += f"  ⚠️ 조회 실패 {failed}종목"
    print(msg)
    return out


# ─── 업종별 등락률 ────────────────────────────────────────────────────────────

def get_sectors():
    """업종 등락률. sise_group.naver HTML이 죽어 JSON API 사용.
       페이지 파라미터를 서버가 무시할 수 있어 page/startIdx 둘 다 시도."""
    def collect(mode):
        out, seen, page_len = [], set(), None
        idx = 0 if mode == "startIdx" else 1
        for _ in range(20):
            if mode == "page":
                q = f"?page={idx}&pageSize=100"
            elif mode == "startIdx":
                q = f"?startIdx={idx}&pageSize=100"
            else:
                q = ""
            data = napi(f"https://m.stock.naver.com/api/stocks/industry{q}")
            groups = (data or {}).get("groups") if isinstance(data, dict) else data
            if not groups:
                break
            new = 0
            for g in groups:
                name = (g.get("groupName") or g.get("industryName")
                        or _scan(g, _NAME_PAT, "str", depth=2) or "").strip()
                rate = _scan(g, _RATIO_PAT, depth=2)
                key = str(g.get("no") or name)
                if not name or rate is None or key in seen:
                    continue
                seen.add(key)
                out.append({"name": name, "change_pct": round(float(rate), 2)})
                new += 1
            if new == 0 or mode is None:
                break
            if page_len is None:
                page_len = len(groups)
            if len(groups) < page_len:
                break
            idx += len(groups) if mode == "startIdx" else 1
        return out

    best = []
    for mode in ("page", "startIdx", None):
        got = collect(mode)
        if len(got) > len(best):
            best = got
        if len(best) >= 60:
            break
    return best


# ─── 52주 신고가 근접 종목 ────────────────────────────────────────────────────

def _fetch_market_value_stocks(market, pages):
    """시총 상위 종목 리스트 (네이버 모바일 API)"""
    found = []
    for page in range(1, pages + 1):
        try:
            url = f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=20"
            r = requests.get(url, headers=MOBILE_UA, timeout=10)
            if r.status_code != 200:
                continue
            for s in r.json().get("stocks", []):
                if s.get("stockEndType") != "stock":
                    continue
                name = s.get("stockName", "")
                if is_excluded_name(name):
                    continue
                try:
                    found.append({
                        "code": s["itemCode"],
                        "name": name,
                        "market": market,
                        "price": int(s["closePrice"].replace(",", "")),
                        "change_pct": float(s["fluctuationsRatio"]),
                    })
                except (KeyError, ValueError):
                    pass
        except Exception as e:
            print(f"  {market} 시총 페이지 {page} 실패: {e}")
    return found


def _fetch_52w_detail(stock):
    """개별 종목의 52주 고가/저가 조회 → ratio 채워서 반환 (실패 시 None)"""
    try:
        url = f"https://m.stock.naver.com/api/stock/{stock['code']}/integration"
        r = requests.get(url, headers=MOBILE_UA, timeout=5)
        if r.status_code != 200:
            return None
        text = str(r.json())
        match_high = re.search(r"highPriceOf52Weeks.*?'value':\s*'([\d,]+)'", text)
        match_low = re.search(r"lowPriceOf52Weeks.*?'value':\s*'([\d,]+)'", text)
        if not match_high:
            return None
        high52 = int(match_high.group(1).replace(",", ""))
        low52 = int(match_low.group(1).replace(",", "")) if match_low else 0
        if high52 <= 0:
            return None
        stock["high52"] = high52
        stock["low52"] = low52
        stock["ratio"] = round(stock["price"] / high52 * 100, 1)
        return stock
    except Exception:
        return None


def get_near_52w_high(threshold=90, max_workers=8):
    """시총 상위 종목 중 52주 신고가 근접(threshold% 이상) 종목 조회 (병렬)"""
    all_stocks = []
    for market, pages in (("KOSPI", 5), ("KOSDAQ", 3)):
        all_stocks.extend(_fetch_market_value_stocks(market, pages))
    print(f"  시총 상위 종목: {len(all_stocks)}개")

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        detailed = [s for s in ex.map(_fetch_52w_detail, all_stocks) if s]

    near_high = [s for s in detailed if s["ratio"] >= threshold]
    near_high.sort(key=lambda x: x["ratio"], reverse=True)
    print(f"  52주 신고가 근접({threshold}%이상): {len(near_high)}개")
    return near_high


# ─── 리포트 생성 ──────────────────────────────────────────────────────────────

def fmt_krw(val_million):
    if val_million >= 1000000:
        return f"{val_million / 1000000:.1f}조원"
    elif val_million >= 100:
        return f"{val_million / 100:,.0f}억원"
    else:
        return f"{val_million:,}백만원"


def fmt_flow(val):
    return f"+{val:,}억" if val >= 0 else f"{val:,}억"


def fmt_change(chg):
    """등락률 → '▼-1.23%' / '🔺+1.23%' 형식"""
    arrow = ARROW_UP if chg >= 0 else ARROW_DOWN
    sign = "+" if chg >= 0 else ""
    return f"{arrow}{sign}{chg:.2f}%"


def build_report(kospi_market, kosdaq_market, investor, all_stocks, sectors, nxt_ok=True, traded=""):
    kospi_val = kospi_market["trdval_million"]
    kosdaq_val = kosdaq_market["trdval_million"]
    total_val = kospi_val + kosdaq_val
    kospi_pct = kospi_val / total_val * 100 if total_val > 0 else 0
    kosdaq_pct = kosdaq_val / total_val * 100 if total_val > 0 else 0
    today = datetime.now().strftime("%Y-%m-%d %H:%M")
    old = bool(traded) and traded[:10] != today[:10]
    if old:
        today = f"{traded[:10]} 마감"

    lines = [
        f"📊 시장 거래대금 현황 ({today})",
        ("KRX+NXT 통합 기준" if nxt_ok else "KRX 본장 기준 (NXT 조회 실패)")
        + " | ETF·우선주·스팩 제외",
        "",
        "🏛️ 시장별 거래대금" + ("" if old else " (오늘)"),
        f"  코스피: {fmt_krw(kospi_val)}  ({kospi_pct:.1f}%)",
        f"  코스닥: {fmt_krw(kosdaq_val)}  ({kosdaq_pct:.1f}%)",
        f"  합계: {fmt_krw(total_val)}",
    ]

    ki = investor.get("kospi", {})
    di = investor.get("kosdaq", {})
    if ki or di:
        lines.append("")
        lines.append("💰 투자자별 매매동향")
        lines.append("━━━━━━━━━━━━━━━━")
        if ki:
            lines.append(f"  코스피: 개인 {fmt_flow(ki.get('individual', 0))} | 외국인 {fmt_flow(ki.get('foreign', 0))} | 기관 {fmt_flow(ki.get('institution', 0))}")
        if di:
            lines.append(f"  코스닥: 개인 {fmt_flow(di.get('individual', 0))} | 외국인 {fmt_flow(di.get('foreign', 0))} | 기관 {fmt_flow(di.get('institution', 0))}")
        if ki and di:
            lines.append(f"  합계:   개인 {fmt_flow(ki.get('individual', 0) + di.get('individual', 0))} | 외국인 {fmt_flow(ki.get('foreign', 0) + di.get('foreign', 0))} | 기관 {fmt_flow(ki.get('institution', 0) + di.get('institution', 0))}")

    if sectors:
        lines.append("")
        lines.append("📊 업종별 등락률 (상위 10개)")
        lines.append("━━━━━━━━━━━━━━━━")
        sorted_sectors = sorted(sectors, key=lambda x: abs(x["change_pct"]), reverse=True)
        for s in sorted_sectors[:10]:
            lines.append(f"• {s['name']}: {fmt_change(s['change_pct'])}")

    if all_stocks:
        lines.append("")
        lines.append("🔥 거래대금 상위 20위")
        lines.append("━━━━━━━━━━━━━━━━")
        for i, s in enumerate(all_stocks[:20], 1):
            chg = s["change_pct"]
            arrow = ARROW_UP if chg >= 0 else ARROW_DOWN
            sign = "+" if chg >= 0 else ""
            lines.append(
                f"{i}. {s['name']}  {s['market']}\n"
                f"   {arrow} {s['price']:,}원 ({sign}{chg:.2f}%) | "
                f"{fmt_krw(s['trdval_million'])}"
            )

    return "\n".join(lines)


# ─── 텔레그램 전송 ────────────────────────────────────────────────────────────

def get_user_ids():
    if CHAT_IDS:
        return [int(x) for x in re.findall(r"-?\d+", CHAT_IDS)]
    if PYTHONANYWHERE_TOKEN and PYTHONANYWHERE_USER:
        try:
            r = requests.get(f"{PA_FILES}/watchlist.json",
                             headers={"Authorization": f"Token {PYTHONANYWHERE_TOKEN}"}, timeout=15)
            if r.status_code == 200:
                return [int(uid) for uid in r.json().keys()]
            print(f"  watchlist 조회 실패: HTTP {r.status_code}")
        except Exception as e:
            print(f"  watchlist 조회 실패: {type(e).__name__}")
    return [int(FALLBACK_CHAT)] if re.fullmatch(r"-?\d+", FALLBACK_CHAT) else []


def send_telegram(report, user_ids):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    success = 0
    for n, uid in enumerate(user_ids, 1):
        ok = True
        for i in range(0, len(report), 4000):
            sent = False
            for attempt in range(3):
                try:
                    r = requests.post(url, data={"chat_id": uid, "text": report[i:i + 4000]}, timeout=15)
                    if r.status_code == 200 and r.json().get("ok"):
                        sent = True
                        break
                    print(f"  수신자 {n}: HTTP {r.status_code}")
                    if r.status_code in (400, 401, 403, 404):
                        break
                except requests.ConnectionError as e:
                    print(f"  수신자 {n}: {type(e).__name__}")
                except Exception as e:      # 시간 초과는 이미 전달됐을 수 있어 다시 보내지 않음
                    print(f"  수신자 {n}: {type(e).__name__}")
                    break
                time.sleep(3 * (attempt + 1))
            ok = ok and sent
        success += ok
    print(f"  전송 {success}/{len(user_ids)}명")
    return success


def upload_to_pythonanywhere(filepath, remote_name):
    if not (PYTHONANYWHERE_TOKEN and PYTHONANYWHERE_USER):
        return False
    try:
        api_url = f"{PA_FILES}/{remote_name}"
        headers = {"Authorization": f"Token {PYTHONANYWHERE_TOKEN}"}
        with open(filepath, "rb") as f:
            r = requests.post(api_url, headers=headers, files={"content": f}, timeout=30)
        return r.status_code in (200, 201)
    except Exception as e:
        print(f"  업로드 오류: {type(e).__name__}")
        return False


# ─── 거래일 ─────────────────────────────────────────────────────────────────

def last_trade_time():
    """코스피 지수의 마지막 체결 시각 (예: 2026-12-30T15:33:00+09:00)"""
    d = napi("https://m.stock.naver.com/api/index/KOSPI/basic")
    return str((d or {}).get("localTradedAt") or "")


# ─── 메인 ─────────────────────────────────────────────────────────────────────

def main():
    now_mode = "--now" in sys.argv
    send = now_mode or "--send" in sys.argv
    now = datetime.now()
    traded = last_trade_time()
    print(f"코스피 마지막 체결: {traded or '확인 못함'} · {'전송' if send else '시험(전송 안 함)'}")
    if send and not now_mode and traded and traded[:10] != now.strftime("%Y-%m-%d"):
        print("오늘은 거래일이 아니라 보내지 않음")
        return 0
    print(f"📊 한국 시장 데이터 수집 + 전송 ({now.strftime('%Y-%m-%d %H:%M')})")
    output_dir = os.path.dirname(os.path.abspath(__file__))

    # 1. 종목별 거래대금 (시장 합계의 대체 재료이기도 해서 먼저 수집)
    print("\n🔥 종목별 거래대금 수집 (KRX)...")
    kospi_stocks, kospi_codes = get_top_stocks(0)
    kosdaq_stocks, kosdaq_codes = get_top_stocks(1)

    # 1-1. NXT 거래대금 → 종목·시장 모두 KRX+NXT 통합으로 맞춘다
    print("\n🔀 NXT 거래대금 수집...")
    nxt = {}
    nxt.update(fetch_nxt_values(kospi_codes, "KOSPI"))
    nxt.update(fetch_nxt_values(kosdaq_codes, "KOSDAQ"))
    nxt_ok = any(v > 0 for v in nxt.values())
    if not nxt_ok:
        print("  ⚠️ NXT 거래대금을 읽지 못함 → KRX 기준으로만 집계")

    all_stocks = kospi_stocks + kosdaq_stocks
    for st in all_stocks:
        st["nxt_million"] = nxt.get(st["code"], 0)
        st["trdval_million"] = st["krx_million"] + st["nxt_million"]
    all_stocks.sort(key=lambda x: x["trdval_million"], reverse=True)

    # 2. 시장 전체 거래대금 — 지수 API(KRX) 우선, 없으면 종목 합계로 대체 + NXT 합계
    print("\n🏛️  시장 전체 거래대금...")
    kospi_market = get_market_total("KOSPI")
    kosdaq_market = get_market_total("KOSDAQ")
    for mkt, rows, codes, label in ((kospi_market, kospi_stocks, kospi_codes, "코스피"),
                                    (kosdaq_market, kosdaq_stocks, kosdaq_codes, "코스닥")):
        if not mkt["trdval_million"] and rows:
            mkt["trdval_million"] = sum(r["krx_million"] for r in rows)
            print(f"  {label}: 종목 합계 {mkt['trdval_million'] / 1000000:.2f}조원 "
                  f"(지수 API 대체 — ETF·우선주 제외분만큼 실제보다 작음)")
        mkt["krx_million"] = mkt["trdval_million"]
        mkt["nxt_million"] = sum(nxt.get(c, 0) for c in codes)
        mkt["trdval_million"] = mkt["krx_million"] + mkt["nxt_million"]
        print(f"  {label}: KRX {mkt['krx_million'] / 1000000:.2f}조 + "
              f"NXT {mkt['nxt_million'] / 1000000:.2f}조 = 통합 {mkt['trdval_million'] / 1000000:.2f}조원")

    # 3. 투자자별 매매동향
    print("\n💰 투자자별 매매동향...")
    investor = get_investor_flow(traded[:10].replace("-", "") or None, compare=not send)
    ki = investor.get("kospi", {})
    di = investor.get("kosdaq", {})
    if ki:
        print(f"  코스피: 개인 {ki.get('individual', 0):+,}억 | 외국인 {ki.get('foreign', 0):+,}억 | 기관 {ki.get('institution', 0):+,}억")
    if di:
        print(f"  코스닥: 개인 {di.get('individual', 0):+,}억 | 외국인 {di.get('foreign', 0):+,}억 | 기관 {di.get('institution', 0):+,}억")


    # 4. 업종별 등락률
    print("\n📊 업종별 등락률...")
    sectors = get_sectors()
    print(f"  업종 수: {len(sectors)}개")

    # 5. 52주 신고가 근접 종목
    print("\n🏆 52주 신고가 근접 종목 조회...")
    near_high = get_near_52w_high()

    # 6. 거래대금 리포트 생성 + 전송
    report = build_report(kospi_market, kosdaq_market, investor, all_stocks, sectors, nxt_ok, traded)
    print("\n" + report)

    missing = [n for n, v in (("시장 합계", kospi_market["trdval_million"] and kosdaq_market["trdval_million"]),
                              ("종목", all_stocks), ("넥스트레이드", nxt_ok), ("매매동향", ki and di),
                              ("업종", sectors), ("52주 신고가", near_high)) if not v]
    print("\n수집 점검: " + ("모두 정상" if not missing else "실패 → " + ", ".join(missing)))
    if not send:
        print("신고가 근접 상위: " + ", ".join(f"{s['name']} {s['ratio']}%" for s in near_high[:10]))
        return 1 if missing else 0
    if not all_stocks:
        print("종목 수집 실패 → 보내지 않음")
        return 1

    print("\n📤 텔레그램 전송 (거래대금)...")
    user_ids = get_user_ids()
    sent = send_telegram(report, user_ids) if (BOT_TOKEN and user_ids) else 0
    if not sent:
        print("  ⚠️ 전송하지 못함 (봇 토큰 또는 수신자 확인 필요)")

    # 7. JSON 저장 + 업로드 (52주 신고가 데이터)
    high_data = {
        "timestamp": now.isoformat(),
        "date": now.strftime("%Y-%m-%d"),
        "near_high": near_high[:30],
    }
    high_file = os.path.join(output_dir, "krx_high.json")
    with open(high_file, "w", encoding="utf-8") as f:
        json.dump(high_data, f, ensure_ascii=False, indent=2)
    print(f"\n💾 신고가 데이터 저장: {high_file}")

    # PythonAnywhere 업로드
    print("📤 PythonAnywhere 업로드...")
    if upload_to_pythonanywhere(high_file, "krx_high.json"):
        print("  ✅ krx_high.json 업로드 성공")
    else:
        print("  ⚠️ 업로드 실패 또는 토큰 미설정")

    print("\n✅ 완료!")
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
