import re
from decimal import Decimal
LIMIT = r'\d+(?:\.\d+)?'

PAIR = re.compile(r'(.+?)\s*(?:-\s*|\s+)('+LIMIT+r')\s*(\*)?(?=\s*(?:,|\band\b|$))',re.I)

def extract_compendium(pdf, issues):
    import pdfplumber
    def clean(s): return ' '.join((s or '').split())
    rows=[]; serial=0; active=False; subgroup=''; start=0
    with pdfplumber.open(pdf) as doc:
        for page_no,page in enumerate(doc.pages,1):
            for table in page.extract_tables():
                for cells in table:
                    if len(cells)!=4: continue
                    a,b,c,d=map(clean,cells)
                    d=re.sub(r"(?<=\d)\.\s+(?=\d)", ".", d)
                    if 'Name of the Insecticide' in b and 'MRL' in d:
                        active=True; continue
                    if not active: continue
                    if a=='(1)': continue
                    m=re.fullmatch(r'(\d+)\.',a)
                    if m:
                        if int(m[1])!=serial+1:
                            raise ValueError(f'Unexpected serial {a} after {serial}, page {page_no}')
                        serial=int(m[1]); subgroup=''; start=len(rows)
                        pesticide,sep,definition=b.partition('(')
                        pesticide=pesticide.strip(); definition=definition.strip().rstrip(').')
                        unit='mg CS2/kg' if 'mg/CS2/kg' in definition else 'mg/kg'
                    elif a: 
                        if serial==213: active=False; break
                        issues.append(f'Page {page_no}: unexpected serial {a}'); continue
                    elif b:
                        if re.match(r'^\([a-z]\)',b,re.I): subgroup=b; substart=len(rows)
                        elif subgroup and b.lower().startswith('resulting from'):
                            subgroup+=' '+b
                            for r in rows[substart:]: r['subgroup']=subgroup
                        else:
                            issues.append(f'Page {page_no}: unexpected pesticide continuation {b}'); continue
                    if not serial: continue
                    evidence=f'PDF page {page_no}; serial {serial}; cells: '+repr(cells)
                    def emit(food,value,qualifier=''):
                        rows.append(dict(pesticide=pesticide,commodity=food,mrl='' if value=='$' else str(Decimal(value)),qualifier='$' if value=='$' else qualifier,unit=unit,line=page_no,evidence=evidence,residue_definition=definition,subgroup=subgroup))
                    v=re.fullmatch(r'(\d+(?:\.\d+)?|\$)\s*(\*?)(?:\s*(\([^)]*\)))?',d)
                    if c and v:
                        emit(c,v[1],' '.join(x for x in (v[2],v[3]) if x)); continue
                    if c and d:
                        s=re.sub(r'(?<=\d)\s*and\b',' and ',d,flags=re.I)
                        s=re.sub(r'(?<=-)\s+(?=\d)','',s)
                        parts=list(PAIR.finditer(s)); cursor=0; parsed=[]
                        for part in parts:
                            if re.sub(r'\band\b|[,\s]','',s[cursor:part.start()],flags=re.I): break
                            food=re.sub(r'^(?:and\s+|,\s*)+','',part[1].strip(),flags=re.I)
                            if not food or re.search(r'\d',food): break
                            parsed.append((food,part[2],part[3] or '')); cursor=part.end()
                        if parsed and len(parsed)==len(parts) and not s[cursor:].strip():
                            for item in parsed: emit(*item)
                            continue
                    if c or d: issues.append(f'Page {page_no}, serial {serial}: {c} | {d}')
                if serial==213: active=False; break
            if serial==213: break
    if serial!=213: raise ValueError(f'Expected 213 serials in supported edition, found {serial}')
    return rows

def comparison_key(r):
    vals=[' '.join(str(r.get(k,'')).casefold().split()) for k in ('pesticide','subgroup','residue_definition','commodity','unit')]
    vals[0]={'cyazo famid':'cyazofamid'}.get(vals[0],vals[0])
    vals[3]=re.sub(r'\bcotton\s*seed\b','cottonseed',vals[3])
    vals[3]=re.sub(r'\bground\s*nut\b','groundnut',vals[3])
    vals[3]=re.sub(r'\bsoya\s*bean\b','soyabean',vals[3])
    vals[2]=re.sub(r'\s*([(),])\s*',r'\1',vals[2]).rstrip(').')
    if vals[0] == "fenvalerate" and vals[2] == "f at soluble residue":
        vals[2] = "fat soluble residue"
    return tuple(vals)


def classify_document(title, text):
    """Conservative document triage; never certify a legal revision."""
    from legacy_eu import classify_pdf
    relevant, category, publication, effective = classify_pdf(title, text)
    combined = title + ' ' + text
    relevant = relevant or bool(re.search(r'\bMRLs?\b|maximum\s+residue\s+limits?|residue\s+limits?', combined, re.I))
    if re.search(r'\bdraft\b|मसौदा|प्रारूप', title, re.I):
        category = 'Draft candidate'
    return relevant, category, publication, effective
