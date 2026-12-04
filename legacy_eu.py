import datetime,json,re,time,requests
from decimal import Decimal,InvalidOperation
EU_API = ('https://api.datalake.sante.service.ec.europa.eu/'
          'sante/pesticides/pesticide-residues-mrls-download'
          '?language_code=EN&format=json&api-version=v3.0')

SOURCES = {
    'FSSAI notifications': 'https://fssai.gov.in/food-law/notifications',
    'FSSAI amendments': 'https://fssai.gov.in/food-law/regulations/amendments/contaminants-toxins',
    'EU legislation': 'https://food.ec.europa.eu/plants/pesticides/maximum-residue-levels/eu-legislation-mrls_en',
    'Codex': 'https://codex.fao.org/codex-texts/codex-online-databases/pesticides-residues',
    'Codex pesticide index': 'https://www.fao.org/fao-who-codexalimentarius/codex-texts/dbs/pestres/pesticides/en/'
}

def clean(value):
    return '' if value is None else ' '.join(str(value).split())

def fetch(url):
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=(20, 120), headers={'User-Agent': 'GlobalMRLWatch/1.1 regulatory monitoring', 'Accept': '*/*', 'Accept-Language': 'en-US,en;q=0.9'})
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                delay = 10 * 2 ** attempt
                retry = r.headers.get('Retry-After', '')
                if retry.isdigit():
                    delay = max(delay, int(retry))
                r.close()
                if delay > 120:
                    raise RuntimeError('Server requests extended retry delay; deferred')
                time.sleep(delay)
                continue
            r.raise_for_status()
            return r
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 3:
                raise
            time.sleep(10 * 2 ** attempt)
    raise RuntimeError('Request unsuccessful')

def extract_fssai_page(name, url):
    from playwright.sync_api import sync_playwright
    from urllib.parse import urlparse

    links = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        try:
            page = browser.new_page(
                locale="en-IN",
                accept_downloads=False
            )

            response = page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=90000
            )

            if response is None or response.status != 200:
                raise ValueError("FSSAI HTTP request failed")

            page.wait_for_function(
                """() => Array.from(
                    document.querySelectorAll('a[href]')
                ).some(a => a.href.toLowerCase().includes('.pdf'))""",
                timeout=60000
            )

            page.wait_for_timeout(5000)

            body = page.locator("body").inner_text()

            for href in page.locator("a[href]").evaluate_all(
                "(elements) => elements.map(a => a.href)"
            ):
                parsed = urlparse(href)

                if parsed.hostname not in (
                    "fssai.gov.in",
                    "www.fssai.gov.in"
                ):
                    continue

                if parsed.path.lower().endswith(".pdf"):
                    title = parsed.path.split("/")[-1]
                    links.add((title, href))

            if len(body) < 300:
                raise ValueError("Unexpected short FSSAI page")

            if not links:
                raise ValueError("No FSSAI PDF links found")

            if name == "FSSAI amendments" and len(links) < 17:
                raise ValueError(
                    "Incomplete FSSAI amendment list"
                )

        finally:
            browser.close()

    return {
        "text": "",
        "links": [list(x) for x in sorted(links)]
    }

def classify_pdf(filename, text):
    body = clean(text)
    combined = filename + ' ' + body
    relevant = bool(re.search(r'pesticid|insecticid|fungicid|herbicid|कीटनाशक', combined, re.I))
    final = bool(re.search(r'hereby\s+makes|makes\s+the\s+following\s+regulations|objections.{0,250}have\s+been\s+considered|निम्नलिखित\s+विनियम\s+बनाता', body, re.I))
    draft = bool(re.search(r'\bdraft\b|मसौदा|प्रारूप', filename + ' ' + body[:5000], re.I))
    category = ('Final regulation candidate' if final else
                'Draft candidate' if draft else 'Unclassified regulation candidate')
    if re.search(r'\bcorrigendum\b|शुद्धिपत्र', filename + ' ' + body[:800], re.I):
        category = 'Correction candidate'
    elif re.search(r'\bwithdrawal\b|\bwithdrawn\b', filename + ' ' + body[:800], re.I):
        category = 'Withdrawal candidate'
    publication = ''
    months = 'January February March April May June July August September October November December'.split()
    pattern = r'New\s+Delhi\s*,?\s*(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(' + '|'.join(months) + r')\s*,?\s*(\d{4})'
    match = re.search(pattern, body, re.I)
    if match:
        try:
            publication = datetime.date(int(match[3]), months.index(match[2].title())+1, int(match[1])).isoformat()
        except ValueError:
            pass
    effective = ''
    match = re.search(r'(?:come into force|shall apply|take effect)\s+(?:with effect from\s+|on\s+|from\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(' + '|'.join(months) + r')\s*,?\s*(\d{4})', body, re.I)
    if match:
        try:
            effective = datetime.date(int(match[3]), months.index(match[2].title())+1, int(match[1])).isoformat()
        except ValueError:
            pass
    return relevant, category, publication, effective

