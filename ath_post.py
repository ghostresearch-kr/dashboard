# -*- coding: utf-8 -*-
"""52주 신고가 카드 → 텔레그램 (GitHub Actions에서 데이터 수집 직후 실행)

  python ath_post.py --check   보낼 새 기준일이 있으면 0, 없으면 1 (토큰이 없어도 1)
  python ath_post.py           카드 이미지를 만들어 텔레그램으로 전송 → 상태 파일에 기준일 기록
  python ath_post.py --preview DIR   전송 없이 카드 이미지만 DIR에 저장 (모든 시장)

한국(코스피·코스닥)은 종가 확정 후, 미국(S&P 500·나스닥 100)은 정규장 마감 후의
새 기준일이 ath.json에 생기면 한 번씩 보낸다. 한국 장 마감 뒤에는 투자자별 매매동향 카드,
그날의 히트맵(한국 증시) 화면, RS 섹터 강도 화면도 한 번씩 보낸다.
미국 장 마감 뒤에는 S&P 500·나스닥 100 히트맵 화면도 한 장씩 보낸다.
브랜드 트렌드(구글 트렌드)는 지난주 확정치가 들어오면 상승 추세·하락 추세 카드를 한 장씩 보낸다. 수급 지표 카드처럼 '나에게' 보내고
확인 후 채널로 전달하는 흐름. 상태: docs/data/ath-post.json {"kr": 날짜, "us": 날짜}
환경변수: TG_BOT_TOKEN, TG_CHAT_ID (저장소 Secrets)
"""
import datetime
import html
import json
import math
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
ATH = os.path.join(ROOT, 'docs', 'data', 'ath.json')
STATE = os.path.join(ROOT, 'docs', 'data', 'ath-post.json')
GROUPS = {'kr': [('KOSPI', '코스피'), ('KOSDAQ', '코스닥')],
          'us': [('SPX', 'S&P 500'), ('NDX', '나스닥 100')]}
MAX_ROWS = 30
MINUS = '−'


