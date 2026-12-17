#!/usr/bin/env python3
"""Refresh only verified-source observations; missing data stays missing.

All financial statement amounts are stored as raw currency units, not billions.
The user-facing dashboard chooses a display unit. Each period has its own
source URL and classification. Do not extrapolate historical market caps.
"""
from __future__ import annotations
import inspect
import datetime as dt
import json
import math
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
HEADERS = {'User-Agent': 'GlobalSteelDashboard/1.0 (https://github.com/jtpuff/steel-financial-dashboard)', 'Accept': 'application/json'}
SEC_HOSTS = ('data.sec.gov', 'www.sec.gov')
METRICS = {
    'revenue', 'cost_of_sales', 'gross_profit', 'operating_profit', 'net_profit',
    'ebitda', 'total_assets', 'total_liabilities', 'total_equity',
    'cash', 'total_debt', 'operating_cf', 'investing_cf', 'financing_cf', 'capex'
}
# IFRS/iXBRL taxonomy labels used in the SEC companyfacts interface.
# Tag fallback is ordered by specificity; never sum different IFRS facts.
SEC_TAGS = {
    'revenue': ['Revenue', 'RevenueFromContractsWithCustomers', 'RevenueFromContractsWithCustomersExcludingAssessedTax'],
    'cost_of_sales': ['CostOfSales', 'CostOfGoodsSold'],
    'gross_profit': ['GrossProfit'],
    'operating_profit': ['ProfitLossFromOperatingActivities'],
    'net_profit': ['ProfitLoss', 'ProfitLossAttributableToOwnersOfParent'],
    'total_assets': ['Assets'],
    'total_liabilities': ['Liabilities'],
    'total_equity': ['Equity', 'EquityAttributableToOwnersOfParent'],
    'cash': ['CashAndCashEquivalents', 'CashAndCashEquivalentsAtCarryingValue'],
    'operating_cf': ['CashFlowsFromUsedInOperatingActivities'],
    'investing_cf': ['CashFlowsFromUsedInInvestingActivities'],
    'financing_cf': ['CashFlowsFromUsedInFinancingActivities'],
    'capex': ['PurchaseOfPropertyPlantAndEquipment', 'PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities']
}
SEC_US_TAGS = {
    'revenue':['Revenues','RevenueFromContractWithCustomerExcludingAssessedTax','SalesRevenueNet'],
    'cost_of_sales':['CostOfRevenue','CostOfGoodsAndServicesSold'],
    'gross_profit':['GrossProfit'], 'operating_profit':['OperatingIncomeLoss'],
    'net_profit':['NetIncomeLoss'], 'total_assets':['Assets'],
    'total_liabilities':['Liabilities'], 'total_equity':['StockholdersEquity'],
    'cash':['CashAndCashEquivalentsAtCarryingValue'],
    'operating_cf':['NetCashProvidedByUsedInOperatingActivities'],
    'investing_cf':['NetCashProvidedByUsedInInvestingActivities'],
    'financing_cf':['NetCashProvidedByUsedInFinancingActivities'],
    'capex':['PaymentsToAcquirePropertyPlantAndEquipment']
}
# Conservative mapping. Some field names vary among issuers and data providers.
CN_FIELDS = {
    'revenue':['营业总收入', '营业收入'], 'cost_of_sales':['营业成本'],
    'gross_profit':[], 'operating_profit':['营业利润'],
    'net_profit':['归属于母公司所有者的净利润', '归属于母公司股东的净利润', '归属母公司股东的净利润'],
    'total_assets':['资产总计'], 'total_liabilities':['负债合计'],
    'total_equity':['所有者权益合计', '股东权益合计'],
    'cash':['货币资金'], 'total_debt':[],
    'operating_cf':['经营活动产生的现金流量净额'],
    'investing_cf':['投资活动产生的现金流量净额'],
    'financing_cf':['筹资活动产生的现金流量净额'],
    'capex':['购建固定资产、无形资产和其他长期资产支付的现金']
}
BALANCE_KEYS = {'total_assets','total_liabilities','total_equity','cash','total_debt'}
FLOW_KEYS = METRICS - BALANCE_KEYS


