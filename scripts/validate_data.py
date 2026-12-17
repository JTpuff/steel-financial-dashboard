#!/usr/bin/env python3
"""Keep invalid, future-dated and fabricated rows out of the published data."""
import json,math,datetime as dt
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
data=json.loads((ROOT/'data/dashboard.json').read_text())
info=json.loads((ROOT/'data/companies.json').read_text())
assert data['schemaVersion']==2
assert isinstance(data.get('companies'),dict)
assert data.get('fx',{}).get('status') in ('official','unavailable','stale')
fix=data['fx'].get('usdCny')
assert fix is None or (isinstance(fix,(int,float)) and math.isfinite(fix) and 3<fix<12)
now=dt.date.today()
for i in info:
 c=data['companies'].get(i['id'],{})
 assert c.get('currency',i['reportCurrency'])==i['reportCurrency']
 for row in c.get('financials',[]):
  assert dt.date.fromisoformat(row['end'])<=now
  assert row['end'][5:] in ('03-31','06-30','09-30','12-31')
  for key,n in row['metrics'].items():
   assert isinstance(n,(int,float)) and math.isfinite(n) and not isinstance(n,bool), (i['id'],key)
   assert row.get('sources',{}).get(key,'').startswith('https://')
 for p in c.get('prices',[]):
  assert dt.date.fromisoformat(p['date'])<=now
  assert p['close']>0 and p['currency']==i['marketCurrency']
 for cap in c.get('caps',[]):
  assert dt.date.fromisoformat(cap['date'])<=now
  assert cap['marketCap']>0 and cap['currency']==i['marketCurrency']
  assert str(cap['source']).startswith('https://')
 for r in c.get('reports',[]):
  assert str(r['url']).startswith('https://')
  assert int(r['year'])<=now.year
print('VALID',[(x['id'],len(data['companies'].get(x['id'],{}).get('financials',[]))) for x in info])
