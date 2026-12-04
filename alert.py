"""Observation-only monitoring; durable outbox, no automatic legal certification."""
import os,json,gzip,hashlib,datetime,time,subprocess,sys,re,tempfile
from pathlib import Path
from urllib.parse import urlsplit,urljoin
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import legacy_eu as eu, legacy_codex as codex, legacy_fssai as fssai
ROOT=Path('state'); ROOT.mkdir(exist_ok=True)
SEED='https://fssai.gov.in/upload/uploadfiles/files/Comp_Contaminants_Regulations_03_02_2026_IX.pdf'
DISCOVERY='https://www.fssai.gov.in/food-law/regulations'
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat()
def canonical(x): return json.dumps(x,sort_keys=True,ensure_ascii=False,separators=(',',':'))
def digest(x): return hashlib.sha256(canonical(x).encode()).hexdigest()
def load(p,default):
    if not p.exists(): return default
    return json.loads(gzip.decompress(p.read_bytes()) if p.suffix=='.gz' else p.read_bytes())
def save(p,x):
    raw=canonical(x).encode(); raw=gzip.compress(raw,mtime=0) if p.suffix=='.gz' else raw
    if len(raw)>90*1024*1024: raise ValueError('State exceeds safe Git file size')
    t=p.with_suffix('.tmp'); t.write_bytes(raw); t.replace(p)
def session():
    s=requests.Session(); s.headers['User-Agent']='MRL-Alert-Lite/1.0 regulatory research'; s.mount('https://',HTTPAdapter(max_retries=Retry(total=2,backoff_factor=2,status_forcelist=[429,500,502,503,504],allowed_methods=['GET'],respect_retry_after_header=False))); return s
S=session()
def get(url,hosts):
    if urlsplit(url).scheme!='https' or urlsplit(url).hostname not in hosts: raise ValueError('Unexpected source host')
    r=S.get(url,timeout=(15,90)); r.raise_for_status()
    if urlsplit(r.url).scheme!='https' or urlsplit(r.url).hostname not in hosts: raise ValueError('Unexpected redirect')
    return r
FH={'fssai.gov.in','www.fssai.gov.in'}
def eu_source():
    rows=eu.decode_api_records(get(eu.EU_API,{urlsplit(eu.EU_API).hostname}).text); g,c=eu.group_eu(rows)
    if len(rows)<100000 or c['applicable_rows']<10000: raise ValueError('EU coverage below guard')
    # Preserve applicable and other scopes; historical-only changes are not current limit alerts.
    return {k:v for k,v in g.items() if v['scope']!='historical'}
def codex_source():
    def fetch(u): return get(codex.official(u),{'codex.fao.org'}).text
    idx=codex.index(fetch(codex.BASE)); rows=[]
    if len(idx)<200: raise ValueError('Incomplete Codex index')
    for pid,(name,url) in idx.items():
        rows.extend(codex.parse_detail(fetch(url),pid,name,url)); time.sleep(.5)
    if codex.index(fetch(codex.BASE))!=idx: raise ValueError('Codex index changed during fetch')
    g=codex.validate(rows,idx)
    return {k:{'pesticide':v[0]['pesticide'],'commodity':v[0]['commodity'],'mrl':' | '.join(sorted({r['mrl'] for r in v})),'unit':'mg/kg','effective_date':'Unknown; adoption year(s): '+', '.join(sorted({r['year'] for r in v})),'source':idx[v[0]['pesticide_id']][1],'variants':v} for k,v in g.items()}
def pdf(url):
    r=get(url,FH); data=r.content
    if len(data)>30*1024*1024 or not data.startswith(b'%PDF-'): raise ValueError('Invalid FSSAI PDF')
    return data

