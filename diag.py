import json,time,urllib.request,importlib.util,sys,subprocess
UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
U='https://api.nasdaq.com/api/analyst/GOOG/earnings-forecast'
def t(name,h,url=U):
    a=time.time()
    try:
        with urllib.request.urlopen(urllib.request.Request(url,headers=h),timeout=15) as r: b=r.read(); print(name,r.status,len(b),round(time.time()-a,1),b[:160])
    except Exception as e: print(name,'ERR',type(e).__name__,e,round(time.time()-a,1))
t('now',{'User-Agent':UA,'Accept':'application/json, text/plain, */*','Origin':'https://www.nasdaq.com','Referer':'https://www.nasdaq.com/'})
t('full',{'User-Agent':UA.replace('124','143'),'Accept':'application/json, text/plain, */*','Accept-Language':'en-US,en;q=0.9','Origin':'https://www.nasdaq.com','Referer':'https://www.nasdaq.com/'})
r=subprocess.run(['curl','-s','-m','15','--compressed','-o','/dev/stdout','-w','\n%{http_code} %{http_version}','-A',UA,'-H','Accept: application/json','-H','Accept-Language: en-US,en;q=0.9',U],capture_output=True,text=True); print('curl',r.returncode,r.stdout[-400:])
sp=importlib.util.spec_from_file_location('sd','start-dashboard.py'); d=importlib.util.module_from_spec(sp); sp.loader.exec_module(d)
y=d.YahooSession()
for s in ['GOOG','BABA','NVO','TSM','BIRK','ONON','SPOT','SE','XPEV','GRAB','NKE','AAPL','CDNS','SNPS','KLAR','MELI','9992.HK','PONY','NVDA']:
    try:
        j=y.fetch(f'https://query2.finance.yahoo.com/v10/finance/quoteSummary/{s}?modules=earningsTrend,financialData,price,earningsHistory')
        R=j['quoteSummary']['result'][0]
        print(s,'fin',R.get('financialData',{}).get('financialCurrency'),'px',R['price'].get('currency'),[(x['period'],x.get('endDate'),(x['earningsEstimate'].get('avg') or {}).get('raw'),x['earningsEstimate'].get('earningsCurrency'),(x['earningsEstimate'].get('numberOfAnalysts') or {}).get('raw'),(x['earningsEstimate'].get('yearAgoEps') or {}).get('raw')) for x in R['earningsTrend']['trend'] if x['period'] in('0y','+1y')],[(h.get('quarter',{}).get('fmt'),(h.get('epsActual') or {}).get('raw')) for h in R.get('earningsHistory',{}).get('history',[])])
    except Exception as e: print(s,'ERR',e)
