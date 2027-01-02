import urllib.request, urllib.error, re
UA='GhostResearch ghostresearch-kr@users.noreply.github.com'
def t(u,n=0):
    try:
        with urllib.request.urlopen(urllib.request.Request(u,headers={'User-Agent':UA,'Accept-Encoding':'gzip, deflate'}),timeout=40) as r:
            b=r.read(); print('OK',r.status,len(b),r.headers.get('Content-Type'),r.headers.get('Last-Modified'),u); return b
    except urllib.error.HTTPError as e: print('HTTP',e.code,u)
    except OSError as e: print(type(e).__name__,e,u)
t('https://data.sec.gov/submissions/CIK0001652044.json')
C='https://s206.q4cdn.com/479360582/files/'
b=t('https://s206.q4cdn.com/robots.txt'); print((b or b'')[:400])
b=t('https://abc.xyz/robots.txt'); print((b or b'')[:600])
for u in ('doc_financials/2026/q3/GOOG-10-Q-Q3-2026.pdf','doc_financials/2026/q2/GOOG-10-Q-Q2-2026.pdf','doc_financials/2026/q1/GOOG-10-Q-Q1-2026.pdf','doc_financials/2025/q3/GOOG-10-Q-Q3-2025.pdf','doc_news/2026/Oct/28/attachments/2026q3-alphabet-earnings-release.pdf','doc_news/2026/Jul/22/attachments/2026q2-alphabet-earnings-release.pdf','doc_news/2026/Apr/29/attachments/2026q1-alphabet-earnings-release.pdf'): t(C+u)