def fssai_source():
    r=get(DISCOVERY,FH); urls={urljoin(r.url,a['href']) for a in BeautifulSoup(r.text,'html.parser').select('a[href]') if re.search(r'comp[^/]*contaminant[^/]*\.pdf$',urlsplit(a['href']).path,re.I)}
    if not urls:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b=p.chromium.launch(); page=b.new_page(); page.goto(DISCOVERY,timeout=60000); page.wait_for_timeout(4000)
            urls={urljoin(page.url,a['href']) for a in BeautifulSoup(page.content(),'html.parser').select('a[href]') if re.search(r'comp[^/]*contaminant[^/]*\.pdf$',urlsplit(a['href']).path,re.I)}; b.close()
    urls={u for u in urls if urlsplit(u).hostname in FH}
    # Never guess which edition is legally current. Explicit override after review.
    selected=os.getenv('FSSAI_COMPENDIUM_URL') or SEED
    if selected not in urls: raise ValueError('Selected compendium not found on official listing; edition review required')
    if urls-{selected}: raise ValueError('Multiple compendium links; edition selection requires review')
    data=pdf(selected); issues=[]
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)/'source.pdf'; p.write_bytes(data); rows=fssai.extract_compendium(p,issues)
    if issues or len(rows)<1000: raise ValueError('Unsupported or incomplete FSSAI table')
    g={}
    for r in rows:
        k=canonical(fssai.comparison_key(r)); v={x:r[x] for x in ('mrl','qualifier','unit','residue_definition','subgroup')}; item=g.setdefault(k,dict(pesticide=r['pesticide'],commodity=r['commodity'],unit=r['unit'],source=selected,effective_date='Unknown; verify Gazette',variants=[]))
        if v not in item['variants']: item['variants'].append(v)
    for v in g.values(): v['variants'].sort(key=canonical); v['mrl']=' | '.join(sorted({r['mrl'] for r in v['variants']}))
    return g

def document_source(name,url):
    # Existing rendered listing parser; first page only, explicitly reported as coverage gap.
    links=eu.extract_fssai_page(name,url)['links']; out={}
    from pypdf import PdfReader
    import io
    for title,u in links:
        if re.search(r'format.*comment|format.*suggestion',title,re.I): continue
        data=pdf(u); reader=PdfReader(io.BytesIO(data)); pages=[]
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'source.pdf'; p.write_bytes(data)
            for i,page in enumerate(reader.pages,1):
                text=page.extract_text() or ''
                if len(text.strip())<100:
                    img=Path(tmp)/'page'; subprocess.run(['pdftoppm','-f',str(i),'-l',str(i),'-r','250','-png','-singlefile',str(p),str(img)],check=True,timeout=90,capture_output=True)
                    text=subprocess.run(['tesseract',str(img)+'.png','stdout','-l','eng+hin'],check=True,timeout=120,capture_output=True,text=True).stdout
                if not text.strip(): raise ValueError('Unreadable FSSAI PDF page')
                pages.append(text)
        relevant,category,pub,eff=eu.classify_pdf(title,'\n'.join(pages))
        out[u]=dict(reference=title,source=u,sha256=hashlib.sha256(data).hexdigest(),relevant=relevant,category=category,publication=pub,effective_date=eff or 'Unknown')
    return out

def enqueue(ledger,kind,body,key):
    ident=digest(key); ledger['messages'].setdefault(ident,dict(kind=kind,body=body,state='pending',created=now(),id=ident))
def observe(name,fetch,ledger,root=ROOT,documents=False):
    path=root/(name.replace(' ','_')+'.json.gz'); old=load(path,None)
    try:
        new=fetch()
        if not new: raise ValueError('Empty observation')
        if old and not documents and len(new)<len(old['records'])*.98: raise ValueError('Coverage decreased; previous snapshot retained')
        if old and not documents and name=='Codex' and not {k.split('|')[0] for k in old['records']}<={k.split('|')[0] for k in new}: raise ValueError('Codex pesticide coverage decreased')
    except Exception as e:
        # Do not log secret URLs or arbitrary exception bodies.
        reason=str(e)[:350] if isinstance(e,ValueError) else type(e).__name__
        health(ledger,name,reason); return
    health(ledger,name,None)
    if old is not None:
        prior=old['records']; generation=old['generation']+1
        for k in sorted(prior.keys()|new.keys()):
            a,b=prior.get(k),new.get(k)
            if a==b: continue
            if documents and (not b or not b['relevant'] or (a and a['sha256']==b['sha256'])): continue
            kind='Document candidate' if documents else 'New candidate' if a is None else 'Missing candidate — not confirmed withdrawal' if b is None else 'Observed revision'
            enqueue(ledger,kind,dict(authority=name,previous=a,revised=b,source=(b or a).get('source',''),review='Unverified observation; check official legal evidence'),[name,generation,k,a,b])
        if prior==new: return
    else: generation=0
    # Persist queue and snapshot together in the same Git commit before delivery.
    save(path,dict(records=new,generation=generation,observed_at=now()))
