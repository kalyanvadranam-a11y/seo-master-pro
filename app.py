from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request as FastAPIRequest
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
from urllib.parse import quote, urlparse, urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from html.parser import HTMLParser
import base64, json, sqlite3, re, ssl, socket, ipaddress, concurrent.futures, os, csv, io
from datetime import datetime, date, timezone
from pathlib import Path

BASE=Path(__file__).parent
DB=BASE/'seo_master.db'
app=FastAPI(title='SEO Master Pro', version='1.0.0')

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(); self.title=False; self.in_title=False; self.title_text=''; self.meta={}; self.h={1:[],2:[],3:[]}; self.current=None; self.text=[]; self.images=0; self.alt_missing=0; self.links=0; self.canonical=''; self.robots=''
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='title': self.in_title=True
        if tag in ('h1','h2','h3'): self.current=int(tag[1])
        if tag=='meta' and a.get('name','').lower() in ('description','robots'):
            self.meta[a.get('name','').lower()]=a.get('content','')
        if tag=='link' and a.get('rel','').lower()=='canonical': self.canonical=a.get('href','')
        if tag=='img': self.images+=1; self.alt_missing += not bool(a.get('alt','').strip())
        if tag=='a' and a.get('href'): self.links+=1
    def handle_endtag(self,tag):
        if tag=='title': self.in_title=False
        if tag in ('h1','h2','h3'): self.current=None
    def handle_data(self,data):
        s=data.strip()
        if not s:return
        self.text.append(s)
        if self.in_title:self.title_text+=s+' '
        if self.current:self.h[self.current].append(s)

def db():
    c=sqlite3.connect(DB)
    c.row_factory=sqlite3.Row
    c.execute('CREATE TABLE IF NOT EXISTS saved (id INTEGER PRIMARY KEY, kind TEXT, label TEXT, payload TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)')
    c.execute('''CREATE TABLE IF NOT EXISTS backlink_imports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        site_domain TEXT NOT NULL,
        source_label TEXT NOT NULL DEFAULT 'CSV import',
        file_name TEXT NOT NULL DEFAULT '',
        imported_at TEXT NOT NULL,
        total_rows INTEGER NOT NULL DEFAULT 0,
        unique_rows INTEGER NOT NULL DEFAULT 0,
        new_since_previous INTEGER NOT NULL DEFAULT 0,
        lost_since_previous INTEGER NOT NULL DEFAULT 0,
        has_first_seen INTEGER NOT NULL DEFAULT 0,
        first_seen_header TEXT NOT NULL DEFAULT '',
        last_crawled_header TEXT NOT NULL DEFAULT '',
        is_baseline INTEGER NOT NULL DEFAULT 0,
        local_date TEXT NOT NULL DEFAULT '',
        local_month TEXT NOT NULL DEFAULT '',
        details_complete INTEGER NOT NULL DEFAULT 1
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS backlink_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        import_id INTEGER NOT NULL,
        site_domain TEXT NOT NULL,
        source_url TEXT NOT NULL,
        target_url TEXT NOT NULL,
        source_domain TEXT NOT NULL,
        anchor_text TEXT NOT NULL DEFAULT '',
        first_seen_date TEXT,
        last_crawled_date TEXT,
        UNIQUE(import_id, site_domain, source_url, target_url)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS backlink_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        site_domain TEXT NOT NULL,
        source_url TEXT NOT NULL,
        target_url TEXT NOT NULL,
        source_domain TEXT NOT NULL,
        anchor_text TEXT NOT NULL DEFAULT '',
        first_seen_date TEXT,
        last_crawled_date TEXT,
        first_observed_at TEXT NOT NULL,
        last_observed_at TEXT NOT NULL,
        is_current INTEGER NOT NULL DEFAULT 1,
        UNIQUE(site_domain, source_url, target_url)
    )''')
    import_columns={row['name'] for row in c.execute('PRAGMA table_info(backlink_imports)').fetchall()}
    for name, definition in [('is_baseline', 'INTEGER NOT NULL DEFAULT 0'), ('local_date', "TEXT NOT NULL DEFAULT ''"), ('local_month', "TEXT NOT NULL DEFAULT ''"), ('details_complete', 'INTEGER NOT NULL DEFAULT 1')]:
        if name not in import_columns:
            c.execute(f'ALTER TABLE backlink_imports ADD COLUMN {name} {definition}')
    c.execute('CREATE INDEX IF NOT EXISTS idx_backlink_snapshots_import ON backlink_snapshots(import_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_backlink_records_site ON backlink_records(site_domain, is_current)')
    c.commit()
    return c

def validate_public_host(host):
    """Reject localhost, private, loopback, link-local and reserved destinations."""
    if not host:
        raise ValueError('Enter a valid public website URL.')
    host = host.rstrip('.').lower()
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost'):
        raise ValueError('Private/local addresses are not supported.')
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, None)]
        except Exception:
            raise ValueError('The website host could not be resolved.')
    if not addresses or any(not ip.is_global for ip in addresses):
        raise ValueError('Private or reserved network addresses are not supported.')

