#!/usr/bin/env python3
"""Incremental public steel dashboard data pipeline; never rewrites legacy data.json."""
from __future__ import annotations
import argparse
import json
import logging
import math
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'data' / 'live_data.json'
COMPANIES = {
    'arcelormittal': {'name': 'ArcelorMittal', 'ticker': 'MT', 'market': 'NYSE', 'currency': 'USD', 'ak_code': None},
    'baosteel': {'name': '宝钢股份 Baosteel', 'ticker': '600019.SS', 'market': 'SSE', 'currency': 'CNY', 'ak_code': '600019'},
    'valin': {'name': '华菱钢铁 Valin Steel', 'ticker': '000932.SZ', 'market': 'SZSE', 'currency': 'CNY', 'ak_code': '000932'},
}
# Documented upstreams. The data are not company-verified; see README for caveats.
A_SHARE_FINANCIAL_SOURCE = 'https://data.eastmoney.com/'
CNINFO_SOURCE = 'https://www.cninfo.com.cn/new/index'
AM_IR_SOURCE = 'https://corporate.arcelormittal.com/investors'


def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def safe_number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        val = float(value)
        return round(val, 6) if math.isfinite(val) else None
    except (ValueError, TypeError, OverflowError):
        return None


def iso_date(value):
    if value is None:
        return None
    try:
        import pandas as pd
        t = pd.to_datetime(value, errors='coerce')
        if pd.isna(t):
            return None
        return t.date().isoformat()
    except (ValueError, TypeError):
        return None


def is_safe_https(url):
    if not isinstance(url, str):
        return False
    try:
        p = urlparse(url)
        return p.scheme == 'https' and bool(p.hostname) and not p.username and not p.password
    except ValueError:
        return False


def read_previous():
    if not OUTPUT.exists():
        return {}
    try:
        old = json.loads(OUTPUT.read_text(encoding='utf-8'))
        return old if isinstance(old, dict) else {}
    except (OSError, json.JSONDecodeError):
        logging.warning('Previous snapshot invalid, starting with empty data')
        return {}


def fetch_quote(ticker, yahoo=None):
    if yahoo is None:
        import yfinance as yahoo
    stock = yahoo.Ticker(ticker)
    h = stock.history(period='12d', interval='1d', auto_adjust=False)
    if h is None or h.empty or 'Close' not in h:
        raise ValueError('No valid daily closing prices from provider')
    clean = h['Close'].dropna()
    if clean.empty:
        raise ValueError('No non-null close')
    close = safe_number(clean.iloc[-1])
    if close is None or close <= 0:
        raise ValueError('Invalid close')
    d = iso_date(clean.index[-1])
    if not d or d > date.today().isoformat():
        raise ValueError('Invalid quote date')
    market_cap = None
    try:
        market_cap = safe_number(stock.fast_info.get('market_cap'))
        if market_cap is not None and market_cap <= 0:
            market_cap = None
    except (AttributeError, ValueError, TypeError, KeyError):
        pass
    return {'close': close, 'date': d, 'market_cap': market_cap,
            'price_type': 'unadjusted_daily_close', 'source': 'Yahoo Finance via yfinance',
            'source_url': f'https://finance.yahoo.com/quote/{ticker}/', 'fetched_at': utcnow()}


def first_number(row, candidates):
    for key in candidates:
        if key in row and safe_number(row[key]) is not None:
            return safe_number(row[key])
    return None