def iso_now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def number(v):
    if v is None or isinstance(v, bool): return None
    try:
        if isinstance(v, str):
            v=v.strip().replace(',','').replace('，','')
            if v in ('','--','-','NaN','nan','不适用'): return None
        n=float(v)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError): return None


def period_end(v):
    try:
        stamp=str(v).strip()[:10].replace('/','-')
        if re.fullmatch(r'\d{8}',stamp):stamp=f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}'
        d=dt.date.fromisoformat(stamp)
        if (d.month,d.day) not in ((3,31),(6,30),(9,30),(12,31)): return None
        return stamp
    except Exception:return None


def period_id(date):
    d=dt.date.fromisoformat(date)
    return f'{d.year}Q{d.month//3}'


def year_window(now=None):
    now=now or dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    return list(range(now.year-10, now.year)) # 10 completed calendar years, not current incomplete year


def empty_company(info):
    return {'currency':info['reportCurrency'], 'marketCurrency':info['marketCurrency'],
            'prices':[], 'caps':[], 'quote':None, 'financials':[], 'reports':[], 'status':[], 'updatedAt':None}


def external_request(url, **kwargs):
    """Respect SEC fair-access; retry transient failures, never fabricate responses.

    The SEC requires an identifying user agent with a working contact address.
    On persistent 403 the caller records failure and retains prior verified data.
    """
    import requests
    from urllib.parse import urlparse
    host=urlparse(url).hostname
    headers=HEADERS.copy()
    headers.update(kwargs.pop('headers', {}))
    if host in SEC_HOSTS:
        ua=os.environ.get('SEC_USER_AGENT', '').strip()
        if not re.search(r'\b[^@\s()]+@[^@\s()]+\.[A-Za-z]{2,}\b', ua):
            raise ValueError('SEC_USER_AGENT must identify your application and a real contact email (see deployment guide)')
        headers['User-Agent']=ua
        # Well below the SEC rate limit, including archive pagination.
        time.sleep(0.25)
    for attempt in range(3):
        try:
            response=requests.get(url, headers=headers, timeout=40, **kwargs)
            if response.status_code not in (403,429,500,502,503,504):
                response.raise_for_status()
                return response
            if attempt==2:
                response.raise_for_status()
            wait=min(8, 2**attempt)
            retry_after=response.headers.get('Retry-After', '')
            if retry_after.isdigit():wait=min(15,max(wait,int(retry_after)))
            time.sleep(wait)
        except (requests.ConnectionError, requests.Timeout):
            if attempt==2:raise
            time.sleep(2**attempt)
    raise RuntimeError('Request retry loop ended unexpectedly')


def fetch_sec_facts(info):
    import requests
    cik=str(info['secCik']).zfill(10)
    url=f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json'
    r=external_request(url)
    r.raise_for_status()
    facts=r.json().get('facts',{})
    eligible=set(year_window()) | {dt.date.today().year}
    out={}
    for metric in SEC_TAGS:
        match=[]
        for tax,tags in (('ifrs-full',SEC_TAGS),('us-gaap',SEC_US_TAGS)):
            for name in tags.get(metric,[]):
                unitfacts=facts.get(tax,{}).get(name,{}).get('units',{}).get('USD',[])
                for f in unitfacts:
                    end=period_end(f.get('end'))
                    if not end or int(end[:4]) not in eligible or end>dt.date.today().isoformat(): continue
                    if f.get('form') not in ('20-F','20-F/A','6-K','10-K','10-K/A','10-Q','10-Q/A'): continue
                    start=f.get('start')
                    if metric in FLOW_KEYS:
                        if not start: continue
                        try: days=(dt.date.fromisoformat(end)-dt.date.fromisoformat(start)).days + 1
                        except ValueError: continue
                        # SEC flow values are often year-to-date; annual 330-380d, Q cumulative 75-290d
                        quarter=int(end[5:7])//3
                        allowed=(75 <= days <= 105 if quarter==1 else
                                 160 <= days <= 200 if quarter==2 else
                                 250 <= days <= 295 if quarter==3 else
                                 (330 <= days <= 380 or 75 <= days <= 105))
                        if not allowed: continue
                        # 4th-quarter standalone is allowed if source gives such flow.
                    else:
                        days=0
                    n=number(f.get('val'))
                    if n is None: continue
                    
                    if not f.get('accn'): continue
                    match.append((end, f.get('filed',''), f.get('accn',''), str(start or ''), days, n, name))
                if match: break
            if match: break
        # Filing revisions: prefer most recently filed record for each end/start combination.
        for end,filed,accn,start,days,val,name in sorted(match, key=lambda m:m[1]):
            # Flows: Q1-Q3 YTD; Q4 full-year only. Do not create empty rows.
            quarter=int(end[5:7])//3
            if metric in FLOW_KEYS and quarter==4 and not (330 <= days <= 380): continue
            if metric in FLOW_KEYS and quarter in (2,3) and not (150 <= days <= 300): continue
            row=out.setdefault(end, {'period':period_id(end),'end':end,'currency':'USD','metrics':{},'sources':{},'basis':{}})
            link=f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accn.replace("-", "")}/'
            row['metrics'][metric]=val
            row['sources'][metric]=link
            row['basis'][metric]='YTD' if metric in FLOW_KEYS else 'instant'
    return [row for row in sorted(out.values(),key=lambda x:x['end']) if row['metrics']]


