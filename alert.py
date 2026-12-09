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
    # A pinned official PDF is a historical observation, not a current legal baseline.
    selected=os.getenv('FSSAI_COMPENDIUM_URL') or SEED
    data=pdf(selected); issues=[]
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)/'source.pdf'; p.write_bytes(data); rows=fssai.extract_compendium(p,issues)
    if issues or len(rows)<1000: raise ValueError('Unsupported or incomplete FSSAI table')
    g={}
    for r in rows:
        k=canonical(fssai.comparison_key(r)); v={x:r[x] for x in ('mrl','qualifier','unit','residue_definition','subgroup')}; item=g.setdefault(k,dict(pesticide=r['pesticide'],commodity=r['commodity'],unit=r['unit'],source=selected,effective_date='Unknown; historical compendium reference only; verify Gazette',variants=[]))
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
        relevant,category,pub,eff=fssai.classify_document(title,'\n'.join(pages))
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
    if documents and old:
        # Keep previously seen documents when they leave the listing window.
        new={**old['records'],**new}
    if old is not None:
        prior=old['records']; generation=old['generation']+1
        for k in sorted(prior.keys()|new.keys()):
            a,b=prior.get(k),new.get(k)
            if a==b: continue
            if documents and (not b or not b['relevant'] or (a and a['sha256']==b['sha256'])): continue
            kind='Document candidate' if documents else 'New candidate' if a is None else 'Missing candidate — not confirmed withdrawal' if b is None else 'Observed revision'
            if documents:
                # Same PDF may appear in both FSSAI listings. Keep old ledger IDs intact.
                if any(m['kind']=='Document candidate' and (m['body'].get('revised') or {}).get('sha256')==b['sha256'] for m in ledger['messages'].values()): continue
                key=['FSSAI document',b['sha256']]
            else: key=[name,generation,k,a,b]
            enqueue(ledger,kind,dict(authority=name,previous=a,revised=b,source=(b or a).get('source',''),review='Unverified observation; check official legal evidence'),key)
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
def clean(v):
    return ' '.join(str(v or 'Unknown').split())

def summary(m):
    b=m['body']; a=b.get('previous') or {}; r=b.get('revised') or {}; x=r or a
    authority=clean(b.get('authority'))
    if m['kind'] in ('Monitoring failure','TEST ONLY'):
        return f"{authority}: {clean(b.get('status'))}"
    if m['kind']=='Document candidate':
        return f"{authority}: {clean(x.get('reference'))} — {clean(x.get('category'))}; manual review; effective: {clean(x.get('effective_date'))}"
    def limit(v):
        return f"{clean(v.get('mrl'))} {clean(v.get('unit'))}" if v else 'Not observed'
    return f"{authority} | {clean(x.get('pesticide') or x.get('pesticide_residue_name'))} | {clean(x.get('commodity') or x.get('product_name'))} | {limit(a)} → {limit(r)} | {m['kind']} | effective: {clean(x.get('effective_date'))}"

def write_report(messages,root=ROOT):
    batch=digest([m['id'] for m in messages])
    path=root/'reports'/(batch+'.md'); path.parent.mkdir(parents=True,exist_ok=True)
    lines=['# MRL Alert Lite — observation report','', 'Not confirmed legal revisions. Verify official evidence before updating LIMS.','']
    for i,m in enumerate(messages,1):
        lines.extend([f"## {i}. {summary(m)}",'', 'Observed: '+m['created'], 'Alert ID: '+m['id'], 'Official source: '+clean(m['body'].get('source')), ''])
    path.write_text('\n'.join(lines),encoding='utf-8')
    return batch,path

def payload(messages,report_url):
    counts={}
    for m in messages:
        a=clean(m['body'].get('authority')); counts[a]=counts.get(a,0)+1
    lines=[f"{len(messages)} observations / warnings", ', '.join(f'{k}: {v}' for k,v in sorted(counts.items()))]
    for m in messages[:8]:
        line=summary(m)[:550]
        source=m['body'].get('source','')
        if urlsplit(source).scheme=='https' and urlsplit(source).hostname in FH|{'codex.fao.org','api.datalake.sante.service.ec.europa.eu'}:
            line+='\n[Official source]('+source+')'
        lines.append(line)
    if len(messages)>8: lines.append(f'{len(messages)-8} more — see complete report.')
    return {'type':'message','attachments':[{'contentType':'application/vnd.microsoft.card.adaptive','contentUrl':None,'content':{'type':'AdaptiveCard','version':'1.2','body':[{'type':'TextBlock','text':'MRL Alert Lite — consolidated update','weight':'Bolder','wrap':True},{'type':'TextBlock','text':'\n\n'.join(lines),'wrap':True},{'type':'TextBlock','text':'Not confirmed legal revisions. Verify before changing laboratory specifications.','wrap':True}], 'actions':[{'type':'Action.OpenUrl','title':'Complete change report','url':report_url}]}}]}

def deliver(ledger,save_commit,post=requests.post,url=None,root=ROOT,test_only=False):
    url=url or os.getenv('TEAMS_WEBHOOK_URL',''); u=urlsplit(url)
    if u.scheme!='https' or not u.hostname or u.username or u.password: raise ValueError('Missing or invalid Teams webhook')
    messages=[m for m in ledger['messages'].values() if m['state']=='pending' and (m['kind']=='TEST ONLY')==test_only]
    if messages:
        batch,path=write_report(messages,root)
        repo=os.getenv('GITHUB_REPOSITORY','abhizm/mrl-alert-lite'); branch=os.getenv('GITHUB_REF_NAME','main')
        report_url=f'https://github.com/{repo}/blob/{branch}/state/reports/{path.name}'
        card=payload(messages,report_url)
        for m in messages: m['state']='uncertain'; m['batch']=batch
        save_commit()
        try:
            r=post(url,json=card,timeout=30,allow_redirects=False)
            status='accepted' if 200<=r.status_code<300 else 'pending' if r.status_code==429 else 'uncertain' if r.status_code>=500 else 'rejected'
        except requests.RequestException: status='uncertain'
        for m in messages: m['state']=status
        save_commit()
    return {s:sum(m['state']==s for m in ledger['messages'].values()) for s in ('pending','accepted','uncertain','rejected')}
def main():
    p=ROOT/'ledger.json.gz'; ledger=load(p,{'messages':{},'issues':{}})
    def checkpoint(): save(p,ledger); persist()
    if '--test' in sys.argv:
        enqueue(ledger,'TEST ONLY',{'authority':'Demo','status':'Connectivity test, not an MRL change'},['test',now()]); checkpoint()
    else:
        health(ledger,'FSSAI coverage','Notification pagination not verified; compendium parser supports 213-entry layout only')
        health(ledger,'FSSAI freshness','Pinned compendium is historical reference only; latest legal limits require Gazette review')
        for name,fn,docs in [('EU',eu_source,False),('Codex',codex_source,False),('FSSAI',fssai_source,False)]+[(n,lambda n=n,u=u:document_source(n,u),True) for n,u in eu.SOURCES.items() if n.startswith('FSSAI')]:
            observe(name,fn,ledger,documents=docs); checkpoint(); print(name,'checked',flush=True)
    print(deliver(ledger,checkpoint,test_only='--test' in sys.argv))
if __name__=='__main__': main()