class SafeRedirectHandler(__import__('urllib.request').request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme not in ('http', 'https'):
            raise ValueError('Redirect to an unsupported URL scheme was blocked.')
        validate_public_host(parsed.hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

SAFE_OPENER = __import__('urllib.request').request.build_opener(SafeRedirectHandler)

def fetch(url):
    if not url.startswith(('http://','https://')): url='https://'+url
    p=urlparse(url)
    if p.scheme not in ('http','https') or not p.hostname: raise ValueError('Enter a valid public website URL.')
    validate_public_host(p.hostname)
    req=Request(url,headers={'User-Agent':'SEOMasterProBot/1.0 (+on-page SEO audit)','Accept':'text/html,application/xhtml+xml'})
    with SAFE_OPENER.open(req,timeout=15) as r:
        raw=r.read(2_000_000); final=r.geturl(); status=r.status; ctype=r.headers.get('Content-Type','')
    if 'html' not in ctype.lower(): raise ValueError('The URL did not return an HTML page.')
    parser=PageParser(); parser.feed(raw.decode('utf-8','replace'))
    words=re.findall(r"[\w'-]+",' '.join(parser.text))
    title=parser.title_text.strip(); desc=parser.meta.get('description','').strip(); h1=parser.h[1]
    checks=[('Page title',bool(title),'Add a descriptive title tag.'),('Meta description',bool(desc),'Write a unique meta description.'),('Exactly one H1',len(h1)==1,'Use one clear primary H1 heading.'),('HTTPS',final.startswith('https://'),'Use HTTPS for the page.'),('Images have alt text',parser.alt_missing==0,'Add descriptive alt text to images.'),('Readable content',len(words)>=300,'Consider adding useful, comprehensive page content.')]
    score=round(sum(ok for _,ok,_ in checks)/len(checks)*100)
    return {'url':final,'status':status,'title':title,'title_length':len(title),'description':desc,'description_length':len(desc),'h1':h1,'h2':parser.h[2][:30],'h3':parser.h[3][:30],'word_count':len(words),'images':parser.images,'images_missing_alt':parser.alt_missing,'links':parser.links,'canonical':parser.canonical,'score':score,'checks':[{'name':n,'passed':ok,'advice':advice} for n,ok,advice in checks]}

@app.get('/',response_class=HTMLResponse)
def home(): return (BASE/'index.html').read_text(encoding='utf-8')
@app.get('/api/health')
def health(): return {'ok':True,'product':'SEO Master Pro','version':'1.0.0'}
@app.get('/api/keywords')
def keywords(q:str, country:str='in', language:str='en', limit:int=80):
    q=q.strip()
    if len(q)<2: raise HTTPException(400,'Enter at least 2 characters.')
    limit=max(1,min(limit,150))
    country=re.sub('[^a-z]','',country.lower())[:2] or 'in'; language=re.sub('[^a-z-]','',language.lower())[:8] or 'en'
    queries=[q, *[q+' '+x for x in 'abcdefgh'], *[x+' '+q for x in ['best','how to','free']]]
    def suggest(term):
        try:
            u=f'https://suggestqueries.google.com/complete/search?client=firefox&hl={quote(language)}&gl={quote(country)}&q={quote(term)}'
            req=Request(u,headers={'User-Agent':'Mozilla/5.0','Accept':'application/json'})
            with urlopen(req,timeout=3) as r: data=json.loads(r.read().decode())
            return [x.strip() for x in data[1] if x and x.strip()]
        except Exception:
            return []
    found=set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for suggestions in pool.map(suggest,queries):
            found.update(suggestions)
    found={x for x in found if x.lower()!=q.lower()}
    rows=[]
    for k in sorted(found,key=lambda x:x.lower())[:limit]:
        low=k.lower(); words=len(k.split())
        intent='Informational' if any(t in low for t in ['how','what','why','guide','meaning','tips']) else ('Transactional' if any(t in low for t in ['buy','price','hire','service','order','near me']) else 'Commercial')
        rows.append({'keyword':k,'words':words,'intent':intent,'source':'Google autocomplete','volume':None,'difficulty':None,'cpc':None})
    return {'query':q,'country':country,'language':language,'count':len(rows),'keywords':rows,'notice':'Autocomplete ideas are suggested phrases, not monthly search-volume data. Volume, CPC and ranking difficulty require a licensed keyword-data provider.'}

@app.get('/api/audit')
def audit(url:str):
    try:return fetch(url)
    except Exception as e: raise HTTPException(400, str(e) if isinstance(e, ValueError) else 'Could not fetch this page. It may block automated requests or be temporarily unavailable.')

@app.post('/api/save')
def save(data:dict):
    kind=str(data.get('kind','keyword'))[:30]; label=str(data.get('label','Saved research'))[:200]
    c=db(); cur=c.execute('INSERT INTO saved(kind,label,payload) VALUES(?,?,?)',(kind,label,json.dumps(data,ensure_ascii=False))); c.commit(); ident=cur.lastrowid; c.close(); return {'id':ident,'saved':True}
@app.get('/api/saved')
def saved():
    c=db(); rows=c.execute('SELECT id,kind,label,created_at,payload FROM saved ORDER BY id DESC LIMIT 200').fetchall(); c.close()
    return [{'id':r[0],'kind':r[1],'label':r[2],'created_at':r[3],'payload':json.loads(r[4])} for r in rows]
@app.delete('/api/saved/{ident}')
def delete_saved(ident:int):
    c=db(); c.execute('DELETE FROM saved WHERE id=?',(ident,)); c.commit(); c.close(); return {'deleted':True}


# --- Backlink tracking -----------------------------------------------------
def normalize_site_domain(value: str) -> str:
    value=(value or '').strip()
    if not value:
        raise ValueError('Enter the website domain you want to track.')
    parsed=urlparse(value if '://' in value else 'https://'+value)
    host=(parsed.hostname or '').lower().strip('.')
    if not host or '.' not in host or any(ch.isspace() for ch in host):
        raise ValueError('Enter a valid domain, for example example.com.')
    if host.startswith('www.'):
        host=host[4:]
    return host

def clean_http_url(value: str, default: str='') -> str:
    value=(value or '').strip()
    if not value:
        value=default
    if not value:
        return ''
    if not value.startswith(('http://','https://')):
        value='https://'+value
    p=urlparse(value)
    if p.scheme not in ('http','https') or not p.hostname:
        return ''
    return value

def host_of(value: str) -> str:
    try:
        h=(urlparse(value).hostname or '').lower().strip('.')
        return h[4:] if h.startswith('www.') else h
    except Exception:
        return ''

def parse_link_date(value: str):
    value=(value or '').strip()
    if not value or value in ('-','~','N/A','n/a'):
        return None
    value=value.replace(' UTC','+00:00').replace('Z','+00:00')
    candidates=[value, value[:10]]
    formats=['%Y-%m-%d','%Y/%m/%d','%d/%m/%Y','%m/%d/%Y','%d-%b-%Y','%b %d, %Y','%d %b %Y']
    for candidate in candidates:
        try:
            return datetime.fromisoformat(candidate.replace('Z','+00:00')).date().isoformat()
        except Exception:
            pass
        for fmt in formats:
            try:
                return datetime.strptime(candidate,fmt).date().isoformat()
            except Exception:
                pass
    return None

def header_lookup(headers, aliases):
    norm={re.sub(r'[^a-z0-9]+',' ',(h or '').lower()).strip():h for h in headers}
    for alias in aliases:
        key=re.sub(r'[^a-z0-9]+',' ',alias.lower()).strip()
        if key in norm:
            return norm[key]
    return None

@app.post('/api/backlinks/import')
async def import_backlinks(site: str = Form(...), file: UploadFile = File(...), client_date: str = Form(''), client_month: str = Form('')):
    try:
        site_domain=normalize_site_domain(site)
    except ValueError as e:
        raise HTTPException(400,str(e))
    if not (file.filename or '').lower().endswith('.csv'):
        raise HTTPException(400,'Upload a CSV export (Google Search Console Latest links or another page-level backlink CSV).')
    raw=await file.read(10_000_001)
    if len(raw)>10_000_000:
        raise HTTPException(413,'CSV file is too large. Maximum size is 10 MB.')
    try:
        content=raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        try: content=raw.decode('latin-1')
        except Exception: raise HTTPException(400,'Could not read this CSV file.')
    try:
        try:
            dialect=csv.Sniffer().sniff(content[:4096],delimiters=',;\t')
        except Exception:
            dialect=csv.excel
        reader=csv.DictReader(io.StringIO(content),dialect=dialect)
        headers=reader.fieldnames or []
        source_col=header_lookup(headers,['Linking page','Source URL','Referring page URL','Referring page','Referring URL','From URL','Source page','Backlink URL'])
        target_col=header_lookup(headers,['Target URL','Target URL if different','Destination URL','Target page','Linked page','To URL'])
        anchor_col=header_lookup(headers,['Linking text','Anchor text','Anchor','Link text'])
        first_seen_col=header_lookup(headers,['First seen','First seen date','Discovery date','Discovered date','Date discovered','First discovered','Date found'])
        crawl_col=header_lookup(headers,['Last crawled','Last crawled date','Last crawl','Last checked','Crawled date'])
        if not source_col:
            raise HTTPException(400,'CSV needs a page-level source column such as “Linking page” (Search Console Latest links export).')
        if not first_seen_col and not crawl_col:
            generic_date=header_lookup(headers,['Date'])
            if generic_date:
                crawl_col=generic_date
        default_target='https://'+site_domain
        parsed=[]; raw_count=0
        for row in reader:
            raw_count+=1
            if raw_count>100_000:
                raise HTTPException(413,'CSV contains more than 100,000 rows. Export a smaller file.')
            source_url=clean_http_url(row.get(source_col,''))
            target_url=clean_http_url(row.get(target_col,'') if target_col else '',default_target)
            if not source_url or not target_url:
                continue
            source_host=host_of(source_url); target_host=host_of(target_url)
            if not source_host or source_host==site_domain or source_host.endswith('.'+site_domain):
                continue
            if target_host!=site_domain and not target_host.endswith('.'+site_domain):
                # A blank Target URL in GSC is interpreted as the selected site root above.
                continue
            anchor=(row.get(anchor_col,'').strip() if anchor_col else '')[:1000]
            first_seen=parse_link_date(row.get(first_seen_col,'')) if first_seen_col else None
            last_crawled=parse_link_date(row.get(crawl_col,'')) if crawl_col else None
            parsed.append((site_domain,source_url,target_url,source_host,anchor,first_seen,last_crawled))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400,'Could not parse this CSV. Please upload the page-level Latest links export.')
    if not parsed:
        raise HTTPException(400,'No external backlinks were found. Check that the CSV is a page-level “Latest links” export and that the website domain is correct.')
    # Deduplicate within this upload by source page + destination page.
    dedup={ (x[1],x[2]):x for x in parsed }
    rows=list(dedup.values())
    c=db()
    previous=c.execute('SELECT id FROM backlink_imports WHERE site_domain=? ORDER BY id DESC LIMIT 1',(site_domain,)).fetchone()
    previous_set=set()
    if previous:
        previous_set={(r['source_url'],r['target_url']) for r in c.execute('SELECT source_url,target_url FROM backlink_snapshots WHERE import_id=?',(previous['id'],)).fetchall()}
    current_set={(r[1],r[2]) for r in rows}
    is_baseline=not bool(previous)
    new_count=len(current_set-previous_set) if previous else 0
    lost_count=len(previous_set-current_set) if previous else 0
    today_local=date.today().isoformat()
    local_date=client_date if re.fullmatch(r'\d{4}-\d{2}-\d{2}',client_date or '') else today_local
    local_month=client_month if re.fullmatch(r'\d{4}-\d{2}',client_month or '') else local_date[:7]
    now=datetime.now(timezone.utc).isoformat(timespec='seconds')
    cur=c.execute('''INSERT INTO backlink_imports(site_domain,source_label,file_name,imported_at,total_rows,unique_rows,new_since_previous,lost_since_previous,has_first_seen,first_seen_header,last_crawled_header,is_baseline,local_date,local_month)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(
        site_domain,'CSV import',(file.filename or 'backlinks.csv')[:255],now,raw_count,len(rows),new_count,lost_count,
        1 if first_seen_col else 0,first_seen_col or '',crawl_col or '',1 if is_baseline else 0,local_date,local_month
    ))
    import_id=cur.lastrowid
    c.execute('UPDATE backlink_records SET is_current=0 WHERE site_domain=?',(site_domain,))
    for item in rows:
        _,source_url,target_url,source_host,anchor,first_seen,last_crawled=item
        c.execute('''INSERT INTO backlink_snapshots(import_id,site_domain,source_url,target_url,source_domain,anchor_text,first_seen_date,last_crawled_date)
            VALUES(?,?,?,?,?,?,?,?)''',(import_id,site_domain,source_url,target_url,source_host,anchor,first_seen,last_crawled))
        existing=c.execute('SELECT first_seen_date,last_crawled_date,first_observed_at FROM backlink_records WHERE site_domain=? AND source_url=? AND target_url=?',(site_domain,source_url,target_url)).fetchone()
        if existing:
            merged_first=existing['first_seen_date'] or first_seen
            if existing['first_seen_date'] and first_seen:
                merged_first=min(existing['first_seen_date'],first_seen)
            merged_crawl=max(x for x in [existing['last_crawled_date'],last_crawled] if x) if (existing['last_crawled_date'] or last_crawled) else None
            c.execute('''UPDATE backlink_records SET source_domain=?,anchor_text=?,first_seen_date=?,last_crawled_date=?,last_observed_at=?,is_current=1 WHERE site_domain=? AND source_url=? AND target_url=?''',
                (source_host,anchor or '',merged_first,merged_crawl,now,site_domain,source_url,target_url))
        else:
            c.execute('''INSERT INTO backlink_records(site_domain,source_url,target_url,source_domain,anchor_text,first_seen_date,last_crawled_date,first_observed_at,last_observed_at,is_current)
                VALUES(?,?,?,?,?,?,?,?,?,1)''',(site_domain,source_url,target_url,source_host,anchor,first_seen,last_crawled,now,now))
    c.commit()
    c.close()
    return {'ok':True,'site':site_domain,'import_id':import_id,'rows_read':raw_count,'backlinks_in_snapshot':len(rows),
            'is_baseline':is_baseline,'new_since_previous':new_count,'lost_since_previous':lost_count,'has_first_seen_dates':bool(first_seen_col),
            'first_seen_column':first_seen_col,'last_crawled_column':crawl_col,'message':'Import complete. New/lost counts compare this upload with the previous upload for this domain.'}

@app.get('/api/backlinks/summary')
def backlinks_summary(site: str, client_date: str = '', client_month: str = ''):
    try: site_domain=normalize_site_domain(site)
    except ValueError as e: raise HTTPException(400,str(e))
    c=db()
    latest=c.execute('SELECT * FROM backlink_imports WHERE site_domain=? ORDER BY id DESC LIMIT 1',(site_domain,)).fetchone()
    if not latest:
        c.close(); return {'site':site_domain,'has_data':False,'message':'Paste a website URL and run a Bing Webmaster scan, or import a backlink CSV to begin tracking.'}
    rows=c.execute('SELECT * FROM backlink_snapshots WHERE import_id=?',(latest['id'],)).fetchall()
    # Use the browser's local date (Asia/Kolkata for this user) so day/month
    # buckets do not shift at UTC midnight on the Render host.
    today=client_date if re.fullmatch(r'\d{4}-\d{2}-\d{2}', client_date or '') else date.today().isoformat()
    month=client_month if re.fullmatch(r'\d{4}-\d{2}', client_month or '') else today[:7]
    first_seen_dates=[r['first_seen_date'] for r in rows if r['first_seen_date']]
    crawl_dates=[r['last_crawled_date'] for r in rows if r['last_crawled_date']]
    domains=len({r['source_domain'] for r in rows})
    history=c.execute('SELECT id,imported_at,unique_rows,new_since_previous,lost_since_previous,file_name,is_baseline,details_complete FROM backlink_imports WHERE site_domain=? ORDER BY id DESC LIMIT 12',(site_domain,)).fetchall()
    comparison_count=c.execute('SELECT COUNT(*) FROM backlink_imports WHERE site_domain=? AND is_baseline=0',(site_domain,)).fetchone()[0]
    detected_today=c.execute('SELECT COALESCE(SUM(new_since_previous),0) FROM backlink_imports WHERE site_domain=? AND local_date=? AND is_baseline=0',(site_domain,today)).fetchone()[0]
    detected_month=c.execute('SELECT COALESCE(SUM(new_since_previous),0) FROM backlink_imports WHERE site_domain=? AND local_month=? AND is_baseline=0',(site_domain,month)).fetchone()[0]
    c.close()
    return {'site':site_domain,'has_data':True,
        'total_backlinks':(latest['total_rows'] if latest['source_label']=='Bing Webmaster API' else len(rows)),
        'detail_rows':len(rows),'referring_domains':domains,'source_label':latest['source_label'],
        'details_complete':bool(latest['details_complete']),
        'has_comparison':comparison_count>0,'newly_detected_today':detected_today if comparison_count else None,
        'newly_detected_this_month':detected_month if comparison_count else None,
        'new_since_previous':latest['new_since_previous'] if not latest['is_baseline'] else None,
        'lost_since_previous':(latest['lost_since_previous'] if not latest['is_baseline'] and latest['details_complete'] else None),
        'first_seen_today':sum(1 for d in first_seen_dates if d==today) if latest['has_first_seen'] else None,
        'first_seen_this_month':sum(1 for d in first_seen_dates if d and d.startswith(month)) if latest['has_first_seen'] else None,
        'last_crawled_today':sum(1 for d in crawl_dates if d==today),
        'last_crawled_this_month':sum(1 for d in crawl_dates if d and d.startswith(month)),
        'first_seen_coverage':len(first_seen_dates),'last_crawled_coverage':len(crawl_dates),
        'has_first_seen_dates':bool(latest['has_first_seen']),'first_seen_header':latest['first_seen_header'],
        'last_crawled_header':latest['last_crawled_header'],'latest_import_at':latest['imported_at'],
        'latest_file':latest['file_name'],'latest_import_id':latest['id'],
        'history':[dict(x) for x in history]}

@app.get('/api/backlinks/links')
def backlinks_links(site: str, limit: int=100):
    try: site_domain=normalize_site_domain(site)
    except ValueError as e: raise HTTPException(400,str(e))
    limit=max(1,min(limit,500)); c=db()
    latest=c.execute('SELECT id FROM backlink_imports WHERE site_domain=? ORDER BY id DESC LIMIT 1',(site_domain,)).fetchone()
    if not latest: c.close(); return []
    rows=c.execute('''SELECT source_url,target_url,source_domain,anchor_text,first_seen_date,last_crawled_date
        FROM backlink_snapshots WHERE import_id=? ORDER BY COALESCE(last_crawled_date,first_seen_date) DESC,source_domain LIMIT ?''',(latest['id'],limit)).fetchall()
    c.close(); return [dict(x) for x in rows]


# --- Direct backlink lookup through Bing Webmaster Tools ------------------
# Bing provides a free backlink API for sites registered/verified in a user's
# Bing Webmaster account. The API key is supplied per request and is never
# written to this application's database.
class BingBacklinkScanRequest(BaseModel):
    site_url: str
    api_key: str
    client_date: str = ''
    client_month: str = ''


def bing_api_get(method: str, params: dict, api_key: str):
    if not api_key or len(api_key) > 256:
        raise ValueError('Enter a valid Bing Webmaster API key.')
    query = dict(params or {})
    query['apikey'] = api_key
    endpoint = 'https://ssl.bing.com/webmaster/api.svc/json/' + method
    req = Request(endpoint + '?' + urlencode(query), headers={
        'User-Agent': 'SEO-Master-Pro/1.1',
        'Accept': 'application/json'
    })
    try:
        with urlopen(req, timeout=15) as response:
            payload = json.loads(response.read(5_000_000).decode('utf-8', 'replace'))
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError('Bing rejected this API key. Check the key in Bing Webmaster Tools.')
        if exc.code == 404:
            raise ValueError('Bing Webmaster API endpoint was not found. Check the API access and try again.')
        if exc.code == 429:
            raise ValueError('Bing API rate limit reached. Wait a little and scan again.')
        raise ValueError(f'Bing Webmaster API returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise ValueError('Could not reach Bing Webmaster Tools. Try again shortly.')
    except json.JSONDecodeError:
        raise ValueError('Bing returned an unreadable response. Check your API key and site access.')
    data = payload.get('d', payload) if isinstance(payload, dict) else payload
    if isinstance(data, dict) and (data.get('ErrorCode') or data.get('Message') and data.get('IsError')):
        raise ValueError('Bing could not complete this request. Confirm the site is verified and the API key is active.')
    return data


def _bing_get_field(obj, *names, default=None):
    if not isinstance(obj, dict):
        return default
    for name in names:
        if name in obj:
            return obj[name]
    return default


def _bing_total_pages(data):
    try:
        return max(0, int(_bing_get_field(data, 'TotalPages', 'totalPages', default=0) or 0))
    except (TypeError, ValueError):
        return 0


@app.post('/api/backlinks/bing/scan')
def scan_backlinks_with_bing(request: BingBacklinkScanRequest):
    try:
        site_domain = normalize_site_domain(request.site_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    api_key = (request.api_key or '').strip()
    if not api_key:
        raise HTTPException(400, 'Enter your Bing Webmaster API key. Save it in this browser once, then paste a website URL to scan.')

    try:
        # Confirm account access and require an exact verified Bing property.
        sites_data = bing_api_get('GetUserSites', {}, api_key)
        sites = sites_data if isinstance(sites_data, list) else []
        matching_sites = []
        for item in sites:
            if not isinstance(item, dict):
                continue
            site_url = str(_bing_get_field(item, 'Url', 'url', default='') or '').strip()
            verified = bool(_bing_get_field(item, 'IsVerified', 'isVerified', default=False))
            if site_url and verified and host_of(site_url) == site_domain:
                matching_sites.append(site_url)
        if not matching_sites:
            raise ValueError('This domain is not verified in the Bing Webmaster account for this API key. Add and verify it in Bing Webmaster Tools, then scan again. This direct lookup cannot retrieve private competitor data.')

        # Preserve the actual verified property URL returned by Bing.
        bing_site_url = matching_sites[0]
        first = bing_api_get('GetLinkCounts', {'siteUrl': bing_site_url, 'page': 0}, api_key)
        if not isinstance(first, dict):
            first = {}
        count_links = list(_bing_get_field(first, 'Links', 'links', default=[]) or [])
        total_count_pages = max(1, _bing_total_pages(first)) if count_links else 0
        # Bound API usage while covering normal small and medium sites.
        max_count_pages = 100
        scanned_count_pages = min(total_count_pages, max_count_pages)
        for page_no in range(1, scanned_count_pages):
            page_data = bing_api_get('GetLinkCounts', {'siteUrl': bing_site_url, 'page': page_no}, api_key)
            if isinstance(page_data, dict):
                count_links.extend(_bing_get_field(page_data, 'Links', 'links', default=[]) or [])

        # Bing's LinkCounts data gives the site pages and inbound-link count.
        # Fetch a bounded set of page-level link details for source URLs/anchors.
        target_counts = []
        for item in count_links:
            if not isinstance(item, dict):
                continue
            target_url = clean_http_url(str(_bing_get_field(item, 'Url', 'url', default='') or ''))
            try:
                count = max(0, int(_bing_get_field(item, 'Count', 'count', default=0) or 0))
            except (TypeError, ValueError):
                count = 0
            if target_url and host_of(target_url) == site_domain:
                target_counts.append((target_url, count))
        # Sum Bing's counts across target pages for the headline total.
        total_backlinks = sum(count for _, count in target_counts)
        target_counts.sort(key=lambda item: item[1], reverse=True)
        max_target_urls = 60
        max_detail_pages_per_target = 3
        selected_targets = target_counts[:max_target_urls]

        def fetch_target_details(target):
            target_url, _count = target
            out = []
            first_page = bing_api_get('GetUrlLinks', {
                'siteUrl': bing_site_url, 'link': target_url, 'page': 0
            }, api_key)
            if not isinstance(first_page, dict):
                return out, 0, True
            details = list(_bing_get_field(first_page, 'Details', 'details', default=[]) or [])
            detail_total_pages = max(1, _bing_total_pages(first_page)) if details else 0
            page_limit = min(detail_total_pages, max_detail_pages_per_target)
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                source_url = clean_http_url(str(_bing_get_field(detail, 'Url', 'url', default='') or ''))
                if not source_url or host_of(source_url) == site_domain:
                    continue
                anchor = str(_bing_get_field(detail, 'AnchorText', 'anchorText', default='') or '')[:1000]
                out.append((source_url, target_url, host_of(source_url), anchor))
            for page_no in range(1, page_limit):
                page_data = bing_api_get('GetUrlLinks', {
                    'siteUrl': bing_site_url, 'link': target_url, 'page': page_no
                }, api_key)
                if isinstance(page_data, dict):
                    page_details = _bing_get_field(page_data, 'Details', 'details', default=[]) or []
                    for detail in page_details:
                        if not isinstance(detail, dict):
                            continue
                        source_url = clean_http_url(str(_bing_get_field(detail, 'Url', 'url', default='') or ''))
                        if not source_url or host_of(source_url) == site_domain:
                            continue
                        anchor = str(_bing_get_field(detail, 'AnchorText', 'anchorText', default='') or '')[:1000]
                        out.append((source_url, target_url, host_of(source_url), anchor))
            complete = detail_total_pages <= max_detail_pages_per_target
            return out, detail_total_pages, complete

        detail_results = []
        detail_page_count = 0
        details_complete = (total_count_pages <= max_count_pages and len(target_counts) <= max_target_urls)
        # A small pool avoids a long serial wait without hammering Bing.
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(fetch_target_details, target) for target in selected_targets]
            for future in concurrent.futures.as_completed(futures):
                try:
                    detail_rows, pages_used, complete = future.result()
                    detail_results.extend(detail_rows)
                    detail_page_count += pages_used
                    details_complete = details_complete and complete
                except Exception:
                    details_complete = False
        dedup = {}
        for source_url, target_url, source_domain, anchor in detail_results:
            if source_domain and source_domain != site_domain:
                dedup[(source_url, target_url)] = (site_domain, source_url, target_url, source_domain, anchor, None, None)
        rows = list(dedup.values())

        c = db()
        previous = c.execute('SELECT id FROM backlink_imports WHERE site_domain=? AND details_complete=1 ORDER BY id DESC LIMIT 1', (site_domain,)).fetchone()
        previous_set = set()
        if previous:
            previous_set = {(r['source_url'], r['target_url']) for r in c.execute(
                'SELECT source_url,target_url FROM backlink_snapshots WHERE import_id=?', (previous['id'],)).fetchall()}
        current_set = {(r[1], r[2]) for r in rows}
        is_baseline = not bool(previous)
        new_count = len(current_set - previous_set) if previous else 0
        lost_count = (len(previous_set - current_set) if previous and details_complete else 0)
        today_local = date.today().isoformat()
        local_date = request.client_date if re.fullmatch(r'\d{4}-\d{2}-\d{2}', request.client_date or '') else today_local
        local_month = request.client_month if re.fullmatch(r'\d{4}-\d{2}', request.client_month or '') else local_date[:7]
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        note = 'Bing Webmaster API scan'
        if not details_complete:
            note += ' (detail list partial; see scan coverage)'
        cur = c.execute('''INSERT INTO backlink_imports(site_domain,source_label,file_name,imported_at,total_rows,unique_rows,new_since_previous,lost_since_previous,has_first_seen,first_seen_header,last_crawled_header,is_baseline,local_date,local_month,details_complete)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
            site_domain, 'Bing Webmaster API', note, now, total_backlinks, len(rows), new_count, lost_count,
            0, '', '', 1 if is_baseline else 0, local_date, local_month, 1 if details_complete else 0
        ))
        import_id = cur.lastrowid
        if details_complete:
            c.execute('UPDATE backlink_records SET is_current=0 WHERE site_domain=?', (site_domain,))
        for item in rows:
            _, source_url, target_url, source_domain, anchor, first_seen, last_crawled = item
            c.execute('''INSERT INTO backlink_snapshots(import_id,site_domain,source_url,target_url,source_domain,anchor_text,first_seen_date,last_crawled_date)
                VALUES(?,?,?,?,?,?,?,?)''', (import_id, site_domain, source_url, target_url, source_domain, anchor, None, None))
            existing = c.execute('SELECT first_seen_date,last_crawled_date FROM backlink_records WHERE site_domain=? AND source_url=? AND target_url=?', (site_domain, source_url, target_url)).fetchone()
            if existing:
                c.execute('''UPDATE backlink_records SET source_domain=?,anchor_text=?,last_observed_at=?,is_current=1
                    WHERE site_domain=? AND source_url=? AND target_url=?''',
                    (source_domain, anchor, now, site_domain, source_url, target_url))
            else:
                c.execute('''INSERT INTO backlink_records(site_domain,source_url,target_url,source_domain,anchor_text,first_seen_date,last_crawled_date,first_observed_at,last_observed_at,is_current)
                    VALUES(?,?,?,?,?,?,?,?,?,1)''', (site_domain, source_url, target_url, source_domain, anchor, None, None, now, now))
        c.commit()
        c.close()
        return {
            'ok': True, 'site': site_domain, 'verified_site': bing_site_url,
            'source': 'Bing Webmaster Tools API', 'import_id': import_id,
            'is_baseline': is_baseline, 'total_backlinks': total_backlinks,
            'referring_pages_returned': len(rows),
            'referring_domains_returned': len({row[3] for row in rows}),
            'new_since_previous': new_count if not is_baseline else None,
            'lost_since_previous': (lost_count if not is_baseline and details_complete else None),
            'target_pages_with_inbound_links': len(target_counts),
            'count_pages_total': total_count_pages, 'count_pages_scanned': scanned_count_pages,
            'target_pages_scanned_for_details': len(selected_targets),
            'detail_pages_read': detail_page_count,
            'details_complete': details_complete,
            'message': ('Baseline saved from Bing Webmaster Tools. Run another scan later to compare changes.' if is_baseline else (f'Scan complete: Bing reports {total_backlinks:,} inbound links; {new_count:,} newly observed and {lost_count:,} no longer listed since the previous complete scan.' if details_complete else f'Partial scan: Bing reported {total_backlinks:,} inbound links; {new_count:,} newly observed. Missing-link totals are withheld because the full detail list was not retrieved.'))
        }
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, 'Bing backlink scan could not be completed. Confirm the API key, site verification, and Bing API availability, then try again.')