def match_cn_metric(column, candidates):
    """Match a whole statement label, not a substring of another line item."""
    text=re.sub(r'\s+', '', str(column)).replace('（','(').replace('）',')').replace('：',':')
    # AKShare sometimes adds a currency unit to line-item labels.
    unit=re.search(r'\(([^()]*)\)$',text)
    if unit:
        if unit.group(1) not in ('元', '人民币元', 'RMB', 'CNY'):
            return 0  # never mislabel 万元 as yuan
        text=text[:unit.start()]
    text=text.strip(':')
    return next((1000-i for i,n in enumerate(candidates) if text==re.sub(r'\s+','',n)),0)


def _cn_metric(label):
    scores=[(match_cn_metric(label,names),metric) for metric,names in CN_FIELDS.items()]
    best=max(scores,default=(0,None))
    return best[1] if best[0] else None


def parse_ak_frame(df, category, url):
    """Handle row-per-date and transposed AKShare tables; only explicit CNY yuan facts."""
    if df is None or df.empty:return []
    columns=list(df.columns)
    dates={col:period_end(col) for col in columns if period_end(col)}
    extracted=[]
    if dates:  # each column is a reporting date, rows are financial metrics
        label_col=next((c for c in columns if c not in dates),None)
        if label_col is None:return []
        for record in df.to_dict('records'):
            label=str(record.get(label_col,''))
            metric=_cn_metric(label)
            if not metric:continue
            for col,end in dates.items():
                val=number(record.get(col))
                if val is not None:extracted.append((end,metric,val,label,url,category))
    else:  # each row is a reporting date
        date_col=next((c for c in columns if str(c) in ('报表日期','报告期','日期','报告日')),None)
        if date_col is None:return []
        for record in df.to_dict('records'):
            end=period_end(record.get(date_col))
            if not end:continue
            statement_type=' '.join(str(record.get(k,'')) for k in ('类型','报表类型','报表口径','report_type'))
            if '母公司' in statement_type and '合并' not in statement_type:continue
            for col in columns:
                metric=_cn_metric(col)
                val=number(record.get(col)) if metric else None
                if val is not None:extracted.append((end,metric,val,str(col),url,category))
    return extracted


def call_ak_sina(ak, symbol, category):
    """Select argument names from the installed AKShare function, not guesswork.

    Recent versions use symbol=stock-code, indicator=statement type;
    some older versions use stock=stock-code, symbol=statement type.
    """
    fn=ak.stock_financial_report_sina
    params=inspect.signature(fn).parameters
    if 'indicator' in params and 'symbol' in params:
        return fn(symbol=symbol, indicator=category)
    if 'stock' in params and 'symbol' in params:
        return fn(stock=symbol, symbol=category)
    raise RuntimeError('Unsupported AKShare stock_financial_report_sina signature: '+str(inspect.signature(fn)))


