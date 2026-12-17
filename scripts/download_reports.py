#!/usr/bin/env python3
"""Manually download verified public PDF filings (optional).

Only files downloaded and validated as PDF are marked archived. SEC HTML
filing pages remain external links. Files are not fabricated by year/title.
"""
import argparse
import json
import re
import hashlib
from pathlib import Path
from urllib.parse import urlparse
import requests

ROOT=Path(__file__).resolve().parents[1]
MAX_FILE=25*1024*1024

def archive(limit=250):
    path=ROOT/'data/dashboard.json';d=json.loads(path.read_text())
    count=0
    for company,c in d.get('companies',{}).items():
        for doc in c.get('reports',[]):
            if count>=limit:break
            url=doc.get('url','')
            if not url.startswith('https://') or doc.get('archived'):continue
            if urlparse(url).hostname not in ('static.cninfo.com.cn','www.sec.gov','corporate.arcelormittal.com'):continue
            if not urlparse(url).path.lower().endswith('.pdf'):continue
            file_id=hashlib.sha256(url.encode()).hexdigest()[:12]
            target=ROOT/'reports'/company/str(doc['year'])/(file_id+'.pdf')
            target.parent.mkdir(parents=True,exist_ok=True)
            try:
                if not target.exists():
                    with requests.get(url,timeout=55,stream=True,headers={'User-Agent':'GlobalSteelDashboard/1.0'}) as r:
                        r.raise_for_status()
                        size=0
                        with target.open('wb') as fh:
                            for chunk in r.iter_content(128*1024):
                                size+=len(chunk)
                                if size>MAX_FILE: raise ValueError('too large')
                                fh.write(chunk)
                with target.open('rb') as fh: valid=fh.read(5)==b'%PDF-'
                if not valid:raise ValueError('not PDF')
                doc['archived']=True;doc['archivedUrl']=str(target.relative_to(ROOT)).replace('\\','/')
                count+=1
                print('archived',doc['year'],doc['title'][:50],target)
            except Exception as e:
                print('skip',url[:100],str(e)[:80]);target.unlink(missing_ok=True)
    path.write_text(json.dumps(d,indent=2,ensure_ascii=False)+'\n')
    print('Total archived:',count)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--limit',type=int,default=250)
    archive(parser.parse_args().limit)
