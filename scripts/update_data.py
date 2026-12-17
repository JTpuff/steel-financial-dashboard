#!/usr/bin/env python3
"""Refresh only verified-source observations; missing data stays missing.

All financial statement amounts are stored as raw currency units, not billions.
The user-facing dashboard chooses a display unit.  Each period has its own
source URL and classification. Do not extrapolate historical market caps.
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
HEADERS = {'User-Agent': os.environ.get('SEC_USER_AGENT','GlobalSteelDashboard/1.0 (https://github.com/jtpuff/steel-financial-dashboard)'), 'Accept': 'application/json'}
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
    'net_profit':['归属于母公司所有者的净利润', '归属于母公司股东的净利润', '归属母公司股东的净利润','净利润'],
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
    now=now or dt.date.today()
    return list(range(now.year-10, now.year))  # 10 completed calendar years, not current incomplete year


def empty_company(info):
    return {'currency':info['reportCurrency'], 'marketCurrency':info['marketCurrency'],
            'prices':[], 'caps':[], 'quote':None, 'financials':[], 'reports':[], 'status':[], 'updatedAt':None}


def external_request(url, **kwargs):
    import requests
    return requests.get(url, headers=HEADERS, timeout=40, **kwargs)


def fetch_sec_facts(info):
    import requests
    cik=info['secCik']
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
                    if f.get('form') not in ('20-F','6-K','10-K','10-Q'): continue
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
            key=end
            row=out.setdefault(key, {'period':period_id(end),'end':end,'currency':'USD','metrics':{},'sources':{},'basis':{}})
            # Flows: prefer YTD for Q1,Q2,Q3, full-year for Q4. Annual is maintained as YTD; not quarter-additive.
            quarter=int(end[5:7])//3
            if metric in FLOW_KEYS and quarter==4 and not (330 <= days <= 380): continue
            if metric in FLOW_KEYS and quarter in (2,3) and not (150 <= days <= 300): continue
            link=f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accn.replace("-", "")}/'
            row['metrics'][metric]=val
            row['sources'][metric]=link
            row['basis'][metric]='YTD' if metric in FLOW_KEYS else 'instant'
    return sorted(out.values(),key=lambda x:x['end'])


def match_cn_metric(column, candidates):
    normalized=lambda x:re.sub(r'[\s（）()_:：]','',str(x))
    s=normalized(column)
    for i,n in enumerate(candidates):
        n=normalized(n)
        if s==n or s.startswith(n+'(') or s.startswith(n+'（'): return 1000-i
    # Avoid substring matching e.g. cash flow to cash; only exact canonical labels.
    return 0


def parse_ak_frame(df, category, url):
    """Current AKShare stock_financial_report_sina returns one row per 报告日
    (YYYYMMDD) and one column per financial line. Older versions sometimes
    yield a transposed table; support both layouts without inventing values.
    """
    if df is None or df.empty: return []
    rows=[]
    columns=list(df.columns)
    date_cols={c:period_end(c) for c in columns if period_end(c)}
    if date_cols:
        labelcol=next((c for c in columns if c not in date_cols),columns[0])
        for row in df.to_dict('records'):
            label=str(row.get(labelcol,''))
            metric=next((key for key,names in CN_FIELDS.items()
                         if any(match_cn_metric(label,[n]) for n in names)),None)
            if not metric:continue
            for col,end in date_cols.items():
                rows.append((end,metric,number(row.get(col)),label))
    else:
        possible=next((c for c in columns if str(c) in ('报表日期','报告期','日期','报告日')),None)
        if possible:
            for row in df.to_dict('records'):
                end=period_end(row.get(possible))
                if not end:continue
                # Skip standalone parent-company rows; the dashboard uses consolidated statements.
                category_type=str(row.get('类型',''))
                if '母公司' in category_type and '合并' not in category_type:continue
                for col in columns:
                    metric=next((k for k,names in CN_FIELDS.items()
                                 if any(match_cn_metric(col,[n]) for n in names)),None)
                    if metric: rows.append((end,metric,number(row.get(col)),str(col)))
    return [(end,k,v,label,url,category) for end,k,v,label in rows if v is not None]


def fetch_cn_financials(info):
    import akshare as ak
    eligible=set(year_window()) | {dt.date.today().year}
    out={}
    for category,segment in [('利润表','vFD_ProfitStatement'),('资产负债表','vFD_BalanceSheet'),('现金流量表','vFD_CashFlow')]:
        url=f'https://money.finance.sina.com.cn/corp/go.php/{segment}/stockid/{info["code"]}/ctrl/part/displaytype/4.phtml'
        try:
            df=ak.stock_financial_report_sina(stock=info['akSymbol'],symbol=category)
            extracted=parse_ak_frame(df,category,url)
        except Exception as e:
            print(f'WARN {info["id"]}: {category}: {e}',file=sys.stderr)
            continue
        allowed={'利润表':{'revenue','cost_of_sales','gross_profit','operating_profit','net_profit','ebitda'},'资产负债表':BALANCE_KEYS,'现金流量表':{'operating_cf','investing_cf','financing_cf','capex'}}[category]
        for end,metric,val,label,source,cat in extracted:
            if metric not in allowed:continue
            if int(end[:4]) not in eligible or end>dt.date.today().isoformat():continue
            # Some statements expose same label in multiple subcolumns; never mix YTD and discrete quarter.
            row=out.setdefault(end,{'period':period_id(end),'end':end,'currency':'CNY','metrics':{},'sources':{},'basis':{}})
            if metric in row['metrics']: continue
            row['metrics'][metric]=val
            row['sources'][metric]=source
            row['basis'][metric]='instant' if metric in BALANCE_KEYS else 'YTD'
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
        if match and (today in text or today.replace('-','/') in text or
                      dt.date.fromisoformat(today).strftime('%d/%m/%Y') in text):
            n=float(match.group(1))
            if 3<n<12:return {'usdCny':n,'date':today,'source':url,'status':'official'}
    except Exception as e:print(f'WARN fx: {e}',file=sys.stderr)
    return {'usdCny':None,'date':None,'source':url,'status':'unavailable'}


def fetch_sec_reports(info):
    """SEC submissions: verified SEC filing URLs. These may open filing folders,
    not a PDF; UI describes them accurately as source filing pages.
    """
    url=f'https://data.sec.gov/submissions/CIK{info["secCik"]}.json'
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
            if form not in ('20-F','6-K'):continue
            fd=s.get('filingDate',[])[i]
            reportdate=(s.get('reportDate') or [None]*len(s.get('form',[])))[i]
            fiscal_year=int((reportdate or fd)[:4]) if form=='20-F' else int(fd[:4])
            if fiscal_year not in years or fd>dt.date.today().isoformat():continue
            acc=s['accessionNumber'][i]
            src=f'https://www.sec.gov/Archives/edgar/data/{int(info["secCik"])}/{acc.replace("-","")}/{s["primaryDocument"][i]}'
            docs.append({'year':fiscal_year,'period':None,'type':'年报（20-F）' if form=='20-F' else '监管披露（6-K，未核定季度）',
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
    for page in range(1,15):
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
        if not result.get('hasMore'): break
    return sorted({d['url']:d for d in docs}.values(),key=lambda d:d['date'],reverse=True)


def preserve_if_failed(previous, new):
    """Preserve last verified observations when a provider temporarily fails."""
    merged=dict(previous)
    for name in ('prices','caps','financials','reports'):
        if new.get(name):merged[name]=new[name]
    if new.get('quote'):merged['quote']=new['quote']
    merged['status']=new.get('status',[])
    merged['currency']=new['currency'];merged['marketCurrency']=new['marketCurrency']
    if any(new.get(name) for name in ('prices','caps','financials','reports')): merged['updatedAt']=iso_now()
    return merged


def run():
    DATA.mkdir(exist_ok=True)
    previous=json.loads((DATA/'dashboard.json').read_text()) if (DATA/'dashboard.json').exists() else {}
    infos=json.loads((DATA/'companies.json').read_text())
    result={'schemaVersion':2,'generatedAt':iso_now(),
            'notes':['价格为最新可得收盘价（非实时）；市值仅使用最新股数估算当期，不追溯估算历史市值。',
                     '财务数据以原币原单位保存；中国财报现金流/利润表季度数据为年初累计（YTD），不可相加。',
                     'SEC 文件和 CNINFO 索引只列出已核实的披露，6-K 并不必然等于季报。'],
            'fx':fetch_fx(), 'companies':{}}
    if result['fx']['usdCny'] is None:
        result['fx']=previous.get('fx',result['fx'])
        # Never label a previous day's fixing as today's or trust a cached unknown status.
        if result['fx'].get('date')!=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat():
            result['fx']['status']='stale' if result['fx'].get('usdCny') else 'unavailable'
        elif result['fx'].get('status')!='official':
            result['fx']['status']='unavailable'
    for info in infos:
        print('UPDATING',info['name'],flush=True)
        row=empty_company(info)
        steps=[('行情', lambda: fetch_prices(info)),
               ('财务报表', lambda: fetch_sec_facts(info) if info['id']=='mt' else fetch_cn_financials(info)),
               ('披露原文', lambda: fetch_sec_reports(info) if info['id']=='mt' else fetch_cn_reports(info))]
        for label,fn in steps:
            try:
                obj=fn()
                if label=='行情':row['prices'],row['quote'],row['caps']=obj
                elif label=='财务报表':row['financials']=obj
                else:row['reports']=obj
                row['status'].append({'task':label,'ok':bool(obj),'count':len(obj) if isinstance(obj,list) else len(obj[0])})
            except Exception as e:
                print('WARN',info['id'],label,str(e)[:500],file=sys.stderr)
                row['status'].append({'task':label,'ok':False,'error':str(e)[:250]})
        result['companies'][info['id']]=preserve_if_failed(previous.get('companies',{}).get(info['id'],{}),row)
    tmp=(DATA/'dashboard.json.tmp')
    tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    os.replace(tmp,DATA/'dashboard.json')
    print('WROTE',DATA/'dashboard.json',[(k,len(v['financials']),len(v['reports']),len(v['prices'])) for k,v in result['companies'].items()])

if __name__=='__main__':run()