def fetch_cn_financials(info):
    import akshare as ak
    eligible=set(year_window()) | {dt.date.today().year}
    out={}
    categories=(('利润表','vFD_ProfitStatement'),('资产负债表','vFD_BalanceSheet'),('现金流量表','vFD_CashFlow'))
    failures=[]
    for category,segment in categories:
        url=f'https://vip.stock.finance.sina.com.cn/corp/go.php/{segment}/stockid/{info["code"]}/ctrl/part/displaytype/4.phtml'
        try:
            df=call_ak_sina(ak,info.get('akSymbol') or ('sh' if info['exchange']=='SSE' else 'sz')+info['code'],category)
            extracted=parse_ak_frame(df,category,url)
            if not extracted:raise ValueError('no usable dated yuan values')
        except Exception as e:
            failures.append(f'{category}: {e}')
            print(f'WARN {info["id"]}: {category}: {e}',file=sys.stderr)
            continue
        allowed={'利润表':{'revenue','cost_of_sales','operating_profit','net_profit'},
                 '资产负债表':BALANCE_KEYS,
                 '现金流量表':{'operating_cf','investing_cf','financing_cf','capex'}}[category]
        for end,metric,val,label,source,cat in extracted:
            if metric not in allowed or int(end[:4]) not in eligible or end>dt.date.today().isoformat():continue
            row=out.setdefault(end,{'period':period_id(end),'end':end,'currency':'CNY','metrics':{},'sources':{},'basis':{}})
            if metric in row['metrics']:continue
            row['metrics'][metric]=val
            row['sources'][metric]=source
            row['basis'][metric]='instant' if metric in BALANCE_KEYS else 'YTD'
    if failures:
        print('WARN partial CN statements', info['id'], '; '.join(failures),file=sys.stderr)
    return sorted(out.values(),key=lambda x:x['end'])


def fetch_prices(info):
    import yfinance as yf
    ticker=yf.Ticker(info['ticker'])
    hist=ticker.history(period='10y',interval='1d',auto_adjust=False)
    out=[]
    for stamp,row in hist.iterrows():
        close=number(row.get('Close'))
        if close is None or close<=0: continue
        out.append({'date':stamp.date().isoformat(), 'close':round(close,4),
                    'currency':info['marketCurrency'], 'source':f'https://finance.yahoo.com/quote/{info["ticker"]}/history/'})
    # Historical market capitalization: only when timestamped historical share
    # count observations exist. Do not apply today's shares to 10 years of prices.
    caps=[]
    try:
        shares_hist=ticker.get_shares_full(start=(dt.date.today()-dt.timedelta(days=3653)).isoformat())
        if shares_hist is not None:
            for sharedate,shares_value in shares_hist.items():
                n=number(shares_value)
                if n is None or n<=0:continue
                day=sharedate.date().isoformat() if hasattr(sharedate,'date') else str(sharedate)[:10]
                # The documented valuation is on or near the shares observation date.
                nearby=[p for p in out if p['date']<=day and
                        (dt.date.fromisoformat(day)-dt.date.fromisoformat(p['date'])).days<=7]
                if nearby:
                    px=nearby[-1]
                    caps.append({'date':px['date'],'marketCap':round(px['close']*n,2),
                                 'currency':info['marketCurrency'], 'sharesAsOf':day,
                                 'source':f'https://finance.yahoo.com/quote/{info["ticker"]}/key-statistics/'})
    except Exception as e:
        print('WARN historical shares',info['id'],e,file=sys.stderr)
    quote=None
    if out:
        latest=out[-1]
        shares=None
        try:
            fast=ticker.fast_info
            shares=number(fast.get('shares'))
        except Exception: pass
        cap=latest['close']*shares if shares and shares>0 else None
        quote={**latest,'marketCap':cap,'sharesOutstanding':shares,
               'capMethod':'lastClose × latest outstanding shares' if cap is not None else None}
    return out,quote,caps