def _read(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _config():
    tok = os.environ.get('TG_BOT_TOKEN', '').strip()
    chat = os.environ.get('TG_CHAT_ID', '').strip()
    return (tok, chat) if ':' in tok and chat.lstrip('-').isdigit() else (None, None)


def pending(data, state):
    """보낼 그룹 → 기준일. 두 시장이 같은 날짜로 채워졌고 지난번보다 새로울 때만."""
    mk = (data or {}).get('markets') or {}
    out = {}
    for g, pair in GROUPS.items():
        ds = {(mk.get(k) or {}).get('date') for k, _ in pair}
        if len(ds) != 1 or None in ds or not all((mk.get(k) or {}).get('n') for k, _ in pair):
            continue
        d = ds.pop()
        if d > state.get(g, ''):
            out[g] = d
    return out


# ---------- 카드 HTML ----------
GHOST_DARK = ('<svg viewBox="-4 -4 128 148" width="55" height="64" aria-hidden="true">'
              '<path d="M10,60 A50,50 0 0 1 110,60 L110,120 A16.667,16.667 0 0 1 76.667,120 A16.667,16.667 0 0 1 43.333,120 A16.667,16.667 0 0 1 10,120 Z" fill="#F2F4F8"/>'
              '<ellipse cx="40" cy="62" rx="7" ry="10" fill="#0D1117"/><line x1="87" y1="72" x2="102" y2="88" stroke="#FF8A3D" stroke-width="9" stroke-linecap="round"/>'
              '<circle cx="77" cy="61" r="15" fill="#0D1117" stroke="#FF8A3D" stroke-width="6"/>'
              '<polyline points="68,67 74,60 79,64 86,55" fill="none" stroke="#FF8A3D" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/></svg>')
GHOST_SAY = ('<svg viewBox="-4 -4 128 148" width="58" height="67" aria-hidden="true" style="flex-shrink:0">'
             '<path d="M10,60 A50,50 0 0 1 110,60 L110,120 A16.667,16.667 0 0 1 76.667,120 A16.667,16.667 0 0 1 43.333,120 A16.667,16.667 0 0 1 10,120 Z" fill="#0D1117"/>'
             '<ellipse cx="40" cy="62" rx="7" ry="10" fill="#fff"/><line x1="87" y1="72" x2="102" y2="88" stroke="#FF8A3D" stroke-width="9" stroke-linecap="round"/>'
             '<circle cx="77" cy="61" r="15" fill="#fff" stroke="#FF8A3D" stroke-width="6"/>'
             '<polyline points="68,67 74,60 79,64 86,55" fill="none" stroke="#FF8A3D" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/></svg>')

CSS = """
@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.min.css');
*{margin:0;padding:0;box-sizing:border-box}
html,body{width:1080px;background:#F3F4F7;color:#0D1117;
  font-family:'Pretendard','Noto Sans KR','Malgun Gothic','Apple SD Gothic Neo',sans-serif;-webkit-font-smoothing:antialiased}
.wrap{padding:56px;display:flex;flex-direction:column;gap:28px}
.head{display:flex;align-items:center;gap:22px}
.logo{width:92px;height:92px;border-radius:50%;background:#0D1117;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.ttl{flex:1;display:flex;flex-direction:column;gap:6px}
.ttl h1{font-size:44px;font-weight:800;letter-spacing:-0.02em;line-height:1.15}
.ttl .d{font-size:24px;color:#5B6472}
.brand{font-size:24px;letter-spacing:-0.01em}.brand b{font-weight:800}
.say{background:#FFF1E7;border-radius:24px;padding:24px 28px;display:flex;align-items:center;gap:20px}
.say .k{font-size:21px;font-weight:700;color:#B4470E;margin-bottom:6px}
.say p{font-size:28px;line-height:1.5}.say b{font-weight:700;color:#B4470E}
.say b.cu{color:#D92D3A}.say b.cd{color:#2563D9}
.tb{background:#fff;border-radius:24px;padding:10px 24px 14px;box-shadow:0 1px 3px rgba(13,17,23,.08)}
table{width:100%;border-collapse:collapse;table-layout:fixed}
th{font-size:20px;font-weight:600;color:#5B6472;text-align:right;padding:16px 6px 12px;border-bottom:1px solid #E6E8EC}
td{font-size:27px;text-align:right;padding:15px 6px;border-bottom:1px solid #F0F1F4;white-space:nowrap;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:none}
th.l,td.l{text-align:left}
td.no{color:#9AA3B2;font-size:22px}
td.nm b{display:block;font-weight:700;overflow:hidden;text-overflow:ellipsis}
td.nm small{display:block;font-size:19px;color:#5B6472;margin-top:3px;overflow:hidden;text-overflow:ellipsis}
td.mu{color:#5B6472;font-size:24px}
.cu{color:#D92D3A;font-weight:700}.cd{color:#2563D9;font-weight:700}.cz{color:#5B6472}
td.more{text-align:center;color:#5B6472;font-size:23px}
.none{font-size:28px;color:#5B6472;text-align:center;padding:40px 0}
.foot{display:flex;justify-content:flex-end;font-size:19px}
.foot .r{font-weight:800;letter-spacing:.12em;color:#0D1117}
"""


def _date_ko(iso):
    d = datetime.date.fromisoformat(iso)
    return f"{d:%Y.%m.%d} ({'월화수목금토일'[d.weekday()]})"


def _pct(v):
    if v is None:
        return '–', 'cz'
    s = '+' if v > 0 else (MINUS if v < 0 else '')
    return f'{s}{abs(v):.2f}%', ('cu' if v > 0 else ('cd' if v < 0 else 'cz'))


def _px(v, kr):
    if v is None:
        return '–'
    return f'{round(v):,}' if kr else f'${v:,.2f}'


def _cap(v, kr):
    if v is None:
        return '–'
    if kr:
        return f'{v / 10000:.1f}조' if v >= 10000 else f'{round(v):,}억'
    return f'${v / 1000:.2f}T' if v >= 1000 else f'${v:.1f}B'


def _lead(m, nm):
    """사이트 신고가 탭의 '주도 테마/업종/섹터' 문장과 같은 기준"""
    items = m.get('items') or []
    if not items:
        return None, None
    lead = m.get('lead') or []
    if lead:
        kind = m.get('leadKind') or '섹터'
        parts = [(x['name'], x['n']) for x in lead]
    else:
        kind = '섹터'
        g = {}
        for x in items:
            s = x.get('sector') or '기타'
            n, c = g.get(s, (0, 0))
            g[s] = (n + 1, c + (x.get('cap') or 0))
        parts = [(s, v[0]) for s, v in sorted(g.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:3]]
    josa = '은' if kind == '업종' else '는'
    body = ', '.join(f'<b>{html.escape(n)} ({c}종목)</b>' for n, c in parts)
    return kind, f'{html.escape(nm)} 신고가 주도 {kind}{josa} {body}입니다.'


def card_html(key, nm, m):
    kr = key in ('KOSPI', 'KOSDAQ')
    items = m.get('items') or []
    kind, lead = _lead(m, nm)
    rows = []
    for i, x in enumerate(items[:MAX_ROWS], 1):
        chg, cc = _pct(x.get('chg'))
        vs, vc = _pct(x.get('vsHigh'))
        sub = x.get('sector') or ''
        if not kr and x.get('sub'):
            sub = x['sub']
        rows.append(f'<tr><td class="no">{i}</td>'
                    f'<td class="l nm"><b>{html.escape(x.get("name") or x.get("code"))}</b>'
                    f'<small>{html.escape(x.get("code") or "")}{" · " + html.escape(sub) if sub else ""}</small></td>'
                    f'<td>{_px(x.get("close"), kr)}</td><td class="{cc}">{chg}</td>'
                    f'<td class="{vc}">{vs}</td><td class="mu">{_cap(x.get("cap"), kr)}</td></tr>')
    if len(items) > MAX_ROWS:
        rows.append(f'<tr><td colspan="6" class="more">외 {len(items) - MAX_ROWS}종목</td></tr>')
    table = ('<table><colgroup><col style="width:52px"><col style="width:330px"><col><col style="width:140px">'
             '<col style="width:150px"><col style="width:128px"></colgroup>'
             '<thead><tr><th class="l">#</th><th class="l">종목</th><th>종가</th><th>등락</th>'
             '<th>직전 고가 대비</th><th>시가총액</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>'
             if items else f'<div class="none">오늘 {html.escape(nm)} 신고가 종목은 없습니다.</div>')
    say = (f'<div class="say">{GHOST_SAY}<div><div class="k">주도 {kind}</div><p>{lead}</p></div></div>'
           if lead else '')
    return (f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><style>{CSS}</style></head>'
            f'<body><div class="wrap" id="wrap"><div class="head"><div class="logo">{GHOST_DARK}</div>'
            f'<div class="ttl"><h1>{html.escape(nm)} 52주 신고가</h1>'
            f'<div class="d">{_date_ko(m["date"])} · {len(items)}종목</div></div>'
            f'<div class="brand"><b>Ghost</b>Research</div></div>{say}<div class="tb">{table}</div>'
            f'<div class="foot"><div class="r">G·H·O·S·T</div></div></div></body></html>')


# ---------- 투자자별 매매동향 카드 ----------
INV = os.path.join(ROOT, 'docs', 'data', 'kr-investor.json')
INV_WHO = [('foreign', '외국인', '#6D5BD0'), ('institution', '기관', '#F2780C'), ('individual', '개인', '#14A38B')]
INV_READY = '15:40'      # 장 마감(15:30) 뒤에 모은 값부터 보낸다 (15:50 갱신분 → 보통 16~17시 도착)


def inv_pending(inv, state, now=None):
    ks, kq = inv.get('kospi') or [], inv.get('kosdaq') or []
    if not ks or not kq or ks[-1]['date'] != kq[-1]['date']:
        return None
    d = ks[-1]['date']
    now = now or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    asof = str(inv.get('asOf') or '')
    if d > state.get('inv', '') and (d < now.date().isoformat() or asof >= f'{d} {INV_READY}'):
        return d
    return None


def _eok(v):
    a = round(abs(v))
    if a >= 10000:
        j, r = divmod(a, 10000)
        return f'{j}조' + (f' {r:,}억' if r else '')
    return f'{a:,}억'


def _net(v):
    if v is None:
        return '–', 'cz'
    s = '+' if round(v) > 0 else (MINUS if round(v) < 0 else '')
    return s + _eok(v), ('cu' if round(v) > 0 else ('cd' if round(v) < 0 else 'cz'))


def _streak(ser, k):
    """마지막 날부터 같은 방향(순매수/순매도)이 며칠 이어졌는지"""
    if not ser or round(ser[-1].get(k) or 0) == 0:
        return 0
    sign = 1 if ser[-1][k] > 0 else -1
    n = 0
    for r in reversed(ser):
        v = r.get(k) or 0
        if round(v) == 0 or (v > 0) != (sign > 0):
            break
        n += 1
    return n * sign


def _inv_sentence(nm, last):
    buy = [(w, last[k]) for k, w, _ in INV_WHO if round(last.get(k) or 0) > 0]
    sell = [(w, last[k]) for k, w, _ in INV_WHO if round(last.get(k) or 0) < 0]
    j = lambda xs: '·'.join(f'{w} {_eok(v)}' for w, v in xs)
    parts = []
    if buy:
        parts.append(f'<b class="cu">{j(buy)} 순매수</b>')
    if sell:
        parts.append(f'<b class="cd">{j(sell)} 순매도</b>')
    return f'{nm}는 ' + ', '.join(parts) + '했어요.' if parts else f'{nm}는 큰 순매매가 없었어요.'


def _inv_chart(ser):
    W, H, PL, PR, PT, PB = 920, 300, 78, 8, 12, 36
    vals = [r.get(k) or 0 for r in ser for k, _, _ in INV_WHO]
    lo, hi = min(vals + [0]), max(vals + [0])
    raw = (hi - lo) / 4 or 1
    p = 10 ** math.floor(math.log10(raw))
    step = next(x * p for x in (1, 2, 2.5, 5, 10) if x * p >= raw - 1e-9)
    lo, hi = math.floor(lo / step) * step, math.ceil(hi / step) * step
    Y = lambda v: PT + (1 - (v - lo) / ((hi - lo) or 1)) * (H - PT - PB)
    n = len(ser)
    slot = (W - PL - PR) / n
    bw = min(9, slot / 3.6)
    g = []
    v = lo
    while v <= hi + 1e-9:
        y = Y(v)
        lab = (f'{v / 10000:.1f}조' if abs(v) >= 10000 else f'{round(v):,}억').replace('-', MINUS)
        g.append(f'<line x1="{PL}" x2="{W - PR}" y1="{y:.1f}" y2="{y:.1f}" stroke="{"#9AA3B2" if abs(v) < 1e-9 else "rgba(13,17,23,0.07)"}" stroke-width="1"/>'
                 f'<text x="{PL - 10}" y="{y:.1f}" text-anchor="end" dominant-baseline="middle">{lab}</text>')
        v += step
    y0 = Y(0)
    for i, r in enumerate(ser):
        cx = PL + slot * (i + 0.5)
        for j, (k, _, c) in enumerate(INV_WHO):
            val = r.get(k) or 0
            x = cx + (j - 1.5) * bw + 0.5
            y1, y2 = sorted((Y(val), y0))
            g.append(f'<rect x="{x:.1f}" y="{y1:.1f}" width="{bw - 1:.1f}" height="{max(y2 - y1, 0.8):.1f}" rx="1.5" fill="{c}"/>')
        if i % 4 == (n - 1) % 4:
            g.append(f'<text x="{cx:.1f}" y="{H - 8}" text-anchor="middle">{r["date"][5:7]}.{r["date"][8:10]}</text>')
    return f'<svg class="ch" viewBox="0 0 {W} {H}" aria-hidden="true">{"".join(g)}</svg>'


INV_CSS = """
.mk{background:#fff;border-radius:24px;padding:26px;box-shadow:0 1px 3px rgba(13,17,23,.08);display:flex;flex-direction:column;gap:18px}
.mk h2{font-size:32px;font-weight:800}
.cells{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
.cell{background:#F3F4F7;border-radius:18px;padding:18px 20px;min-width:0}
.cell .who{font-size:22px;font-weight:700;color:#5B6472}
.cell .v{font-size:36px;font-weight:800;letter-spacing:-0.02em;margin-top:8px;white-space:nowrap}
.cell .acc{font-size:19px;color:#5B6472;margin-top:8px;white-space:nowrap}
.cell .acc b{font-weight:700}
.dot{display:inline-block;width:14px;height:14px;border-radius:50%;margin-right:8px;vertical-align:1px}
.leg{display:flex;gap:22px;font-size:20px;color:#5B6472}
.leg i{display:inline-block;width:14px;height:14px;border-radius:4px;margin-right:7px;vertical-align:-1px}
svg.ch{display:block;width:100%;height:auto}
svg.ch text{font-size:17px;fill:#5B6472;font-family:'Pretendard','Noto Sans KR',sans-serif}
"""


def inv_card_html(inv):
    ks, kq = inv['kospi'][-20:], inv['kosdaq'][-20:]
    d = ks[-1]['date']
    say = [_inv_sentence('코스피', ks[-1]), _inv_sentence('코스닥', kq[-1])]
    sts = [(nm, _streak(ser, 'foreign')) for nm, ser in (('코스피', ks), ('코스닥', kq))]
    for sign, word, cls in ((-1, '순매도', 'cd'), (1, '순매수', 'cu')):
        hit = [(nm, abs(st)) for nm, st in sts if abs(st) >= 3 and (st > 0) == (sign > 0)]
        if hit:
            say.append('외국인은 ' + '·'.join(f'{nm} {n}거래일' for nm, n in hit)
                       + f' <b class="{cls}">연속 {word}</b> 중이에요.')
    leg = ''.join(f'<span><i style="background:{c}"></i>{w}</span>' for _, w, c in INV_WHO)

    def block(nm, ser):
        last = ser[-1]
        cells = []
        for k, w, c in INV_WHO:
            v, vc = _net(last.get(k))
            acc, ac = _net(sum(r.get(k) or 0 for r in ser))
            cells.append(f'<div class="cell"><div class="who"><i class="dot" style="background:{c}"></i>{w}</div>'
                         f'<div class="v {vc}">{v}</div><div class="acc">{len(ser)}일 누적 <b class="{ac}">{acc}</b></div></div>')
        return (f'<div class="mk"><h2>{nm}</h2><div class="cells">{"".join(cells)}</div>'
                f'<div class="leg">{leg}</div>{_inv_chart(ser)}</div>')

    return (f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><style>{CSS}{INV_CSS}</style></head>'
            f'<body><div class="wrap" id="wrap"><div class="head"><div class="logo">{GHOST_DARK}</div>'
            f'<div class="ttl"><h1>투자자별 매매동향</h1><div class="d">{_date_ko(d)} · 순매수</div></div>'
            f'<div class="brand"><b>Ghost</b>Research</div></div>'
            f'<div class="say">{GHOST_SAY}<div><div class="k">오늘의 한 줄</div><p>{" ".join(say)}</p></div></div>'
            f'{block("코스피", ks)}{block("코스닥", kq)}'
            f'<div class="foot"><div class="r">G·H·O·S·T</div></div></div></body></html>')


# ---------- 브랜드 트렌드 카드 (상승 추세 · 하락 추세) ----------
GT = os.path.join(ROOT, 'docs', 'data', 'brand-trends.json')
GT_SIDE = {'up': ('상승 추세', '#D92D3A', '#FDECEE'), 'dn': ('하락 추세', '#2563D9', '#E8F0FE')}


def gt_pending(gt, state, now=None):
    """지난주 확정치가 들어왔을 때 한 번. 못 받은 브랜드가 있으면 화요일 아침까지 기다렸다가 보낸다"""
    d = str(gt.get('asOf') or '')
    if not d or not gt.get('final', gt.get('partial') is False) or d <= state.get('gt', ''):
        return None
    now = now or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    full = not gt.get('stale') and all(b['v'][-1] is not None for b in gt['brands'])
    late = datetime.datetime.fromisoformat(d + 'T09:00:00+09:00') + datetime.timedelta(days=9)
    return d if full or now >= late else None


def _gt_chart(x, v, col, ly=None):
    W, H, PL, PR, PT, PB = 276, 150, 34, 4, 8, 26
    n = len(x)
    X = lambda i: PL + i / (n - 1) * (W - PL - PR)
    Y = lambda a: PT + (1 - a / 100) * (H - PT - PB)
    pts = [(i, X(i), Y(a)) for i, a in enumerate(v) if a is not None]
    line = lambda ps: ' '.join(f'{a:.1f},{b:.1f}' for _, a, b in ps)
    prev = [(i, X(i), Y(a)) for i, a in enumerate(ly or []) if a is not None]
    cut = n - 5                                    # 마지막 4주 구간만 색 (사이트와 같음)
    g = [f'<line x1="{PL}" x2="{W - PR}" y1="{Y(a):.1f}" y2="{Y(a):.1f}" stroke="#E9EBEF"/>'
         f'<text x="{PL - 7}" y="{Y(a):.1f}" text-anchor="end" dominant-baseline="middle">{a}</text>' for a in (0, 50, 100)]
    last = -99
    for i, d in enumerate(x):
        if int(d[5:7]) % 3 == 0 and i and d[5:7] != x[i - 1][5:7] and X(i) - last > 44:
            last = X(i)
            g.append(f'<text x="{min(max(X(i), PL + 12), W - 20):.1f}" y="{H - 5}" text-anchor="middle">{d[2:4]}.{d[5:7]}</text>')
    g.append(f'<polygon points="{pts[0][1]:.1f},{Y(0):.1f} {line(pts)} {pts[-1][1]:.1f},{Y(0):.1f}" fill="rgba(13,17,23,.035)"/>')
    st = 'fill="none" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"'
    if prev:
        g.append(f'<polyline points="{line(prev)}" fill="none" stroke="#8A93A1" stroke-width="2" stroke-dasharray="5 4"/>')
    g.append(f'<polyline points="{line([p for p in pts if p[0] <= cut])}" stroke="#B8BEC7" {st}/>')
    g.append(f'<polyline points="{line([p for p in pts if p[0] >= cut])}" stroke="{col}" {st}/>')
    return f'<svg class="gc" viewBox="0 0 {W} {H}" aria-hidden="true">{"".join(g)}</svg>'


GT_CSS = """
.gg{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}
.gb{background:#fff;border-radius:20px;padding:18px 18px 12px;box-shadow:0 1px 3px rgba(13,17,23,.08);min-width:0}
.gb .t{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;margin-bottom:6px}
.gb .n{font-size:26px;font-weight:800;letter-spacing:-0.01em;white-space:nowrap}
.gb .c{font-size:17px;color:#5B6472;white-space:nowrap;align-items:center;margin-bottom:12px}
.gb .c i{display:inline-block;width:20px;border-top:3px dashed #8A93A1;vertical-align:5px;margin-right:6px}
.gb .p{font-size:23px;font-weight:800;border-radius:999px;padding:3px 12px;white-space:nowrap}
svg.gc{display:block;width:100%;height:auto}
svg.gc text{font-size:15px;fill:#5B6472;font-family:'Pretendard','Noto Sans KR',sans-serif}
"""


def gt_cards(gt):
    """[(파일명, html)] — 트렌드 탭에서 빨강(+3% 이상)·파랑(−3% 이하)으로 표시되는 브랜드"""
    from brand_trends import trend
    rows = [(b['m'] if 'm' in b else trend(b['v'])[0], b) for b in gt['brands']]
    side = {'up': sorted((r for r in rows if r[0] is not None and r[0] >= 3), key=lambda r: -r[0]),
            'dn': sorted((r for r in rows if r[0] is not None and r[0] <= -3), key=lambda r: r[0])}
    d0 = datetime.date.fromisoformat(gt['asOf'])
    d1 = d0 + datetime.timedelta(days=6)
    out = []
    for k, (nm, col, bg) in GT_SIDE.items():
        if not side[k]:
            continue
        tiles = ''.join(
            f'<div class="gb"><div class="t"><div class="n">{html.escape(b["label"])}</div><span class="p" style="color:{col};background:{bg}">'
            f'{"+" if m > 0 else MINUS}{abs(math.floor(m + .5))}%</span></div>'
            f'<div class="t c"><span>{html.escape(b["cat"])}</span><span>{"<i></i>작년 대비" if b.get("ly") else "직전 12주 대비"}</span></div>'
            f'{_gt_chart(gt["x"], b["v"], col, b.get("ly"))}</div>' for m, b in side[k])
        out.append((f'gt_{k}_{gt["asOf"]}.png',
                    f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><style>{CSS}{GT_CSS}</style></head>'
                    f'<body><div class="wrap" id="wrap"><div class="head"><div class="logo">{GHOST_DARK}</div>'
                    f'<div class="ttl"><h1>브랜드 트렌드 <span style="color:{col}">{nm}</span></h1>'
                    f'<div class="d">Google Trends · {d0:%Y.%m.%d} ~ {d1:%m.%d} 주간</div></div>'
                    f'<div class="brand"><b>Ghost</b>Research</div></div><div class="gg">{tiles}</div>'
                    f'<div class="foot"><div class="r">G·H·O·S·T</div></div></div></body></html>'))
    return out


# ---------- 사이트 화면 캡처 (히트맵 · RS 섹터) ----------
HM = os.path.join(ROOT, 'docs', 'data', 'kr-heatmap.json')
HMUS = os.path.join(ROOT, 'docs', 'data', 'us-heatmap.json')
RS = os.path.join(ROOT, 'docs', 'data', 'kr-rs.json')
HM_UNTIL = '18:00'       # 이후 수집분은 NXT 시간외 가격이 섞여 종가와 달라질 수 있어 보내지 않는다
SITE = 'https://ghost.test/'


def site_pending(state):
    out = {}
    d = (((_read(ATH, {}).get('markets') or {}).get('KOSPI')) or {}).get('date')
    a = str(_read(HM, {}).get('asOf') or '')
    if d and a[:10] == d and INV_READY <= a[11:16] < HM_UNTIL and d > state.get('hm', ''):
        out['hm'] = d
    u = _read(HMUS, {})
    ud = str(u.get('date') or '')
    if ud and u.get('stocks') and u.get('live') is False and ud > state.get('hmus', ''):   # 정규장 마감 뒤 수집분만
        out['hmus'] = ud
    b = str(_read(RS, {}).get('baseDate') or '')
    if b and b > state.get('rs', ''):
        out['rs'] = b
    return out


SITE_PARTS = {   # 탭, 캡처할 요소(위→아래), 카드 제목
    'hm': ('hm', ['#tab-hm .lgd', '#tab-hm .hm-card'], '한국 증시 히트맵'),
    'hmspx': ('hm', ['#tab-hm .lgd', '#tab-hm .hm-card'], 'S&P 500 히트맵'),
    'hmndx': ('hm', ['#tab-hm .lgd', '#tab-hm .hm-card'], '나스닥 100 히트맵'),
    'rs': ('rs', ['#rsSum', '#tab-rs .rs-div'], '상대강도 (RS) · 섹터 강도'),
}


HM_REGION = {'hm': 'KR', 'hmspx': 'SPX', 'hmndx': 'NDX'}
SITE_SETS = {'hm': ['hm'], 'rs': ['rs'], 'hmus': ['hmspx', 'hmndx']}   # 보낼 항목 → 캡처할 화면들


def _site_raw(kinds, out_dir):
    """docs/ 를 그대로 띄워(브라우저 안에서만 쓰는 가짜 주소) 해당 탭의 본문만 캡처 → {kind: (png, 부제)}"""
    from playwright.sync_api import sync_playwright
    docs = os.path.join(ROOT, 'docs')
    os.makedirs(out_dir, exist_ok=True)

    def route(r):
        path = r.request.url[len(SITE):].split('?')[0].split('#')[0] or 'index.html'
        fp = os.path.normpath(os.path.join(docs, path))
        if not fp.startswith(docs) or not os.path.isfile(fp):
            return r.fulfill(status=404, body='')
        ct = ('text/html' if fp.endswith('.html') else 'application/json' if fp.endswith('.json')
              else 'image/png' if fp.endswith('.png') else 'image/svg+xml' if fp.endswith('.svg')
              else 'application/octet-stream')
        with open(fp, 'rb') as f:
            r.fulfill(status=200, content_type=ct, body=f.read())

    out = {}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get('CHROME_PATH') or None)
        pg = b.new_page(viewport={'width': 1240, 'height': 900}, device_scale_factor=2)
        pg.route(SITE + '**', route)
        pg.goto(SITE + 'index.html', wait_until='networkidle', timeout=90000)
        for kind, d in kinds:
            tab, sels, _ = SITE_PARTS[kind]
            pg.click(f'button[data-tab="{tab}"]')
            if tab == 'hm':
                rg = HM_REGION[kind]
                pg.click(f'#hmSeg button[data-r="{rg}"]')
                pg.wait_for_function("rg => document.querySelector('#hmRegion').value === rg && document.querySelector('#hmBox svg .hc')"
                                     " && document.querySelector('#hmAsof').textContent.includes('기준')", arg=rg, timeout=60000)
            else:
                pg.wait_for_function("document.querySelector('#rsDiv') && document.querySelector('#rsDiv').children.length > 0", timeout=60000)
            pg.evaluate('document.fonts.ready')
            pg.wait_for_timeout(800)
            if kind in ('hmspx', 'hmndx'):
                sub = ''
            elif kind == 'hm':
                sub = ' · '.join(pg.evaluate("[...document.querySelectorAll('#hmMarket, #hmMinCap, #hmTopN')]"
                                             ".map(e => e.options[e.selectedIndex].text)"))
            else:
                sub = ' · '.join(pg.evaluate("[...document.querySelectorAll('#rsMarket, #rsMinCap')]"
                                             ".map(e => e.options[e.selectedIndex].text)"))
            boxes = [pg.locator(x).bounding_box() for x in sels]
            sy = pg.evaluate('window.scrollY')
            x0 = min(bx['x'] for bx in boxes); x1 = max(bx['x'] + bx['width'] for bx in boxes)
            y0 = min(bx['y'] for bx in boxes) + sy; y1 = max(bx['y'] + bx['height'] for bx in boxes) + sy
            pg.set_viewport_size({'width': 1240, 'height': int(y1) + 20})
            pg.evaluate('window.scrollTo(0, 0)')
            pg.wait_for_timeout(400)
            path = os.path.join(out_dir, f'{kind}_{d}_raw.png')
            pg.screenshot(path=path, clip={'x': x0, 'y': y0, 'width': x1 - x0, 'height': y1 - y0})
            pg.set_viewport_size({'width': 1240, 'height': 900})
            out[kind] = (path, sub)
        b.close()
    return out


