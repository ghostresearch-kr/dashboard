# -*- coding: utf-8 -*-
"""52주 신고가 카드 → 텔레그램 (GitHub Actions에서 데이터 수집 직후 실행)

  python ath_post.py --check   보낼 새 기준일이 있으면 0, 없으면 1 (토큰이 없어도 1)
  python ath_post.py           카드 이미지를 만들어 텔레그램으로 전송 → 상태 파일에 기준일 기록
  python ath_post.py --preview DIR   전송 없이 카드 이미지만 DIR에 저장 (모든 시장)

한국(코스피·코스닥)은 종가 확정 후, 미국(S&P 500·나스닥 100)은 정규장 마감 후의
새 기준일이 ath.json에 생기면 한 번씩 보낸다. 수급 지표 카드처럼 '나에게' 보내고
확인 후 채널로 전달하는 흐름. 상태: docs/data/ath-post.json {"kr": 날짜, "us": 날짜}
환경변수: TG_BOT_TOKEN, TG_CHAT_ID (저장소 Secrets)
"""
import datetime
import html
import json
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


def render(cards, out_dir):
    """[(파일명, html)] → PNG 경로 목록 (Playwright Chromium, 2배 해상도)"""
    from playwright.sync_api import sync_playwright
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    with sync_playwright() as p:
        b = p.chromium.launch()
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


def send_group(token, chat, paths):
    files = {f'p{i}': (os.path.basename(p), open(p, 'rb').read()) for i, p in enumerate(paths)}
    media = [{'type': 'photo', 'media': f'attach://p{i}'} for i in range(len(paths))]
    _tg(token, 'sendMediaGroup', {'chat_id': chat, 'media': json.dumps(media)}, files)


def main():
    data = _read(ATH, {})
    mk = data.get('markets') or {}
    if '--preview' in sys.argv:
        out = sys.argv[sys.argv.index('--preview') + 1]
        cards = [(f'ath_{k}.png', card_html(k, nm, mk[k])) for g in GROUPS.values() for k, nm in g if k in mk]
        for p in render(cards, out):
            print(p)
        return 0
    state = _read(STATE, {})
    todo = pending(data, state)
    token, chat = _config()
    if '--check' in sys.argv:
        print(f"신고가 카드: 보낼 것 {todo or '없음'} · 텔레그램 설정 {'있음' if token else '없음'}")
        return 0 if (todo and token) else 1
    if not (todo and token):
        print('보낼 신고가 카드 없음')
        return 0
    ok = True
    for g, d in todo.items():
        try:
            cards = [(f'ath_{k}_{d}.png', card_html(k, nm, mk[k])) for k, nm in GROUPS[g]]
            send_group(token, chat, render(cards, os.path.join(ROOT, '.ath_cards')))
            state[g] = d
            state[g + '_at'] = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).strftime('%Y-%m-%d %H:%M')
            with open(STATE, 'w', encoding='utf-8') as f:
                json.dump(state, f, ensure_ascii=False, indent=1)
            print(f'✓ {g} 신고가 카드 전송 ({d})')
        except Exception as e:
            ok = False
            print(f'✗ {g} 신고가 카드 전송 실패: {e}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