def fetch_fx():
    """Find today's USD/CNY CFETS fixing from official HTML. Fail closed rather than
    silently presenting a third-party spot quote as the PBOC daily central parity.
    If HTML scraping fails, the UI offers the official bulletin for manual entry.
    """
    from bs4 import BeautifulSoup
    today=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()
    url='https://www.chinamoney.com.cn/english/bmkcpr/'
    try:
        r=external_request(url)
        r.raise_for_status()
        text=BeautifulSoup(r.text,'html.parser').get_text(' ',strip=True)
        # Both rate and date must appear. Rendered JavaScript pages often lack these.
        pattern=r'USD\s*/\s*CNY\s*[:：]?\s*(\d\.\d{3,5})'
        match=re.search(pattern,text,re.I)
        if match and any(d in text[max(0,match.start()-180):match.end()+180] for d in
                         (today,today.replace('-','/'),dt.date.fromisoformat(today).strftime('%d/%m/%Y'))):
            n=float(match.group(1))
            if 3<n<12:return {'usdCny':n,'date':today,'source':url,'status':'official'}
    except Exception as e:print(f'WARN fx: {e}',file=sys.stderr)
    return {'usdCny':None,'date':None,'source':url,'status':'unavailable'}


def fetch_sec_reports(info):
    """SEC submissions: verified SEC filing URLs. These may open filing folders,
    not a PDF; UI describes them accurately as source filing pages.
    """
    url=f'https://data.sec.gov/submissions/CIK{str(info["secCik"]).zfill(10)}.json'
    res=external_request(url);res.raise_for_status()
    data=res.json(); docs=[]
    recent=data.get('filings',{}).get('recent',{})
    sources=[recent]
    # Older submission archive JSON is necessary for 10y coverage.
    for ref in data.get('filings',{}).get('files',[]):
        filename=ref.get('name')
        if not filename:continue
        try:
            rr=external_request('https://data.sec.gov/submissions/'+filename)
            rr.raise_for_status();sources.append(rr.json())
        except Exception as e:print('WARN sec archive',filename,e,file=sys.stderr)
    years=set(year_window()) | {dt.date.today().year}
    for s in sources:
        for i,form in enumerate(s.get('form',[])):
            if form not in ('20-F','20-F/A','6-K'):continue
            try:
                fd=s['filingDate'][i]
                reportdate=(s.get('reportDate') or [None]*len(s.get('form',[])))[i]
                acc=s['accessionNumber'][i]
                doc=s['primaryDocument'][i]
            except (IndexError,KeyError):continue
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',str(fd)):continue
            fiscal_year=int((reportdate or fd)[:4]) if form.startswith('20-F') else int(fd[:4])
            if fiscal_year not in years or fd>dt.date.today().isoformat():continue
            src=f'https://www.sec.gov/Archives/edgar/data/{int(info["secCik"])}/{acc.replace("-","")}/{doc}'
            docs.append({'year':fiscal_year,'period':None,'type':'年报（'+form+'）' if form.startswith('20-F') else '监管披露（6-K，未核定季度）',
                         'date':fd,'title':form+' '+fd,'url':src,'isDirectFile':False,'archived':False,'source':'SEC EDGAR'})
    return sorted({d['url']:d for d in docs}.values(),key=lambda d:d['date'],reverse=True)