def fetch_a_financials(code, ak=None):
    if ak is None:
        import akshare as ak
    profit = ak.stock_profit_sheet_by_report_em(symbol=code)
    balance = ak.stock_balance_sheet_by_report_em(symbol=code)
    if profit is None or profit.empty:
        raise ValueError('Eastmoney profit statement empty')
    if balance is None:
        raise ValueError('Eastmoney balance statement unavailable')
    # Eastmoney source values in CNY yuan; convert to CNY millions. Do not silently
    # accept scaled 万元/亿元 fields or guessed aliases.
    dates = ('REPORT_DATE', '报告日期', '报告期')
    revenue_keys = ('TOTAL_OPERATE_INCOME', 'OPERATE_INCOME', '营业总收入', '营业收入')
    profit_keys = ('PARENT_NETPROFIT', '归属于母公司股东的净利润', '归属于母公司所有者的净利润')
    assets_keys = ('TOTAL_ASSETS', '资产总计', '总资产')
    def dated(frame):
        records = {}
        for row in frame.to_dict(orient='records'):
            d = next((iso_date(row.get(k)) for k in dates if iso_date(row.get(k))), None)
            if d and d <= date.today().isoformat() and d[5:] in ('12-31', '09-30', '06-30', '03-31'):
                # prefer first entry (typically newest/restated) for each report period
                records.setdefault(d, row)
        return records
    prof = dated(profit)
    bals = dated(balance)
    periods = []
    for d in sorted(set(prof) | set(bals), reverse=True):
        p, b = prof.get(d, {}), bals.get(d, {})
        revenue = first_number(p, revenue_keys)
        net = first_number(p, profit_keys)
        assets = first_number(b, assets_keys)
        if all(x is None for x in (revenue, net, assets)):
            continue
        periods.append({'period_end': d, 'period_type': 'FY' if d.endswith('12-31') else 'YTD',
                        'revenue': round(revenue / 1e6, 3) if revenue is not None else None,
                        'net_profit_parent': round(net / 1e6, 3) if net is not None else None,
                        'total_assets': round(assets / 1e6, 3) if assets is not None else None})
    if not periods:
        raise ValueError('No recognized CNY statement columns/periods; verify upstream schema')
    return {'currency': 'CNY', 'unit': 'million', 'basis': 'consolidated_YTD_except_FY',
            'periods': periods[:36], 'source': 'Eastmoney via AKShare (statement data)',
            'source_url': A_SHARE_FINANCIAL_SOURCE, 'fetched_at': utcnow()}


def fetch_am_financials(yahoo=None):
    if yahoo is None:
        import yfinance as yahoo
    stock = yahoo.Ticker('MT')
    frame = stock.income_stmt
    balances = stock.balance_sheet
    if frame is None or frame.empty:
        raise ValueError('Yahoo Finance MT annual income statement empty')
    def frame_by_date(df):
        result = {}
        if df is None or df.empty:
            return result
        for col in df.columns:
            d = iso_date(col)
            if d and d <= date.today().isoformat():
                result[d] = df[col].to_dict()
        return result
    income = frame_by_date(frame)
    balance = frame_by_date(balances)
    periods = []
    for d in sorted(set(income) | set(balance), reverse=True):
        rev = first_number(income.get(d, {}), ('Total Revenue', 'Operating Revenue'))
        net = first_number(income.get(d, {}), ('Net Income Common Stockholders', 'Net Income'))
        assets = first_number(balance.get(d, {}), ('Total Assets',))
        if all(v is None for v in (rev, net, assets)):
            continue
        periods.append({'period_end': d, 'period_type': 'FY',
                        'revenue': round(rev / 1e6, 3) if rev is not None else None,
                        'net_profit_parent': round(net / 1e6, 3) if net is not None else None,
                        'total_assets': round(assets / 1e6, 3) if assets is not None else None})
    if not periods:
        raise ValueError('No recognized MT financial fields')
    return {'currency': 'USD', 'unit': 'million', 'basis': 'annual_Yahoo_reported',
            'periods': periods[:12], 'source': 'Yahoo Finance via yfinance (aggregated statements)',
            'source_url': 'https://finance.yahoo.com/quote/MT/financials/', 'fetched_at': utcnow()}


