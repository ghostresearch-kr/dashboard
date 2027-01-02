import urllib.request, urllib.error, re, subprocess, gzip
UA='GhostResearch ghostresearch-kr@users.noreply.github.com'
def t(u):
    try:
        with urllib.request.urlopen(urllib.request.Request(u,headers={'User-Agent':UA}),timeout=40) as r: return r.read()
    except urllib.error.HTTPError as e: print('HTTP',e.code,u)
b=t('https://abc.xyz/robots.txt'); print((gzip.decompress(b) if b[:2]==b'\x1f\x8b' else b)[:500])
C='https://s206.q4cdn.com/479360582/files/'
def txt(b):
    open('a.pdf','wb').write(b); return subprocess.run(['pdftotext','-layout','a.pdf','-'],capture_output=True,text=True).stdout
print(subprocess.run('which pdftotext || (sudo apt-get install -y -qq poppler-utils >/dev/null 2>&1; which pdftotext)',shell=True,capture_output=True,text=True).stdout)
K=r'(?i)^\s*(Google Search|YouTube ads|Google Network|Google subscriptions|Google Cloud|Google Services|Total revenues|Revenues|Consolidated revenues|Operating income|Total operating income|Income from operations|Net cash provided by operating|Purchases of property|Free cash flow|Less: Purchases|Change in |Paid clicks|Cost-per-click|Impressions change|Cost-per-impression|Quarter Ended|Year Ended|Three Months|Alphabet-level|Other Bets)'
for u in ('doc_news/2026/Oct/28/attachments/2026q3-alphabet-earnings-release.pdf','doc_news/2026/Feb/04/attachments/2025q4-alphabet-earnings-release.pdf','doc_news/2026/Feb/4/attachments/2025q4-alphabet-earnings-release.pdf'):
    b=t(C+u)
    if b:
        print('=====',u); print('\n'.join(re.sub(r' {2,}','  ',l) for l in txt(b).splitlines() if re.match(K,l))[:6500])
b=t(C+'doc_financials/2026/q3/GOOG-10-Q-Q3-2026.pdf'); print('===== 10-Q'); print('\n'.join(re.sub(r' {2,}','  ',l) for l in txt(b).splitlines() if re.match(r'(?i)^\s*(Paid clicks change|Cost-per-click change|Impressions change|Cost-per-impression change)',l)))