def fetch_cn_reports(info):
    """CNINFO disclosure query: title and finalpage URL from official index.
    Never synthesize a PDF URL. If unavailable, report links remain absent.
    """
    import requests
    endpoint='https://www.cninfo.com.cn/new/hisAnnouncement/query'
    docs=[]
    years=set(year_window()) | {dt.date.today().year}
    # Separate annual and quarterly disclosure search; query results paginated.
    for page in range(1,201):
        payload={'pageNum':page,'pageSize':30,'column':'sse' if info['exchange']=='SSE' else 'szse',
                 'tabName':'fulltext','plate':'','stock':info['code'], 'searchkey':'',
                 'secid':'','category':'category_ndbg_szsh;category_bndbg_szsh;category_yjbd_szsh;category_sjdbg_szsh;',
                 'trade':'','seDate':''}
        try:
            rr=requests.post(endpoint,headers={**HEADERS,'User-Agent':'Mozilla/5.0','Referer':'https://www.cninfo.com.cn/'},
                             data=payload,timeout=35)
            rr.raise_for_status();result=rr.json()
        except Exception as e:
            print(f'WARN CNINFO {info["id"]} page {page}: {e}',file=sys.stderr)
            break
        announcements=result.get('announcements') or []
        if not announcements:break
        for d in announcements:
            title=d.get('announcementTitle','')
            if not ('年度报告' in title or '季度报告' in title or '半年度报告' in title): continue
            if '摘要' in title or '英文版' in title:continue
            timestamp=d.get('announcementTime')
            if not timestamp:continue
            date=dt.datetime.fromtimestamp(timestamp/1000,dt.timezone.utc).date().isoformat()
            fy=re.search(r'(20\d{2})\s*年',title)
            fiscal_year=int(fy.group(1)) if fy else int(date[:4])
            if fiscal_year not in years or date>dt.date.today().isoformat():continue
            adj=d.get('adjunctUrl','')
            if not adj or not re.match(r'^finalpage/[0-9]{4}-',adj):continue
            url='https://static.cninfo.com.cn/'+adj
            kind='年报' if '年度报告' in title else ('半年报' if '半年度报告' in title else '季报')
            docs.append({'year':fiscal_year,'period':None,'type':kind,'date':date,'title':title,
                         'url':url,'isDirectFile':True,'archived':False,'source':'巨潮资讯（CNINFO）'})
        if result.get('hasMore') is False:break
        if len(announcements)<30:break
    return sorted({d['url']:d for d in docs}.values(),key=lambda d:d['date'],reverse=True)


def _valid_financial(row):
    if not isinstance(row,dict) or not period_end(row.get('end')) or not isinstance(row.get('metrics'),dict):return False
    if row.get('currency') not in ('CNY','USD'):return False
    src=row.get('sources')
    if not isinstance(src,dict):return False
    return any(k in METRICS and number(v) is not None and isinstance(src.get(k),str)
               and src[k].startswith('https://') for k,v in row['metrics'].items())


def _merge_financials(old, new):
    """Merge verified metric by metric; one missing statement cannot erase history."""
    periods={}
    for data in (old,new):
        if not isinstance(data,list):continue
        for entry in data:
            if not _valid_financial(entry):continue
            end=entry['end']
            current=periods.setdefault(end,{'period':period_id(end),'end':end,
                'currency':entry['currency'],'metrics':{},'sources':{},'basis':{}})
            if current['currency']!=entry['currency']:continue
            for metric,value in entry['metrics'].items():
                if metric not in METRICS or number(value) is None:continue
                source=entry['sources'].get(metric)
                if not isinstance(source,str) or not source.startswith('https://'):continue
                current['metrics'][metric]=value
                current['sources'][metric]=source
                basis=entry.get('basis',{}).get(metric) if isinstance(entry.get('basis'),dict) else None
                if basis in ('instant','YTD','quarter'):
                    current['basis'][metric]=basis
                else:
                    current['basis'].pop(metric,None)
    return [v for k,v in sorted(periods.items()) if v['metrics']]


def _merge_dated(old,new,datekey,required_keys):
    found={}
    for entries in (old,new):
        if not isinstance(entries,list):continue
        for entry in entries:
            if not isinstance(entry,dict):continue
            key=entry.get(datekey)
            if not isinstance(key,str) or not key:continue
            if not all(entry.get(f) is not None for f in required_keys):continue
            if not str(entry.get('source','')).startswith('https://'):continue
            found[key]=entry
    return sorted(found.values(),key=lambda x:x[datekey])