def fetch_a_reports(code, start, end, ak=None):
    if ak is None:
        import akshare as ak
    frame = ak.stock_zh_a_disclosure_report_cninfo(symbol=code, market='沪深京',
                start_date=start.strftime('%Y%m%d'), end_date=end.strftime('%Y%m%d'))
    if frame is None or frame.empty:
        return []
    records = []
    for row in frame.to_dict(orient='records'):
        title = str(row.get('公告标题') or '')
        # Exclude corrections, forecasts, abstracts. Announcements are only links,
        # not parsed/reconciled values. Exact primary report title retained.
        if not re.search(r'(年度报告|半年度报告|季度报告|一季度报告|三季度报告)', title):
            continue
        if re.search(r'(摘要|英文版|更正|修订|取消|问询|提示|预告)', title):
            continue
        url = row.get('公告链接')
        d = iso_date(row.get('公告时间'))
        if is_safe_https(url) and d and start.isoformat() <= d <= end.isoformat():
            records.append({'title': title, 'published_at': d, 'url': url, 'source': 'CNINFO'})
    by_url = {r['url']: r for r in records}
    return sorted(by_url.values(), key=lambda r: (r['published_at'], r['title']), reverse=True)[:16]


def update(mode='all', yahoo=None, ak=None, today=None):
    old = read_previous()
    payload = {
        'schema_version': 1, 'generated_at': utcnow(), 'scope': 'public_market_data_only',
        'disclaimer': 'Quotes are latest available close, NOT real-time. Financial periods mix FY and YTD; currencies are not converted.',
        'companies': {},
    }
    today = today or date.today()
    outcomes = {'attempts': 0, 'success': 0, 'errors': []}
    for cid, company in COMPANIES.items():
        previous = old.get('companies', {}).get(cid, {})
        result = {**company, 'quote': previous.get('quote'),
                  'financials': previous.get('financials'), 'reports': previous.get('reports', []),
                  'status': dict(previous.get('status', {}))}
        if mode in ('all', 'quotes'):
            outcomes['attempts'] += 1
            try:
                result['quote'] = fetch_quote(company['ticker'], yahoo=yahoo)
                result['status']['quote'] = 'ok'
                outcomes['success'] += 1
            except Exception as e:
                logging.warning('%s quote: %s', cid, e)
                result['status']['quote'] = 'stale' if result['quote'] else 'unavailable'
                outcomes['errors'].append(f'{cid} quote: {e}')
        if mode in ('all', 'financials'):
            outcomes['attempts'] += 1
            try:
                result['financials'] = (fetch_a_financials(company['ak_code'], ak=ak)
                        if company['ak_code'] else fetch_am_financials(yahoo=yahoo))
                result['status']['financials'] = 'ok'
                outcomes['success'] += 1
            except Exception as e:
                logging.warning('%s financials: %s', cid, e)
                result['status']['financials'] = 'stale' if result['financials'] else 'unavailable'
                outcomes['errors'].append(f'{cid} financials: {e}')
            if company['ak_code']:
                outcomes['attempts'] += 1
                try:
                    reports = fetch_a_reports(company['ak_code'], today - timedelta(days=540), today, ak=ak)
                    if not reports:
                        raise ValueError('No matching new primary reports in disclosure window')
                    result['reports'] = reports
                    result['status']['reports'] = 'ok'
                    outcomes['success'] += 1
                except Exception as e:
                    logging.warning('%s reports: %s', cid, e)
                    result['status']['reports'] = 'stale' if result['reports'] else 'unavailable'
                    outcomes['errors'].append(f'{cid} reports: {e}')
            else:
                result['status']['reports'] = 'ir_index_only'
                result['report_index_url'] = AM_IR_SOURCE
        payload['companies'][cid] = result
    # Avoid overwriting previously good data on total source outage; fail job visibly.
    if outcomes['success'] == 0:
        raise RuntimeError('Every requested upstream fetch failed; existing snapshot kept. Details: ' + '; '.join(outcomes['errors'])[:900])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    tmp.replace(OUTPUT)
    return outcomes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=['all', 'quotes', 'financials'], default='all')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        summary = update(mode=args.mode)
        logging.info('Success %s/%s fetches; snapshot: %s', summary['success'], summary['attempts'], OUTPUT)
        if summary['errors']:
            logging.warning('Partial outage: %s', '; '.join(summary['errors'])[:900])
    except Exception as e:
        logging.error('%s', e)
        sys.exit(1)

if __name__ == '__main__':
    main()
