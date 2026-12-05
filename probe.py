"""임시 점검: FnGuide 스냅샷(공개 페이지) 컨센서스 표 확인 (확인 후 삭제)"""
import re, urllib.request, time
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
      'Accept-Language': 'ko-KR,ko;q=0.9'}
out = []
def strip(h):
    h = re.sub(r'<script.*?</script>|<style.*?</style>', ' ', h, flags=re.S)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', h))
for code in ('A005930', 'A260970', 'A448710'):
    for host in ('wcomp.fnguide.com', 'comp.fnguide.com'):
        url = f'https://{host}/SVO2/ASP/SVD_Main.asp?pGB=1&gicode={code}'
        t0 = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                h = r.read().decode('utf-8', 'replace'); st = r.status; final = r.geturl()
            i = h.find('highlight_D_Y')
            seg = strip(h[i:i + 40000])[:1800] if i >= 0 else strip(h)[:300]
            out.append(f'### {host} {code} status {st} final {final} len {len(h)} ({time.time()-t0:.1f}s)\n{seg}\n')
        except Exception as e:
            out.append(f'### {host} {code} FAIL {e!r}\n')
open('probe_result.txt', 'w', encoding='utf-8').write('\n'.join(out))