def health(ledger,name,reason):
    old=ledger['issues'].get(name)
    if reason and old!=reason:
        enqueue(ledger,'Monitoring failure',dict(authority=name,status=reason),[name,reason,now()]); ledger['issues'][name]=reason
    elif not reason: ledger['issues'].pop(name,None)
def persist():
    subprocess.run(['git','add','state'],check=True)
    if subprocess.run(['git','diff','--cached','--quiet']).returncode==1:
        subprocess.run(['git','commit','-m','Persist MRL observation and delivery state'],check=True); subprocess.run(['git','push'],check=True)
def payload(m):
    b=m['body']; lines=[m['kind'], 'Alert ID: '+m['id'][:16]]
    for k in ('authority','status','review','source'): 
        if b.get(k): lines.append(k+': '+str(b[k]))
    for label in ('previous','revised'):
        if label in b:
            r=b[label]; lines.append(label.upper()+': '+('Not observed' if r is None else '\n'.join(f'{k}: {r[k]}' for k in ('pesticide','commodity','mrl','unit','effective_date','reference','category','source') if r.get(k))))
    for label in ('previous','revised'):
        r=b.get(label)
        if r and r.get('variants'): lines.append(label+' variants: '+canonical(r['variants'])[:3000])
    return {'type':'message','attachments':[{'contentType':'application/vnd.microsoft.card.adaptive','contentUrl':None,'content':{'type':'AdaptiveCard','version':'1.2','body':[{'type':'TextBlock','text':'MRL Alert Lite — '+m['kind'],'weight':'Bolder','wrap':True},{'type':'TextBlock','text':'\n'.join(lines)[:12000],'wrap':True},{'type':'TextBlock','text':'Not a confirmed legal revision. Verify before changing laboratory specifications.','wrap':True}]}}]}
def deliver(ledger,save_commit,post=requests.post,url=None):
    url=url or os.getenv('TEAMS_WEBHOOK_URL',''); u=urlsplit(url)
    if u.scheme!='https' or not u.hostname or u.username or u.password: raise ValueError('Missing or invalid Teams webhook')
    for m in ledger['messages'].values():
        if m['state']!='pending': continue
        m['state']='uncertain'; save_commit()
        try:
            r=post(url,json=payload(m),timeout=30,allow_redirects=False)
            m['state']='accepted' if 200<=r.status_code<300 else 'pending' if r.status_code==429 else 'uncertain' if r.status_code>=500 else 'rejected'
        except requests.RequestException: m['state']='uncertain'
        save_commit()
        if m['state']=='pending': break # retry next run, no flood
    return {s:sum(m['state']==s for m in ledger['messages'].values()) for s in ('pending','accepted','uncertain','rejected')}
def main():
    p=ROOT/'ledger.json.gz'; ledger=load(p,{'messages':{},'issues':{}})
    def checkpoint(): save(p,ledger); persist()
    if '--test' in sys.argv:
        enqueue(ledger,'TEST ONLY',{'authority':'Demo','status':'Connectivity test, not an MRL change'},['test',now()]); checkpoint()
    else:
        health(ledger,'FSSAI coverage','Notification pagination not verified; compendium parser supports 213-entry layout only')
        for name,fn,docs in [('EU',eu_source,False),('Codex',codex_source,False),('FSSAI',fssai_source,False)]+[(n,lambda n=n,u=u:document_source(n,u),True) for n,u in eu.SOURCES.items() if n.startswith('FSSAI')]:
            observe(name,fn,ledger,documents=docs); checkpoint(); print(name,'checked',flush=True)
    print(deliver(ledger,checkpoint))
if __name__=='__main__': main()