def preserve_if_failed(previous, new):
    """Keep last sourced observations; update only successful, nonempty parts."""
    previous=previous if isinstance(previous,dict) else {}
    merged=empty_company({'reportCurrency':new['currency'],'marketCurrency':new['marketCurrency']})
    merged.update({k:v for k,v in previous.items() if k not in merged})
    merged['financials']=_merge_financials(previous.get('financials'),new.get('financials'))
    merged['prices']=_merge_dated(previous.get('prices'),new.get('prices'),'date',('close','currency'))
    merged['caps']=_merge_dated(previous.get('caps'),new.get('caps'),'date',('marketCap','currency'))
    oldreports=previous.get('reports') if isinstance(previous.get('reports'),list) else []
    docs={}
    for entries in (oldreports,new.get('reports') or []):
        for entry in entries:
            if isinstance(entry,dict) and str(entry.get('url','')).startswith('https://'):
                docs[entry['url']]=entry
    merged['reports']=sorted(docs.values(),key=lambda r:r.get('date',''),reverse=True)
    quote=new.get('quote') or previous.get('quote')
    merged['quote']=quote if isinstance(quote,dict) and str(quote.get('source','')).startswith('https://') else None
    merged['status']=new.get('status',[])
    merged['currency']=new['currency'];merged['marketCurrency']=new['marketCurrency']
    merged['updatedAt']=iso_now() if any(new.get(k) for k in ('prices','caps','financials','reports','quote')) else previous.get('updatedAt')
    return merged


def run():
    DATA.mkdir(parents=True,exist_ok=True)
    dashboard=DATA/'dashboard.json'
    # A corrupt/partial cache should be fixed manually, not silently overwritten.
    previous=json.loads(dashboard.read_text(encoding='utf-8')) if dashboard.exists() else {}
    if not isinstance(previous,dict):raise ValueError('Existing dashboard.json must contain a JSON object')
    infos=json.loads((DATA/'companies.json').read_text(encoding='utf-8'))
    if not isinstance(infos,list) or not infos:raise ValueError('companies.json needs a nonempty array')
    result={'schemaVersion':2,'generatedAt':iso_now(),
            'notes':['价格为最新可得收盘价（非实时）；市值仅使用有日期的股数观察值估算，不追溯使用今日股数。',
                     '财务数据以原币原单位保存；中国财报现金流/利润表季度数据为年初累计（YTD），不可相加。',
                     'SEC 文件和 CNINFO 索引只列出已核实的披露，6-K 并不必然等于季报。',
                     '抓取失败保留有来源链接的旧数据，status 显示本次抓取情况。'],
            'fx':fetch_fx(), 'companies':{}}
    if result['fx']['usdCny'] is None:
        oldfx=previous.get('fx')
        if isinstance(oldfx,dict) and number(oldfx.get('usdCny')) and oldfx.get('source'):
            result['fx']=dict(oldfx)
            # A prior fixing is never labelled today's official rate.
            today=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()
            result['fx']['status']='stale' if oldfx.get('date')!=today else 'unavailable'
        else:
            result['fx']['status']='unavailable'
    oldcompanies=previous.get('companies') if isinstance(previous.get('companies'),dict) else {}
    for info in infos:
        print('UPDATING',info['name'],flush=True)
        row=empty_company(info)
        steps=[('行情',lambda:fetch_prices(info)),
               ('财务报表',lambda:fetch_sec_facts(info) if info['id']=='mt' else fetch_cn_financials(info)),
               ('披露原文',lambda:fetch_sec_reports(info) if info['id']=='mt' else fetch_cn_reports(info))]
        for label,fn in steps:
            try:
                obj=fn()
                if label=='行情':
                    row['prices'],row['quote'],row['caps']=obj
                    count=len(row['prices'])
                elif label=='财务报表':
                    row['financials']=obj
                    count=len(obj)
                else:
                    row['reports']=obj
                    count=len(obj)
                row['status'].append({'task':label,'ok':count>0,'count':count})
            except Exception as e:
                print('WARN',info['id'],label,str(e)[:500],file=sys.stderr)
                row['status'].append({'task':label,'ok':False,'count':0,'error':str(e)[:250]})
        result['companies'][info['id']]=preserve_if_failed(oldcompanies.get(info['id'],{}),row)
    temp=dashboard.with_suffix('.json.tmp')
    try:
        temp.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
        os.replace(temp,dashboard)
    finally:
        if temp.exists():temp.unlink()
    print('WROTE',dashboard,[(k,len(v.get('financials',[])),len(v.get('reports',[])),len(v.get('prices',[]))) for k,v in result['companies'].items()])

if __name__=='__main__':run()