def decode_api_records(text):
    text = text.strip().lstrip('\ufeff')
    if not text:
        raise ValueError('Empty API response')
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for field in ('data', 'results', 'items', 'value'):
            if isinstance(data.get(field), list):
                if data.get('nextLink') or data.get('@odata.nextLink'):
                    raise ValueError('Paginated response not supported')
                return data[field]
        if 'pesticide_residue_id' in data:
            return [data]
    raise ValueError('Unknown EU API response format')

def normalize_mrl(value):
    value = clean(value)
    star = value.endswith('*')
    try:
        number = Decimal(value.rstrip('*').strip())
        if not number.is_finite() or number < 0:
            raise ValueError('Invalid MRL value')
        return format(number.normalize(), 'f') + ('*' if star else '')
    except InvalidOperation:
        return value

def group_eu(rows):
    groups = {}
    counts = {'null_mrl_rows': 0, 'applicable_rows': 0, 'historical_rows': 0, 'other_status_rows': 0, 'duplicate_rows': 0}
    for row in rows:
        required = ('pesticide_residue_id', 'product_code', 'pesticide_residue_name', 'product_name', 'mrl_value', 'applicability', 'applicability_text')
        if not isinstance(row, dict) or any(k not in row for k in required):
            raise ValueError('Missing EU schema fields')
        if not all(clean(row[k]) for k in required[:4]):
            raise ValueError('Missing EU identity fields')
        status = clean(row['applicability_text']).lower()
        code = clean(row['applicability'])
        if status == 'applicable' and code in ('1', '1.0'):
            scope = 'applicable'
        elif status == 'no longer applicable' and code in ('2', '2.0'):
            scope = 'historical'
        else:
            scope = 'other_status'
        counts[scope + '_rows'] += 1
        mrl = normalize_mrl(row['mrl_value'])
        if not mrl:
            counts['null_mrl_rows'] += 1
        key = json.dumps([scope, clean(row['pesticide_residue_id']), clean(row['product_code'])], ensure_ascii=False)
        # Keep all regulatory variants, including null values and footnotes.
        variant = {k: clean(row.get(k)) for k in ('pesticide_residue_name','product_name','application_date','regulation_number','regulation_url','included_in_annex','pesticide_residue_version_nbr','original_pesticide_residue_id','pesticide_residue_footnote','footnote_text','mrl_lod','mrl_value_only','applicability','applicability_text','voted_date')}
        variant['mrl'] = mrl
        token = json.dumps(variant, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        bucket = groups.setdefault(key, set())
        if token in bucket:
            counts['duplicate_rows'] += 1
        bucket.add(token)
    result = {}
    for key, tokens in groups.items():
        variants = [json.loads(t) for t in sorted(tokens)]
        values = sorted({v['mrl'] for v in variants if v['mrl']})
        null_present = any(not v['mrl'] for v in variants)
        def joined(field):
            return ' | '.join(sorted({v[field] for v in variants if v[field]}))
        sources = sorted({v['regulation_url'] for v in variants if v['regulation_url']})
        result[key] = dict(pesticide=joined('pesticide_residue_name'), commodity=joined('product_name'), mrl=' | '.join(values), unit='mg/kg', effective_date=joined('application_date'), reference=joined('regulation_number'), source=sources[0] if len(sources)==1 else EU_API, variants=variants, null_present=null_present, scope=json.loads(key)[0])
    counts['groups'] = len(result)
    counts['ambiguous_applicable_groups'] = sum(v['scope']=='applicable' and (len({x['mrl'] for x in v['variants']})>1) for v in result.values())
    return result, counts