def site_card_html(kind, d, png, sub):
    import base64
    with open(png, 'rb') as f:
        src = 'data:image/png;base64,' + base64.b64encode(f.read()).decode()
    date = _date_ko(d) if len(d) == 10 and d[4] == '-' else d
    return (f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><style>{CSS}'
            '.shot{width:100%;display:block}</style></head>'
            f'<body><div class="wrap" id="wrap"><div class="head"><div class="logo">{GHOST_DARK}</div>'
            f'<div class="ttl"><h1>{html.escape(SITE_PARTS[kind][2])}</h1>'
            f'<div class="d">{date}{" · " + html.escape(sub) if sub else ""}</div></div>'
            f'<div class="brand"><b>Ghost</b>Research</div></div><img class="shot" src="{src}">'
            f'<div class="foot"><div class="r">G·H·O·S·T</div></div></div></body></html>')


def site_shots(kinds, out_dir):
    raw = _site_raw(kinds, out_dir)
    cards = [(f'{k}_{d}.png', site_card_html(k, d, *raw[k])) for k, d in kinds if k in raw]
    return render(cards, out_dir)


def render(cards, out_dir):
    """[(파일명, html)] → PNG 경로 목록 (Playwright Chromium, 2배 해상도)"""
    from playwright.sync_api import sync_playwright
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get('CHROME_PATH') or None)
        pg = b.new_page(viewport={'width': 1080, 'height': 1000}, device_scale_factor=2)
        for name, doc in cards:
            pg.set_content(doc, wait_until='networkidle', timeout=60000)
            pg.evaluate('document.fonts.ready')
            pg.wait_for_timeout(300)
            path = os.path.join(out_dir, name)
            pg.locator('#wrap').screenshot(path=path)
            paths.append(path)
        b.close()
    return paths