# --- Public URL-only backlink lookup via OpenPageScore ---------------------
# Uses the free Common Crawl domain graph. No API key or site ownership check
# is required. This graph is domain-level and is not a complete commercial
# backlink index; results describe referring domains, not source-page URLs.
_OPENSCORE_CACHE = {}
_OPENSCORE_CACHE_TTL = 21600  # 6 hours


def _openpagescore_get(endpoint: str, params: dict):
    url = 'https://openpagescore.com/api/v1/' + endpoint + '?' + urlencode(params)
    req = Request(url, headers={
        'User-Agent': 'SEO-Master-Pro/1.2 (backlink lookup; source attribution: OpenPageScore)',
        'Accept': 'application/json'
    })
    try:
        with urlopen(req, timeout=15) as response:
            payload = json.loads(response.read(2_000_000).decode('utf-8'))
    except HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(404, 'This domain was not found in the latest OpenPageScore/Common Crawl link releases.')
        if exc.code == 429:
            raise HTTPException(429, 'The free backlink data source is rate-limited. Please wait and try again.')
        raise HTTPException(502, f'OpenPageScore returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach the free backlink data source. Please try again.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'The backlink data source returned an unreadable response.')
    if not isinstance(payload, dict):
        raise HTTPException(502, 'The backlink data source returned an unexpected response.')
    if payload.get('error') == 'not_found':
        raise HTTPException(404, 'This domain was not found in the latest OpenPageScore/Common Crawl link releases.')
    return payload


@app.get('/api/backlinks/opensource')
def public_backlink_lookup(url: str, limit: int = 100):
    try:
        domain = normalize_site_domain(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not re.fullmatch(r'(?=.{3,253}$)[a-z0-9.-]+', domain):
        raise HTTPException(400, 'Enter a valid public domain or website URL.')
    limit = max(1, min(int(limit), 1000))
    now = datetime.now(timezone.utc).timestamp()
    cached = _OPENSCORE_CACHE.get(domain)
    if cached and now - cached['cached_at'] < _OPENSCORE_CACHE_TTL:
        data = dict(cached['data'])
        data['cached'] = True
        data['referring_domains'] = data['referring_domains'][:limit]
        return data

    rank = _openpagescore_get('rank', {'domain': domain})
    # OpenPageScore link lists cover the most recent four releases (~12 months).
    links_data = _openpagescore_get('links', {
        'domain': domain, 'direction': 'in', 'limit': 1000
    })
    # The public API response is a list with a total count. Accept the
    # documented items field as well as older/alternate wrapper names.
    rows = None
    for key in ('items', 'results', 'links', 'domains', 'data'):
        candidate = links_data.get(key)
        if isinstance(candidate, list):
            rows = candidate
            break
        if isinstance(candidate, dict):
            for nested_key in ('items', 'results', 'links', 'domains'):
                nested = candidate.get(nested_key)
                if isinstance(nested, list):
                    rows = nested
                    break
            if rows is not None:
                break
    if rows is None:
        rows = []

    referring_domains = []
    for row in rows:
        if isinstance(row, str):
            referring_domain = row.strip().lower()
            row = {}
        elif isinstance(row, dict):
            referring_domain = str(
                row.get('domain') or row.get('linking_domain') or
                row.get('referring_domain') or row.get('source_domain') or
                row.get('host') or ''
            ).strip().lower()
        else:
            continue
        if not referring_domain:
            continue
        referring_domains.append({
            'domain': referring_domain,
            'openpage_score': row.get('openpage_score') or row.get('openpagescore'),
            'pagerank_score': row.get('pagerank_score'),
            'crawl_priority': row.get('crawl_priority'),
            'last_seen': row.get('last_seen') or row.get('release')
        })

    latest = rank.get('latest') if isinstance(rank.get('latest'), dict) else {}
    average = rank.get('average') if isinstance(rank.get('average'), dict) else {}
    common_crawl = rank.get('common_crawl') if isinstance(rank.get('common_crawl'), dict) else {}
    latest_release_domains = rank.get('domains_in')
    total_referring_domains = links_data.get('total')
    if total_referring_domains is None:
        total_referring_domains = len(referring_domains)
    result = {
        'ok': True,
        'query': url,
        'domain': rank.get('domain') or domain,
        'match': rank.get('match') or 'exact',
        'source': 'OpenPageScore / Common Crawl',
        'source_url': 'https://openpagescore.com/',
        'data_release': rank.get('release') or latest.get('release') or links_data.get('release'),
        'periods': average.get('periods') or [],
        'releases_present': average.get('releases'),
        'releases_averaged': average.get('of'),
        # Scores are secondary indicators. Counts are the primary backlink metrics.
        'openpage_score': rank.get('openpagescore') if rank.get('openpagescore') is not None else rank.get('openpage_score'),
        'pagerank_score': rank.get('pagerank_score'),
        'crawl_priority': rank.get('crawl_priority'),
        'latest_openpage_score': latest.get('openpagescore') if latest.get('openpagescore') is not None else latest.get('openpage_score'),
        # A domain-level edge represents a referring domain, not every individual hyperlink.
        'referring_domains_total': total_referring_domains,
        'referring_domains_12_months': total_referring_domains,
        'referring_domains_latest_release': latest_release_domains,
        'referring_domains_returned': len(referring_domains),
        'individual_backlinks_total': None,
        'new_backlinks_today': None,
        'daily_counts_available': False,
        'daily_count_note': 'Daily backlink changes are not available from this source. OpenPageScore imports a new Common Crawl link graph quarterly, and its graph counts domain-to-domain connections rather than individual page links.',
        'count_definition': 'Distinct referring domains with at least one domain-level link to the target, across the last four releases (about 12 months). This is not a count of individual hyperlinks.',
        'latest_release_definition': 'Distinct referring domains in the newest quarterly release only.',
        'linked_domains_latest_release': rank.get('domains_out'),
        'in_latest_release': rank.get('in_latest'),
        'common_crawl_crawled': common_crawl.get('crawled'),
        'referring_domains': referring_domains[:limit],
        'cached': False,
        'note': 'Common Crawl domain-level link graph. It does not provide individual referring-page URLs, anchor text, individual backlink totals or daily link-created dates. Counts are a sample of the web, not a complete commercial backlink index.'
    }
    _OPENSCORE_CACHE[domain] = {'cached_at': now, 'data': result}
    return result
def _dataforseo_target(value: str) -> str:
    raw = (value or '').strip()
    if not raw:
        raise ValueError('Enter a website domain or URL.')
    candidate = raw if '://' in raw else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL.')
    host = parsed.hostname.lower().rstrip('.')
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost'):
        raise ValueError('Local addresses are not supported.')
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise ValueError('Private or reserved addresses are not supported.')
    except ValueError as exc:
        if 'Private or reserved' in str(exc):
            raise
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9.-]+', host) or '.' not in host:
            raise ValueError('Enter a valid domain, for example example.com.')
    if parsed.port and parsed.port not in (80, 443):
        raise ValueError('Only standard HTTP/HTTPS website URLs are supported.')
    if parsed.path not in ('', '/') or parsed.query:
        path = parsed.path or '/'
        return f'{parsed.scheme}://{host}{path}' + (f'?{parsed.query}' if parsed.query else '')
    return host[4:] if host.startswith('www.') else host


def _dataforseo_request(endpoint: str, payload):
    login = (os.environ.get('DATAFORSEO_LOGIN') or '').strip()
    password = (os.environ.get('DATAFORSEO_PASSWORD') or '').strip()
    if not login or not password:
        raise HTTPException(
            503,
            'Live backlink counts are not connected yet. Add DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD in Render → seo-master-pro → Environment, then redeploy.'
        )
    token = base64.b64encode(f'{login}:{password}'.encode('utf-8')).decode('ascii')
    req = Request(
        'https://api.dataforseo.com' + endpoint,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': 'Basic ' + token,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'SEO-Master-Pro/1.3'
        },
        method='POST'
    )
    try:
        with urlopen(req, timeout=30) as response:
            response_data = json.loads(response.read(4_000_000).decode('utf-8'))
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(502, 'DataForSEO rejected the API credentials. Check DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD in Render Environment.')
        if exc.code == 402:
            raise HTTPException(402, 'The DataForSEO account has insufficient balance or is not enabled for this API.')
        if exc.code == 429:
            raise HTTPException(429, 'The DataForSEO API rate limit was reached. Try again shortly.')
        raise HTTPException(502, f'DataForSEO returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach DataForSEO. Try again shortly.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'DataForSEO returned an unreadable response.')
    if not isinstance(response_data, dict):
        raise HTTPException(502, 'DataForSEO returned an unexpected response.')
    if response_data.get('status_code') != 20000:
        raise HTTPException(502, str(response_data.get('status_message') or 'DataForSEO request failed.')[:500])
    tasks = response_data.get('tasks') or []
    if not tasks:
        raise HTTPException(502, 'DataForSEO returned no task result.')
    task = tasks[0]
    if task.get('status_code') != 20000:
        raise HTTPException(502, str(task.get('status_message') or 'DataForSEO task failed.')[:500])
    results = task.get('result') or []
    result = results[0] if results and isinstance(results[0], dict) else {}
    try:
        cost = float(task.get('cost') or 0)
    except (TypeError, ValueError):
        cost = 0.0
    return result, cost


# Lightweight in-memory guardrails for the public paid endpoint.
_BACKLINK_REQUESTS_BY_IP = {}
_BACKLINK_REQUESTS_BY_DAY = {}
_BACKLINK_PER_IP_PER_HOUR = 5
_BACKLINK_GLOBAL_PER_DAY = 50

def _check_public_backlink_rate_limit(request):
    now = datetime.now(timezone.utc)
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    cutoff = now.timestamp() - 3600
    recent = [stamp for stamp in _BACKLINK_REQUESTS_BY_IP.get(ip, []) if stamp > cutoff]
    per_ip_limit = int(os.environ.get('BACKLINK_PER_IP_PER_HOUR', _BACKLINK_PER_IP_PER_HOUR))
    if len(recent) >= per_ip_limit:
        raise HTTPException(429, 'Too many backlink checks from this connection. Please try again in an hour.')
    day = now.date().isoformat()
    count = _BACKLINK_REQUESTS_BY_DAY.get(day, 0)
    daily_limit = int(os.environ.get('BACKLINK_GLOBAL_PER_DAY', _BACKLINK_GLOBAL_PER_DAY))
    if count >= daily_limit:
        raise HTTPException(429, 'The public backlink-check quota for today has been reached. Please try again tomorrow.')
    recent.append(now.timestamp())
    _BACKLINK_REQUESTS_BY_IP[ip] = recent
    _BACKLINK_REQUESTS_BY_DAY[day] = count + 1

@app.get('/api/backlinks/lookup')
def paid_backlink_lookup(url: str, request: FastAPIRequest):
    _check_public_backlink_rate_limit(request)
    try:
        target = _dataforseo_target(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    # Free-first fallback: OpenPageScore/Common Crawl supplies referring-domain
    # graph counts, not individual hyperlinks or daily change events.
    dfs_login = (os.environ.get('DATAFORSEO_LOGIN') or '').strip()
    dfs_password = (os.environ.get('DATAFORSEO_PASSWORD') or '').strip()
    if not dfs_login or not dfs_password:
        free = public_backlink_lookup(url=target, limit=1000)
        latest_domains = free.get('referring_domains_latest_release')
        twelve_month_domains = free.get('referring_domains_12_months')
        if latest_domains is None:
            latest_domains = free.get('referring_domains_total')
        return {
            'ok': True,
            'provider': 'OpenPageScore / Common Crawl (free)',
            'is_free_fallback': True,
            'target': free.get('domain') or target,
            'scope': 'domain_level_graph',
            'total_live_backlinks': None,
            'referring_domains': latest_domains,
            'referring_domains_12_months': twelve_month_domains,
            # Show the actual domain sample returned by the free quarterly graph.
            # These are referring domains, not individual backlink URLs.
            'referring_domain_samples': free.get('referring_domains', [])[:100],
            'openpage_score': free.get('openpage_score'),
            'pagerank_score': free.get('pagerank_score'),
            'crawl_priority': free.get('crawl_priority'),
            'common_crawl_crawled': free.get('common_crawl_crawled'),
            'referring_pages': None,
            'new_backlinks_today': None,
            'lost_backlinks_today': None,
            'new_referring_domains_today': None,
            'lost_referring_domains_today': None,
            'daily_date_utc': None,
            'daily_data_available_today': False,
            'latest_reported_date_utc': None,
            'latest_reported_new_backlinks': None,
            'latest_reported_lost_backlinks': None,
            'data_release': free.get('data_release'),
            'daily_note': free.get('daily_count_note'),
            'daily_unavailable_note': free.get('daily_count_note'),
            'data_fetched_at_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'request_cost_usd': 0.0,
            'request_cost_summary_usd': 0.0,
            'request_cost_daily_usd': 0.0,
            'source_note': (
                'Free OpenPageScore/Common Crawl data. The displayed referring-domain count '
                'is a domain-level graph count from a quarterly crawl release; it is not the '
                'number of individual backlinks. This source does not report daily new/lost backlinks.'
            ),
            'count_definition': free.get('count_definition'),
            'note': free.get('note')
        }

    summary, summary_cost = _dataforseo_request(
        '/v3/backlinks/summary/live',
        [{
            'target': target,
            'include_subdomains': True,
            'backlinks_status_type': 'live',
            'internal_list_limit': 10
        }]
    )
    today_utc = datetime.now(timezone.utc).date()
    date_to = today_utc.isoformat()
    date_from = (today_utc - __import__('datetime').timedelta(days=2)).isoformat()
    daily, daily_cost = _dataforseo_request(
        '/v3/backlinks/timeseries_new_lost_summary/live',
        [{
            'target': target,
            'date_from': date_from,
            'date_to': date_to,
            'group_range': 'day'
        }]
    )
    items = daily.get('items') or []
    if not isinstance(items, list):
        items = []
    daily_by_date = {}
    for item in items:
        if isinstance(item, dict):
            day = str(item.get('date') or '')[:10]
            if day:
                daily_by_date[day] = item
    today_item = daily_by_date.get(date_to)
    latest_reported_date = max(daily_by_date.keys()) if daily_by_date else None
    latest_item = daily_by_date.get(latest_reported_date) if latest_reported_date else None

    def metric_int(obj, key):
        value = obj.get(key) if isinstance(obj, dict) else None
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return {
        'ok': True,
        'provider': 'DataForSEO Backlinks API',
        'is_free_fallback': False,
        'target': summary.get('target') or target,
        'scope': 'domain_with_subdomains',
        'total_live_backlinks': metric_int(summary, 'backlinks'),
        'referring_domains': metric_int(summary, 'referring_domains'),
        'referring_pages': metric_int(summary, 'referring_pages'),
        'new_backlinks_today': metric_int(today_item, 'new_backlinks'),
        'lost_backlinks_today': metric_int(today_item, 'lost_backlinks'),
        'new_referring_domains_today': metric_int(today_item, 'new_referring_domains'),
        'lost_referring_domains_today': metric_int(today_item, 'lost_referring_domains'),
        'daily_date_utc': date_to if today_item else None,
        'daily_data_available_today': today_item is not None,
        'latest_reported_date_utc': latest_reported_date,
        'latest_reported_new_backlinks': metric_int(latest_item, 'new_backlinks'),
        'latest_reported_lost_backlinks': metric_int(latest_item, 'lost_backlinks'),
        'daily_note': 'These are links DataForSEO first detected in its index on this UTC date. This is a discovery date, not proof of the exact date a site owner published the link.',
        'daily_unavailable_note': 'DataForSEO has not returned a daily row for the current UTC date yet. The latest reported date is shown separately; this does not mean zero new backlinks.',
        'data_fetched_at_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'request_cost_usd': round(summary_cost + daily_cost, 6),
        'request_cost_summary_usd': round(summary_cost, 6),
        'request_cost_daily_usd': round(daily_cost, 6),
        'source_note': 'DataForSEO live backlink index. Counts reflect the provider index and may differ from Ahrefs or other crawlers.'
    }

