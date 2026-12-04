import json,re
from decimal import Decimal
from urllib.parse import urljoin,urlsplit,parse_qs
from bs4 import BeautifulSoup
BASE='https://codex.fao.org/codex-texts/codex-online-databases/pesticides-residues/pesticide-index'

def clean(s): return ' '.join(s.split())

def official(url):
    p=urlsplit(url)
    if p.scheme!='https' or p.hostname!='codex.fao.org': raise ValueError('Unexpected source '+url)
    return url

def index(html):
    result={}
    for a in BeautifulSoup(html,'html.parser').select('a[href]'):
        url=urljoin(BASE+'/',a['href']); p=urlsplit(url)
        if not p.path.endswith('/pesticide-details'): continue
        m=re.fullmatch(r'(.+)\s+\((\d+)\)',clean(a.get_text(' ')))
        if not m: raise ValueError('Unrecognized pesticide link')
        k=str(int(m[2])); row=(m[1],official(url))
        if k in result and result[k]!=row: raise ValueError('Conflicting pesticide ID '+k)
        result[k]=row
    return result

def parse_detail(html,pid,name,url):
    soup=BeautifulSoup(html,'html.parser')
    if not any(re.match(r'^0*'+re.escape(pid)+r'\s*[-–]\s*',clean(h.get_text(' '))) for h in soup.select('h1,h2,h3,h4')): raise ValueError('Pesticide heading missing: '+pid)
    tables=[]
    for t in soup.select('table'):
        headers=[clean(x.get_text(' ')).lower() for x in t.select('tr')[0].find_all(['th','td'],recursive=False)] if t.select('tr') else []
        if {'commodities','mrl','year','symbols','notes'} <= set(headers): tables.append((t,headers))
    if len(tables)!=1: raise ValueError('Expected one MRL table: '+pid)
    t,h=tables[0]; out=[]
    # Preserve the full visible residue-definition paragraph where exposed.
    defs=[clean(x.get_text(' ')) for x in soup.select('p,li,div') if clean(x.get_text(' ')).lower().startswith('residue definition:') and not x.find(['p','div','li'])]
    definition=' | '.join(dict.fromkeys(defs))
    for tr in t.select('tr')[1:]:
        cells=tr.find_all(['td','th'],recursive=False)
        if len(cells)!=len(h): raise ValueError('Unexpected table row shape: '+pid)
        d=dict(zip(h,cells)); val=lambda k: clean(d[k].get_text(' '))
        commodity=val('commodities'); raw=val('mrl'); a=d['commodities'].find('a',href=True)
        if not commodity or not a: raise ValueError('Missing commodity link: '+pid)
        cu=official(urljoin(url,a['href'])); cid=parse_qs(urlsplit(cu).query).get('commodityId',[''])[0]
        if not cid: raise ValueError('Missing commodity identifier')
        m=re.fullmatch(r'(\d+(?:\.\d+)?)\s*mg\s*/\s*kg',raw,re.I)
        if raw and not m: raise ValueError('Unknown MRL format: '+raw)
        out.append(dict(pesticide_id=pid,pesticide=name,commodity_id=cid,commodity=commodity,mrl=str(Decimal(m[1]).normalize()) if m else '',unit='mg/kg' if m else '',year=val('year'),symbols=val('symbols'),notes=val('notes'),residue_definition=definition,source=url,commodity_source=cu,raw_mrl=raw))
    if not out: raise ValueError('Empty MRL table: '+pid)
    return out

def groups(rows):
    out={}
    for r in rows:
        k=r['pesticide_id']+'|'+r['commodity_id']; v={a:b for a,b in r.items() if a not in ('source','commodity_source','raw_mrl')}
        if v not in out.setdefault(k,[]): out[k].append(v)
    return {k:sorted(v,key=lambda r:json.dumps(r,sort_keys=True)) for k,v in out.items()}

def validate(rows,idx,old=None):
    g=groups(rows); numeric=sum(bool(r['mrl']) for r in rows)
    if len(idx)<200 or numeric<6500: raise ValueError(f'Coverage below initial guard: {len(idx)} pesticides, {numeric} numerical rows')
    if {r['pesticide_id'] for r in rows}!=set(idx): raise ValueError('Incomplete pesticide coverage')
    if old and (len(g)<len(old)*.98 or not {k.split('|')[0] for k in old} <= {k.split('|')[0] for k in g}): raise ValueError('Coverage decreased; manual review required')
    return g