# ---------- 텔레그램 ----------
def _tg(token, method, fields, files):
    boundary = '----ath' + os.urandom(8).hex()
    parts = [(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode('utf-8')
             for k, v in fields.items()]
    for k, (fname, data) in files.items():
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                      'Content-Type: image/png\r\n\r\n').encode('utf-8') + data + b'\r\n')
    body = b''.join(parts) + f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}', data=body,
                                 headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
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


def send_each(token, chat, paths):
    """시장마다 사진 한 장씩 따로 보낸다 (채널로 하나씩 전달하기 쉽게)"""
    for p in paths:
        with open(p, 'rb') as f:
            _tg(token, 'sendPhoto', {'chat_id': chat}, {'photo': (os.path.basename(p), f.read())})


def main():
    data = _read(ATH, {})
    mk = data.get('markets') or {}
    inv = _read(INV, {})
    gt = _read(GT, {})
    if '--preview' in sys.argv:
        out = sys.argv[sys.argv.index('--preview') + 1]
        cards = [(f'ath_{k}.png', card_html(k, nm, mk[k])) for g in GROUPS.values() for k, nm in g if k in mk]
        if inv.get('kospi') and inv.get('kosdaq'):
            cards.append(('investor.png', inv_card_html(inv)))
        if gt.get('brands'):
            cards += gt_cards(gt)
        for p in render(cards, out):
            print(p)
        for p in site_shots([(k, 'preview') for ks in SITE_SETS.values() for k in ks], out):
            print(p)
        return 0
    state = _read(STATE, {})
    todo = pending(data, state)
    di = inv_pending(inv, state)
    if di:
        todo['inv'] = di
    dg = gt_pending(gt, state)
    if dg:
        todo['gt'] = dg
    todo.update(site_pending(state))
    token, chat = _config()
    test = [x.strip() for x in os.environ.get('TEST_CARDS', '').split(',') if x.strip() in SITE_SETS or x.strip() == 'gt']
    if '--check' in sys.argv:
        print(f"카드: 보낼 것 {todo or '없음'}{' · 시험 ' + ','.join(test) if test else ''} · 텔레그램 설정 {'있음' if token else '없음'}")
        return 0 if ((todo or test) and token) else 1
    if not ((todo or test) and token):
        print('보낼 카드 없음')
        return 0
    ok = True
    for g in test:                       # 시험 전송: 상태 파일에 기록하지 않는다
        try:
            if g == 'gt':
                send_each(token, chat, render(gt_cards(gt), os.path.join(ROOT, '.ath_cards')))
                print('✓ gt 시험 전송')
                continue
            td = (str(_read(HM, {}).get('asOf') or '')[:10] if g == 'hm' else str(_read(HMUS, {}).get('date') or '') if g == 'hmus'
                  else str(_read(RS, {}).get('baseDate') or '')) or 'test'
            send_each(token, chat, site_shots([(k, td) for k in SITE_SETS[g]], os.path.join(ROOT, '.ath_cards')))
            print(f'✓ {g} 시험 전송')
        except Exception as e:
            ok = False
            print(f'✗ {g} 시험 전송 실패: {e}')
    for g, d in todo.items():
        try:
            if g in SITE_SETS:
                send_each(token, chat, site_shots([(k, d) for k in SITE_SETS[g]], os.path.join(ROOT, '.ath_cards')))
            else:
                if g == 'inv':
                    cards = [(f'investor_{d}.png', inv_card_html(inv))]
                elif g == 'gt':
                    cards = gt_cards(gt)
                else:
                    cards = [(f'ath_{k}_{d}.png', card_html(k, nm, mk[k])) for k, nm in GROUPS[g]]
                send_each(token, chat, render(cards, os.path.join(ROOT, '.ath_cards')))
            state[g] = d
            state[g + '_at'] = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).strftime('%Y-%m-%d %H:%M')
            with open(STATE, 'w', encoding='utf-8') as f:
                json.dump(state, f, ensure_ascii=False, indent=1)
            print(f'✓ {g} 카드 전송 ({d})')
        except Exception as e:
            ok = False
            print(f'✗ {g} 카드 전송 실패: {e}')
    return 0 if ok else 1

if __name__ == '__main__':
    sys.exit(main())
