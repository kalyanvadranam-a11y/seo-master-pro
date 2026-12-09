from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request as FastAPIRequest
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
from urllib.parse import quote, urlparse, urlencode, urljoin, parse_qs
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from html.parser import HTMLParser
import json, sqlite3, re, ssl, socket, ipaddress, concurrent.futures, os, csv, io
from collections import Counter
from openpyxl import load_workbook
from pypdf import PdfReader
from docx import Document as DocxDocument
import xml.etree.ElementTree as ET
from datetime import datetime, date, timezone
from pathlib import Path

BASE=Path(__file__).parent
DB=BASE/'seo_master.db'
app=FastAPI(title='SEO Master Pro', version='1.0.0', docs_url='/docs', redoc_url='/redoc', openapi_url='/openapi.json')

class PageParser(HTMLParser):
    """Extract observable SEO signals from the HTML returned by the origin server."""
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title_parts = []
        self.title_count = 0
        self.meta = {}
        self.meta_counts = {}
        self.social_meta = {}
        self.image_items = []
        self.headings = {1: [], 2: [], 3: []}
        self.current_heading = None
        self.current_heading_parts = []
        self.text = []
        self.images = 0
        self.images_missing_alt = 0
        self.images_empty_alt = 0
        self.link_hrefs = []
        self.canonical_hrefs = []
        self.hreflang = []
        self.html_attrs = {}
        self.jsonld_blocks = []
        self._jsonld_open = False
        self._jsonld_buffer = []
        self._skip_stack = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {str(k).lower(): (v if v is not None else '') for k, v in attrs}

        if tag == 'html':
            self.html_attrs = a
        if tag == 'title':
            self.in_title = True
            self.title_count += 1
        if tag in ('h1', 'h2', 'h3'):
            self.current_heading = int(tag[1])
            self.current_heading_parts = []

        if tag == 'meta':
            name = str(a.get('name') or '').strip().lower()
            if name in ('description', 'robots', 'googlebot', 'viewport', 'keywords'):
                self.meta[name] = str(a.get('content') or '').strip()
                self.meta_counts[name] = self.meta_counts.get(name, 0) + 1
            prop = str(a.get('property') or '').strip().lower()
            if prop.startswith('og:') and a.get('content'):
                self.social_meta[prop] = str(a.get('content') or '').strip()
            if name.startswith('twitter:') and a.get('content'):
                self.social_meta[name] = str(a.get('content') or '').strip()

        if tag == 'link':
            rels = set(str(a.get('rel') or '').lower().split())
            if 'canonical' in rels and a.get('href'):
                self.canonical_hrefs.append(str(a['href']).strip())
            if 'alternate' in rels and a.get('hreflang') and a.get('href'):
                self.hreflang.append({
                    'language': str(a.get('hreflang')).strip(),
                    'href': str(a.get('href')).strip()
                })

        if tag == 'img':
            self.images += 1
            self.image_items.append({
                'src': str(a.get('src') or a.get('data-src') or a.get('data-lazy-src') or '').strip(),
                'alt': str(a.get('alt') or '').strip(),
                'alt_present': 'alt' in a,
                'title': str(a.get('title') or '').strip()
            })
            if 'alt' not in a:
                self.images_missing_alt += 1
            elif not str(a.get('alt') or '').strip():
                # Empty alt is valid for intentionally decorative images.
                self.images_empty_alt += 1

        if tag == 'a' and a.get('href'):
            self.link_hrefs.append(str(a['href']).strip())

        if tag == 'script':
            script_type = str(a.get('type') or '').split(';')[0].strip().lower()
            if script_type == 'application/ld+json':
                self._jsonld_open = True
                self._jsonld_buffer = []
            self._skip_stack.append(tag)
        elif tag in ('style', 'noscript', 'template', 'svg'):
            self._skip_stack.append(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == 'title':
            self.in_title = False
        if tag in ('h1', 'h2', 'h3') and self.current_heading == int(tag[1]):
            text = ' '.join(' '.join(self.current_heading_parts).split()).strip()
            if text:
                self.headings[self.current_heading].append(text)
            self.current_heading = None
            self.current_heading_parts = []
        if tag == 'script' and self._jsonld_open:
            self.jsonld_blocks.append(''.join(self._jsonld_buffer).strip())
            self._jsonld_buffer = []
            self._jsonld_open = False
        if tag in ('script', 'style', 'noscript', 'template', 'svg'):
            if self._skip_stack:
                if self._skip_stack[-1] == tag:
                    self._skip_stack.pop()
                elif tag in self._skip_stack:
                    self._skip_stack.remove(tag)

    def handle_data(self, data):
        if self._jsonld_open:
            self._jsonld_buffer.append(data)
        if self._skip_stack:
            return
        value = data.strip()
        if not value:
            return
        self.text.append(value)
        if self.in_title:
            self.title_parts.append(value)
        if self.current_heading:
            self.current_heading_parts.append(value)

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
    c.execute('''CREATE TABLE IF NOT EXISTS backlink_campaigns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        website_url TEXT NOT NULL,
        site_domain TEXT NOT NULL,
        campaign_name TEXT NOT NULL,
        niche TEXT NOT NULL DEFAULT '',
        country TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS backlink_opportunities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER NOT NULL,
        prospect_name TEXT NOT NULL DEFAULT '',
        prospect_url TEXT NOT NULL,
        opportunity_type TEXT NOT NULL DEFAULT 'Guest post',
        status TEXT NOT NULL DEFAULT 'To review',
        contact_email TEXT NOT NULL DEFAULT '',
        anchor_text TEXT NOT NULL DEFAULT '',
        target_url TEXT NOT NULL DEFAULT '',
        published_url TEXT NOT NULL DEFAULT '',
        referral_visits INTEGER NOT NULL DEFAULT 0,
        notes TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(campaign_id, prospect_url)
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_link_campaigns_domain ON backlink_campaigns(site_domain)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_link_opportunities_campaign ON backlink_opportunities(campaign_id, status)')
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

def _safe_read_url(url, max_bytes=500000, accept='*/*', timeout=8):
    """Read a public auxiliary resource without following unsafe redirects."""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return {'status': None, 'body': '', 'url': url, 'error': 'Invalid resource URL'}
    try:
        validate_public_host(parsed.hostname)
        req = Request(url, headers={
            'User-Agent': 'SEOMasterProBot/1.1 (+technical SEO audit)',
            'Accept': accept
        })
        try:
            response = SAFE_OPENER.open(req, timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            status = getattr(response, 'status', None) or response.getcode()
            raw = response.read(max_bytes)
            content_type = response.headers.get('Content-Type', '')
            final_url = response.geturl()
        return {
            'status': status,
            'body': raw.decode('utf-8', 'replace'),
            'content_type': content_type,
            'x_robots_tag': response.headers.get('X-Robots-Tag', '') or '',
            'url': final_url,
            'error': None
        }
    except Exception as exc:
        return {'status': None, 'body': '', 'url': url, 'error': str(exc)[:200]}


def _jsonld_summary(blocks):
    valid = 0
    invalid = 0
    types = []

    def collect_types(value):
        if isinstance(value, dict):
            kind = value.get('@type')
            if isinstance(kind, str):
                types.append(kind)
            elif isinstance(kind, list):
                types.extend(str(x) for x in kind if isinstance(x, (str, int, float)))
            for child in value.values():
                if isinstance(child, (dict, list)):
                    collect_types(child)
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, (dict, list)):
                    collect_types(child)

    for block in blocks:
        if not block:
            continue
        try:
            data = json.loads(block)
            valid += 1
            collect_types(data)
        except (json.JSONDecodeError, TypeError):
            invalid += 1
    return valid, invalid, sorted(set(types))[:30]


def _robots_sitemap_info(final_url):
    parsed = urlparse(final_url)
    origin = f'{parsed.scheme}://{parsed.netloc}/'
    robots_url = urljoin(origin, 'robots.txt')
    robots = _safe_read_url(robots_url, max_bytes=500000, accept='text/plain,*/*')
    sitemap_urls = []
    if robots.get('status') == 200:
        for line in robots.get('body', '').splitlines():
            if line.strip().lower().startswith('sitemap:'):
                candidate = line.split(':', 1)[1].strip()
                if candidate:
                    sitemap_urls.append(urljoin(origin, candidate))
    if not sitemap_urls:
        sitemap_urls = [urljoin(origin, 'sitemap.xml')]

    sitemap_results = []
    seen = set()
    for sitemap_url in sitemap_urls[:3]:
        if sitemap_url in seen:
            continue
        seen.add(sitemap_url)
        item = _safe_read_url(
            sitemap_url, max_bytes=1000000,
            accept='application/xml,text/xml,application/gzip,*/*'
        )
        if item.get('status') != 200:
            sitemap_results.append({
                'url': sitemap_url,
                'status': item.get('status'),
                'entries': None,
                'kind': 'Unavailable',
                'note': item.get('error') or 'Sitemap not returned with HTTP 200.'
            })
            continue
        body = item.get('body', '')
        if body.startswith('\x1f\x8b') or sitemap_url.lower().endswith('.gz'):
            sitemap_results.append({
                'url': item.get('url') or sitemap_url,
                'status': 200,
                'entries': None,
                'kind': 'Compressed sitemap',
                'note': 'The sitemap is gzip-compressed; this basic audit confirms the response but does not count its entries.'
            })
            continue
        locs = re.findall(r'<loc\b[^>]*>\s*(.*?)\s*</loc>', body, flags=re.I | re.S)
        kind = 'Sitemap index' if re.search(r'<sitemapindex\b', body, flags=re.I) else 'URL sitemap'
        sitemap_results.append({
            'url': item.get('url') or sitemap_url,
            'status': 200,
            'entries': len(locs),
            'kind': kind,
            'note': 'Entry count is a simple XML <loc> count; nested sitemap files are not expanded.'
        })
    return robots, sitemap_results




def _onpage_scoped_url(value, root_host):
    """Normalize a crawl candidate and keep it on the requested hostname."""
    raw = str(value or '').strip()
    if not raw:
        return None
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    try:
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.port and parsed.port not in (80, 443):
            return None
        host = parsed.hostname.lower().removeprefix('www.')
        if host != root_host:
            return None
        # Query-string URLs are often search, filter, tracking, or calendar variants.
        # Keep the crawl focused on stable, indexable page URLs.
        if parsed.query:
            return None
        # The requested host was DNS-validated before crawling; this host check avoids
        # repeating DNS lookups for every URL found in a large sitemap.
        path = parsed.path or '/'
        return parsed._replace(path=path, query='', fragment='').geturl()
    except Exception:
        return None


def _onpage_is_html_candidate(url):
    path = urlparse(str(url or '')).path.lower()
    last_segment = path.rsplit('/', 1)[-1]
    extension = last_segment.rsplit('.', 1)[-1] if '.' in last_segment else ''
    return extension not in {
        'pdf', 'jpg', 'jpeg', 'png', 'gif', 'webp', 'svg', 'ico', 'css', 'js',
        'xml', 'txt', 'zip', 'gz', 'mp3', 'mp4', 'webm', 'doc', 'docx',
        'xls', 'xlsx', 'ppt', 'pptx', 'woff', 'woff2', 'ttf'
    }


def _onpage_sitemap_discovery(start_url, root_host):
    """Read robots.txt and a bounded number of sitemap files for same-host URLs."""
    parsed = urlparse(start_url)
    origin = f'{parsed.scheme}://{parsed.netloc}'
    robots = _safe_read_url(urljoin(origin + '/', 'robots.txt'), max_bytes=250000, accept='text/plain,*/*')
    sitemap_queue = []
    if robots.get('status') == 200:
        for line in robots.get('body', '').splitlines():
            if line.strip().lower().startswith('sitemap:'):
                sitemap_url = line.split(':', 1)[1].strip()
                scoped = _onpage_scoped_url(sitemap_url, root_host)
                if scoped and scoped not in sitemap_queue:
                    sitemap_queue.append(scoped)
    if not sitemap_queue:
        for path in ('/sitemap.xml', '/sitemap_index.xml', '/wp-sitemap.xml'):
            sitemap_queue.append(urljoin(origin + '/', path.lstrip('/')))

    page_urls = []
    page_seen = set()
    sitemap_seen = set()
    checked = []
    # Sitemap indexes can reference other sitemap files. Bound recursion and bytes.
    while sitemap_queue and len(checked) < 12 and len(page_urls) < 20000:
        sitemap_url = sitemap_queue.pop(0)
        if sitemap_url in sitemap_seen:
            continue
        sitemap_seen.add(sitemap_url)
        item = _safe_read_url(
            sitemap_url, max_bytes=2000000,
            accept='application/xml,text/xml,text/plain,*/*', timeout=10
        )
        checked.append({
            'url': sitemap_url,
            'status': item.get('status'),
            'error': item.get('error')
        })
        if item.get('status') != 200 or not item.get('body'):
            continue
        try:
            xml_root = ET.fromstring(item['body'])
        except (ET.ParseError, ValueError):
            continue
        root_kind = str(xml_root.tag).split('}')[-1].lower()
        locations = []
        for node in xml_root.iter():
            if str(node.tag).split('}')[-1].lower() == 'loc' and node.text:
                locations.append(node.text.strip())
        if 'sitemapindex' in root_kind:
            for location in locations:
                scoped = _onpage_scoped_url(location, root_host)
                if scoped and scoped not in sitemap_seen and scoped not in sitemap_queue:
                    sitemap_queue.append(scoped)
        else:
            for location in locations:
                scoped = _onpage_scoped_url(location, root_host)
                if scoped and _onpage_is_html_candidate(scoped) and scoped not in page_seen:
                    page_seen.add(scoped)
                    page_urls.append(scoped)
                    if len(page_urls) >= 5000:
                        break
    return page_urls, checked, robots.get('status')


def _onpage_fetch_one(url):
    try:
        report = fetch(url, include_sitewide=False)
        return {'ok': True, 'url': report.get('url') or url, 'report': report}
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Could not fetch this page. It may block automated requests or be temporarily unavailable.'
        )
        return {'ok': False, 'url': url, 'error': message}



_ONPAGE_KEYWORD_STOPWORDS = {
    'the', 'and', 'for', 'with', 'from', 'this', 'that', 'there', 'their', 'your',
    'you', 'are', 'was', 'were', 'has', 'have', 'had', 'not', 'but', 'can', 'will',
    'would', 'could', 'should', 'about', 'into', 'onto', 'than', 'then', 'when',
    'where', 'what', 'which', 'who', 'why', 'all', 'any', 'our', 'out', 'its',
    'they', 'them', 'his', 'her', 'she', 'him', 'been', 'being', 'also', 'more',
    'most', 'some', 'such', 'only', 'other', 'these', 'those', 'here', 'each',
    'per', 'via', 'www', 'http', 'https', 'com', 'home', 'page', 'site',
    'official', 'latest', 'read', 'click', 'after', 'before', 'over', 'under',
    'between', 'through', 'using', 'used', 'use', 'get', 'make', 'like'
}


def _onpage_keyword_tokens(value):
    return [
        token for token in re.findall(r'[^\W_]{2,}', str(value or '').lower(), flags=re.UNICODE)
        if token not in _ONPAGE_KEYWORD_STOPWORDS and not token.isdigit()
    ]


def _onpage_keyword_intent(value):
    low = str(value or '').casefold()
    if re.search(r'\b(near me|in [a-z ]+|local|city|location)\b', low):
        return 'Local'
    if re.search(r'\b(price|pricing|cost|best|top|review|reviews|compare|comparison|vs|alternative|features)\b', low):
        return 'Commercial'
    if re.search(r'\b(buy|book|apply|application|register|registration|download|order|hire|service|jobs|job|salary|course)\b', low):
        return 'Transactional'
    if re.search(r'\b(what is|how to|how does|why|guide|meaning|benefits|examples|tips|requirements)\b', low):
        return 'Informational'
    return 'Informational / review'


def _onpage_keyword_group(value):
    low = str(value or '').casefold()
    if re.search(r'\b(near me|in [a-z ]+|local)\b', low):
        return 'Local'
    if re.search(r'\b(price|pricing|cost|best|top|review|reviews|compare|comparison|vs|alternative|features)\b', low):
        return 'Commercial'
    if re.search(r'\b(buy|book|apply|application|register|registration|download|order|hire|service|jobs|job|salary|course)\b', low):
        return 'Transactional'
    if re.search(r'\b(what is|how to|how does|why|guide|meaning|benefits|examples|tips|requirements)\b', low):
        return 'Question / informational'
    return 'Related phrase'


def _onpage_keyword_research(topic, title, headings, content, country='in', language='en'):
    """Fetch localized autocomplete ideas and rank them against the actual page topic."""
    topic = re.sub(r'\s+', ' ', str(topic or '')).strip()
    if len(topic) < 2:
        return {'country': country, 'language': language, 'provider': 'Google autocomplete',
                'suggestions': [], 'notice': 'A clear page topic was not detected.'}
    country = re.sub(r'[^a-z]', '', str(country or 'in').lower())[:2] or 'in'
    language = re.sub(r'[^a-z-]', '', str(language or 'en').lower())[:8] or 'en'
    heading_values = [re.sub(r'\s+', ' ', str(item or '')).strip() for item in (headings or [])]
    heading_values = [item for item in heading_values if len(item) >= 3][:8]
    title = re.sub(r'\s+', ' ', str(title or '')).strip()
    content = re.sub(r'\s+', ' ', str(content or '')).strip()
    topic_tokens = set(_onpage_keyword_tokens(topic))
    context_tokens = set(_onpage_keyword_tokens(' '.join([title] + heading_values + [content[:1800]])))
    if not topic_tokens:
        topic_tokens = set(list(context_tokens)[:5])

    intent_text = ' '.join([topic, title, ' '.join(heading_values), content[:900]]).casefold()
    if re.search(r'\b(job|jobs|career|careers|salary|recruitment|vacancy|vacancies)\b', intent_text):
        modifier = 'salary'
    elif re.search(r'\b(service|services|agency|company|consultant|repair|install)\b', intent_text):
        modifier = 'cost'
    elif re.search(r'\b(product|phone|laptop|software|tool|tools|app|apps|review)\b', intent_text):
        modifier = 'price'
    elif re.search(r'\b(course|training|learn|tutorial|education|certification)\b', intent_text):
        modifier = 'requirements'
    else:
        modifier = 'benefits'

    country_names = {
        'in': 'India', 'us': 'United States', 'gb': 'United Kingdom',
        'ca': 'Canada', 'au': 'Australia', 'de': 'Germany',
        'sg': 'Singapore', 'ae': 'United Arab Emirates'
    }
    region = country_names.get(country, country.upper())
    probes = [topic, topic + ' how to', topic + ' best', topic + ' ' + modifier, topic + ' in ' + region]
    if heading_values and heading_values[0].casefold() != topic.casefold():
        probes.append(heading_values[0])
    probes = list(dict.fromkeys(probe[:120] for probe in probes if len(probe.strip()) >= 2))[:6]

    def suggest(term):
        try:
            endpoint = (
                'https://suggestqueries.google.com/complete/search?client=firefox'
                '&hl=' + quote(language) + '&gl=' + quote(country) + '&q=' + quote(term)
            )
            req = Request(endpoint, headers={
                'User-Agent': 'Mozilla/5.0 (compatible; SEOMasterPro/1.0)',
                'Accept': 'application/json'
            })
            with urlopen(req, timeout=3.5) as response:
                payload = json.loads(response.read(256000).decode('utf-8', 'replace'))
            values = payload[1] if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], list) else []
            return [re.sub(r'\s+', ' ', str(value)).strip() for value in values if str(value).strip()]
        except Exception:
            return []

    raw_candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(probes) or 1)) as pool:
        for probe, values in zip(probes, pool.map(suggest, probes)):
            for candidate in values:
                raw_candidates.append((candidate, 'Google autocomplete', probe))

    suggestions_by_key = {}
    for candidate, source, probe in raw_candidates:
        key = candidate.casefold().strip()
        if not key or key == topic.casefold() or len(candidate) > 120:
            continue
        candidate_tokens = set(_onpage_keyword_tokens(candidate))
        if not candidate_tokens:
            continue
        topic_overlap = len(candidate_tokens.intersection(topic_tokens))
        context_overlap = len(candidate_tokens.intersection(context_tokens))
        if topic_overlap == 0 and context_overlap < 2:
            continue
        topic_ratio = topic_overlap / max(1, len(topic_tokens))
        context_ratio = context_overlap / max(1, min(8, len(context_tokens)))
        relevance = round(min(100, 58 + topic_ratio * 28 + context_ratio * 14))
        if len(candidate.split()) >= 3:
            relevance = min(100, relevance + 4)
        suggestions_by_key[key] = {
            'keyword': candidate,
            'intent': _onpage_keyword_intent(candidate),
            'group': _onpage_keyword_group(candidate),
            'source': source,
            'relevance': relevance,
            'relevance_label': 'High' if relevance >= 82 else ('Good' if relevance >= 70 else 'Related'),
            'matched_topic_terms': sorted(candidate_tokens.intersection(topic_tokens))[:8],
            'probe': probe,
            'volume': None,
            'difficulty': None,
            'metrics_note': 'Search volume and difficulty are not provided by autocomplete.'
        }

    # Retain phrases already used as page headings, labelled separately from live suggestions.
    for heading in heading_values:
        h_tokens = set(_onpage_keyword_tokens(heading))
        if len(h_tokens) < 2 or not h_tokens.intersection(topic_tokens):
            continue
        key = heading.casefold()
        if key == topic.casefold() or key in suggestions_by_key:
            continue
        suggestions_by_key[key] = {
            'keyword': heading, 'intent': _onpage_keyword_intent(heading),
            'group': 'Page heading', 'source': 'Existing page heading',
            'relevance': 78, 'relevance_label': 'Good',
            'matched_topic_terms': sorted(h_tokens.intersection(topic_tokens))[:8],
            'probe': '', 'volume': None, 'difficulty': None,
            'metrics_note': 'Existing page heading; not external search-volume data.'
        }

    rows = list(suggestions_by_key.values())
    rows.sort(key=lambda item: (
        item['source'] != 'Google autocomplete', -item['relevance'],
        len(item['keyword'].split()), item['keyword'].casefold()
    ))
    return {
        'country': country, 'language': language,
        'provider': 'Google autocomplete + existing page headings',
        'suggestions': rows[:30],
        'google_suggestions_count': sum(1 for item in rows if item['source'] == 'Google autocomplete'),
        'notice': (
            'Keyword ideas are localized autocomplete suggestions filtered against this page title, headings and content. '
            'Relevance is a text-match estimate, not search volume or ranking difficulty. Search volume and SEO difficulty '
            'require a separate metrics provider.'
        )
    }



_ONPAGE_H1_STOPWORDS = {
    'the', 'and', 'for', 'with', 'from', 'this', 'that', 'your', 'you', 'our',
    'are', 'was', 'were', 'is', 'to', 'of', 'in', 'on', 'at', 'by', 'as',
    'a', 'an', 'be', 'it', 'its', 'how', 'what', 'when', 'where', 'why',
    'who', 'which', 'can', 'will', 'all', 'more', 'most', 'new', 'latest',
    'official', 'read', 'click', 'here', 'now', 'online', 'website'
}

_ONPAGE_H1_CITIES = [
    'Hyderabad', 'Bengaluru', 'Bangalore', 'Chennai', 'Mumbai', 'New Delhi',
    'Delhi', 'Pune', 'Kolkata', 'Ahmedabad', 'Jaipur', 'Lucknow', 'Noida',
    'Gurugram', 'Gurgaon', 'Visakhapatnam', 'Vijayawada', 'Warangal',
    'Coimbatore', 'Kochi', 'Mysuru', 'Mysore', 'Thiruvananthapuram',
    'Indore', 'Bhopal', 'Nagpur', 'Surat', 'Vadodara', 'Patna', 'Ranchi',
    'Dehradun', 'Chandigarh', 'Faridabad', 'Ghaziabad'
]


def _onpage_h1_clean(value):
    """Extract a natural page topic from a title or heading."""
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    text = re.split(r'\s+(?:\||·)\s+', text, maxsplit=1)[0].strip()
    text = re.sub(
        r'\b(?:apply\s+now|click\s+here|read\s+more|know\s+more|visit\s+now|'
        r'official\s+website|download\s+now|check\s+now|register\s+now)\b',
        '', text, flags=re.I
    )
    text = re.sub(r'\b(?:is|are)\s+hiring\s+for\b', ' ', text, flags=re.I)
    text = re.sub(r'^\s*(?:latest|breaking|exclusive)\s*[:\-–]\s*', '', text, flags=re.I)
    return re.sub(r'\s+', ' ', text).strip(' \t-–—:;,.|')


def _onpage_h1_tokens(value):
    return {
        token for token in re.findall(r'[^\W_]{2,}', str(value or '').casefold(), flags=re.UNICODE)
        if token not in _ONPAGE_H1_STOPWORDS and not token.isdigit()
    }


def _onpage_h1_location(value):
    """Return the start offset and normalized locality/city when present in a page phrase."""
    match = re.search(r'\b(?:in|near|at)\s+(.+)$', str(value or '').strip(), flags=re.I)
    if not match:
        return None
    tail = match.group(1).strip(' .,:;-')
    if not tail:
        return None
    tail_low = tail.casefold()
    for city in sorted(_ONPAGE_H1_CITIES, key=len, reverse=True):
        city_low = city.casefold()
        if tail_low == city_low:
            return match.start(), city, match.group(0).strip()
        if tail_low.endswith(city_low):
            locality = tail[:len(tail) - len(city)].strip(' ,.-')
            if locality:
                return match.start(), locality.title() + ', ' + city, match.group(0).strip()
    # A locality-only phrase is still useful, but never infer a city from body copy.
    return match.start(), tail.title(), match.group(0).strip()


def _onpage_recommend_h1(title, h1_values, h2_values, h3_values, topic, content='', keyword_suggestions=None):
    """Build one concise keyword-first H1; never concatenate H2/H3 labels into it."""
    title_clean = _onpage_h1_clean(title)
    topic_clean = _onpage_h1_clean(topic)
    current = [_onpage_h1_clean(value) for value in (h1_values or []) if str(value or '').strip()]
    current = [value for value in current if value]
    suggestions = [
        _onpage_h1_clean(item.get('keyword'))
        for item in (keyword_suggestions or [])
        if isinstance(item, dict) and item.get('keyword')
    ]

    candidates = []
    for value, source in (
        [(title_clean, 'SEO title'), (topic_clean, 'Page focus keyword')]
        + [(value, 'Existing H1') for value in current]
        + [(value, 'Related search phrase') for value in suggestions]
    ):
        if value and value.casefold() not in {item[0].casefold() for item in candidates}:
            candidates.append((value, source))

    def phrase_score(item):
        value, source = item
        low = value.casefold()
        tokens = _onpage_h1_tokens(value)
        score = min(len(tokens), 10) * 2
        if source == 'SEO title':
            score += 5
        elif source == 'Page focus keyword':
            score += 3
        elif source == 'Existing H1':
            score += 4
        if re.search(r'\b(best|top|leading|trusted|professional)\b', low):
            score += 2
        if _onpage_h1_location(value):
            score += 5
        if len(value.split()) < 3:
            score -= 10
        if len(value) > 105:
            score -= 5
        if re.search(r'\b(home|welcome|about us|contact us|read more|click here)\b', low):
            score -= 15
        return score

    chosen, chosen_source = max(candidates, key=phrase_score) if candidates else ('', 'Page topic')
    if not chosen:
        chosen = topic_clean or title_clean or 'Page Overview'

    location = _onpage_h1_location(chosen)
    if not location:
        # If the selected autocomplete phrase lacks a place, use a location-bearing page title/H1.
        for value in [title_clean, topic_clean] + current:
            location = _onpage_h1_location(value)
            if location:
                chosen = value
                chosen_source = 'Page location phrase'
                break

    if location:
        location_start, location_text, location_evidence = location
        service_text = chosen[:location_start].strip(' ,:-')
        modifier = ''
        modifier_match = re.match(r'^(best|top|leading|trusted|professional)\s+(.+)$', service_text, flags=re.I)
        if modifier_match:
            modifier = modifier_match.group(1).title() + ' '
            service_text = modifier_match.group(2).strip()
        if service_text.islower():
            service_text = service_text.title()
        recommended = service_text
        if modifier:
            recommended = modifier + recommended
        recommended = (recommended + ' in ' + location_text).strip()
        pattern = 'Main service/topic + locality + city'
    else:
        recommended = chosen
        pattern = 'Main topic / target keyword'

    recommended = re.sub(r'\s+', ' ', recommended).strip(' .,:;|-')
    if len(recommended) > 100:
        recommended = recommended[:97].rsplit(' ', 1)[0].rstrip(' ,;:-')
    if recommended and recommended[-1] in '.!?':
        recommended = recommended[:-1].rstrip()

    same_existing = len(current) == 1 and current[0].casefold() == recommended.casefold()
    if same_existing:
        reason = 'The existing H1 already matches the primary page keyword and location naturally, so it has been retained.'
        rewritten = False
    elif not current:
        reason = 'No H1 was detected. This is a new, concise H1 based on the page topic and detected location.'
        rewritten = True
    elif len(current) > 1:
        reason = f'{len(current)} H1 headings were detected. Use one main H1 focused on the primary keyword and location.'
        rewritten = True
    else:
        reason = 'The previous H1 was rewritten as a concise target-keyword heading. Section headings are not added to the H1.'
        rewritten = True

    evidence = []
    if title_clean:
        evidence.append('SEO title: ' + title_clean)
    if current:
        evidence.append('Existing H1: ' + ' | '.join(current[:3]))
    if location:
        evidence.append('Detected location: ' + location_evidence)
    if suggestions:
        evidence.append('Related search idea checked: ' + suggestions[0])
    if not evidence:
        evidence.append('Built from the detected page topic.')

    return {
        'h1': recommended,
        'reason': reason,
        'basis': ' | '.join(evidence),
        'pattern': pattern,
        'rewritten': rewritten
    }



def _onpage_seo_draft(url, report):
    """Create a page-specific SEO pack using only signals observed in the fetched page."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower().removeprefix('www.')
    brand = re.sub(r'[-_.]+', ' ', host.split(':')[0].split('.')[0]).strip().title() or host
    h1_values = [str(item).strip() for item in report.get('h1') or [] if str(item).strip()]
    h2_values = [str(item).strip() for item in report.get('h2') or [] if str(item).strip()]
    h3_values = [str(item).strip() for item in report.get('h3') or [] if str(item).strip()]
    title_current = ' '.join(str(report.get('title') or '').split()).strip()
    topic = h1_values[0] if h1_values else title_current
    topic = re.split(r'\s+[|–—]\s+', topic)[0].strip()
    if not topic:
        slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
        topic = re.sub(r'[-_]+', ' ', slug).strip().title() if slug else brand
    topic = re.sub(r'\s+', ' ', topic).strip(' |–—:-')
    if len(topic) > 90:
        topic = topic[:87].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if not topic:
        topic = brand

    content_excerpt = ' '.join(str(report.get('content_excerpt') or '').split())
    sentences = [part.strip() for part in re.split(r'(?<=[.!?।])\s+', content_excerpt) if len(part.split()) >= 6]
    evidence_sentence = next((part for part in sentences if not part.lower().startswith(('home ', 'menu ', 'search ', 'skip to '))), '')
    if len(evidence_sentence) > 300:
        evidence_sentence = evidence_sentence[:297].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'

    suffix = ' | ' + brand
    if title_current and 15 <= len(title_current) <= 60 and topic.casefold() in title_current.casefold():
        recommended_title = title_current
    else:
        title_topic = topic
        available = max(8, 60 - len(suffix))
        if len(title_topic) > available:
            title_topic = title_topic[:available].rsplit(' ', 1)[0].rstrip(' ,;:-')
        candidate = title_topic + suffix
        recommended_title = candidate if len(candidate) <= 60 else title_topic[:60].rstrip()
    if not recommended_title:
        recommended_title = topic[:60]

    meta_current = ' '.join(str(report.get('description') or '').split()).strip()
    if evidence_sentence:
        meta_source = evidence_sentence
        if topic.casefold() not in meta_source.casefold():
            meta_source = topic + ': ' + meta_source
        recommended_meta = meta_source
    else:
        recommended_meta = f'{topic} — key information, important details and useful next steps.'
    if len(recommended_meta) > 160:
        recommended_meta = recommended_meta[:157].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if len(recommended_meta) < 70:
        extra = f' Learn more about {topic} and review the details on this page.'
        recommended_meta = (recommended_meta + extra)[:160]

    recommended_h1 = h1_values[0] if h1_values else topic
    h2_outline = h2_values[:8]
    if not h2_outline:
        h2_outline = [
            f'Overview of {topic}',
            f'Important details about {topic}',
            f'How to proceed with {topic}',
            'Frequently asked questions'
        ]
    elif not any('frequently asked' in item.casefold() or item.casefold().startswith('faq') for item in h2_outline):
        h2_outline.append('Frequently asked questions')
    h3_outline = h3_values[:10]
    if not h3_outline and h2_outline:
        h3_outline = [f'Key points to cover under {item}' for item in h2_outline[:4]]

    stop_words = {
        'the', 'and', 'for', 'with', 'from', 'this', 'that', 'there', 'their', 'your',
        'you', 'are', 'was', 'were', 'has', 'have', 'had', 'not', 'but', 'can',
        'will', 'would', 'could', 'should', 'about', 'into', 'onto', 'than', 'then',
        'when', 'where', 'what', 'which', 'who', 'why', 'how', 'all', 'any', 'our',
        'out', 'its', 'they', 'them', 'his', 'her', 'she', 'him', 'been', 'being',
        'also', 'more', 'most', 'some', 'such', 'only', 'other', 'these', 'those',
        'here', 'there', 'each', 'per', 'via', 'www', 'http', 'https', 'com',
        'home', 'page', 'site', 'official', 'latest', 'read', 'click'
    }
    source_for_terms = ' '.join([topic, title_current, ' '.join(h1_values), ' '.join(h2_values), content_excerpt[:1800]])
    words = re.findall(r'[^\W_]{3,}', source_for_terms.lower(), flags=re.UNICODE)
    term_counts = Counter(word for word in words if word not in stop_words and not word.isdigit())
    phrase_counts = Counter()
    for heading in [topic] + h2_values + h3_values:
        heading_words = [w for w in re.findall(r'[^\W_]{3,}', heading.lower(), flags=re.UNICODE) if w not in stop_words]
        if 2 <= len(heading_words) <= 5:
            phrase_counts[' '.join(heading_words)] += 4
    for size in (2, 3):
        for index in range(max(0, len(words) - size + 1)):
            phrase = words[index:index + size]
            if phrase[0] in stop_words or phrase[-1] in stop_words:
                continue
            if len(set(phrase)) == 1:
                continue
            phrase_counts[' '.join(phrase)] += 1
    secondary_keywords = []
    for phrase, _count in phrase_counts.most_common(30):
        if phrase.casefold() != topic.casefold() and phrase not in secondary_keywords:
            secondary_keywords.append(phrase)
        if len(secondary_keywords) >= 8:
            break
    if not secondary_keywords:
        secondary_keywords = [word for word, _count in term_counts.most_common(8) if word.casefold() != topic.casefold()]

    intent_text = ' '.join([topic, title_current, ' '.join(h2_values), content_excerpt[:900]]).lower()
    if re.search(r'\b(apply|register|signup|sign up|buy|book|download|login|log in|submit|order)\b', intent_text):
        search_intent = 'Transactional / action-oriented (inferred)'
    elif re.search(r'\b(price|cost|best|top|review|compare|vs|features)\b', intent_text):
        search_intent = 'Commercial investigation (inferred)'
    elif re.search(r'\b(what is|how to|guide|meaning|benefits|why|explained)\b', intent_text):
        search_intent = 'Informational (inferred)'
    else:
        search_intent = 'Review against the page purpose and target query'

    current_slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
    slug_source = re.sub(r'[^\w\s-]', '', topic.lower(), flags=re.UNICODE)
    recommended_slug = re.sub(r'[-\s]+', '-', slug_source).strip('-')[:75] or current_slug
    current_slug = current_slug or '(homepage)'

    intro = (
        f'{topic}. {evidence_sentence}'
        if evidence_sentence and evidence_sentence.casefold() != topic.casefold()
        else f'This page is about {topic}. Use the verified information already on the page to explain the topic, answer the visitor’s main question and provide a clear next step.'
    )
    if len(intro) > 550:
        intro = intro[:547].rsplit(' ', 1)[0].rstrip() + '…'

    images = report.get('image_items') or []
    image_alt_suggestions = []
    for image in images:
        if image.get('alt_present') and image.get('alt'):
            continue
        image_src = str(image.get('src') or '').strip()
        image_title = str(image.get('title') or '').strip()
        file_name = urlparse(image_src).path.rsplit('/', 1)[-1]
        file_stem = re.sub(r'\.[a-z0-9]{2,6}$', '', file_name, flags=re.I)
        file_words = re.sub(r'[-_]+', ' ', file_stem).strip()
        suggestion = image_title or (file_words if len(file_words) >= 4 else '')
        if suggestion:
            suggestion = f'{suggestion} — {topic}'
        else:
            suggestion = ''
        image_alt_suggestions.append({
            'image_url': image_src,
            'suggested_alt': suggestion,
            'note': 'Confirm the visible image before using this alt text. Leave alt empty for decorative images.'
        })
        if len(image_alt_suggestions) >= 20:
            break

    meta_keywords_current = str(report.get('meta_keywords') or '').strip()
    social_meta = report.get('social_meta') or {}
    canonical = str(report.get('canonical') or '').strip()
    schema = {
        '@context': 'https://schema.org',
        '@type': 'WebPage',
        'name': topic,
        'url': url,
        'description': recommended_meta
    }
    schema_jsonld = json.dumps(schema, ensure_ascii=False, indent=2)
    issues = []
    if not title_current:
        issues.append('Add a unique SEO title for this page.')
    elif len(title_current) > 60:
        issues.append('Review the long title and make the page topic clear near the beginning.')
    if not meta_current:
        issues.append('Add a unique meta description for this page.')
    elif len(meta_current) > 160:
        issues.append('Review the meta description for clarity and unnecessary repetition.')
    if not h1_values:
        issues.append('Add one clear, visible H1 that describes the main page topic.')
    elif len(h1_values) > 1:
        issues.append('Review the H1 hierarchy; keep the main page topic unmistakable.')
    if not h2_values:
        issues.append('Add descriptive section headings to organize the page for readers.')
    if int(report.get('word_count') or 0) < 120:
        issues.append('Review whether the page answers the visitor intent fully; there is no required Google word count.')
    if int(report.get('images_missing_alt') or 0) > 0:
        issues.append(f'Write descriptive alt text for {int(report.get("images_missing_alt") or 0)} informative image(s) missing the attribute.')
    if int(report.get('internal_links') or 0) < 2:
        issues.append('Add relevant contextual links to related pages where they genuinely help visitors.')
    if report.get('noindex'):
        issues.append('A noindex directive was detected. Confirm whether this page should appear in search before changing it.')
    if not canonical:
        issues.append('Review whether this page needs a canonical URL; it is useful for duplicate or similar URLs but not mandatory on every page.')

    return {
        'focus_keyword': topic,
        'secondary_keywords': secondary_keywords,
        'search_intent': search_intent,
        'source_excerpt': evidence_sentence or content_excerpt[:500],
        'recommended': {
            'title': recommended_title,
            'meta_description': recommended_meta,
            'slug': recommended_slug,
            'h1': recommended_h1,
            'intro_paragraph': intro,
            'h2_outline': h2_outline,
            'h3_outline': h3_outline,
            'faq_questions': [
                f'What should readers know about {topic}?',
                f'Who is {topic} relevant to?',
                f'What is the next step for someone interested in {topic}?'
            ],
            'image_alt_suggestions': image_alt_suggestions,
            'internal_link_suggestions': [],
            'og_title': recommended_title,
            'og_description': recommended_meta,
            'schema_jsonld': schema_jsonld
        },
        'issues': issues,
        'current': {
            'title': title_current,
            'meta_description': meta_current,
            'meta_keywords': meta_keywords_current,
            'og_title': social_meta.get('og:title') or '',
            'og_description': social_meta.get('og:description') or '',
            'h1': h1_values,
            'h2': h2_values,
            'h3': h3_values,
            'slug': current_slug,
            'canonical': canonical,
            'schema_types': report.get('schema_types') or [],
            'word_count': int(report.get('word_count') or 0),
            'noindex': bool(report.get('noindex'))
        }
    }

_ONPAGE_WRITER_CALLS = []
_ONPAGE_WRITER_PER_IP_PER_HOUR = 6


@app.get('/api/onpage-seo-writer')
def onpage_seo_writer(url: str, request: FastAPIRequest, max_pages: int = 50, country: str = 'in', language: str = 'en'):
    """Discover same-host pages and create editable on-page SEO drafts for each."""
    if max_pages < 1 or max_pages > 100:
        raise HTTPException(400, 'Choose a page limit from 1 to 100.')
    raw_url = (url or '').strip()
    if not raw_url or len(raw_url) > 2048:
        raise HTTPException(400, 'Enter your public website URL.')
    candidate = raw_url if re.match(r'^https?://', raw_url, flags=re.I) else 'https://' + raw_url
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public HTTP or HTTPS website URL.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    root_host = parsed.hostname.lower().removeprefix('www.')
    country = re.sub(r'[^a-z]', '', str(country or 'in').lower())[:2] or 'in'
    language = re.sub(r'[^a-z-]', '', str(language or 'en').lower())[:8] or 'en'
    start_url = parsed._replace(fragment='', query='').geturl()
    origin = f'{parsed.scheme}://{parsed.netloc}'
    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _ONPAGE_WRITER_CALLS
    _ONPAGE_WRITER_CALLS = [item for item in _ONPAGE_WRITER_CALLS if item['ts'] > now - 3600]
    if sum(1 for item in _ONPAGE_WRITER_CALLS if item['ip'] == ip) >= _ONPAGE_WRITER_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 6 on-page SEO crawls for the last 60 minutes. Please retry later.')
    _ONPAGE_WRITER_CALLS.append({'ts': now, 'ip': ip})

    sitemap_pages, sitemap_checks, robots_status = _onpage_sitemap_discovery(start_url, root_host)
    seed_urls = [start_url, origin + '/'] + sitemap_pages
    queued = []
    sources = {}
    seen = set()
    for item in seed_urls:
        scoped = _onpage_scoped_url(item, root_host)
        if scoped and scoped not in seen:
            seen.add(scoped)
            queued.append(scoped)
            sources[scoped] = 'Submitted URL' if scoped == start_url else ('XML sitemap' if scoped in sitemap_pages else 'Home page')
    pages = []
    failed_pages = []
    fetched_urls = set()
    max_discovered = 5000
    workers = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while queued and len(pages) + len(failed_pages) < max_pages:
            batch_size = min(workers, max_pages - len(pages) - len(failed_pages))
            batch = queued[:batch_size]
            del queued[:batch_size]
            results = list(pool.map(_onpage_fetch_one, batch))
            for requested_url, item in zip(batch, results):
                if not item.get('ok'):
                    failed_pages.append({'url': item['url'], 'error': item.get('error')})
                    continue
                final_page_url = item['url']
                if final_page_url in fetched_urls:
                    continue
                fetched_urls.add(final_page_url)
                report = item['report']
                draft = _onpage_seo_draft(final_page_url, report)
                pages.append({
                    'url': final_page_url,
                    'source': sources.get(requested_url, 'Internal link'),
                    'status': report.get('status'),
                    'score': report.get('score'),
                    'title': report.get('title') or '',
                    'description': report.get('description') or '',
                    'h1': report.get('h1') or [],
                    'h2': report.get('h2') or [],
                    'word_count': report.get('word_count') or 0,
                    'images_missing_alt': report.get('images_missing_alt') or 0,
                    'internal_links': report.get('internal_links') or 0,
                    'internal_urls': report.get('internal_urls') or [],
                    'canonical': report.get('canonical') or '',
                    'schema_types': report.get('schema_types') or [],
                    '_keyword_context': {
                        'title': report.get('title') or '',
                        'h1': (report.get('h1') or [])[:4],
                        'h2': (report.get('h2') or [])[:12],
                        'h3': (report.get('h3') or [])[:8],
                        'headings': (report.get('h2') or [])[:8] + (report.get('h3') or [])[:5],
                        'content_excerpt': report.get('content_excerpt') or ''
                    },
                    'draft': draft
                })
                for linked in report.get('internal_urls') or []:
                    scoped = _onpage_scoped_url(linked, root_host)
                    if scoped and _onpage_is_html_candidate(scoped) and scoped not in seen and len(seen) < max_discovered:
                        seen.add(scoped)
                        queued.append(scoped)
                        sources[scoped] = 'Internal link'
    # Fetch richer keyword ideas for each analyzed page without slowing the page-fetch loop.
    def enrich_page_keywords(page):
        context = page.pop('_keyword_context', {})
        draft = page.get('draft') or {}
        research = _onpage_keyword_research(
            draft.get('focus_keyword') or page.get('title') or page.get('url'),
            context.get('title') or page.get('title') or '',
            context.get('headings') or page.get('h2') or [],
            context.get('content_excerpt') or '',
            country=country,
            language=language
        )
        draft['keyword_research'] = research
        researched = [item['keyword'] for item in research.get('suggestions') or []]
        existing = [item for item in draft.get('secondary_keywords') or [] if item]
        draft['secondary_keywords'] = list(dict.fromkeys(researched + existing))[:30]
        h1_result = _onpage_recommend_h1(
            context.get('title') or page.get('title') or '',
            context.get('h1') or page.get('h1') or [],
            context.get('h2') or page.get('h2') or [],
            context.get('h3') or [],
            draft.get('focus_keyword') or page.get('title') or '',
            content=context.get('content_excerpt') or '',
            keyword_suggestions=research.get('suggestions') or []
        )
        recommended = draft.setdefault('recommended', {})
        recommended['h1'] = h1_result['h1']
        recommended['h1_reason'] = h1_result['reason']
        recommended['h1_basis'] = h1_result['basis']
        recommended['h1_pattern'] = h1_result['pattern']
        recommended['h1_rewritten'] = h1_result['rewritten']
        return page

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as keyword_pool:
        pages = list(keyword_pool.map(enrich_page_keywords, pages))

    # Suggest contextual links to other analyzed pages with overlapping page-topic terms.
    def topic_terms(value):
        return {
            word for word in re.findall(r'[^\W_]{3,}', str(value or '').lower(), flags=re.UNICODE)
            if word not in {'the', 'and', 'for', 'with', 'from', 'this', 'that', 'your', 'our', 'about', 'how', 'what', 'why', 'page', 'home', 'latest'}
        }
    for page in pages:
        page_terms = topic_terms(page.get('draft', {}).get('focus_keyword'))
        related = []
        for target in pages:
            if target['url'] == page['url']:
                continue
            target_terms = topic_terms(target.get('draft', {}).get('focus_keyword'))
            overlap = page_terms.intersection(target_terms)
            if not overlap:
                continue
            existing = target['url'] in set(page.get('internal_urls') or [])
            related.append({
                'target_url': target['url'],
                'anchor_text': target.get('draft', {}).get('focus_keyword') or target.get('title') or target['url'],
                'relationship': 'Related topic: ' + ', '.join(sorted(overlap)[:4]),
                'existing_link': existing,
                'relevance_terms': len(overlap)
            })
        related.sort(key=lambda item: (not item['existing_link'], -item['relevance_terms'], item['target_url']))
        page['draft']['recommended']['internal_link_suggestions'] = related[:5]

    # Mark repeated current titles/descriptions so duplicates are not overlooked.
    title_counts = Counter(item['title'].strip().casefold() for item in pages if item['title'].strip())
    description_counts = Counter(item['description'].strip().casefold() for item in pages if item['description'].strip())
    for item in pages:
        if item['title'].strip() and title_counts[item['title'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current title is duplicated across analyzed pages; create a distinct title.')
        if item['description'].strip() and description_counts[item['description'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current meta description is duplicated across analyzed pages; write a unique description.')
        if item['draft']['recommended']['title'].strip().casefold() == item['title'].strip().casefold() and item['draft']['issues']:
            # Keep an existing good title when no title rewrite is needed; issues explain remaining work.
            pass

    if not pages:
        details = failed_pages[:5]
        raise HTTPException(502, 'No pages could be analyzed. The site may block automated requests or return JavaScript-only pages. Details: ' + json.dumps(details, ensure_ascii=False))
    discovered_count = len(seen)
    limit_reached = len(pages) + len(failed_pages) >= max_pages and bool(queued)
    return {
        'ok': True,
        'site': origin,
        'root_host': root_host,
        'keyword_target': {'country': country, 'language': language},
        'summary': {
            'pages_analyzed': len(pages),
            'pages_discovered': discovered_count,
            'failed_pages': len(failed_pages),
            'pages_with_issues': sum(1 for item in pages if item['draft']['issues']),
            'pages_with_missing_title': sum(1 for item in pages if not item['title']),
            'pages_with_missing_description': sum(1 for item in pages if not item['description']),
            'pages_missing_h1': sum(1 for item in pages if not item.get('h1')),
            'pages_missing_alt': sum(1 for item in pages if int(item.get('images_missing_alt') or 0) > 0),
            'duplicate_titles': sum(1 for count in title_counts.values() if count > 1),
            'duplicate_descriptions': sum(1 for count in description_counts.values() if count > 1),
            'average_seo_score': round(sum(float(item.get('score') or 0) for item in pages) / len(pages), 1) if pages else 0,
            'google_keyword_suggestions': sum(len((item.get('draft', {}).get('keyword_research') or {}).get('suggestions') or []) for item in pages)
        },
        'crawl': {
            'page_limit': max_pages,
            'limit_reached': limit_reached,
            'sitemap_pages_found': len(sitemap_pages),
            'sitemaps_checked': sitemap_checks,
            'robots_txt_status': robots_status,
            'queued_not_yet_analyzed': len(queued),
            'coverage_note': (
                f'Analyzed {len(pages)} accessible HTML pages from sitemap and same-host links. '
                + (f'The {max_pages}-page limit was reached; {len(queued)} discovered URLs remain in the crawl queue.' if limit_reached else 'The discovered sitemap and link queue was exhausted.')
                + ' URLs requiring JavaScript rendering, blocked pages, query-string variants and pages absent from sitemaps or fetched links may not be included.'
            )
        },
        'pages': pages,
        'failed_pages': failed_pages
    }

def _calculate_audit_score(checks):
    """Normalize earned points over checks that genuinely apply to this page."""
    applicable = [item for item in checks if item.get('applicable', True)]
    available = sum(int(item.get('max_points') or 0) for item in applicable)
    earned = sum(int(item.get('points') or 0) for item in applicable)
    score = round((earned / available) * 100) if available else 0
    return score, earned, available, len(applicable)


def fetch(url, include_sitewide=True):
    url = (url or '').strip()
    if not url:
        raise ValueError('Enter a website URL.')
    if not re.match(r'^https?://', url, flags=re.I):
        url = 'https://' + url
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL.')
    validate_public_host(parsed.hostname)

    req = Request(url, headers={
        'User-Agent': 'SEOMasterProBot/1.1 (+technical SEO audit)',
        'Accept': 'text/html,application/xhtml+xml'
    })
    try:
        response = SAFE_OPENER.open(req, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read(2000000)
        final = response.geturl()
        status = getattr(response, 'status', None) or response.getcode()
        headers = response.headers
        ctype = headers.get('Content-Type', '')
        x_robots = headers.get('X-Robots-Tag', '') or ''

    if 'html' not in ctype.lower():
        raise ValueError(f'The URL returned HTTP {status} with Content-Type "{ctype or "unknown"}", not an HTML document.')

    parser = PageParser()
    parser.feed(raw.decode('utf-8', 'replace'))
    parser.close()

    title = ' '.join(parser.title_parts).strip()
    desc = parser.meta.get('description', '').strip()
    h1 = parser.headings[1]
    h2 = parser.headings[2]
    h3 = parser.headings[3]
    visible_text = ' '.join(parser.text)
    words = re.findall(r"[\w'-]+", visible_text)
    response_headers_robots = str(x_robots)
    robots_directives = ' '.join([
        parser.meta.get('robots', ''),
        parser.meta.get('googlebot', ''),
        response_headers_robots
    ]).lower()
    # "none" is a robots directive equivalent to "noindex, nofollow".
    robot_tokens = set(re.findall(r'[a-z_-]+', robots_directives))
    noindex = 'noindex' in robot_tokens or 'none' in robot_tokens
    nofollow = 'nofollow' in robot_tokens or 'none' in robot_tokens

    canonical_values = parser.canonical_hrefs
    canonical = urljoin(final, canonical_values[0]) if canonical_values else ''
    canonical_valid = True
    if canonical:
        canonical_parsed = urlparse(canonical)
        canonical_valid = canonical_parsed.scheme in ('http', 'https') and bool(canonical_parsed.hostname)

    final_host = (urlparse(final).hostname or '').lower()
    internal_links = 0
    external_links = 0
    internal_urls = []
    internal_seen = set()
    for href in parser.link_hrefs:
        target = urlparse(urljoin(final, href))
        if target.scheme in ('http', 'https') and target.hostname:
            if target.hostname.lower().removeprefix('www.') == final_host.lower().removeprefix('www.'):
                internal_links += 1
                normalized = target._replace(fragment='').geturl()
                if normalized not in internal_seen and len(internal_urls) < 300:
                    internal_seen.add(normalized)
                    internal_urls.append(normalized)
            else:
                external_links += 1

    viewport = parser.meta.get('viewport', '')
    viewport_mobile = bool(re.search(r'width\s*=\s*device-width', viewport, flags=re.I))
    lang = str(parser.html_attrs.get('lang') or '').strip()
    title_length = len(title)
    desc_length = len(desc)

    checks = []
    def add_check(name, passed, weight, evidence, advice, category, applicable=True):
        passed = bool(passed) if applicable else None
        checks.append({
            'name': name,
            'status': ('pass' if passed else 'warning') if applicable else 'not_applicable',
            'passed': passed,
            'applicable': bool(applicable),
            'points': weight if applicable and passed else 0,
            'max_points': weight,
            'evidence': str(evidence),
            'advice': advice if applicable and not passed else '',
            'category': category
        })

    # The 100-point framework is an internal diagnostic, not a Google score.
    # Optional checks are excluded from the denominator when they do not apply.
    add_check('HTTP response', 200 <= int(status) < 300, 15,
        f'HTTP {status}', 'The page should return a successful 2xx response to visitors and crawlers.', 'Crawlability')
    add_check('Indexing directive', not noindex, 15,
        ('No noindex directive found in returned HTML or X-Robots-Tag.' if not noindex else 'A noindex directive was found in robots meta or X-Robots-Tag.'),
        'Remove noindex only when this page is intended to appear in search results. Also review robots.txt and Search Console.', 'Indexability')
    add_check('HTTPS', urlparse(final).scheme.lower() == 'https', 10,
        f'Final URL: {final}', 'Serve the public page over HTTPS and redirect HTTP URLs to HTTPS.', 'Security')
    add_check('Mobile viewport', viewport_mobile, 10,
        (f'Viewport meta: {viewport}' if viewport else 'No viewport meta tag was found.'),
        'Add a viewport meta tag such as width=device-width, initial-scale=1.', 'Mobile')
    add_check('HTML title element', bool(title), 10,
        (f'Title element found ({title_length} characters): {title}' if title else 'No non-empty title element was found.'),
        'Add one descriptive title that clearly identifies this page.', 'Search appearance')
    add_check('Title length guidance', 15 <= title_length <= 60, 5,
        (f'{title_length} characters; the tool uses 15–60 characters as a practical review range.' if title else 'Not scored because no title was found.'),
        'Review whether the title is specific and concise. The 15–60 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(title))
    add_check('Meta description', bool(desc), 5,
        (f'Meta description found ({desc_length} characters): {desc}' if desc else 'No meta description was found.'),
        'Add a unique, accurate summary of the page. Search engines may choose a different snippet.', 'Search appearance')
    add_check('Meta description length guidance', 70 <= desc_length <= 160, 5,
        (f'{desc_length} characters; the tool uses 70–160 characters as a practical review range.' if desc else 'Not scored because no meta description was found.'),
        'Review whether the description summarizes the page clearly. The 70–160 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(desc))
    add_check('Primary H1 heading', len(h1) >= 1, 10,
        (f'{len(h1)} H1 heading(s) found: ' + ' | '.join(h1[:3])) if h1 else 'No H1 heading text was found in returned HTML.',
        'Add a clear main heading that describes the page. Multiple H1 elements are not automatically treated as an SEO error.', 'Content structure')
    add_check('HTML language', bool(lang), 5,
        (f'<html lang="{lang}">' if lang else 'The root html element has no lang attribute.'),
        'Set the correct language code on the root html element, for example lang="en" or lang="te".', 'Accessibility')
    add_check('Image alt coverage', parser.images_missing_alt == 0, 5,
        f'{parser.images} image(s) found; {parser.images_missing_alt} without an alt attribute; {parser.images_empty_alt} with an empty alt attribute.',
        'Add descriptive alt text to informative images. Keep alt="" for decorative images; an empty alt is not automatically an error.',
        'Accessibility', applicable=parser.images > 0)
    add_check('Canonical URL', canonical_valid, 5,
        (f'Canonical URL resolves to: {canonical}' if canonical else 'No canonical URL declared. This is optional for pages without duplicate or near-duplicate URLs.'),
        'Check that the canonical declaration resolves to the intended public URL.',
        'Indexability', applicable=bool(canonical))
    score, score_earned, score_available, scored_check_count = _calculate_audit_score(checks)
    not_applicable_check_count = len(checks) - scored_check_count

    observations = []
    if len(h1) > 1:
        observations.append({'name': 'Multiple H1 headings', 'status': 'info',
            'evidence': f'{len(h1)} H1 headings found: ' + ' | '.join(h1[:10]),
            'advice': 'Review the heading hierarchy for clarity. Multiple H1 elements are not automatically a Google penalty.'})
    if parser.title_count > 1:
        observations.append({'name': 'Multiple title elements', 'status': 'warning',
            'evidence': f'{parser.title_count} title elements were found.',
            'advice': 'Keep one clear title element in the document head.'})
    if canonical:
        observations.append({'name': 'Canonical URL', 'status': 'pass' if canonical_valid else 'warning',
            'evidence': canonical,
            'advice': '' if canonical_valid else 'The canonical URL could not be parsed as an absolute HTTP or HTTPS URL.'})
        if len(canonical_values) > 1:
            observations.append({'name': 'Multiple canonical declarations', 'status': 'warning',
                'evidence': f'{len(canonical_values)} canonical link elements were found.',
                'advice': 'Keep one canonical declaration unless you have a deliberate, tested reason otherwise.'})
    else:
        observations.append({'name': 'Canonical URL', 'status': 'info',
            'evidence': 'No canonical link element found.',
            'advice': 'A canonical tag is useful when duplicate or very similar URLs exist; it is not mandatory on every page.'})
    if title_length > 70:
        observations.append({'name': 'Long title text', 'status': 'info',
            'evidence': f'{title_length} characters.',
            'advice': 'Review whether the title is concise and specific. Google does not enforce a fixed character limit.'})
    if parser.meta_counts.get('description', 0) > 1:
        observations.append({'name': 'Multiple meta descriptions', 'status': 'warning',
            'evidence': f'{parser.meta_counts["description"]} description tags found.',
            'advice': 'Keep one accurate meta description for this page.'})
    observations.append({'name': 'Visible text length', 'status': 'info',
        'evidence': f'{len(words)} words were extracted from returned HTML.',
        'advice': 'There is no Google-recommended minimum word count. Review whether the content fully serves the visitor’s purpose.'})
    observations.append({'name': 'Heading outline', 'status': 'info',
        'evidence': f'H1: {len(h1)} · H2: {len(h2)} · H3: {len(h3)}',
        'advice': 'Use headings to organize the page for readers. The number of headings is not itself a ranking score.'})
    observations.append({'name': 'Links', 'status': 'info',
        'evidence': f'{len(parser.link_hrefs)} links with href attributes; {internal_links} internal and {external_links} external HTTP(S) links.',
        'advice': 'Check important internal links manually. This audit does not crawl every destination or evaluate anchor-text quality.'})

    valid_jsonld, invalid_jsonld, schema_types = _jsonld_summary(parser.jsonld_blocks)
    observations.append({
        'name': 'JSON-LD structured data syntax',
        'status': 'info' if not parser.jsonld_blocks else ('pass' if invalid_jsonld == 0 else 'warning'),
        'evidence': (f'{valid_jsonld} valid JSON-LD block(s), {invalid_jsonld} invalid block(s). Types: {", ".join(schema_types) if schema_types else "none detected"}.' if parser.jsonld_blocks else 'No application/ld+json block found in returned HTML.'),
        'advice': 'This checks JSON syntax only, not full Schema.org correctness or rich-result eligibility. Structured data is optional; validate supported markup with Google’s Rich Results Test.'
    })

    robots_result, sitemap_results = _robots_sitemap_info(final) if include_sitewide else ({'status': None, 'url': ''}, [])
    observations.append({
        'name': 'robots.txt',
        'status': 'info',
        'evidence': (f'Found at {robots_result.get("url")}.' if robots_result.get('status') == 200 else
            f'HTTP {robots_result.get("status") or "unavailable"}; this audit could not confirm a robots.txt response.'),
        'advice': 'Review robots.txt rules in Search Console if important pages are not being crawled. This basic check does not fully simulate Googlebot rule matching.'
    })
    for item in sitemap_results:
        observations.append({
            'name': 'XML sitemap',
            'status': 'info',
            'evidence': f'{item.get("kind")}: {item.get("url")} · HTTP {item.get("status")}' +
                (f' · {item.get("entries")} <loc> entries' if item.get('entries') is not None else ''),
            'advice': item.get('note') or 'A sitemap can help search engines discover canonical URLs; it does not guarantee indexing.'
        })

    return {
        'url': final, 'status': status, 'content_type': ctype,
        'score': score, 'score_label': 'On-page technical audit score',
        'score_earned': score_earned, 'score_available': score_available,
        'score_scored_checks': scored_check_count,
        'score_not_applicable_checks': not_applicable_check_count,
        'score_note': 'A 0–100 internal diagnostic normalized over applicable checks. No-image and optional canonical checks are not treated as automatic passes or failures. Title and description length ranges are heuristics, not Google limits. This is not a Google score or ranking prediction.',
        'checks': checks, 'observations': observations,
        'title': title, 'title_length': title_length, 'title_count': parser.title_count,
        'description': desc, 'description_length': desc_length,
        'meta_keywords': parser.meta.get('keywords', ''),
        'social_meta': parser.social_meta,
        'h1': h1, 'h2': h2[:50], 'h3': h3[:50],
        'word_count': len(words), 'content_excerpt': visible_text[:2400], 'internal_urls': internal_urls,
        'images': parser.images, 'image_items': parser.image_items[:100],
        'images_missing_alt': parser.images_missing_alt,
        'images_empty_alt': parser.images_empty_alt,
        'links': len(parser.link_hrefs), 'internal_links': internal_links, 'external_links': external_links,
        'canonical': canonical, 'robots_meta': parser.meta.get('robots', ''),
        'googlebot_meta': parser.meta.get('googlebot', ''), 'x_robots_tag': response_headers_robots,
        'noindex': noindex, 'nofollow': nofollow, 'viewport': viewport, 'language': lang,
        'hreflang_count': len(parser.hreflang),
        'jsonld_valid_blocks': valid_jsonld, 'jsonld_invalid_blocks': invalid_jsonld,
        'schema_types': schema_types, 'robots_txt_status': robots_result.get('status'),
        'sitemaps': sitemap_results,
        'audit_scope': 'The audit reads the HTML returned by the server. It does not execute JavaScript, crawl the whole site, test Core Web Vitals, verify Google indexing, or judge the factual usefulness of the content.',
        'limitations': [
            'JavaScript-rendered content may not appear in the HTML snapshot read by this audit.',
            'The checklist score is an internal diagnostic, not a Google ranking score.',
            'Use Search Console URL Inspection for Google’s live crawl/indexing view and PageSpeed Insights for performance/Core Web Vitals.'
        ]
    }


@app.api_route('/', methods=['GET','HEAD'], response_class=HTMLResponse)
def home(): return (BASE/'index.html').read_text(encoding='utf-8')
_TRAFFIC_TEST_CALLS = []
_TRAFFIC_TEST_MAX_PER_MINUTE = 20
_TRAFFIC_TEST_MAX_PER_DAY = 200

@app.get('/api/traffic-test/check')
def traffic_test_check(url: str, request: FastAPIRequest):
    """Perform one bounded HEAD availability check; never load page content or run browser scripts."""
    raw = (url or '').strip()
    if len(raw) > 2048:
        raise HTTPException(400, 'The website URL is too long.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    now = datetime.now(timezone.utc)
    minute_ago = now.timestamp() - 60
    day_key = now.date().isoformat()
    global _TRAFFIC_TEST_CALLS
    _TRAFFIC_TEST_CALLS = [stamp for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago - 86400]
    calls_last_minute = sum(1 for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago)
    if calls_last_minute >= _TRAFFIC_TEST_MAX_PER_MINUTE:
        raise HTTPException(429, 'The shared website-monitoring limit has been reached. Try again later.')
    calls_today = sum(1 for stamp in _TRAFFIC_TEST_CALLS if datetime.fromtimestamp(stamp, timezone.utc).date().isoformat() == day_key)
    if calls_today >= _TRAFFIC_TEST_MAX_PER_DAY:
        raise HTTPException(429, 'The shared daily website-monitoring limit has been reached.')
    _TRAFFIC_TEST_CALLS.append(now.timestamp())
    probe_url = candidate.split('#', 1)[0]
    started = datetime.now(timezone.utc).timestamp()
    req = Request(probe_url, headers={
        'User-Agent': 'SEO-Master-Pro-Monitor/1.0 (+single HEAD availability check)',
        'Accept': '*/*'
    }, method='HEAD')
    try:
        try:
            response = SAFE_OPENER.open(req, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            status = getattr(response, 'status', None) or response.getcode()
            final_url = response.geturl()
    except (URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, 'reason', None)
        message = str(reason or exc)[:180]
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': 'Could not reach the website: ' + message,
            'method': 'HEAD'
        }
    except Exception as exc:
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': str(exc)[:180], 'method': 'HEAD'
        }
    latency = round((datetime.now(timezone.utc).timestamp() - started) * 1000)
    passed = 200 <= int(status) < 400
    return {
        'ok': passed, 'url': probe_url, 'final_url': final_url,
        'status': int(status), 'latency_ms': latency,
        'message': 'Website responded to a HEAD request.' if passed else 'Website returned an HTTP error or unavailable status.',
        'method': 'HEAD'
    }


@app.api_route('/api/health', methods=['GET','HEAD'])
def health():
    return {'ok': True, 'product': 'SEO Master Pro', 'version': '1.0.0', 'render_commit': os.environ.get('RENDER_GIT_COMMIT', 'unknown')}

@app.api_route('/healthz', methods=['GET','HEAD'])
def healthz():
    return health()

def _wordpress_publisher_config():
    site = (os.environ.get('WP_PUBLISH_SITE_URL') or '').strip()
    username = (os.environ.get('WP_PUBLISH_USERNAME') or '').strip()
    app_password = (os.environ.get('WP_PUBLISH_APP_PASSWORD') or '').strip()
    if not site or not username or not app_password:
        raise HTTPException(
            503,
            'WordPress publishing is not configured. In Render → seo-master-pro → Environment, add WP_PUBLISH_SITE_URL, WP_PUBLISH_USERNAME and WP_PUBLISH_APP_PASSWORD for a WordPress website you own or are authorized to publish on. Then redeploy.'
        )
    try:
        base_url, _ = _link_campaign_url(site)
    except ValueError as exc:
        raise HTTPException(503, 'The configured WordPress publisher URL is invalid: ' + str(exc))
    parsed = urlparse(base_url)
    if parsed.scheme != 'https':
        raise HTTPException(503, 'The WordPress publishing connection must use HTTPS.')
    return base_url.rstrip('/') + '/', username, app_password

@app.post('/api/backlink-campaigns/{campaign_id}/wordpress-draft')
def create_wordpress_backlink_draft(campaign_id: int, data: dict, request: FastAPIRequest):
    expected_key = (os.environ.get('WP_PUBLISH_API_KEY') or '').strip()
    supplied_key = (request.headers.get('x-publisher-key') or '').strip()
    if not expected_key:
        raise HTTPException(
            503,
            'WordPress draft publishing is not enabled. Add WP_PUBLISH_API_KEY in Render Environment before using this feature.'
        )
    if not supplied_key or not __import__('hmac').compare_digest(supplied_key, expected_key):
        raise HTTPException(401, 'Publisher access key is missing or incorrect.')

    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')

    title = str(data.get('title') or '').strip()
    body = str(data.get('body') or '').strip()
    anchor = str(data.get('anchor_text') or campaign['site_domain']).strip()
    target_value = str(data.get('target_url') or campaign['website_url']).strip()
    if not title or len(title) > 180:
        raise HTTPException(400, 'Enter an article title of 1–180 characters.')
    if len(body) < 120 or len(body) > 20000:
        raise HTTPException(400, 'Article content must be between 120 and 20,000 characters.')
    if not anchor or len(anchor) > 180:
        raise HTTPException(400, 'Enter anchor text of 1–180 characters.')
    try:
        target_url, target_domain = _link_campaign_url(target_value)
    except ValueError as exc:
        raise HTTPException(400, 'Target page: ' + str(exc))
    if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
        raise HTTPException(400, 'The backlink target must belong to the website in this campaign.')

    publisher_url, username, app_password = _wordpress_publisher_config()
    # The editor receives plain text, converted safely to paragraphs. The outbound
    # backlink is always qualified as nofollow+sponsored to avoid passing ranking credit.
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n+', body) if part.strip()]
    safe_content = ''.join('<p>' + __import__('html').escape(part).replace('\n', '<br>') + '</p>' for part in paragraphs)
    safe_anchor = __import__('html').escape(anchor)
    safe_target = __import__('html').escape(target_url, quote=True)
    safe_content += (
        '<p>Related resource: <a href="' + safe_target +
        '" rel="nofollow sponsored">' + safe_anchor + '</a></p>'
    )
    api_url = urljoin(publisher_url, 'wp-json/wp/v2/posts')
    token = base64.b64encode((username + ':' + app_password.replace(' ', '')).encode('utf-8')).decode('ascii')
    payload = json.dumps({
        'title': title,
        'content': safe_content,
        'status': 'draft'
    }).encode('utf-8')
    req = Request(api_url, data=payload, method='POST', headers={
        'Authorization': 'Basic ' + token,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SEO-Master-Pro/1.0 (authorized WordPress draft publisher)'
    })
    try:
        with SAFE_OPENER.open(req, timeout=20) as response:
            response_data = json.loads(response.read(1_000_000).decode('utf-8'))
            http_status = response.getcode()
    except HTTPError as exc:
        try:
            error_data = json.loads(exc.read(500_000).decode('utf-8'))
            reason = error_data.get('message') or error_data.get('code') or str(exc)
        except Exception:
            reason = str(exc)
        raise HTTPException(502, 'WordPress rejected the draft request: ' + str(reason)[:300])
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not connect to the configured WordPress publisher. Check its URL and REST API availability.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'WordPress returned an unreadable response.')
    post_id = response_data.get('id')
    edit_url = publisher_url + 'wp-admin/post.php?post=' + str(post_id) + '&action=edit' if post_id else ''
    return {
        'ok': True,
        'post_id': post_id,
        'status': response_data.get('status') or 'draft',
        'link': response_data.get('link'),
        'edit_url': edit_url,
        'publisher': publisher_url.rstrip('/'),
        'http_status': http_status,
        'link_rel': 'nofollow sponsored',
        'message': 'Draft created in your configured WordPress publisher. Review it in WordPress before publishing.'
    }


_LINK_OPPORTUNITY_TYPES = {
    'Guest post', 'Resource page', 'Business listing', 'Industry association',
    'Partner / supplier', 'Community resource', 'Expert roundup', 'Other'
}
_LINK_OPPORTUNITY_STATUSES = {
    'To review', 'Contacted', 'Submitted', 'Approved', 'Published',
    'Rejected', 'No response'
}

def _link_campaign_url(value):
    raw = str(value or '').strip()
    if not raw or len(raw) > 2048:
        raise ValueError('Enter a valid public website URL.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise ValueError('Only standard HTTP/HTTPS ports are supported.')
    validate_public_host(parsed.hostname)
    host = parsed.hostname.lower().rstrip('.')
    domain = host[4:] if host.startswith('www.') else host
    clean_url = parsed._replace(fragment='').geturl()
    return clean_url, domain

def _link_campaign_payload(row):
    result = dict(row)
    result['opportunities'] = int(result.get('opportunities') or 0)
    result['published_count'] = int(result.get('published_count') or 0)
    result['referral_visits'] = int(result.get('referral_visits') or 0)
    return result

@app.post('/api/backlink-campaigns')
def create_link_campaign(data: dict):
    try:
        website_url, domain = _link_campaign_url(data.get('website_url'))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    campaign_name = str(data.get('campaign_name') or '').strip()[:120]
    niche = str(data.get('niche') or '').strip()[:120]
    country = str(data.get('country') or 'Any').strip()[:80]
    if not campaign_name:
        raise HTTPException(400, 'Enter a campaign name.')
    if not niche:
        niche = domain
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c = db()
    cur = c.execute(
        '''INSERT INTO backlink_campaigns
           (website_url,site_domain,campaign_name,niche,country,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?)''',
        (website_url, domain, campaign_name, niche, country, now, now)
    )
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (ident,)).fetchone()
    c.close()
    result = dict(row)
    result.update({'opportunities': 0, 'published_count': 0, 'referral_visits': 0})
    return result

@app.get('/api/backlink-campaigns')
def list_link_campaigns():
    c = db()
    rows = c.execute('''
        SELECT b.*,
          COUNT(o.id) AS opportunities,
          SUM(CASE WHEN o.status='Published' THEN 1 ELSE 0 END) AS published_count,
          SUM(CASE WHEN o.status='Published' THEN o.referral_visits ELSE 0 END) AS referral_visits
        FROM backlink_campaigns b
        LEFT JOIN backlink_opportunities o ON o.campaign_id=b.id
        GROUP BY b.id
        ORDER BY b.id DESC
        LIMIT 200
    ''').fetchall()
    c.close()
    return [_link_campaign_payload(row) for row in rows]

@app.get('/api/backlink-campaigns/{campaign_id}/opportunities')
def list_link_opportunities(campaign_id: int):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    rows = c.execute(
        'SELECT * FROM backlink_opportunities WHERE campaign_id=? ORDER BY id DESC LIMIT 500',
        (campaign_id,)
    ).fetchall()
    c.close()
    return [dict(row) for row in rows]

@app.post('/api/backlink-campaigns/{campaign_id}/opportunities')
def create_link_opportunity(campaign_id: int, data: dict):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    try:
        prospect_url, prospect_domain = _link_campaign_url(data.get('prospect_url'))
    except ValueError as exc:
        c.close()
        raise HTTPException(400, 'Prospect website: ' + str(exc))
    opportunity_type = str(data.get('opportunity_type') or 'Other').strip()
    if opportunity_type not in _LINK_OPPORTUNITY_TYPES:
        c.close()
        raise HTTPException(400, 'Choose a supported opportunity type.')
    prospect_name = str(data.get('prospect_name') or prospect_domain).strip()[:160]
    contact_email = str(data.get('contact_email') or '').strip()[:254]
    if contact_email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', contact_email):
        c.close()
        raise HTTPException(400, 'Enter a valid contact email address.')
    anchor_text = str(data.get('anchor_text') or '').strip()[:180]
    target_url = str(data.get('target_url') or campaign['website_url']).strip()
    if target_url:
        try:
            target_url, target_domain = _link_campaign_url(target_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Target page: ' + str(exc))
        if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
            c.close()
            raise HTTPException(400, 'The target page must belong to the website in this campaign.')
    notes = str(data.get('notes') or '').strip()[:2000]
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        cur = c.execute(
            '''INSERT INTO backlink_opportunities
               (campaign_id,prospect_name,prospect_url,opportunity_type,status,contact_email,
                anchor_text,target_url,notes,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (campaign_id, prospect_name, prospect_url, opportunity_type, 'To review',
             contact_email, anchor_text, target_url, notes, now, now)
        )
    except sqlite3.IntegrityError:
        c.close()
        raise HTTPException(409, 'This prospect URL is already saved in this campaign.')
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_opportunities WHERE id=?', (ident,)).fetchone()
    c.close()
    return dict(row)

@app.put('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def update_link_opportunity(campaign_id: int, opportunity_id: int, data: dict):
    c = db()
    row = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    if not row:
        c.close()
        raise HTTPException(404, 'Backlink opportunity not found.')
    status = str(data.get('status', row['status'])).strip()
    if status not in _LINK_OPPORTUNITY_STATUSES:
        c.close()
        raise HTTPException(400, 'Choose a valid opportunity status.')
    published_url = str(data.get('published_url', row['published_url']) or '').strip()
    if published_url:
        try:
            published_url, _ = _link_campaign_url(published_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Published link: ' + str(exc))
    try:
        referral_visits = int(data.get('referral_visits', row['referral_visits']) or 0)
    except (TypeError, ValueError):
        c.close()
        raise HTTPException(400, 'Referral visits must be a whole number.')
    if referral_visits < 0 or referral_visits > 10000000:
        c.close()
        raise HTTPException(400, 'Referral visits must be between 0 and 10,000,000.')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c.execute(
        '''UPDATE backlink_opportunities
           SET status=?,published_url=?,referral_visits=?,updated_at=?
           WHERE id=? AND campaign_id=?''',
        (status, published_url, referral_visits, now, opportunity_id, campaign_id)
    )
    c.commit()
    updated = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    c.close()
    return dict(updated)

@app.delete('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def delete_link_opportunity(campaign_id: int, opportunity_id: int):
    c = db()
    cur = c.execute(
        'DELETE FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    )
    c.commit()
    c.close()
    if cur.rowcount == 0:
        raise HTTPException(404, 'Backlink opportunity not found.')
    return {'deleted': True}

_KEYWORD_STOP_WORDS = {
    'a', 'an', 'and', 'are', 'as', 'at', 'by', 'for', 'from', 'in', 'is',
    'it', 'of', 'on', 'or', 'the', 'to', 'with'
}

_KEYWORD_SEED_TYPO_FIXES = {
    'inetriors': 'interiors'
}

def _keyword_correct_seed_phrase(value):
    """Correct known frequent transposition typos before querying autocomplete."""
    return re.sub(
        r'[a-z0-9]+',
        lambda match: _KEYWORD_SEED_TYPO_FIXES.get(match.group(0).lower(), match.group(0)),
        str(value or ''),
        flags=re.I
    )

def _keyword_core_tokens(value):
    return [token for token in re.findall(r'[a-z0-9]+', str(value or '').lower())
            if token not in _KEYWORD_STOP_WORDS]

def _keyword_token_roots(token):
    roots={token}
    if len(token)>4 and token.endswith('ies'):
        roots.add(token[:-3]+'y')
    if len(token)>3 and token.endswith('s'):
        roots.add(token[:-1])
    if len(token)>5 and token.endswith('es'):
        roots.add(token[:-2])
    return roots

def _keyword_typo_distance_one(left, right):
    """Allow one clear typo, including an adjacent transposition, in long seed words."""
    left=str(left or '').lower()
    right=str(right or '').lower()
    if left == right or min(len(left),len(right)) < 6 or abs(len(left)-len(right)) > 1:
        return False
    if len(left) == len(right):
        mismatch=[i for i,(a,b) in enumerate(zip(left,right)) if a != b]
        if len(mismatch) == 1:
            return True
        if len(mismatch) == 2:
            i,j=mismatch
            return j == i+1 and left[i] == right[j] and left[j] == right[i]
        return False
    short,long=(left,right) if len(left)<len(right) else (right,left)
    i=j=0
    edits=0
    while i<len(short) and j<len(long):
        if short[i] == long[j]:
            i+=1
            j+=1
        else:
            edits+=1
            j+=1
            if edits>1:
                return False
    return True


def _keyword_token_match(seed_token, candidate_tokens):
    seed_roots=_keyword_token_roots(seed_token)
    for token in candidate_tokens:
        if seed_roots.intersection(_keyword_token_roots(token)):
            return True, None
    for token in candidate_tokens:
        if _keyword_typo_distance_one(seed_token, token):
            return True, token
    return False, None


def _keyword_token_matches(seed_token, candidate_tokens):
    return _keyword_token_match(seed_token, candidate_tokens)[0]

@app.get('/api/keywords')
def keywords(q:str, country:str='in', language:str='en', limit:int=80, batch:int=0):
    q=re.sub(r'\s+', ' ', str(q or '')).strip()
    original_q=q
    q=_keyword_correct_seed_phrase(q)
    initial_correction=q if q.casefold()!=original_q.casefold() else None
    if len(q)<2:
        raise HTTPException(400,'Enter at least 2 characters.')
    limit=max(1,min(limit,150))
    batch=max(0,min(int(batch or 0),25))
    country=re.sub('[^a-z]','',country.lower())[:2] or 'in'
    language=re.sub('[^a-z-]','',language.lower())[:8] or 'en'

    seed_tokens=_keyword_core_tokens(q)
    if not seed_tokens:
        seed_tokens=re.findall(r'[a-z0-9]+',q.lower())
    if len(seed_tokens)>8:
        seed_tokens=seed_tokens[:8]

    # Each batch uses a different set of autocomplete probes. The seed phrase
    # remains in every probe, and results are filtered against its core terms.
    if batch == 0:
        suffixes=list('abcdefghijklmnopqrstuvwxyz')
        queries=[q] + [q+' '+letter for letter in suffixes] + [
            q+' in '+('india' if country=='in' else country),
            q+' near me', q+' for beginners', q+' price', q+' course'
        ]
    else:
        # Each click explores a different useful search-intent expansion,
        # rather than generating artificial letter-only phrases.
        modifiers=['for','in','with','best','price','free','tools','jobs',
                   'course','examples','services','benefits','training',
                   'salary','reviews','online','near me','how to']
        modifier=modifiers[(batch-1)%len(modifiers)]
        queries=[q+' '+modifier+' '+letter for letter in 'abcdefghijklmnopqrstuvwxyz']

    def suggest(term):
        try:
            u=f'https://suggestqueries.google.com/complete/search?client=firefox&hl={quote(language)}&gl={quote(country)}&q={quote(term)}'
            req=Request(u,headers={'User-Agent':'Mozilla/5.0','Accept':'application/json'})
            with urlopen(req,timeout=4) as response:
                data=json.loads(response.read().decode('utf-8','replace'))
            return [str(value).strip() for value in (data[1] if isinstance(data,list) and len(data)>1 else [])
                    if value and str(value).strip()]
        except Exception:
            return []

    collected=[]
    seen=set()
    typo_corrections={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for suggestions in pool.map(suggest,queries):
            for candidate in suggestions:
                key=re.sub(r'\s+',' ',candidate).strip()
                folded=key.casefold()
                if not key or folded==q.casefold() or folded in seen:
                    continue
                candidate_tokens=_keyword_core_tokens(key)
                matches=[_keyword_token_match(token,candidate_tokens) for token in seed_tokens]
                if not all(match[0] for match in matches):
                    continue
                if len(key)>120 or len(candidate_tokens)<len(seed_tokens):
                    continue
                for seed_token,match in zip(seed_tokens,matches):
                    if match[1] and seed_token not in typo_corrections:
                        typo_corrections[seed_token]=match[1]
                seen.add(folded)
                collected.append(key)
                if len(collected)>=limit:
                    break
            if len(collected)>=limit:
                break

    corrected_query=re.sub(
        r'[A-Za-z0-9]+',
        lambda match: typo_corrections.get(match.group(0).lower(),match.group(0)),
        q
    )
    if corrected_query.casefold()==q.casefold():
        corrected_query=initial_correction

    rows=[]
    for candidate in collected:
        low=candidate.casefold()
        words=len(candidate.split())
        intent=('Informational' if any(term in low for term in
                ('how to','what is','why ','guide','meaning','tips','examples'))
                else ('Transactional' if any(term in low for term in
                ('buy','price','hire','service','order','near me','course','jobs'))
                else 'Commercial'))
        rows.append({
            'keyword':candidate,'words':words,'intent':intent,
            'source':'Google autocomplete','volume':None,'difficulty':None,'cpc':None,
            'volume_label':'Provider not connected','difficulty_label':'Provider not connected'
        })

    return {
        'query':q,'corrected_query':corrected_query,
        'country':country,'language':language,'batch':batch,
        'probe_count':len(queries),'count':len(rows),'keywords':rows,
        'notice':(
            'Suggestions are filtered to keep the main words from your search phrase. '
            'Generate more to fetch another suggestion batch. Monthly search volume and SEO difficulty '
            'need a keyword metrics provider; Google autocomplete does not supply those figures, so this tool does not invent them.'
        )
    }

@app.get('/api/audit')
def audit(url:str):
    try:return fetch(url)
    except Exception as e: raise HTTPException(400, str(e) if isinstance(e, ValueError) else 'Could not fetch this page. It may block automated requests or be temporarily unavailable.')


_COMPETITOR_COMPARE_CALLS = []
_COMPETITOR_COMPARE_PER_IP_PER_HOUR = 15


def _compare_public_page(url):
    """Fetch one page and turn ordinary fetch errors into a comparable result."""
    try:
        report = fetch(url)
        parsed = urlparse(report.get('url') or url)
        return {
            'ok': True,
            'url': report.get('url') or url,
            'domain': (parsed.hostname or '').lower().removeprefix('www.'),
            'score': report.get('score'),
            'score_label': report.get('score_label'),
            'status': report.get('status'),
            'report': report
        }
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Could not fetch this page. It may block automated requests or be temporarily unavailable.'
        )
        return {'ok': False, 'url': url, 'domain': (urlparse(url).hostname or '').lower().removeprefix('www.'), 'error': message}


def _competitor_compare_fields(report):
    """Comparable page facts; informational counts are not treated as ranking scores."""
    return [
        {'name': 'Page title', 'value': report.get('title') or 'Missing'},
        {'name': 'Title length', 'value': report.get('title_length', 0)},
        {'name': 'Title element count', 'value': report.get('title_count', 0)},
        {'name': 'Meta description', 'value': report.get('description') or 'Missing'},
        {'name': 'Meta description length', 'value': report.get('description_length', 0)},
        {'name': 'H1 headings', 'value': report.get('h1') or []},
        {'name': 'H2 headings', 'value': report.get('h2') or []},
        {'name': 'H3 headings', 'value': report.get('h3') or []},
        {'name': 'Visible words in returned HTML', 'value': report.get('word_count', 0)},
        {'name': 'Canonical URL', 'value': report.get('canonical') or 'Not set'},
        {'name': 'Mobile viewport', 'value': report.get('viewport') or 'Missing'},
        {'name': 'HTML language', 'value': report.get('language') or 'Missing'},
        {'name': 'Images', 'value': report.get('images', 0)},
        {'name': 'Images missing alt attribute', 'value': report.get('images_missing_alt', 0)},
        {'name': 'Links with href', 'value': report.get('links', 0)},
        {'name': 'Internal links', 'value': report.get('internal_links', 0)},
        {'name': 'External links', 'value': report.get('external_links', 0)},
        {'name': 'Hreflang declarations', 'value': report.get('hreflang_count', 0)},
        {'name': 'Valid JSON-LD blocks', 'value': report.get('jsonld_valid_blocks', 0)},
        {'name': 'Invalid JSON-LD blocks', 'value': report.get('jsonld_invalid_blocks', 0)},
        {'name': 'Detected schema types', 'value': report.get('schema_types') or []},
        {'name': 'robots.txt HTTP status', 'value': report.get('robots_txt_status')},
        {'name': 'Sitemap observations', 'value': [
            {
                'kind': item.get('kind'),
                'status': item.get('status'),
                'entries': item.get('entries'),
                'url': item.get('url')
            } for item in report.get('sitemaps') or []
        ]}
    ]


@app.get('/api/competitor-compare')
def competitor_compare(url: str, competitors: str, request: FastAPIRequest):
    """Compare one owned/reference page with up to five competitor pages using the same HTML audit."""
    own_url = (url or '').strip()
    if not own_url or len(own_url) > 2048:
        raise HTTPException(400, 'Enter your own public website page URL.')
    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor page URL.')
    if len(raw_competitors) > 5:
        raise HTTPException(400, 'Compare up to five competitor page URLs at a time.')

    # Normalize schemes and reject malformed URLs before launching network requests.
    def normalize_page_url(value):
        candidate = value if re.match(r'^https?://', value, flags=re.I) else 'https://' + value
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Enter a valid public HTTP or HTTPS page URL: ' + value)
        if parsed.port and parsed.port not in (80, 443):
            raise ValueError('Only standard HTTP/HTTPS ports are supported: ' + value)
        return parsed._replace(fragment='').geturl(), parsed.hostname.lower().removeprefix('www.')

    try:
        own_url, own_domain = normalize_page_url(own_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    competitor_urls, seen_domains = [], {own_domain}
    for raw in raw_competitors:
        if len(raw) > 2048:
            raise HTTPException(400, 'A competitor URL is too long.')
        try:
            candidate, domain = normalize_page_url(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if domain in seen_domains:
            continue
        seen_domains.add(domain)
        competitor_urls.append(candidate)
    if not competitor_urls:
        raise HTTPException(400, 'Enter competitor domains different from your own website.')

    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _COMPETITOR_COMPARE_CALLS
    _COMPETITOR_COMPARE_CALLS = [
        item for item in _COMPETITOR_COMPARE_CALLS
        if item['ts'] > now - 3600
    ]
    recent_ip = sum(1 for item in _COMPETITOR_COMPARE_CALLS if item['ip'] == ip)
    if recent_ip >= _COMPETITOR_COMPARE_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 15 competitor comparisons for the last 60 minutes. Please retry later.')
    _COMPETITOR_COMPARE_CALLS.append({'ts': now, 'ip': ip})

    # Fetch in parallel so a comparison does not wait for each site one by one.
    urls = [own_url] + competitor_urls
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(urls))) as pool:
        results = list(pool.map(_compare_public_page, urls))
    own = results[0]
    if not own.get('ok'):
        raise HTTPException(400, 'Could not analyze your page: ' + own.get('error', 'Unknown fetch error'))

    sites = [own] + results[1:]
    usable_competitors = [site for site in sites[1:] if site.get('ok')]
    if not usable_competitors:
        errors = [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:]
        ]
        raise HTTPException(502, 'None of the competitor pages could be analyzed. Check the URLs or try pages that allow public access. Details: ' + json.dumps(errors, ensure_ascii=False))

    own_report = own['report']
    own_checks = {item.get('name'): item for item in own_report.get('checks') or []}
    comparison_names = []
    comparison_category = {}
    for item in own_report.get('checks') or []:
        name = item.get('name')
        if name and name not in comparison_names:
            comparison_names.append(name)
            comparison_category[name] = item.get('category') or 'Other'
    for site in usable_competitors:
        for item in (site['report'].get('checks') or []):
            name = item.get('name')
            if name and name not in comparison_names:
                comparison_names.append(name)
                comparison_category[name] = item.get('category') or 'Other'

    check_comparison, gaps, competitor_passes = [], [], []
    for name in comparison_names:
        yours = own_checks.get(name)
        peer_items = []
        for site in usable_competitors:
            peer = next((item for item in site['report'].get('checks') or [] if item.get('name') == name), None)
            peer_items.append({
                'url': site['url'], 'domain': site['domain'],
                'status': (peer or {}).get('status', 'not_returned'),
                'applicable': (peer or {}).get('applicable'),
                'passed': (peer or {}).get('passed'),
                'evidence': (peer or {}).get('evidence', 'Not returned'),
                'advice': (peer or {}).get('advice', '')
            })
        competitor_winners = [item for item in peer_items if item['status'] == 'pass']
        your_status = (yours or {}).get('status', 'not_returned')
        row = {
            'name': name,
            'category': comparison_category.get(name, 'Other'),
            'yours': {
                'status': your_status,
                'applicable': (yours or {}).get('applicable'),
                'passed': (yours or {}).get('passed'),
                'evidence': (yours or {}).get('evidence', 'Not returned'),
                'advice': (yours or {}).get('advice', '')
            },
            'competitors': peer_items,
            'competitors_passed': len(competitor_winners),
            'gap': bool(competitor_winners) and your_status != 'pass',
            'optional_on_yours': your_status == 'not_applicable'
        }
        check_comparison.append(row)
        if row['gap']:
            gaps.append({
                'name': name,
                'category': row['category'],
                'your_status': your_status,
                'your_evidence': row['yours']['evidence'],
                'your_advice': row['yours']['advice'],
                'competitors_with_pass': [
                    {'domain': item['domain'], 'url': item['url'], 'evidence': item['evidence']}
                    for item in competitor_winners
                ],
                'note': ('Not applicable on your page, but present/passing on a competitor page; review whether it fits your page.' if row['optional_on_yours'] else 'One or more analyzed competitors pass this check while your page does not.')
            })
        elif competitor_winners and your_status == 'pass':
            competitor_passes.append(name)

    # Compare optional observations separately; absence is a review opportunity,
    # not a technical failure or a ranking guarantee.
    observation_names = []
    for item in own_report.get('observations') or []:
        if item.get('name') and item['name'] not in observation_names:
            observation_names.append(item['name'])
    for site in usable_competitors:
        for item in site['report'].get('observations') or []:
            if item.get('name') and item['name'] not in observation_names:
                observation_names.append(item['name'])
    optional_comparison = []
    for name in observation_names:
        own_item = next((item for item in own_report.get('observations') or [] if item.get('name') == name), None)
        peers = []
        for site in usable_competitors:
            item = next((x for x in site['report'].get('observations') or [] if x.get('name') == name), None)
            if item:
                peers.append({
                    'domain': site['domain'], 'url': site['url'],
                    'status': item.get('status', 'info'),
                    'evidence': item.get('evidence', ''),
                    'advice': item.get('advice', '')
                })
        optional_comparison.append({
            'name': name,
            'yours_present': bool(own_item),
            'your_evidence': (own_item or {}).get('evidence', 'Not observed on your page'),
            'competitors': peers,
            'competitor_only': bool(peers) and not own_item
        })

    # Content differences that can be acted on: competitor headings/schema types
    # absent from the reference page. Word counts are context only, not targets.
    own_h2 = set(str(x).strip().casefold() for x in own_report.get('h2') or [])
    own_h3 = set(str(x).strip().casefold() for x in own_report.get('h3') or [])
    own_schema = set(str(x).strip().casefold() for x in own_report.get('schema_types') or [])
    content_gaps = []
    for site in usable_competitors:
        report = site['report']
        headings = [
            {'level': 'H1', 'text': value}
            for value in report.get('h1') or []
            if str(value).strip().casefold() not in set(str(x).strip().casefold() for x in own_report.get('h1') or [])
        ] + [
            {'level': 'H2', 'text': value}
            for value in report.get('h2') or [] if str(value).strip().casefold() not in own_h2
        ] + [
            {'level': 'H3', 'text': value}
            for value in report.get('h3') or [] if str(value).strip().casefold() not in own_h3
        ]
        schemas = [
            value for value in report.get('schema_types') or []
            if str(value).strip().casefold() not in own_schema
        ]
        if headings or schemas:
            content_gaps.append({
                'competitor': site['domain'],
                'url': site['url'],
                'headings_missing_on_yours': headings,
                'schema_types_missing_on_yours': schemas
            })

    fields = _competitor_compare_fields(own_report)
    field_comparison = []
    for field in fields:
        name = field['name']
        key = name
        row = {'name': name, 'yours': field['value'], 'competitors': []}
        field_key_by_name = {
            'Page title': 'title', 'Title length': 'title_length', 'Title element count': 'title_count',
            'Meta description': 'description', 'Meta description length': 'description_length',
            'H1 headings': 'h1', 'H2 headings': 'h2', 'H3 headings': 'h3',
            'Visible words in returned HTML': 'word_count', 'Canonical URL': 'canonical',
            'Mobile viewport': 'viewport', 'HTML language': 'language', 'Images': 'images',
            'Images missing alt attribute': 'images_missing_alt', 'Links with href': 'links',
            'Internal links': 'internal_links', 'External links': 'external_links',
            'Hreflang declarations': 'hreflang_count', 'Valid JSON-LD blocks': 'jsonld_valid_blocks',
            'Invalid JSON-LD blocks': 'jsonld_invalid_blocks', 'Detected schema types': 'schema_types',
            'robots.txt HTTP status': 'robots_txt_status', 'Sitemap observations': 'sitemaps'
        }
        data_key = field_key_by_name[name]
        row['competitors'] = [
            {'domain': site['domain'], 'url': site['url'], 'value': site['report'].get(data_key)}
            for site in usable_competitors
        ]
        field_comparison.append(row)

    return {
        'ok': True,
        'own_page': {'url': own['url'], 'domain': own['domain'], 'score': own['score'], 'status': own['status']},
        'competitors': [
            {'url': site['url'], 'domain': site['domain'], 'score': site['score'], 'status': site['status']}
            for site in usable_competitors
        ],
        'failed_competitors': [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:] if not site.get('ok')
        ],
        'summary': {
            'competitors_requested': len(competitor_urls),
            'competitors_analyzed': len(usable_competitors),
            'technical_gaps': len(gaps),
            'competitor_passes': len(competitor_passes),
            'optional_comparisons': len(optional_comparison),
            'content_gap_pages': len(content_gaps)
        },
        'check_comparison': check_comparison,
        'technical_gaps': gaps,
        'optional_comparisons': optional_comparison,
        'content_gaps': content_gaps,
        'field_comparison': field_comparison,
        'score_note': 'The score is an internal on-page diagnostic calculated over applicable checks. It is not a Google ranking score. Competitor differences are observations from returned server HTML, not proof that a feature causes higher rankings.',
        'audit_scope': 'This compares the exact page URLs entered. It does not crawl entire websites, inspect private analytics/Search Console data, execute JavaScript, or measure Core Web Vitals.'
    }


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


def _backlink_source_page_type(url, title='', page_text=''):
    """Classify a submitted URL; this is a URL/content category, not an approval verdict."""
    parsed = urlparse(str(url or ''))
    path = (parsed.path or '').lower()
    query = (parsed.query or '').lower()
    host = (parsed.hostname or '').lower()
    title_text = str(title or '').lower()
    body = str(page_text or '').lower()

    if any(token in path for token in ('/payment.php', '/submit-link-result/', '/submitted.php', '/success')):
        return 'Submission confirmation / payment page'
    if (any(token in path for token in ('/submit', '/cgi-bin/', '/request-review', '/add-url', '/add-site'))
            or 'submit=' in query):
        return 'Submission / review form'
    if any(token in query for token in ('q=', 'query=', 'search=')) or path.endswith('/web/q'):
        return 'Search results / query page'
    if re.search(r'/listings?\d+', path) or '/listing' in path:
        return 'Directory listing page'
    if any(token in path for token in ('/story/', '/article/', '/post/', '/answer/')) or any(
            token in host for token in ('tumblr.com', 'blogspot.', 'blogfreely.net', 'justpaste.it',
                                        'quora.com', 'blogpixi.com', 'bloggip.com', 'blogdemls.com',
                                        'shoutmyblog.com', 'ouyawiki.com')):
        return 'Article / blog / social post'
    if any(token in path for token in ('/members/', '/member/', '/profile/')):
        return 'Profile / member page'
    if any(phrase in title_text for phrase in ('submit your site', 'submit your link', 'add your website', 'add url')):
        return 'Submission / review form'
    if any(phrase in body[:18000] for phrase in ('submit your website', 'submit your link', 'add your website')):
        return 'Submission / review form'
    return 'Other page / needs review'


def _backlink_decode_text(raw):
    for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError('Could not decode this file as text.')

def _backlink_header_row_score(values):
    cells = [' '.join(re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).split()) for value in values]
    score = 0
    for cell in cells:
        if not cell:
            continue
        if cell in {'url', 'page url', 'source', 'from'}:
            score = max(score, 10)
        if any(phrase in cell for phrase in ('submitted link', 'submitted url', 'submitted page', 'listing url', 'submission url')):
            score = max(score, 13)
        if (any(word in cell for word in ('source', 'referring', 'referrer', 'linking', 'backlink', 'page referrer', 'from '))
                and any(word in cell for word in ('url', 'page', 'domain', 'link'))):
            score = max(score, 12)
        if any(word in cell for word in ('target', 'destination', 'linked page', 'to url', 'link target')):
            score += 5
        if any(word in cell for word in ('anchor', 'link text')):
            score += 3
        if any(word in cell for word in ('spam', 'toxic', 'toxicity', 'risk score')):
            score += 3
        if any(word in cell for word in ('status', 'approval', 'lost', 'suspended', 'live')):
            score += 2
        if any(word in cell for word in ('view', 'visit', 'session', 'click')):
            score += 1
    return score


def _backlink_find_header_index(grid, scan_limit=50):
    best_index, best_score = None, 0
    for index, values in enumerate(grid[:scan_limit]):
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        score = _backlink_header_row_score(values)
        if score > best_score:
            best_index, best_score = index, score
    return best_index, best_score


def _backlink_unique_headers(values):
    headers, counts = [], {}
    for index, value in enumerate(values):
        label = str(value).strip() if value is not None else ''
        if not label:
            label = f'Column {index + 1}'
        counts[label] = counts.get(label, 0) + 1
        headers.append(label if counts[label] == 1 else f'{label} ({counts[label]})')
    return headers


def _backlink_grid_to_rows(grid):
    grid = [list(row) for row in grid]
    header_index, score = _backlink_find_header_index(grid)
    if header_index is None:
        header_index = next((i for i, row in enumerate(grid)
                             if row and any(value is not None and str(value).strip() for value in row)), None)
    if header_index is None:
        return [], [], 0
    headers = _backlink_unique_headers(grid[header_index])
    rows = []
    for values in grid[header_index + 1:]:
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        rows.append({
            headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
            for index in range(len(headers))
        })
        if len(rows) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')
    return rows, headers, score


def _backlink_split_layout_line(line):
    if '|' in line:
        return [part.strip() for part in line.split('|')]
    if '\t' in line:
        return [part.strip() for part in line.split('\t')]
    if re.search(r'\s{2,}', line):
        return [part.strip() for part in re.split(r'\s{2,}', line.strip())]
    return [part.strip() for part in re.split(r'\s*,\s*', line.strip())]


def _backlink_urls_from_text(text):
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    layout_rows = [_backlink_split_layout_line(line) for line in lines]
    header_index, header_score = _backlink_find_header_index(layout_rows)
    if header_index is not None and header_score >= 10:
        structured, headers, _ = _backlink_grid_to_rows(layout_rows)
        if structured:
            url_pattern = re.compile(r'(?:https?://|www\.)[^\s<>"\']+', re.I)
            structured = [row for row in structured if any(url_pattern.search(str(value or '')) for value in row.values())]
            if structured:
                return structured, headers
    paired, single, seen = [], [], set()
    url_pattern = re.compile(r'https?://[^\s<>"\']+|www\.[^\s<>"\']+', re.I)
    for line in lines:
        clean = []
        for value in url_pattern.findall(line):
            url = clean_http_url(value.strip().rstrip('.,;:)]}'))
            if url and url not in clean:
                clean.append(url)
        if len(clean) >= 2:
            key = (clean[0], clean[1])
            if key not in seen:
                seen.add(key)
                paired.append({'Source URL': clean[0], 'Target URL': clean[1]})
        elif len(clean) == 1 and clean[0] not in seen:
            seen.add(clean[0])
            single.append({'Source URL': clean[0]})
    if paired:
        paired.extend(single)
        return paired, ['Source URL', 'Target URL']
    return single, ['Source URL'] if single else []


def _read_backlink_rows(filename, raw):
    ext = Path(filename or '').suffix.lower()
    if ext in ('.csv', '.tsv', '.txt'):
        content = _backlink_decode_text(raw)
        if ext == '.txt':
            rows, headers = _backlink_urls_from_text(content)
            return rows, headers, 'Text URL/table extraction' if headers else 'Text file'
        try:
            dialect = csv.Sniffer().sniff(content[:8192], delimiters=',;\t|')
        except Exception:
            dialect = csv.excel_tab if ext == '.tsv' else csv.excel
        grid = list(csv.reader(io.StringIO(content), dialect=dialect))
        rows, headers, score = _backlink_grid_to_rows(grid)
        if rows and headers:
            return rows, headers, 'Delimited table' if score >= 10 else 'Delimited text (header inferred)'
        rows, headers = _backlink_urls_from_text(content)
        return rows, headers, 'Delimited URL/table extraction' if headers else 'Delimited text'

    if ext == '.xlsx':
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            best_sheet, best_score, best_header_index = None, -1, None
            for sheet in workbook.worksheets:
                prefix, iterator = [], sheet.iter_rows(values_only=True)
                for _ in range(50):
                    try:
                        prefix.append(next(iterator))
                    except StopIteration:
                        break
                header_index, score = _backlink_find_header_index(prefix)
                if header_index is None:
                    header_index = next((i for i, row in enumerate(prefix)
                                         if row and any(value is not None and str(value).strip() for value in row)), None)
                if header_index is not None and score > best_score:
                    best_sheet, best_score, best_header_index = sheet, score, header_index
            if best_sheet is None:
                return [], [], 'Excel workbook (no table found)'
            header_values = next(best_sheet.iter_rows(min_row=best_header_index + 1,
                                                       max_row=best_header_index + 1, values_only=True), None)
            if header_values is None:
                return [], [], 'Excel workbook'
            headers, rows = _backlink_unique_headers(header_values), []
            for row_number, values in enumerate(best_sheet.iter_rows(values_only=True), start=1):
                if row_number <= best_header_index + 1:
                    continue
                values = list(values)
                if not any(value is not None and str(value).strip() for value in values):
                    continue
                rows.append({
                    headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
                    for index in range(len(headers))
                })
                if len(rows) > 100000:
                    raise HTTPException(413, 'The workbook contains more than 100,000 rows. Upload a smaller report.')
            return rows, headers, 'Excel workbook · '+str(best_sheet.title)
        finally:
            workbook.close()

    if ext == '.docx':
        document = DocxDocument(io.BytesIO(raw))
        best, best_score = None, -1
        for table in document.tables:
            table_rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            header_index, score = _backlink_find_header_index(table_rows)
            if header_index is not None and score > best_score:
                best, best_score = table_rows, score
        if best:
            rows, headers, _ = _backlink_grid_to_rows(best)
            if rows:
                return rows, headers, 'Word document table'
        text = '\n'.join(paragraph.text for paragraph in document.paragraphs)
        rows, headers = _backlink_urls_from_text(text)
        return rows, headers, 'Word document URL/table extraction'

    if ext == '.pdf':
        reader = PdfReader(io.BytesIO(raw))
        page_text = []
        for page in reader.pages:
            try:
                page_text.append(page.extract_text(extraction_mode='layout') or '')
            except TypeError:
                page_text.append(page.extract_text() or '')
            except Exception:
                page_text.append(page.extract_text() or '')
        rows, headers = _backlink_urls_from_text('\n'.join(page_text))
        return rows, headers, 'PDF table/URL extraction'

    raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, Word and PDF.')
def _backlink_metric_number(value):
    text = str(value or '').strip().lower().replace(',', '').replace(' ', '')
    if not text or text in {'-', '—', 'n/a', 'na', 'not available', 'none'}:
        return None
    match = re.search(r'-?\d+(?:\.\d+)?', text)
    if not match:
        return None
    number = float(match.group(0))
    if text.endswith('k'):
        number *= 1000
    elif text.endswith('m'):
        number *= 1000000
    return int(number) if number.is_integer() else round(number, 2)

def _backlink_approval(value):
    text = re.sub(r'\s+', ' ', str(value or '').strip().lower())
    if not text:
        return 'Not provided'
    if any(term in text for term in ('suspend', 'disabled', 'deactivated', 'blocked', 'banned')):
        return 'Suspended / disabled'
    if any(term in text for term in ('not approved', 'unapproved', 'rejected', 'declined', 'disapproved', 'removed', 'denied', 'lost', 'broken', 'deleted', 'not found', 'inactive')):
        return 'Not approved / removed'
    if text in {'approved', 'accepted', 'published', 'live', 'active', 'yes', 'true', '1', 'verified', 'follow'}:
        return 'Approved / active'
    if any(term in text for term in ('approved', 'accepted', 'published', 'live', 'active', 'verified')):
        return 'Approved / active'
    if any(term in text for term in ('pending', 'submitted', 'awaiting', 'in review', 'to review', 'review')):
        return 'Pending'
    return 'Unclear: ' + str(value).strip()[:60]


class BacklinkLivePageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self.current_link = [], None
        self.title_parts, self.in_title = [], False
        self.meta_robots, self.text_parts = '', []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        if tag.lower() == 'title': self.in_title = True
        if tag.lower() == 'meta' and str(attrs.get('name') or '').lower() in ('robots', 'googlebot'):
            self.meta_robots += ' ' + str(attrs.get('content') or '')
        if tag.lower() == 'a' and attrs.get('href'):
            self.current_link = {'href': str(attrs['href']).strip(),
                                 'rel': str(attrs.get('rel') or '').strip().lower(),
                                 'text': []}

    def handle_endtag(self, tag):
        if tag.lower() == 'title': self.in_title = False
        if tag.lower() == 'a' and self.current_link is not None:
            self.current_link['text'] = ' '.join(self.current_link['text']).strip()
            self.links.append(self.current_link)
            self.current_link = None

    def handle_data(self, data):
        value = ' '.join(str(data or '').split())
        if not value: return
        if self.in_title: self.title_parts.append(value)
        if self.current_link is not None: self.current_link['text'].append(value)
        self.text_parts.append(value)

def _verify_backlink_source(item, fallback_target_domain=''):
    source_url = clean_http_url(str(item.get('source_url') or ''))
    target_url = clean_http_url(str(item.get('target_url') or ''))
    target_value = target_url or (('https://' + fallback_target_domain) if fallback_target_domain else '')
    target_domain = host_of(target_value) if target_value else ''
    if not source_url:
        return {'placement_status':'Invalid source URL','link_state':'Unknown',
                'backlink_approval':'UNKNOWN — invalid source URL','source_http_status':None,
                'risk_level':'Insufficient data','risk_score':None,
                'risk_reason':'No valid referring/source page URL was supplied.'}
    fetched = _safe_read_url(source_url, max_bytes=650000,
                             accept='text/html,application/xhtml+xml,*/*', timeout=5)
    status, content_type = fetched.get('status'), str(fetched.get('content_type') or '').lower()
    base = {'source_http_status':status,'checked_url':fetched.get('url') or source_url,
            'page_title':'','source_page_type':_backlink_source_page_type(source_url),
            'detected_anchor':'','detected_link_rel':'',
            'outbound_link_count':0,'page_noindex':None,'placement_status':'Could not verify',
            'link_state':'Unknown','backlink_approval':'UNKNOWN — could not verify',
            'live_target_url':'','target_url':target_url or target_value}
    if status is None:
        base.update({'verification_note':str(fetched.get('error') or 'Source page did not respond')[:180],
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'The source page could not be fetched. This does not prove the link is spam or suspended.'})
        return base
    if status in (404, 410):
        base.update({'placement_status':'Source page removed (HTTP '+str(status)+')',
                     'link_state':'Removed / unavailable',
                     'backlink_approval':'NO — source page removed',
                     'verification_note':'The referring page returned HTTP '+str(status)+'.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page is no longer available. Its old backlink cannot be confirmed.'})
        return base
    if status in (403, 451):
        base.update({'placement_status':'Source page blocked/restricted (HTTP '+str(status)+')',
                     'link_state':'Access restricted — possible suspension',
                     'backlink_approval':'UNKNOWN — page access restricted',
                     'verification_note':'The source server restricted this check. This is not proof that the domain or backlink is suspended.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'Access was blocked or restricted; link presence and spam quality cannot be confirmed.'})
        return base
    if status == 429:
        base.update({'placement_status':'Source page rate-limited (HTTP 429)',
                     'link_state':'Rate limited — not verified',
                     'backlink_approval':'UNKNOWN — retry later',
                     'verification_note':'The source server rate-limited the audit request.',
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'This page could not be audited because the server rate-limited the request.'})
        return base
    if status < 200 or status >= 300:
        base.update({'placement_status':'Source page unavailable (HTTP '+str(status)+')',
                     'link_state':'Unavailable',
                     'backlink_approval':'UNKNOWN — source page unavailable',
                     'verification_note':'Source page returned HTTP '+str(status),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page did not return a successful HTTP response.'})
        return base
    if 'html' not in content_type:
        base.update({'placement_status':'Not an HTML page',
                     'link_state':'Not checked',
                     'backlink_approval':'UNKNOWN — not an HTML page',
                     'verification_note':'Content-Type: '+(content_type or 'not provided'),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The source URL does not currently return an HTML page.'})
        return base
    parser = BacklinkLivePageParser()
    try:
        parser.feed(fetched.get('body') or '')
        parser.close()
    except Exception:
        pass
    title = ' '.join(parser.title_parts).strip()[:240]
    page_text = ' '.join(parser.text_parts).lower()
    all_text = (source_url+' '+title+' '+page_text[:120000]).lower()
    base['source_page_type'] = _backlink_source_page_type(source_url, title, page_text)
    robots = (parser.meta_robots+' '+str(fetched.get('x_robots_tag') or '')).lower()
    noindex = bool(re.search(r'\b(noindex|none)\b', robots))
    suspension_phrases = (
        'this account has been suspended', 'the account has been suspended',
        'account is currently suspended', 'this blog has been removed',
        'this website has been suspended', 'this site has been suspended',
        'your account has been disabled', 'this profile has been suspended'
    )
    matched_suspension_notice = next((phrase for phrase in suspension_phrases if phrase in page_text[:50000]), '')
    if matched_suspension_notice:
        base.update({'source_page_type':'Publisher suspension / removal notice',
                     'placement_status':'Publisher page displays a suspension/removal notice',
                     'link_state':'Publisher account/page appears suspended',
                     'backlink_approval':'UNKNOWN — publisher suspension notice detected',
                     'verification_note':'The returned page contains this explicit notice: "'+matched_suspension_notice+'". Confirm manually because this is page text, not an account-status API.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'A suspension/removal notice was detected in the page text; publisher status should be confirmed manually.'})
        return base
    matching, same_domain_links = [], []
    target_parsed = urlparse(target_value) if target_value else None
    target_path = ((target_parsed.path or '/').rstrip('/') or '/') if target_parsed else '/'
    exact_target = bool(target_parsed and target_path != '/')
    if target_domain:
        for link in parser.links:
            absolute = urljoin(fetched.get('url') or source_url, link.get('href') or '')
            parsed_link = urlparse(absolute)
            host = host_of(absolute)
            if host == target_domain or host.endswith('.'+target_domain):
                item_link = {'url':absolute,'anchor':link.get('text') or '', 'rel':link.get('rel') or ''}
                same_domain_links.append(item_link)
                if not exact_target or (parsed_link.path.rstrip('/') or '/') == target_path:
                    matching.append(item_link)
    base.update({'page_title':title,'outbound_link_count':len(parser.links),
                 'page_noindex':noindex,'same_domain_link_count':len(same_domain_links)})
    if not target_domain:
        base.update({'placement_status':'Target URL missing','link_state':'Target unknown',
                     'backlink_approval':'UNKNOWN — add a target URL in the file',
                     'verification_note':'The source page was opened, but this row and the optional target field do not identify the destination website.'})
    elif matching:
        chosen = next((x for x in matching if x['anchor']), matching[0])
        rels = set(chosen['rel'].split())
        rel = 'nofollow' if 'nofollow' in rels else ('sponsored' if 'sponsored' in rels else ('ugc' if 'ugc' in rels else 'dofollow (observed)'))
        base.update({'placement_status':'Backlink found live','link_state':'Live / present',
                     'backlink_approval':'YES — target link is present','live_target_url':chosen['url'],
                     'detected_anchor':chosen['anchor'],'detected_link_rel':rel,
                     'verification_note':str(len(matching))+' link(s) to the expected target found in returned HTML'})
    elif exact_target and same_domain_links:
        base.update({'placement_status':'Target page mismatch','link_state':'Different page on same domain linked',
                     'backlink_approval':'NO — expected target page not linked',
                     'verification_note':str(len(same_domain_links))+' link(s) to the target domain were found, but none pointed to the exact Target URL path in the uploaded row.'})
    else:
        base.update({'placement_status':'Target link not found','link_state':'Not found / possibly removed',
                     'backlink_approval':'NO — target link not found',
                     'verification_note':'No link to the expected target was found in returned HTML. JavaScript-rendered links may not be visible to this check.'})
    risk_score = item.get('spam_score')
    reasons, uploaded_score = [], risk_score is not None
    if uploaded_score:
        risk_score = max(0, min(100, int(round(float(risk_score)))))
        reasons.append('Uploaded spam/toxicity score: '+str(risk_score)+'/100')
    else:
        risk_score = 0
        risky = set(re.findall(r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing|online betting|crypto casino)\b',all_text))
        if risky:
            risk_score += min(70, 25*len(risky))
            reasons.append('Risk-related commercial/adult/gambling terms detected on the source page')
        if len(parser.links) >= 120:
            risk_score += 20
            reasons.append('Unusually large number of outgoing links ('+str(len(parser.links))+')')
        elif len(parser.links) >= 60:
            risk_score += 10
            reasons.append('High number of outgoing links ('+str(len(parser.links))+')')
        anchor = (next((x['anchor'] for x in matching if x['anchor']),'') if matching else str(item.get('anchor_text') or '')).lower()
        if re.search(r'\b(cheap|buy now|casino|betting|payday|viagra|best price|loan offer)\b',anchor):
            risk_score += 15
            reasons.append('Aggressive commercial or suspicious anchor text')
        repeat_count = int(item.get('anchor_repeat_count') or 0)
        if repeat_count >= 5 and re.search(r'\b(buy|cheap|casino|betting|loan|viagra|best price)\b',anchor):
            risk_score += 15
            reasons.append('Repeated commercial anchor text used '+str(repeat_count)+' times in the uploaded file')
        if target_domain and not matching:
            risk_score += 10
            reasons.append('Expected backlink was not found on the source page; this is a link-status signal, not by itself proof of spam')
        if noindex:
            risk_score += 10
            reasons.append('Source page has a noindex directive')
        risk_score = min(100, risk_score)
    if noindex and 'Source page has a noindex directive' not in reasons:
        reasons.append('Source page has a noindex directive; this affects SEO value but is not proof of spam')
    if item.get('approval_status') == 'Suspended / disabled':
        reasons.append('The uploaded report marks this backlink or listing as suspended/disabled')
    level = 'High risk' if risk_score >= 60 else ('Review' if risk_score >= 25 else 'No clear red flag')
    reason = '; '.join(reasons) if reasons else 'No strong spam signal was detected in the returned page and link attributes. This is a screening estimate, not a third-party toxicity score.'
    base.update({'risk_level':level,'risk_score':risk_score,
                 'risk_score_type':'Uploaded provider score' if uploaded_score else 'Estimated screening score',
                 'risk_reason':reason})
    if not item.get('anchor_text') and base.get('detected_anchor'):
        base['anchor_text'] = base['detected_anchor']
    if (not item.get('link_type') or item.get('link_type')=='Not provided') and base.get('detected_link_rel'):
        base['link_type'] = base['detected_link_rel']
    return base

@app.post('/api/backlinks/verify-upload')
def verify_uploaded_backlinks(data: dict):
    fallback_target_domain = ''
    if str(data.get('target_site') or '').strip():
        try:
            fallback_target_domain = normalize_site_domain(data.get('target_site') or '')
        except ValueError as exc:
            raise HTTPException(400,'Optional target website: '+str(exc))
    rows = data.get('rows')
    if not isinstance(rows,list) or not rows: raise HTTPException(400,'No backlink rows were provided.')
    if len(rows)>60: raise HTTPException(400,'Verify a maximum of 60 source pages per batch.')
    checked=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures=[pool.submit(_verify_backlink_source,row if isinstance(row,dict) else {},fallback_target_domain) for row in rows]
        for index,future in enumerate(futures):
            try: checked.append({'index':index,**future.result(timeout=35)})
            except Exception as exc:
                checked.append({'index':index,'placement_status':'Could not verify',
                                'backlink_approval':'UNKNOWN — could not verify','source_http_status':None,
                                'verification_note':str(exc)[:180],'risk_level':'Insufficient data',
                                'risk_score':None,'risk_reason':'The source page could not be checked.'})
    return {'ok':True,'target_site':fallback_target_domain or None,'checked_count':len(checked),
            'live_count':sum(x.get('placement_status')=='Backlink found live' for x in checked),
            'missing_count':sum(x.get('placement_status')=='Target link not found' for x in checked),
            'target_missing_count':sum(x.get('placement_status')=='Target URL missing' for x in checked),
            'unavailable_count':sum(x.get('placement_status') in ('Source page unavailable','Could not verify','Not an HTML page') for x in checked),
            'rows':checked}

@app.post('/api/backlinks/analyze-upload')
async def analyze_backlink_upload(site: str = Form(''), file: UploadFile = File(...)):
    filename = (file.filename or 'backlinks').strip()[:255]
    allowed = {'.csv', '.tsv', '.txt', '.xlsx', '.docx', '.pdf'}
    if Path(filename).suffix.lower() not in allowed:
        raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, DOCX and PDF.')
    raw = await file.read(10_000_001)
    if len(raw) > 10_000_000:
        raise HTTPException(413, 'The upload is too large. Maximum file size is 10 MB.')
    target_domain = ''
    if site.strip():
        try:
            target_domain = normalize_site_domain(site)
        except ValueError as exc:
            raise HTTPException(400, 'Target website: ' + str(exc))
    try:
        source_rows, headers, parser_name = _read_backlink_rows(filename, raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, 'Could not read this backlink document. Please check that it is not password-protected or damaged.')
    if not source_rows:
        raise HTTPException(400, 'No backlink rows or URLs were found in this document.')

    source_col = header_lookup(headers, [
        'Linking page', 'Linking page URL', 'Source URL', 'Source page', 'Source page URL',
        'Page referrer', 'Full referrer', 'Referrer URL', 'Referral URL', 'Referring page URL',
        'Referring page', 'Referring URL', 'Backlink URL', 'Backlink source', 'Source link',
        'From URL', 'From page', 'Referring page address', 'Linking URL',
        'Submitted Link', 'Submitted URL', 'Submitted page URL', 'Listing URL', 'Submission URL',
        'URL', 'Page URL', 'Referring domain', 'Source domain', 'Domain'
    ])
    if not source_col:
        # Some exports use an unlabelled or provider-specific column name.
        best_column = None
        best_count = 0
        for header in headers:
            count = sum(1 for row in source_rows if clean_http_url(str(row.get(header, '') or '')))
            if count > best_count:
                best_column, best_count = header, count
        if best_count:
            source_col = best_column
    if not source_col:
        raise HTTPException(400, 'Could not identify a linking-page URL column. Include a column such as “Source URL”, “Linking page” or “Referring page URL”.')

    target_col = header_lookup(headers, [
        'Target URL', 'Target page', 'Target page URL', 'Destination URL', 'Destination page URL',
        'Target', 'Target page address', 'Target URL (destination)', 'Linked page',
        'Linked URL', 'Target URL if different', 'To URL', 'To page', 'URL to',
        'Destination page', 'Link destination', 'Link target', 'URL target', 'Target site URL'
    ])
    # A submission log may omit a Target URL column. Infer a suggested target
    # only when repeated external URLs occur in other cells in the workbook.
    inferred_target_domain = ''
    if not target_col and not target_domain:
        source_hosts = {host_of(clean_http_url(str(row.get(source_col, '') or '')))
                        for row in source_rows if clean_http_url(str(row.get(source_col, '') or ''))}
        candidate_targets = Counter()
        target_url_pattern = re.compile(r"""https?://[^\s<>"']+|www\.[^\s<>"']+""", re.I)
        for row in source_rows:
            for header in headers:
                if header == source_col:
                    continue
                raw_cell = str(row.get(header, '') or '')
                for match in target_url_pattern.findall(raw_cell):
                    candidate = clean_http_url(match.rstrip('.,;:)]}'))
                    candidate_host = host_of(candidate)
                    if candidate_host and candidate_host not in source_hosts:
                        candidate_targets[candidate_host] += 1
        if candidate_targets:
            candidate_host, candidate_count = candidate_targets.most_common(1)[0]
            if candidate_count >= 2:
                inferred_target_domain = candidate_host
                target_domain = candidate_host
    target_site_source = ('Entered by user' if site.strip() else
                          ('Suggested from repeated target URLs in other workbook cells' if inferred_target_domain else 'Not provided'))

    anchor_col = header_lookup(headers, ['Anchor text', 'Anchor', 'Linking text', 'Link text'])
    spam_col = header_lookup(headers, [
        'Spam score', 'SpamScore', 'Spam risk score', 'Spam score 0-100',
        'Toxicity score', 'Toxic score', 'Toxic Score', 'Toxicity',
        'Backlink toxicity', 'Toxicity rating', 'Spam risk'
    ])
    views_col = header_lookup(headers, [
        'Page views', 'Views', 'Screen page views', 'screenPageViews', 'Referral visits',
        'Referral sessions', 'Referral traffic visits', 'Visits', 'Sessions'
    ])
    approval_col = header_lookup(headers, [
        'Approval status', 'Approval', 'Approved status', 'Approved',
        'Backlink status', 'Link status', 'Live status', 'Placement status',
        'Review status', 'Suspended status', 'State', 'Lost status', 'Status'
    ])
    link_type_col = header_lookup(headers, ['Link type', 'Follow status', 'Rel', 'Link attribute'])
    da_col = header_lookup(headers, ['Domain authority', 'DA', 'Moz DA'])
    dr_col = header_lookup(headers, ['Domain rating', 'DR', 'Ahrefs DR'])

    submission_date_col = header_lookup(headers, ['Submission date', 'Submitted date', 'Date submitted', 'Date'])
    last_submission_date = ''
    normalized = []
    for source_row in source_rows:
        date_value = str(source_row.get(submission_date_col, '') or '').strip() if submission_date_col else ''
        if date_value and date_value.lower() not in {'date', 'none', 'nan'}:
            last_submission_date = date_value[:80]
        source_url = clean_http_url(str(source_row.get(source_col, '') or ''))
        if not source_url:
            continue
        source_domain = host_of(source_url)
        if not source_domain:
            continue
        target_url = clean_http_url(str(source_row.get(target_col, '') or '')) if target_col else ''
        if not target_url and target_domain:
            target_url = 'https://' + target_domain
        if target_url and host_of(target_url) == source_domain:
            continue
        anchor = str(source_row.get(anchor_col, '') or '').strip()[:1000] if anchor_col else ''
        spam_score = _backlink_metric_number(source_row.get(spam_col, '')) if spam_col else None
        views = _backlink_metric_number(source_row.get(views_col, '')) if views_col else None
        approval_raw = str(source_row.get(approval_col, '') or '').strip() if approval_col else ''
        link_type = str(source_row.get(link_type_col, '') or '').strip()[:80] if link_type_col else ''
        da = _backlink_metric_number(source_row.get(da_col, '')) if da_col else None
        dr = _backlink_metric_number(source_row.get(dr_col, '')) if dr_col else None
        normalized.append({
            'source_url': source_url,
            'source_domain': source_domain,
            'source_page_type': _backlink_source_page_type(source_url),
            'submitted_date': last_submission_date,
            'target_url': target_url,
            'anchor_text': anchor,
            'spam_score': spam_score,
            'views': views,
            'approval_status': _backlink_approval(approval_raw) if approval_col else 'Not provided',
            'approval_source': approval_col or '',
            'link_type': link_type or 'Not provided',
            'domain_authority': da,
            'domain_rating': dr
        })
        if len(normalized) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')

    if not normalized:
        raise HTTPException(400, 'No usable backlink URLs were found. Check the source URL column and try again.')

    anchor_counts = Counter(
        re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
        for item in normalized if item['anchor_text'].strip()
    )
    risky_terms = re.compile(
        r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing)\b',
        flags=re.I
    )
    commercial_terms = re.compile(
        r'\b(buy|cheap|discount|best price|payday|casino|betting|viagra|loan offer)\b',
        flags=re.I
    )
    high_risk_count = review_count = low_risk_count = insufficient_count = approved_count = pending_count = suspended_count = removed_count = 0
    known_views = 0
    rows_with_views = 0
    analyzed = []
    for item in normalized:
        risk_score = item['spam_score']
        reasons = []
        if risk_score is not None:
            reasons.append('Source report spam/toxicity score: ' + str(risk_score))
        else:
            risk_score = 0
            combined_text = item['source_url'] + ' ' + item['anchor_text']
            terms = risky_terms.findall(combined_text)
            if terms:
                risk_score += min(70, len(terms) * 35)
                reasons.append('Potentially risky topic terms found in URL or anchor text')
            anchor_key = re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
            if anchor_key and anchor_counts[anchor_key] >= 4 and commercial_terms.search(anchor_key):
                risk_score += 30
                reasons.append('Repeated commercial exact-match anchor text (' + str(anchor_counts[anchor_key]) + ' rows)')
            risk_score = min(100, risk_score)

        if item['spam_score'] is not None:
            if risk_score >= 50:
                risk_level = 'High risk'
                high_risk_count += 1
            elif risk_score >= 20:
                risk_level = 'Review'
                review_count += 1
            else:
                risk_level = 'No clear red flag'
                low_risk_count += 1
        elif risk_score >= 60:
            risk_level = 'High risk'
            high_risk_count += 1
        elif risk_score >= 30:
            risk_level = 'Review'
            review_count += 1
        elif not item['anchor_text']:
            risk_level = 'Insufficient data'
            insufficient_count += 1
            reasons.append('No spam score or anchor text was supplied; inspect the source page manually')
        else:
            risk_level = 'No clear red flag'
            low_risk_count += 1
            if not reasons:
                reasons.append('No obvious spam signal in the supplied URL and anchor fields; this is not proof that the link is safe')

        approval = item['approval_status']
        if str(approval).startswith('Approved'):
            approved_count += 1
        elif str(approval).startswith('Pending'):
            pending_count += 1
        elif str(approval).startswith('Suspended'):
            suspended_count += 1
        elif str(approval).startswith('Not approved'):
            removed_count += 1
        if item['views'] is not None:
            known_views += item['views']
            rows_with_views += 1
        item.update({
            'risk_level': risk_level,
            'risk_score': risk_score if (item['spam_score'] is not None or reasons) else None,
            'risk_reason': '; '.join(reasons) if reasons else 'Insufficient source information for a reliable assessment'
        })
        analyzed.append(item)

    order = {'High risk': 0, 'Review': 1, 'Insufficient data': 2, 'No clear red flag': 3}
    analyzed.sort(key=lambda item: (order.get(item['risk_level'], 4), -int(item.get('risk_score') or 0), item['source_domain']))
    return {
        'ok': True,
        'file_name': filename,
        'target_site': target_domain,
        'target_site_source': target_site_source,
        'suggested_target_site': ('https://' + inferred_target_domain + '/') if inferred_target_domain else '',
        'parser': parser_name,
        'source_rows': len(source_rows),
        'analyzed_backlinks': len(analyzed),
        'unique_source_urls': len({item['source_url'] for item in analyzed}),
        'duplicate_source_rows': max(0, len(analyzed) - len({item['source_url'] for item in analyzed})),
        'high_risk_count': high_risk_count,
        'review_count': review_count,
        'low_risk_count': low_risk_count,
        'insufficient_data_count': insufficient_count,
        'approved_count': approved_count,
        'pending_count': pending_count,
        'suspended_count': suspended_count,
        'removed_count': removed_count,
        'approval_column': approval_col or '',
        'views_column': views_col or '',
        'total_known_views': known_views if views_col else None,
        'rows_with_view_count': rows_with_views,
        'spam_score_column': spam_col or '',
        'detected_columns': {
            'source_url': source_col or '',
            'submission_date': submission_date_col or '',
            'target_url': target_col or '',
            'anchor_text': anchor_col or '',
            'spam_score': spam_col or '',
            'views_or_visits': views_col or '',
            'link_status': approval_col or '',
            'link_type': link_type_col or '',
            'domain_authority': da_col or '',
            'domain_rating': dr_col or ''
        },
        'skipped_rows': max(0, len(source_rows) - len(normalized)),
        'risk_method': 'Uploaded spam/toxicity scores when present; otherwise, after live verification, a limited check of source-page content, outgoing-link count, anchor text and noindex signals. This is an estimated screening score, not a proprietary third-party toxicity rating.',
        'limits': 'A live link does not prove publisher approval. A submitted URL may be a listing, article, form, search page or confirmation page; page type is shown separately. HTTP 403/451 or a timeout does not prove suspension. JavaScript-rendered links may not be visible to this HTML check. Page views are not available unless the file includes them or an analytics export is supplied.',
        'rows_returned': min(len(analyzed), 1000),
        'rows': analyzed[:1000]
    }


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
_OPENSCORE_EXPORT_CACHE = {}
_OPENSCORE_CACHE_TTL = 21600  # 6 hours
_OPENSCORE_EXPORT_LIMIT = 50000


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
def _validate_public_backlink_target(value: str) -> str:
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



class DuckDuckGoResultsParser(HTMLParser):
    """Read public DuckDuckGo HTML result cards without treating snippets as verified facts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capture = None
        self.capture_tag = None

    def _finish_result(self):
        if self.current and self.current.get('url'):
            self.current['title'] = ' '.join(str(self.current.get('title') or '').split()).strip()
            self.current['snippet'] = ' '.join(str(self.current.get('snippet') or '').split()).strip()
            self.results.append(self.current)
        self.current = None
        self.capture = None
        self.capture_tag = None

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result__a' in classes:
            self._finish_result()
            self.current = {'url': str(attrs.get('href') or '').strip(), 'title': '', 'snippet': '', 'type': 'organic'}
            self.capture = 'title'
            self.capture_tag = 'a'
        elif self.current is not None and tag.lower() == 'a' and 'result__snippet' in classes:
            self.capture = 'snippet'
            self.capture_tag = 'a'

    def handle_data(self, data):
        if self.current is not None and self.capture in ('title', 'snippet'):
            self.current[self.capture] += data

    def handle_endtag(self, tag):
        if self.capture_tag == tag.lower():
            self.capture = None
            self.capture_tag = None

    def close(self):
        super().close()
        self._finish_result()



class DuckDuckGoLiteResultsParser(HTMLParser):
    """Read the DuckDuckGo Lite result table (result-link anchors)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def _finish_result(self):
        if self.current:
            title = ' '.join(str(self.current.get('title') or '').split()).strip()
            href = str(self.current.get('url') or '').strip()
            if title and title.lower() != 'more info' and href:
                self.current['title'] = title
                self.results.append(self.current)
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result-link' in classes:
            self._finish_result()
            self.current = {
                'url': str(attrs.get('href') or '').strip(),
                'title': '',
                'snippet': '',
                'type': 'organic'
            }
            self.capturing_title = True
        elif tag.lower() == 'td' and 'result-snippet' in classes and self.current is not None:
            self.capturing_snippet = True

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self.capturing_title:
            self.capturing_title = False
        elif tag.lower() == 'td' and self.capturing_snippet:
            self.capturing_snippet = False

    def handle_data(self, data):
        if self.current is not None and self.capturing_title:
            self.current['title'] += data
        elif self.current is not None and self.capturing_snippet:
            self.current['snippet'] += data

    def close(self):
        super().close()
        self._finish_result()


_SEARCH_COUNTRY_CODES = {
    'India': 'in', 'United States': 'us', 'United Kingdom': 'uk',
    'Canada': 'ca', 'Australia': 'au', 'Germany': 'de',
    'Singapore': 'sg', 'United Arab Emirates': 'ae', 'Any': 'wt'
}
_DDG_REGIONS = {
    'India': 'in-en', 'United States': 'us-en', 'United Kingdom': 'uk-en',
    'Canada': 'ca-en', 'Australia': 'au-en', 'Germany': 'de-de',
    'Singapore': 'sg-en', 'United Arab Emirates': 'wt-wt', 'Any': 'wt-wt'
}


def _normalize_search_result_url(value: str) -> str:
    raw = str(value or '').strip()
    if not raw:
        return ''
    candidate = urljoin('https://duckduckgo.com/', raw)
    parsed = urlparse(candidate)
    host = (parsed.hostname or '').lower().rstrip('.')
    if host.endswith('duckduckgo.com') and parsed.path.startswith('/l/'):
        redirected = parse_qs(parsed.query).get('uddg', [])
        if redirected:
            candidate = redirected[0]
            parsed = urlparse(candidate)
            host = (parsed.hostname or '').lower().rstrip('.')
    if parsed.scheme not in ('http', 'https') or not host:
        return ''
    if host == 'duckduckgo.com' or host.endswith('.duckduckgo.com'):
        return ''
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost'):
        return ''
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return ''
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9.-]+', host) or '.' not in host:
            return ''
    return parsed._replace(fragment='').geturl()


def _results_from_parser(parsed_items, limit: int = 10):
    results, seen = [], set()
    for item in parsed_items:
        url = _normalize_search_result_url(item.get('url'))
        if not url or url in seen:
            continue
        seen.add(url)
        parsed = urlparse(url)
        results.append({
            'title': str(item.get('title') or parsed.hostname or 'Website')[:300],
            'url': url,
            'description': str(item.get('snippet') or '')[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _duckduckgo_search(query: str, country: str, limit: int = 10):
    """Try both public DuckDuckGo HTML formats; challenged pages are not reported as empty results."""
    region = _DDG_REGIONS.get(country, 'wt-wt')
    user_agent = (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    )
    # First try the regular static HTML endpoint.
    html_request = Request(
        'https://html.duckduckgo.com/html/?' + urlencode({'q': str(query or '')[:700], 'kl': region}),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9'
        }
    )
    try:
        with urlopen(html_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoResultsParser()
        parser.feed(raw)
        parser.close()
        results = _results_from_parser(parser.results, limit)
        if results:
            return results
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        pass

    # Then try the Lite endpoint, which uses a simpler result-link table.
    lite_request = Request(
        'https://lite.duckduckgo.com/lite/',
        data=urlencode({'q': str(query or '')[:700], 'kl': region}).encode('utf-8'),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/x-www-form-urlencoded'
        },
        method='POST'
    )
    try:
        with urlopen(lite_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoLiteResultsParser()
        parser.feed(raw)
        parser.close()
        return _results_from_parser(parser.results, limit)
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        return []


def _bing_rss_search(query: str, limit: int = 10):
    """Public Bing RSS feed fallback; no paid Bing Search API is used."""
    request = Request(
        'https://www.bing.com/search?' + urlencode({'format': 'rss', 'q': str(query or '')[:700]}),
        headers={
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8'
        }
    )
    try:
        with urlopen(request, timeout=14) as response:
            raw = response.read(2_000_000)
        root = ET.fromstring(raw)
    except (HTTPError, URLError, TimeoutError, socket.timeout, ET.ParseError):
        return []
    results = []
    for item in root.findall('.//item'):
        title = item.findtext('title') or ''
        link = item.findtext('link') or ''
        description = item.findtext('description') or ''
        url = _normalize_search_result_url(link)
        if not url:
            continue
        results.append({
            'title': str(title)[:300],
            'url': url,
            'description': str(description)[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _search_organic_web(query: str, country: str = 'India', limit: int = 10):
    """Use an optional SerpApi key first; otherwise use free keyless public search."""
    api_key = (os.environ.get('SERPAPI_API_KEY') or '').strip()
    serp_error = None
    if api_key:
        params = {
            'engine': 'google', 'q': str(query or '')[:700], 'api_key': api_key,
            'gl': _SEARCH_COUNTRY_CODES.get(country, 'in'), 'hl': 'en',
            'num': max(1, min(limit, 10))
        }
        request = Request(
            'https://serpapi.com/search.json?' + urlencode(params),
            headers={'Accept': 'application/json', 'User-Agent': 'SEO-Master-Pro/1.0'}
        )
        try:
            with urlopen(request, timeout=18) as response:
                payload = json.loads(response.read(3_000_000).decode('utf-8'))
            if isinstance(payload, dict) and payload.get('error'):
                serp_error = 'Optional SerpApi returned an error; switched to free public search.'
            else:
                results, seen = [], set()
                for item in (payload.get('organic_results') or []):
                    if not isinstance(item, dict):
                        continue
                    url = _normalize_search_result_url(item.get('link'))
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    results.append({
                        'title': str(item.get('title') or urlparse(url).hostname or 'Website')[:300],
                        'url': url,
                        'description': str(item.get('snippet') or '')[:1200],
                        'type': 'organic'
                    })
                    if len(results) >= max(1, min(limit, 10)):
                        break
                if results:
                    return results, 'SerpApi Google Search', 'SerpApi usage depends on the plan attached to the API key. No DataForSEO request is made.'
                serp_error = 'Optional SerpApi returned no organic results; switched to free public search.'
        except (HTTPError, URLError, TimeoutError, socket.timeout, json.JSONDecodeError, UnicodeDecodeError):
            serp_error = 'Optional SerpApi could not be reached; switched to free public search.'

    results = _duckduckgo_search(query, country, limit)
    if results:
        note = 'Free public DuckDuckGo HTML/Lite search. Results are best-effort and subject to provider availability. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'DuckDuckGo HTML/Lite search (free)', note

    results = _bing_rss_search(query, limit)
    if results:
        note = 'Free public Bing RSS search fallback. This is not a paid Bing Search API. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'Bing public RSS search (free)', note

    detail = 'DuckDuckGo HTML, DuckDuckGo Lite and Bing public RSS returned no usable search results. Please retry later.'
    if serp_error:
        detail = serp_error + ' ' + detail
    raise HTTPException(502, detail)


# Free-first web prospect discovery uses DuckDuckGo by default; SerpApi is optional.


# Free-first public web prospect discovery is rate-limited to prevent abuse.
_LINK_PROSPECT_SEARCH_CALLS = []
_LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR = 20
_LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY = 300
_LINK_PROSPECT_SEARCH_TYPES = {
    'all': ('Other', 'relevant websites resources directories guest contribution opportunities'),
    'guest': ('Guest post', 'write for us guest post contributor guidelines editorial contribution'),
    'resource': ('Resource page', 'recommended resources useful links resource page'),
    'directory': ('Business listing', 'relevant business directory submit a listing'),
    'association': ('Industry association', 'professional association member directory'),
    'partner': ('Partner / supplier', 'partner directory industry partners suppliers'),
    'community': ('Community resource', 'community resources useful industry websites'),
    'roundup': ('Expert roundup', 'expert roundup contributor industry experts')
}

def _check_link_prospect_search_limit(request):
    now = datetime.now(timezone.utc)
    current = now.timestamp()
    hour_ago = current - 3600
    day_key = now.date().isoformat()
    global _LINK_PROSPECT_SEARCH_CALLS
    _LINK_PROSPECT_SEARCH_CALLS = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ts'] > current - 86400
    ]
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    recent_ip = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ip'] == ip and item['ts'] > hour_ago
    ]
    if len(recent_ip) >= _LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 20 prospect searches for the last 60 minutes. Please retry after the hourly window resets.')
    today_count = sum(
        1 for item in _LINK_PROSPECT_SEARCH_CALLS
        if datetime.fromtimestamp(item['ts'], timezone.utc).date().isoformat() == day_key
    )
    if today_count >= _LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY:
        raise HTTPException(429, 'The shared prospect-search allowance of 300 requests for today has been reached. It resets at 00:00 UTC.')
    _LINK_PROSPECT_SEARCH_CALLS.append({'ts': current, 'ip': ip})


_DIRECT_BACKLINK_CATEGORIES = {
    'all': ('All backlink submission opportunities', '("PDF submission" OR "image submission" OR "social bookmarking" OR "business directory" OR "article submission" OR "write for us" OR "resource page")'),
    'pdf': ('PDF and document sharing platforms', '("PDF submission site" OR "submit PDF" OR "upload PDF" OR "document sharing site" OR "share documents online")'),
    'image': ('Image and infographic submission platforms', '("image submission site" OR "submit an image" OR "photo sharing site" OR "infographic submission" OR "submit infographic")'),
    'bookmark': ('Social bookmarking platforms', '("social bookmarking site" OR "submit a bookmark" OR "share a link" OR "save website")'),
    'directory': ('Business and website directories', '("submit website to directory" OR "business directory submit listing" OR "add business listing" OR "free website directory")'),
    'article': ('Article submission and publishing platforms', '("article submission site" OR "submit an article" OR "article directory" OR "publish an article" OR "contribute an article")'),
    'guest': ('Guest articles and editorial contributions', '("write for us" OR "guest post" OR "submit an article" OR "contributor guidelines")'),
    'resource': ('Resource pages', '("recommended resources" OR "useful links" OR "resource page")'),
    'profile': ('Professional and member profiles', '("professional profile" OR "member directory" OR "organization directory")'),
    'community': ('Relevant communities and forums', '("industry community" OR "professional forum" OR "community resources")'),
    'association': ('Industry associations', '("industry association" OR "professional association" OR "member directory")'),
    'partner': ('Partner and supplier directories', '("partner directory" OR "become a partner" OR "supplier directory")'),
    'roundup': ('Expert roundups and contributor pages', '("expert roundup" OR "industry experts" OR "expert contributors")')
}

def _backlink_topic_from_url(website_url, domain):
    """Infer the site topic from its title and H1s; fall back to its domain."""
    try:
        req = Request(website_url, headers={
            'User-Agent': 'SEO-Master-Pro-Prospector/1.0 (+website-topic detection)',
            'Accept': 'text/html,application/xhtml+xml'
        })
        try:
            response = SAFE_OPENER.open(req, timeout=7)
        except HTTPError as exc:
            response = exc
        with response:
            if 'html' not in response.headers.get('Content-Type', '').lower():
                return domain.replace('.', ' ')
            raw = response.read(400000)
        parser = PageParser()
        parser.feed(raw.decode('utf-8', 'replace'))
        parser.close()
        title = ' '.join(' '.join(parser.title_parts).split()).strip()
        h1s = [' '.join(item.split()) for item in parser.headings[1][:2]]
        description = str(parser.meta.get('description') or '').strip()
        topic = re.sub(r'\s+', ' ', ' '.join([title] + h1s + ([description] if description else []))).strip()
        if topic:
            return topic[:240]
    except Exception:
        pass
    return domain.replace('.', ' ')



def _openpagescore_rows(payload):
    """Extract row arrays from documented or wrapped OpenPageScore JSON responses."""
    if not isinstance(payload, dict):
        return []
    for key in ('items', 'results', 'links', 'domains', 'data', 'rows', 'referring_domains'):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            return candidate
        if isinstance(candidate, dict):
            nested = _openpagescore_rows(candidate)
            if nested:
                return nested
    return []


def _normalize_openpagescore_link_rows(payload):
    """Normalize an OpenPageScore link export into unique referring-domain rows."""
    source_rows = payload if isinstance(payload, list) else _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if isinstance(item, str):
            domain = item.strip().lower().rstrip('.')
            item = {}
        elif isinstance(item, dict):
            domain = str(
                item.get('domain') or item.get('referring_domain') or
                item.get('linking_domain') or item.get('source_domain') or
                item.get('host') or ''
            ).strip().lower().rstrip('.')
        else:
            continue
        if not domain or domain in seen:
            continue
        seen.add(domain)
        rows.append({
            'domain': domain,
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen') or item.get('release')
        })
    return rows


def _openpagescore_export_links(domain: str):
    """Load and cache up to 50,000 referring domains from OpenPageScore's export."""
    now = datetime.now(timezone.utc).timestamp()
    cached = _OPENSCORE_EXPORT_CACHE.get(domain)
    if cached and now - cached['cached_at'] < _OPENSCORE_CACHE_TTL:
        return cached['data']

    url = 'https://openpagescore.com/export/links?' + urlencode({
        'domain': domain,
        'direction': 'in',
        'format': 'json',
        'limit': _OPENSCORE_EXPORT_LIMIT
    })
    req = Request(url, headers={
        'User-Agent': 'SEO-Master-Pro/1.2 (backlink export; source attribution: OpenPageScore)',
        'Accept': 'application/json'
    })
    try:
        with urlopen(req, timeout=45) as response:
            raw = response.read(25_000_000)
        payload = json.loads(raw.decode('utf-8-sig'))
    except HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(404, 'This domain was not found in the latest OpenPageScore/Common Crawl link releases.')
        if exc.code == 429:
            raise HTTPException(429, 'The free backlink data source is rate-limited. Please wait and try again.')
        raise HTTPException(502, f'OpenPageScore link export returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach the OpenPageScore link export. Please try again.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'The OpenPageScore link export returned unreadable JSON.')
    if not isinstance(payload, (dict, list)):
        raise HTTPException(502, 'The OpenPageScore link export returned an unexpected response.')

    rows = _normalize_openpagescore_link_rows(payload)
    if not rows and payload:
        raise HTTPException(502, 'The OpenPageScore export contained no recognizable referring-domain rows.')
    data = {
        'referring_domains': rows,
        'data_release': payload.get('release') or payload.get('data_release') if isinstance(payload, dict) else None,
        'provider_total': payload.get('total') if isinstance(payload, dict) else None,
        'export_limit': _OPENSCORE_EXPORT_LIMIT
    }
    _OPENSCORE_EXPORT_CACHE[domain] = {'cached_at': now, 'data': data}
    return data



@app.get('/api/backlink-finder')
def backlink_finder(url: str, request: FastAPIRequest, mode: str = 'existing',
                    competitors: str = '', limit: int = 100, offset: int = 0):
    """Find actual referring domains or competitor link-gap domains from OpenPageScore."""
    if mode not in {'existing', 'gap'}:
        raise HTTPException(400, 'Choose existing backlinks or competitor link gap.')
    try:
        target = _validate_public_backlink_target(url)
        target_domain = normalize_site_domain(target)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_public_backlink_rate_limit(request)
    limit = max(1, min(int(limit or 100), 1000))
    offset = max(0, min(int(offset or 0), _OPENSCORE_EXPORT_LIMIT))

    if mode == 'existing':
        # Keep the established metadata/count lookup and load the larger export
        # separately; the export cache prevents each "Generate more" click from
        # repeating the provider download.
        data = public_backlink_lookup(url=target_domain, limit=1000)
        export_data = _openpagescore_export_links(target_domain)
        all_rows = export_data['referring_domains']
        page_rows = all_rows[offset:offset + limit]
        total_count = data.get('referring_domains_total') or export_data.get('provider_total') or len(all_rows)
        try:
            total_count = int(total_count)
        except (TypeError, ValueError):
            total_count = len(all_rows)
        next_offset = offset + len(page_rows)
        has_more = next_offset < len(all_rows)
        return {
            'ok': True,
            'mode': 'existing',
            'target_domain': target_domain,
            'provider': 'OpenPageScore / Common Crawl',
            'data_release': data.get('data_release') or export_data.get('data_release'),
            'total_referring_domains': total_count,
            'total_exported_rows': len(all_rows),
            'referring_domains': page_rows,
            'offset': offset,
            'limit': limit,
            'next_offset': next_offset if has_more else None,
            'has_more': has_more,
            'export_limit': export_data.get('export_limit', _OPENSCORE_EXPORT_LIMIT),
            'export_capped': bool(len(all_rows) >= _OPENSCORE_EXPORT_LIMIT and total_count and total_count > len(all_rows)),
            'scope': 'Domain-level inbound links seen across the last four quarterly releases (about 12 months).',
            'page_level_urls_available': False,
            'notice': (
                'These are actual referring domains in the public Common Crawl link graph. '
                'This free dataset gives domains, not the exact source-page URLs or anchor text, '
                'and it is a sample of the web rather than a complete commercial backlink index. '
                'Generate more loads the next batch of recorded referring domains; it does not create or publish new links.'
            ),
            'source_url': 'https://openpagescore.com/api'
        }

    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor domain for link-gap discovery.')
    if len(raw_competitors) > 10:
        raise HTTPException(400, 'Enter no more than 10 competitor domains.')
    competitor_domains = []
    for raw in raw_competitors:
        try:
            candidate = normalize_site_domain(raw)
        except ValueError:
            raise HTTPException(400, f'Invalid competitor domain: {raw}')
        if candidate == target_domain or candidate in competitor_domains:
            continue
        competitor_domains.append(candidate)
    if not competitor_domains:
        raise HTTPException(400, 'Enter a competitor domain different from your own website.')

    payload = _openpagescore_get('linkgap', {
        'domain': target_domain,
        'competitor': ','.join(competitor_domains),
        'limit': limit
    })
    source_rows = _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if not isinstance(item, dict):
            continue
        domain = str(item.get('domain') or item.get('referring_domain') or '').strip().lower().rstrip('.')
        if not domain or domain == target_domain or domain in seen:
            continue
        seen.add(domain)
        links_to = item.get('links_to') or item.get('competitors') or []
        if isinstance(links_to, str):
            links_to = [links_to]
        rows.append({
            'domain': domain,
            'count': item.get('count') if item.get('count') is not None else len(links_to),
            'links_to': links_to if isinstance(links_to, list) else [],
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen')
        })
        if len(rows) >= limit:
            break
    total = payload.get('total') if isinstance(payload, dict) else None
    if total is None:
        total = len(rows)
    return {
        'ok': True,
        'mode': 'gap',
        'target_domain': target_domain,
        'competitors': competitor_domains,
        'provider': 'OpenPageScore / Common Crawl',
        'data_release': payload.get('release') if isinstance(payload, dict) else None,
        'total_results': total,
        'results': rows,
        'skipped_competitors': payload.get('skipped', []) if isinstance(payload, dict) else [],
        'notice': (
            'These domains already link to one or more selected competitors but were not found '
            'linking to your domain in this public graph. They are relevant outreach prospects, '
            'not guaranteed placements. The source provides referring domains, not the exact '
            'referring-page URLs or anchor text.'
        ),
        'source_url': 'https://openpagescore.com/api'
    }


@app.get('/api/backlink-prospects/direct')
def direct_backlink_prospects(url: str, category: str, country: str,
                              request: FastAPIRequest, topic: str = ''):
    if category not in _DIRECT_BACKLINK_CATEGORIES:
        raise HTTPException(400, 'Choose a valid backlink type.')
    allowed_countries = {
        'India', 'United States', 'United Kingdom', 'Canada',
        'Australia', 'Germany', 'Singapore', 'United Arab Emirates', 'Any'
    }
    if country not in allowed_countries:
        raise HTTPException(400, 'Choose a supported target country.')
    try:
        website_url, target_domain = _link_campaign_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_link_prospect_search_limit(request)
    detected_topic = str(topic or '').strip()[:180]
    if not detected_topic:
        detected_topic = _backlink_topic_from_url(website_url, target_domain)
    opportunity_type, search_operators = _DIRECT_BACKLINK_CATEGORIES[category]
    # Avoid quoting a long title/description as one exact phrase: keep a concise,
    # topic-relevant seed so the submission-site searches can return candidates.
    topic_tokens = re.findall(r'[A-Za-z0-9][A-Za-z0-9+.#-]*', detected_topic)
    topic_query = ' '.join(topic_tokens[:6]) or target_domain.replace('.', ' ')
    market = '' if country == 'Any' else country
    keyword = (topic_query + ' ' + search_operators + ' ' + market + ' -site:' + target_domain).strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    prospects, seen_domains = [], set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain) or domain in seen_domains:
            continue
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': parsed._replace(fragment='').geturl(),
            'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'backlink_type': opportunity_type,
            'source': provider,
            'placement_verified': False
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'target_website': website_url, 'target_domain': target_domain,
        'topic_detected': detected_topic, 'category': category,
        'backlink_type': opportunity_type, 'country': country, 'query': keyword,
        'google_search_url': 'https://www.google.com/search?q=' + quote(keyword, safe=''),
        'google_images_url': ('https://www.google.com/search?tbm=isch&q=' + quote(keyword, safe='')) if category == 'image' else None,
        'provider': provider,
        'google_api_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
        'provider_cost_usd': 0.0 if provider.startswith(('DuckDuckGo', 'Bing public RSS')) else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are websites discovered in public web search. They are potential submission platforms, not confirmed backlink placements or published backlinks. Check whether each site accepts your content type, permits an external link, and is relevant before submitting. Google links open the same search query directly in Google.'
    }


@app.get('/api/backlink-prospects/search')
def search_backlink_prospects(campaign_id: int, category: str = 'all',
                              request: FastAPIRequest = None):
    if category not in _LINK_PROSPECT_SEARCH_TYPES:
        raise HTTPException(400, 'Choose a valid backlink opportunity type.')
    c = db()
    campaign = c.execute(
        'SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)
    ).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')
    if request is not None:
        _check_link_prospect_search_limit(request)
    opportunity_type, terms = _LINK_PROSPECT_SEARCH_TYPES[category]
    niche = str(campaign['niche'] or campaign['site_domain']).strip()
    country = str(campaign['country'] or 'India').strip()
    if country.lower() == 'any':
        country = 'India'
    keyword = (f'"{niche}" {terms} {country}').strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    target_domain = str(campaign['site_domain'] or '').lower()
    prospects, seen_urls, seen_domains = [], set(), set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain):
            continue
        normalized_url = parsed._replace(fragment='').geturl()
        if normalized_url in seen_urls or domain in seen_domains:
            continue
        seen_urls.add(normalized_url)
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': normalized_url, 'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'opportunity_type': opportunity_type,
            'status': 'Prospect — review submission rules'
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'campaign_id': campaign_id,
        'target_website': campaign['website_url'], 'category': category,
        'opportunity_type': opportunity_type, 'country': country, 'query': keyword,
        'provider': provider,
        'provider_cost_usd': 0.0 if provider.startswith('DuckDuckGo') else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are relevant public web search results to review, not verified backlink placements. Check each website’s editorial and submission rules before outreach. No link is published automatically.'
    }



@app.get('/api/providers/status')
def provider_status():
    return {
        'ok': True,
        'keyword_suggestions': {
            'provider': 'Google Autocomplete',
            'available': True,
            'note': 'Phrase ideas only; not search-volume, CPC or difficulty metrics.'
        },
        'web_search': {
            'default_provider': 'DuckDuckGo HTML/Lite public search (free)',
            'fallback_provider': 'Bing public RSS search (free)',
            'optional_provider': 'SerpApi Google Search',
            'serpapi_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
            'note': 'SerpApi usage is controlled by the plan attached to the owner-provided key.'
        },
        'backlinks': {
            'public_provider': 'OpenPageScore / Common Crawl',
            'verified_site_provider': 'Bing Webmaster Tools API',
            'note': 'Free link graph and verified-site data do not equal a complete commercial live backlink index.'
        },
        'dataforseo_enabled': False,
        'paid_data_requests_enabled': False
    }


# Lightweight in-memory guardrails for the public free backlink lookup endpoint.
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
def free_backlink_lookup(url: str, request: FastAPIRequest):
    """Free public backlink overview. DataForSEO is deliberately not called."""
    _check_public_backlink_rate_limit(request)
    try:
        target = _validate_public_backlink_target(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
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
            'Free OpenPageScore/Common Crawl data. Referring-domain figures are based on a quarterly '
            'domain-level graph and are not individual backlink or referring-page totals. '
            'No DataForSEO paid request was sent.'
        ),
        'count_definition': free.get('count_definition'),
        'note': free.get('note')
    }
,
                value, flags=re.I
            )
            if match:
                locality = re.sub(r'\s+', ' ', match.group(1)).strip(' ,.-')
                city_value = city
                if locality.casefold() == city_value.casefold():
                    locality = ''
                location = (locality.title() + ', ' if locality else '') + city_value
                return value, match.start(), location, match.group(0).strip()
            match = re.search(
                r'\b(?:in|near|at)\s+(' + re.escape(city) + r')\s*
        service_text = chosen[:location_match.start()].strip(' ,:-')
        # If title uses "Best X" keep the modifier; never add unsupported superlatives.
        modifier_match = re.match(r'^(best|top|leading|trusted|professional)\s+(.+)$', service_text, flags=re.I)
        if modifier_match:
            modifier = modifier_match.group(1).title()
            service_text = modifier_match.group(2).strip()
            recommended = f'{modifier} {service_text} in {location_text}'
        else:
            recommended = f'{service_text} in {location_text}'
        pattern = 'Main service/topic + locality + city'
    else:
        recommended = chosen
        pattern = 'Main topic / target keyword'

    # Normalize sentence case without changing acronyms or brand styling more than necessary.
    recommended = re.sub(r'\s+', ' ', recommended).strip(' .,:;|-')
    if len(recommended) > 100:
        recommended = recommended[:97].rsplit(' ', 1)[0].rstrip(' ,;:-')
    if recommended and recommended[-1] in '.!?':
        recommended = recommended[:-1].rstrip()

    # Preserve an existing H1 only when it already expresses the target phrase cleanly.
    good_existing = (
        len(current) == 1
        and 3 <= len(current[0].split()) <= 14
        and len(_onpage_h1_tokens(current[0]).intersection(_onpage_h1_tokens(recommended)))
            >= max(2, min(5, len(_onpage_h1_tokens(recommended))))
        and current[0].casefold() == recommended.casefold()
    )
    if good_existing:
        recommended = current[0]
        reason = 'The existing H1 already matches the primary page topic and location naturally, so it has been retained.'
        rewritten = False
    elif not current:
        reason = 'No H1 was detected. This is a new, concise H1 built from the page’s main keyword and location signals.'
        rewritten = True
    elif len(current) > 1:
        reason = f'{len(current)} H1 headings were detected. Use one main H1 focused on the primary keyword and location.'
        rewritten = True
    else:
        reason = 'The previous H1 did not express the main target phrase clearly. This version uses the main keyword and location without adding section headings.'
        rewritten = True

    evidence = []
    if title_clean:
        evidence.append('SEO title: ' + title_clean)
    if current:
        evidence.append('Existing H1: ' + ' | '.join(current[:3]))
    if local_phrase:
        evidence.append('Detected local phrase: ' + location_match.group(0).strip())
    if suggestions:
        evidence.append('Related search suggestion checked: ' + suggestions[0])
    if not evidence:
        evidence.append('Built from the detected page topic.')
    return {
        'h1': recommended,
        'reason': reason,
        'basis': ' | '.join(evidence),
        'pattern': pattern,
        'rewritten': rewritten
    }



def _onpage_seo_draft(url, report):
    """Create a page-specific SEO pack using only signals observed in the fetched page."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower().removeprefix('www.')
    brand = re.sub(r'[-_.]+', ' ', host.split(':')[0].split('.')[0]).strip().title() or host
    h1_values = [str(item).strip() for item in report.get('h1') or [] if str(item).strip()]
    h2_values = [str(item).strip() for item in report.get('h2') or [] if str(item).strip()]
    h3_values = [str(item).strip() for item in report.get('h3') or [] if str(item).strip()]
    title_current = ' '.join(str(report.get('title') or '').split()).strip()
    topic = h1_values[0] if h1_values else title_current
    topic = re.split(r'\s+[|–—]\s+', topic)[0].strip()
    if not topic:
        slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
        topic = re.sub(r'[-_]+', ' ', slug).strip().title() if slug else brand
    topic = re.sub(r'\s+', ' ', topic).strip(' |–—:-')
    if len(topic) > 90:
        topic = topic[:87].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if not topic:
        topic = brand

    content_excerpt = ' '.join(str(report.get('content_excerpt') or '').split())
    sentences = [part.strip() for part in re.split(r'(?<=[.!?।])\s+', content_excerpt) if len(part.split()) >= 6]
    evidence_sentence = next((part for part in sentences if not part.lower().startswith(('home ', 'menu ', 'search ', 'skip to '))), '')
    if len(evidence_sentence) > 300:
        evidence_sentence = evidence_sentence[:297].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'

    suffix = ' | ' + brand
    if title_current and 15 <= len(title_current) <= 60 and topic.casefold() in title_current.casefold():
        recommended_title = title_current
    else:
        title_topic = topic
        available = max(8, 60 - len(suffix))
        if len(title_topic) > available:
            title_topic = title_topic[:available].rsplit(' ', 1)[0].rstrip(' ,;:-')
        candidate = title_topic + suffix
        recommended_title = candidate if len(candidate) <= 60 else title_topic[:60].rstrip()
    if not recommended_title:
        recommended_title = topic[:60]

    meta_current = ' '.join(str(report.get('description') or '').split()).strip()
    if evidence_sentence:
        meta_source = evidence_sentence
        if topic.casefold() not in meta_source.casefold():
            meta_source = topic + ': ' + meta_source
        recommended_meta = meta_source
    else:
        recommended_meta = f'{topic} — key information, important details and useful next steps.'
    if len(recommended_meta) > 160:
        recommended_meta = recommended_meta[:157].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if len(recommended_meta) < 70:
        extra = f' Learn more about {topic} and review the details on this page.'
        recommended_meta = (recommended_meta + extra)[:160]

    recommended_h1 = h1_values[0] if h1_values else topic
    h2_outline = h2_values[:8]
    if not h2_outline:
        h2_outline = [
            f'Overview of {topic}',
            f'Important details about {topic}',
            f'How to proceed with {topic}',
            'Frequently asked questions'
        ]
    elif not any('frequently asked' in item.casefold() or item.casefold().startswith('faq') for item in h2_outline):
        h2_outline.append('Frequently asked questions')
    h3_outline = h3_values[:10]
    if not h3_outline and h2_outline:
        h3_outline = [f'Key points to cover under {item}' for item in h2_outline[:4]]

    stop_words = {
        'the', 'and', 'for', 'with', 'from', 'this', 'that', 'there', 'their', 'your',
        'you', 'are', 'was', 'were', 'has', 'have', 'had', 'not', 'but', 'can',
        'will', 'would', 'could', 'should', 'about', 'into', 'onto', 'than', 'then',
        'when', 'where', 'what', 'which', 'who', 'why', 'how', 'all', 'any', 'our',
        'out', 'its', 'they', 'them', 'his', 'her', 'she', 'him', 'been', 'being',
        'also', 'more', 'most', 'some', 'such', 'only', 'other', 'these', 'those',
        'here', 'there', 'each', 'per', 'via', 'www', 'http', 'https', 'com',
        'home', 'page', 'site', 'official', 'latest', 'read', 'click'
    }
    source_for_terms = ' '.join([topic, title_current, ' '.join(h1_values), ' '.join(h2_values), content_excerpt[:1800]])
    words = re.findall(r'[^\W_]{3,}', source_for_terms.lower(), flags=re.UNICODE)
    term_counts = Counter(word for word in words if word not in stop_words and not word.isdigit())
    phrase_counts = Counter()
    for heading in [topic] + h2_values + h3_values:
        heading_words = [w for w in re.findall(r'[^\W_]{3,}', heading.lower(), flags=re.UNICODE) if w not in stop_words]
        if 2 <= len(heading_words) <= 5:
            phrase_counts[' '.join(heading_words)] += 4
    for size in (2, 3):
        for index in range(max(0, len(words) - size + 1)):
            phrase = words[index:index + size]
            if phrase[0] in stop_words or phrase[-1] in stop_words:
                continue
            if len(set(phrase)) == 1:
                continue
            phrase_counts[' '.join(phrase)] += 1
    secondary_keywords = []
    for phrase, _count in phrase_counts.most_common(30):
        if phrase.casefold() != topic.casefold() and phrase not in secondary_keywords:
            secondary_keywords.append(phrase)
        if len(secondary_keywords) >= 8:
            break
    if not secondary_keywords:
        secondary_keywords = [word for word, _count in term_counts.most_common(8) if word.casefold() != topic.casefold()]

    intent_text = ' '.join([topic, title_current, ' '.join(h2_values), content_excerpt[:900]]).lower()
    if re.search(r'\b(apply|register|signup|sign up|buy|book|download|login|log in|submit|order)\b', intent_text):
        search_intent = 'Transactional / action-oriented (inferred)'
    elif re.search(r'\b(price|cost|best|top|review|compare|vs|features)\b', intent_text):
        search_intent = 'Commercial investigation (inferred)'
    elif re.search(r'\b(what is|how to|guide|meaning|benefits|why|explained)\b', intent_text):
        search_intent = 'Informational (inferred)'
    else:
        search_intent = 'Review against the page purpose and target query'

    current_slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
    slug_source = re.sub(r'[^\w\s-]', '', topic.lower(), flags=re.UNICODE)
    recommended_slug = re.sub(r'[-\s]+', '-', slug_source).strip('-')[:75] or current_slug
    current_slug = current_slug or '(homepage)'

    intro = (
        f'{topic}. {evidence_sentence}'
        if evidence_sentence and evidence_sentence.casefold() != topic.casefold()
        else f'This page is about {topic}. Use the verified information already on the page to explain the topic, answer the visitor’s main question and provide a clear next step.'
    )
    if len(intro) > 550:
        intro = intro[:547].rsplit(' ', 1)[0].rstrip() + '…'

    images = report.get('image_items') or []
    image_alt_suggestions = []
    for image in images:
        if image.get('alt_present') and image.get('alt'):
            continue
        image_src = str(image.get('src') or '').strip()
        image_title = str(image.get('title') or '').strip()
        file_name = urlparse(image_src).path.rsplit('/', 1)[-1]
        file_stem = re.sub(r'\.[a-z0-9]{2,6}$', '', file_name, flags=re.I)
        file_words = re.sub(r'[-_]+', ' ', file_stem).strip()
        suggestion = image_title or (file_words if len(file_words) >= 4 else '')
        if suggestion:
            suggestion = f'{suggestion} — {topic}'
        else:
            suggestion = ''
        image_alt_suggestions.append({
            'image_url': image_src,
            'suggested_alt': suggestion,
            'note': 'Confirm the visible image before using this alt text. Leave alt empty for decorative images.'
        })
        if len(image_alt_suggestions) >= 20:
            break

    meta_keywords_current = str(report.get('meta_keywords') or '').strip()
    social_meta = report.get('social_meta') or {}
    canonical = str(report.get('canonical') or '').strip()
    schema = {
        '@context': 'https://schema.org',
        '@type': 'WebPage',
        'name': topic,
        'url': url,
        'description': recommended_meta
    }
    schema_jsonld = json.dumps(schema, ensure_ascii=False, indent=2)
    issues = []
    if not title_current:
        issues.append('Add a unique SEO title for this page.')
    elif len(title_current) > 60:
        issues.append('Review the long title and make the page topic clear near the beginning.')
    if not meta_current:
        issues.append('Add a unique meta description for this page.')
    elif len(meta_current) > 160:
        issues.append('Review the meta description for clarity and unnecessary repetition.')
    if not h1_values:
        issues.append('Add one clear, visible H1 that describes the main page topic.')
    elif len(h1_values) > 1:
        issues.append('Review the H1 hierarchy; keep the main page topic unmistakable.')
    if not h2_values:
        issues.append('Add descriptive section headings to organize the page for readers.')
    if int(report.get('word_count') or 0) < 120:
        issues.append('Review whether the page answers the visitor intent fully; there is no required Google word count.')
    if int(report.get('images_missing_alt') or 0) > 0:
        issues.append(f'Write descriptive alt text for {int(report.get("images_missing_alt") or 0)} informative image(s) missing the attribute.')
    if int(report.get('internal_links') or 0) < 2:
        issues.append('Add relevant contextual links to related pages where they genuinely help visitors.')
    if report.get('noindex'):
        issues.append('A noindex directive was detected. Confirm whether this page should appear in search before changing it.')
    if not canonical:
        issues.append('Review whether this page needs a canonical URL; it is useful for duplicate or similar URLs but not mandatory on every page.')

    return {
        'focus_keyword': topic,
        'secondary_keywords': secondary_keywords,
        'search_intent': search_intent,
        'source_excerpt': evidence_sentence or content_excerpt[:500],
        'recommended': {
            'title': recommended_title,
            'meta_description': recommended_meta,
            'slug': recommended_slug,
            'h1': recommended_h1,
            'intro_paragraph': intro,
            'h2_outline': h2_outline,
            'h3_outline': h3_outline,
            'faq_questions': [
                f'What should readers know about {topic}?',
                f'Who is {topic} relevant to?',
                f'What is the next step for someone interested in {topic}?'
            ],
            'image_alt_suggestions': image_alt_suggestions,
            'internal_link_suggestions': [],
            'og_title': recommended_title,
            'og_description': recommended_meta,
            'schema_jsonld': schema_jsonld
        },
        'issues': issues,
        'current': {
            'title': title_current,
            'meta_description': meta_current,
            'meta_keywords': meta_keywords_current,
            'og_title': social_meta.get('og:title') or '',
            'og_description': social_meta.get('og:description') or '',
            'h1': h1_values,
            'h2': h2_values,
            'h3': h3_values,
            'slug': current_slug,
            'canonical': canonical,
            'schema_types': report.get('schema_types') or [],
            'word_count': int(report.get('word_count') or 0),
            'noindex': bool(report.get('noindex'))
        }
    }

_ONPAGE_WRITER_CALLS = []
_ONPAGE_WRITER_PER_IP_PER_HOUR = 6


@app.get('/api/onpage-seo-writer')
def onpage_seo_writer(url: str, request: FastAPIRequest, max_pages: int = 50, country: str = 'in', language: str = 'en'):
    """Discover same-host pages and create editable on-page SEO drafts for each."""
    if max_pages < 1 or max_pages > 100:
        raise HTTPException(400, 'Choose a page limit from 1 to 100.')
    raw_url = (url or '').strip()
    if not raw_url or len(raw_url) > 2048:
        raise HTTPException(400, 'Enter your public website URL.')
    candidate = raw_url if re.match(r'^https?://', raw_url, flags=re.I) else 'https://' + raw_url
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public HTTP or HTTPS website URL.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    root_host = parsed.hostname.lower().removeprefix('www.')
    country = re.sub(r'[^a-z]', '', str(country or 'in').lower())[:2] or 'in'
    language = re.sub(r'[^a-z-]', '', str(language or 'en').lower())[:8] or 'en'
    start_url = parsed._replace(fragment='', query='').geturl()
    origin = f'{parsed.scheme}://{parsed.netloc}'
    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _ONPAGE_WRITER_CALLS
    _ONPAGE_WRITER_CALLS = [item for item in _ONPAGE_WRITER_CALLS if item['ts'] > now - 3600]
    if sum(1 for item in _ONPAGE_WRITER_CALLS if item['ip'] == ip) >= _ONPAGE_WRITER_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 6 on-page SEO crawls for the last 60 minutes. Please retry later.')
    _ONPAGE_WRITER_CALLS.append({'ts': now, 'ip': ip})

    sitemap_pages, sitemap_checks, robots_status = _onpage_sitemap_discovery(start_url, root_host)
    seed_urls = [start_url, origin + '/'] + sitemap_pages
    queued = []
    sources = {}
    seen = set()
    for item in seed_urls:
        scoped = _onpage_scoped_url(item, root_host)
        if scoped and scoped not in seen:
            seen.add(scoped)
            queued.append(scoped)
            sources[scoped] = 'Submitted URL' if scoped == start_url else ('XML sitemap' if scoped in sitemap_pages else 'Home page')
    pages = []
    failed_pages = []
    fetched_urls = set()
    max_discovered = 5000
    workers = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while queued and len(pages) + len(failed_pages) < max_pages:
            batch_size = min(workers, max_pages - len(pages) - len(failed_pages))
            batch = queued[:batch_size]
            del queued[:batch_size]
            results = list(pool.map(_onpage_fetch_one, batch))
            for requested_url, item in zip(batch, results):
                if not item.get('ok'):
                    failed_pages.append({'url': item['url'], 'error': item.get('error')})
                    continue
                final_page_url = item['url']
                if final_page_url in fetched_urls:
                    continue
                fetched_urls.add(final_page_url)
                report = item['report']
                draft = _onpage_seo_draft(final_page_url, report)
                pages.append({
                    'url': final_page_url,
                    'source': sources.get(requested_url, 'Internal link'),
                    'status': report.get('status'),
                    'score': report.get('score'),
                    'title': report.get('title') or '',
                    'description': report.get('description') or '',
                    'h1': report.get('h1') or [],
                    'h2': report.get('h2') or [],
                    'word_count': report.get('word_count') or 0,
                    'images_missing_alt': report.get('images_missing_alt') or 0,
                    'internal_links': report.get('internal_links') or 0,
                    'internal_urls': report.get('internal_urls') or [],
                    'canonical': report.get('canonical') or '',
                    'schema_types': report.get('schema_types') or [],
                    '_keyword_context': {
                        'title': report.get('title') or '',
                        'h1': (report.get('h1') or [])[:4],
                        'h2': (report.get('h2') or [])[:12],
                        'h3': (report.get('h3') or [])[:8],
                        'headings': (report.get('h2') or [])[:8] + (report.get('h3') or [])[:5],
                        'content_excerpt': report.get('content_excerpt') or ''
                    },
                    'draft': draft
                })
                for linked in report.get('internal_urls') or []:
                    scoped = _onpage_scoped_url(linked, root_host)
                    if scoped and _onpage_is_html_candidate(scoped) and scoped not in seen and len(seen) < max_discovered:
                        seen.add(scoped)
                        queued.append(scoped)
                        sources[scoped] = 'Internal link'
    # Fetch richer keyword ideas for each analyzed page without slowing the page-fetch loop.
    def enrich_page_keywords(page):
        context = page.pop('_keyword_context', {})
        draft = page.get('draft') or {}
        research = _onpage_keyword_research(
            draft.get('focus_keyword') or page.get('title') or page.get('url'),
            context.get('title') or page.get('title') or '',
            context.get('headings') or page.get('h2') or [],
            context.get('content_excerpt') or '',
            country=country,
            language=language
        )
        draft['keyword_research'] = research
        researched = [item['keyword'] for item in research.get('suggestions') or []]
        existing = [item for item in draft.get('secondary_keywords') or [] if item]
        draft['secondary_keywords'] = list(dict.fromkeys(researched + existing))[:30]
        h1_result = _onpage_recommend_h1(
            context.get('title') or page.get('title') or '',
            context.get('h1') or page.get('h1') or [],
            context.get('h2') or page.get('h2') or [],
            context.get('h3') or [],
            draft.get('focus_keyword') or page.get('title') or '',
            content=context.get('content_excerpt') or '',
            keyword_suggestions=research.get('suggestions') or []
        )
        recommended = draft.setdefault('recommended', {})
        recommended['h1'] = h1_result['h1']
        recommended['h1_reason'] = h1_result['reason']
        recommended['h1_basis'] = h1_result['basis']
        recommended['h1_pattern'] = h1_result['pattern']
        recommended['h1_rewritten'] = h1_result['rewritten']
        return page

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as keyword_pool:
        pages = list(keyword_pool.map(enrich_page_keywords, pages))

    # Suggest contextual links to other analyzed pages with overlapping page-topic terms.
    def topic_terms(value):
        return {
            word for word in re.findall(r'[^\W_]{3,}', str(value or '').lower(), flags=re.UNICODE)
            if word not in {'the', 'and', 'for', 'with', 'from', 'this', 'that', 'your', 'our', 'about', 'how', 'what', 'why', 'page', 'home', 'latest'}
        }
    for page in pages:
        page_terms = topic_terms(page.get('draft', {}).get('focus_keyword'))
        related = []
        for target in pages:
            if target['url'] == page['url']:
                continue
            target_terms = topic_terms(target.get('draft', {}).get('focus_keyword'))
            overlap = page_terms.intersection(target_terms)
            if not overlap:
                continue
            existing = target['url'] in set(page.get('internal_urls') or [])
            related.append({
                'target_url': target['url'],
                'anchor_text': target.get('draft', {}).get('focus_keyword') or target.get('title') or target['url'],
                'relationship': 'Related topic: ' + ', '.join(sorted(overlap)[:4]),
                'existing_link': existing,
                'relevance_terms': len(overlap)
            })
        related.sort(key=lambda item: (not item['existing_link'], -item['relevance_terms'], item['target_url']))
        page['draft']['recommended']['internal_link_suggestions'] = related[:5]

    # Mark repeated current titles/descriptions so duplicates are not overlooked.
    title_counts = Counter(item['title'].strip().casefold() for item in pages if item['title'].strip())
    description_counts = Counter(item['description'].strip().casefold() for item in pages if item['description'].strip())
    for item in pages:
        if item['title'].strip() and title_counts[item['title'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current title is duplicated across analyzed pages; create a distinct title.')
        if item['description'].strip() and description_counts[item['description'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current meta description is duplicated across analyzed pages; write a unique description.')
        if item['draft']['recommended']['title'].strip().casefold() == item['title'].strip().casefold() and item['draft']['issues']:
            # Keep an existing good title when no title rewrite is needed; issues explain remaining work.
            pass

    if not pages:
        details = failed_pages[:5]
        raise HTTPException(502, 'No pages could be analyzed. The site may block automated requests or return JavaScript-only pages. Details: ' + json.dumps(details, ensure_ascii=False))
    discovered_count = len(seen)
    limit_reached = len(pages) + len(failed_pages) >= max_pages and bool(queued)
    return {
        'ok': True,
        'site': origin,
        'root_host': root_host,
        'keyword_target': {'country': country, 'language': language},
        'summary': {
            'pages_analyzed': len(pages),
            'pages_discovered': discovered_count,
            'failed_pages': len(failed_pages),
            'pages_with_issues': sum(1 for item in pages if item['draft']['issues']),
            'pages_with_missing_title': sum(1 for item in pages if not item['title']),
            'pages_with_missing_description': sum(1 for item in pages if not item['description']),
            'pages_missing_h1': sum(1 for item in pages if not item.get('h1')),
            'pages_missing_alt': sum(1 for item in pages if int(item.get('images_missing_alt') or 0) > 0),
            'duplicate_titles': sum(1 for count in title_counts.values() if count > 1),
            'duplicate_descriptions': sum(1 for count in description_counts.values() if count > 1),
            'average_seo_score': round(sum(float(item.get('score') or 0) for item in pages) / len(pages), 1) if pages else 0,
            'google_keyword_suggestions': sum(len((item.get('draft', {}).get('keyword_research') or {}).get('suggestions') or []) for item in pages)
        },
        'crawl': {
            'page_limit': max_pages,
            'limit_reached': limit_reached,
            'sitemap_pages_found': len(sitemap_pages),
            'sitemaps_checked': sitemap_checks,
            'robots_txt_status': robots_status,
            'queued_not_yet_analyzed': len(queued),
            'coverage_note': (
                f'Analyzed {len(pages)} accessible HTML pages from sitemap and same-host links. '
                + (f'The {max_pages}-page limit was reached; {len(queued)} discovered URLs remain in the crawl queue.' if limit_reached else 'The discovered sitemap and link queue was exhausted.')
                + ' URLs requiring JavaScript rendering, blocked pages, query-string variants and pages absent from sitemaps or fetched links may not be included.'
            )
        },
        'pages': pages,
        'failed_pages': failed_pages
    }

def _calculate_audit_score(checks):
    """Normalize earned points over checks that genuinely apply to this page."""
    applicable = [item for item in checks if item.get('applicable', True)]
    available = sum(int(item.get('max_points') or 0) for item in applicable)
    earned = sum(int(item.get('points') or 0) for item in applicable)
    score = round((earned / available) * 100) if available else 0
    return score, earned, available, len(applicable)


def fetch(url, include_sitewide=True):
    url = (url or '').strip()
    if not url:
        raise ValueError('Enter a website URL.')
    if not re.match(r'^https?://', url, flags=re.I):
        url = 'https://' + url
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL.')
    validate_public_host(parsed.hostname)

    req = Request(url, headers={
        'User-Agent': 'SEOMasterProBot/1.1 (+technical SEO audit)',
        'Accept': 'text/html,application/xhtml+xml'
    })
    try:
        response = SAFE_OPENER.open(req, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read(2000000)
        final = response.geturl()
        status = getattr(response, 'status', None) or response.getcode()
        headers = response.headers
        ctype = headers.get('Content-Type', '')
        x_robots = headers.get('X-Robots-Tag', '') or ''

    if 'html' not in ctype.lower():
        raise ValueError(f'The URL returned HTTP {status} with Content-Type "{ctype or "unknown"}", not an HTML document.')

    parser = PageParser()
    parser.feed(raw.decode('utf-8', 'replace'))
    parser.close()

    title = ' '.join(parser.title_parts).strip()
    desc = parser.meta.get('description', '').strip()
    h1 = parser.headings[1]
    h2 = parser.headings[2]
    h3 = parser.headings[3]
    visible_text = ' '.join(parser.text)
    words = re.findall(r"[\w'-]+", visible_text)
    response_headers_robots = str(x_robots)
    robots_directives = ' '.join([
        parser.meta.get('robots', ''),
        parser.meta.get('googlebot', ''),
        response_headers_robots
    ]).lower()
    # "none" is a robots directive equivalent to "noindex, nofollow".
    robot_tokens = set(re.findall(r'[a-z_-]+', robots_directives))
    noindex = 'noindex' in robot_tokens or 'none' in robot_tokens
    nofollow = 'nofollow' in robot_tokens or 'none' in robot_tokens

    canonical_values = parser.canonical_hrefs
    canonical = urljoin(final, canonical_values[0]) if canonical_values else ''
    canonical_valid = True
    if canonical:
        canonical_parsed = urlparse(canonical)
        canonical_valid = canonical_parsed.scheme in ('http', 'https') and bool(canonical_parsed.hostname)

    final_host = (urlparse(final).hostname or '').lower()
    internal_links = 0
    external_links = 0
    internal_urls = []
    internal_seen = set()
    for href in parser.link_hrefs:
        target = urlparse(urljoin(final, href))
        if target.scheme in ('http', 'https') and target.hostname:
            if target.hostname.lower().removeprefix('www.') == final_host.lower().removeprefix('www.'):
                internal_links += 1
                normalized = target._replace(fragment='').geturl()
                if normalized not in internal_seen and len(internal_urls) < 300:
                    internal_seen.add(normalized)
                    internal_urls.append(normalized)
            else:
                external_links += 1

    viewport = parser.meta.get('viewport', '')
    viewport_mobile = bool(re.search(r'width\s*=\s*device-width', viewport, flags=re.I))
    lang = str(parser.html_attrs.get('lang') or '').strip()
    title_length = len(title)
    desc_length = len(desc)

    checks = []
    def add_check(name, passed, weight, evidence, advice, category, applicable=True):
        passed = bool(passed) if applicable else None
        checks.append({
            'name': name,
            'status': ('pass' if passed else 'warning') if applicable else 'not_applicable',
            'passed': passed,
            'applicable': bool(applicable),
            'points': weight if applicable and passed else 0,
            'max_points': weight,
            'evidence': str(evidence),
            'advice': advice if applicable and not passed else '',
            'category': category
        })

    # The 100-point framework is an internal diagnostic, not a Google score.
    # Optional checks are excluded from the denominator when they do not apply.
    add_check('HTTP response', 200 <= int(status) < 300, 15,
        f'HTTP {status}', 'The page should return a successful 2xx response to visitors and crawlers.', 'Crawlability')
    add_check('Indexing directive', not noindex, 15,
        ('No noindex directive found in returned HTML or X-Robots-Tag.' if not noindex else 'A noindex directive was found in robots meta or X-Robots-Tag.'),
        'Remove noindex only when this page is intended to appear in search results. Also review robots.txt and Search Console.', 'Indexability')
    add_check('HTTPS', urlparse(final).scheme.lower() == 'https', 10,
        f'Final URL: {final}', 'Serve the public page over HTTPS and redirect HTTP URLs to HTTPS.', 'Security')
    add_check('Mobile viewport', viewport_mobile, 10,
        (f'Viewport meta: {viewport}' if viewport else 'No viewport meta tag was found.'),
        'Add a viewport meta tag such as width=device-width, initial-scale=1.', 'Mobile')
    add_check('HTML title element', bool(title), 10,
        (f'Title element found ({title_length} characters): {title}' if title else 'No non-empty title element was found.'),
        'Add one descriptive title that clearly identifies this page.', 'Search appearance')
    add_check('Title length guidance', 15 <= title_length <= 60, 5,
        (f'{title_length} characters; the tool uses 15–60 characters as a practical review range.' if title else 'Not scored because no title was found.'),
        'Review whether the title is specific and concise. The 15–60 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(title))
    add_check('Meta description', bool(desc), 5,
        (f'Meta description found ({desc_length} characters): {desc}' if desc else 'No meta description was found.'),
        'Add a unique, accurate summary of the page. Search engines may choose a different snippet.', 'Search appearance')
    add_check('Meta description length guidance', 70 <= desc_length <= 160, 5,
        (f'{desc_length} characters; the tool uses 70–160 characters as a practical review range.' if desc else 'Not scored because no meta description was found.'),
        'Review whether the description summarizes the page clearly. The 70–160 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(desc))
    add_check('Primary H1 heading', len(h1) >= 1, 10,
        (f'{len(h1)} H1 heading(s) found: ' + ' | '.join(h1[:3])) if h1 else 'No H1 heading text was found in returned HTML.',
        'Add a clear main heading that describes the page. Multiple H1 elements are not automatically treated as an SEO error.', 'Content structure')
    add_check('HTML language', bool(lang), 5,
        (f'<html lang="{lang}">' if lang else 'The root html element has no lang attribute.'),
        'Set the correct language code on the root html element, for example lang="en" or lang="te".', 'Accessibility')
    add_check('Image alt coverage', parser.images_missing_alt == 0, 5,
        f'{parser.images} image(s) found; {parser.images_missing_alt} without an alt attribute; {parser.images_empty_alt} with an empty alt attribute.',
        'Add descriptive alt text to informative images. Keep alt="" for decorative images; an empty alt is not automatically an error.',
        'Accessibility', applicable=parser.images > 0)
    add_check('Canonical URL', canonical_valid, 5,
        (f'Canonical URL resolves to: {canonical}' if canonical else 'No canonical URL declared. This is optional for pages without duplicate or near-duplicate URLs.'),
        'Check that the canonical declaration resolves to the intended public URL.',
        'Indexability', applicable=bool(canonical))
    score, score_earned, score_available, scored_check_count = _calculate_audit_score(checks)
    not_applicable_check_count = len(checks) - scored_check_count

    observations = []
    if len(h1) > 1:
        observations.append({'name': 'Multiple H1 headings', 'status': 'info',
            'evidence': f'{len(h1)} H1 headings found: ' + ' | '.join(h1[:10]),
            'advice': 'Review the heading hierarchy for clarity. Multiple H1 elements are not automatically a Google penalty.'})
    if parser.title_count > 1:
        observations.append({'name': 'Multiple title elements', 'status': 'warning',
            'evidence': f'{parser.title_count} title elements were found.',
            'advice': 'Keep one clear title element in the document head.'})
    if canonical:
        observations.append({'name': 'Canonical URL', 'status': 'pass' if canonical_valid else 'warning',
            'evidence': canonical,
            'advice': '' if canonical_valid else 'The canonical URL could not be parsed as an absolute HTTP or HTTPS URL.'})
        if len(canonical_values) > 1:
            observations.append({'name': 'Multiple canonical declarations', 'status': 'warning',
                'evidence': f'{len(canonical_values)} canonical link elements were found.',
                'advice': 'Keep one canonical declaration unless you have a deliberate, tested reason otherwise.'})
    else:
        observations.append({'name': 'Canonical URL', 'status': 'info',
            'evidence': 'No canonical link element found.',
            'advice': 'A canonical tag is useful when duplicate or very similar URLs exist; it is not mandatory on every page.'})
    if title_length > 70:
        observations.append({'name': 'Long title text', 'status': 'info',
            'evidence': f'{title_length} characters.',
            'advice': 'Review whether the title is concise and specific. Google does not enforce a fixed character limit.'})
    if parser.meta_counts.get('description', 0) > 1:
        observations.append({'name': 'Multiple meta descriptions', 'status': 'warning',
            'evidence': f'{parser.meta_counts["description"]} description tags found.',
            'advice': 'Keep one accurate meta description for this page.'})
    observations.append({'name': 'Visible text length', 'status': 'info',
        'evidence': f'{len(words)} words were extracted from returned HTML.',
        'advice': 'There is no Google-recommended minimum word count. Review whether the content fully serves the visitor’s purpose.'})
    observations.append({'name': 'Heading outline', 'status': 'info',
        'evidence': f'H1: {len(h1)} · H2: {len(h2)} · H3: {len(h3)}',
        'advice': 'Use headings to organize the page for readers. The number of headings is not itself a ranking score.'})
    observations.append({'name': 'Links', 'status': 'info',
        'evidence': f'{len(parser.link_hrefs)} links with href attributes; {internal_links} internal and {external_links} external HTTP(S) links.',
        'advice': 'Check important internal links manually. This audit does not crawl every destination or evaluate anchor-text quality.'})

    valid_jsonld, invalid_jsonld, schema_types = _jsonld_summary(parser.jsonld_blocks)
    observations.append({
        'name': 'JSON-LD structured data syntax',
        'status': 'info' if not parser.jsonld_blocks else ('pass' if invalid_jsonld == 0 else 'warning'),
        'evidence': (f'{valid_jsonld} valid JSON-LD block(s), {invalid_jsonld} invalid block(s). Types: {", ".join(schema_types) if schema_types else "none detected"}.' if parser.jsonld_blocks else 'No application/ld+json block found in returned HTML.'),
        'advice': 'This checks JSON syntax only, not full Schema.org correctness or rich-result eligibility. Structured data is optional; validate supported markup with Google’s Rich Results Test.'
    })

    robots_result, sitemap_results = _robots_sitemap_info(final) if include_sitewide else ({'status': None, 'url': ''}, [])
    observations.append({
        'name': 'robots.txt',
        'status': 'info',
        'evidence': (f'Found at {robots_result.get("url")}.' if robots_result.get('status') == 200 else
            f'HTTP {robots_result.get("status") or "unavailable"}; this audit could not confirm a robots.txt response.'),
        'advice': 'Review robots.txt rules in Search Console if important pages are not being crawled. This basic check does not fully simulate Googlebot rule matching.'
    })
    for item in sitemap_results:
        observations.append({
            'name': 'XML sitemap',
            'status': 'info',
            'evidence': f'{item.get("kind")}: {item.get("url")} · HTTP {item.get("status")}' +
                (f' · {item.get("entries")} <loc> entries' if item.get('entries') is not None else ''),
            'advice': item.get('note') or 'A sitemap can help search engines discover canonical URLs; it does not guarantee indexing.'
        })

    return {
        'url': final, 'status': status, 'content_type': ctype,
        'score': score, 'score_label': 'On-page technical audit score',
        'score_earned': score_earned, 'score_available': score_available,
        'score_scored_checks': scored_check_count,
        'score_not_applicable_checks': not_applicable_check_count,
        'score_note': 'A 0–100 internal diagnostic normalized over applicable checks. No-image and optional canonical checks are not treated as automatic passes or failures. Title and description length ranges are heuristics, not Google limits. This is not a Google score or ranking prediction.',
        'checks': checks, 'observations': observations,
        'title': title, 'title_length': title_length, 'title_count': parser.title_count,
        'description': desc, 'description_length': desc_length,
        'meta_keywords': parser.meta.get('keywords', ''),
        'social_meta': parser.social_meta,
        'h1': h1, 'h2': h2[:50], 'h3': h3[:50],
        'word_count': len(words), 'content_excerpt': visible_text[:2400], 'internal_urls': internal_urls,
        'images': parser.images, 'image_items': parser.image_items[:100],
        'images_missing_alt': parser.images_missing_alt,
        'images_empty_alt': parser.images_empty_alt,
        'links': len(parser.link_hrefs), 'internal_links': internal_links, 'external_links': external_links,
        'canonical': canonical, 'robots_meta': parser.meta.get('robots', ''),
        'googlebot_meta': parser.meta.get('googlebot', ''), 'x_robots_tag': response_headers_robots,
        'noindex': noindex, 'nofollow': nofollow, 'viewport': viewport, 'language': lang,
        'hreflang_count': len(parser.hreflang),
        'jsonld_valid_blocks': valid_jsonld, 'jsonld_invalid_blocks': invalid_jsonld,
        'schema_types': schema_types, 'robots_txt_status': robots_result.get('status'),
        'sitemaps': sitemap_results,
        'audit_scope': 'The audit reads the HTML returned by the server. It does not execute JavaScript, crawl the whole site, test Core Web Vitals, verify Google indexing, or judge the factual usefulness of the content.',
        'limitations': [
            'JavaScript-rendered content may not appear in the HTML snapshot read by this audit.',
            'The checklist score is an internal diagnostic, not a Google ranking score.',
            'Use Search Console URL Inspection for Google’s live crawl/indexing view and PageSpeed Insights for performance/Core Web Vitals.'
        ]
    }


@app.api_route('/', methods=['GET','HEAD'], response_class=HTMLResponse)
def home(): return (BASE/'index.html').read_text(encoding='utf-8')
_TRAFFIC_TEST_CALLS = []
_TRAFFIC_TEST_MAX_PER_MINUTE = 20
_TRAFFIC_TEST_MAX_PER_DAY = 200

@app.get('/api/traffic-test/check')
def traffic_test_check(url: str, request: FastAPIRequest):
    """Perform one bounded HEAD availability check; never load page content or run browser scripts."""
    raw = (url or '').strip()
    if len(raw) > 2048:
        raise HTTPException(400, 'The website URL is too long.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    now = datetime.now(timezone.utc)
    minute_ago = now.timestamp() - 60
    day_key = now.date().isoformat()
    global _TRAFFIC_TEST_CALLS
    _TRAFFIC_TEST_CALLS = [stamp for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago - 86400]
    calls_last_minute = sum(1 for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago)
    if calls_last_minute >= _TRAFFIC_TEST_MAX_PER_MINUTE:
        raise HTTPException(429, 'The shared website-monitoring limit has been reached. Try again later.')
    calls_today = sum(1 for stamp in _TRAFFIC_TEST_CALLS if datetime.fromtimestamp(stamp, timezone.utc).date().isoformat() == day_key)
    if calls_today >= _TRAFFIC_TEST_MAX_PER_DAY:
        raise HTTPException(429, 'The shared daily website-monitoring limit has been reached.')
    _TRAFFIC_TEST_CALLS.append(now.timestamp())
    probe_url = candidate.split('#', 1)[0]
    started = datetime.now(timezone.utc).timestamp()
    req = Request(probe_url, headers={
        'User-Agent': 'SEO-Master-Pro-Monitor/1.0 (+single HEAD availability check)',
        'Accept': '*/*'
    }, method='HEAD')
    try:
        try:
            response = SAFE_OPENER.open(req, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            status = getattr(response, 'status', None) or response.getcode()
            final_url = response.geturl()
    except (URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, 'reason', None)
        message = str(reason or exc)[:180]
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': 'Could not reach the website: ' + message,
            'method': 'HEAD'
        }
    except Exception as exc:
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': str(exc)[:180], 'method': 'HEAD'
        }
    latency = round((datetime.now(timezone.utc).timestamp() - started) * 1000)
    passed = 200 <= int(status) < 400
    return {
        'ok': passed, 'url': probe_url, 'final_url': final_url,
        'status': int(status), 'latency_ms': latency,
        'message': 'Website responded to a HEAD request.' if passed else 'Website returned an HTTP error or unavailable status.',
        'method': 'HEAD'
    }


@app.api_route('/api/health', methods=['GET','HEAD'])
def health():
    return {'ok': True, 'product': 'SEO Master Pro', 'version': '1.0.0', 'render_commit': os.environ.get('RENDER_GIT_COMMIT', 'unknown')}

@app.api_route('/healthz', methods=['GET','HEAD'])
def healthz():
    return health()

def _wordpress_publisher_config():
    site = (os.environ.get('WP_PUBLISH_SITE_URL') or '').strip()
    username = (os.environ.get('WP_PUBLISH_USERNAME') or '').strip()
    app_password = (os.environ.get('WP_PUBLISH_APP_PASSWORD') or '').strip()
    if not site or not username or not app_password:
        raise HTTPException(
            503,
            'WordPress publishing is not configured. In Render → seo-master-pro → Environment, add WP_PUBLISH_SITE_URL, WP_PUBLISH_USERNAME and WP_PUBLISH_APP_PASSWORD for a WordPress website you own or are authorized to publish on. Then redeploy.'
        )
    try:
        base_url, _ = _link_campaign_url(site)
    except ValueError as exc:
        raise HTTPException(503, 'The configured WordPress publisher URL is invalid: ' + str(exc))
    parsed = urlparse(base_url)
    if parsed.scheme != 'https':
        raise HTTPException(503, 'The WordPress publishing connection must use HTTPS.')
    return base_url.rstrip('/') + '/', username, app_password

@app.post('/api/backlink-campaigns/{campaign_id}/wordpress-draft')
def create_wordpress_backlink_draft(campaign_id: int, data: dict, request: FastAPIRequest):
    expected_key = (os.environ.get('WP_PUBLISH_API_KEY') or '').strip()
    supplied_key = (request.headers.get('x-publisher-key') or '').strip()
    if not expected_key:
        raise HTTPException(
            503,
            'WordPress draft publishing is not enabled. Add WP_PUBLISH_API_KEY in Render Environment before using this feature.'
        )
    if not supplied_key or not __import__('hmac').compare_digest(supplied_key, expected_key):
        raise HTTPException(401, 'Publisher access key is missing or incorrect.')

    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')

    title = str(data.get('title') or '').strip()
    body = str(data.get('body') or '').strip()
    anchor = str(data.get('anchor_text') or campaign['site_domain']).strip()
    target_value = str(data.get('target_url') or campaign['website_url']).strip()
    if not title or len(title) > 180:
        raise HTTPException(400, 'Enter an article title of 1–180 characters.')
    if len(body) < 120 or len(body) > 20000:
        raise HTTPException(400, 'Article content must be between 120 and 20,000 characters.')
    if not anchor or len(anchor) > 180:
        raise HTTPException(400, 'Enter anchor text of 1–180 characters.')
    try:
        target_url, target_domain = _link_campaign_url(target_value)
    except ValueError as exc:
        raise HTTPException(400, 'Target page: ' + str(exc))
    if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
        raise HTTPException(400, 'The backlink target must belong to the website in this campaign.')

    publisher_url, username, app_password = _wordpress_publisher_config()
    # The editor receives plain text, converted safely to paragraphs. The outbound
    # backlink is always qualified as nofollow+sponsored to avoid passing ranking credit.
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n+', body) if part.strip()]
    safe_content = ''.join('<p>' + __import__('html').escape(part).replace('\n', '<br>') + '</p>' for part in paragraphs)
    safe_anchor = __import__('html').escape(anchor)
    safe_target = __import__('html').escape(target_url, quote=True)
    safe_content += (
        '<p>Related resource: <a href="' + safe_target +
        '" rel="nofollow sponsored">' + safe_anchor + '</a></p>'
    )
    api_url = urljoin(publisher_url, 'wp-json/wp/v2/posts')
    token = base64.b64encode((username + ':' + app_password.replace(' ', '')).encode('utf-8')).decode('ascii')
    payload = json.dumps({
        'title': title,
        'content': safe_content,
        'status': 'draft'
    }).encode('utf-8')
    req = Request(api_url, data=payload, method='POST', headers={
        'Authorization': 'Basic ' + token,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SEO-Master-Pro/1.0 (authorized WordPress draft publisher)'
    })
    try:
        with SAFE_OPENER.open(req, timeout=20) as response:
            response_data = json.loads(response.read(1_000_000).decode('utf-8'))
            http_status = response.getcode()
    except HTTPError as exc:
        try:
            error_data = json.loads(exc.read(500_000).decode('utf-8'))
            reason = error_data.get('message') or error_data.get('code') or str(exc)
        except Exception:
            reason = str(exc)
        raise HTTPException(502, 'WordPress rejected the draft request: ' + str(reason)[:300])
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not connect to the configured WordPress publisher. Check its URL and REST API availability.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'WordPress returned an unreadable response.')
    post_id = response_data.get('id')
    edit_url = publisher_url + 'wp-admin/post.php?post=' + str(post_id) + '&action=edit' if post_id else ''
    return {
        'ok': True,
        'post_id': post_id,
        'status': response_data.get('status') or 'draft',
        'link': response_data.get('link'),
        'edit_url': edit_url,
        'publisher': publisher_url.rstrip('/'),
        'http_status': http_status,
        'link_rel': 'nofollow sponsored',
        'message': 'Draft created in your configured WordPress publisher. Review it in WordPress before publishing.'
    }


_LINK_OPPORTUNITY_TYPES = {
    'Guest post', 'Resource page', 'Business listing', 'Industry association',
    'Partner / supplier', 'Community resource', 'Expert roundup', 'Other'
}
_LINK_OPPORTUNITY_STATUSES = {
    'To review', 'Contacted', 'Submitted', 'Approved', 'Published',
    'Rejected', 'No response'
}

def _link_campaign_url(value):
    raw = str(value or '').strip()
    if not raw or len(raw) > 2048:
        raise ValueError('Enter a valid public website URL.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise ValueError('Only standard HTTP/HTTPS ports are supported.')
    validate_public_host(parsed.hostname)
    host = parsed.hostname.lower().rstrip('.')
    domain = host[4:] if host.startswith('www.') else host
    clean_url = parsed._replace(fragment='').geturl()
    return clean_url, domain

def _link_campaign_payload(row):
    result = dict(row)
    result['opportunities'] = int(result.get('opportunities') or 0)
    result['published_count'] = int(result.get('published_count') or 0)
    result['referral_visits'] = int(result.get('referral_visits') or 0)
    return result

@app.post('/api/backlink-campaigns')
def create_link_campaign(data: dict):
    try:
        website_url, domain = _link_campaign_url(data.get('website_url'))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    campaign_name = str(data.get('campaign_name') or '').strip()[:120]
    niche = str(data.get('niche') or '').strip()[:120]
    country = str(data.get('country') or 'Any').strip()[:80]
    if not campaign_name:
        raise HTTPException(400, 'Enter a campaign name.')
    if not niche:
        niche = domain
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c = db()
    cur = c.execute(
        '''INSERT INTO backlink_campaigns
           (website_url,site_domain,campaign_name,niche,country,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?)''',
        (website_url, domain, campaign_name, niche, country, now, now)
    )
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (ident,)).fetchone()
    c.close()
    result = dict(row)
    result.update({'opportunities': 0, 'published_count': 0, 'referral_visits': 0})
    return result

@app.get('/api/backlink-campaigns')
def list_link_campaigns():
    c = db()
    rows = c.execute('''
        SELECT b.*,
          COUNT(o.id) AS opportunities,
          SUM(CASE WHEN o.status='Published' THEN 1 ELSE 0 END) AS published_count,
          SUM(CASE WHEN o.status='Published' THEN o.referral_visits ELSE 0 END) AS referral_visits
        FROM backlink_campaigns b
        LEFT JOIN backlink_opportunities o ON o.campaign_id=b.id
        GROUP BY b.id
        ORDER BY b.id DESC
        LIMIT 200
    ''').fetchall()
    c.close()
    return [_link_campaign_payload(row) for row in rows]

@app.get('/api/backlink-campaigns/{campaign_id}/opportunities')
def list_link_opportunities(campaign_id: int):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    rows = c.execute(
        'SELECT * FROM backlink_opportunities WHERE campaign_id=? ORDER BY id DESC LIMIT 500',
        (campaign_id,)
    ).fetchall()
    c.close()
    return [dict(row) for row in rows]

@app.post('/api/backlink-campaigns/{campaign_id}/opportunities')
def create_link_opportunity(campaign_id: int, data: dict):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    try:
        prospect_url, prospect_domain = _link_campaign_url(data.get('prospect_url'))
    except ValueError as exc:
        c.close()
        raise HTTPException(400, 'Prospect website: ' + str(exc))
    opportunity_type = str(data.get('opportunity_type') or 'Other').strip()
    if opportunity_type not in _LINK_OPPORTUNITY_TYPES:
        c.close()
        raise HTTPException(400, 'Choose a supported opportunity type.')
    prospect_name = str(data.get('prospect_name') or prospect_domain).strip()[:160]
    contact_email = str(data.get('contact_email') or '').strip()[:254]
    if contact_email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', contact_email):
        c.close()
        raise HTTPException(400, 'Enter a valid contact email address.')
    anchor_text = str(data.get('anchor_text') or '').strip()[:180]
    target_url = str(data.get('target_url') or campaign['website_url']).strip()
    if target_url:
        try:
            target_url, target_domain = _link_campaign_url(target_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Target page: ' + str(exc))
        if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
            c.close()
            raise HTTPException(400, 'The target page must belong to the website in this campaign.')
    notes = str(data.get('notes') or '').strip()[:2000]
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        cur = c.execute(
            '''INSERT INTO backlink_opportunities
               (campaign_id,prospect_name,prospect_url,opportunity_type,status,contact_email,
                anchor_text,target_url,notes,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (campaign_id, prospect_name, prospect_url, opportunity_type, 'To review',
             contact_email, anchor_text, target_url, notes, now, now)
        )
    except sqlite3.IntegrityError:
        c.close()
        raise HTTPException(409, 'This prospect URL is already saved in this campaign.')
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_opportunities WHERE id=?', (ident,)).fetchone()
    c.close()
    return dict(row)

@app.put('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def update_link_opportunity(campaign_id: int, opportunity_id: int, data: dict):
    c = db()
    row = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    if not row:
        c.close()
        raise HTTPException(404, 'Backlink opportunity not found.')
    status = str(data.get('status', row['status'])).strip()
    if status not in _LINK_OPPORTUNITY_STATUSES:
        c.close()
        raise HTTPException(400, 'Choose a valid opportunity status.')
    published_url = str(data.get('published_url', row['published_url']) or '').strip()
    if published_url:
        try:
            published_url, _ = _link_campaign_url(published_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Published link: ' + str(exc))
    try:
        referral_visits = int(data.get('referral_visits', row['referral_visits']) or 0)
    except (TypeError, ValueError):
        c.close()
        raise HTTPException(400, 'Referral visits must be a whole number.')
    if referral_visits < 0 or referral_visits > 10000000:
        c.close()
        raise HTTPException(400, 'Referral visits must be between 0 and 10,000,000.')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c.execute(
        '''UPDATE backlink_opportunities
           SET status=?,published_url=?,referral_visits=?,updated_at=?
           WHERE id=? AND campaign_id=?''',
        (status, published_url, referral_visits, now, opportunity_id, campaign_id)
    )
    c.commit()
    updated = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    c.close()
    return dict(updated)

@app.delete('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def delete_link_opportunity(campaign_id: int, opportunity_id: int):
    c = db()
    cur = c.execute(
        'DELETE FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    )
    c.commit()
    c.close()
    if cur.rowcount == 0:
        raise HTTPException(404, 'Backlink opportunity not found.')
    return {'deleted': True}

_KEYWORD_STOP_WORDS = {
    'a', 'an', 'and', 'are', 'as', 'at', 'by', 'for', 'from', 'in', 'is',
    'it', 'of', 'on', 'or', 'the', 'to', 'with'
}

_KEYWORD_SEED_TYPO_FIXES = {
    'inetriors': 'interiors'
}

def _keyword_correct_seed_phrase(value):
    """Correct known frequent transposition typos before querying autocomplete."""
    return re.sub(
        r'[a-z0-9]+',
        lambda match: _KEYWORD_SEED_TYPO_FIXES.get(match.group(0).lower(), match.group(0)),
        str(value or ''),
        flags=re.I
    )

def _keyword_core_tokens(value):
    return [token for token in re.findall(r'[a-z0-9]+', str(value or '').lower())
            if token not in _KEYWORD_STOP_WORDS]

def _keyword_token_roots(token):
    roots={token}
    if len(token)>4 and token.endswith('ies'):
        roots.add(token[:-3]+'y')
    if len(token)>3 and token.endswith('s'):
        roots.add(token[:-1])
    if len(token)>5 and token.endswith('es'):
        roots.add(token[:-2])
    return roots

def _keyword_typo_distance_one(left, right):
    """Allow one clear typo, including an adjacent transposition, in long seed words."""
    left=str(left or '').lower()
    right=str(right or '').lower()
    if left == right or min(len(left),len(right)) < 6 or abs(len(left)-len(right)) > 1:
        return False
    if len(left) == len(right):
        mismatch=[i for i,(a,b) in enumerate(zip(left,right)) if a != b]
        if len(mismatch) == 1:
            return True
        if len(mismatch) == 2:
            i,j=mismatch
            return j == i+1 and left[i] == right[j] and left[j] == right[i]
        return False
    short,long=(left,right) if len(left)<len(right) else (right,left)
    i=j=0
    edits=0
    while i<len(short) and j<len(long):
        if short[i] == long[j]:
            i+=1
            j+=1
        else:
            edits+=1
            j+=1
            if edits>1:
                return False
    return True


def _keyword_token_match(seed_token, candidate_tokens):
    seed_roots=_keyword_token_roots(seed_token)
    for token in candidate_tokens:
        if seed_roots.intersection(_keyword_token_roots(token)):
            return True, None
    for token in candidate_tokens:
        if _keyword_typo_distance_one(seed_token, token):
            return True, token
    return False, None


def _keyword_token_matches(seed_token, candidate_tokens):
    return _keyword_token_match(seed_token, candidate_tokens)[0]

@app.get('/api/keywords')
def keywords(q:str, country:str='in', language:str='en', limit:int=80, batch:int=0):
    q=re.sub(r'\s+', ' ', str(q or '')).strip()
    original_q=q
    q=_keyword_correct_seed_phrase(q)
    initial_correction=q if q.casefold()!=original_q.casefold() else None
    if len(q)<2:
        raise HTTPException(400,'Enter at least 2 characters.')
    limit=max(1,min(limit,150))
    batch=max(0,min(int(batch or 0),25))
    country=re.sub('[^a-z]','',country.lower())[:2] or 'in'
    language=re.sub('[^a-z-]','',language.lower())[:8] or 'en'

    seed_tokens=_keyword_core_tokens(q)
    if not seed_tokens:
        seed_tokens=re.findall(r'[a-z0-9]+',q.lower())
    if len(seed_tokens)>8:
        seed_tokens=seed_tokens[:8]

    # Each batch uses a different set of autocomplete probes. The seed phrase
    # remains in every probe, and results are filtered against its core terms.
    if batch == 0:
        suffixes=list('abcdefghijklmnopqrstuvwxyz')
        queries=[q] + [q+' '+letter for letter in suffixes] + [
            q+' in '+('india' if country=='in' else country),
            q+' near me', q+' for beginners', q+' price', q+' course'
        ]
    else:
        # Each click explores a different useful search-intent expansion,
        # rather than generating artificial letter-only phrases.
        modifiers=['for','in','with','best','price','free','tools','jobs',
                   'course','examples','services','benefits','training',
                   'salary','reviews','online','near me','how to']
        modifier=modifiers[(batch-1)%len(modifiers)]
        queries=[q+' '+modifier+' '+letter for letter in 'abcdefghijklmnopqrstuvwxyz']

    def suggest(term):
        try:
            u=f'https://suggestqueries.google.com/complete/search?client=firefox&hl={quote(language)}&gl={quote(country)}&q={quote(term)}'
            req=Request(u,headers={'User-Agent':'Mozilla/5.0','Accept':'application/json'})
            with urlopen(req,timeout=4) as response:
                data=json.loads(response.read().decode('utf-8','replace'))
            return [str(value).strip() for value in (data[1] if isinstance(data,list) and len(data)>1 else [])
                    if value and str(value).strip()]
        except Exception:
            return []

    collected=[]
    seen=set()
    typo_corrections={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for suggestions in pool.map(suggest,queries):
            for candidate in suggestions:
                key=re.sub(r'\s+',' ',candidate).strip()
                folded=key.casefold()
                if not key or folded==q.casefold() or folded in seen:
                    continue
                candidate_tokens=_keyword_core_tokens(key)
                matches=[_keyword_token_match(token,candidate_tokens) for token in seed_tokens]
                if not all(match[0] for match in matches):
                    continue
                if len(key)>120 or len(candidate_tokens)<len(seed_tokens):
                    continue
                for seed_token,match in zip(seed_tokens,matches):
                    if match[1] and seed_token not in typo_corrections:
                        typo_corrections[seed_token]=match[1]
                seen.add(folded)
                collected.append(key)
                if len(collected)>=limit:
                    break
            if len(collected)>=limit:
                break

    corrected_query=re.sub(
        r'[A-Za-z0-9]+',
        lambda match: typo_corrections.get(match.group(0).lower(),match.group(0)),
        q
    )
    if corrected_query.casefold()==q.casefold():
        corrected_query=initial_correction

    rows=[]
    for candidate in collected:
        low=candidate.casefold()
        words=len(candidate.split())
        intent=('Informational' if any(term in low for term in
                ('how to','what is','why ','guide','meaning','tips','examples'))
                else ('Transactional' if any(term in low for term in
                ('buy','price','hire','service','order','near me','course','jobs'))
                else 'Commercial'))
        rows.append({
            'keyword':candidate,'words':words,'intent':intent,
            'source':'Google autocomplete','volume':None,'difficulty':None,'cpc':None,
            'volume_label':'Provider not connected','difficulty_label':'Provider not connected'
        })

    return {
        'query':q,'corrected_query':corrected_query,
        'country':country,'language':language,'batch':batch,
        'probe_count':len(queries),'count':len(rows),'keywords':rows,
        'notice':(
            'Suggestions are filtered to keep the main words from your search phrase. '
            'Generate more to fetch another suggestion batch. Monthly search volume and SEO difficulty '
            'need a keyword metrics provider; Google autocomplete does not supply those figures, so this tool does not invent them.'
        )
    }

@app.get('/api/audit')
def audit(url:str):
    try:return fetch(url)
    except Exception as e: raise HTTPException(400, str(e) if isinstance(e, ValueError) else 'Could not fetch this page. It may block automated requests or be temporarily unavailable.')


_COMPETITOR_COMPARE_CALLS = []
_COMPETITOR_COMPARE_PER_IP_PER_HOUR = 15


def _compare_public_page(url):
    """Fetch one page and turn ordinary fetch errors into a comparable result."""
    try:
        report = fetch(url)
        parsed = urlparse(report.get('url') or url)
        return {
            'ok': True,
            'url': report.get('url') or url,
            'domain': (parsed.hostname or '').lower().removeprefix('www.'),
            'score': report.get('score'),
            'score_label': report.get('score_label'),
            'status': report.get('status'),
            'report': report
        }
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Could not fetch this page. It may block automated requests or be temporarily unavailable.'
        )
        return {'ok': False, 'url': url, 'domain': (urlparse(url).hostname or '').lower().removeprefix('www.'), 'error': message}


def _competitor_compare_fields(report):
    """Comparable page facts; informational counts are not treated as ranking scores."""
    return [
        {'name': 'Page title', 'value': report.get('title') or 'Missing'},
        {'name': 'Title length', 'value': report.get('title_length', 0)},
        {'name': 'Title element count', 'value': report.get('title_count', 0)},
        {'name': 'Meta description', 'value': report.get('description') or 'Missing'},
        {'name': 'Meta description length', 'value': report.get('description_length', 0)},
        {'name': 'H1 headings', 'value': report.get('h1') or []},
        {'name': 'H2 headings', 'value': report.get('h2') or []},
        {'name': 'H3 headings', 'value': report.get('h3') or []},
        {'name': 'Visible words in returned HTML', 'value': report.get('word_count', 0)},
        {'name': 'Canonical URL', 'value': report.get('canonical') or 'Not set'},
        {'name': 'Mobile viewport', 'value': report.get('viewport') or 'Missing'},
        {'name': 'HTML language', 'value': report.get('language') or 'Missing'},
        {'name': 'Images', 'value': report.get('images', 0)},
        {'name': 'Images missing alt attribute', 'value': report.get('images_missing_alt', 0)},
        {'name': 'Links with href', 'value': report.get('links', 0)},
        {'name': 'Internal links', 'value': report.get('internal_links', 0)},
        {'name': 'External links', 'value': report.get('external_links', 0)},
        {'name': 'Hreflang declarations', 'value': report.get('hreflang_count', 0)},
        {'name': 'Valid JSON-LD blocks', 'value': report.get('jsonld_valid_blocks', 0)},
        {'name': 'Invalid JSON-LD blocks', 'value': report.get('jsonld_invalid_blocks', 0)},
        {'name': 'Detected schema types', 'value': report.get('schema_types') or []},
        {'name': 'robots.txt HTTP status', 'value': report.get('robots_txt_status')},
        {'name': 'Sitemap observations', 'value': [
            {
                'kind': item.get('kind'),
                'status': item.get('status'),
                'entries': item.get('entries'),
                'url': item.get('url')
            } for item in report.get('sitemaps') or []
        ]}
    ]


@app.get('/api/competitor-compare')
def competitor_compare(url: str, competitors: str, request: FastAPIRequest):
    """Compare one owned/reference page with up to five competitor pages using the same HTML audit."""
    own_url = (url or '').strip()
    if not own_url or len(own_url) > 2048:
        raise HTTPException(400, 'Enter your own public website page URL.')
    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor page URL.')
    if len(raw_competitors) > 5:
        raise HTTPException(400, 'Compare up to five competitor page URLs at a time.')

    # Normalize schemes and reject malformed URLs before launching network requests.
    def normalize_page_url(value):
        candidate = value if re.match(r'^https?://', value, flags=re.I) else 'https://' + value
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Enter a valid public HTTP or HTTPS page URL: ' + value)
        if parsed.port and parsed.port not in (80, 443):
            raise ValueError('Only standard HTTP/HTTPS ports are supported: ' + value)
        return parsed._replace(fragment='').geturl(), parsed.hostname.lower().removeprefix('www.')

    try:
        own_url, own_domain = normalize_page_url(own_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    competitor_urls, seen_domains = [], {own_domain}
    for raw in raw_competitors:
        if len(raw) > 2048:
            raise HTTPException(400, 'A competitor URL is too long.')
        try:
            candidate, domain = normalize_page_url(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if domain in seen_domains:
            continue
        seen_domains.add(domain)
        competitor_urls.append(candidate)
    if not competitor_urls:
        raise HTTPException(400, 'Enter competitor domains different from your own website.')

    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _COMPETITOR_COMPARE_CALLS
    _COMPETITOR_COMPARE_CALLS = [
        item for item in _COMPETITOR_COMPARE_CALLS
        if item['ts'] > now - 3600
    ]
    recent_ip = sum(1 for item in _COMPETITOR_COMPARE_CALLS if item['ip'] == ip)
    if recent_ip >= _COMPETITOR_COMPARE_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 15 competitor comparisons for the last 60 minutes. Please retry later.')
    _COMPETITOR_COMPARE_CALLS.append({'ts': now, 'ip': ip})

    # Fetch in parallel so a comparison does not wait for each site one by one.
    urls = [own_url] + competitor_urls
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(urls))) as pool:
        results = list(pool.map(_compare_public_page, urls))
    own = results[0]
    if not own.get('ok'):
        raise HTTPException(400, 'Could not analyze your page: ' + own.get('error', 'Unknown fetch error'))

    sites = [own] + results[1:]
    usable_competitors = [site for site in sites[1:] if site.get('ok')]
    if not usable_competitors:
        errors = [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:]
        ]
        raise HTTPException(502, 'None of the competitor pages could be analyzed. Check the URLs or try pages that allow public access. Details: ' + json.dumps(errors, ensure_ascii=False))

    own_report = own['report']
    own_checks = {item.get('name'): item for item in own_report.get('checks') or []}
    comparison_names = []
    comparison_category = {}
    for item in own_report.get('checks') or []:
        name = item.get('name')
        if name and name not in comparison_names:
            comparison_names.append(name)
            comparison_category[name] = item.get('category') or 'Other'
    for site in usable_competitors:
        for item in (site['report'].get('checks') or []):
            name = item.get('name')
            if name and name not in comparison_names:
                comparison_names.append(name)
                comparison_category[name] = item.get('category') or 'Other'

    check_comparison, gaps, competitor_passes = [], [], []
    for name in comparison_names:
        yours = own_checks.get(name)
        peer_items = []
        for site in usable_competitors:
            peer = next((item for item in site['report'].get('checks') or [] if item.get('name') == name), None)
            peer_items.append({
                'url': site['url'], 'domain': site['domain'],
                'status': (peer or {}).get('status', 'not_returned'),
                'applicable': (peer or {}).get('applicable'),
                'passed': (peer or {}).get('passed'),
                'evidence': (peer or {}).get('evidence', 'Not returned'),
                'advice': (peer or {}).get('advice', '')
            })
        competitor_winners = [item for item in peer_items if item['status'] == 'pass']
        your_status = (yours or {}).get('status', 'not_returned')
        row = {
            'name': name,
            'category': comparison_category.get(name, 'Other'),
            'yours': {
                'status': your_status,
                'applicable': (yours or {}).get('applicable'),
                'passed': (yours or {}).get('passed'),
                'evidence': (yours or {}).get('evidence', 'Not returned'),
                'advice': (yours or {}).get('advice', '')
            },
            'competitors': peer_items,
            'competitors_passed': len(competitor_winners),
            'gap': bool(competitor_winners) and your_status != 'pass',
            'optional_on_yours': your_status == 'not_applicable'
        }
        check_comparison.append(row)
        if row['gap']:
            gaps.append({
                'name': name,
                'category': row['category'],
                'your_status': your_status,
                'your_evidence': row['yours']['evidence'],
                'your_advice': row['yours']['advice'],
                'competitors_with_pass': [
                    {'domain': item['domain'], 'url': item['url'], 'evidence': item['evidence']}
                    for item in competitor_winners
                ],
                'note': ('Not applicable on your page, but present/passing on a competitor page; review whether it fits your page.' if row['optional_on_yours'] else 'One or more analyzed competitors pass this check while your page does not.')
            })
        elif competitor_winners and your_status == 'pass':
            competitor_passes.append(name)

    # Compare optional observations separately; absence is a review opportunity,
    # not a technical failure or a ranking guarantee.
    observation_names = []
    for item in own_report.get('observations') or []:
        if item.get('name') and item['name'] not in observation_names:
            observation_names.append(item['name'])
    for site in usable_competitors:
        for item in site['report'].get('observations') or []:
            if item.get('name') and item['name'] not in observation_names:
                observation_names.append(item['name'])
    optional_comparison = []
    for name in observation_names:
        own_item = next((item for item in own_report.get('observations') or [] if item.get('name') == name), None)
        peers = []
        for site in usable_competitors:
            item = next((x for x in site['report'].get('observations') or [] if x.get('name') == name), None)
            if item:
                peers.append({
                    'domain': site['domain'], 'url': site['url'],
                    'status': item.get('status', 'info'),
                    'evidence': item.get('evidence', ''),
                    'advice': item.get('advice', '')
                })
        optional_comparison.append({
            'name': name,
            'yours_present': bool(own_item),
            'your_evidence': (own_item or {}).get('evidence', 'Not observed on your page'),
            'competitors': peers,
            'competitor_only': bool(peers) and not own_item
        })

    # Content differences that can be acted on: competitor headings/schema types
    # absent from the reference page. Word counts are context only, not targets.
    own_h2 = set(str(x).strip().casefold() for x in own_report.get('h2') or [])
    own_h3 = set(str(x).strip().casefold() for x in own_report.get('h3') or [])
    own_schema = set(str(x).strip().casefold() for x in own_report.get('schema_types') or [])
    content_gaps = []
    for site in usable_competitors:
        report = site['report']
        headings = [
            {'level': 'H1', 'text': value}
            for value in report.get('h1') or []
            if str(value).strip().casefold() not in set(str(x).strip().casefold() for x in own_report.get('h1') or [])
        ] + [
            {'level': 'H2', 'text': value}
            for value in report.get('h2') or [] if str(value).strip().casefold() not in own_h2
        ] + [
            {'level': 'H3', 'text': value}
            for value in report.get('h3') or [] if str(value).strip().casefold() not in own_h3
        ]
        schemas = [
            value for value in report.get('schema_types') or []
            if str(value).strip().casefold() not in own_schema
        ]
        if headings or schemas:
            content_gaps.append({
                'competitor': site['domain'],
                'url': site['url'],
                'headings_missing_on_yours': headings,
                'schema_types_missing_on_yours': schemas
            })

    fields = _competitor_compare_fields(own_report)
    field_comparison = []
    for field in fields:
        name = field['name']
        key = name
        row = {'name': name, 'yours': field['value'], 'competitors': []}
        field_key_by_name = {
            'Page title': 'title', 'Title length': 'title_length', 'Title element count': 'title_count',
            'Meta description': 'description', 'Meta description length': 'description_length',
            'H1 headings': 'h1', 'H2 headings': 'h2', 'H3 headings': 'h3',
            'Visible words in returned HTML': 'word_count', 'Canonical URL': 'canonical',
            'Mobile viewport': 'viewport', 'HTML language': 'language', 'Images': 'images',
            'Images missing alt attribute': 'images_missing_alt', 'Links with href': 'links',
            'Internal links': 'internal_links', 'External links': 'external_links',
            'Hreflang declarations': 'hreflang_count', 'Valid JSON-LD blocks': 'jsonld_valid_blocks',
            'Invalid JSON-LD blocks': 'jsonld_invalid_blocks', 'Detected schema types': 'schema_types',
            'robots.txt HTTP status': 'robots_txt_status', 'Sitemap observations': 'sitemaps'
        }
        data_key = field_key_by_name[name]
        row['competitors'] = [
            {'domain': site['domain'], 'url': site['url'], 'value': site['report'].get(data_key)}
            for site in usable_competitors
        ]
        field_comparison.append(row)

    return {
        'ok': True,
        'own_page': {'url': own['url'], 'domain': own['domain'], 'score': own['score'], 'status': own['status']},
        'competitors': [
            {'url': site['url'], 'domain': site['domain'], 'score': site['score'], 'status': site['status']}
            for site in usable_competitors
        ],
        'failed_competitors': [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:] if not site.get('ok')
        ],
        'summary': {
            'competitors_requested': len(competitor_urls),
            'competitors_analyzed': len(usable_competitors),
            'technical_gaps': len(gaps),
            'competitor_passes': len(competitor_passes),
            'optional_comparisons': len(optional_comparison),
            'content_gap_pages': len(content_gaps)
        },
        'check_comparison': check_comparison,
        'technical_gaps': gaps,
        'optional_comparisons': optional_comparison,
        'content_gaps': content_gaps,
        'field_comparison': field_comparison,
        'score_note': 'The score is an internal on-page diagnostic calculated over applicable checks. It is not a Google ranking score. Competitor differences are observations from returned server HTML, not proof that a feature causes higher rankings.',
        'audit_scope': 'This compares the exact page URLs entered. It does not crawl entire websites, inspect private analytics/Search Console data, execute JavaScript, or measure Core Web Vitals.'
    }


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


def _backlink_source_page_type(url, title='', page_text=''):
    """Classify a submitted URL; this is a URL/content category, not an approval verdict."""
    parsed = urlparse(str(url or ''))
    path = (parsed.path or '').lower()
    query = (parsed.query or '').lower()
    host = (parsed.hostname or '').lower()
    title_text = str(title or '').lower()
    body = str(page_text or '').lower()

    if any(token in path for token in ('/payment.php', '/submit-link-result/', '/submitted.php', '/success')):
        return 'Submission confirmation / payment page'
    if (any(token in path for token in ('/submit', '/cgi-bin/', '/request-review', '/add-url', '/add-site'))
            or 'submit=' in query):
        return 'Submission / review form'
    if any(token in query for token in ('q=', 'query=', 'search=')) or path.endswith('/web/q'):
        return 'Search results / query page'
    if re.search(r'/listings?\d+', path) or '/listing' in path:
        return 'Directory listing page'
    if any(token in path for token in ('/story/', '/article/', '/post/', '/answer/')) or any(
            token in host for token in ('tumblr.com', 'blogspot.', 'blogfreely.net', 'justpaste.it',
                                        'quora.com', 'blogpixi.com', 'bloggip.com', 'blogdemls.com',
                                        'shoutmyblog.com', 'ouyawiki.com')):
        return 'Article / blog / social post'
    if any(token in path for token in ('/members/', '/member/', '/profile/')):
        return 'Profile / member page'
    if any(phrase in title_text for phrase in ('submit your site', 'submit your link', 'add your website', 'add url')):
        return 'Submission / review form'
    if any(phrase in body[:18000] for phrase in ('submit your website', 'submit your link', 'add your website')):
        return 'Submission / review form'
    return 'Other page / needs review'


def _backlink_decode_text(raw):
    for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError('Could not decode this file as text.')

def _backlink_header_row_score(values):
    cells = [' '.join(re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).split()) for value in values]
    score = 0
    for cell in cells:
        if not cell:
            continue
        if cell in {'url', 'page url', 'source', 'from'}:
            score = max(score, 10)
        if any(phrase in cell for phrase in ('submitted link', 'submitted url', 'submitted page', 'listing url', 'submission url')):
            score = max(score, 13)
        if (any(word in cell for word in ('source', 'referring', 'referrer', 'linking', 'backlink', 'page referrer', 'from '))
                and any(word in cell for word in ('url', 'page', 'domain', 'link'))):
            score = max(score, 12)
        if any(word in cell for word in ('target', 'destination', 'linked page', 'to url', 'link target')):
            score += 5
        if any(word in cell for word in ('anchor', 'link text')):
            score += 3
        if any(word in cell for word in ('spam', 'toxic', 'toxicity', 'risk score')):
            score += 3
        if any(word in cell for word in ('status', 'approval', 'lost', 'suspended', 'live')):
            score += 2
        if any(word in cell for word in ('view', 'visit', 'session', 'click')):
            score += 1
    return score


def _backlink_find_header_index(grid, scan_limit=50):
    best_index, best_score = None, 0
    for index, values in enumerate(grid[:scan_limit]):
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        score = _backlink_header_row_score(values)
        if score > best_score:
            best_index, best_score = index, score
    return best_index, best_score


def _backlink_unique_headers(values):
    headers, counts = [], {}
    for index, value in enumerate(values):
        label = str(value).strip() if value is not None else ''
        if not label:
            label = f'Column {index + 1}'
        counts[label] = counts.get(label, 0) + 1
        headers.append(label if counts[label] == 1 else f'{label} ({counts[label]})')
    return headers


def _backlink_grid_to_rows(grid):
    grid = [list(row) for row in grid]
    header_index, score = _backlink_find_header_index(grid)
    if header_index is None:
        header_index = next((i for i, row in enumerate(grid)
                             if row and any(value is not None and str(value).strip() for value in row)), None)
    if header_index is None:
        return [], [], 0
    headers = _backlink_unique_headers(grid[header_index])
    rows = []
    for values in grid[header_index + 1:]:
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        rows.append({
            headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
            for index in range(len(headers))
        })
        if len(rows) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')
    return rows, headers, score


def _backlink_split_layout_line(line):
    if '|' in line:
        return [part.strip() for part in line.split('|')]
    if '\t' in line:
        return [part.strip() for part in line.split('\t')]
    if re.search(r'\s{2,}', line):
        return [part.strip() for part in re.split(r'\s{2,}', line.strip())]
    return [part.strip() for part in re.split(r'\s*,\s*', line.strip())]


def _backlink_urls_from_text(text):
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    layout_rows = [_backlink_split_layout_line(line) for line in lines]
    header_index, header_score = _backlink_find_header_index(layout_rows)
    if header_index is not None and header_score >= 10:
        structured, headers, _ = _backlink_grid_to_rows(layout_rows)
        if structured:
            url_pattern = re.compile(r'(?:https?://|www\.)[^\s<>"\']+', re.I)
            structured = [row for row in structured if any(url_pattern.search(str(value or '')) for value in row.values())]
            if structured:
                return structured, headers
    paired, single, seen = [], [], set()
    url_pattern = re.compile(r'https?://[^\s<>"\']+|www\.[^\s<>"\']+', re.I)
    for line in lines:
        clean = []
        for value in url_pattern.findall(line):
            url = clean_http_url(value.strip().rstrip('.,;:)]}'))
            if url and url not in clean:
                clean.append(url)
        if len(clean) >= 2:
            key = (clean[0], clean[1])
            if key not in seen:
                seen.add(key)
                paired.append({'Source URL': clean[0], 'Target URL': clean[1]})
        elif len(clean) == 1 and clean[0] not in seen:
            seen.add(clean[0])
            single.append({'Source URL': clean[0]})
    if paired:
        paired.extend(single)
        return paired, ['Source URL', 'Target URL']
    return single, ['Source URL'] if single else []


def _read_backlink_rows(filename, raw):
    ext = Path(filename or '').suffix.lower()
    if ext in ('.csv', '.tsv', '.txt'):
        content = _backlink_decode_text(raw)
        if ext == '.txt':
            rows, headers = _backlink_urls_from_text(content)
            return rows, headers, 'Text URL/table extraction' if headers else 'Text file'
        try:
            dialect = csv.Sniffer().sniff(content[:8192], delimiters=',;\t|')
        except Exception:
            dialect = csv.excel_tab if ext == '.tsv' else csv.excel
        grid = list(csv.reader(io.StringIO(content), dialect=dialect))
        rows, headers, score = _backlink_grid_to_rows(grid)
        if rows and headers:
            return rows, headers, 'Delimited table' if score >= 10 else 'Delimited text (header inferred)'
        rows, headers = _backlink_urls_from_text(content)
        return rows, headers, 'Delimited URL/table extraction' if headers else 'Delimited text'

    if ext == '.xlsx':
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            best_sheet, best_score, best_header_index = None, -1, None
            for sheet in workbook.worksheets:
                prefix, iterator = [], sheet.iter_rows(values_only=True)
                for _ in range(50):
                    try:
                        prefix.append(next(iterator))
                    except StopIteration:
                        break
                header_index, score = _backlink_find_header_index(prefix)
                if header_index is None:
                    header_index = next((i for i, row in enumerate(prefix)
                                         if row and any(value is not None and str(value).strip() for value in row)), None)
                if header_index is not None and score > best_score:
                    best_sheet, best_score, best_header_index = sheet, score, header_index
            if best_sheet is None:
                return [], [], 'Excel workbook (no table found)'
            header_values = next(best_sheet.iter_rows(min_row=best_header_index + 1,
                                                       max_row=best_header_index + 1, values_only=True), None)
            if header_values is None:
                return [], [], 'Excel workbook'
            headers, rows = _backlink_unique_headers(header_values), []
            for row_number, values in enumerate(best_sheet.iter_rows(values_only=True), start=1):
                if row_number <= best_header_index + 1:
                    continue
                values = list(values)
                if not any(value is not None and str(value).strip() for value in values):
                    continue
                rows.append({
                    headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
                    for index in range(len(headers))
                })
                if len(rows) > 100000:
                    raise HTTPException(413, 'The workbook contains more than 100,000 rows. Upload a smaller report.')
            return rows, headers, 'Excel workbook · '+str(best_sheet.title)
        finally:
            workbook.close()

    if ext == '.docx':
        document = DocxDocument(io.BytesIO(raw))
        best, best_score = None, -1
        for table in document.tables:
            table_rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            header_index, score = _backlink_find_header_index(table_rows)
            if header_index is not None and score > best_score:
                best, best_score = table_rows, score
        if best:
            rows, headers, _ = _backlink_grid_to_rows(best)
            if rows:
                return rows, headers, 'Word document table'
        text = '\n'.join(paragraph.text for paragraph in document.paragraphs)
        rows, headers = _backlink_urls_from_text(text)
        return rows, headers, 'Word document URL/table extraction'

    if ext == '.pdf':
        reader = PdfReader(io.BytesIO(raw))
        page_text = []
        for page in reader.pages:
            try:
                page_text.append(page.extract_text(extraction_mode='layout') or '')
            except TypeError:
                page_text.append(page.extract_text() or '')
            except Exception:
                page_text.append(page.extract_text() or '')
        rows, headers = _backlink_urls_from_text('\n'.join(page_text))
        return rows, headers, 'PDF table/URL extraction'

    raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, Word and PDF.')
def _backlink_metric_number(value):
    text = str(value or '').strip().lower().replace(',', '').replace(' ', '')
    if not text or text in {'-', '—', 'n/a', 'na', 'not available', 'none'}:
        return None
    match = re.search(r'-?\d+(?:\.\d+)?', text)
    if not match:
        return None
    number = float(match.group(0))
    if text.endswith('k'):
        number *= 1000
    elif text.endswith('m'):
        number *= 1000000
    return int(number) if number.is_integer() else round(number, 2)

def _backlink_approval(value):
    text = re.sub(r'\s+', ' ', str(value or '').strip().lower())
    if not text:
        return 'Not provided'
    if any(term in text for term in ('suspend', 'disabled', 'deactivated', 'blocked', 'banned')):
        return 'Suspended / disabled'
    if any(term in text for term in ('not approved', 'unapproved', 'rejected', 'declined', 'disapproved', 'removed', 'denied', 'lost', 'broken', 'deleted', 'not found', 'inactive')):
        return 'Not approved / removed'
    if text in {'approved', 'accepted', 'published', 'live', 'active', 'yes', 'true', '1', 'verified', 'follow'}:
        return 'Approved / active'
    if any(term in text for term in ('approved', 'accepted', 'published', 'live', 'active', 'verified')):
        return 'Approved / active'
    if any(term in text for term in ('pending', 'submitted', 'awaiting', 'in review', 'to review', 'review')):
        return 'Pending'
    return 'Unclear: ' + str(value).strip()[:60]


class BacklinkLivePageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self.current_link = [], None
        self.title_parts, self.in_title = [], False
        self.meta_robots, self.text_parts = '', []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        if tag.lower() == 'title': self.in_title = True
        if tag.lower() == 'meta' and str(attrs.get('name') or '').lower() in ('robots', 'googlebot'):
            self.meta_robots += ' ' + str(attrs.get('content') or '')
        if tag.lower() == 'a' and attrs.get('href'):
            self.current_link = {'href': str(attrs['href']).strip(),
                                 'rel': str(attrs.get('rel') or '').strip().lower(),
                                 'text': []}

    def handle_endtag(self, tag):
        if tag.lower() == 'title': self.in_title = False
        if tag.lower() == 'a' and self.current_link is not None:
            self.current_link['text'] = ' '.join(self.current_link['text']).strip()
            self.links.append(self.current_link)
            self.current_link = None

    def handle_data(self, data):
        value = ' '.join(str(data or '').split())
        if not value: return
        if self.in_title: self.title_parts.append(value)
        if self.current_link is not None: self.current_link['text'].append(value)
        self.text_parts.append(value)

def _verify_backlink_source(item, fallback_target_domain=''):
    source_url = clean_http_url(str(item.get('source_url') or ''))
    target_url = clean_http_url(str(item.get('target_url') or ''))
    target_value = target_url or (('https://' + fallback_target_domain) if fallback_target_domain else '')
    target_domain = host_of(target_value) if target_value else ''
    if not source_url:
        return {'placement_status':'Invalid source URL','link_state':'Unknown',
                'backlink_approval':'UNKNOWN — invalid source URL','source_http_status':None,
                'risk_level':'Insufficient data','risk_score':None,
                'risk_reason':'No valid referring/source page URL was supplied.'}
    fetched = _safe_read_url(source_url, max_bytes=650000,
                             accept='text/html,application/xhtml+xml,*/*', timeout=5)
    status, content_type = fetched.get('status'), str(fetched.get('content_type') or '').lower()
    base = {'source_http_status':status,'checked_url':fetched.get('url') or source_url,
            'page_title':'','source_page_type':_backlink_source_page_type(source_url),
            'detected_anchor':'','detected_link_rel':'',
            'outbound_link_count':0,'page_noindex':None,'placement_status':'Could not verify',
            'link_state':'Unknown','backlink_approval':'UNKNOWN — could not verify',
            'live_target_url':'','target_url':target_url or target_value}
    if status is None:
        base.update({'verification_note':str(fetched.get('error') or 'Source page did not respond')[:180],
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'The source page could not be fetched. This does not prove the link is spam or suspended.'})
        return base
    if status in (404, 410):
        base.update({'placement_status':'Source page removed (HTTP '+str(status)+')',
                     'link_state':'Removed / unavailable',
                     'backlink_approval':'NO — source page removed',
                     'verification_note':'The referring page returned HTTP '+str(status)+'.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page is no longer available. Its old backlink cannot be confirmed.'})
        return base
    if status in (403, 451):
        base.update({'placement_status':'Source page blocked/restricted (HTTP '+str(status)+')',
                     'link_state':'Access restricted — possible suspension',
                     'backlink_approval':'UNKNOWN — page access restricted',
                     'verification_note':'The source server restricted this check. This is not proof that the domain or backlink is suspended.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'Access was blocked or restricted; link presence and spam quality cannot be confirmed.'})
        return base
    if status == 429:
        base.update({'placement_status':'Source page rate-limited (HTTP 429)',
                     'link_state':'Rate limited — not verified',
                     'backlink_approval':'UNKNOWN — retry later',
                     'verification_note':'The source server rate-limited the audit request.',
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'This page could not be audited because the server rate-limited the request.'})
        return base
    if status < 200 or status >= 300:
        base.update({'placement_status':'Source page unavailable (HTTP '+str(status)+')',
                     'link_state':'Unavailable',
                     'backlink_approval':'UNKNOWN — source page unavailable',
                     'verification_note':'Source page returned HTTP '+str(status),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page did not return a successful HTTP response.'})
        return base
    if 'html' not in content_type:
        base.update({'placement_status':'Not an HTML page',
                     'link_state':'Not checked',
                     'backlink_approval':'UNKNOWN — not an HTML page',
                     'verification_note':'Content-Type: '+(content_type or 'not provided'),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The source URL does not currently return an HTML page.'})
        return base
    parser = BacklinkLivePageParser()
    try:
        parser.feed(fetched.get('body') or '')
        parser.close()
    except Exception:
        pass
    title = ' '.join(parser.title_parts).strip()[:240]
    page_text = ' '.join(parser.text_parts).lower()
    all_text = (source_url+' '+title+' '+page_text[:120000]).lower()
    base['source_page_type'] = _backlink_source_page_type(source_url, title, page_text)
    robots = (parser.meta_robots+' '+str(fetched.get('x_robots_tag') or '')).lower()
    noindex = bool(re.search(r'\b(noindex|none)\b', robots))
    suspension_phrases = (
        'this account has been suspended', 'the account has been suspended',
        'account is currently suspended', 'this blog has been removed',
        'this website has been suspended', 'this site has been suspended',
        'your account has been disabled', 'this profile has been suspended'
    )
    matched_suspension_notice = next((phrase for phrase in suspension_phrases if phrase in page_text[:50000]), '')
    if matched_suspension_notice:
        base.update({'source_page_type':'Publisher suspension / removal notice',
                     'placement_status':'Publisher page displays a suspension/removal notice',
                     'link_state':'Publisher account/page appears suspended',
                     'backlink_approval':'UNKNOWN — publisher suspension notice detected',
                     'verification_note':'The returned page contains this explicit notice: "'+matched_suspension_notice+'". Confirm manually because this is page text, not an account-status API.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'A suspension/removal notice was detected in the page text; publisher status should be confirmed manually.'})
        return base
    matching, same_domain_links = [], []
    target_parsed = urlparse(target_value) if target_value else None
    target_path = ((target_parsed.path or '/').rstrip('/') or '/') if target_parsed else '/'
    exact_target = bool(target_parsed and target_path != '/')
    if target_domain:
        for link in parser.links:
            absolute = urljoin(fetched.get('url') or source_url, link.get('href') or '')
            parsed_link = urlparse(absolute)
            host = host_of(absolute)
            if host == target_domain or host.endswith('.'+target_domain):
                item_link = {'url':absolute,'anchor':link.get('text') or '', 'rel':link.get('rel') or ''}
                same_domain_links.append(item_link)
                if not exact_target or (parsed_link.path.rstrip('/') or '/') == target_path:
                    matching.append(item_link)
    base.update({'page_title':title,'outbound_link_count':len(parser.links),
                 'page_noindex':noindex,'same_domain_link_count':len(same_domain_links)})
    if not target_domain:
        base.update({'placement_status':'Target URL missing','link_state':'Target unknown',
                     'backlink_approval':'UNKNOWN — add a target URL in the file',
                     'verification_note':'The source page was opened, but this row and the optional target field do not identify the destination website.'})
    elif matching:
        chosen = next((x for x in matching if x['anchor']), matching[0])
        rels = set(chosen['rel'].split())
        rel = 'nofollow' if 'nofollow' in rels else ('sponsored' if 'sponsored' in rels else ('ugc' if 'ugc' in rels else 'dofollow (observed)'))
        base.update({'placement_status':'Backlink found live','link_state':'Live / present',
                     'backlink_approval':'YES — target link is present','live_target_url':chosen['url'],
                     'detected_anchor':chosen['anchor'],'detected_link_rel':rel,
                     'verification_note':str(len(matching))+' link(s) to the expected target found in returned HTML'})
    elif exact_target and same_domain_links:
        base.update({'placement_status':'Target page mismatch','link_state':'Different page on same domain linked',
                     'backlink_approval':'NO — expected target page not linked',
                     'verification_note':str(len(same_domain_links))+' link(s) to the target domain were found, but none pointed to the exact Target URL path in the uploaded row.'})
    else:
        base.update({'placement_status':'Target link not found','link_state':'Not found / possibly removed',
                     'backlink_approval':'NO — target link not found',
                     'verification_note':'No link to the expected target was found in returned HTML. JavaScript-rendered links may not be visible to this check.'})
    risk_score = item.get('spam_score')
    reasons, uploaded_score = [], risk_score is not None
    if uploaded_score:
        risk_score = max(0, min(100, int(round(float(risk_score)))))
        reasons.append('Uploaded spam/toxicity score: '+str(risk_score)+'/100')
    else:
        risk_score = 0
        risky = set(re.findall(r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing|online betting|crypto casino)\b',all_text))
        if risky:
            risk_score += min(70, 25*len(risky))
            reasons.append('Risk-related commercial/adult/gambling terms detected on the source page')
        if len(parser.links) >= 120:
            risk_score += 20
            reasons.append('Unusually large number of outgoing links ('+str(len(parser.links))+')')
        elif len(parser.links) >= 60:
            risk_score += 10
            reasons.append('High number of outgoing links ('+str(len(parser.links))+')')
        anchor = (next((x['anchor'] for x in matching if x['anchor']),'') if matching else str(item.get('anchor_text') or '')).lower()
        if re.search(r'\b(cheap|buy now|casino|betting|payday|viagra|best price|loan offer)\b',anchor):
            risk_score += 15
            reasons.append('Aggressive commercial or suspicious anchor text')
        repeat_count = int(item.get('anchor_repeat_count') or 0)
        if repeat_count >= 5 and re.search(r'\b(buy|cheap|casino|betting|loan|viagra|best price)\b',anchor):
            risk_score += 15
            reasons.append('Repeated commercial anchor text used '+str(repeat_count)+' times in the uploaded file')
        if target_domain and not matching:
            risk_score += 10
            reasons.append('Expected backlink was not found on the source page; this is a link-status signal, not by itself proof of spam')
        if noindex:
            risk_score += 10
            reasons.append('Source page has a noindex directive')
        risk_score = min(100, risk_score)
    if noindex and 'Source page has a noindex directive' not in reasons:
        reasons.append('Source page has a noindex directive; this affects SEO value but is not proof of spam')
    if item.get('approval_status') == 'Suspended / disabled':
        reasons.append('The uploaded report marks this backlink or listing as suspended/disabled')
    level = 'High risk' if risk_score >= 60 else ('Review' if risk_score >= 25 else 'No clear red flag')
    reason = '; '.join(reasons) if reasons else 'No strong spam signal was detected in the returned page and link attributes. This is a screening estimate, not a third-party toxicity score.'
    base.update({'risk_level':level,'risk_score':risk_score,
                 'risk_score_type':'Uploaded provider score' if uploaded_score else 'Estimated screening score',
                 'risk_reason':reason})
    if not item.get('anchor_text') and base.get('detected_anchor'):
        base['anchor_text'] = base['detected_anchor']
    if (not item.get('link_type') or item.get('link_type')=='Not provided') and base.get('detected_link_rel'):
        base['link_type'] = base['detected_link_rel']
    return base

@app.post('/api/backlinks/verify-upload')
def verify_uploaded_backlinks(data: dict):
    fallback_target_domain = ''
    if str(data.get('target_site') or '').strip():
        try:
            fallback_target_domain = normalize_site_domain(data.get('target_site') or '')
        except ValueError as exc:
            raise HTTPException(400,'Optional target website: '+str(exc))
    rows = data.get('rows')
    if not isinstance(rows,list) or not rows: raise HTTPException(400,'No backlink rows were provided.')
    if len(rows)>60: raise HTTPException(400,'Verify a maximum of 60 source pages per batch.')
    checked=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures=[pool.submit(_verify_backlink_source,row if isinstance(row,dict) else {},fallback_target_domain) for row in rows]
        for index,future in enumerate(futures):
            try: checked.append({'index':index,**future.result(timeout=35)})
            except Exception as exc:
                checked.append({'index':index,'placement_status':'Could not verify',
                                'backlink_approval':'UNKNOWN — could not verify','source_http_status':None,
                                'verification_note':str(exc)[:180],'risk_level':'Insufficient data',
                                'risk_score':None,'risk_reason':'The source page could not be checked.'})
    return {'ok':True,'target_site':fallback_target_domain or None,'checked_count':len(checked),
            'live_count':sum(x.get('placement_status')=='Backlink found live' for x in checked),
            'missing_count':sum(x.get('placement_status')=='Target link not found' for x in checked),
            'target_missing_count':sum(x.get('placement_status')=='Target URL missing' for x in checked),
            'unavailable_count':sum(x.get('placement_status') in ('Source page unavailable','Could not verify','Not an HTML page') for x in checked),
            'rows':checked}

@app.post('/api/backlinks/analyze-upload')
async def analyze_backlink_upload(site: str = Form(''), file: UploadFile = File(...)):
    filename = (file.filename or 'backlinks').strip()[:255]
    allowed = {'.csv', '.tsv', '.txt', '.xlsx', '.docx', '.pdf'}
    if Path(filename).suffix.lower() not in allowed:
        raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, DOCX and PDF.')
    raw = await file.read(10_000_001)
    if len(raw) > 10_000_000:
        raise HTTPException(413, 'The upload is too large. Maximum file size is 10 MB.')
    target_domain = ''
    if site.strip():
        try:
            target_domain = normalize_site_domain(site)
        except ValueError as exc:
            raise HTTPException(400, 'Target website: ' + str(exc))
    try:
        source_rows, headers, parser_name = _read_backlink_rows(filename, raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, 'Could not read this backlink document. Please check that it is not password-protected or damaged.')
    if not source_rows:
        raise HTTPException(400, 'No backlink rows or URLs were found in this document.')

    source_col = header_lookup(headers, [
        'Linking page', 'Linking page URL', 'Source URL', 'Source page', 'Source page URL',
        'Page referrer', 'Full referrer', 'Referrer URL', 'Referral URL', 'Referring page URL',
        'Referring page', 'Referring URL', 'Backlink URL', 'Backlink source', 'Source link',
        'From URL', 'From page', 'Referring page address', 'Linking URL',
        'Submitted Link', 'Submitted URL', 'Submitted page URL', 'Listing URL', 'Submission URL',
        'URL', 'Page URL', 'Referring domain', 'Source domain', 'Domain'
    ])
    if not source_col:
        # Some exports use an unlabelled or provider-specific column name.
        best_column = None
        best_count = 0
        for header in headers:
            count = sum(1 for row in source_rows if clean_http_url(str(row.get(header, '') or '')))
            if count > best_count:
                best_column, best_count = header, count
        if best_count:
            source_col = best_column
    if not source_col:
        raise HTTPException(400, 'Could not identify a linking-page URL column. Include a column such as “Source URL”, “Linking page” or “Referring page URL”.')

    target_col = header_lookup(headers, [
        'Target URL', 'Target page', 'Target page URL', 'Destination URL', 'Destination page URL',
        'Target', 'Target page address', 'Target URL (destination)', 'Linked page',
        'Linked URL', 'Target URL if different', 'To URL', 'To page', 'URL to',
        'Destination page', 'Link destination', 'Link target', 'URL target', 'Target site URL'
    ])
    # A submission log may omit a Target URL column. Infer a suggested target
    # only when repeated external URLs occur in other cells in the workbook.
    inferred_target_domain = ''
    if not target_col and not target_domain:
        source_hosts = {host_of(clean_http_url(str(row.get(source_col, '') or '')))
                        for row in source_rows if clean_http_url(str(row.get(source_col, '') or ''))}
        candidate_targets = Counter()
        target_url_pattern = re.compile(r"""https?://[^\s<>"']+|www\.[^\s<>"']+""", re.I)
        for row in source_rows:
            for header in headers:
                if header == source_col:
                    continue
                raw_cell = str(row.get(header, '') or '')
                for match in target_url_pattern.findall(raw_cell):
                    candidate = clean_http_url(match.rstrip('.,;:)]}'))
                    candidate_host = host_of(candidate)
                    if candidate_host and candidate_host not in source_hosts:
                        candidate_targets[candidate_host] += 1
        if candidate_targets:
            candidate_host, candidate_count = candidate_targets.most_common(1)[0]
            if candidate_count >= 2:
                inferred_target_domain = candidate_host
                target_domain = candidate_host
    target_site_source = ('Entered by user' if site.strip() else
                          ('Suggested from repeated target URLs in other workbook cells' if inferred_target_domain else 'Not provided'))

    anchor_col = header_lookup(headers, ['Anchor text', 'Anchor', 'Linking text', 'Link text'])
    spam_col = header_lookup(headers, [
        'Spam score', 'SpamScore', 'Spam risk score', 'Spam score 0-100',
        'Toxicity score', 'Toxic score', 'Toxic Score', 'Toxicity',
        'Backlink toxicity', 'Toxicity rating', 'Spam risk'
    ])
    views_col = header_lookup(headers, [
        'Page views', 'Views', 'Screen page views', 'screenPageViews', 'Referral visits',
        'Referral sessions', 'Referral traffic visits', 'Visits', 'Sessions'
    ])
    approval_col = header_lookup(headers, [
        'Approval status', 'Approval', 'Approved status', 'Approved',
        'Backlink status', 'Link status', 'Live status', 'Placement status',
        'Review status', 'Suspended status', 'State', 'Lost status', 'Status'
    ])
    link_type_col = header_lookup(headers, ['Link type', 'Follow status', 'Rel', 'Link attribute'])
    da_col = header_lookup(headers, ['Domain authority', 'DA', 'Moz DA'])
    dr_col = header_lookup(headers, ['Domain rating', 'DR', 'Ahrefs DR'])

    submission_date_col = header_lookup(headers, ['Submission date', 'Submitted date', 'Date submitted', 'Date'])
    last_submission_date = ''
    normalized = []
    for source_row in source_rows:
        date_value = str(source_row.get(submission_date_col, '') or '').strip() if submission_date_col else ''
        if date_value and date_value.lower() not in {'date', 'none', 'nan'}:
            last_submission_date = date_value[:80]
        source_url = clean_http_url(str(source_row.get(source_col, '') or ''))
        if not source_url:
            continue
        source_domain = host_of(source_url)
        if not source_domain:
            continue
        target_url = clean_http_url(str(source_row.get(target_col, '') or '')) if target_col else ''
        if not target_url and target_domain:
            target_url = 'https://' + target_domain
        if target_url and host_of(target_url) == source_domain:
            continue
        anchor = str(source_row.get(anchor_col, '') or '').strip()[:1000] if anchor_col else ''
        spam_score = _backlink_metric_number(source_row.get(spam_col, '')) if spam_col else None
        views = _backlink_metric_number(source_row.get(views_col, '')) if views_col else None
        approval_raw = str(source_row.get(approval_col, '') or '').strip() if approval_col else ''
        link_type = str(source_row.get(link_type_col, '') or '').strip()[:80] if link_type_col else ''
        da = _backlink_metric_number(source_row.get(da_col, '')) if da_col else None
        dr = _backlink_metric_number(source_row.get(dr_col, '')) if dr_col else None
        normalized.append({
            'source_url': source_url,
            'source_domain': source_domain,
            'source_page_type': _backlink_source_page_type(source_url),
            'submitted_date': last_submission_date,
            'target_url': target_url,
            'anchor_text': anchor,
            'spam_score': spam_score,
            'views': views,
            'approval_status': _backlink_approval(approval_raw) if approval_col else 'Not provided',
            'approval_source': approval_col or '',
            'link_type': link_type or 'Not provided',
            'domain_authority': da,
            'domain_rating': dr
        })
        if len(normalized) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')

    if not normalized:
        raise HTTPException(400, 'No usable backlink URLs were found. Check the source URL column and try again.')

    anchor_counts = Counter(
        re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
        for item in normalized if item['anchor_text'].strip()
    )
    risky_terms = re.compile(
        r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing)\b',
        flags=re.I
    )
    commercial_terms = re.compile(
        r'\b(buy|cheap|discount|best price|payday|casino|betting|viagra|loan offer)\b',
        flags=re.I
    )
    high_risk_count = review_count = low_risk_count = insufficient_count = approved_count = pending_count = suspended_count = removed_count = 0
    known_views = 0
    rows_with_views = 0
    analyzed = []
    for item in normalized:
        risk_score = item['spam_score']
        reasons = []
        if risk_score is not None:
            reasons.append('Source report spam/toxicity score: ' + str(risk_score))
        else:
            risk_score = 0
            combined_text = item['source_url'] + ' ' + item['anchor_text']
            terms = risky_terms.findall(combined_text)
            if terms:
                risk_score += min(70, len(terms) * 35)
                reasons.append('Potentially risky topic terms found in URL or anchor text')
            anchor_key = re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
            if anchor_key and anchor_counts[anchor_key] >= 4 and commercial_terms.search(anchor_key):
                risk_score += 30
                reasons.append('Repeated commercial exact-match anchor text (' + str(anchor_counts[anchor_key]) + ' rows)')
            risk_score = min(100, risk_score)

        if item['spam_score'] is not None:
            if risk_score >= 50:
                risk_level = 'High risk'
                high_risk_count += 1
            elif risk_score >= 20:
                risk_level = 'Review'
                review_count += 1
            else:
                risk_level = 'No clear red flag'
                low_risk_count += 1
        elif risk_score >= 60:
            risk_level = 'High risk'
            high_risk_count += 1
        elif risk_score >= 30:
            risk_level = 'Review'
            review_count += 1
        elif not item['anchor_text']:
            risk_level = 'Insufficient data'
            insufficient_count += 1
            reasons.append('No spam score or anchor text was supplied; inspect the source page manually')
        else:
            risk_level = 'No clear red flag'
            low_risk_count += 1
            if not reasons:
                reasons.append('No obvious spam signal in the supplied URL and anchor fields; this is not proof that the link is safe')

        approval = item['approval_status']
        if str(approval).startswith('Approved'):
            approved_count += 1
        elif str(approval).startswith('Pending'):
            pending_count += 1
        elif str(approval).startswith('Suspended'):
            suspended_count += 1
        elif str(approval).startswith('Not approved'):
            removed_count += 1
        if item['views'] is not None:
            known_views += item['views']
            rows_with_views += 1
        item.update({
            'risk_level': risk_level,
            'risk_score': risk_score if (item['spam_score'] is not None or reasons) else None,
            'risk_reason': '; '.join(reasons) if reasons else 'Insufficient source information for a reliable assessment'
        })
        analyzed.append(item)

    order = {'High risk': 0, 'Review': 1, 'Insufficient data': 2, 'No clear red flag': 3}
    analyzed.sort(key=lambda item: (order.get(item['risk_level'], 4), -int(item.get('risk_score') or 0), item['source_domain']))
    return {
        'ok': True,
        'file_name': filename,
        'target_site': target_domain,
        'target_site_source': target_site_source,
        'suggested_target_site': ('https://' + inferred_target_domain + '/') if inferred_target_domain else '',
        'parser': parser_name,
        'source_rows': len(source_rows),
        'analyzed_backlinks': len(analyzed),
        'unique_source_urls': len({item['source_url'] for item in analyzed}),
        'duplicate_source_rows': max(0, len(analyzed) - len({item['source_url'] for item in analyzed})),
        'high_risk_count': high_risk_count,
        'review_count': review_count,
        'low_risk_count': low_risk_count,
        'insufficient_data_count': insufficient_count,
        'approved_count': approved_count,
        'pending_count': pending_count,
        'suspended_count': suspended_count,
        'removed_count': removed_count,
        'approval_column': approval_col or '',
        'views_column': views_col or '',
        'total_known_views': known_views if views_col else None,
        'rows_with_view_count': rows_with_views,
        'spam_score_column': spam_col or '',
        'detected_columns': {
            'source_url': source_col or '',
            'submission_date': submission_date_col or '',
            'target_url': target_col or '',
            'anchor_text': anchor_col or '',
            'spam_score': spam_col or '',
            'views_or_visits': views_col or '',
            'link_status': approval_col or '',
            'link_type': link_type_col or '',
            'domain_authority': da_col or '',
            'domain_rating': dr_col or ''
        },
        'skipped_rows': max(0, len(source_rows) - len(normalized)),
        'risk_method': 'Uploaded spam/toxicity scores when present; otherwise, after live verification, a limited check of source-page content, outgoing-link count, anchor text and noindex signals. This is an estimated screening score, not a proprietary third-party toxicity rating.',
        'limits': 'A live link does not prove publisher approval. A submitted URL may be a listing, article, form, search page or confirmation page; page type is shown separately. HTTP 403/451 or a timeout does not prove suspension. JavaScript-rendered links may not be visible to this HTML check. Page views are not available unless the file includes them or an analytics export is supplied.',
        'rows_returned': min(len(analyzed), 1000),
        'rows': analyzed[:1000]
    }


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
_OPENSCORE_EXPORT_CACHE = {}
_OPENSCORE_CACHE_TTL = 21600  # 6 hours
_OPENSCORE_EXPORT_LIMIT = 50000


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
def _validate_public_backlink_target(value: str) -> str:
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



class DuckDuckGoResultsParser(HTMLParser):
    """Read public DuckDuckGo HTML result cards without treating snippets as verified facts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capture = None
        self.capture_tag = None

    def _finish_result(self):
        if self.current and self.current.get('url'):
            self.current['title'] = ' '.join(str(self.current.get('title') or '').split()).strip()
            self.current['snippet'] = ' '.join(str(self.current.get('snippet') or '').split()).strip()
            self.results.append(self.current)
        self.current = None
        self.capture = None
        self.capture_tag = None

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result__a' in classes:
            self._finish_result()
            self.current = {'url': str(attrs.get('href') or '').strip(), 'title': '', 'snippet': '', 'type': 'organic'}
            self.capture = 'title'
            self.capture_tag = 'a'
        elif self.current is not None and tag.lower() == 'a' and 'result__snippet' in classes:
            self.capture = 'snippet'
            self.capture_tag = 'a'

    def handle_data(self, data):
        if self.current is not None and self.capture in ('title', 'snippet'):
            self.current[self.capture] += data

    def handle_endtag(self, tag):
        if self.capture_tag == tag.lower():
            self.capture = None
            self.capture_tag = None

    def close(self):
        super().close()
        self._finish_result()



class DuckDuckGoLiteResultsParser(HTMLParser):
    """Read the DuckDuckGo Lite result table (result-link anchors)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def _finish_result(self):
        if self.current:
            title = ' '.join(str(self.current.get('title') or '').split()).strip()
            href = str(self.current.get('url') or '').strip()
            if title and title.lower() != 'more info' and href:
                self.current['title'] = title
                self.results.append(self.current)
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result-link' in classes:
            self._finish_result()
            self.current = {
                'url': str(attrs.get('href') or '').strip(),
                'title': '',
                'snippet': '',
                'type': 'organic'
            }
            self.capturing_title = True
        elif tag.lower() == 'td' and 'result-snippet' in classes and self.current is not None:
            self.capturing_snippet = True

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self.capturing_title:
            self.capturing_title = False
        elif tag.lower() == 'td' and self.capturing_snippet:
            self.capturing_snippet = False

    def handle_data(self, data):
        if self.current is not None and self.capturing_title:
            self.current['title'] += data
        elif self.current is not None and self.capturing_snippet:
            self.current['snippet'] += data

    def close(self):
        super().close()
        self._finish_result()


_SEARCH_COUNTRY_CODES = {
    'India': 'in', 'United States': 'us', 'United Kingdom': 'uk',
    'Canada': 'ca', 'Australia': 'au', 'Germany': 'de',
    'Singapore': 'sg', 'United Arab Emirates': 'ae', 'Any': 'wt'
}
_DDG_REGIONS = {
    'India': 'in-en', 'United States': 'us-en', 'United Kingdom': 'uk-en',
    'Canada': 'ca-en', 'Australia': 'au-en', 'Germany': 'de-de',
    'Singapore': 'sg-en', 'United Arab Emirates': 'wt-wt', 'Any': 'wt-wt'
}


def _normalize_search_result_url(value: str) -> str:
    raw = str(value or '').strip()
    if not raw:
        return ''
    candidate = urljoin('https://duckduckgo.com/', raw)
    parsed = urlparse(candidate)
    host = (parsed.hostname or '').lower().rstrip('.')
    if host.endswith('duckduckgo.com') and parsed.path.startswith('/l/'):
        redirected = parse_qs(parsed.query).get('uddg', [])
        if redirected:
            candidate = redirected[0]
            parsed = urlparse(candidate)
            host = (parsed.hostname or '').lower().rstrip('.')
    if parsed.scheme not in ('http', 'https') or not host:
        return ''
    if host == 'duckduckgo.com' or host.endswith('.duckduckgo.com'):
        return ''
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost'):
        return ''
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return ''
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9.-]+', host) or '.' not in host:
            return ''
    return parsed._replace(fragment='').geturl()


def _results_from_parser(parsed_items, limit: int = 10):
    results, seen = [], set()
    for item in parsed_items:
        url = _normalize_search_result_url(item.get('url'))
        if not url or url in seen:
            continue
        seen.add(url)
        parsed = urlparse(url)
        results.append({
            'title': str(item.get('title') or parsed.hostname or 'Website')[:300],
            'url': url,
            'description': str(item.get('snippet') or '')[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _duckduckgo_search(query: str, country: str, limit: int = 10):
    """Try both public DuckDuckGo HTML formats; challenged pages are not reported as empty results."""
    region = _DDG_REGIONS.get(country, 'wt-wt')
    user_agent = (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    )
    # First try the regular static HTML endpoint.
    html_request = Request(
        'https://html.duckduckgo.com/html/?' + urlencode({'q': str(query or '')[:700], 'kl': region}),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9'
        }
    )
    try:
        with urlopen(html_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoResultsParser()
        parser.feed(raw)
        parser.close()
        results = _results_from_parser(parser.results, limit)
        if results:
            return results
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        pass

    # Then try the Lite endpoint, which uses a simpler result-link table.
    lite_request = Request(
        'https://lite.duckduckgo.com/lite/',
        data=urlencode({'q': str(query or '')[:700], 'kl': region}).encode('utf-8'),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/x-www-form-urlencoded'
        },
        method='POST'
    )
    try:
        with urlopen(lite_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoLiteResultsParser()
        parser.feed(raw)
        parser.close()
        return _results_from_parser(parser.results, limit)
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        return []


def _bing_rss_search(query: str, limit: int = 10):
    """Public Bing RSS feed fallback; no paid Bing Search API is used."""
    request = Request(
        'https://www.bing.com/search?' + urlencode({'format': 'rss', 'q': str(query or '')[:700]}),
        headers={
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8'
        }
    )
    try:
        with urlopen(request, timeout=14) as response:
            raw = response.read(2_000_000)
        root = ET.fromstring(raw)
    except (HTTPError, URLError, TimeoutError, socket.timeout, ET.ParseError):
        return []
    results = []
    for item in root.findall('.//item'):
        title = item.findtext('title') or ''
        link = item.findtext('link') or ''
        description = item.findtext('description') or ''
        url = _normalize_search_result_url(link)
        if not url:
            continue
        results.append({
            'title': str(title)[:300],
            'url': url,
            'description': str(description)[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _search_organic_web(query: str, country: str = 'India', limit: int = 10):
    """Use an optional SerpApi key first; otherwise use free keyless public search."""
    api_key = (os.environ.get('SERPAPI_API_KEY') or '').strip()
    serp_error = None
    if api_key:
        params = {
            'engine': 'google', 'q': str(query or '')[:700], 'api_key': api_key,
            'gl': _SEARCH_COUNTRY_CODES.get(country, 'in'), 'hl': 'en',
            'num': max(1, min(limit, 10))
        }
        request = Request(
            'https://serpapi.com/search.json?' + urlencode(params),
            headers={'Accept': 'application/json', 'User-Agent': 'SEO-Master-Pro/1.0'}
        )
        try:
            with urlopen(request, timeout=18) as response:
                payload = json.loads(response.read(3_000_000).decode('utf-8'))
            if isinstance(payload, dict) and payload.get('error'):
                serp_error = 'Optional SerpApi returned an error; switched to free public search.'
            else:
                results, seen = [], set()
                for item in (payload.get('organic_results') or []):
                    if not isinstance(item, dict):
                        continue
                    url = _normalize_search_result_url(item.get('link'))
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    results.append({
                        'title': str(item.get('title') or urlparse(url).hostname or 'Website')[:300],
                        'url': url,
                        'description': str(item.get('snippet') or '')[:1200],
                        'type': 'organic'
                    })
                    if len(results) >= max(1, min(limit, 10)):
                        break
                if results:
                    return results, 'SerpApi Google Search', 'SerpApi usage depends on the plan attached to the API key. No DataForSEO request is made.'
                serp_error = 'Optional SerpApi returned no organic results; switched to free public search.'
        except (HTTPError, URLError, TimeoutError, socket.timeout, json.JSONDecodeError, UnicodeDecodeError):
            serp_error = 'Optional SerpApi could not be reached; switched to free public search.'

    results = _duckduckgo_search(query, country, limit)
    if results:
        note = 'Free public DuckDuckGo HTML/Lite search. Results are best-effort and subject to provider availability. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'DuckDuckGo HTML/Lite search (free)', note

    results = _bing_rss_search(query, limit)
    if results:
        note = 'Free public Bing RSS search fallback. This is not a paid Bing Search API. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'Bing public RSS search (free)', note

    detail = 'DuckDuckGo HTML, DuckDuckGo Lite and Bing public RSS returned no usable search results. Please retry later.'
    if serp_error:
        detail = serp_error + ' ' + detail
    raise HTTPException(502, detail)


# Free-first web prospect discovery uses DuckDuckGo by default; SerpApi is optional.


# Free-first public web prospect discovery is rate-limited to prevent abuse.
_LINK_PROSPECT_SEARCH_CALLS = []
_LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR = 20
_LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY = 300
_LINK_PROSPECT_SEARCH_TYPES = {
    'all': ('Other', 'relevant websites resources directories guest contribution opportunities'),
    'guest': ('Guest post', 'write for us guest post contributor guidelines editorial contribution'),
    'resource': ('Resource page', 'recommended resources useful links resource page'),
    'directory': ('Business listing', 'relevant business directory submit a listing'),
    'association': ('Industry association', 'professional association member directory'),
    'partner': ('Partner / supplier', 'partner directory industry partners suppliers'),
    'community': ('Community resource', 'community resources useful industry websites'),
    'roundup': ('Expert roundup', 'expert roundup contributor industry experts')
}

def _check_link_prospect_search_limit(request):
    now = datetime.now(timezone.utc)
    current = now.timestamp()
    hour_ago = current - 3600
    day_key = now.date().isoformat()
    global _LINK_PROSPECT_SEARCH_CALLS
    _LINK_PROSPECT_SEARCH_CALLS = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ts'] > current - 86400
    ]
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    recent_ip = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ip'] == ip and item['ts'] > hour_ago
    ]
    if len(recent_ip) >= _LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 20 prospect searches for the last 60 minutes. Please retry after the hourly window resets.')
    today_count = sum(
        1 for item in _LINK_PROSPECT_SEARCH_CALLS
        if datetime.fromtimestamp(item['ts'], timezone.utc).date().isoformat() == day_key
    )
    if today_count >= _LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY:
        raise HTTPException(429, 'The shared prospect-search allowance of 300 requests for today has been reached. It resets at 00:00 UTC.')
    _LINK_PROSPECT_SEARCH_CALLS.append({'ts': current, 'ip': ip})


_DIRECT_BACKLINK_CATEGORIES = {
    'all': ('All backlink submission opportunities', '("PDF submission" OR "image submission" OR "social bookmarking" OR "business directory" OR "article submission" OR "write for us" OR "resource page")'),
    'pdf': ('PDF and document sharing platforms', '("PDF submission site" OR "submit PDF" OR "upload PDF" OR "document sharing site" OR "share documents online")'),
    'image': ('Image and infographic submission platforms', '("image submission site" OR "submit an image" OR "photo sharing site" OR "infographic submission" OR "submit infographic")'),
    'bookmark': ('Social bookmarking platforms', '("social bookmarking site" OR "submit a bookmark" OR "share a link" OR "save website")'),
    'directory': ('Business and website directories', '("submit website to directory" OR "business directory submit listing" OR "add business listing" OR "free website directory")'),
    'article': ('Article submission and publishing platforms', '("article submission site" OR "submit an article" OR "article directory" OR "publish an article" OR "contribute an article")'),
    'guest': ('Guest articles and editorial contributions', '("write for us" OR "guest post" OR "submit an article" OR "contributor guidelines")'),
    'resource': ('Resource pages', '("recommended resources" OR "useful links" OR "resource page")'),
    'profile': ('Professional and member profiles', '("professional profile" OR "member directory" OR "organization directory")'),
    'community': ('Relevant communities and forums', '("industry community" OR "professional forum" OR "community resources")'),
    'association': ('Industry associations', '("industry association" OR "professional association" OR "member directory")'),
    'partner': ('Partner and supplier directories', '("partner directory" OR "become a partner" OR "supplier directory")'),
    'roundup': ('Expert roundups and contributor pages', '("expert roundup" OR "industry experts" OR "expert contributors")')
}

def _backlink_topic_from_url(website_url, domain):
    """Infer the site topic from its title and H1s; fall back to its domain."""
    try:
        req = Request(website_url, headers={
            'User-Agent': 'SEO-Master-Pro-Prospector/1.0 (+website-topic detection)',
            'Accept': 'text/html,application/xhtml+xml'
        })
        try:
            response = SAFE_OPENER.open(req, timeout=7)
        except HTTPError as exc:
            response = exc
        with response:
            if 'html' not in response.headers.get('Content-Type', '').lower():
                return domain.replace('.', ' ')
            raw = response.read(400000)
        parser = PageParser()
        parser.feed(raw.decode('utf-8', 'replace'))
        parser.close()
        title = ' '.join(' '.join(parser.title_parts).split()).strip()
        h1s = [' '.join(item.split()) for item in parser.headings[1][:2]]
        description = str(parser.meta.get('description') or '').strip()
        topic = re.sub(r'\s+', ' ', ' '.join([title] + h1s + ([description] if description else []))).strip()
        if topic:
            return topic[:240]
    except Exception:
        pass
    return domain.replace('.', ' ')



def _openpagescore_rows(payload):
    """Extract row arrays from documented or wrapped OpenPageScore JSON responses."""
    if not isinstance(payload, dict):
        return []
    for key in ('items', 'results', 'links', 'domains', 'data', 'rows', 'referring_domains'):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            return candidate
        if isinstance(candidate, dict):
            nested = _openpagescore_rows(candidate)
            if nested:
                return nested
    return []


def _normalize_openpagescore_link_rows(payload):
    """Normalize an OpenPageScore link export into unique referring-domain rows."""
    source_rows = payload if isinstance(payload, list) else _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if isinstance(item, str):
            domain = item.strip().lower().rstrip('.')
            item = {}
        elif isinstance(item, dict):
            domain = str(
                item.get('domain') or item.get('referring_domain') or
                item.get('linking_domain') or item.get('source_domain') or
                item.get('host') or ''
            ).strip().lower().rstrip('.')
        else:
            continue
        if not domain or domain in seen:
            continue
        seen.add(domain)
        rows.append({
            'domain': domain,
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen') or item.get('release')
        })
    return rows


def _openpagescore_export_links(domain: str):
    """Load and cache up to 50,000 referring domains from OpenPageScore's export."""
    now = datetime.now(timezone.utc).timestamp()
    cached = _OPENSCORE_EXPORT_CACHE.get(domain)
    if cached and now - cached['cached_at'] < _OPENSCORE_CACHE_TTL:
        return cached['data']

    url = 'https://openpagescore.com/export/links?' + urlencode({
        'domain': domain,
        'direction': 'in',
        'format': 'json',
        'limit': _OPENSCORE_EXPORT_LIMIT
    })
    req = Request(url, headers={
        'User-Agent': 'SEO-Master-Pro/1.2 (backlink export; source attribution: OpenPageScore)',
        'Accept': 'application/json'
    })
    try:
        with urlopen(req, timeout=45) as response:
            raw = response.read(25_000_000)
        payload = json.loads(raw.decode('utf-8-sig'))
    except HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(404, 'This domain was not found in the latest OpenPageScore/Common Crawl link releases.')
        if exc.code == 429:
            raise HTTPException(429, 'The free backlink data source is rate-limited. Please wait and try again.')
        raise HTTPException(502, f'OpenPageScore link export returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach the OpenPageScore link export. Please try again.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'The OpenPageScore link export returned unreadable JSON.')
    if not isinstance(payload, (dict, list)):
        raise HTTPException(502, 'The OpenPageScore link export returned an unexpected response.')

    rows = _normalize_openpagescore_link_rows(payload)
    if not rows and payload:
        raise HTTPException(502, 'The OpenPageScore export contained no recognizable referring-domain rows.')
    data = {
        'referring_domains': rows,
        'data_release': payload.get('release') or payload.get('data_release') if isinstance(payload, dict) else None,
        'provider_total': payload.get('total') if isinstance(payload, dict) else None,
        'export_limit': _OPENSCORE_EXPORT_LIMIT
    }
    _OPENSCORE_EXPORT_CACHE[domain] = {'cached_at': now, 'data': data}
    return data



@app.get('/api/backlink-finder')
def backlink_finder(url: str, request: FastAPIRequest, mode: str = 'existing',
                    competitors: str = '', limit: int = 100, offset: int = 0):
    """Find actual referring domains or competitor link-gap domains from OpenPageScore."""
    if mode not in {'existing', 'gap'}:
        raise HTTPException(400, 'Choose existing backlinks or competitor link gap.')
    try:
        target = _validate_public_backlink_target(url)
        target_domain = normalize_site_domain(target)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_public_backlink_rate_limit(request)
    limit = max(1, min(int(limit or 100), 1000))
    offset = max(0, min(int(offset or 0), _OPENSCORE_EXPORT_LIMIT))

    if mode == 'existing':
        # Keep the established metadata/count lookup and load the larger export
        # separately; the export cache prevents each "Generate more" click from
        # repeating the provider download.
        data = public_backlink_lookup(url=target_domain, limit=1000)
        export_data = _openpagescore_export_links(target_domain)
        all_rows = export_data['referring_domains']
        page_rows = all_rows[offset:offset + limit]
        total_count = data.get('referring_domains_total') or export_data.get('provider_total') or len(all_rows)
        try:
            total_count = int(total_count)
        except (TypeError, ValueError):
            total_count = len(all_rows)
        next_offset = offset + len(page_rows)
        has_more = next_offset < len(all_rows)
        return {
            'ok': True,
            'mode': 'existing',
            'target_domain': target_domain,
            'provider': 'OpenPageScore / Common Crawl',
            'data_release': data.get('data_release') or export_data.get('data_release'),
            'total_referring_domains': total_count,
            'total_exported_rows': len(all_rows),
            'referring_domains': page_rows,
            'offset': offset,
            'limit': limit,
            'next_offset': next_offset if has_more else None,
            'has_more': has_more,
            'export_limit': export_data.get('export_limit', _OPENSCORE_EXPORT_LIMIT),
            'export_capped': bool(len(all_rows) >= _OPENSCORE_EXPORT_LIMIT and total_count and total_count > len(all_rows)),
            'scope': 'Domain-level inbound links seen across the last four quarterly releases (about 12 months).',
            'page_level_urls_available': False,
            'notice': (
                'These are actual referring domains in the public Common Crawl link graph. '
                'This free dataset gives domains, not the exact source-page URLs or anchor text, '
                'and it is a sample of the web rather than a complete commercial backlink index. '
                'Generate more loads the next batch of recorded referring domains; it does not create or publish new links.'
            ),
            'source_url': 'https://openpagescore.com/api'
        }

    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor domain for link-gap discovery.')
    if len(raw_competitors) > 10:
        raise HTTPException(400, 'Enter no more than 10 competitor domains.')
    competitor_domains = []
    for raw in raw_competitors:
        try:
            candidate = normalize_site_domain(raw)
        except ValueError:
            raise HTTPException(400, f'Invalid competitor domain: {raw}')
        if candidate == target_domain or candidate in competitor_domains:
            continue
        competitor_domains.append(candidate)
    if not competitor_domains:
        raise HTTPException(400, 'Enter a competitor domain different from your own website.')

    payload = _openpagescore_get('linkgap', {
        'domain': target_domain,
        'competitor': ','.join(competitor_domains),
        'limit': limit
    })
    source_rows = _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if not isinstance(item, dict):
            continue
        domain = str(item.get('domain') or item.get('referring_domain') or '').strip().lower().rstrip('.')
        if not domain or domain == target_domain or domain in seen:
            continue
        seen.add(domain)
        links_to = item.get('links_to') or item.get('competitors') or []
        if isinstance(links_to, str):
            links_to = [links_to]
        rows.append({
            'domain': domain,
            'count': item.get('count') if item.get('count') is not None else len(links_to),
            'links_to': links_to if isinstance(links_to, list) else [],
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen')
        })
        if len(rows) >= limit:
            break
    total = payload.get('total') if isinstance(payload, dict) else None
    if total is None:
        total = len(rows)
    return {
        'ok': True,
        'mode': 'gap',
        'target_domain': target_domain,
        'competitors': competitor_domains,
        'provider': 'OpenPageScore / Common Crawl',
        'data_release': payload.get('release') if isinstance(payload, dict) else None,
        'total_results': total,
        'results': rows,
        'skipped_competitors': payload.get('skipped', []) if isinstance(payload, dict) else [],
        'notice': (
            'These domains already link to one or more selected competitors but were not found '
            'linking to your domain in this public graph. They are relevant outreach prospects, '
            'not guaranteed placements. The source provides referring domains, not the exact '
            'referring-page URLs or anchor text.'
        ),
        'source_url': 'https://openpagescore.com/api'
    }


@app.get('/api/backlink-prospects/direct')
def direct_backlink_prospects(url: str, category: str, country: str,
                              request: FastAPIRequest, topic: str = ''):
    if category not in _DIRECT_BACKLINK_CATEGORIES:
        raise HTTPException(400, 'Choose a valid backlink type.')
    allowed_countries = {
        'India', 'United States', 'United Kingdom', 'Canada',
        'Australia', 'Germany', 'Singapore', 'United Arab Emirates', 'Any'
    }
    if country not in allowed_countries:
        raise HTTPException(400, 'Choose a supported target country.')
    try:
        website_url, target_domain = _link_campaign_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_link_prospect_search_limit(request)
    detected_topic = str(topic or '').strip()[:180]
    if not detected_topic:
        detected_topic = _backlink_topic_from_url(website_url, target_domain)
    opportunity_type, search_operators = _DIRECT_BACKLINK_CATEGORIES[category]
    # Avoid quoting a long title/description as one exact phrase: keep a concise,
    # topic-relevant seed so the submission-site searches can return candidates.
    topic_tokens = re.findall(r'[A-Za-z0-9][A-Za-z0-9+.#-]*', detected_topic)
    topic_query = ' '.join(topic_tokens[:6]) or target_domain.replace('.', ' ')
    market = '' if country == 'Any' else country
    keyword = (topic_query + ' ' + search_operators + ' ' + market + ' -site:' + target_domain).strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    prospects, seen_domains = [], set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain) or domain in seen_domains:
            continue
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': parsed._replace(fragment='').geturl(),
            'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'backlink_type': opportunity_type,
            'source': provider,
            'placement_verified': False
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'target_website': website_url, 'target_domain': target_domain,
        'topic_detected': detected_topic, 'category': category,
        'backlink_type': opportunity_type, 'country': country, 'query': keyword,
        'google_search_url': 'https://www.google.com/search?q=' + quote(keyword, safe=''),
        'google_images_url': ('https://www.google.com/search?tbm=isch&q=' + quote(keyword, safe='')) if category == 'image' else None,
        'provider': provider,
        'google_api_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
        'provider_cost_usd': 0.0 if provider.startswith(('DuckDuckGo', 'Bing public RSS')) else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are websites discovered in public web search. They are potential submission platforms, not confirmed backlink placements or published backlinks. Check whether each site accepts your content type, permits an external link, and is relevant before submitting. Google links open the same search query directly in Google.'
    }


@app.get('/api/backlink-prospects/search')
def search_backlink_prospects(campaign_id: int, category: str = 'all',
                              request: FastAPIRequest = None):
    if category not in _LINK_PROSPECT_SEARCH_TYPES:
        raise HTTPException(400, 'Choose a valid backlink opportunity type.')
    c = db()
    campaign = c.execute(
        'SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)
    ).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')
    if request is not None:
        _check_link_prospect_search_limit(request)
    opportunity_type, terms = _LINK_PROSPECT_SEARCH_TYPES[category]
    niche = str(campaign['niche'] or campaign['site_domain']).strip()
    country = str(campaign['country'] or 'India').strip()
    if country.lower() == 'any':
        country = 'India'
    keyword = (f'"{niche}" {terms} {country}').strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    target_domain = str(campaign['site_domain'] or '').lower()
    prospects, seen_urls, seen_domains = [], set(), set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain):
            continue
        normalized_url = parsed._replace(fragment='').geturl()
        if normalized_url in seen_urls or domain in seen_domains:
            continue
        seen_urls.add(normalized_url)
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': normalized_url, 'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'opportunity_type': opportunity_type,
            'status': 'Prospect — review submission rules'
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'campaign_id': campaign_id,
        'target_website': campaign['website_url'], 'category': category,
        'opportunity_type': opportunity_type, 'country': country, 'query': keyword,
        'provider': provider,
        'provider_cost_usd': 0.0 if provider.startswith('DuckDuckGo') else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are relevant public web search results to review, not verified backlink placements. Check each website’s editorial and submission rules before outreach. No link is published automatically.'
    }



@app.get('/api/providers/status')
def provider_status():
    return {
        'ok': True,
        'keyword_suggestions': {
            'provider': 'Google Autocomplete',
            'available': True,
            'note': 'Phrase ideas only; not search-volume, CPC or difficulty metrics.'
        },
        'web_search': {
            'default_provider': 'DuckDuckGo HTML/Lite public search (free)',
            'fallback_provider': 'Bing public RSS search (free)',
            'optional_provider': 'SerpApi Google Search',
            'serpapi_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
            'note': 'SerpApi usage is controlled by the plan attached to the owner-provided key.'
        },
        'backlinks': {
            'public_provider': 'OpenPageScore / Common Crawl',
            'verified_site_provider': 'Bing Webmaster Tools API',
            'note': 'Free link graph and verified-site data do not equal a complete commercial live backlink index.'
        },
        'dataforseo_enabled': False,
        'paid_data_requests_enabled': False
    }


# Lightweight in-memory guardrails for the public free backlink lookup endpoint.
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
def free_backlink_lookup(url: str, request: FastAPIRequest):
    """Free public backlink overview. DataForSEO is deliberately not called."""
    _check_public_backlink_rate_limit(request)
    try:
        target = _validate_public_backlink_target(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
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
            'Free OpenPageScore/Common Crawl data. Referring-domain figures are based on a quarterly '
            'domain-level graph and are not individual backlink or referring-page totals. '
            'No DataForSEO paid request was sent.'
        ),
        'count_definition': free.get('count_definition'),
        'note': free.get('note')
    }
,
                value, flags=re.I
            )
            if match:
                return value, match.start(), city, match.group(0).strip()
        # Preserve a locality-only location when no recognized city follows it.
        match = re.search(
            r'\b(?:in|near|at)\s+([A-Za-z][A-Za-z0-9&.\'’ -]{1,48})\s*
        service_text = chosen[:location_match.start()].strip(' ,:-')
        # If title uses "Best X" keep the modifier; never add unsupported superlatives.
        modifier_match = re.match(r'^(best|top|leading|trusted|professional)\s+(.+)$', service_text, flags=re.I)
        if modifier_match:
            modifier = modifier_match.group(1).title()
            service_text = modifier_match.group(2).strip()
            recommended = f'{modifier} {service_text} in {location_text}'
        else:
            recommended = f'{service_text} in {location_text}'
        pattern = 'Main service/topic + locality + city'
    else:
        recommended = chosen
        pattern = 'Main topic / target keyword'

    # Normalize sentence case without changing acronyms or brand styling more than necessary.
    recommended = re.sub(r'\s+', ' ', recommended).strip(' .,:;|-')
    if len(recommended) > 100:
        recommended = recommended[:97].rsplit(' ', 1)[0].rstrip(' ,;:-')
    if recommended and recommended[-1] in '.!?':
        recommended = recommended[:-1].rstrip()

    # Preserve an existing H1 only when it already expresses the target phrase cleanly.
    good_existing = (
        len(current) == 1
        and 3 <= len(current[0].split()) <= 14
        and len(_onpage_h1_tokens(current[0]).intersection(_onpage_h1_tokens(recommended)))
            >= max(2, min(5, len(_onpage_h1_tokens(recommended))))
        and current[0].casefold() == recommended.casefold()
    )
    if good_existing:
        recommended = current[0]
        reason = 'The existing H1 already matches the primary page topic and location naturally, so it has been retained.'
        rewritten = False
    elif not current:
        reason = 'No H1 was detected. This is a new, concise H1 built from the page’s main keyword and location signals.'
        rewritten = True
    elif len(current) > 1:
        reason = f'{len(current)} H1 headings were detected. Use one main H1 focused on the primary keyword and location.'
        rewritten = True
    else:
        reason = 'The previous H1 did not express the main target phrase clearly. This version uses the main keyword and location without adding section headings.'
        rewritten = True

    evidence = []
    if title_clean:
        evidence.append('SEO title: ' + title_clean)
    if current:
        evidence.append('Existing H1: ' + ' | '.join(current[:3]))
    if local_phrase:
        evidence.append('Detected local phrase: ' + location_match.group(0).strip())
    if suggestions:
        evidence.append('Related search suggestion checked: ' + suggestions[0])
    if not evidence:
        evidence.append('Built from the detected page topic.')
    return {
        'h1': recommended,
        'reason': reason,
        'basis': ' | '.join(evidence),
        'pattern': pattern,
        'rewritten': rewritten
    }



def _onpage_seo_draft(url, report):
    """Create a page-specific SEO pack using only signals observed in the fetched page."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower().removeprefix('www.')
    brand = re.sub(r'[-_.]+', ' ', host.split(':')[0].split('.')[0]).strip().title() or host
    h1_values = [str(item).strip() for item in report.get('h1') or [] if str(item).strip()]
    h2_values = [str(item).strip() for item in report.get('h2') or [] if str(item).strip()]
    h3_values = [str(item).strip() for item in report.get('h3') or [] if str(item).strip()]
    title_current = ' '.join(str(report.get('title') or '').split()).strip()
    topic = h1_values[0] if h1_values else title_current
    topic = re.split(r'\s+[|–—]\s+', topic)[0].strip()
    if not topic:
        slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
        topic = re.sub(r'[-_]+', ' ', slug).strip().title() if slug else brand
    topic = re.sub(r'\s+', ' ', topic).strip(' |–—:-')
    if len(topic) > 90:
        topic = topic[:87].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if not topic:
        topic = brand

    content_excerpt = ' '.join(str(report.get('content_excerpt') or '').split())
    sentences = [part.strip() for part in re.split(r'(?<=[.!?।])\s+', content_excerpt) if len(part.split()) >= 6]
    evidence_sentence = next((part for part in sentences if not part.lower().startswith(('home ', 'menu ', 'search ', 'skip to '))), '')
    if len(evidence_sentence) > 300:
        evidence_sentence = evidence_sentence[:297].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'

    suffix = ' | ' + brand
    if title_current and 15 <= len(title_current) <= 60 and topic.casefold() in title_current.casefold():
        recommended_title = title_current
    else:
        title_topic = topic
        available = max(8, 60 - len(suffix))
        if len(title_topic) > available:
            title_topic = title_topic[:available].rsplit(' ', 1)[0].rstrip(' ,;:-')
        candidate = title_topic + suffix
        recommended_title = candidate if len(candidate) <= 60 else title_topic[:60].rstrip()
    if not recommended_title:
        recommended_title = topic[:60]

    meta_current = ' '.join(str(report.get('description') or '').split()).strip()
    if evidence_sentence:
        meta_source = evidence_sentence
        if topic.casefold() not in meta_source.casefold():
            meta_source = topic + ': ' + meta_source
        recommended_meta = meta_source
    else:
        recommended_meta = f'{topic} — key information, important details and useful next steps.'
    if len(recommended_meta) > 160:
        recommended_meta = recommended_meta[:157].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if len(recommended_meta) < 70:
        extra = f' Learn more about {topic} and review the details on this page.'
        recommended_meta = (recommended_meta + extra)[:160]

    recommended_h1 = h1_values[0] if h1_values else topic
    h2_outline = h2_values[:8]
    if not h2_outline:
        h2_outline = [
            f'Overview of {topic}',
            f'Important details about {topic}',
            f'How to proceed with {topic}',
            'Frequently asked questions'
        ]
    elif not any('frequently asked' in item.casefold() or item.casefold().startswith('faq') for item in h2_outline):
        h2_outline.append('Frequently asked questions')
    h3_outline = h3_values[:10]
    if not h3_outline and h2_outline:
        h3_outline = [f'Key points to cover under {item}' for item in h2_outline[:4]]

    stop_words = {
        'the', 'and', 'for', 'with', 'from', 'this', 'that', 'there', 'their', 'your',
        'you', 'are', 'was', 'were', 'has', 'have', 'had', 'not', 'but', 'can',
        'will', 'would', 'could', 'should', 'about', 'into', 'onto', 'than', 'then',
        'when', 'where', 'what', 'which', 'who', 'why', 'how', 'all', 'any', 'our',
        'out', 'its', 'they', 'them', 'his', 'her', 'she', 'him', 'been', 'being',
        'also', 'more', 'most', 'some', 'such', 'only', 'other', 'these', 'those',
        'here', 'there', 'each', 'per', 'via', 'www', 'http', 'https', 'com',
        'home', 'page', 'site', 'official', 'latest', 'read', 'click'
    }
    source_for_terms = ' '.join([topic, title_current, ' '.join(h1_values), ' '.join(h2_values), content_excerpt[:1800]])
    words = re.findall(r'[^\W_]{3,}', source_for_terms.lower(), flags=re.UNICODE)
    term_counts = Counter(word for word in words if word not in stop_words and not word.isdigit())
    phrase_counts = Counter()
    for heading in [topic] + h2_values + h3_values:
        heading_words = [w for w in re.findall(r'[^\W_]{3,}', heading.lower(), flags=re.UNICODE) if w not in stop_words]
        if 2 <= len(heading_words) <= 5:
            phrase_counts[' '.join(heading_words)] += 4
    for size in (2, 3):
        for index in range(max(0, len(words) - size + 1)):
            phrase = words[index:index + size]
            if phrase[0] in stop_words or phrase[-1] in stop_words:
                continue
            if len(set(phrase)) == 1:
                continue
            phrase_counts[' '.join(phrase)] += 1
    secondary_keywords = []
    for phrase, _count in phrase_counts.most_common(30):
        if phrase.casefold() != topic.casefold() and phrase not in secondary_keywords:
            secondary_keywords.append(phrase)
        if len(secondary_keywords) >= 8:
            break
    if not secondary_keywords:
        secondary_keywords = [word for word, _count in term_counts.most_common(8) if word.casefold() != topic.casefold()]

    intent_text = ' '.join([topic, title_current, ' '.join(h2_values), content_excerpt[:900]]).lower()
    if re.search(r'\b(apply|register|signup|sign up|buy|book|download|login|log in|submit|order)\b', intent_text):
        search_intent = 'Transactional / action-oriented (inferred)'
    elif re.search(r'\b(price|cost|best|top|review|compare|vs|features)\b', intent_text):
        search_intent = 'Commercial investigation (inferred)'
    elif re.search(r'\b(what is|how to|guide|meaning|benefits|why|explained)\b', intent_text):
        search_intent = 'Informational (inferred)'
    else:
        search_intent = 'Review against the page purpose and target query'

    current_slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
    slug_source = re.sub(r'[^\w\s-]', '', topic.lower(), flags=re.UNICODE)
    recommended_slug = re.sub(r'[-\s]+', '-', slug_source).strip('-')[:75] or current_slug
    current_slug = current_slug or '(homepage)'

    intro = (
        f'{topic}. {evidence_sentence}'
        if evidence_sentence and evidence_sentence.casefold() != topic.casefold()
        else f'This page is about {topic}. Use the verified information already on the page to explain the topic, answer the visitor’s main question and provide a clear next step.'
    )
    if len(intro) > 550:
        intro = intro[:547].rsplit(' ', 1)[0].rstrip() + '…'

    images = report.get('image_items') or []
    image_alt_suggestions = []
    for image in images:
        if image.get('alt_present') and image.get('alt'):
            continue
        image_src = str(image.get('src') or '').strip()
        image_title = str(image.get('title') or '').strip()
        file_name = urlparse(image_src).path.rsplit('/', 1)[-1]
        file_stem = re.sub(r'\.[a-z0-9]{2,6}$', '', file_name, flags=re.I)
        file_words = re.sub(r'[-_]+', ' ', file_stem).strip()
        suggestion = image_title or (file_words if len(file_words) >= 4 else '')
        if suggestion:
            suggestion = f'{suggestion} — {topic}'
        else:
            suggestion = ''
        image_alt_suggestions.append({
            'image_url': image_src,
            'suggested_alt': suggestion,
            'note': 'Confirm the visible image before using this alt text. Leave alt empty for decorative images.'
        })
        if len(image_alt_suggestions) >= 20:
            break

    meta_keywords_current = str(report.get('meta_keywords') or '').strip()
    social_meta = report.get('social_meta') or {}
    canonical = str(report.get('canonical') or '').strip()
    schema = {
        '@context': 'https://schema.org',
        '@type': 'WebPage',
        'name': topic,
        'url': url,
        'description': recommended_meta
    }
    schema_jsonld = json.dumps(schema, ensure_ascii=False, indent=2)
    issues = []
    if not title_current:
        issues.append('Add a unique SEO title for this page.')
    elif len(title_current) > 60:
        issues.append('Review the long title and make the page topic clear near the beginning.')
    if not meta_current:
        issues.append('Add a unique meta description for this page.')
    elif len(meta_current) > 160:
        issues.append('Review the meta description for clarity and unnecessary repetition.')
    if not h1_values:
        issues.append('Add one clear, visible H1 that describes the main page topic.')
    elif len(h1_values) > 1:
        issues.append('Review the H1 hierarchy; keep the main page topic unmistakable.')
    if not h2_values:
        issues.append('Add descriptive section headings to organize the page for readers.')
    if int(report.get('word_count') or 0) < 120:
        issues.append('Review whether the page answers the visitor intent fully; there is no required Google word count.')
    if int(report.get('images_missing_alt') or 0) > 0:
        issues.append(f'Write descriptive alt text for {int(report.get("images_missing_alt") or 0)} informative image(s) missing the attribute.')
    if int(report.get('internal_links') or 0) < 2:
        issues.append('Add relevant contextual links to related pages where they genuinely help visitors.')
    if report.get('noindex'):
        issues.append('A noindex directive was detected. Confirm whether this page should appear in search before changing it.')
    if not canonical:
        issues.append('Review whether this page needs a canonical URL; it is useful for duplicate or similar URLs but not mandatory on every page.')

    return {
        'focus_keyword': topic,
        'secondary_keywords': secondary_keywords,
        'search_intent': search_intent,
        'source_excerpt': evidence_sentence or content_excerpt[:500],
        'recommended': {
            'title': recommended_title,
            'meta_description': recommended_meta,
            'slug': recommended_slug,
            'h1': recommended_h1,
            'intro_paragraph': intro,
            'h2_outline': h2_outline,
            'h3_outline': h3_outline,
            'faq_questions': [
                f'What should readers know about {topic}?',
                f'Who is {topic} relevant to?',
                f'What is the next step for someone interested in {topic}?'
            ],
            'image_alt_suggestions': image_alt_suggestions,
            'internal_link_suggestions': [],
            'og_title': recommended_title,
            'og_description': recommended_meta,
            'schema_jsonld': schema_jsonld
        },
        'issues': issues,
        'current': {
            'title': title_current,
            'meta_description': meta_current,
            'meta_keywords': meta_keywords_current,
            'og_title': social_meta.get('og:title') or '',
            'og_description': social_meta.get('og:description') or '',
            'h1': h1_values,
            'h2': h2_values,
            'h3': h3_values,
            'slug': current_slug,
            'canonical': canonical,
            'schema_types': report.get('schema_types') or [],
            'word_count': int(report.get('word_count') or 0),
            'noindex': bool(report.get('noindex'))
        }
    }

_ONPAGE_WRITER_CALLS = []
_ONPAGE_WRITER_PER_IP_PER_HOUR = 6


@app.get('/api/onpage-seo-writer')
def onpage_seo_writer(url: str, request: FastAPIRequest, max_pages: int = 50, country: str = 'in', language: str = 'en'):
    """Discover same-host pages and create editable on-page SEO drafts for each."""
    if max_pages < 1 or max_pages > 100:
        raise HTTPException(400, 'Choose a page limit from 1 to 100.')
    raw_url = (url or '').strip()
    if not raw_url or len(raw_url) > 2048:
        raise HTTPException(400, 'Enter your public website URL.')
    candidate = raw_url if re.match(r'^https?://', raw_url, flags=re.I) else 'https://' + raw_url
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public HTTP or HTTPS website URL.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    root_host = parsed.hostname.lower().removeprefix('www.')
    country = re.sub(r'[^a-z]', '', str(country or 'in').lower())[:2] or 'in'
    language = re.sub(r'[^a-z-]', '', str(language or 'en').lower())[:8] or 'en'
    start_url = parsed._replace(fragment='', query='').geturl()
    origin = f'{parsed.scheme}://{parsed.netloc}'
    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _ONPAGE_WRITER_CALLS
    _ONPAGE_WRITER_CALLS = [item for item in _ONPAGE_WRITER_CALLS if item['ts'] > now - 3600]
    if sum(1 for item in _ONPAGE_WRITER_CALLS if item['ip'] == ip) >= _ONPAGE_WRITER_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 6 on-page SEO crawls for the last 60 minutes. Please retry later.')
    _ONPAGE_WRITER_CALLS.append({'ts': now, 'ip': ip})

    sitemap_pages, sitemap_checks, robots_status = _onpage_sitemap_discovery(start_url, root_host)
    seed_urls = [start_url, origin + '/'] + sitemap_pages
    queued = []
    sources = {}
    seen = set()
    for item in seed_urls:
        scoped = _onpage_scoped_url(item, root_host)
        if scoped and scoped not in seen:
            seen.add(scoped)
            queued.append(scoped)
            sources[scoped] = 'Submitted URL' if scoped == start_url else ('XML sitemap' if scoped in sitemap_pages else 'Home page')
    pages = []
    failed_pages = []
    fetched_urls = set()
    max_discovered = 5000
    workers = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while queued and len(pages) + len(failed_pages) < max_pages:
            batch_size = min(workers, max_pages - len(pages) - len(failed_pages))
            batch = queued[:batch_size]
            del queued[:batch_size]
            results = list(pool.map(_onpage_fetch_one, batch))
            for requested_url, item in zip(batch, results):
                if not item.get('ok'):
                    failed_pages.append({'url': item['url'], 'error': item.get('error')})
                    continue
                final_page_url = item['url']
                if final_page_url in fetched_urls:
                    continue
                fetched_urls.add(final_page_url)
                report = item['report']
                draft = _onpage_seo_draft(final_page_url, report)
                pages.append({
                    'url': final_page_url,
                    'source': sources.get(requested_url, 'Internal link'),
                    'status': report.get('status'),
                    'score': report.get('score'),
                    'title': report.get('title') or '',
                    'description': report.get('description') or '',
                    'h1': report.get('h1') or [],
                    'h2': report.get('h2') or [],
                    'word_count': report.get('word_count') or 0,
                    'images_missing_alt': report.get('images_missing_alt') or 0,
                    'internal_links': report.get('internal_links') or 0,
                    'internal_urls': report.get('internal_urls') or [],
                    'canonical': report.get('canonical') or '',
                    'schema_types': report.get('schema_types') or [],
                    '_keyword_context': {
                        'title': report.get('title') or '',
                        'h1': (report.get('h1') or [])[:4],
                        'h2': (report.get('h2') or [])[:12],
                        'h3': (report.get('h3') or [])[:8],
                        'headings': (report.get('h2') or [])[:8] + (report.get('h3') or [])[:5],
                        'content_excerpt': report.get('content_excerpt') or ''
                    },
                    'draft': draft
                })
                for linked in report.get('internal_urls') or []:
                    scoped = _onpage_scoped_url(linked, root_host)
                    if scoped and _onpage_is_html_candidate(scoped) and scoped not in seen and len(seen) < max_discovered:
                        seen.add(scoped)
                        queued.append(scoped)
                        sources[scoped] = 'Internal link'
    # Fetch richer keyword ideas for each analyzed page without slowing the page-fetch loop.
    def enrich_page_keywords(page):
        context = page.pop('_keyword_context', {})
        draft = page.get('draft') or {}
        research = _onpage_keyword_research(
            draft.get('focus_keyword') or page.get('title') or page.get('url'),
            context.get('title') or page.get('title') or '',
            context.get('headings') or page.get('h2') or [],
            context.get('content_excerpt') or '',
            country=country,
            language=language
        )
        draft['keyword_research'] = research
        researched = [item['keyword'] for item in research.get('suggestions') or []]
        existing = [item for item in draft.get('secondary_keywords') or [] if item]
        draft['secondary_keywords'] = list(dict.fromkeys(researched + existing))[:30]
        h1_result = _onpage_recommend_h1(
            context.get('title') or page.get('title') or '',
            context.get('h1') or page.get('h1') or [],
            context.get('h2') or page.get('h2') or [],
            context.get('h3') or [],
            draft.get('focus_keyword') or page.get('title') or '',
            content=context.get('content_excerpt') or '',
            keyword_suggestions=research.get('suggestions') or []
        )
        recommended = draft.setdefault('recommended', {})
        recommended['h1'] = h1_result['h1']
        recommended['h1_reason'] = h1_result['reason']
        recommended['h1_basis'] = h1_result['basis']
        recommended['h1_pattern'] = h1_result['pattern']
        recommended['h1_rewritten'] = h1_result['rewritten']
        return page

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as keyword_pool:
        pages = list(keyword_pool.map(enrich_page_keywords, pages))

    # Suggest contextual links to other analyzed pages with overlapping page-topic terms.
    def topic_terms(value):
        return {
            word for word in re.findall(r'[^\W_]{3,}', str(value or '').lower(), flags=re.UNICODE)
            if word not in {'the', 'and', 'for', 'with', 'from', 'this', 'that', 'your', 'our', 'about', 'how', 'what', 'why', 'page', 'home', 'latest'}
        }
    for page in pages:
        page_terms = topic_terms(page.get('draft', {}).get('focus_keyword'))
        related = []
        for target in pages:
            if target['url'] == page['url']:
                continue
            target_terms = topic_terms(target.get('draft', {}).get('focus_keyword'))
            overlap = page_terms.intersection(target_terms)
            if not overlap:
                continue
            existing = target['url'] in set(page.get('internal_urls') or [])
            related.append({
                'target_url': target['url'],
                'anchor_text': target.get('draft', {}).get('focus_keyword') or target.get('title') or target['url'],
                'relationship': 'Related topic: ' + ', '.join(sorted(overlap)[:4]),
                'existing_link': existing,
                'relevance_terms': len(overlap)
            })
        related.sort(key=lambda item: (not item['existing_link'], -item['relevance_terms'], item['target_url']))
        page['draft']['recommended']['internal_link_suggestions'] = related[:5]

    # Mark repeated current titles/descriptions so duplicates are not overlooked.
    title_counts = Counter(item['title'].strip().casefold() for item in pages if item['title'].strip())
    description_counts = Counter(item['description'].strip().casefold() for item in pages if item['description'].strip())
    for item in pages:
        if item['title'].strip() and title_counts[item['title'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current title is duplicated across analyzed pages; create a distinct title.')
        if item['description'].strip() and description_counts[item['description'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current meta description is duplicated across analyzed pages; write a unique description.')
        if item['draft']['recommended']['title'].strip().casefold() == item['title'].strip().casefold() and item['draft']['issues']:
            # Keep an existing good title when no title rewrite is needed; issues explain remaining work.
            pass

    if not pages:
        details = failed_pages[:5]
        raise HTTPException(502, 'No pages could be analyzed. The site may block automated requests or return JavaScript-only pages. Details: ' + json.dumps(details, ensure_ascii=False))
    discovered_count = len(seen)
    limit_reached = len(pages) + len(failed_pages) >= max_pages and bool(queued)
    return {
        'ok': True,
        'site': origin,
        'root_host': root_host,
        'keyword_target': {'country': country, 'language': language},
        'summary': {
            'pages_analyzed': len(pages),
            'pages_discovered': discovered_count,
            'failed_pages': len(failed_pages),
            'pages_with_issues': sum(1 for item in pages if item['draft']['issues']),
            'pages_with_missing_title': sum(1 for item in pages if not item['title']),
            'pages_with_missing_description': sum(1 for item in pages if not item['description']),
            'pages_missing_h1': sum(1 for item in pages if not item.get('h1')),
            'pages_missing_alt': sum(1 for item in pages if int(item.get('images_missing_alt') or 0) > 0),
            'duplicate_titles': sum(1 for count in title_counts.values() if count > 1),
            'duplicate_descriptions': sum(1 for count in description_counts.values() if count > 1),
            'average_seo_score': round(sum(float(item.get('score') or 0) for item in pages) / len(pages), 1) if pages else 0,
            'google_keyword_suggestions': sum(len((item.get('draft', {}).get('keyword_research') or {}).get('suggestions') or []) for item in pages)
        },
        'crawl': {
            'page_limit': max_pages,
            'limit_reached': limit_reached,
            'sitemap_pages_found': len(sitemap_pages),
            'sitemaps_checked': sitemap_checks,
            'robots_txt_status': robots_status,
            'queued_not_yet_analyzed': len(queued),
            'coverage_note': (
                f'Analyzed {len(pages)} accessible HTML pages from sitemap and same-host links. '
                + (f'The {max_pages}-page limit was reached; {len(queued)} discovered URLs remain in the crawl queue.' if limit_reached else 'The discovered sitemap and link queue was exhausted.')
                + ' URLs requiring JavaScript rendering, blocked pages, query-string variants and pages absent from sitemaps or fetched links may not be included.'
            )
        },
        'pages': pages,
        'failed_pages': failed_pages
    }

def _calculate_audit_score(checks):
    """Normalize earned points over checks that genuinely apply to this page."""
    applicable = [item for item in checks if item.get('applicable', True)]
    available = sum(int(item.get('max_points') or 0) for item in applicable)
    earned = sum(int(item.get('points') or 0) for item in applicable)
    score = round((earned / available) * 100) if available else 0
    return score, earned, available, len(applicable)


def fetch(url, include_sitewide=True):
    url = (url or '').strip()
    if not url:
        raise ValueError('Enter a website URL.')
    if not re.match(r'^https?://', url, flags=re.I):
        url = 'https://' + url
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL.')
    validate_public_host(parsed.hostname)

    req = Request(url, headers={
        'User-Agent': 'SEOMasterProBot/1.1 (+technical SEO audit)',
        'Accept': 'text/html,application/xhtml+xml'
    })
    try:
        response = SAFE_OPENER.open(req, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read(2000000)
        final = response.geturl()
        status = getattr(response, 'status', None) or response.getcode()
        headers = response.headers
        ctype = headers.get('Content-Type', '')
        x_robots = headers.get('X-Robots-Tag', '') or ''

    if 'html' not in ctype.lower():
        raise ValueError(f'The URL returned HTTP {status} with Content-Type "{ctype or "unknown"}", not an HTML document.')

    parser = PageParser()
    parser.feed(raw.decode('utf-8', 'replace'))
    parser.close()

    title = ' '.join(parser.title_parts).strip()
    desc = parser.meta.get('description', '').strip()
    h1 = parser.headings[1]
    h2 = parser.headings[2]
    h3 = parser.headings[3]
    visible_text = ' '.join(parser.text)
    words = re.findall(r"[\w'-]+", visible_text)
    response_headers_robots = str(x_robots)
    robots_directives = ' '.join([
        parser.meta.get('robots', ''),
        parser.meta.get('googlebot', ''),
        response_headers_robots
    ]).lower()
    # "none" is a robots directive equivalent to "noindex, nofollow".
    robot_tokens = set(re.findall(r'[a-z_-]+', robots_directives))
    noindex = 'noindex' in robot_tokens or 'none' in robot_tokens
    nofollow = 'nofollow' in robot_tokens or 'none' in robot_tokens

    canonical_values = parser.canonical_hrefs
    canonical = urljoin(final, canonical_values[0]) if canonical_values else ''
    canonical_valid = True
    if canonical:
        canonical_parsed = urlparse(canonical)
        canonical_valid = canonical_parsed.scheme in ('http', 'https') and bool(canonical_parsed.hostname)

    final_host = (urlparse(final).hostname or '').lower()
    internal_links = 0
    external_links = 0
    internal_urls = []
    internal_seen = set()
    for href in parser.link_hrefs:
        target = urlparse(urljoin(final, href))
        if target.scheme in ('http', 'https') and target.hostname:
            if target.hostname.lower().removeprefix('www.') == final_host.lower().removeprefix('www.'):
                internal_links += 1
                normalized = target._replace(fragment='').geturl()
                if normalized not in internal_seen and len(internal_urls) < 300:
                    internal_seen.add(normalized)
                    internal_urls.append(normalized)
            else:
                external_links += 1

    viewport = parser.meta.get('viewport', '')
    viewport_mobile = bool(re.search(r'width\s*=\s*device-width', viewport, flags=re.I))
    lang = str(parser.html_attrs.get('lang') or '').strip()
    title_length = len(title)
    desc_length = len(desc)

    checks = []
    def add_check(name, passed, weight, evidence, advice, category, applicable=True):
        passed = bool(passed) if applicable else None
        checks.append({
            'name': name,
            'status': ('pass' if passed else 'warning') if applicable else 'not_applicable',
            'passed': passed,
            'applicable': bool(applicable),
            'points': weight if applicable and passed else 0,
            'max_points': weight,
            'evidence': str(evidence),
            'advice': advice if applicable and not passed else '',
            'category': category
        })

    # The 100-point framework is an internal diagnostic, not a Google score.
    # Optional checks are excluded from the denominator when they do not apply.
    add_check('HTTP response', 200 <= int(status) < 300, 15,
        f'HTTP {status}', 'The page should return a successful 2xx response to visitors and crawlers.', 'Crawlability')
    add_check('Indexing directive', not noindex, 15,
        ('No noindex directive found in returned HTML or X-Robots-Tag.' if not noindex else 'A noindex directive was found in robots meta or X-Robots-Tag.'),
        'Remove noindex only when this page is intended to appear in search results. Also review robots.txt and Search Console.', 'Indexability')
    add_check('HTTPS', urlparse(final).scheme.lower() == 'https', 10,
        f'Final URL: {final}', 'Serve the public page over HTTPS and redirect HTTP URLs to HTTPS.', 'Security')
    add_check('Mobile viewport', viewport_mobile, 10,
        (f'Viewport meta: {viewport}' if viewport else 'No viewport meta tag was found.'),
        'Add a viewport meta tag such as width=device-width, initial-scale=1.', 'Mobile')
    add_check('HTML title element', bool(title), 10,
        (f'Title element found ({title_length} characters): {title}' if title else 'No non-empty title element was found.'),
        'Add one descriptive title that clearly identifies this page.', 'Search appearance')
    add_check('Title length guidance', 15 <= title_length <= 60, 5,
        (f'{title_length} characters; the tool uses 15–60 characters as a practical review range.' if title else 'Not scored because no title was found.'),
        'Review whether the title is specific and concise. The 15–60 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(title))
    add_check('Meta description', bool(desc), 5,
        (f'Meta description found ({desc_length} characters): {desc}' if desc else 'No meta description was found.'),
        'Add a unique, accurate summary of the page. Search engines may choose a different snippet.', 'Search appearance')
    add_check('Meta description length guidance', 70 <= desc_length <= 160, 5,
        (f'{desc_length} characters; the tool uses 70–160 characters as a practical review range.' if desc else 'Not scored because no meta description was found.'),
        'Review whether the description summarizes the page clearly. The 70–160 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(desc))
    add_check('Primary H1 heading', len(h1) >= 1, 10,
        (f'{len(h1)} H1 heading(s) found: ' + ' | '.join(h1[:3])) if h1 else 'No H1 heading text was found in returned HTML.',
        'Add a clear main heading that describes the page. Multiple H1 elements are not automatically treated as an SEO error.', 'Content structure')
    add_check('HTML language', bool(lang), 5,
        (f'<html lang="{lang}">' if lang else 'The root html element has no lang attribute.'),
        'Set the correct language code on the root html element, for example lang="en" or lang="te".', 'Accessibility')
    add_check('Image alt coverage', parser.images_missing_alt == 0, 5,
        f'{parser.images} image(s) found; {parser.images_missing_alt} without an alt attribute; {parser.images_empty_alt} with an empty alt attribute.',
        'Add descriptive alt text to informative images. Keep alt="" for decorative images; an empty alt is not automatically an error.',
        'Accessibility', applicable=parser.images > 0)
    add_check('Canonical URL', canonical_valid, 5,
        (f'Canonical URL resolves to: {canonical}' if canonical else 'No canonical URL declared. This is optional for pages without duplicate or near-duplicate URLs.'),
        'Check that the canonical declaration resolves to the intended public URL.',
        'Indexability', applicable=bool(canonical))
    score, score_earned, score_available, scored_check_count = _calculate_audit_score(checks)
    not_applicable_check_count = len(checks) - scored_check_count

    observations = []
    if len(h1) > 1:
        observations.append({'name': 'Multiple H1 headings', 'status': 'info',
            'evidence': f'{len(h1)} H1 headings found: ' + ' | '.join(h1[:10]),
            'advice': 'Review the heading hierarchy for clarity. Multiple H1 elements are not automatically a Google penalty.'})
    if parser.title_count > 1:
        observations.append({'name': 'Multiple title elements', 'status': 'warning',
            'evidence': f'{parser.title_count} title elements were found.',
            'advice': 'Keep one clear title element in the document head.'})
    if canonical:
        observations.append({'name': 'Canonical URL', 'status': 'pass' if canonical_valid else 'warning',
            'evidence': canonical,
            'advice': '' if canonical_valid else 'The canonical URL could not be parsed as an absolute HTTP or HTTPS URL.'})
        if len(canonical_values) > 1:
            observations.append({'name': 'Multiple canonical declarations', 'status': 'warning',
                'evidence': f'{len(canonical_values)} canonical link elements were found.',
                'advice': 'Keep one canonical declaration unless you have a deliberate, tested reason otherwise.'})
    else:
        observations.append({'name': 'Canonical URL', 'status': 'info',
            'evidence': 'No canonical link element found.',
            'advice': 'A canonical tag is useful when duplicate or very similar URLs exist; it is not mandatory on every page.'})
    if title_length > 70:
        observations.append({'name': 'Long title text', 'status': 'info',
            'evidence': f'{title_length} characters.',
            'advice': 'Review whether the title is concise and specific. Google does not enforce a fixed character limit.'})
    if parser.meta_counts.get('description', 0) > 1:
        observations.append({'name': 'Multiple meta descriptions', 'status': 'warning',
            'evidence': f'{parser.meta_counts["description"]} description tags found.',
            'advice': 'Keep one accurate meta description for this page.'})
    observations.append({'name': 'Visible text length', 'status': 'info',
        'evidence': f'{len(words)} words were extracted from returned HTML.',
        'advice': 'There is no Google-recommended minimum word count. Review whether the content fully serves the visitor’s purpose.'})
    observations.append({'name': 'Heading outline', 'status': 'info',
        'evidence': f'H1: {len(h1)} · H2: {len(h2)} · H3: {len(h3)}',
        'advice': 'Use headings to organize the page for readers. The number of headings is not itself a ranking score.'})
    observations.append({'name': 'Links', 'status': 'info',
        'evidence': f'{len(parser.link_hrefs)} links with href attributes; {internal_links} internal and {external_links} external HTTP(S) links.',
        'advice': 'Check important internal links manually. This audit does not crawl every destination or evaluate anchor-text quality.'})

    valid_jsonld, invalid_jsonld, schema_types = _jsonld_summary(parser.jsonld_blocks)
    observations.append({
        'name': 'JSON-LD structured data syntax',
        'status': 'info' if not parser.jsonld_blocks else ('pass' if invalid_jsonld == 0 else 'warning'),
        'evidence': (f'{valid_jsonld} valid JSON-LD block(s), {invalid_jsonld} invalid block(s). Types: {", ".join(schema_types) if schema_types else "none detected"}.' if parser.jsonld_blocks else 'No application/ld+json block found in returned HTML.'),
        'advice': 'This checks JSON syntax only, not full Schema.org correctness or rich-result eligibility. Structured data is optional; validate supported markup with Google’s Rich Results Test.'
    })

    robots_result, sitemap_results = _robots_sitemap_info(final) if include_sitewide else ({'status': None, 'url': ''}, [])
    observations.append({
        'name': 'robots.txt',
        'status': 'info',
        'evidence': (f'Found at {robots_result.get("url")}.' if robots_result.get('status') == 200 else
            f'HTTP {robots_result.get("status") or "unavailable"}; this audit could not confirm a robots.txt response.'),
        'advice': 'Review robots.txt rules in Search Console if important pages are not being crawled. This basic check does not fully simulate Googlebot rule matching.'
    })
    for item in sitemap_results:
        observations.append({
            'name': 'XML sitemap',
            'status': 'info',
            'evidence': f'{item.get("kind")}: {item.get("url")} · HTTP {item.get("status")}' +
                (f' · {item.get("entries")} <loc> entries' if item.get('entries') is not None else ''),
            'advice': item.get('note') or 'A sitemap can help search engines discover canonical URLs; it does not guarantee indexing.'
        })

    return {
        'url': final, 'status': status, 'content_type': ctype,
        'score': score, 'score_label': 'On-page technical audit score',
        'score_earned': score_earned, 'score_available': score_available,
        'score_scored_checks': scored_check_count,
        'score_not_applicable_checks': not_applicable_check_count,
        'score_note': 'A 0–100 internal diagnostic normalized over applicable checks. No-image and optional canonical checks are not treated as automatic passes or failures. Title and description length ranges are heuristics, not Google limits. This is not a Google score or ranking prediction.',
        'checks': checks, 'observations': observations,
        'title': title, 'title_length': title_length, 'title_count': parser.title_count,
        'description': desc, 'description_length': desc_length,
        'meta_keywords': parser.meta.get('keywords', ''),
        'social_meta': parser.social_meta,
        'h1': h1, 'h2': h2[:50], 'h3': h3[:50],
        'word_count': len(words), 'content_excerpt': visible_text[:2400], 'internal_urls': internal_urls,
        'images': parser.images, 'image_items': parser.image_items[:100],
        'images_missing_alt': parser.images_missing_alt,
        'images_empty_alt': parser.images_empty_alt,
        'links': len(parser.link_hrefs), 'internal_links': internal_links, 'external_links': external_links,
        'canonical': canonical, 'robots_meta': parser.meta.get('robots', ''),
        'googlebot_meta': parser.meta.get('googlebot', ''), 'x_robots_tag': response_headers_robots,
        'noindex': noindex, 'nofollow': nofollow, 'viewport': viewport, 'language': lang,
        'hreflang_count': len(parser.hreflang),
        'jsonld_valid_blocks': valid_jsonld, 'jsonld_invalid_blocks': invalid_jsonld,
        'schema_types': schema_types, 'robots_txt_status': robots_result.get('status'),
        'sitemaps': sitemap_results,
        'audit_scope': 'The audit reads the HTML returned by the server. It does not execute JavaScript, crawl the whole site, test Core Web Vitals, verify Google indexing, or judge the factual usefulness of the content.',
        'limitations': [
            'JavaScript-rendered content may not appear in the HTML snapshot read by this audit.',
            'The checklist score is an internal diagnostic, not a Google ranking score.',
            'Use Search Console URL Inspection for Google’s live crawl/indexing view and PageSpeed Insights for performance/Core Web Vitals.'
        ]
    }


@app.api_route('/', methods=['GET','HEAD'], response_class=HTMLResponse)
def home(): return (BASE/'index.html').read_text(encoding='utf-8')
_TRAFFIC_TEST_CALLS = []
_TRAFFIC_TEST_MAX_PER_MINUTE = 20
_TRAFFIC_TEST_MAX_PER_DAY = 200

@app.get('/api/traffic-test/check')
def traffic_test_check(url: str, request: FastAPIRequest):
    """Perform one bounded HEAD availability check; never load page content or run browser scripts."""
    raw = (url or '').strip()
    if len(raw) > 2048:
        raise HTTPException(400, 'The website URL is too long.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    now = datetime.now(timezone.utc)
    minute_ago = now.timestamp() - 60
    day_key = now.date().isoformat()
    global _TRAFFIC_TEST_CALLS
    _TRAFFIC_TEST_CALLS = [stamp for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago - 86400]
    calls_last_minute = sum(1 for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago)
    if calls_last_minute >= _TRAFFIC_TEST_MAX_PER_MINUTE:
        raise HTTPException(429, 'The shared website-monitoring limit has been reached. Try again later.')
    calls_today = sum(1 for stamp in _TRAFFIC_TEST_CALLS if datetime.fromtimestamp(stamp, timezone.utc).date().isoformat() == day_key)
    if calls_today >= _TRAFFIC_TEST_MAX_PER_DAY:
        raise HTTPException(429, 'The shared daily website-monitoring limit has been reached.')
    _TRAFFIC_TEST_CALLS.append(now.timestamp())
    probe_url = candidate.split('#', 1)[0]
    started = datetime.now(timezone.utc).timestamp()
    req = Request(probe_url, headers={
        'User-Agent': 'SEO-Master-Pro-Monitor/1.0 (+single HEAD availability check)',
        'Accept': '*/*'
    }, method='HEAD')
    try:
        try:
            response = SAFE_OPENER.open(req, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            status = getattr(response, 'status', None) or response.getcode()
            final_url = response.geturl()
    except (URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, 'reason', None)
        message = str(reason or exc)[:180]
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': 'Could not reach the website: ' + message,
            'method': 'HEAD'
        }
    except Exception as exc:
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': str(exc)[:180], 'method': 'HEAD'
        }
    latency = round((datetime.now(timezone.utc).timestamp() - started) * 1000)
    passed = 200 <= int(status) < 400
    return {
        'ok': passed, 'url': probe_url, 'final_url': final_url,
        'status': int(status), 'latency_ms': latency,
        'message': 'Website responded to a HEAD request.' if passed else 'Website returned an HTTP error or unavailable status.',
        'method': 'HEAD'
    }


@app.api_route('/api/health', methods=['GET','HEAD'])
def health():
    return {'ok': True, 'product': 'SEO Master Pro', 'version': '1.0.0', 'render_commit': os.environ.get('RENDER_GIT_COMMIT', 'unknown')}

@app.api_route('/healthz', methods=['GET','HEAD'])
def healthz():
    return health()

def _wordpress_publisher_config():
    site = (os.environ.get('WP_PUBLISH_SITE_URL') or '').strip()
    username = (os.environ.get('WP_PUBLISH_USERNAME') or '').strip()
    app_password = (os.environ.get('WP_PUBLISH_APP_PASSWORD') or '').strip()
    if not site or not username or not app_password:
        raise HTTPException(
            503,
            'WordPress publishing is not configured. In Render → seo-master-pro → Environment, add WP_PUBLISH_SITE_URL, WP_PUBLISH_USERNAME and WP_PUBLISH_APP_PASSWORD for a WordPress website you own or are authorized to publish on. Then redeploy.'
        )
    try:
        base_url, _ = _link_campaign_url(site)
    except ValueError as exc:
        raise HTTPException(503, 'The configured WordPress publisher URL is invalid: ' + str(exc))
    parsed = urlparse(base_url)
    if parsed.scheme != 'https':
        raise HTTPException(503, 'The WordPress publishing connection must use HTTPS.')
    return base_url.rstrip('/') + '/', username, app_password

@app.post('/api/backlink-campaigns/{campaign_id}/wordpress-draft')
def create_wordpress_backlink_draft(campaign_id: int, data: dict, request: FastAPIRequest):
    expected_key = (os.environ.get('WP_PUBLISH_API_KEY') or '').strip()
    supplied_key = (request.headers.get('x-publisher-key') or '').strip()
    if not expected_key:
        raise HTTPException(
            503,
            'WordPress draft publishing is not enabled. Add WP_PUBLISH_API_KEY in Render Environment before using this feature.'
        )
    if not supplied_key or not __import__('hmac').compare_digest(supplied_key, expected_key):
        raise HTTPException(401, 'Publisher access key is missing or incorrect.')

    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')

    title = str(data.get('title') or '').strip()
    body = str(data.get('body') or '').strip()
    anchor = str(data.get('anchor_text') or campaign['site_domain']).strip()
    target_value = str(data.get('target_url') or campaign['website_url']).strip()
    if not title or len(title) > 180:
        raise HTTPException(400, 'Enter an article title of 1–180 characters.')
    if len(body) < 120 or len(body) > 20000:
        raise HTTPException(400, 'Article content must be between 120 and 20,000 characters.')
    if not anchor or len(anchor) > 180:
        raise HTTPException(400, 'Enter anchor text of 1–180 characters.')
    try:
        target_url, target_domain = _link_campaign_url(target_value)
    except ValueError as exc:
        raise HTTPException(400, 'Target page: ' + str(exc))
    if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
        raise HTTPException(400, 'The backlink target must belong to the website in this campaign.')

    publisher_url, username, app_password = _wordpress_publisher_config()
    # The editor receives plain text, converted safely to paragraphs. The outbound
    # backlink is always qualified as nofollow+sponsored to avoid passing ranking credit.
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n+', body) if part.strip()]
    safe_content = ''.join('<p>' + __import__('html').escape(part).replace('\n', '<br>') + '</p>' for part in paragraphs)
    safe_anchor = __import__('html').escape(anchor)
    safe_target = __import__('html').escape(target_url, quote=True)
    safe_content += (
        '<p>Related resource: <a href="' + safe_target +
        '" rel="nofollow sponsored">' + safe_anchor + '</a></p>'
    )
    api_url = urljoin(publisher_url, 'wp-json/wp/v2/posts')
    token = base64.b64encode((username + ':' + app_password.replace(' ', '')).encode('utf-8')).decode('ascii')
    payload = json.dumps({
        'title': title,
        'content': safe_content,
        'status': 'draft'
    }).encode('utf-8')
    req = Request(api_url, data=payload, method='POST', headers={
        'Authorization': 'Basic ' + token,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SEO-Master-Pro/1.0 (authorized WordPress draft publisher)'
    })
    try:
        with SAFE_OPENER.open(req, timeout=20) as response:
            response_data = json.loads(response.read(1_000_000).decode('utf-8'))
            http_status = response.getcode()
    except HTTPError as exc:
        try:
            error_data = json.loads(exc.read(500_000).decode('utf-8'))
            reason = error_data.get('message') or error_data.get('code') or str(exc)
        except Exception:
            reason = str(exc)
        raise HTTPException(502, 'WordPress rejected the draft request: ' + str(reason)[:300])
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not connect to the configured WordPress publisher. Check its URL and REST API availability.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'WordPress returned an unreadable response.')
    post_id = response_data.get('id')
    edit_url = publisher_url + 'wp-admin/post.php?post=' + str(post_id) + '&action=edit' if post_id else ''
    return {
        'ok': True,
        'post_id': post_id,
        'status': response_data.get('status') or 'draft',
        'link': response_data.get('link'),
        'edit_url': edit_url,
        'publisher': publisher_url.rstrip('/'),
        'http_status': http_status,
        'link_rel': 'nofollow sponsored',
        'message': 'Draft created in your configured WordPress publisher. Review it in WordPress before publishing.'
    }


_LINK_OPPORTUNITY_TYPES = {
    'Guest post', 'Resource page', 'Business listing', 'Industry association',
    'Partner / supplier', 'Community resource', 'Expert roundup', 'Other'
}
_LINK_OPPORTUNITY_STATUSES = {
    'To review', 'Contacted', 'Submitted', 'Approved', 'Published',
    'Rejected', 'No response'
}

def _link_campaign_url(value):
    raw = str(value or '').strip()
    if not raw or len(raw) > 2048:
        raise ValueError('Enter a valid public website URL.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise ValueError('Only standard HTTP/HTTPS ports are supported.')
    validate_public_host(parsed.hostname)
    host = parsed.hostname.lower().rstrip('.')
    domain = host[4:] if host.startswith('www.') else host
    clean_url = parsed._replace(fragment='').geturl()
    return clean_url, domain

def _link_campaign_payload(row):
    result = dict(row)
    result['opportunities'] = int(result.get('opportunities') or 0)
    result['published_count'] = int(result.get('published_count') or 0)
    result['referral_visits'] = int(result.get('referral_visits') or 0)
    return result

@app.post('/api/backlink-campaigns')
def create_link_campaign(data: dict):
    try:
        website_url, domain = _link_campaign_url(data.get('website_url'))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    campaign_name = str(data.get('campaign_name') or '').strip()[:120]
    niche = str(data.get('niche') or '').strip()[:120]
    country = str(data.get('country') or 'Any').strip()[:80]
    if not campaign_name:
        raise HTTPException(400, 'Enter a campaign name.')
    if not niche:
        niche = domain
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c = db()
    cur = c.execute(
        '''INSERT INTO backlink_campaigns
           (website_url,site_domain,campaign_name,niche,country,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?)''',
        (website_url, domain, campaign_name, niche, country, now, now)
    )
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (ident,)).fetchone()
    c.close()
    result = dict(row)
    result.update({'opportunities': 0, 'published_count': 0, 'referral_visits': 0})
    return result

@app.get('/api/backlink-campaigns')
def list_link_campaigns():
    c = db()
    rows = c.execute('''
        SELECT b.*,
          COUNT(o.id) AS opportunities,
          SUM(CASE WHEN o.status='Published' THEN 1 ELSE 0 END) AS published_count,
          SUM(CASE WHEN o.status='Published' THEN o.referral_visits ELSE 0 END) AS referral_visits
        FROM backlink_campaigns b
        LEFT JOIN backlink_opportunities o ON o.campaign_id=b.id
        GROUP BY b.id
        ORDER BY b.id DESC
        LIMIT 200
    ''').fetchall()
    c.close()
    return [_link_campaign_payload(row) for row in rows]

@app.get('/api/backlink-campaigns/{campaign_id}/opportunities')
def list_link_opportunities(campaign_id: int):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    rows = c.execute(
        'SELECT * FROM backlink_opportunities WHERE campaign_id=? ORDER BY id DESC LIMIT 500',
        (campaign_id,)
    ).fetchall()
    c.close()
    return [dict(row) for row in rows]

@app.post('/api/backlink-campaigns/{campaign_id}/opportunities')
def create_link_opportunity(campaign_id: int, data: dict):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    try:
        prospect_url, prospect_domain = _link_campaign_url(data.get('prospect_url'))
    except ValueError as exc:
        c.close()
        raise HTTPException(400, 'Prospect website: ' + str(exc))
    opportunity_type = str(data.get('opportunity_type') or 'Other').strip()
    if opportunity_type not in _LINK_OPPORTUNITY_TYPES:
        c.close()
        raise HTTPException(400, 'Choose a supported opportunity type.')
    prospect_name = str(data.get('prospect_name') or prospect_domain).strip()[:160]
    contact_email = str(data.get('contact_email') or '').strip()[:254]
    if contact_email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', contact_email):
        c.close()
        raise HTTPException(400, 'Enter a valid contact email address.')
    anchor_text = str(data.get('anchor_text') or '').strip()[:180]
    target_url = str(data.get('target_url') or campaign['website_url']).strip()
    if target_url:
        try:
            target_url, target_domain = _link_campaign_url(target_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Target page: ' + str(exc))
        if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
            c.close()
            raise HTTPException(400, 'The target page must belong to the website in this campaign.')
    notes = str(data.get('notes') or '').strip()[:2000]
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        cur = c.execute(
            '''INSERT INTO backlink_opportunities
               (campaign_id,prospect_name,prospect_url,opportunity_type,status,contact_email,
                anchor_text,target_url,notes,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (campaign_id, prospect_name, prospect_url, opportunity_type, 'To review',
             contact_email, anchor_text, target_url, notes, now, now)
        )
    except sqlite3.IntegrityError:
        c.close()
        raise HTTPException(409, 'This prospect URL is already saved in this campaign.')
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_opportunities WHERE id=?', (ident,)).fetchone()
    c.close()
    return dict(row)

@app.put('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def update_link_opportunity(campaign_id: int, opportunity_id: int, data: dict):
    c = db()
    row = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    if not row:
        c.close()
        raise HTTPException(404, 'Backlink opportunity not found.')
    status = str(data.get('status', row['status'])).strip()
    if status not in _LINK_OPPORTUNITY_STATUSES:
        c.close()
        raise HTTPException(400, 'Choose a valid opportunity status.')
    published_url = str(data.get('published_url', row['published_url']) or '').strip()
    if published_url:
        try:
            published_url, _ = _link_campaign_url(published_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Published link: ' + str(exc))
    try:
        referral_visits = int(data.get('referral_visits', row['referral_visits']) or 0)
    except (TypeError, ValueError):
        c.close()
        raise HTTPException(400, 'Referral visits must be a whole number.')
    if referral_visits < 0 or referral_visits > 10000000:
        c.close()
        raise HTTPException(400, 'Referral visits must be between 0 and 10,000,000.')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c.execute(
        '''UPDATE backlink_opportunities
           SET status=?,published_url=?,referral_visits=?,updated_at=?
           WHERE id=? AND campaign_id=?''',
        (status, published_url, referral_visits, now, opportunity_id, campaign_id)
    )
    c.commit()
    updated = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    c.close()
    return dict(updated)

@app.delete('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def delete_link_opportunity(campaign_id: int, opportunity_id: int):
    c = db()
    cur = c.execute(
        'DELETE FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    )
    c.commit()
    c.close()
    if cur.rowcount == 0:
        raise HTTPException(404, 'Backlink opportunity not found.')
    return {'deleted': True}

_KEYWORD_STOP_WORDS = {
    'a', 'an', 'and', 'are', 'as', 'at', 'by', 'for', 'from', 'in', 'is',
    'it', 'of', 'on', 'or', 'the', 'to', 'with'
}

_KEYWORD_SEED_TYPO_FIXES = {
    'inetriors': 'interiors'
}

def _keyword_correct_seed_phrase(value):
    """Correct known frequent transposition typos before querying autocomplete."""
    return re.sub(
        r'[a-z0-9]+',
        lambda match: _KEYWORD_SEED_TYPO_FIXES.get(match.group(0).lower(), match.group(0)),
        str(value or ''),
        flags=re.I
    )

def _keyword_core_tokens(value):
    return [token for token in re.findall(r'[a-z0-9]+', str(value or '').lower())
            if token not in _KEYWORD_STOP_WORDS]

def _keyword_token_roots(token):
    roots={token}
    if len(token)>4 and token.endswith('ies'):
        roots.add(token[:-3]+'y')
    if len(token)>3 and token.endswith('s'):
        roots.add(token[:-1])
    if len(token)>5 and token.endswith('es'):
        roots.add(token[:-2])
    return roots

def _keyword_typo_distance_one(left, right):
    """Allow one clear typo, including an adjacent transposition, in long seed words."""
    left=str(left or '').lower()
    right=str(right or '').lower()
    if left == right or min(len(left),len(right)) < 6 or abs(len(left)-len(right)) > 1:
        return False
    if len(left) == len(right):
        mismatch=[i for i,(a,b) in enumerate(zip(left,right)) if a != b]
        if len(mismatch) == 1:
            return True
        if len(mismatch) == 2:
            i,j=mismatch
            return j == i+1 and left[i] == right[j] and left[j] == right[i]
        return False
    short,long=(left,right) if len(left)<len(right) else (right,left)
    i=j=0
    edits=0
    while i<len(short) and j<len(long):
        if short[i] == long[j]:
            i+=1
            j+=1
        else:
            edits+=1
            j+=1
            if edits>1:
                return False
    return True


def _keyword_token_match(seed_token, candidate_tokens):
    seed_roots=_keyword_token_roots(seed_token)
    for token in candidate_tokens:
        if seed_roots.intersection(_keyword_token_roots(token)):
            return True, None
    for token in candidate_tokens:
        if _keyword_typo_distance_one(seed_token, token):
            return True, token
    return False, None


def _keyword_token_matches(seed_token, candidate_tokens):
    return _keyword_token_match(seed_token, candidate_tokens)[0]

@app.get('/api/keywords')
def keywords(q:str, country:str='in', language:str='en', limit:int=80, batch:int=0):
    q=re.sub(r'\s+', ' ', str(q or '')).strip()
    original_q=q
    q=_keyword_correct_seed_phrase(q)
    initial_correction=q if q.casefold()!=original_q.casefold() else None
    if len(q)<2:
        raise HTTPException(400,'Enter at least 2 characters.')
    limit=max(1,min(limit,150))
    batch=max(0,min(int(batch or 0),25))
    country=re.sub('[^a-z]','',country.lower())[:2] or 'in'
    language=re.sub('[^a-z-]','',language.lower())[:8] or 'en'

    seed_tokens=_keyword_core_tokens(q)
    if not seed_tokens:
        seed_tokens=re.findall(r'[a-z0-9]+',q.lower())
    if len(seed_tokens)>8:
        seed_tokens=seed_tokens[:8]

    # Each batch uses a different set of autocomplete probes. The seed phrase
    # remains in every probe, and results are filtered against its core terms.
    if batch == 0:
        suffixes=list('abcdefghijklmnopqrstuvwxyz')
        queries=[q] + [q+' '+letter for letter in suffixes] + [
            q+' in '+('india' if country=='in' else country),
            q+' near me', q+' for beginners', q+' price', q+' course'
        ]
    else:
        # Each click explores a different useful search-intent expansion,
        # rather than generating artificial letter-only phrases.
        modifiers=['for','in','with','best','price','free','tools','jobs',
                   'course','examples','services','benefits','training',
                   'salary','reviews','online','near me','how to']
        modifier=modifiers[(batch-1)%len(modifiers)]
        queries=[q+' '+modifier+' '+letter for letter in 'abcdefghijklmnopqrstuvwxyz']

    def suggest(term):
        try:
            u=f'https://suggestqueries.google.com/complete/search?client=firefox&hl={quote(language)}&gl={quote(country)}&q={quote(term)}'
            req=Request(u,headers={'User-Agent':'Mozilla/5.0','Accept':'application/json'})
            with urlopen(req,timeout=4) as response:
                data=json.loads(response.read().decode('utf-8','replace'))
            return [str(value).strip() for value in (data[1] if isinstance(data,list) and len(data)>1 else [])
                    if value and str(value).strip()]
        except Exception:
            return []

    collected=[]
    seen=set()
    typo_corrections={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for suggestions in pool.map(suggest,queries):
            for candidate in suggestions:
                key=re.sub(r'\s+',' ',candidate).strip()
                folded=key.casefold()
                if not key or folded==q.casefold() or folded in seen:
                    continue
                candidate_tokens=_keyword_core_tokens(key)
                matches=[_keyword_token_match(token,candidate_tokens) for token in seed_tokens]
                if not all(match[0] for match in matches):
                    continue
                if len(key)>120 or len(candidate_tokens)<len(seed_tokens):
                    continue
                for seed_token,match in zip(seed_tokens,matches):
                    if match[1] and seed_token not in typo_corrections:
                        typo_corrections[seed_token]=match[1]
                seen.add(folded)
                collected.append(key)
                if len(collected)>=limit:
                    break
            if len(collected)>=limit:
                break

    corrected_query=re.sub(
        r'[A-Za-z0-9]+',
        lambda match: typo_corrections.get(match.group(0).lower(),match.group(0)),
        q
    )
    if corrected_query.casefold()==q.casefold():
        corrected_query=initial_correction

    rows=[]
    for candidate in collected:
        low=candidate.casefold()
        words=len(candidate.split())
        intent=('Informational' if any(term in low for term in
                ('how to','what is','why ','guide','meaning','tips','examples'))
                else ('Transactional' if any(term in low for term in
                ('buy','price','hire','service','order','near me','course','jobs'))
                else 'Commercial'))
        rows.append({
            'keyword':candidate,'words':words,'intent':intent,
            'source':'Google autocomplete','volume':None,'difficulty':None,'cpc':None,
            'volume_label':'Provider not connected','difficulty_label':'Provider not connected'
        })

    return {
        'query':q,'corrected_query':corrected_query,
        'country':country,'language':language,'batch':batch,
        'probe_count':len(queries),'count':len(rows),'keywords':rows,
        'notice':(
            'Suggestions are filtered to keep the main words from your search phrase. '
            'Generate more to fetch another suggestion batch. Monthly search volume and SEO difficulty '
            'need a keyword metrics provider; Google autocomplete does not supply those figures, so this tool does not invent them.'
        )
    }

@app.get('/api/audit')
def audit(url:str):
    try:return fetch(url)
    except Exception as e: raise HTTPException(400, str(e) if isinstance(e, ValueError) else 'Could not fetch this page. It may block automated requests or be temporarily unavailable.')


_COMPETITOR_COMPARE_CALLS = []
_COMPETITOR_COMPARE_PER_IP_PER_HOUR = 15


def _compare_public_page(url):
    """Fetch one page and turn ordinary fetch errors into a comparable result."""
    try:
        report = fetch(url)
        parsed = urlparse(report.get('url') or url)
        return {
            'ok': True,
            'url': report.get('url') or url,
            'domain': (parsed.hostname or '').lower().removeprefix('www.'),
            'score': report.get('score'),
            'score_label': report.get('score_label'),
            'status': report.get('status'),
            'report': report
        }
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Could not fetch this page. It may block automated requests or be temporarily unavailable.'
        )
        return {'ok': False, 'url': url, 'domain': (urlparse(url).hostname or '').lower().removeprefix('www.'), 'error': message}


def _competitor_compare_fields(report):
    """Comparable page facts; informational counts are not treated as ranking scores."""
    return [
        {'name': 'Page title', 'value': report.get('title') or 'Missing'},
        {'name': 'Title length', 'value': report.get('title_length', 0)},
        {'name': 'Title element count', 'value': report.get('title_count', 0)},
        {'name': 'Meta description', 'value': report.get('description') or 'Missing'},
        {'name': 'Meta description length', 'value': report.get('description_length', 0)},
        {'name': 'H1 headings', 'value': report.get('h1') or []},
        {'name': 'H2 headings', 'value': report.get('h2') or []},
        {'name': 'H3 headings', 'value': report.get('h3') or []},
        {'name': 'Visible words in returned HTML', 'value': report.get('word_count', 0)},
        {'name': 'Canonical URL', 'value': report.get('canonical') or 'Not set'},
        {'name': 'Mobile viewport', 'value': report.get('viewport') or 'Missing'},
        {'name': 'HTML language', 'value': report.get('language') or 'Missing'},
        {'name': 'Images', 'value': report.get('images', 0)},
        {'name': 'Images missing alt attribute', 'value': report.get('images_missing_alt', 0)},
        {'name': 'Links with href', 'value': report.get('links', 0)},
        {'name': 'Internal links', 'value': report.get('internal_links', 0)},
        {'name': 'External links', 'value': report.get('external_links', 0)},
        {'name': 'Hreflang declarations', 'value': report.get('hreflang_count', 0)},
        {'name': 'Valid JSON-LD blocks', 'value': report.get('jsonld_valid_blocks', 0)},
        {'name': 'Invalid JSON-LD blocks', 'value': report.get('jsonld_invalid_blocks', 0)},
        {'name': 'Detected schema types', 'value': report.get('schema_types') or []},
        {'name': 'robots.txt HTTP status', 'value': report.get('robots_txt_status')},
        {'name': 'Sitemap observations', 'value': [
            {
                'kind': item.get('kind'),
                'status': item.get('status'),
                'entries': item.get('entries'),
                'url': item.get('url')
            } for item in report.get('sitemaps') or []
        ]}
    ]


@app.get('/api/competitor-compare')
def competitor_compare(url: str, competitors: str, request: FastAPIRequest):
    """Compare one owned/reference page with up to five competitor pages using the same HTML audit."""
    own_url = (url or '').strip()
    if not own_url or len(own_url) > 2048:
        raise HTTPException(400, 'Enter your own public website page URL.')
    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor page URL.')
    if len(raw_competitors) > 5:
        raise HTTPException(400, 'Compare up to five competitor page URLs at a time.')

    # Normalize schemes and reject malformed URLs before launching network requests.
    def normalize_page_url(value):
        candidate = value if re.match(r'^https?://', value, flags=re.I) else 'https://' + value
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Enter a valid public HTTP or HTTPS page URL: ' + value)
        if parsed.port and parsed.port not in (80, 443):
            raise ValueError('Only standard HTTP/HTTPS ports are supported: ' + value)
        return parsed._replace(fragment='').geturl(), parsed.hostname.lower().removeprefix('www.')

    try:
        own_url, own_domain = normalize_page_url(own_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    competitor_urls, seen_domains = [], {own_domain}
    for raw in raw_competitors:
        if len(raw) > 2048:
            raise HTTPException(400, 'A competitor URL is too long.')
        try:
            candidate, domain = normalize_page_url(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if domain in seen_domains:
            continue
        seen_domains.add(domain)
        competitor_urls.append(candidate)
    if not competitor_urls:
        raise HTTPException(400, 'Enter competitor domains different from your own website.')

    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _COMPETITOR_COMPARE_CALLS
    _COMPETITOR_COMPARE_CALLS = [
        item for item in _COMPETITOR_COMPARE_CALLS
        if item['ts'] > now - 3600
    ]
    recent_ip = sum(1 for item in _COMPETITOR_COMPARE_CALLS if item['ip'] == ip)
    if recent_ip >= _COMPETITOR_COMPARE_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 15 competitor comparisons for the last 60 minutes. Please retry later.')
    _COMPETITOR_COMPARE_CALLS.append({'ts': now, 'ip': ip})

    # Fetch in parallel so a comparison does not wait for each site one by one.
    urls = [own_url] + competitor_urls
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(urls))) as pool:
        results = list(pool.map(_compare_public_page, urls))
    own = results[0]
    if not own.get('ok'):
        raise HTTPException(400, 'Could not analyze your page: ' + own.get('error', 'Unknown fetch error'))

    sites = [own] + results[1:]
    usable_competitors = [site for site in sites[1:] if site.get('ok')]
    if not usable_competitors:
        errors = [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:]
        ]
        raise HTTPException(502, 'None of the competitor pages could be analyzed. Check the URLs or try pages that allow public access. Details: ' + json.dumps(errors, ensure_ascii=False))

    own_report = own['report']
    own_checks = {item.get('name'): item for item in own_report.get('checks') or []}
    comparison_names = []
    comparison_category = {}
    for item in own_report.get('checks') or []:
        name = item.get('name')
        if name and name not in comparison_names:
            comparison_names.append(name)
            comparison_category[name] = item.get('category') or 'Other'
    for site in usable_competitors:
        for item in (site['report'].get('checks') or []):
            name = item.get('name')
            if name and name not in comparison_names:
                comparison_names.append(name)
                comparison_category[name] = item.get('category') or 'Other'

    check_comparison, gaps, competitor_passes = [], [], []
    for name in comparison_names:
        yours = own_checks.get(name)
        peer_items = []
        for site in usable_competitors:
            peer = next((item for item in site['report'].get('checks') or [] if item.get('name') == name), None)
            peer_items.append({
                'url': site['url'], 'domain': site['domain'],
                'status': (peer or {}).get('status', 'not_returned'),
                'applicable': (peer or {}).get('applicable'),
                'passed': (peer or {}).get('passed'),
                'evidence': (peer or {}).get('evidence', 'Not returned'),
                'advice': (peer or {}).get('advice', '')
            })
        competitor_winners = [item for item in peer_items if item['status'] == 'pass']
        your_status = (yours or {}).get('status', 'not_returned')
        row = {
            'name': name,
            'category': comparison_category.get(name, 'Other'),
            'yours': {
                'status': your_status,
                'applicable': (yours or {}).get('applicable'),
                'passed': (yours or {}).get('passed'),
                'evidence': (yours or {}).get('evidence', 'Not returned'),
                'advice': (yours or {}).get('advice', '')
            },
            'competitors': peer_items,
            'competitors_passed': len(competitor_winners),
            'gap': bool(competitor_winners) and your_status != 'pass',
            'optional_on_yours': your_status == 'not_applicable'
        }
        check_comparison.append(row)
        if row['gap']:
            gaps.append({
                'name': name,
                'category': row['category'],
                'your_status': your_status,
                'your_evidence': row['yours']['evidence'],
                'your_advice': row['yours']['advice'],
                'competitors_with_pass': [
                    {'domain': item['domain'], 'url': item['url'], 'evidence': item['evidence']}
                    for item in competitor_winners
                ],
                'note': ('Not applicable on your page, but present/passing on a competitor page; review whether it fits your page.' if row['optional_on_yours'] else 'One or more analyzed competitors pass this check while your page does not.')
            })
        elif competitor_winners and your_status == 'pass':
            competitor_passes.append(name)

    # Compare optional observations separately; absence is a review opportunity,
    # not a technical failure or a ranking guarantee.
    observation_names = []
    for item in own_report.get('observations') or []:
        if item.get('name') and item['name'] not in observation_names:
            observation_names.append(item['name'])
    for site in usable_competitors:
        for item in site['report'].get('observations') or []:
            if item.get('name') and item['name'] not in observation_names:
                observation_names.append(item['name'])
    optional_comparison = []
    for name in observation_names:
        own_item = next((item for item in own_report.get('observations') or [] if item.get('name') == name), None)
        peers = []
        for site in usable_competitors:
            item = next((x for x in site['report'].get('observations') or [] if x.get('name') == name), None)
            if item:
                peers.append({
                    'domain': site['domain'], 'url': site['url'],
                    'status': item.get('status', 'info'),
                    'evidence': item.get('evidence', ''),
                    'advice': item.get('advice', '')
                })
        optional_comparison.append({
            'name': name,
            'yours_present': bool(own_item),
            'your_evidence': (own_item or {}).get('evidence', 'Not observed on your page'),
            'competitors': peers,
            'competitor_only': bool(peers) and not own_item
        })

    # Content differences that can be acted on: competitor headings/schema types
    # absent from the reference page. Word counts are context only, not targets.
    own_h2 = set(str(x).strip().casefold() for x in own_report.get('h2') or [])
    own_h3 = set(str(x).strip().casefold() for x in own_report.get('h3') or [])
    own_schema = set(str(x).strip().casefold() for x in own_report.get('schema_types') or [])
    content_gaps = []
    for site in usable_competitors:
        report = site['report']
        headings = [
            {'level': 'H1', 'text': value}
            for value in report.get('h1') or []
            if str(value).strip().casefold() not in set(str(x).strip().casefold() for x in own_report.get('h1') or [])
        ] + [
            {'level': 'H2', 'text': value}
            for value in report.get('h2') or [] if str(value).strip().casefold() not in own_h2
        ] + [
            {'level': 'H3', 'text': value}
            for value in report.get('h3') or [] if str(value).strip().casefold() not in own_h3
        ]
        schemas = [
            value for value in report.get('schema_types') or []
            if str(value).strip().casefold() not in own_schema
        ]
        if headings or schemas:
            content_gaps.append({
                'competitor': site['domain'],
                'url': site['url'],
                'headings_missing_on_yours': headings,
                'schema_types_missing_on_yours': schemas
            })

    fields = _competitor_compare_fields(own_report)
    field_comparison = []
    for field in fields:
        name = field['name']
        key = name
        row = {'name': name, 'yours': field['value'], 'competitors': []}
        field_key_by_name = {
            'Page title': 'title', 'Title length': 'title_length', 'Title element count': 'title_count',
            'Meta description': 'description', 'Meta description length': 'description_length',
            'H1 headings': 'h1', 'H2 headings': 'h2', 'H3 headings': 'h3',
            'Visible words in returned HTML': 'word_count', 'Canonical URL': 'canonical',
            'Mobile viewport': 'viewport', 'HTML language': 'language', 'Images': 'images',
            'Images missing alt attribute': 'images_missing_alt', 'Links with href': 'links',
            'Internal links': 'internal_links', 'External links': 'external_links',
            'Hreflang declarations': 'hreflang_count', 'Valid JSON-LD blocks': 'jsonld_valid_blocks',
            'Invalid JSON-LD blocks': 'jsonld_invalid_blocks', 'Detected schema types': 'schema_types',
            'robots.txt HTTP status': 'robots_txt_status', 'Sitemap observations': 'sitemaps'
        }
        data_key = field_key_by_name[name]
        row['competitors'] = [
            {'domain': site['domain'], 'url': site['url'], 'value': site['report'].get(data_key)}
            for site in usable_competitors
        ]
        field_comparison.append(row)

    return {
        'ok': True,
        'own_page': {'url': own['url'], 'domain': own['domain'], 'score': own['score'], 'status': own['status']},
        'competitors': [
            {'url': site['url'], 'domain': site['domain'], 'score': site['score'], 'status': site['status']}
            for site in usable_competitors
        ],
        'failed_competitors': [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:] if not site.get('ok')
        ],
        'summary': {
            'competitors_requested': len(competitor_urls),
            'competitors_analyzed': len(usable_competitors),
            'technical_gaps': len(gaps),
            'competitor_passes': len(competitor_passes),
            'optional_comparisons': len(optional_comparison),
            'content_gap_pages': len(content_gaps)
        },
        'check_comparison': check_comparison,
        'technical_gaps': gaps,
        'optional_comparisons': optional_comparison,
        'content_gaps': content_gaps,
        'field_comparison': field_comparison,
        'score_note': 'The score is an internal on-page diagnostic calculated over applicable checks. It is not a Google ranking score. Competitor differences are observations from returned server HTML, not proof that a feature causes higher rankings.',
        'audit_scope': 'This compares the exact page URLs entered. It does not crawl entire websites, inspect private analytics/Search Console data, execute JavaScript, or measure Core Web Vitals.'
    }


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


def _backlink_source_page_type(url, title='', page_text=''):
    """Classify a submitted URL; this is a URL/content category, not an approval verdict."""
    parsed = urlparse(str(url or ''))
    path = (parsed.path or '').lower()
    query = (parsed.query or '').lower()
    host = (parsed.hostname or '').lower()
    title_text = str(title or '').lower()
    body = str(page_text or '').lower()

    if any(token in path for token in ('/payment.php', '/submit-link-result/', '/submitted.php', '/success')):
        return 'Submission confirmation / payment page'
    if (any(token in path for token in ('/submit', '/cgi-bin/', '/request-review', '/add-url', '/add-site'))
            or 'submit=' in query):
        return 'Submission / review form'
    if any(token in query for token in ('q=', 'query=', 'search=')) or path.endswith('/web/q'):
        return 'Search results / query page'
    if re.search(r'/listings?\d+', path) or '/listing' in path:
        return 'Directory listing page'
    if any(token in path for token in ('/story/', '/article/', '/post/', '/answer/')) or any(
            token in host for token in ('tumblr.com', 'blogspot.', 'blogfreely.net', 'justpaste.it',
                                        'quora.com', 'blogpixi.com', 'bloggip.com', 'blogdemls.com',
                                        'shoutmyblog.com', 'ouyawiki.com')):
        return 'Article / blog / social post'
    if any(token in path for token in ('/members/', '/member/', '/profile/')):
        return 'Profile / member page'
    if any(phrase in title_text for phrase in ('submit your site', 'submit your link', 'add your website', 'add url')):
        return 'Submission / review form'
    if any(phrase in body[:18000] for phrase in ('submit your website', 'submit your link', 'add your website')):
        return 'Submission / review form'
    return 'Other page / needs review'


def _backlink_decode_text(raw):
    for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError('Could not decode this file as text.')

def _backlink_header_row_score(values):
    cells = [' '.join(re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).split()) for value in values]
    score = 0
    for cell in cells:
        if not cell:
            continue
        if cell in {'url', 'page url', 'source', 'from'}:
            score = max(score, 10)
        if any(phrase in cell for phrase in ('submitted link', 'submitted url', 'submitted page', 'listing url', 'submission url')):
            score = max(score, 13)
        if (any(word in cell for word in ('source', 'referring', 'referrer', 'linking', 'backlink', 'page referrer', 'from '))
                and any(word in cell for word in ('url', 'page', 'domain', 'link'))):
            score = max(score, 12)
        if any(word in cell for word in ('target', 'destination', 'linked page', 'to url', 'link target')):
            score += 5
        if any(word in cell for word in ('anchor', 'link text')):
            score += 3
        if any(word in cell for word in ('spam', 'toxic', 'toxicity', 'risk score')):
            score += 3
        if any(word in cell for word in ('status', 'approval', 'lost', 'suspended', 'live')):
            score += 2
        if any(word in cell for word in ('view', 'visit', 'session', 'click')):
            score += 1
    return score


def _backlink_find_header_index(grid, scan_limit=50):
    best_index, best_score = None, 0
    for index, values in enumerate(grid[:scan_limit]):
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        score = _backlink_header_row_score(values)
        if score > best_score:
            best_index, best_score = index, score
    return best_index, best_score


def _backlink_unique_headers(values):
    headers, counts = [], {}
    for index, value in enumerate(values):
        label = str(value).strip() if value is not None else ''
        if not label:
            label = f'Column {index + 1}'
        counts[label] = counts.get(label, 0) + 1
        headers.append(label if counts[label] == 1 else f'{label} ({counts[label]})')
    return headers


def _backlink_grid_to_rows(grid):
    grid = [list(row) for row in grid]
    header_index, score = _backlink_find_header_index(grid)
    if header_index is None:
        header_index = next((i for i, row in enumerate(grid)
                             if row and any(value is not None and str(value).strip() for value in row)), None)
    if header_index is None:
        return [], [], 0
    headers = _backlink_unique_headers(grid[header_index])
    rows = []
    for values in grid[header_index + 1:]:
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        rows.append({
            headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
            for index in range(len(headers))
        })
        if len(rows) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')
    return rows, headers, score


def _backlink_split_layout_line(line):
    if '|' in line:
        return [part.strip() for part in line.split('|')]
    if '\t' in line:
        return [part.strip() for part in line.split('\t')]
    if re.search(r'\s{2,}', line):
        return [part.strip() for part in re.split(r'\s{2,}', line.strip())]
    return [part.strip() for part in re.split(r'\s*,\s*', line.strip())]


def _backlink_urls_from_text(text):
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    layout_rows = [_backlink_split_layout_line(line) for line in lines]
    header_index, header_score = _backlink_find_header_index(layout_rows)
    if header_index is not None and header_score >= 10:
        structured, headers, _ = _backlink_grid_to_rows(layout_rows)
        if structured:
            url_pattern = re.compile(r'(?:https?://|www\.)[^\s<>"\']+', re.I)
            structured = [row for row in structured if any(url_pattern.search(str(value or '')) for value in row.values())]
            if structured:
                return structured, headers
    paired, single, seen = [], [], set()
    url_pattern = re.compile(r'https?://[^\s<>"\']+|www\.[^\s<>"\']+', re.I)
    for line in lines:
        clean = []
        for value in url_pattern.findall(line):
            url = clean_http_url(value.strip().rstrip('.,;:)]}'))
            if url and url not in clean:
                clean.append(url)
        if len(clean) >= 2:
            key = (clean[0], clean[1])
            if key not in seen:
                seen.add(key)
                paired.append({'Source URL': clean[0], 'Target URL': clean[1]})
        elif len(clean) == 1 and clean[0] not in seen:
            seen.add(clean[0])
            single.append({'Source URL': clean[0]})
    if paired:
        paired.extend(single)
        return paired, ['Source URL', 'Target URL']
    return single, ['Source URL'] if single else []


def _read_backlink_rows(filename, raw):
    ext = Path(filename or '').suffix.lower()
    if ext in ('.csv', '.tsv', '.txt'):
        content = _backlink_decode_text(raw)
        if ext == '.txt':
            rows, headers = _backlink_urls_from_text(content)
            return rows, headers, 'Text URL/table extraction' if headers else 'Text file'
        try:
            dialect = csv.Sniffer().sniff(content[:8192], delimiters=',;\t|')
        except Exception:
            dialect = csv.excel_tab if ext == '.tsv' else csv.excel
        grid = list(csv.reader(io.StringIO(content), dialect=dialect))
        rows, headers, score = _backlink_grid_to_rows(grid)
        if rows and headers:
            return rows, headers, 'Delimited table' if score >= 10 else 'Delimited text (header inferred)'
        rows, headers = _backlink_urls_from_text(content)
        return rows, headers, 'Delimited URL/table extraction' if headers else 'Delimited text'

    if ext == '.xlsx':
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            best_sheet, best_score, best_header_index = None, -1, None
            for sheet in workbook.worksheets:
                prefix, iterator = [], sheet.iter_rows(values_only=True)
                for _ in range(50):
                    try:
                        prefix.append(next(iterator))
                    except StopIteration:
                        break
                header_index, score = _backlink_find_header_index(prefix)
                if header_index is None:
                    header_index = next((i for i, row in enumerate(prefix)
                                         if row and any(value is not None and str(value).strip() for value in row)), None)
                if header_index is not None and score > best_score:
                    best_sheet, best_score, best_header_index = sheet, score, header_index
            if best_sheet is None:
                return [], [], 'Excel workbook (no table found)'
            header_values = next(best_sheet.iter_rows(min_row=best_header_index + 1,
                                                       max_row=best_header_index + 1, values_only=True), None)
            if header_values is None:
                return [], [], 'Excel workbook'
            headers, rows = _backlink_unique_headers(header_values), []
            for row_number, values in enumerate(best_sheet.iter_rows(values_only=True), start=1):
                if row_number <= best_header_index + 1:
                    continue
                values = list(values)
                if not any(value is not None and str(value).strip() for value in values):
                    continue
                rows.append({
                    headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
                    for index in range(len(headers))
                })
                if len(rows) > 100000:
                    raise HTTPException(413, 'The workbook contains more than 100,000 rows. Upload a smaller report.')
            return rows, headers, 'Excel workbook · '+str(best_sheet.title)
        finally:
            workbook.close()

    if ext == '.docx':
        document = DocxDocument(io.BytesIO(raw))
        best, best_score = None, -1
        for table in document.tables:
            table_rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            header_index, score = _backlink_find_header_index(table_rows)
            if header_index is not None and score > best_score:
                best, best_score = table_rows, score
        if best:
            rows, headers, _ = _backlink_grid_to_rows(best)
            if rows:
                return rows, headers, 'Word document table'
        text = '\n'.join(paragraph.text for paragraph in document.paragraphs)
        rows, headers = _backlink_urls_from_text(text)
        return rows, headers, 'Word document URL/table extraction'

    if ext == '.pdf':
        reader = PdfReader(io.BytesIO(raw))
        page_text = []
        for page in reader.pages:
            try:
                page_text.append(page.extract_text(extraction_mode='layout') or '')
            except TypeError:
                page_text.append(page.extract_text() or '')
            except Exception:
                page_text.append(page.extract_text() or '')
        rows, headers = _backlink_urls_from_text('\n'.join(page_text))
        return rows, headers, 'PDF table/URL extraction'

    raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, Word and PDF.')
def _backlink_metric_number(value):
    text = str(value or '').strip().lower().replace(',', '').replace(' ', '')
    if not text or text in {'-', '—', 'n/a', 'na', 'not available', 'none'}:
        return None
    match = re.search(r'-?\d+(?:\.\d+)?', text)
    if not match:
        return None
    number = float(match.group(0))
    if text.endswith('k'):
        number *= 1000
    elif text.endswith('m'):
        number *= 1000000
    return int(number) if number.is_integer() else round(number, 2)

def _backlink_approval(value):
    text = re.sub(r'\s+', ' ', str(value or '').strip().lower())
    if not text:
        return 'Not provided'
    if any(term in text for term in ('suspend', 'disabled', 'deactivated', 'blocked', 'banned')):
        return 'Suspended / disabled'
    if any(term in text for term in ('not approved', 'unapproved', 'rejected', 'declined', 'disapproved', 'removed', 'denied', 'lost', 'broken', 'deleted', 'not found', 'inactive')):
        return 'Not approved / removed'
    if text in {'approved', 'accepted', 'published', 'live', 'active', 'yes', 'true', '1', 'verified', 'follow'}:
        return 'Approved / active'
    if any(term in text for term in ('approved', 'accepted', 'published', 'live', 'active', 'verified')):
        return 'Approved / active'
    if any(term in text for term in ('pending', 'submitted', 'awaiting', 'in review', 'to review', 'review')):
        return 'Pending'
    return 'Unclear: ' + str(value).strip()[:60]


class BacklinkLivePageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self.current_link = [], None
        self.title_parts, self.in_title = [], False
        self.meta_robots, self.text_parts = '', []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        if tag.lower() == 'title': self.in_title = True
        if tag.lower() == 'meta' and str(attrs.get('name') or '').lower() in ('robots', 'googlebot'):
            self.meta_robots += ' ' + str(attrs.get('content') or '')
        if tag.lower() == 'a' and attrs.get('href'):
            self.current_link = {'href': str(attrs['href']).strip(),
                                 'rel': str(attrs.get('rel') or '').strip().lower(),
                                 'text': []}

    def handle_endtag(self, tag):
        if tag.lower() == 'title': self.in_title = False
        if tag.lower() == 'a' and self.current_link is not None:
            self.current_link['text'] = ' '.join(self.current_link['text']).strip()
            self.links.append(self.current_link)
            self.current_link = None

    def handle_data(self, data):
        value = ' '.join(str(data or '').split())
        if not value: return
        if self.in_title: self.title_parts.append(value)
        if self.current_link is not None: self.current_link['text'].append(value)
        self.text_parts.append(value)

def _verify_backlink_source(item, fallback_target_domain=''):
    source_url = clean_http_url(str(item.get('source_url') or ''))
    target_url = clean_http_url(str(item.get('target_url') or ''))
    target_value = target_url or (('https://' + fallback_target_domain) if fallback_target_domain else '')
    target_domain = host_of(target_value) if target_value else ''
    if not source_url:
        return {'placement_status':'Invalid source URL','link_state':'Unknown',
                'backlink_approval':'UNKNOWN — invalid source URL','source_http_status':None,
                'risk_level':'Insufficient data','risk_score':None,
                'risk_reason':'No valid referring/source page URL was supplied.'}
    fetched = _safe_read_url(source_url, max_bytes=650000,
                             accept='text/html,application/xhtml+xml,*/*', timeout=5)
    status, content_type = fetched.get('status'), str(fetched.get('content_type') or '').lower()
    base = {'source_http_status':status,'checked_url':fetched.get('url') or source_url,
            'page_title':'','source_page_type':_backlink_source_page_type(source_url),
            'detected_anchor':'','detected_link_rel':'',
            'outbound_link_count':0,'page_noindex':None,'placement_status':'Could not verify',
            'link_state':'Unknown','backlink_approval':'UNKNOWN — could not verify',
            'live_target_url':'','target_url':target_url or target_value}
    if status is None:
        base.update({'verification_note':str(fetched.get('error') or 'Source page did not respond')[:180],
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'The source page could not be fetched. This does not prove the link is spam or suspended.'})
        return base
    if status in (404, 410):
        base.update({'placement_status':'Source page removed (HTTP '+str(status)+')',
                     'link_state':'Removed / unavailable',
                     'backlink_approval':'NO — source page removed',
                     'verification_note':'The referring page returned HTTP '+str(status)+'.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page is no longer available. Its old backlink cannot be confirmed.'})
        return base
    if status in (403, 451):
        base.update({'placement_status':'Source page blocked/restricted (HTTP '+str(status)+')',
                     'link_state':'Access restricted — possible suspension',
                     'backlink_approval':'UNKNOWN — page access restricted',
                     'verification_note':'The source server restricted this check. This is not proof that the domain or backlink is suspended.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'Access was blocked or restricted; link presence and spam quality cannot be confirmed.'})
        return base
    if status == 429:
        base.update({'placement_status':'Source page rate-limited (HTTP 429)',
                     'link_state':'Rate limited — not verified',
                     'backlink_approval':'UNKNOWN — retry later',
                     'verification_note':'The source server rate-limited the audit request.',
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'This page could not be audited because the server rate-limited the request.'})
        return base
    if status < 200 or status >= 300:
        base.update({'placement_status':'Source page unavailable (HTTP '+str(status)+')',
                     'link_state':'Unavailable',
                     'backlink_approval':'UNKNOWN — source page unavailable',
                     'verification_note':'Source page returned HTTP '+str(status),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page did not return a successful HTTP response.'})
        return base
    if 'html' not in content_type:
        base.update({'placement_status':'Not an HTML page',
                     'link_state':'Not checked',
                     'backlink_approval':'UNKNOWN — not an HTML page',
                     'verification_note':'Content-Type: '+(content_type or 'not provided'),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The source URL does not currently return an HTML page.'})
        return base
    parser = BacklinkLivePageParser()
    try:
        parser.feed(fetched.get('body') or '')
        parser.close()
    except Exception:
        pass
    title = ' '.join(parser.title_parts).strip()[:240]
    page_text = ' '.join(parser.text_parts).lower()
    all_text = (source_url+' '+title+' '+page_text[:120000]).lower()
    base['source_page_type'] = _backlink_source_page_type(source_url, title, page_text)
    robots = (parser.meta_robots+' '+str(fetched.get('x_robots_tag') or '')).lower()
    noindex = bool(re.search(r'\b(noindex|none)\b', robots))
    suspension_phrases = (
        'this account has been suspended', 'the account has been suspended',
        'account is currently suspended', 'this blog has been removed',
        'this website has been suspended', 'this site has been suspended',
        'your account has been disabled', 'this profile has been suspended'
    )
    matched_suspension_notice = next((phrase for phrase in suspension_phrases if phrase in page_text[:50000]), '')
    if matched_suspension_notice:
        base.update({'source_page_type':'Publisher suspension / removal notice',
                     'placement_status':'Publisher page displays a suspension/removal notice',
                     'link_state':'Publisher account/page appears suspended',
                     'backlink_approval':'UNKNOWN — publisher suspension notice detected',
                     'verification_note':'The returned page contains this explicit notice: "'+matched_suspension_notice+'". Confirm manually because this is page text, not an account-status API.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'A suspension/removal notice was detected in the page text; publisher status should be confirmed manually.'})
        return base
    matching, same_domain_links = [], []
    target_parsed = urlparse(target_value) if target_value else None
    target_path = ((target_parsed.path or '/').rstrip('/') or '/') if target_parsed else '/'
    exact_target = bool(target_parsed and target_path != '/')
    if target_domain:
        for link in parser.links:
            absolute = urljoin(fetched.get('url') or source_url, link.get('href') or '')
            parsed_link = urlparse(absolute)
            host = host_of(absolute)
            if host == target_domain or host.endswith('.'+target_domain):
                item_link = {'url':absolute,'anchor':link.get('text') or '', 'rel':link.get('rel') or ''}
                same_domain_links.append(item_link)
                if not exact_target or (parsed_link.path.rstrip('/') or '/') == target_path:
                    matching.append(item_link)
    base.update({'page_title':title,'outbound_link_count':len(parser.links),
                 'page_noindex':noindex,'same_domain_link_count':len(same_domain_links)})
    if not target_domain:
        base.update({'placement_status':'Target URL missing','link_state':'Target unknown',
                     'backlink_approval':'UNKNOWN — add a target URL in the file',
                     'verification_note':'The source page was opened, but this row and the optional target field do not identify the destination website.'})
    elif matching:
        chosen = next((x for x in matching if x['anchor']), matching[0])
        rels = set(chosen['rel'].split())
        rel = 'nofollow' if 'nofollow' in rels else ('sponsored' if 'sponsored' in rels else ('ugc' if 'ugc' in rels else 'dofollow (observed)'))
        base.update({'placement_status':'Backlink found live','link_state':'Live / present',
                     'backlink_approval':'YES — target link is present','live_target_url':chosen['url'],
                     'detected_anchor':chosen['anchor'],'detected_link_rel':rel,
                     'verification_note':str(len(matching))+' link(s) to the expected target found in returned HTML'})
    elif exact_target and same_domain_links:
        base.update({'placement_status':'Target page mismatch','link_state':'Different page on same domain linked',
                     'backlink_approval':'NO — expected target page not linked',
                     'verification_note':str(len(same_domain_links))+' link(s) to the target domain were found, but none pointed to the exact Target URL path in the uploaded row.'})
    else:
        base.update({'placement_status':'Target link not found','link_state':'Not found / possibly removed',
                     'backlink_approval':'NO — target link not found',
                     'verification_note':'No link to the expected target was found in returned HTML. JavaScript-rendered links may not be visible to this check.'})
    risk_score = item.get('spam_score')
    reasons, uploaded_score = [], risk_score is not None
    if uploaded_score:
        risk_score = max(0, min(100, int(round(float(risk_score)))))
        reasons.append('Uploaded spam/toxicity score: '+str(risk_score)+'/100')
    else:
        risk_score = 0
        risky = set(re.findall(r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing|online betting|crypto casino)\b',all_text))
        if risky:
            risk_score += min(70, 25*len(risky))
            reasons.append('Risk-related commercial/adult/gambling terms detected on the source page')
        if len(parser.links) >= 120:
            risk_score += 20
            reasons.append('Unusually large number of outgoing links ('+str(len(parser.links))+')')
        elif len(parser.links) >= 60:
            risk_score += 10
            reasons.append('High number of outgoing links ('+str(len(parser.links))+')')
        anchor = (next((x['anchor'] for x in matching if x['anchor']),'') if matching else str(item.get('anchor_text') or '')).lower()
        if re.search(r'\b(cheap|buy now|casino|betting|payday|viagra|best price|loan offer)\b',anchor):
            risk_score += 15
            reasons.append('Aggressive commercial or suspicious anchor text')
        repeat_count = int(item.get('anchor_repeat_count') or 0)
        if repeat_count >= 5 and re.search(r'\b(buy|cheap|casino|betting|loan|viagra|best price)\b',anchor):
            risk_score += 15
            reasons.append('Repeated commercial anchor text used '+str(repeat_count)+' times in the uploaded file')
        if target_domain and not matching:
            risk_score += 10
            reasons.append('Expected backlink was not found on the source page; this is a link-status signal, not by itself proof of spam')
        if noindex:
            risk_score += 10
            reasons.append('Source page has a noindex directive')
        risk_score = min(100, risk_score)
    if noindex and 'Source page has a noindex directive' not in reasons:
        reasons.append('Source page has a noindex directive; this affects SEO value but is not proof of spam')
    if item.get('approval_status') == 'Suspended / disabled':
        reasons.append('The uploaded report marks this backlink or listing as suspended/disabled')
    level = 'High risk' if risk_score >= 60 else ('Review' if risk_score >= 25 else 'No clear red flag')
    reason = '; '.join(reasons) if reasons else 'No strong spam signal was detected in the returned page and link attributes. This is a screening estimate, not a third-party toxicity score.'
    base.update({'risk_level':level,'risk_score':risk_score,
                 'risk_score_type':'Uploaded provider score' if uploaded_score else 'Estimated screening score',
                 'risk_reason':reason})
    if not item.get('anchor_text') and base.get('detected_anchor'):
        base['anchor_text'] = base['detected_anchor']
    if (not item.get('link_type') or item.get('link_type')=='Not provided') and base.get('detected_link_rel'):
        base['link_type'] = base['detected_link_rel']
    return base

@app.post('/api/backlinks/verify-upload')
def verify_uploaded_backlinks(data: dict):
    fallback_target_domain = ''
    if str(data.get('target_site') or '').strip():
        try:
            fallback_target_domain = normalize_site_domain(data.get('target_site') or '')
        except ValueError as exc:
            raise HTTPException(400,'Optional target website: '+str(exc))
    rows = data.get('rows')
    if not isinstance(rows,list) or not rows: raise HTTPException(400,'No backlink rows were provided.')
    if len(rows)>60: raise HTTPException(400,'Verify a maximum of 60 source pages per batch.')
    checked=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures=[pool.submit(_verify_backlink_source,row if isinstance(row,dict) else {},fallback_target_domain) for row in rows]
        for index,future in enumerate(futures):
            try: checked.append({'index':index,**future.result(timeout=35)})
            except Exception as exc:
                checked.append({'index':index,'placement_status':'Could not verify',
                                'backlink_approval':'UNKNOWN — could not verify','source_http_status':None,
                                'verification_note':str(exc)[:180],'risk_level':'Insufficient data',
                                'risk_score':None,'risk_reason':'The source page could not be checked.'})
    return {'ok':True,'target_site':fallback_target_domain or None,'checked_count':len(checked),
            'live_count':sum(x.get('placement_status')=='Backlink found live' for x in checked),
            'missing_count':sum(x.get('placement_status')=='Target link not found' for x in checked),
            'target_missing_count':sum(x.get('placement_status')=='Target URL missing' for x in checked),
            'unavailable_count':sum(x.get('placement_status') in ('Source page unavailable','Could not verify','Not an HTML page') for x in checked),
            'rows':checked}

@app.post('/api/backlinks/analyze-upload')
async def analyze_backlink_upload(site: str = Form(''), file: UploadFile = File(...)):
    filename = (file.filename or 'backlinks').strip()[:255]
    allowed = {'.csv', '.tsv', '.txt', '.xlsx', '.docx', '.pdf'}
    if Path(filename).suffix.lower() not in allowed:
        raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, DOCX and PDF.')
    raw = await file.read(10_000_001)
    if len(raw) > 10_000_000:
        raise HTTPException(413, 'The upload is too large. Maximum file size is 10 MB.')
    target_domain = ''
    if site.strip():
        try:
            target_domain = normalize_site_domain(site)
        except ValueError as exc:
            raise HTTPException(400, 'Target website: ' + str(exc))
    try:
        source_rows, headers, parser_name = _read_backlink_rows(filename, raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, 'Could not read this backlink document. Please check that it is not password-protected or damaged.')
    if not source_rows:
        raise HTTPException(400, 'No backlink rows or URLs were found in this document.')

    source_col = header_lookup(headers, [
        'Linking page', 'Linking page URL', 'Source URL', 'Source page', 'Source page URL',
        'Page referrer', 'Full referrer', 'Referrer URL', 'Referral URL', 'Referring page URL',
        'Referring page', 'Referring URL', 'Backlink URL', 'Backlink source', 'Source link',
        'From URL', 'From page', 'Referring page address', 'Linking URL',
        'Submitted Link', 'Submitted URL', 'Submitted page URL', 'Listing URL', 'Submission URL',
        'URL', 'Page URL', 'Referring domain', 'Source domain', 'Domain'
    ])
    if not source_col:
        # Some exports use an unlabelled or provider-specific column name.
        best_column = None
        best_count = 0
        for header in headers:
            count = sum(1 for row in source_rows if clean_http_url(str(row.get(header, '') or '')))
            if count > best_count:
                best_column, best_count = header, count
        if best_count:
            source_col = best_column
    if not source_col:
        raise HTTPException(400, 'Could not identify a linking-page URL column. Include a column such as “Source URL”, “Linking page” or “Referring page URL”.')

    target_col = header_lookup(headers, [
        'Target URL', 'Target page', 'Target page URL', 'Destination URL', 'Destination page URL',
        'Target', 'Target page address', 'Target URL (destination)', 'Linked page',
        'Linked URL', 'Target URL if different', 'To URL', 'To page', 'URL to',
        'Destination page', 'Link destination', 'Link target', 'URL target', 'Target site URL'
    ])
    # A submission log may omit a Target URL column. Infer a suggested target
    # only when repeated external URLs occur in other cells in the workbook.
    inferred_target_domain = ''
    if not target_col and not target_domain:
        source_hosts = {host_of(clean_http_url(str(row.get(source_col, '') or '')))
                        for row in source_rows if clean_http_url(str(row.get(source_col, '') or ''))}
        candidate_targets = Counter()
        target_url_pattern = re.compile(r"""https?://[^\s<>"']+|www\.[^\s<>"']+""", re.I)
        for row in source_rows:
            for header in headers:
                if header == source_col:
                    continue
                raw_cell = str(row.get(header, '') or '')
                for match in target_url_pattern.findall(raw_cell):
                    candidate = clean_http_url(match.rstrip('.,;:)]}'))
                    candidate_host = host_of(candidate)
                    if candidate_host and candidate_host not in source_hosts:
                        candidate_targets[candidate_host] += 1
        if candidate_targets:
            candidate_host, candidate_count = candidate_targets.most_common(1)[0]
            if candidate_count >= 2:
                inferred_target_domain = candidate_host
                target_domain = candidate_host
    target_site_source = ('Entered by user' if site.strip() else
                          ('Suggested from repeated target URLs in other workbook cells' if inferred_target_domain else 'Not provided'))

    anchor_col = header_lookup(headers, ['Anchor text', 'Anchor', 'Linking text', 'Link text'])
    spam_col = header_lookup(headers, [
        'Spam score', 'SpamScore', 'Spam risk score', 'Spam score 0-100',
        'Toxicity score', 'Toxic score', 'Toxic Score', 'Toxicity',
        'Backlink toxicity', 'Toxicity rating', 'Spam risk'
    ])
    views_col = header_lookup(headers, [
        'Page views', 'Views', 'Screen page views', 'screenPageViews', 'Referral visits',
        'Referral sessions', 'Referral traffic visits', 'Visits', 'Sessions'
    ])
    approval_col = header_lookup(headers, [
        'Approval status', 'Approval', 'Approved status', 'Approved',
        'Backlink status', 'Link status', 'Live status', 'Placement status',
        'Review status', 'Suspended status', 'State', 'Lost status', 'Status'
    ])
    link_type_col = header_lookup(headers, ['Link type', 'Follow status', 'Rel', 'Link attribute'])
    da_col = header_lookup(headers, ['Domain authority', 'DA', 'Moz DA'])
    dr_col = header_lookup(headers, ['Domain rating', 'DR', 'Ahrefs DR'])

    submission_date_col = header_lookup(headers, ['Submission date', 'Submitted date', 'Date submitted', 'Date'])
    last_submission_date = ''
    normalized = []
    for source_row in source_rows:
        date_value = str(source_row.get(submission_date_col, '') or '').strip() if submission_date_col else ''
        if date_value and date_value.lower() not in {'date', 'none', 'nan'}:
            last_submission_date = date_value[:80]
        source_url = clean_http_url(str(source_row.get(source_col, '') or ''))
        if not source_url:
            continue
        source_domain = host_of(source_url)
        if not source_domain:
            continue
        target_url = clean_http_url(str(source_row.get(target_col, '') or '')) if target_col else ''
        if not target_url and target_domain:
            target_url = 'https://' + target_domain
        if target_url and host_of(target_url) == source_domain:
            continue
        anchor = str(source_row.get(anchor_col, '') or '').strip()[:1000] if anchor_col else ''
        spam_score = _backlink_metric_number(source_row.get(spam_col, '')) if spam_col else None
        views = _backlink_metric_number(source_row.get(views_col, '')) if views_col else None
        approval_raw = str(source_row.get(approval_col, '') or '').strip() if approval_col else ''
        link_type = str(source_row.get(link_type_col, '') or '').strip()[:80] if link_type_col else ''
        da = _backlink_metric_number(source_row.get(da_col, '')) if da_col else None
        dr = _backlink_metric_number(source_row.get(dr_col, '')) if dr_col else None
        normalized.append({
            'source_url': source_url,
            'source_domain': source_domain,
            'source_page_type': _backlink_source_page_type(source_url),
            'submitted_date': last_submission_date,
            'target_url': target_url,
            'anchor_text': anchor,
            'spam_score': spam_score,
            'views': views,
            'approval_status': _backlink_approval(approval_raw) if approval_col else 'Not provided',
            'approval_source': approval_col or '',
            'link_type': link_type or 'Not provided',
            'domain_authority': da,
            'domain_rating': dr
        })
        if len(normalized) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')

    if not normalized:
        raise HTTPException(400, 'No usable backlink URLs were found. Check the source URL column and try again.')

    anchor_counts = Counter(
        re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
        for item in normalized if item['anchor_text'].strip()
    )
    risky_terms = re.compile(
        r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing)\b',
        flags=re.I
    )
    commercial_terms = re.compile(
        r'\b(buy|cheap|discount|best price|payday|casino|betting|viagra|loan offer)\b',
        flags=re.I
    )
    high_risk_count = review_count = low_risk_count = insufficient_count = approved_count = pending_count = suspended_count = removed_count = 0
    known_views = 0
    rows_with_views = 0
    analyzed = []
    for item in normalized:
        risk_score = item['spam_score']
        reasons = []
        if risk_score is not None:
            reasons.append('Source report spam/toxicity score: ' + str(risk_score))
        else:
            risk_score = 0
            combined_text = item['source_url'] + ' ' + item['anchor_text']
            terms = risky_terms.findall(combined_text)
            if terms:
                risk_score += min(70, len(terms) * 35)
                reasons.append('Potentially risky topic terms found in URL or anchor text')
            anchor_key = re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
            if anchor_key and anchor_counts[anchor_key] >= 4 and commercial_terms.search(anchor_key):
                risk_score += 30
                reasons.append('Repeated commercial exact-match anchor text (' + str(anchor_counts[anchor_key]) + ' rows)')
            risk_score = min(100, risk_score)

        if item['spam_score'] is not None:
            if risk_score >= 50:
                risk_level = 'High risk'
                high_risk_count += 1
            elif risk_score >= 20:
                risk_level = 'Review'
                review_count += 1
            else:
                risk_level = 'No clear red flag'
                low_risk_count += 1
        elif risk_score >= 60:
            risk_level = 'High risk'
            high_risk_count += 1
        elif risk_score >= 30:
            risk_level = 'Review'
            review_count += 1
        elif not item['anchor_text']:
            risk_level = 'Insufficient data'
            insufficient_count += 1
            reasons.append('No spam score or anchor text was supplied; inspect the source page manually')
        else:
            risk_level = 'No clear red flag'
            low_risk_count += 1
            if not reasons:
                reasons.append('No obvious spam signal in the supplied URL and anchor fields; this is not proof that the link is safe')

        approval = item['approval_status']
        if str(approval).startswith('Approved'):
            approved_count += 1
        elif str(approval).startswith('Pending'):
            pending_count += 1
        elif str(approval).startswith('Suspended'):
            suspended_count += 1
        elif str(approval).startswith('Not approved'):
            removed_count += 1
        if item['views'] is not None:
            known_views += item['views']
            rows_with_views += 1
        item.update({
            'risk_level': risk_level,
            'risk_score': risk_score if (item['spam_score'] is not None or reasons) else None,
            'risk_reason': '; '.join(reasons) if reasons else 'Insufficient source information for a reliable assessment'
        })
        analyzed.append(item)

    order = {'High risk': 0, 'Review': 1, 'Insufficient data': 2, 'No clear red flag': 3}
    analyzed.sort(key=lambda item: (order.get(item['risk_level'], 4), -int(item.get('risk_score') or 0), item['source_domain']))
    return {
        'ok': True,
        'file_name': filename,
        'target_site': target_domain,
        'target_site_source': target_site_source,
        'suggested_target_site': ('https://' + inferred_target_domain + '/') if inferred_target_domain else '',
        'parser': parser_name,
        'source_rows': len(source_rows),
        'analyzed_backlinks': len(analyzed),
        'unique_source_urls': len({item['source_url'] for item in analyzed}),
        'duplicate_source_rows': max(0, len(analyzed) - len({item['source_url'] for item in analyzed})),
        'high_risk_count': high_risk_count,
        'review_count': review_count,
        'low_risk_count': low_risk_count,
        'insufficient_data_count': insufficient_count,
        'approved_count': approved_count,
        'pending_count': pending_count,
        'suspended_count': suspended_count,
        'removed_count': removed_count,
        'approval_column': approval_col or '',
        'views_column': views_col or '',
        'total_known_views': known_views if views_col else None,
        'rows_with_view_count': rows_with_views,
        'spam_score_column': spam_col or '',
        'detected_columns': {
            'source_url': source_col or '',
            'submission_date': submission_date_col or '',
            'target_url': target_col or '',
            'anchor_text': anchor_col or '',
            'spam_score': spam_col or '',
            'views_or_visits': views_col or '',
            'link_status': approval_col or '',
            'link_type': link_type_col or '',
            'domain_authority': da_col or '',
            'domain_rating': dr_col or ''
        },
        'skipped_rows': max(0, len(source_rows) - len(normalized)),
        'risk_method': 'Uploaded spam/toxicity scores when present; otherwise, after live verification, a limited check of source-page content, outgoing-link count, anchor text and noindex signals. This is an estimated screening score, not a proprietary third-party toxicity rating.',
        'limits': 'A live link does not prove publisher approval. A submitted URL may be a listing, article, form, search page or confirmation page; page type is shown separately. HTTP 403/451 or a timeout does not prove suspension. JavaScript-rendered links may not be visible to this HTML check. Page views are not available unless the file includes them or an analytics export is supplied.',
        'rows_returned': min(len(analyzed), 1000),
        'rows': analyzed[:1000]
    }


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
_OPENSCORE_EXPORT_CACHE = {}
_OPENSCORE_CACHE_TTL = 21600  # 6 hours
_OPENSCORE_EXPORT_LIMIT = 50000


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
def _validate_public_backlink_target(value: str) -> str:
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



class DuckDuckGoResultsParser(HTMLParser):
    """Read public DuckDuckGo HTML result cards without treating snippets as verified facts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capture = None
        self.capture_tag = None

    def _finish_result(self):
        if self.current and self.current.get('url'):
            self.current['title'] = ' '.join(str(self.current.get('title') or '').split()).strip()
            self.current['snippet'] = ' '.join(str(self.current.get('snippet') or '').split()).strip()
            self.results.append(self.current)
        self.current = None
        self.capture = None
        self.capture_tag = None

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result__a' in classes:
            self._finish_result()
            self.current = {'url': str(attrs.get('href') or '').strip(), 'title': '', 'snippet': '', 'type': 'organic'}
            self.capture = 'title'
            self.capture_tag = 'a'
        elif self.current is not None and tag.lower() == 'a' and 'result__snippet' in classes:
            self.capture = 'snippet'
            self.capture_tag = 'a'

    def handle_data(self, data):
        if self.current is not None and self.capture in ('title', 'snippet'):
            self.current[self.capture] += data

    def handle_endtag(self, tag):
        if self.capture_tag == tag.lower():
            self.capture = None
            self.capture_tag = None

    def close(self):
        super().close()
        self._finish_result()



class DuckDuckGoLiteResultsParser(HTMLParser):
    """Read the DuckDuckGo Lite result table (result-link anchors)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def _finish_result(self):
        if self.current:
            title = ' '.join(str(self.current.get('title') or '').split()).strip()
            href = str(self.current.get('url') or '').strip()
            if title and title.lower() != 'more info' and href:
                self.current['title'] = title
                self.results.append(self.current)
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result-link' in classes:
            self._finish_result()
            self.current = {
                'url': str(attrs.get('href') or '').strip(),
                'title': '',
                'snippet': '',
                'type': 'organic'
            }
            self.capturing_title = True
        elif tag.lower() == 'td' and 'result-snippet' in classes and self.current is not None:
            self.capturing_snippet = True

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self.capturing_title:
            self.capturing_title = False
        elif tag.lower() == 'td' and self.capturing_snippet:
            self.capturing_snippet = False

    def handle_data(self, data):
        if self.current is not None and self.capturing_title:
            self.current['title'] += data
        elif self.current is not None and self.capturing_snippet:
            self.current['snippet'] += data

    def close(self):
        super().close()
        self._finish_result()


_SEARCH_COUNTRY_CODES = {
    'India': 'in', 'United States': 'us', 'United Kingdom': 'uk',
    'Canada': 'ca', 'Australia': 'au', 'Germany': 'de',
    'Singapore': 'sg', 'United Arab Emirates': 'ae', 'Any': 'wt'
}
_DDG_REGIONS = {
    'India': 'in-en', 'United States': 'us-en', 'United Kingdom': 'uk-en',
    'Canada': 'ca-en', 'Australia': 'au-en', 'Germany': 'de-de',
    'Singapore': 'sg-en', 'United Arab Emirates': 'wt-wt', 'Any': 'wt-wt'
}


def _normalize_search_result_url(value: str) -> str:
    raw = str(value or '').strip()
    if not raw:
        return ''
    candidate = urljoin('https://duckduckgo.com/', raw)
    parsed = urlparse(candidate)
    host = (parsed.hostname or '').lower().rstrip('.')
    if host.endswith('duckduckgo.com') and parsed.path.startswith('/l/'):
        redirected = parse_qs(parsed.query).get('uddg', [])
        if redirected:
            candidate = redirected[0]
            parsed = urlparse(candidate)
            host = (parsed.hostname or '').lower().rstrip('.')
    if parsed.scheme not in ('http', 'https') or not host:
        return ''
    if host == 'duckduckgo.com' or host.endswith('.duckduckgo.com'):
        return ''
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost'):
        return ''
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return ''
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9.-]+', host) or '.' not in host:
            return ''
    return parsed._replace(fragment='').geturl()


def _results_from_parser(parsed_items, limit: int = 10):
    results, seen = [], set()
    for item in parsed_items:
        url = _normalize_search_result_url(item.get('url'))
        if not url or url in seen:
            continue
        seen.add(url)
        parsed = urlparse(url)
        results.append({
            'title': str(item.get('title') or parsed.hostname or 'Website')[:300],
            'url': url,
            'description': str(item.get('snippet') or '')[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _duckduckgo_search(query: str, country: str, limit: int = 10):
    """Try both public DuckDuckGo HTML formats; challenged pages are not reported as empty results."""
    region = _DDG_REGIONS.get(country, 'wt-wt')
    user_agent = (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    )
    # First try the regular static HTML endpoint.
    html_request = Request(
        'https://html.duckduckgo.com/html/?' + urlencode({'q': str(query or '')[:700], 'kl': region}),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9'
        }
    )
    try:
        with urlopen(html_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoResultsParser()
        parser.feed(raw)
        parser.close()
        results = _results_from_parser(parser.results, limit)
        if results:
            return results
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        pass

    # Then try the Lite endpoint, which uses a simpler result-link table.
    lite_request = Request(
        'https://lite.duckduckgo.com/lite/',
        data=urlencode({'q': str(query or '')[:700], 'kl': region}).encode('utf-8'),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/x-www-form-urlencoded'
        },
        method='POST'
    )
    try:
        with urlopen(lite_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoLiteResultsParser()
        parser.feed(raw)
        parser.close()
        return _results_from_parser(parser.results, limit)
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        return []


def _bing_rss_search(query: str, limit: int = 10):
    """Public Bing RSS feed fallback; no paid Bing Search API is used."""
    request = Request(
        'https://www.bing.com/search?' + urlencode({'format': 'rss', 'q': str(query or '')[:700]}),
        headers={
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8'
        }
    )
    try:
        with urlopen(request, timeout=14) as response:
            raw = response.read(2_000_000)
        root = ET.fromstring(raw)
    except (HTTPError, URLError, TimeoutError, socket.timeout, ET.ParseError):
        return []
    results = []
    for item in root.findall('.//item'):
        title = item.findtext('title') or ''
        link = item.findtext('link') or ''
        description = item.findtext('description') or ''
        url = _normalize_search_result_url(link)
        if not url:
            continue
        results.append({
            'title': str(title)[:300],
            'url': url,
            'description': str(description)[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _search_organic_web(query: str, country: str = 'India', limit: int = 10):
    """Use an optional SerpApi key first; otherwise use free keyless public search."""
    api_key = (os.environ.get('SERPAPI_API_KEY') or '').strip()
    serp_error = None
    if api_key:
        params = {
            'engine': 'google', 'q': str(query or '')[:700], 'api_key': api_key,
            'gl': _SEARCH_COUNTRY_CODES.get(country, 'in'), 'hl': 'en',
            'num': max(1, min(limit, 10))
        }
        request = Request(
            'https://serpapi.com/search.json?' + urlencode(params),
            headers={'Accept': 'application/json', 'User-Agent': 'SEO-Master-Pro/1.0'}
        )
        try:
            with urlopen(request, timeout=18) as response:
                payload = json.loads(response.read(3_000_000).decode('utf-8'))
            if isinstance(payload, dict) and payload.get('error'):
                serp_error = 'Optional SerpApi returned an error; switched to free public search.'
            else:
                results, seen = [], set()
                for item in (payload.get('organic_results') or []):
                    if not isinstance(item, dict):
                        continue
                    url = _normalize_search_result_url(item.get('link'))
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    results.append({
                        'title': str(item.get('title') or urlparse(url).hostname or 'Website')[:300],
                        'url': url,
                        'description': str(item.get('snippet') or '')[:1200],
                        'type': 'organic'
                    })
                    if len(results) >= max(1, min(limit, 10)):
                        break
                if results:
                    return results, 'SerpApi Google Search', 'SerpApi usage depends on the plan attached to the API key. No DataForSEO request is made.'
                serp_error = 'Optional SerpApi returned no organic results; switched to free public search.'
        except (HTTPError, URLError, TimeoutError, socket.timeout, json.JSONDecodeError, UnicodeDecodeError):
            serp_error = 'Optional SerpApi could not be reached; switched to free public search.'

    results = _duckduckgo_search(query, country, limit)
    if results:
        note = 'Free public DuckDuckGo HTML/Lite search. Results are best-effort and subject to provider availability. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'DuckDuckGo HTML/Lite search (free)', note

    results = _bing_rss_search(query, limit)
    if results:
        note = 'Free public Bing RSS search fallback. This is not a paid Bing Search API. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'Bing public RSS search (free)', note

    detail = 'DuckDuckGo HTML, DuckDuckGo Lite and Bing public RSS returned no usable search results. Please retry later.'
    if serp_error:
        detail = serp_error + ' ' + detail
    raise HTTPException(502, detail)


# Free-first web prospect discovery uses DuckDuckGo by default; SerpApi is optional.


# Free-first public web prospect discovery is rate-limited to prevent abuse.
_LINK_PROSPECT_SEARCH_CALLS = []
_LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR = 20
_LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY = 300
_LINK_PROSPECT_SEARCH_TYPES = {
    'all': ('Other', 'relevant websites resources directories guest contribution opportunities'),
    'guest': ('Guest post', 'write for us guest post contributor guidelines editorial contribution'),
    'resource': ('Resource page', 'recommended resources useful links resource page'),
    'directory': ('Business listing', 'relevant business directory submit a listing'),
    'association': ('Industry association', 'professional association member directory'),
    'partner': ('Partner / supplier', 'partner directory industry partners suppliers'),
    'community': ('Community resource', 'community resources useful industry websites'),
    'roundup': ('Expert roundup', 'expert roundup contributor industry experts')
}

def _check_link_prospect_search_limit(request):
    now = datetime.now(timezone.utc)
    current = now.timestamp()
    hour_ago = current - 3600
    day_key = now.date().isoformat()
    global _LINK_PROSPECT_SEARCH_CALLS
    _LINK_PROSPECT_SEARCH_CALLS = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ts'] > current - 86400
    ]
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    recent_ip = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ip'] == ip and item['ts'] > hour_ago
    ]
    if len(recent_ip) >= _LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 20 prospect searches for the last 60 minutes. Please retry after the hourly window resets.')
    today_count = sum(
        1 for item in _LINK_PROSPECT_SEARCH_CALLS
        if datetime.fromtimestamp(item['ts'], timezone.utc).date().isoformat() == day_key
    )
    if today_count >= _LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY:
        raise HTTPException(429, 'The shared prospect-search allowance of 300 requests for today has been reached. It resets at 00:00 UTC.')
    _LINK_PROSPECT_SEARCH_CALLS.append({'ts': current, 'ip': ip})


_DIRECT_BACKLINK_CATEGORIES = {
    'all': ('All backlink submission opportunities', '("PDF submission" OR "image submission" OR "social bookmarking" OR "business directory" OR "article submission" OR "write for us" OR "resource page")'),
    'pdf': ('PDF and document sharing platforms', '("PDF submission site" OR "submit PDF" OR "upload PDF" OR "document sharing site" OR "share documents online")'),
    'image': ('Image and infographic submission platforms', '("image submission site" OR "submit an image" OR "photo sharing site" OR "infographic submission" OR "submit infographic")'),
    'bookmark': ('Social bookmarking platforms', '("social bookmarking site" OR "submit a bookmark" OR "share a link" OR "save website")'),
    'directory': ('Business and website directories', '("submit website to directory" OR "business directory submit listing" OR "add business listing" OR "free website directory")'),
    'article': ('Article submission and publishing platforms', '("article submission site" OR "submit an article" OR "article directory" OR "publish an article" OR "contribute an article")'),
    'guest': ('Guest articles and editorial contributions', '("write for us" OR "guest post" OR "submit an article" OR "contributor guidelines")'),
    'resource': ('Resource pages', '("recommended resources" OR "useful links" OR "resource page")'),
    'profile': ('Professional and member profiles', '("professional profile" OR "member directory" OR "organization directory")'),
    'community': ('Relevant communities and forums', '("industry community" OR "professional forum" OR "community resources")'),
    'association': ('Industry associations', '("industry association" OR "professional association" OR "member directory")'),
    'partner': ('Partner and supplier directories', '("partner directory" OR "become a partner" OR "supplier directory")'),
    'roundup': ('Expert roundups and contributor pages', '("expert roundup" OR "industry experts" OR "expert contributors")')
}

def _backlink_topic_from_url(website_url, domain):
    """Infer the site topic from its title and H1s; fall back to its domain."""
    try:
        req = Request(website_url, headers={
            'User-Agent': 'SEO-Master-Pro-Prospector/1.0 (+website-topic detection)',
            'Accept': 'text/html,application/xhtml+xml'
        })
        try:
            response = SAFE_OPENER.open(req, timeout=7)
        except HTTPError as exc:
            response = exc
        with response:
            if 'html' not in response.headers.get('Content-Type', '').lower():
                return domain.replace('.', ' ')
            raw = response.read(400000)
        parser = PageParser()
        parser.feed(raw.decode('utf-8', 'replace'))
        parser.close()
        title = ' '.join(' '.join(parser.title_parts).split()).strip()
        h1s = [' '.join(item.split()) for item in parser.headings[1][:2]]
        description = str(parser.meta.get('description') or '').strip()
        topic = re.sub(r'\s+', ' ', ' '.join([title] + h1s + ([description] if description else []))).strip()
        if topic:
            return topic[:240]
    except Exception:
        pass
    return domain.replace('.', ' ')



def _openpagescore_rows(payload):
    """Extract row arrays from documented or wrapped OpenPageScore JSON responses."""
    if not isinstance(payload, dict):
        return []
    for key in ('items', 'results', 'links', 'domains', 'data', 'rows', 'referring_domains'):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            return candidate
        if isinstance(candidate, dict):
            nested = _openpagescore_rows(candidate)
            if nested:
                return nested
    return []


def _normalize_openpagescore_link_rows(payload):
    """Normalize an OpenPageScore link export into unique referring-domain rows."""
    source_rows = payload if isinstance(payload, list) else _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if isinstance(item, str):
            domain = item.strip().lower().rstrip('.')
            item = {}
        elif isinstance(item, dict):
            domain = str(
                item.get('domain') or item.get('referring_domain') or
                item.get('linking_domain') or item.get('source_domain') or
                item.get('host') or ''
            ).strip().lower().rstrip('.')
        else:
            continue
        if not domain or domain in seen:
            continue
        seen.add(domain)
        rows.append({
            'domain': domain,
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen') or item.get('release')
        })
    return rows


def _openpagescore_export_links(domain: str):
    """Load and cache up to 50,000 referring domains from OpenPageScore's export."""
    now = datetime.now(timezone.utc).timestamp()
    cached = _OPENSCORE_EXPORT_CACHE.get(domain)
    if cached and now - cached['cached_at'] < _OPENSCORE_CACHE_TTL:
        return cached['data']

    url = 'https://openpagescore.com/export/links?' + urlencode({
        'domain': domain,
        'direction': 'in',
        'format': 'json',
        'limit': _OPENSCORE_EXPORT_LIMIT
    })
    req = Request(url, headers={
        'User-Agent': 'SEO-Master-Pro/1.2 (backlink export; source attribution: OpenPageScore)',
        'Accept': 'application/json'
    })
    try:
        with urlopen(req, timeout=45) as response:
            raw = response.read(25_000_000)
        payload = json.loads(raw.decode('utf-8-sig'))
    except HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(404, 'This domain was not found in the latest OpenPageScore/Common Crawl link releases.')
        if exc.code == 429:
            raise HTTPException(429, 'The free backlink data source is rate-limited. Please wait and try again.')
        raise HTTPException(502, f'OpenPageScore link export returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach the OpenPageScore link export. Please try again.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'The OpenPageScore link export returned unreadable JSON.')
    if not isinstance(payload, (dict, list)):
        raise HTTPException(502, 'The OpenPageScore link export returned an unexpected response.')

    rows = _normalize_openpagescore_link_rows(payload)
    if not rows and payload:
        raise HTTPException(502, 'The OpenPageScore export contained no recognizable referring-domain rows.')
    data = {
        'referring_domains': rows,
        'data_release': payload.get('release') or payload.get('data_release') if isinstance(payload, dict) else None,
        'provider_total': payload.get('total') if isinstance(payload, dict) else None,
        'export_limit': _OPENSCORE_EXPORT_LIMIT
    }
    _OPENSCORE_EXPORT_CACHE[domain] = {'cached_at': now, 'data': data}
    return data



@app.get('/api/backlink-finder')
def backlink_finder(url: str, request: FastAPIRequest, mode: str = 'existing',
                    competitors: str = '', limit: int = 100, offset: int = 0):
    """Find actual referring domains or competitor link-gap domains from OpenPageScore."""
    if mode not in {'existing', 'gap'}:
        raise HTTPException(400, 'Choose existing backlinks or competitor link gap.')
    try:
        target = _validate_public_backlink_target(url)
        target_domain = normalize_site_domain(target)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_public_backlink_rate_limit(request)
    limit = max(1, min(int(limit or 100), 1000))
    offset = max(0, min(int(offset or 0), _OPENSCORE_EXPORT_LIMIT))

    if mode == 'existing':
        # Keep the established metadata/count lookup and load the larger export
        # separately; the export cache prevents each "Generate more" click from
        # repeating the provider download.
        data = public_backlink_lookup(url=target_domain, limit=1000)
        export_data = _openpagescore_export_links(target_domain)
        all_rows = export_data['referring_domains']
        page_rows = all_rows[offset:offset + limit]
        total_count = data.get('referring_domains_total') or export_data.get('provider_total') or len(all_rows)
        try:
            total_count = int(total_count)
        except (TypeError, ValueError):
            total_count = len(all_rows)
        next_offset = offset + len(page_rows)
        has_more = next_offset < len(all_rows)
        return {
            'ok': True,
            'mode': 'existing',
            'target_domain': target_domain,
            'provider': 'OpenPageScore / Common Crawl',
            'data_release': data.get('data_release') or export_data.get('data_release'),
            'total_referring_domains': total_count,
            'total_exported_rows': len(all_rows),
            'referring_domains': page_rows,
            'offset': offset,
            'limit': limit,
            'next_offset': next_offset if has_more else None,
            'has_more': has_more,
            'export_limit': export_data.get('export_limit', _OPENSCORE_EXPORT_LIMIT),
            'export_capped': bool(len(all_rows) >= _OPENSCORE_EXPORT_LIMIT and total_count and total_count > len(all_rows)),
            'scope': 'Domain-level inbound links seen across the last four quarterly releases (about 12 months).',
            'page_level_urls_available': False,
            'notice': (
                'These are actual referring domains in the public Common Crawl link graph. '
                'This free dataset gives domains, not the exact source-page URLs or anchor text, '
                'and it is a sample of the web rather than a complete commercial backlink index. '
                'Generate more loads the next batch of recorded referring domains; it does not create or publish new links.'
            ),
            'source_url': 'https://openpagescore.com/api'
        }

    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor domain for link-gap discovery.')
    if len(raw_competitors) > 10:
        raise HTTPException(400, 'Enter no more than 10 competitor domains.')
    competitor_domains = []
    for raw in raw_competitors:
        try:
            candidate = normalize_site_domain(raw)
        except ValueError:
            raise HTTPException(400, f'Invalid competitor domain: {raw}')
        if candidate == target_domain or candidate in competitor_domains:
            continue
        competitor_domains.append(candidate)
    if not competitor_domains:
        raise HTTPException(400, 'Enter a competitor domain different from your own website.')

    payload = _openpagescore_get('linkgap', {
        'domain': target_domain,
        'competitor': ','.join(competitor_domains),
        'limit': limit
    })
    source_rows = _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if not isinstance(item, dict):
            continue
        domain = str(item.get('domain') or item.get('referring_domain') or '').strip().lower().rstrip('.')
        if not domain or domain == target_domain or domain in seen:
            continue
        seen.add(domain)
        links_to = item.get('links_to') or item.get('competitors') or []
        if isinstance(links_to, str):
            links_to = [links_to]
        rows.append({
            'domain': domain,
            'count': item.get('count') if item.get('count') is not None else len(links_to),
            'links_to': links_to if isinstance(links_to, list) else [],
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen')
        })
        if len(rows) >= limit:
            break
    total = payload.get('total') if isinstance(payload, dict) else None
    if total is None:
        total = len(rows)
    return {
        'ok': True,
        'mode': 'gap',
        'target_domain': target_domain,
        'competitors': competitor_domains,
        'provider': 'OpenPageScore / Common Crawl',
        'data_release': payload.get('release') if isinstance(payload, dict) else None,
        'total_results': total,
        'results': rows,
        'skipped_competitors': payload.get('skipped', []) if isinstance(payload, dict) else [],
        'notice': (
            'These domains already link to one or more selected competitors but were not found '
            'linking to your domain in this public graph. They are relevant outreach prospects, '
            'not guaranteed placements. The source provides referring domains, not the exact '
            'referring-page URLs or anchor text.'
        ),
        'source_url': 'https://openpagescore.com/api'
    }


@app.get('/api/backlink-prospects/direct')
def direct_backlink_prospects(url: str, category: str, country: str,
                              request: FastAPIRequest, topic: str = ''):
    if category not in _DIRECT_BACKLINK_CATEGORIES:
        raise HTTPException(400, 'Choose a valid backlink type.')
    allowed_countries = {
        'India', 'United States', 'United Kingdom', 'Canada',
        'Australia', 'Germany', 'Singapore', 'United Arab Emirates', 'Any'
    }
    if country not in allowed_countries:
        raise HTTPException(400, 'Choose a supported target country.')
    try:
        website_url, target_domain = _link_campaign_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_link_prospect_search_limit(request)
    detected_topic = str(topic or '').strip()[:180]
    if not detected_topic:
        detected_topic = _backlink_topic_from_url(website_url, target_domain)
    opportunity_type, search_operators = _DIRECT_BACKLINK_CATEGORIES[category]
    # Avoid quoting a long title/description as one exact phrase: keep a concise,
    # topic-relevant seed so the submission-site searches can return candidates.
    topic_tokens = re.findall(r'[A-Za-z0-9][A-Za-z0-9+.#-]*', detected_topic)
    topic_query = ' '.join(topic_tokens[:6]) or target_domain.replace('.', ' ')
    market = '' if country == 'Any' else country
    keyword = (topic_query + ' ' + search_operators + ' ' + market + ' -site:' + target_domain).strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    prospects, seen_domains = [], set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain) or domain in seen_domains:
            continue
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': parsed._replace(fragment='').geturl(),
            'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'backlink_type': opportunity_type,
            'source': provider,
            'placement_verified': False
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'target_website': website_url, 'target_domain': target_domain,
        'topic_detected': detected_topic, 'category': category,
        'backlink_type': opportunity_type, 'country': country, 'query': keyword,
        'google_search_url': 'https://www.google.com/search?q=' + quote(keyword, safe=''),
        'google_images_url': ('https://www.google.com/search?tbm=isch&q=' + quote(keyword, safe='')) if category == 'image' else None,
        'provider': provider,
        'google_api_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
        'provider_cost_usd': 0.0 if provider.startswith(('DuckDuckGo', 'Bing public RSS')) else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are websites discovered in public web search. They are potential submission platforms, not confirmed backlink placements or published backlinks. Check whether each site accepts your content type, permits an external link, and is relevant before submitting. Google links open the same search query directly in Google.'
    }


@app.get('/api/backlink-prospects/search')
def search_backlink_prospects(campaign_id: int, category: str = 'all',
                              request: FastAPIRequest = None):
    if category not in _LINK_PROSPECT_SEARCH_TYPES:
        raise HTTPException(400, 'Choose a valid backlink opportunity type.')
    c = db()
    campaign = c.execute(
        'SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)
    ).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')
    if request is not None:
        _check_link_prospect_search_limit(request)
    opportunity_type, terms = _LINK_PROSPECT_SEARCH_TYPES[category]
    niche = str(campaign['niche'] or campaign['site_domain']).strip()
    country = str(campaign['country'] or 'India').strip()
    if country.lower() == 'any':
        country = 'India'
    keyword = (f'"{niche}" {terms} {country}').strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    target_domain = str(campaign['site_domain'] or '').lower()
    prospects, seen_urls, seen_domains = [], set(), set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain):
            continue
        normalized_url = parsed._replace(fragment='').geturl()
        if normalized_url in seen_urls or domain in seen_domains:
            continue
        seen_urls.add(normalized_url)
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': normalized_url, 'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'opportunity_type': opportunity_type,
            'status': 'Prospect — review submission rules'
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'campaign_id': campaign_id,
        'target_website': campaign['website_url'], 'category': category,
        'opportunity_type': opportunity_type, 'country': country, 'query': keyword,
        'provider': provider,
        'provider_cost_usd': 0.0 if provider.startswith('DuckDuckGo') else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are relevant public web search results to review, not verified backlink placements. Check each website’s editorial and submission rules before outreach. No link is published automatically.'
    }



@app.get('/api/providers/status')
def provider_status():
    return {
        'ok': True,
        'keyword_suggestions': {
            'provider': 'Google Autocomplete',
            'available': True,
            'note': 'Phrase ideas only; not search-volume, CPC or difficulty metrics.'
        },
        'web_search': {
            'default_provider': 'DuckDuckGo HTML/Lite public search (free)',
            'fallback_provider': 'Bing public RSS search (free)',
            'optional_provider': 'SerpApi Google Search',
            'serpapi_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
            'note': 'SerpApi usage is controlled by the plan attached to the owner-provided key.'
        },
        'backlinks': {
            'public_provider': 'OpenPageScore / Common Crawl',
            'verified_site_provider': 'Bing Webmaster Tools API',
            'note': 'Free link graph and verified-site data do not equal a complete commercial live backlink index.'
        },
        'dataforseo_enabled': False,
        'paid_data_requests_enabled': False
    }


# Lightweight in-memory guardrails for the public free backlink lookup endpoint.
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
def free_backlink_lookup(url: str, request: FastAPIRequest):
    """Free public backlink overview. DataForSEO is deliberately not called."""
    _check_public_backlink_rate_limit(request)
    try:
        target = _validate_public_backlink_target(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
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
            'Free OpenPageScore/Common Crawl data. Referring-domain figures are based on a quarterly '
            'domain-level graph and are not individual backlink or referring-page totals. '
            'No DataForSEO paid request was sent.'
        ),
        'count_definition': free.get('count_definition'),
        'note': free.get('note')
    }
,
            value, flags=re.I
        )
        if match:
            location = re.sub(r'\s+', ' ', match.group(1)).strip(' ,.-')
            return value, match.start(), location.title(), match.group(0).strip()
        return None

    found_location = find_location(chosen)
    if not found_location:
        # Search title and existing H1s for locality evidence if the chosen phrase was a keyword variation.
        for value in [title_clean, topic_clean] + current:
            found_location = find_location(value)
            if found_location:
                chosen = value
                chosen_source = 'Page location phrase'
                break

    local_phrase = bool(found_location)
    if local_phrase:
        chosen, location_start, location_text, location_evidence = found_location
        service_text = chosen[:location_start].strip(' ,:-')
        service_text = chosen[:location_match.start()].strip(' ,:-')
        # If title uses "Best X" keep the modifier; never add unsupported superlatives.
        modifier_match = re.match(r'^(best|top|leading|trusted|professional)\s+(.+)$', service_text, flags=re.I)
        if modifier_match:
            modifier = modifier_match.group(1).title()
            service_text = modifier_match.group(2).strip()
            recommended = f'{modifier} {service_text} in {location_text}'
        else:
            recommended = f'{service_text} in {location_text}'
        pattern = 'Main service/topic + locality + city'
    else:
        recommended = chosen
        pattern = 'Main topic / target keyword'

    # Normalize sentence case without changing acronyms or brand styling more than necessary.
    recommended = re.sub(r'\s+', ' ', recommended).strip(' .,:;|-')
    if len(recommended) > 100:
        recommended = recommended[:97].rsplit(' ', 1)[0].rstrip(' ,;:-')
    if recommended and recommended[-1] in '.!?':
        recommended = recommended[:-1].rstrip()

    # Preserve an existing H1 only when it already expresses the target phrase cleanly.
    good_existing = (
        len(current) == 1
        and 3 <= len(current[0].split()) <= 14
        and len(_onpage_h1_tokens(current[0]).intersection(_onpage_h1_tokens(recommended)))
            >= max(2, min(5, len(_onpage_h1_tokens(recommended))))
        and current[0].casefold() == recommended.casefold()
    )
    if good_existing:
        recommended = current[0]
        reason = 'The existing H1 already matches the primary page topic and location naturally, so it has been retained.'
        rewritten = False
    elif not current:
        reason = 'No H1 was detected. This is a new, concise H1 built from the page’s main keyword and location signals.'
        rewritten = True
    elif len(current) > 1:
        reason = f'{len(current)} H1 headings were detected. Use one main H1 focused on the primary keyword and location.'
        rewritten = True
    else:
        reason = 'The previous H1 did not express the main target phrase clearly. This version uses the main keyword and location without adding section headings.'
        rewritten = True

    evidence = []
    if title_clean:
        evidence.append('SEO title: ' + title_clean)
    if current:
        evidence.append('Existing H1: ' + ' | '.join(current[:3]))
    if local_phrase:
        evidence.append('Detected local phrase: ' + location_match.group(0).strip())
    if suggestions:
        evidence.append('Related search suggestion checked: ' + suggestions[0])
    if not evidence:
        evidence.append('Built from the detected page topic.')
    return {
        'h1': recommended,
        'reason': reason,
        'basis': ' | '.join(evidence),
        'pattern': pattern,
        'rewritten': rewritten
    }



def _onpage_seo_draft(url, report):
    """Create a page-specific SEO pack using only signals observed in the fetched page."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower().removeprefix('www.')
    brand = re.sub(r'[-_.]+', ' ', host.split(':')[0].split('.')[0]).strip().title() or host
    h1_values = [str(item).strip() for item in report.get('h1') or [] if str(item).strip()]
    h2_values = [str(item).strip() for item in report.get('h2') or [] if str(item).strip()]
    h3_values = [str(item).strip() for item in report.get('h3') or [] if str(item).strip()]
    title_current = ' '.join(str(report.get('title') or '').split()).strip()
    topic = h1_values[0] if h1_values else title_current
    topic = re.split(r'\s+[|–—]\s+', topic)[0].strip()
    if not topic:
        slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
        topic = re.sub(r'[-_]+', ' ', slug).strip().title() if slug else brand
    topic = re.sub(r'\s+', ' ', topic).strip(' |–—:-')
    if len(topic) > 90:
        topic = topic[:87].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if not topic:
        topic = brand

    content_excerpt = ' '.join(str(report.get('content_excerpt') or '').split())
    sentences = [part.strip() for part in re.split(r'(?<=[.!?।])\s+', content_excerpt) if len(part.split()) >= 6]
    evidence_sentence = next((part for part in sentences if not part.lower().startswith(('home ', 'menu ', 'search ', 'skip to '))), '')
    if len(evidence_sentence) > 300:
        evidence_sentence = evidence_sentence[:297].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'

    suffix = ' | ' + brand
    if title_current and 15 <= len(title_current) <= 60 and topic.casefold() in title_current.casefold():
        recommended_title = title_current
    else:
        title_topic = topic
        available = max(8, 60 - len(suffix))
        if len(title_topic) > available:
            title_topic = title_topic[:available].rsplit(' ', 1)[0].rstrip(' ,;:-')
        candidate = title_topic + suffix
        recommended_title = candidate if len(candidate) <= 60 else title_topic[:60].rstrip()
    if not recommended_title:
        recommended_title = topic[:60]

    meta_current = ' '.join(str(report.get('description') or '').split()).strip()
    if evidence_sentence:
        meta_source = evidence_sentence
        if topic.casefold() not in meta_source.casefold():
            meta_source = topic + ': ' + meta_source
        recommended_meta = meta_source
    else:
        recommended_meta = f'{topic} — key information, important details and useful next steps.'
    if len(recommended_meta) > 160:
        recommended_meta = recommended_meta[:157].rsplit(' ', 1)[0].rstrip(' ,;:-') + '…'
    if len(recommended_meta) < 70:
        extra = f' Learn more about {topic} and review the details on this page.'
        recommended_meta = (recommended_meta + extra)[:160]

    recommended_h1 = h1_values[0] if h1_values else topic
    h2_outline = h2_values[:8]
    if not h2_outline:
        h2_outline = [
            f'Overview of {topic}',
            f'Important details about {topic}',
            f'How to proceed with {topic}',
            'Frequently asked questions'
        ]
    elif not any('frequently asked' in item.casefold() or item.casefold().startswith('faq') for item in h2_outline):
        h2_outline.append('Frequently asked questions')
    h3_outline = h3_values[:10]
    if not h3_outline and h2_outline:
        h3_outline = [f'Key points to cover under {item}' for item in h2_outline[:4]]

    stop_words = {
        'the', 'and', 'for', 'with', 'from', 'this', 'that', 'there', 'their', 'your',
        'you', 'are', 'was', 'were', 'has', 'have', 'had', 'not', 'but', 'can',
        'will', 'would', 'could', 'should', 'about', 'into', 'onto', 'than', 'then',
        'when', 'where', 'what', 'which', 'who', 'why', 'how', 'all', 'any', 'our',
        'out', 'its', 'they', 'them', 'his', 'her', 'she', 'him', 'been', 'being',
        'also', 'more', 'most', 'some', 'such', 'only', 'other', 'these', 'those',
        'here', 'there', 'each', 'per', 'via', 'www', 'http', 'https', 'com',
        'home', 'page', 'site', 'official', 'latest', 'read', 'click'
    }
    source_for_terms = ' '.join([topic, title_current, ' '.join(h1_values), ' '.join(h2_values), content_excerpt[:1800]])
    words = re.findall(r'[^\W_]{3,}', source_for_terms.lower(), flags=re.UNICODE)
    term_counts = Counter(word for word in words if word not in stop_words and not word.isdigit())
    phrase_counts = Counter()
    for heading in [topic] + h2_values + h3_values:
        heading_words = [w for w in re.findall(r'[^\W_]{3,}', heading.lower(), flags=re.UNICODE) if w not in stop_words]
        if 2 <= len(heading_words) <= 5:
            phrase_counts[' '.join(heading_words)] += 4
    for size in (2, 3):
        for index in range(max(0, len(words) - size + 1)):
            phrase = words[index:index + size]
            if phrase[0] in stop_words or phrase[-1] in stop_words:
                continue
            if len(set(phrase)) == 1:
                continue
            phrase_counts[' '.join(phrase)] += 1
    secondary_keywords = []
    for phrase, _count in phrase_counts.most_common(30):
        if phrase.casefold() != topic.casefold() and phrase not in secondary_keywords:
            secondary_keywords.append(phrase)
        if len(secondary_keywords) >= 8:
            break
    if not secondary_keywords:
        secondary_keywords = [word for word, _count in term_counts.most_common(8) if word.casefold() != topic.casefold()]

    intent_text = ' '.join([topic, title_current, ' '.join(h2_values), content_excerpt[:900]]).lower()
    if re.search(r'\b(apply|register|signup|sign up|buy|book|download|login|log in|submit|order)\b', intent_text):
        search_intent = 'Transactional / action-oriented (inferred)'
    elif re.search(r'\b(price|cost|best|top|review|compare|vs|features)\b', intent_text):
        search_intent = 'Commercial investigation (inferred)'
    elif re.search(r'\b(what is|how to|guide|meaning|benefits|why|explained)\b', intent_text):
        search_intent = 'Informational (inferred)'
    else:
        search_intent = 'Review against the page purpose and target query'

    current_slug = next((part for part in reversed(parsed.path.split('/')) if part and part.lower() not in ('index', 'home')), '')
    slug_source = re.sub(r'[^\w\s-]', '', topic.lower(), flags=re.UNICODE)
    recommended_slug = re.sub(r'[-\s]+', '-', slug_source).strip('-')[:75] or current_slug
    current_slug = current_slug or '(homepage)'

    intro = (
        f'{topic}. {evidence_sentence}'
        if evidence_sentence and evidence_sentence.casefold() != topic.casefold()
        else f'This page is about {topic}. Use the verified information already on the page to explain the topic, answer the visitor’s main question and provide a clear next step.'
    )
    if len(intro) > 550:
        intro = intro[:547].rsplit(' ', 1)[0].rstrip() + '…'

    images = report.get('image_items') or []
    image_alt_suggestions = []
    for image in images:
        if image.get('alt_present') and image.get('alt'):
            continue
        image_src = str(image.get('src') or '').strip()
        image_title = str(image.get('title') or '').strip()
        file_name = urlparse(image_src).path.rsplit('/', 1)[-1]
        file_stem = re.sub(r'\.[a-z0-9]{2,6}$', '', file_name, flags=re.I)
        file_words = re.sub(r'[-_]+', ' ', file_stem).strip()
        suggestion = image_title or (file_words if len(file_words) >= 4 else '')
        if suggestion:
            suggestion = f'{suggestion} — {topic}'
        else:
            suggestion = ''
        image_alt_suggestions.append({
            'image_url': image_src,
            'suggested_alt': suggestion,
            'note': 'Confirm the visible image before using this alt text. Leave alt empty for decorative images.'
        })
        if len(image_alt_suggestions) >= 20:
            break

    meta_keywords_current = str(report.get('meta_keywords') or '').strip()
    social_meta = report.get('social_meta') or {}
    canonical = str(report.get('canonical') or '').strip()
    schema = {
        '@context': 'https://schema.org',
        '@type': 'WebPage',
        'name': topic,
        'url': url,
        'description': recommended_meta
    }
    schema_jsonld = json.dumps(schema, ensure_ascii=False, indent=2)
    issues = []
    if not title_current:
        issues.append('Add a unique SEO title for this page.')
    elif len(title_current) > 60:
        issues.append('Review the long title and make the page topic clear near the beginning.')
    if not meta_current:
        issues.append('Add a unique meta description for this page.')
    elif len(meta_current) > 160:
        issues.append('Review the meta description for clarity and unnecessary repetition.')
    if not h1_values:
        issues.append('Add one clear, visible H1 that describes the main page topic.')
    elif len(h1_values) > 1:
        issues.append('Review the H1 hierarchy; keep the main page topic unmistakable.')
    if not h2_values:
        issues.append('Add descriptive section headings to organize the page for readers.')
    if int(report.get('word_count') or 0) < 120:
        issues.append('Review whether the page answers the visitor intent fully; there is no required Google word count.')
    if int(report.get('images_missing_alt') or 0) > 0:
        issues.append(f'Write descriptive alt text for {int(report.get("images_missing_alt") or 0)} informative image(s) missing the attribute.')
    if int(report.get('internal_links') or 0) < 2:
        issues.append('Add relevant contextual links to related pages where they genuinely help visitors.')
    if report.get('noindex'):
        issues.append('A noindex directive was detected. Confirm whether this page should appear in search before changing it.')
    if not canonical:
        issues.append('Review whether this page needs a canonical URL; it is useful for duplicate or similar URLs but not mandatory on every page.')

    return {
        'focus_keyword': topic,
        'secondary_keywords': secondary_keywords,
        'search_intent': search_intent,
        'source_excerpt': evidence_sentence or content_excerpt[:500],
        'recommended': {
            'title': recommended_title,
            'meta_description': recommended_meta,
            'slug': recommended_slug,
            'h1': recommended_h1,
            'intro_paragraph': intro,
            'h2_outline': h2_outline,
            'h3_outline': h3_outline,
            'faq_questions': [
                f'What should readers know about {topic}?',
                f'Who is {topic} relevant to?',
                f'What is the next step for someone interested in {topic}?'
            ],
            'image_alt_suggestions': image_alt_suggestions,
            'internal_link_suggestions': [],
            'og_title': recommended_title,
            'og_description': recommended_meta,
            'schema_jsonld': schema_jsonld
        },
        'issues': issues,
        'current': {
            'title': title_current,
            'meta_description': meta_current,
            'meta_keywords': meta_keywords_current,
            'og_title': social_meta.get('og:title') or '',
            'og_description': social_meta.get('og:description') or '',
            'h1': h1_values,
            'h2': h2_values,
            'h3': h3_values,
            'slug': current_slug,
            'canonical': canonical,
            'schema_types': report.get('schema_types') or [],
            'word_count': int(report.get('word_count') or 0),
            'noindex': bool(report.get('noindex'))
        }
    }

_ONPAGE_WRITER_CALLS = []
_ONPAGE_WRITER_PER_IP_PER_HOUR = 6


@app.get('/api/onpage-seo-writer')
def onpage_seo_writer(url: str, request: FastAPIRequest, max_pages: int = 50, country: str = 'in', language: str = 'en'):
    """Discover same-host pages and create editable on-page SEO drafts for each."""
    if max_pages < 1 or max_pages > 100:
        raise HTTPException(400, 'Choose a page limit from 1 to 100.')
    raw_url = (url or '').strip()
    if not raw_url or len(raw_url) > 2048:
        raise HTTPException(400, 'Enter your public website URL.')
    candidate = raw_url if re.match(r'^https?://', raw_url, flags=re.I) else 'https://' + raw_url
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public HTTP or HTTPS website URL.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    root_host = parsed.hostname.lower().removeprefix('www.')
    country = re.sub(r'[^a-z]', '', str(country or 'in').lower())[:2] or 'in'
    language = re.sub(r'[^a-z-]', '', str(language or 'en').lower())[:8] or 'en'
    start_url = parsed._replace(fragment='', query='').geturl()
    origin = f'{parsed.scheme}://{parsed.netloc}'
    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _ONPAGE_WRITER_CALLS
    _ONPAGE_WRITER_CALLS = [item for item in _ONPAGE_WRITER_CALLS if item['ts'] > now - 3600]
    if sum(1 for item in _ONPAGE_WRITER_CALLS if item['ip'] == ip) >= _ONPAGE_WRITER_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 6 on-page SEO crawls for the last 60 minutes. Please retry later.')
    _ONPAGE_WRITER_CALLS.append({'ts': now, 'ip': ip})

    sitemap_pages, sitemap_checks, robots_status = _onpage_sitemap_discovery(start_url, root_host)
    seed_urls = [start_url, origin + '/'] + sitemap_pages
    queued = []
    sources = {}
    seen = set()
    for item in seed_urls:
        scoped = _onpage_scoped_url(item, root_host)
        if scoped and scoped not in seen:
            seen.add(scoped)
            queued.append(scoped)
            sources[scoped] = 'Submitted URL' if scoped == start_url else ('XML sitemap' if scoped in sitemap_pages else 'Home page')
    pages = []
    failed_pages = []
    fetched_urls = set()
    max_discovered = 5000
    workers = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while queued and len(pages) + len(failed_pages) < max_pages:
            batch_size = min(workers, max_pages - len(pages) - len(failed_pages))
            batch = queued[:batch_size]
            del queued[:batch_size]
            results = list(pool.map(_onpage_fetch_one, batch))
            for requested_url, item in zip(batch, results):
                if not item.get('ok'):
                    failed_pages.append({'url': item['url'], 'error': item.get('error')})
                    continue
                final_page_url = item['url']
                if final_page_url in fetched_urls:
                    continue
                fetched_urls.add(final_page_url)
                report = item['report']
                draft = _onpage_seo_draft(final_page_url, report)
                pages.append({
                    'url': final_page_url,
                    'source': sources.get(requested_url, 'Internal link'),
                    'status': report.get('status'),
                    'score': report.get('score'),
                    'title': report.get('title') or '',
                    'description': report.get('description') or '',
                    'h1': report.get('h1') or [],
                    'h2': report.get('h2') or [],
                    'word_count': report.get('word_count') or 0,
                    'images_missing_alt': report.get('images_missing_alt') or 0,
                    'internal_links': report.get('internal_links') or 0,
                    'internal_urls': report.get('internal_urls') or [],
                    'canonical': report.get('canonical') or '',
                    'schema_types': report.get('schema_types') or [],
                    '_keyword_context': {
                        'title': report.get('title') or '',
                        'h1': (report.get('h1') or [])[:4],
                        'h2': (report.get('h2') or [])[:12],
                        'h3': (report.get('h3') or [])[:8],
                        'headings': (report.get('h2') or [])[:8] + (report.get('h3') or [])[:5],
                        'content_excerpt': report.get('content_excerpt') or ''
                    },
                    'draft': draft
                })
                for linked in report.get('internal_urls') or []:
                    scoped = _onpage_scoped_url(linked, root_host)
                    if scoped and _onpage_is_html_candidate(scoped) and scoped not in seen and len(seen) < max_discovered:
                        seen.add(scoped)
                        queued.append(scoped)
                        sources[scoped] = 'Internal link'
    # Fetch richer keyword ideas for each analyzed page without slowing the page-fetch loop.
    def enrich_page_keywords(page):
        context = page.pop('_keyword_context', {})
        draft = page.get('draft') or {}
        research = _onpage_keyword_research(
            draft.get('focus_keyword') or page.get('title') or page.get('url'),
            context.get('title') or page.get('title') or '',
            context.get('headings') or page.get('h2') or [],
            context.get('content_excerpt') or '',
            country=country,
            language=language
        )
        draft['keyword_research'] = research
        researched = [item['keyword'] for item in research.get('suggestions') or []]
        existing = [item for item in draft.get('secondary_keywords') or [] if item]
        draft['secondary_keywords'] = list(dict.fromkeys(researched + existing))[:30]
        h1_result = _onpage_recommend_h1(
            context.get('title') or page.get('title') or '',
            context.get('h1') or page.get('h1') or [],
            context.get('h2') or page.get('h2') or [],
            context.get('h3') or [],
            draft.get('focus_keyword') or page.get('title') or '',
            content=context.get('content_excerpt') or '',
            keyword_suggestions=research.get('suggestions') or []
        )
        recommended = draft.setdefault('recommended', {})
        recommended['h1'] = h1_result['h1']
        recommended['h1_reason'] = h1_result['reason']
        recommended['h1_basis'] = h1_result['basis']
        recommended['h1_pattern'] = h1_result['pattern']
        recommended['h1_rewritten'] = h1_result['rewritten']
        return page

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as keyword_pool:
        pages = list(keyword_pool.map(enrich_page_keywords, pages))

    # Suggest contextual links to other analyzed pages with overlapping page-topic terms.
    def topic_terms(value):
        return {
            word for word in re.findall(r'[^\W_]{3,}', str(value or '').lower(), flags=re.UNICODE)
            if word not in {'the', 'and', 'for', 'with', 'from', 'this', 'that', 'your', 'our', 'about', 'how', 'what', 'why', 'page', 'home', 'latest'}
        }
    for page in pages:
        page_terms = topic_terms(page.get('draft', {}).get('focus_keyword'))
        related = []
        for target in pages:
            if target['url'] == page['url']:
                continue
            target_terms = topic_terms(target.get('draft', {}).get('focus_keyword'))
            overlap = page_terms.intersection(target_terms)
            if not overlap:
                continue
            existing = target['url'] in set(page.get('internal_urls') or [])
            related.append({
                'target_url': target['url'],
                'anchor_text': target.get('draft', {}).get('focus_keyword') or target.get('title') or target['url'],
                'relationship': 'Related topic: ' + ', '.join(sorted(overlap)[:4]),
                'existing_link': existing,
                'relevance_terms': len(overlap)
            })
        related.sort(key=lambda item: (not item['existing_link'], -item['relevance_terms'], item['target_url']))
        page['draft']['recommended']['internal_link_suggestions'] = related[:5]

    # Mark repeated current titles/descriptions so duplicates are not overlooked.
    title_counts = Counter(item['title'].strip().casefold() for item in pages if item['title'].strip())
    description_counts = Counter(item['description'].strip().casefold() for item in pages if item['description'].strip())
    for item in pages:
        if item['title'].strip() and title_counts[item['title'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current title is duplicated across analyzed pages; create a distinct title.')
        if item['description'].strip() and description_counts[item['description'].strip().casefold()] > 1:
            item['draft']['issues'].append('This current meta description is duplicated across analyzed pages; write a unique description.')
        if item['draft']['recommended']['title'].strip().casefold() == item['title'].strip().casefold() and item['draft']['issues']:
            # Keep an existing good title when no title rewrite is needed; issues explain remaining work.
            pass

    if not pages:
        details = failed_pages[:5]
        raise HTTPException(502, 'No pages could be analyzed. The site may block automated requests or return JavaScript-only pages. Details: ' + json.dumps(details, ensure_ascii=False))
    discovered_count = len(seen)
    limit_reached = len(pages) + len(failed_pages) >= max_pages and bool(queued)
    return {
        'ok': True,
        'site': origin,
        'root_host': root_host,
        'keyword_target': {'country': country, 'language': language},
        'summary': {
            'pages_analyzed': len(pages),
            'pages_discovered': discovered_count,
            'failed_pages': len(failed_pages),
            'pages_with_issues': sum(1 for item in pages if item['draft']['issues']),
            'pages_with_missing_title': sum(1 for item in pages if not item['title']),
            'pages_with_missing_description': sum(1 for item in pages if not item['description']),
            'pages_missing_h1': sum(1 for item in pages if not item.get('h1')),
            'pages_missing_alt': sum(1 for item in pages if int(item.get('images_missing_alt') or 0) > 0),
            'duplicate_titles': sum(1 for count in title_counts.values() if count > 1),
            'duplicate_descriptions': sum(1 for count in description_counts.values() if count > 1),
            'average_seo_score': round(sum(float(item.get('score') or 0) for item in pages) / len(pages), 1) if pages else 0,
            'google_keyword_suggestions': sum(len((item.get('draft', {}).get('keyword_research') or {}).get('suggestions') or []) for item in pages)
        },
        'crawl': {
            'page_limit': max_pages,
            'limit_reached': limit_reached,
            'sitemap_pages_found': len(sitemap_pages),
            'sitemaps_checked': sitemap_checks,
            'robots_txt_status': robots_status,
            'queued_not_yet_analyzed': len(queued),
            'coverage_note': (
                f'Analyzed {len(pages)} accessible HTML pages from sitemap and same-host links. '
                + (f'The {max_pages}-page limit was reached; {len(queued)} discovered URLs remain in the crawl queue.' if limit_reached else 'The discovered sitemap and link queue was exhausted.')
                + ' URLs requiring JavaScript rendering, blocked pages, query-string variants and pages absent from sitemaps or fetched links may not be included.'
            )
        },
        'pages': pages,
        'failed_pages': failed_pages
    }

def _calculate_audit_score(checks):
    """Normalize earned points over checks that genuinely apply to this page."""
    applicable = [item for item in checks if item.get('applicable', True)]
    available = sum(int(item.get('max_points') or 0) for item in applicable)
    earned = sum(int(item.get('points') or 0) for item in applicable)
    score = round((earned / available) * 100) if available else 0
    return score, earned, available, len(applicable)


def fetch(url, include_sitewide=True):
    url = (url or '').strip()
    if not url:
        raise ValueError('Enter a website URL.')
    if not re.match(r'^https?://', url, flags=re.I):
        url = 'https://' + url
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL.')
    validate_public_host(parsed.hostname)

    req = Request(url, headers={
        'User-Agent': 'SEOMasterProBot/1.1 (+technical SEO audit)',
        'Accept': 'text/html,application/xhtml+xml'
    })
    try:
        response = SAFE_OPENER.open(req, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read(2000000)
        final = response.geturl()
        status = getattr(response, 'status', None) or response.getcode()
        headers = response.headers
        ctype = headers.get('Content-Type', '')
        x_robots = headers.get('X-Robots-Tag', '') or ''

    if 'html' not in ctype.lower():
        raise ValueError(f'The URL returned HTTP {status} with Content-Type "{ctype or "unknown"}", not an HTML document.')

    parser = PageParser()
    parser.feed(raw.decode('utf-8', 'replace'))
    parser.close()

    title = ' '.join(parser.title_parts).strip()
    desc = parser.meta.get('description', '').strip()
    h1 = parser.headings[1]
    h2 = parser.headings[2]
    h3 = parser.headings[3]
    visible_text = ' '.join(parser.text)
    words = re.findall(r"[\w'-]+", visible_text)
    response_headers_robots = str(x_robots)
    robots_directives = ' '.join([
        parser.meta.get('robots', ''),
        parser.meta.get('googlebot', ''),
        response_headers_robots
    ]).lower()
    # "none" is a robots directive equivalent to "noindex, nofollow".
    robot_tokens = set(re.findall(r'[a-z_-]+', robots_directives))
    noindex = 'noindex' in robot_tokens or 'none' in robot_tokens
    nofollow = 'nofollow' in robot_tokens or 'none' in robot_tokens

    canonical_values = parser.canonical_hrefs
    canonical = urljoin(final, canonical_values[0]) if canonical_values else ''
    canonical_valid = True
    if canonical:
        canonical_parsed = urlparse(canonical)
        canonical_valid = canonical_parsed.scheme in ('http', 'https') and bool(canonical_parsed.hostname)

    final_host = (urlparse(final).hostname or '').lower()
    internal_links = 0
    external_links = 0
    internal_urls = []
    internal_seen = set()
    for href in parser.link_hrefs:
        target = urlparse(urljoin(final, href))
        if target.scheme in ('http', 'https') and target.hostname:
            if target.hostname.lower().removeprefix('www.') == final_host.lower().removeprefix('www.'):
                internal_links += 1
                normalized = target._replace(fragment='').geturl()
                if normalized not in internal_seen and len(internal_urls) < 300:
                    internal_seen.add(normalized)
                    internal_urls.append(normalized)
            else:
                external_links += 1

    viewport = parser.meta.get('viewport', '')
    viewport_mobile = bool(re.search(r'width\s*=\s*device-width', viewport, flags=re.I))
    lang = str(parser.html_attrs.get('lang') or '').strip()
    title_length = len(title)
    desc_length = len(desc)

    checks = []
    def add_check(name, passed, weight, evidence, advice, category, applicable=True):
        passed = bool(passed) if applicable else None
        checks.append({
            'name': name,
            'status': ('pass' if passed else 'warning') if applicable else 'not_applicable',
            'passed': passed,
            'applicable': bool(applicable),
            'points': weight if applicable and passed else 0,
            'max_points': weight,
            'evidence': str(evidence),
            'advice': advice if applicable and not passed else '',
            'category': category
        })

    # The 100-point framework is an internal diagnostic, not a Google score.
    # Optional checks are excluded from the denominator when they do not apply.
    add_check('HTTP response', 200 <= int(status) < 300, 15,
        f'HTTP {status}', 'The page should return a successful 2xx response to visitors and crawlers.', 'Crawlability')
    add_check('Indexing directive', not noindex, 15,
        ('No noindex directive found in returned HTML or X-Robots-Tag.' if not noindex else 'A noindex directive was found in robots meta or X-Robots-Tag.'),
        'Remove noindex only when this page is intended to appear in search results. Also review robots.txt and Search Console.', 'Indexability')
    add_check('HTTPS', urlparse(final).scheme.lower() == 'https', 10,
        f'Final URL: {final}', 'Serve the public page over HTTPS and redirect HTTP URLs to HTTPS.', 'Security')
    add_check('Mobile viewport', viewport_mobile, 10,
        (f'Viewport meta: {viewport}' if viewport else 'No viewport meta tag was found.'),
        'Add a viewport meta tag such as width=device-width, initial-scale=1.', 'Mobile')
    add_check('HTML title element', bool(title), 10,
        (f'Title element found ({title_length} characters): {title}' if title else 'No non-empty title element was found.'),
        'Add one descriptive title that clearly identifies this page.', 'Search appearance')
    add_check('Title length guidance', 15 <= title_length <= 60, 5,
        (f'{title_length} characters; the tool uses 15–60 characters as a practical review range.' if title else 'Not scored because no title was found.'),
        'Review whether the title is specific and concise. The 15–60 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(title))
    add_check('Meta description', bool(desc), 5,
        (f'Meta description found ({desc_length} characters): {desc}' if desc else 'No meta description was found.'),
        'Add a unique, accurate summary of the page. Search engines may choose a different snippet.', 'Search appearance')
    add_check('Meta description length guidance', 70 <= desc_length <= 160, 5,
        (f'{desc_length} characters; the tool uses 70–160 characters as a practical review range.' if desc else 'Not scored because no meta description was found.'),
        'Review whether the description summarizes the page clearly. The 70–160 character range is a heuristic, not a Google limit.',
        'Search appearance', applicable=bool(desc))
    add_check('Primary H1 heading', len(h1) >= 1, 10,
        (f'{len(h1)} H1 heading(s) found: ' + ' | '.join(h1[:3])) if h1 else 'No H1 heading text was found in returned HTML.',
        'Add a clear main heading that describes the page. Multiple H1 elements are not automatically treated as an SEO error.', 'Content structure')
    add_check('HTML language', bool(lang), 5,
        (f'<html lang="{lang}">' if lang else 'The root html element has no lang attribute.'),
        'Set the correct language code on the root html element, for example lang="en" or lang="te".', 'Accessibility')
    add_check('Image alt coverage', parser.images_missing_alt == 0, 5,
        f'{parser.images} image(s) found; {parser.images_missing_alt} without an alt attribute; {parser.images_empty_alt} with an empty alt attribute.',
        'Add descriptive alt text to informative images. Keep alt="" for decorative images; an empty alt is not automatically an error.',
        'Accessibility', applicable=parser.images > 0)
    add_check('Canonical URL', canonical_valid, 5,
        (f'Canonical URL resolves to: {canonical}' if canonical else 'No canonical URL declared. This is optional for pages without duplicate or near-duplicate URLs.'),
        'Check that the canonical declaration resolves to the intended public URL.',
        'Indexability', applicable=bool(canonical))
    score, score_earned, score_available, scored_check_count = _calculate_audit_score(checks)
    not_applicable_check_count = len(checks) - scored_check_count

    observations = []
    if len(h1) > 1:
        observations.append({'name': 'Multiple H1 headings', 'status': 'info',
            'evidence': f'{len(h1)} H1 headings found: ' + ' | '.join(h1[:10]),
            'advice': 'Review the heading hierarchy for clarity. Multiple H1 elements are not automatically a Google penalty.'})
    if parser.title_count > 1:
        observations.append({'name': 'Multiple title elements', 'status': 'warning',
            'evidence': f'{parser.title_count} title elements were found.',
            'advice': 'Keep one clear title element in the document head.'})
    if canonical:
        observations.append({'name': 'Canonical URL', 'status': 'pass' if canonical_valid else 'warning',
            'evidence': canonical,
            'advice': '' if canonical_valid else 'The canonical URL could not be parsed as an absolute HTTP or HTTPS URL.'})
        if len(canonical_values) > 1:
            observations.append({'name': 'Multiple canonical declarations', 'status': 'warning',
                'evidence': f'{len(canonical_values)} canonical link elements were found.',
                'advice': 'Keep one canonical declaration unless you have a deliberate, tested reason otherwise.'})
    else:
        observations.append({'name': 'Canonical URL', 'status': 'info',
            'evidence': 'No canonical link element found.',
            'advice': 'A canonical tag is useful when duplicate or very similar URLs exist; it is not mandatory on every page.'})
    if title_length > 70:
        observations.append({'name': 'Long title text', 'status': 'info',
            'evidence': f'{title_length} characters.',
            'advice': 'Review whether the title is concise and specific. Google does not enforce a fixed character limit.'})
    if parser.meta_counts.get('description', 0) > 1:
        observations.append({'name': 'Multiple meta descriptions', 'status': 'warning',
            'evidence': f'{parser.meta_counts["description"]} description tags found.',
            'advice': 'Keep one accurate meta description for this page.'})
    observations.append({'name': 'Visible text length', 'status': 'info',
        'evidence': f'{len(words)} words were extracted from returned HTML.',
        'advice': 'There is no Google-recommended minimum word count. Review whether the content fully serves the visitor’s purpose.'})
    observations.append({'name': 'Heading outline', 'status': 'info',
        'evidence': f'H1: {len(h1)} · H2: {len(h2)} · H3: {len(h3)}',
        'advice': 'Use headings to organize the page for readers. The number of headings is not itself a ranking score.'})
    observations.append({'name': 'Links', 'status': 'info',
        'evidence': f'{len(parser.link_hrefs)} links with href attributes; {internal_links} internal and {external_links} external HTTP(S) links.',
        'advice': 'Check important internal links manually. This audit does not crawl every destination or evaluate anchor-text quality.'})

    valid_jsonld, invalid_jsonld, schema_types = _jsonld_summary(parser.jsonld_blocks)
    observations.append({
        'name': 'JSON-LD structured data syntax',
        'status': 'info' if not parser.jsonld_blocks else ('pass' if invalid_jsonld == 0 else 'warning'),
        'evidence': (f'{valid_jsonld} valid JSON-LD block(s), {invalid_jsonld} invalid block(s). Types: {", ".join(schema_types) if schema_types else "none detected"}.' if parser.jsonld_blocks else 'No application/ld+json block found in returned HTML.'),
        'advice': 'This checks JSON syntax only, not full Schema.org correctness or rich-result eligibility. Structured data is optional; validate supported markup with Google’s Rich Results Test.'
    })

    robots_result, sitemap_results = _robots_sitemap_info(final) if include_sitewide else ({'status': None, 'url': ''}, [])
    observations.append({
        'name': 'robots.txt',
        'status': 'info',
        'evidence': (f'Found at {robots_result.get("url")}.' if robots_result.get('status') == 200 else
            f'HTTP {robots_result.get("status") or "unavailable"}; this audit could not confirm a robots.txt response.'),
        'advice': 'Review robots.txt rules in Search Console if important pages are not being crawled. This basic check does not fully simulate Googlebot rule matching.'
    })
    for item in sitemap_results:
        observations.append({
            'name': 'XML sitemap',
            'status': 'info',
            'evidence': f'{item.get("kind")}: {item.get("url")} · HTTP {item.get("status")}' +
                (f' · {item.get("entries")} <loc> entries' if item.get('entries') is not None else ''),
            'advice': item.get('note') or 'A sitemap can help search engines discover canonical URLs; it does not guarantee indexing.'
        })

    return {
        'url': final, 'status': status, 'content_type': ctype,
        'score': score, 'score_label': 'On-page technical audit score',
        'score_earned': score_earned, 'score_available': score_available,
        'score_scored_checks': scored_check_count,
        'score_not_applicable_checks': not_applicable_check_count,
        'score_note': 'A 0–100 internal diagnostic normalized over applicable checks. No-image and optional canonical checks are not treated as automatic passes or failures. Title and description length ranges are heuristics, not Google limits. This is not a Google score or ranking prediction.',
        'checks': checks, 'observations': observations,
        'title': title, 'title_length': title_length, 'title_count': parser.title_count,
        'description': desc, 'description_length': desc_length,
        'meta_keywords': parser.meta.get('keywords', ''),
        'social_meta': parser.social_meta,
        'h1': h1, 'h2': h2[:50], 'h3': h3[:50],
        'word_count': len(words), 'content_excerpt': visible_text[:2400], 'internal_urls': internal_urls,
        'images': parser.images, 'image_items': parser.image_items[:100],
        'images_missing_alt': parser.images_missing_alt,
        'images_empty_alt': parser.images_empty_alt,
        'links': len(parser.link_hrefs), 'internal_links': internal_links, 'external_links': external_links,
        'canonical': canonical, 'robots_meta': parser.meta.get('robots', ''),
        'googlebot_meta': parser.meta.get('googlebot', ''), 'x_robots_tag': response_headers_robots,
        'noindex': noindex, 'nofollow': nofollow, 'viewport': viewport, 'language': lang,
        'hreflang_count': len(parser.hreflang),
        'jsonld_valid_blocks': valid_jsonld, 'jsonld_invalid_blocks': invalid_jsonld,
        'schema_types': schema_types, 'robots_txt_status': robots_result.get('status'),
        'sitemaps': sitemap_results,
        'audit_scope': 'The audit reads the HTML returned by the server. It does not execute JavaScript, crawl the whole site, test Core Web Vitals, verify Google indexing, or judge the factual usefulness of the content.',
        'limitations': [
            'JavaScript-rendered content may not appear in the HTML snapshot read by this audit.',
            'The checklist score is an internal diagnostic, not a Google ranking score.',
            'Use Search Console URL Inspection for Google’s live crawl/indexing view and PageSpeed Insights for performance/Core Web Vitals.'
        ]
    }


@app.api_route('/', methods=['GET','HEAD'], response_class=HTMLResponse)
def home(): return (BASE/'index.html').read_text(encoding='utf-8')
_TRAFFIC_TEST_CALLS = []
_TRAFFIC_TEST_MAX_PER_MINUTE = 20
_TRAFFIC_TEST_MAX_PER_DAY = 200

@app.get('/api/traffic-test/check')
def traffic_test_check(url: str, request: FastAPIRequest):
    """Perform one bounded HEAD availability check; never load page content or run browser scripts."""
    raw = (url or '').strip()
    if len(raw) > 2048:
        raise HTTPException(400, 'The website URL is too long.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise HTTPException(400, 'Only standard HTTP/HTTPS ports are supported.')
    try:
        validate_public_host(parsed.hostname)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    now = datetime.now(timezone.utc)
    minute_ago = now.timestamp() - 60
    day_key = now.date().isoformat()
    global _TRAFFIC_TEST_CALLS
    _TRAFFIC_TEST_CALLS = [stamp for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago - 86400]
    calls_last_minute = sum(1 for stamp in _TRAFFIC_TEST_CALLS if stamp > minute_ago)
    if calls_last_minute >= _TRAFFIC_TEST_MAX_PER_MINUTE:
        raise HTTPException(429, 'The shared website-monitoring limit has been reached. Try again later.')
    calls_today = sum(1 for stamp in _TRAFFIC_TEST_CALLS if datetime.fromtimestamp(stamp, timezone.utc).date().isoformat() == day_key)
    if calls_today >= _TRAFFIC_TEST_MAX_PER_DAY:
        raise HTTPException(429, 'The shared daily website-monitoring limit has been reached.')
    _TRAFFIC_TEST_CALLS.append(now.timestamp())
    probe_url = candidate.split('#', 1)[0]
    started = datetime.now(timezone.utc).timestamp()
    req = Request(probe_url, headers={
        'User-Agent': 'SEO-Master-Pro-Monitor/1.0 (+single HEAD availability check)',
        'Accept': '*/*'
    }, method='HEAD')
    try:
        try:
            response = SAFE_OPENER.open(req, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            status = getattr(response, 'status', None) or response.getcode()
            final_url = response.geturl()
    except (URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, 'reason', None)
        message = str(reason or exc)[:180]
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': 'Could not reach the website: ' + message,
            'method': 'HEAD'
        }
    except Exception as exc:
        return {
            'ok': False, 'url': probe_url, 'status': None,
            'latency_ms': round((datetime.now(timezone.utc).timestamp() - started) * 1000),
            'message': str(exc)[:180], 'method': 'HEAD'
        }
    latency = round((datetime.now(timezone.utc).timestamp() - started) * 1000)
    passed = 200 <= int(status) < 400
    return {
        'ok': passed, 'url': probe_url, 'final_url': final_url,
        'status': int(status), 'latency_ms': latency,
        'message': 'Website responded to a HEAD request.' if passed else 'Website returned an HTTP error or unavailable status.',
        'method': 'HEAD'
    }


@app.api_route('/api/health', methods=['GET','HEAD'])
def health():
    return {'ok': True, 'product': 'SEO Master Pro', 'version': '1.0.0', 'render_commit': os.environ.get('RENDER_GIT_COMMIT', 'unknown')}

@app.api_route('/healthz', methods=['GET','HEAD'])
def healthz():
    return health()

def _wordpress_publisher_config():
    site = (os.environ.get('WP_PUBLISH_SITE_URL') or '').strip()
    username = (os.environ.get('WP_PUBLISH_USERNAME') or '').strip()
    app_password = (os.environ.get('WP_PUBLISH_APP_PASSWORD') or '').strip()
    if not site or not username or not app_password:
        raise HTTPException(
            503,
            'WordPress publishing is not configured. In Render → seo-master-pro → Environment, add WP_PUBLISH_SITE_URL, WP_PUBLISH_USERNAME and WP_PUBLISH_APP_PASSWORD for a WordPress website you own or are authorized to publish on. Then redeploy.'
        )
    try:
        base_url, _ = _link_campaign_url(site)
    except ValueError as exc:
        raise HTTPException(503, 'The configured WordPress publisher URL is invalid: ' + str(exc))
    parsed = urlparse(base_url)
    if parsed.scheme != 'https':
        raise HTTPException(503, 'The WordPress publishing connection must use HTTPS.')
    return base_url.rstrip('/') + '/', username, app_password

@app.post('/api/backlink-campaigns/{campaign_id}/wordpress-draft')
def create_wordpress_backlink_draft(campaign_id: int, data: dict, request: FastAPIRequest):
    expected_key = (os.environ.get('WP_PUBLISH_API_KEY') or '').strip()
    supplied_key = (request.headers.get('x-publisher-key') or '').strip()
    if not expected_key:
        raise HTTPException(
            503,
            'WordPress draft publishing is not enabled. Add WP_PUBLISH_API_KEY in Render Environment before using this feature.'
        )
    if not supplied_key or not __import__('hmac').compare_digest(supplied_key, expected_key):
        raise HTTPException(401, 'Publisher access key is missing or incorrect.')

    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')

    title = str(data.get('title') or '').strip()
    body = str(data.get('body') or '').strip()
    anchor = str(data.get('anchor_text') or campaign['site_domain']).strip()
    target_value = str(data.get('target_url') or campaign['website_url']).strip()
    if not title or len(title) > 180:
        raise HTTPException(400, 'Enter an article title of 1–180 characters.')
    if len(body) < 120 or len(body) > 20000:
        raise HTTPException(400, 'Article content must be between 120 and 20,000 characters.')
    if not anchor or len(anchor) > 180:
        raise HTTPException(400, 'Enter anchor text of 1–180 characters.')
    try:
        target_url, target_domain = _link_campaign_url(target_value)
    except ValueError as exc:
        raise HTTPException(400, 'Target page: ' + str(exc))
    if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
        raise HTTPException(400, 'The backlink target must belong to the website in this campaign.')

    publisher_url, username, app_password = _wordpress_publisher_config()
    # The editor receives plain text, converted safely to paragraphs. The outbound
    # backlink is always qualified as nofollow+sponsored to avoid passing ranking credit.
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n+', body) if part.strip()]
    safe_content = ''.join('<p>' + __import__('html').escape(part).replace('\n', '<br>') + '</p>' for part in paragraphs)
    safe_anchor = __import__('html').escape(anchor)
    safe_target = __import__('html').escape(target_url, quote=True)
    safe_content += (
        '<p>Related resource: <a href="' + safe_target +
        '" rel="nofollow sponsored">' + safe_anchor + '</a></p>'
    )
    api_url = urljoin(publisher_url, 'wp-json/wp/v2/posts')
    token = base64.b64encode((username + ':' + app_password.replace(' ', '')).encode('utf-8')).decode('ascii')
    payload = json.dumps({
        'title': title,
        'content': safe_content,
        'status': 'draft'
    }).encode('utf-8')
    req = Request(api_url, data=payload, method='POST', headers={
        'Authorization': 'Basic ' + token,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SEO-Master-Pro/1.0 (authorized WordPress draft publisher)'
    })
    try:
        with SAFE_OPENER.open(req, timeout=20) as response:
            response_data = json.loads(response.read(1_000_000).decode('utf-8'))
            http_status = response.getcode()
    except HTTPError as exc:
        try:
            error_data = json.loads(exc.read(500_000).decode('utf-8'))
            reason = error_data.get('message') or error_data.get('code') or str(exc)
        except Exception:
            reason = str(exc)
        raise HTTPException(502, 'WordPress rejected the draft request: ' + str(reason)[:300])
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not connect to the configured WordPress publisher. Check its URL and REST API availability.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'WordPress returned an unreadable response.')
    post_id = response_data.get('id')
    edit_url = publisher_url + 'wp-admin/post.php?post=' + str(post_id) + '&action=edit' if post_id else ''
    return {
        'ok': True,
        'post_id': post_id,
        'status': response_data.get('status') or 'draft',
        'link': response_data.get('link'),
        'edit_url': edit_url,
        'publisher': publisher_url.rstrip('/'),
        'http_status': http_status,
        'link_rel': 'nofollow sponsored',
        'message': 'Draft created in your configured WordPress publisher. Review it in WordPress before publishing.'
    }


_LINK_OPPORTUNITY_TYPES = {
    'Guest post', 'Resource page', 'Business listing', 'Industry association',
    'Partner / supplier', 'Community resource', 'Expert roundup', 'Other'
}
_LINK_OPPORTUNITY_STATUSES = {
    'To review', 'Contacted', 'Submitted', 'Approved', 'Published',
    'Rejected', 'No response'
}

def _link_campaign_url(value):
    raw = str(value or '').strip()
    if not raw or len(raw) > 2048:
        raise ValueError('Enter a valid public website URL.')
    candidate = raw if re.match(r'^https?://', raw, flags=re.I) else 'https://' + raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Enter a valid public website URL beginning with https://.')
    if parsed.port and parsed.port not in (80, 443):
        raise ValueError('Only standard HTTP/HTTPS ports are supported.')
    validate_public_host(parsed.hostname)
    host = parsed.hostname.lower().rstrip('.')
    domain = host[4:] if host.startswith('www.') else host
    clean_url = parsed._replace(fragment='').geturl()
    return clean_url, domain

def _link_campaign_payload(row):
    result = dict(row)
    result['opportunities'] = int(result.get('opportunities') or 0)
    result['published_count'] = int(result.get('published_count') or 0)
    result['referral_visits'] = int(result.get('referral_visits') or 0)
    return result

@app.post('/api/backlink-campaigns')
def create_link_campaign(data: dict):
    try:
        website_url, domain = _link_campaign_url(data.get('website_url'))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    campaign_name = str(data.get('campaign_name') or '').strip()[:120]
    niche = str(data.get('niche') or '').strip()[:120]
    country = str(data.get('country') or 'Any').strip()[:80]
    if not campaign_name:
        raise HTTPException(400, 'Enter a campaign name.')
    if not niche:
        niche = domain
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c = db()
    cur = c.execute(
        '''INSERT INTO backlink_campaigns
           (website_url,site_domain,campaign_name,niche,country,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?)''',
        (website_url, domain, campaign_name, niche, country, now, now)
    )
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (ident,)).fetchone()
    c.close()
    result = dict(row)
    result.update({'opportunities': 0, 'published_count': 0, 'referral_visits': 0})
    return result

@app.get('/api/backlink-campaigns')
def list_link_campaigns():
    c = db()
    rows = c.execute('''
        SELECT b.*,
          COUNT(o.id) AS opportunities,
          SUM(CASE WHEN o.status='Published' THEN 1 ELSE 0 END) AS published_count,
          SUM(CASE WHEN o.status='Published' THEN o.referral_visits ELSE 0 END) AS referral_visits
        FROM backlink_campaigns b
        LEFT JOIN backlink_opportunities o ON o.campaign_id=b.id
        GROUP BY b.id
        ORDER BY b.id DESC
        LIMIT 200
    ''').fetchall()
    c.close()
    return [_link_campaign_payload(row) for row in rows]

@app.get('/api/backlink-campaigns/{campaign_id}/opportunities')
def list_link_opportunities(campaign_id: int):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    rows = c.execute(
        'SELECT * FROM backlink_opportunities WHERE campaign_id=? ORDER BY id DESC LIMIT 500',
        (campaign_id,)
    ).fetchall()
    c.close()
    return [dict(row) for row in rows]

@app.post('/api/backlink-campaigns/{campaign_id}/opportunities')
def create_link_opportunity(campaign_id: int, data: dict):
    c = db()
    campaign = c.execute('SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)).fetchone()
    if not campaign:
        c.close()
        raise HTTPException(404, 'Campaign not found.')
    try:
        prospect_url, prospect_domain = _link_campaign_url(data.get('prospect_url'))
    except ValueError as exc:
        c.close()
        raise HTTPException(400, 'Prospect website: ' + str(exc))
    opportunity_type = str(data.get('opportunity_type') or 'Other').strip()
    if opportunity_type not in _LINK_OPPORTUNITY_TYPES:
        c.close()
        raise HTTPException(400, 'Choose a supported opportunity type.')
    prospect_name = str(data.get('prospect_name') or prospect_domain).strip()[:160]
    contact_email = str(data.get('contact_email') or '').strip()[:254]
    if contact_email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', contact_email):
        c.close()
        raise HTTPException(400, 'Enter a valid contact email address.')
    anchor_text = str(data.get('anchor_text') or '').strip()[:180]
    target_url = str(data.get('target_url') or campaign['website_url']).strip()
    if target_url:
        try:
            target_url, target_domain = _link_campaign_url(target_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Target page: ' + str(exc))
        if not (target_domain == campaign['site_domain'] or target_domain.endswith('.' + campaign['site_domain'])):
            c.close()
            raise HTTPException(400, 'The target page must belong to the website in this campaign.')
    notes = str(data.get('notes') or '').strip()[:2000]
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        cur = c.execute(
            '''INSERT INTO backlink_opportunities
               (campaign_id,prospect_name,prospect_url,opportunity_type,status,contact_email,
                anchor_text,target_url,notes,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (campaign_id, prospect_name, prospect_url, opportunity_type, 'To review',
             contact_email, anchor_text, target_url, notes, now, now)
        )
    except sqlite3.IntegrityError:
        c.close()
        raise HTTPException(409, 'This prospect URL is already saved in this campaign.')
    ident = cur.lastrowid
    c.commit()
    row = c.execute('SELECT * FROM backlink_opportunities WHERE id=?', (ident,)).fetchone()
    c.close()
    return dict(row)

@app.put('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def update_link_opportunity(campaign_id: int, opportunity_id: int, data: dict):
    c = db()
    row = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    if not row:
        c.close()
        raise HTTPException(404, 'Backlink opportunity not found.')
    status = str(data.get('status', row['status'])).strip()
    if status not in _LINK_OPPORTUNITY_STATUSES:
        c.close()
        raise HTTPException(400, 'Choose a valid opportunity status.')
    published_url = str(data.get('published_url', row['published_url']) or '').strip()
    if published_url:
        try:
            published_url, _ = _link_campaign_url(published_url)
        except ValueError as exc:
            c.close()
            raise HTTPException(400, 'Published link: ' + str(exc))
    try:
        referral_visits = int(data.get('referral_visits', row['referral_visits']) or 0)
    except (TypeError, ValueError):
        c.close()
        raise HTTPException(400, 'Referral visits must be a whole number.')
    if referral_visits < 0 or referral_visits > 10000000:
        c.close()
        raise HTTPException(400, 'Referral visits must be between 0 and 10,000,000.')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    c.execute(
        '''UPDATE backlink_opportunities
           SET status=?,published_url=?,referral_visits=?,updated_at=?
           WHERE id=? AND campaign_id=?''',
        (status, published_url, referral_visits, now, opportunity_id, campaign_id)
    )
    c.commit()
    updated = c.execute(
        'SELECT * FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    ).fetchone()
    c.close()
    return dict(updated)

@app.delete('/api/backlink-campaigns/{campaign_id}/opportunities/{opportunity_id}')
def delete_link_opportunity(campaign_id: int, opportunity_id: int):
    c = db()
    cur = c.execute(
        'DELETE FROM backlink_opportunities WHERE id=? AND campaign_id=?',
        (opportunity_id, campaign_id)
    )
    c.commit()
    c.close()
    if cur.rowcount == 0:
        raise HTTPException(404, 'Backlink opportunity not found.')
    return {'deleted': True}

_KEYWORD_STOP_WORDS = {
    'a', 'an', 'and', 'are', 'as', 'at', 'by', 'for', 'from', 'in', 'is',
    'it', 'of', 'on', 'or', 'the', 'to', 'with'
}

_KEYWORD_SEED_TYPO_FIXES = {
    'inetriors': 'interiors'
}

def _keyword_correct_seed_phrase(value):
    """Correct known frequent transposition typos before querying autocomplete."""
    return re.sub(
        r'[a-z0-9]+',
        lambda match: _KEYWORD_SEED_TYPO_FIXES.get(match.group(0).lower(), match.group(0)),
        str(value or ''),
        flags=re.I
    )

def _keyword_core_tokens(value):
    return [token for token in re.findall(r'[a-z0-9]+', str(value or '').lower())
            if token not in _KEYWORD_STOP_WORDS]

def _keyword_token_roots(token):
    roots={token}
    if len(token)>4 and token.endswith('ies'):
        roots.add(token[:-3]+'y')
    if len(token)>3 and token.endswith('s'):
        roots.add(token[:-1])
    if len(token)>5 and token.endswith('es'):
        roots.add(token[:-2])
    return roots

def _keyword_typo_distance_one(left, right):
    """Allow one clear typo, including an adjacent transposition, in long seed words."""
    left=str(left or '').lower()
    right=str(right or '').lower()
    if left == right or min(len(left),len(right)) < 6 or abs(len(left)-len(right)) > 1:
        return False
    if len(left) == len(right):
        mismatch=[i for i,(a,b) in enumerate(zip(left,right)) if a != b]
        if len(mismatch) == 1:
            return True
        if len(mismatch) == 2:
            i,j=mismatch
            return j == i+1 and left[i] == right[j] and left[j] == right[i]
        return False
    short,long=(left,right) if len(left)<len(right) else (right,left)
    i=j=0
    edits=0
    while i<len(short) and j<len(long):
        if short[i] == long[j]:
            i+=1
            j+=1
        else:
            edits+=1
            j+=1
            if edits>1:
                return False
    return True


def _keyword_token_match(seed_token, candidate_tokens):
    seed_roots=_keyword_token_roots(seed_token)
    for token in candidate_tokens:
        if seed_roots.intersection(_keyword_token_roots(token)):
            return True, None
    for token in candidate_tokens:
        if _keyword_typo_distance_one(seed_token, token):
            return True, token
    return False, None


def _keyword_token_matches(seed_token, candidate_tokens):
    return _keyword_token_match(seed_token, candidate_tokens)[0]

@app.get('/api/keywords')
def keywords(q:str, country:str='in', language:str='en', limit:int=80, batch:int=0):
    q=re.sub(r'\s+', ' ', str(q or '')).strip()
    original_q=q
    q=_keyword_correct_seed_phrase(q)
    initial_correction=q if q.casefold()!=original_q.casefold() else None
    if len(q)<2:
        raise HTTPException(400,'Enter at least 2 characters.')
    limit=max(1,min(limit,150))
    batch=max(0,min(int(batch or 0),25))
    country=re.sub('[^a-z]','',country.lower())[:2] or 'in'
    language=re.sub('[^a-z-]','',language.lower())[:8] or 'en'

    seed_tokens=_keyword_core_tokens(q)
    if not seed_tokens:
        seed_tokens=re.findall(r'[a-z0-9]+',q.lower())
    if len(seed_tokens)>8:
        seed_tokens=seed_tokens[:8]

    # Each batch uses a different set of autocomplete probes. The seed phrase
    # remains in every probe, and results are filtered against its core terms.
    if batch == 0:
        suffixes=list('abcdefghijklmnopqrstuvwxyz')
        queries=[q] + [q+' '+letter for letter in suffixes] + [
            q+' in '+('india' if country=='in' else country),
            q+' near me', q+' for beginners', q+' price', q+' course'
        ]
    else:
        # Each click explores a different useful search-intent expansion,
        # rather than generating artificial letter-only phrases.
        modifiers=['for','in','with','best','price','free','tools','jobs',
                   'course','examples','services','benefits','training',
                   'salary','reviews','online','near me','how to']
        modifier=modifiers[(batch-1)%len(modifiers)]
        queries=[q+' '+modifier+' '+letter for letter in 'abcdefghijklmnopqrstuvwxyz']

    def suggest(term):
        try:
            u=f'https://suggestqueries.google.com/complete/search?client=firefox&hl={quote(language)}&gl={quote(country)}&q={quote(term)}'
            req=Request(u,headers={'User-Agent':'Mozilla/5.0','Accept':'application/json'})
            with urlopen(req,timeout=4) as response:
                data=json.loads(response.read().decode('utf-8','replace'))
            return [str(value).strip() for value in (data[1] if isinstance(data,list) and len(data)>1 else [])
                    if value and str(value).strip()]
        except Exception:
            return []

    collected=[]
    seen=set()
    typo_corrections={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for suggestions in pool.map(suggest,queries):
            for candidate in suggestions:
                key=re.sub(r'\s+',' ',candidate).strip()
                folded=key.casefold()
                if not key or folded==q.casefold() or folded in seen:
                    continue
                candidate_tokens=_keyword_core_tokens(key)
                matches=[_keyword_token_match(token,candidate_tokens) for token in seed_tokens]
                if not all(match[0] for match in matches):
                    continue
                if len(key)>120 or len(candidate_tokens)<len(seed_tokens):
                    continue
                for seed_token,match in zip(seed_tokens,matches):
                    if match[1] and seed_token not in typo_corrections:
                        typo_corrections[seed_token]=match[1]
                seen.add(folded)
                collected.append(key)
                if len(collected)>=limit:
                    break
            if len(collected)>=limit:
                break

    corrected_query=re.sub(
        r'[A-Za-z0-9]+',
        lambda match: typo_corrections.get(match.group(0).lower(),match.group(0)),
        q
    )
    if corrected_query.casefold()==q.casefold():
        corrected_query=initial_correction

    rows=[]
    for candidate in collected:
        low=candidate.casefold()
        words=len(candidate.split())
        intent=('Informational' if any(term in low for term in
                ('how to','what is','why ','guide','meaning','tips','examples'))
                else ('Transactional' if any(term in low for term in
                ('buy','price','hire','service','order','near me','course','jobs'))
                else 'Commercial'))
        rows.append({
            'keyword':candidate,'words':words,'intent':intent,
            'source':'Google autocomplete','volume':None,'difficulty':None,'cpc':None,
            'volume_label':'Provider not connected','difficulty_label':'Provider not connected'
        })

    return {
        'query':q,'corrected_query':corrected_query,
        'country':country,'language':language,'batch':batch,
        'probe_count':len(queries),'count':len(rows),'keywords':rows,
        'notice':(
            'Suggestions are filtered to keep the main words from your search phrase. '
            'Generate more to fetch another suggestion batch. Monthly search volume and SEO difficulty '
            'need a keyword metrics provider; Google autocomplete does not supply those figures, so this tool does not invent them.'
        )
    }

@app.get('/api/audit')
def audit(url:str):
    try:return fetch(url)
    except Exception as e: raise HTTPException(400, str(e) if isinstance(e, ValueError) else 'Could not fetch this page. It may block automated requests or be temporarily unavailable.')


_COMPETITOR_COMPARE_CALLS = []
_COMPETITOR_COMPARE_PER_IP_PER_HOUR = 15


def _compare_public_page(url):
    """Fetch one page and turn ordinary fetch errors into a comparable result."""
    try:
        report = fetch(url)
        parsed = urlparse(report.get('url') or url)
        return {
            'ok': True,
            'url': report.get('url') or url,
            'domain': (parsed.hostname or '').lower().removeprefix('www.'),
            'score': report.get('score'),
            'score_label': report.get('score_label'),
            'status': report.get('status'),
            'report': report
        }
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Could not fetch this page. It may block automated requests or be temporarily unavailable.'
        )
        return {'ok': False, 'url': url, 'domain': (urlparse(url).hostname or '').lower().removeprefix('www.'), 'error': message}


def _competitor_compare_fields(report):
    """Comparable page facts; informational counts are not treated as ranking scores."""
    return [
        {'name': 'Page title', 'value': report.get('title') or 'Missing'},
        {'name': 'Title length', 'value': report.get('title_length', 0)},
        {'name': 'Title element count', 'value': report.get('title_count', 0)},
        {'name': 'Meta description', 'value': report.get('description') or 'Missing'},
        {'name': 'Meta description length', 'value': report.get('description_length', 0)},
        {'name': 'H1 headings', 'value': report.get('h1') or []},
        {'name': 'H2 headings', 'value': report.get('h2') or []},
        {'name': 'H3 headings', 'value': report.get('h3') or []},
        {'name': 'Visible words in returned HTML', 'value': report.get('word_count', 0)},
        {'name': 'Canonical URL', 'value': report.get('canonical') or 'Not set'},
        {'name': 'Mobile viewport', 'value': report.get('viewport') or 'Missing'},
        {'name': 'HTML language', 'value': report.get('language') or 'Missing'},
        {'name': 'Images', 'value': report.get('images', 0)},
        {'name': 'Images missing alt attribute', 'value': report.get('images_missing_alt', 0)},
        {'name': 'Links with href', 'value': report.get('links', 0)},
        {'name': 'Internal links', 'value': report.get('internal_links', 0)},
        {'name': 'External links', 'value': report.get('external_links', 0)},
        {'name': 'Hreflang declarations', 'value': report.get('hreflang_count', 0)},
        {'name': 'Valid JSON-LD blocks', 'value': report.get('jsonld_valid_blocks', 0)},
        {'name': 'Invalid JSON-LD blocks', 'value': report.get('jsonld_invalid_blocks', 0)},
        {'name': 'Detected schema types', 'value': report.get('schema_types') or []},
        {'name': 'robots.txt HTTP status', 'value': report.get('robots_txt_status')},
        {'name': 'Sitemap observations', 'value': [
            {
                'kind': item.get('kind'),
                'status': item.get('status'),
                'entries': item.get('entries'),
                'url': item.get('url')
            } for item in report.get('sitemaps') or []
        ]}
    ]


@app.get('/api/competitor-compare')
def competitor_compare(url: str, competitors: str, request: FastAPIRequest):
    """Compare one owned/reference page with up to five competitor pages using the same HTML audit."""
    own_url = (url or '').strip()
    if not own_url or len(own_url) > 2048:
        raise HTTPException(400, 'Enter your own public website page URL.')
    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor page URL.')
    if len(raw_competitors) > 5:
        raise HTTPException(400, 'Compare up to five competitor page URLs at a time.')

    # Normalize schemes and reject malformed URLs before launching network requests.
    def normalize_page_url(value):
        candidate = value if re.match(r'^https?://', value, flags=re.I) else 'https://' + value
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Enter a valid public HTTP or HTTPS page URL: ' + value)
        if parsed.port and parsed.port not in (80, 443):
            raise ValueError('Only standard HTTP/HTTPS ports are supported: ' + value)
        return parsed._replace(fragment='').geturl(), parsed.hostname.lower().removeprefix('www.')

    try:
        own_url, own_domain = normalize_page_url(own_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    competitor_urls, seen_domains = [], {own_domain}
    for raw in raw_competitors:
        if len(raw) > 2048:
            raise HTTPException(400, 'A competitor URL is too long.')
        try:
            candidate, domain = normalize_page_url(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if domain in seen_domains:
            continue
        seen_domains.add(domain)
        competitor_urls.append(candidate)
    if not competitor_urls:
        raise HTTPException(400, 'Enter competitor domains different from your own website.')

    now = datetime.now(timezone.utc).timestamp()
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    global _COMPETITOR_COMPARE_CALLS
    _COMPETITOR_COMPARE_CALLS = [
        item for item in _COMPETITOR_COMPARE_CALLS
        if item['ts'] > now - 3600
    ]
    recent_ip = sum(1 for item in _COMPETITOR_COMPARE_CALLS if item['ip'] == ip)
    if recent_ip >= _COMPETITOR_COMPARE_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 15 competitor comparisons for the last 60 minutes. Please retry later.')
    _COMPETITOR_COMPARE_CALLS.append({'ts': now, 'ip': ip})

    # Fetch in parallel so a comparison does not wait for each site one by one.
    urls = [own_url] + competitor_urls
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(urls))) as pool:
        results = list(pool.map(_compare_public_page, urls))
    own = results[0]
    if not own.get('ok'):
        raise HTTPException(400, 'Could not analyze your page: ' + own.get('error', 'Unknown fetch error'))

    sites = [own] + results[1:]
    usable_competitors = [site for site in sites[1:] if site.get('ok')]
    if not usable_competitors:
        errors = [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:]
        ]
        raise HTTPException(502, 'None of the competitor pages could be analyzed. Check the URLs or try pages that allow public access. Details: ' + json.dumps(errors, ensure_ascii=False))

    own_report = own['report']
    own_checks = {item.get('name'): item for item in own_report.get('checks') or []}
    comparison_names = []
    comparison_category = {}
    for item in own_report.get('checks') or []:
        name = item.get('name')
        if name and name not in comparison_names:
            comparison_names.append(name)
            comparison_category[name] = item.get('category') or 'Other'
    for site in usable_competitors:
        for item in (site['report'].get('checks') or []):
            name = item.get('name')
            if name and name not in comparison_names:
                comparison_names.append(name)
                comparison_category[name] = item.get('category') or 'Other'

    check_comparison, gaps, competitor_passes = [], [], []
    for name in comparison_names:
        yours = own_checks.get(name)
        peer_items = []
        for site in usable_competitors:
            peer = next((item for item in site['report'].get('checks') or [] if item.get('name') == name), None)
            peer_items.append({
                'url': site['url'], 'domain': site['domain'],
                'status': (peer or {}).get('status', 'not_returned'),
                'applicable': (peer or {}).get('applicable'),
                'passed': (peer or {}).get('passed'),
                'evidence': (peer or {}).get('evidence', 'Not returned'),
                'advice': (peer or {}).get('advice', '')
            })
        competitor_winners = [item for item in peer_items if item['status'] == 'pass']
        your_status = (yours or {}).get('status', 'not_returned')
        row = {
            'name': name,
            'category': comparison_category.get(name, 'Other'),
            'yours': {
                'status': your_status,
                'applicable': (yours or {}).get('applicable'),
                'passed': (yours or {}).get('passed'),
                'evidence': (yours or {}).get('evidence', 'Not returned'),
                'advice': (yours or {}).get('advice', '')
            },
            'competitors': peer_items,
            'competitors_passed': len(competitor_winners),
            'gap': bool(competitor_winners) and your_status != 'pass',
            'optional_on_yours': your_status == 'not_applicable'
        }
        check_comparison.append(row)
        if row['gap']:
            gaps.append({
                'name': name,
                'category': row['category'],
                'your_status': your_status,
                'your_evidence': row['yours']['evidence'],
                'your_advice': row['yours']['advice'],
                'competitors_with_pass': [
                    {'domain': item['domain'], 'url': item['url'], 'evidence': item['evidence']}
                    for item in competitor_winners
                ],
                'note': ('Not applicable on your page, but present/passing on a competitor page; review whether it fits your page.' if row['optional_on_yours'] else 'One or more analyzed competitors pass this check while your page does not.')
            })
        elif competitor_winners and your_status == 'pass':
            competitor_passes.append(name)

    # Compare optional observations separately; absence is a review opportunity,
    # not a technical failure or a ranking guarantee.
    observation_names = []
    for item in own_report.get('observations') or []:
        if item.get('name') and item['name'] not in observation_names:
            observation_names.append(item['name'])
    for site in usable_competitors:
        for item in site['report'].get('observations') or []:
            if item.get('name') and item['name'] not in observation_names:
                observation_names.append(item['name'])
    optional_comparison = []
    for name in observation_names:
        own_item = next((item for item in own_report.get('observations') or [] if item.get('name') == name), None)
        peers = []
        for site in usable_competitors:
            item = next((x for x in site['report'].get('observations') or [] if x.get('name') == name), None)
            if item:
                peers.append({
                    'domain': site['domain'], 'url': site['url'],
                    'status': item.get('status', 'info'),
                    'evidence': item.get('evidence', ''),
                    'advice': item.get('advice', '')
                })
        optional_comparison.append({
            'name': name,
            'yours_present': bool(own_item),
            'your_evidence': (own_item or {}).get('evidence', 'Not observed on your page'),
            'competitors': peers,
            'competitor_only': bool(peers) and not own_item
        })

    # Content differences that can be acted on: competitor headings/schema types
    # absent from the reference page. Word counts are context only, not targets.
    own_h2 = set(str(x).strip().casefold() for x in own_report.get('h2') or [])
    own_h3 = set(str(x).strip().casefold() for x in own_report.get('h3') or [])
    own_schema = set(str(x).strip().casefold() for x in own_report.get('schema_types') or [])
    content_gaps = []
    for site in usable_competitors:
        report = site['report']
        headings = [
            {'level': 'H1', 'text': value}
            for value in report.get('h1') or []
            if str(value).strip().casefold() not in set(str(x).strip().casefold() for x in own_report.get('h1') or [])
        ] + [
            {'level': 'H2', 'text': value}
            for value in report.get('h2') or [] if str(value).strip().casefold() not in own_h2
        ] + [
            {'level': 'H3', 'text': value}
            for value in report.get('h3') or [] if str(value).strip().casefold() not in own_h3
        ]
        schemas = [
            value for value in report.get('schema_types') or []
            if str(value).strip().casefold() not in own_schema
        ]
        if headings or schemas:
            content_gaps.append({
                'competitor': site['domain'],
                'url': site['url'],
                'headings_missing_on_yours': headings,
                'schema_types_missing_on_yours': schemas
            })

    fields = _competitor_compare_fields(own_report)
    field_comparison = []
    for field in fields:
        name = field['name']
        key = name
        row = {'name': name, 'yours': field['value'], 'competitors': []}
        field_key_by_name = {
            'Page title': 'title', 'Title length': 'title_length', 'Title element count': 'title_count',
            'Meta description': 'description', 'Meta description length': 'description_length',
            'H1 headings': 'h1', 'H2 headings': 'h2', 'H3 headings': 'h3',
            'Visible words in returned HTML': 'word_count', 'Canonical URL': 'canonical',
            'Mobile viewport': 'viewport', 'HTML language': 'language', 'Images': 'images',
            'Images missing alt attribute': 'images_missing_alt', 'Links with href': 'links',
            'Internal links': 'internal_links', 'External links': 'external_links',
            'Hreflang declarations': 'hreflang_count', 'Valid JSON-LD blocks': 'jsonld_valid_blocks',
            'Invalid JSON-LD blocks': 'jsonld_invalid_blocks', 'Detected schema types': 'schema_types',
            'robots.txt HTTP status': 'robots_txt_status', 'Sitemap observations': 'sitemaps'
        }
        data_key = field_key_by_name[name]
        row['competitors'] = [
            {'domain': site['domain'], 'url': site['url'], 'value': site['report'].get(data_key)}
            for site in usable_competitors
        ]
        field_comparison.append(row)

    return {
        'ok': True,
        'own_page': {'url': own['url'], 'domain': own['domain'], 'score': own['score'], 'status': own['status']},
        'competitors': [
            {'url': site['url'], 'domain': site['domain'], 'score': site['score'], 'status': site['status']}
            for site in usable_competitors
        ],
        'failed_competitors': [
            {'url': site.get('url'), 'error': site.get('error')}
            for site in sites[1:] if not site.get('ok')
        ],
        'summary': {
            'competitors_requested': len(competitor_urls),
            'competitors_analyzed': len(usable_competitors),
            'technical_gaps': len(gaps),
            'competitor_passes': len(competitor_passes),
            'optional_comparisons': len(optional_comparison),
            'content_gap_pages': len(content_gaps)
        },
        'check_comparison': check_comparison,
        'technical_gaps': gaps,
        'optional_comparisons': optional_comparison,
        'content_gaps': content_gaps,
        'field_comparison': field_comparison,
        'score_note': 'The score is an internal on-page diagnostic calculated over applicable checks. It is not a Google ranking score. Competitor differences are observations from returned server HTML, not proof that a feature causes higher rankings.',
        'audit_scope': 'This compares the exact page URLs entered. It does not crawl entire websites, inspect private analytics/Search Console data, execute JavaScript, or measure Core Web Vitals.'
    }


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


def _backlink_source_page_type(url, title='', page_text=''):
    """Classify a submitted URL; this is a URL/content category, not an approval verdict."""
    parsed = urlparse(str(url or ''))
    path = (parsed.path or '').lower()
    query = (parsed.query or '').lower()
    host = (parsed.hostname or '').lower()
    title_text = str(title or '').lower()
    body = str(page_text or '').lower()

    if any(token in path for token in ('/payment.php', '/submit-link-result/', '/submitted.php', '/success')):
        return 'Submission confirmation / payment page'
    if (any(token in path for token in ('/submit', '/cgi-bin/', '/request-review', '/add-url', '/add-site'))
            or 'submit=' in query):
        return 'Submission / review form'
    if any(token in query for token in ('q=', 'query=', 'search=')) or path.endswith('/web/q'):
        return 'Search results / query page'
    if re.search(r'/listings?\d+', path) or '/listing' in path:
        return 'Directory listing page'
    if any(token in path for token in ('/story/', '/article/', '/post/', '/answer/')) or any(
            token in host for token in ('tumblr.com', 'blogspot.', 'blogfreely.net', 'justpaste.it',
                                        'quora.com', 'blogpixi.com', 'bloggip.com', 'blogdemls.com',
                                        'shoutmyblog.com', 'ouyawiki.com')):
        return 'Article / blog / social post'
    if any(token in path for token in ('/members/', '/member/', '/profile/')):
        return 'Profile / member page'
    if any(phrase in title_text for phrase in ('submit your site', 'submit your link', 'add your website', 'add url')):
        return 'Submission / review form'
    if any(phrase in body[:18000] for phrase in ('submit your website', 'submit your link', 'add your website')):
        return 'Submission / review form'
    return 'Other page / needs review'


def _backlink_decode_text(raw):
    for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError('Could not decode this file as text.')

def _backlink_header_row_score(values):
    cells = [' '.join(re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).split()) for value in values]
    score = 0
    for cell in cells:
        if not cell:
            continue
        if cell in {'url', 'page url', 'source', 'from'}:
            score = max(score, 10)
        if any(phrase in cell for phrase in ('submitted link', 'submitted url', 'submitted page', 'listing url', 'submission url')):
            score = max(score, 13)
        if (any(word in cell for word in ('source', 'referring', 'referrer', 'linking', 'backlink', 'page referrer', 'from '))
                and any(word in cell for word in ('url', 'page', 'domain', 'link'))):
            score = max(score, 12)
        if any(word in cell for word in ('target', 'destination', 'linked page', 'to url', 'link target')):
            score += 5
        if any(word in cell for word in ('anchor', 'link text')):
            score += 3
        if any(word in cell for word in ('spam', 'toxic', 'toxicity', 'risk score')):
            score += 3
        if any(word in cell for word in ('status', 'approval', 'lost', 'suspended', 'live')):
            score += 2
        if any(word in cell for word in ('view', 'visit', 'session', 'click')):
            score += 1
    return score


def _backlink_find_header_index(grid, scan_limit=50):
    best_index, best_score = None, 0
    for index, values in enumerate(grid[:scan_limit]):
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        score = _backlink_header_row_score(values)
        if score > best_score:
            best_index, best_score = index, score
    return best_index, best_score


def _backlink_unique_headers(values):
    headers, counts = [], {}
    for index, value in enumerate(values):
        label = str(value).strip() if value is not None else ''
        if not label:
            label = f'Column {index + 1}'
        counts[label] = counts.get(label, 0) + 1
        headers.append(label if counts[label] == 1 else f'{label} ({counts[label]})')
    return headers


def _backlink_grid_to_rows(grid):
    grid = [list(row) for row in grid]
    header_index, score = _backlink_find_header_index(grid)
    if header_index is None:
        header_index = next((i for i, row in enumerate(grid)
                             if row and any(value is not None and str(value).strip() for value in row)), None)
    if header_index is None:
        return [], [], 0
    headers = _backlink_unique_headers(grid[header_index])
    rows = []
    for values in grid[header_index + 1:]:
        if not values or not any(value is not None and str(value).strip() for value in values):
            continue
        rows.append({
            headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
            for index in range(len(headers))
        })
        if len(rows) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')
    return rows, headers, score


def _backlink_split_layout_line(line):
    if '|' in line:
        return [part.strip() for part in line.split('|')]
    if '\t' in line:
        return [part.strip() for part in line.split('\t')]
    if re.search(r'\s{2,}', line):
        return [part.strip() for part in re.split(r'\s{2,}', line.strip())]
    return [part.strip() for part in re.split(r'\s*,\s*', line.strip())]


def _backlink_urls_from_text(text):
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    layout_rows = [_backlink_split_layout_line(line) for line in lines]
    header_index, header_score = _backlink_find_header_index(layout_rows)
    if header_index is not None and header_score >= 10:
        structured, headers, _ = _backlink_grid_to_rows(layout_rows)
        if structured:
            url_pattern = re.compile(r'(?:https?://|www\.)[^\s<>"\']+', re.I)
            structured = [row for row in structured if any(url_pattern.search(str(value or '')) for value in row.values())]
            if structured:
                return structured, headers
    paired, single, seen = [], [], set()
    url_pattern = re.compile(r'https?://[^\s<>"\']+|www\.[^\s<>"\']+', re.I)
    for line in lines:
        clean = []
        for value in url_pattern.findall(line):
            url = clean_http_url(value.strip().rstrip('.,;:)]}'))
            if url and url not in clean:
                clean.append(url)
        if len(clean) >= 2:
            key = (clean[0], clean[1])
            if key not in seen:
                seen.add(key)
                paired.append({'Source URL': clean[0], 'Target URL': clean[1]})
        elif len(clean) == 1 and clean[0] not in seen:
            seen.add(clean[0])
            single.append({'Source URL': clean[0]})
    if paired:
        paired.extend(single)
        return paired, ['Source URL', 'Target URL']
    return single, ['Source URL'] if single else []


def _read_backlink_rows(filename, raw):
    ext = Path(filename or '').suffix.lower()
    if ext in ('.csv', '.tsv', '.txt'):
        content = _backlink_decode_text(raw)
        if ext == '.txt':
            rows, headers = _backlink_urls_from_text(content)
            return rows, headers, 'Text URL/table extraction' if headers else 'Text file'
        try:
            dialect = csv.Sniffer().sniff(content[:8192], delimiters=',;\t|')
        except Exception:
            dialect = csv.excel_tab if ext == '.tsv' else csv.excel
        grid = list(csv.reader(io.StringIO(content), dialect=dialect))
        rows, headers, score = _backlink_grid_to_rows(grid)
        if rows and headers:
            return rows, headers, 'Delimited table' if score >= 10 else 'Delimited text (header inferred)'
        rows, headers = _backlink_urls_from_text(content)
        return rows, headers, 'Delimited URL/table extraction' if headers else 'Delimited text'

    if ext == '.xlsx':
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            best_sheet, best_score, best_header_index = None, -1, None
            for sheet in workbook.worksheets:
                prefix, iterator = [], sheet.iter_rows(values_only=True)
                for _ in range(50):
                    try:
                        prefix.append(next(iterator))
                    except StopIteration:
                        break
                header_index, score = _backlink_find_header_index(prefix)
                if header_index is None:
                    header_index = next((i for i, row in enumerate(prefix)
                                         if row and any(value is not None and str(value).strip() for value in row)), None)
                if header_index is not None and score > best_score:
                    best_sheet, best_score, best_header_index = sheet, score, header_index
            if best_sheet is None:
                return [], [], 'Excel workbook (no table found)'
            header_values = next(best_sheet.iter_rows(min_row=best_header_index + 1,
                                                       max_row=best_header_index + 1, values_only=True), None)
            if header_values is None:
                return [], [], 'Excel workbook'
            headers, rows = _backlink_unique_headers(header_values), []
            for row_number, values in enumerate(best_sheet.iter_rows(values_only=True), start=1):
                if row_number <= best_header_index + 1:
                    continue
                values = list(values)
                if not any(value is not None and str(value).strip() for value in values):
                    continue
                rows.append({
                    headers[index]: ('' if index >= len(values) or values[index] is None else str(values[index]).strip())
                    for index in range(len(headers))
                })
                if len(rows) > 100000:
                    raise HTTPException(413, 'The workbook contains more than 100,000 rows. Upload a smaller report.')
            return rows, headers, 'Excel workbook · '+str(best_sheet.title)
        finally:
            workbook.close()

    if ext == '.docx':
        document = DocxDocument(io.BytesIO(raw))
        best, best_score = None, -1
        for table in document.tables:
            table_rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            header_index, score = _backlink_find_header_index(table_rows)
            if header_index is not None and score > best_score:
                best, best_score = table_rows, score
        if best:
            rows, headers, _ = _backlink_grid_to_rows(best)
            if rows:
                return rows, headers, 'Word document table'
        text = '\n'.join(paragraph.text for paragraph in document.paragraphs)
        rows, headers = _backlink_urls_from_text(text)
        return rows, headers, 'Word document URL/table extraction'

    if ext == '.pdf':
        reader = PdfReader(io.BytesIO(raw))
        page_text = []
        for page in reader.pages:
            try:
                page_text.append(page.extract_text(extraction_mode='layout') or '')
            except TypeError:
                page_text.append(page.extract_text() or '')
            except Exception:
                page_text.append(page.extract_text() or '')
        rows, headers = _backlink_urls_from_text('\n'.join(page_text))
        return rows, headers, 'PDF table/URL extraction'

    raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, Word and PDF.')
def _backlink_metric_number(value):
    text = str(value or '').strip().lower().replace(',', '').replace(' ', '')
    if not text or text in {'-', '—', 'n/a', 'na', 'not available', 'none'}:
        return None
    match = re.search(r'-?\d+(?:\.\d+)?', text)
    if not match:
        return None
    number = float(match.group(0))
    if text.endswith('k'):
        number *= 1000
    elif text.endswith('m'):
        number *= 1000000
    return int(number) if number.is_integer() else round(number, 2)

def _backlink_approval(value):
    text = re.sub(r'\s+', ' ', str(value or '').strip().lower())
    if not text:
        return 'Not provided'
    if any(term in text for term in ('suspend', 'disabled', 'deactivated', 'blocked', 'banned')):
        return 'Suspended / disabled'
    if any(term in text for term in ('not approved', 'unapproved', 'rejected', 'declined', 'disapproved', 'removed', 'denied', 'lost', 'broken', 'deleted', 'not found', 'inactive')):
        return 'Not approved / removed'
    if text in {'approved', 'accepted', 'published', 'live', 'active', 'yes', 'true', '1', 'verified', 'follow'}:
        return 'Approved / active'
    if any(term in text for term in ('approved', 'accepted', 'published', 'live', 'active', 'verified')):
        return 'Approved / active'
    if any(term in text for term in ('pending', 'submitted', 'awaiting', 'in review', 'to review', 'review')):
        return 'Pending'
    return 'Unclear: ' + str(value).strip()[:60]


class BacklinkLivePageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self.current_link = [], None
        self.title_parts, self.in_title = [], False
        self.meta_robots, self.text_parts = '', []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        if tag.lower() == 'title': self.in_title = True
        if tag.lower() == 'meta' and str(attrs.get('name') or '').lower() in ('robots', 'googlebot'):
            self.meta_robots += ' ' + str(attrs.get('content') or '')
        if tag.lower() == 'a' and attrs.get('href'):
            self.current_link = {'href': str(attrs['href']).strip(),
                                 'rel': str(attrs.get('rel') or '').strip().lower(),
                                 'text': []}

    def handle_endtag(self, tag):
        if tag.lower() == 'title': self.in_title = False
        if tag.lower() == 'a' and self.current_link is not None:
            self.current_link['text'] = ' '.join(self.current_link['text']).strip()
            self.links.append(self.current_link)
            self.current_link = None

    def handle_data(self, data):
        value = ' '.join(str(data or '').split())
        if not value: return
        if self.in_title: self.title_parts.append(value)
        if self.current_link is not None: self.current_link['text'].append(value)
        self.text_parts.append(value)

def _verify_backlink_source(item, fallback_target_domain=''):
    source_url = clean_http_url(str(item.get('source_url') or ''))
    target_url = clean_http_url(str(item.get('target_url') or ''))
    target_value = target_url or (('https://' + fallback_target_domain) if fallback_target_domain else '')
    target_domain = host_of(target_value) if target_value else ''
    if not source_url:
        return {'placement_status':'Invalid source URL','link_state':'Unknown',
                'backlink_approval':'UNKNOWN — invalid source URL','source_http_status':None,
                'risk_level':'Insufficient data','risk_score':None,
                'risk_reason':'No valid referring/source page URL was supplied.'}
    fetched = _safe_read_url(source_url, max_bytes=650000,
                             accept='text/html,application/xhtml+xml,*/*', timeout=5)
    status, content_type = fetched.get('status'), str(fetched.get('content_type') or '').lower()
    base = {'source_http_status':status,'checked_url':fetched.get('url') or source_url,
            'page_title':'','source_page_type':_backlink_source_page_type(source_url),
            'detected_anchor':'','detected_link_rel':'',
            'outbound_link_count':0,'page_noindex':None,'placement_status':'Could not verify',
            'link_state':'Unknown','backlink_approval':'UNKNOWN — could not verify',
            'live_target_url':'','target_url':target_url or target_value}
    if status is None:
        base.update({'verification_note':str(fetched.get('error') or 'Source page did not respond')[:180],
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'The source page could not be fetched. This does not prove the link is spam or suspended.'})
        return base
    if status in (404, 410):
        base.update({'placement_status':'Source page removed (HTTP '+str(status)+')',
                     'link_state':'Removed / unavailable',
                     'backlink_approval':'NO — source page removed',
                     'verification_note':'The referring page returned HTTP '+str(status)+'.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page is no longer available. Its old backlink cannot be confirmed.'})
        return base
    if status in (403, 451):
        base.update({'placement_status':'Source page blocked/restricted (HTTP '+str(status)+')',
                     'link_state':'Access restricted — possible suspension',
                     'backlink_approval':'UNKNOWN — page access restricted',
                     'verification_note':'The source server restricted this check. This is not proof that the domain or backlink is suspended.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'Access was blocked or restricted; link presence and spam quality cannot be confirmed.'})
        return base
    if status == 429:
        base.update({'placement_status':'Source page rate-limited (HTTP 429)',
                     'link_state':'Rate limited — not verified',
                     'backlink_approval':'UNKNOWN — retry later',
                     'verification_note':'The source server rate-limited the audit request.',
                     'risk_level':'Insufficient data','risk_score':None,
                     'risk_reason':'This page could not be audited because the server rate-limited the request.'})
        return base
    if status < 200 or status >= 300:
        base.update({'placement_status':'Source page unavailable (HTTP '+str(status)+')',
                     'link_state':'Unavailable',
                     'backlink_approval':'UNKNOWN — source page unavailable',
                     'verification_note':'Source page returned HTTP '+str(status),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The referring page did not return a successful HTTP response.'})
        return base
    if 'html' not in content_type:
        base.update({'placement_status':'Not an HTML page',
                     'link_state':'Not checked',
                     'backlink_approval':'UNKNOWN — not an HTML page',
                     'verification_note':'Content-Type: '+(content_type or 'not provided'),
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'The source URL does not currently return an HTML page.'})
        return base
    parser = BacklinkLivePageParser()
    try:
        parser.feed(fetched.get('body') or '')
        parser.close()
    except Exception:
        pass
    title = ' '.join(parser.title_parts).strip()[:240]
    page_text = ' '.join(parser.text_parts).lower()
    all_text = (source_url+' '+title+' '+page_text[:120000]).lower()
    base['source_page_type'] = _backlink_source_page_type(source_url, title, page_text)
    robots = (parser.meta_robots+' '+str(fetched.get('x_robots_tag') or '')).lower()
    noindex = bool(re.search(r'\b(noindex|none)\b', robots))
    suspension_phrases = (
        'this account has been suspended', 'the account has been suspended',
        'account is currently suspended', 'this blog has been removed',
        'this website has been suspended', 'this site has been suspended',
        'your account has been disabled', 'this profile has been suspended'
    )
    matched_suspension_notice = next((phrase for phrase in suspension_phrases if phrase in page_text[:50000]), '')
    if matched_suspension_notice:
        base.update({'source_page_type':'Publisher suspension / removal notice',
                     'placement_status':'Publisher page displays a suspension/removal notice',
                     'link_state':'Publisher account/page appears suspended',
                     'backlink_approval':'UNKNOWN — publisher suspension notice detected',
                     'verification_note':'The returned page contains this explicit notice: "'+matched_suspension_notice+'". Confirm manually because this is page text, not an account-status API.',
                     'risk_level':'Review','risk_score':None,
                     'risk_reason':'A suspension/removal notice was detected in the page text; publisher status should be confirmed manually.'})
        return base
    matching, same_domain_links = [], []
    target_parsed = urlparse(target_value) if target_value else None
    target_path = ((target_parsed.path or '/').rstrip('/') or '/') if target_parsed else '/'
    exact_target = bool(target_parsed and target_path != '/')
    if target_domain:
        for link in parser.links:
            absolute = urljoin(fetched.get('url') or source_url, link.get('href') or '')
            parsed_link = urlparse(absolute)
            host = host_of(absolute)
            if host == target_domain or host.endswith('.'+target_domain):
                item_link = {'url':absolute,'anchor':link.get('text') or '', 'rel':link.get('rel') or ''}
                same_domain_links.append(item_link)
                if not exact_target or (parsed_link.path.rstrip('/') or '/') == target_path:
                    matching.append(item_link)
    base.update({'page_title':title,'outbound_link_count':len(parser.links),
                 'page_noindex':noindex,'same_domain_link_count':len(same_domain_links)})
    if not target_domain:
        base.update({'placement_status':'Target URL missing','link_state':'Target unknown',
                     'backlink_approval':'UNKNOWN — add a target URL in the file',
                     'verification_note':'The source page was opened, but this row and the optional target field do not identify the destination website.'})
    elif matching:
        chosen = next((x for x in matching if x['anchor']), matching[0])
        rels = set(chosen['rel'].split())
        rel = 'nofollow' if 'nofollow' in rels else ('sponsored' if 'sponsored' in rels else ('ugc' if 'ugc' in rels else 'dofollow (observed)'))
        base.update({'placement_status':'Backlink found live','link_state':'Live / present',
                     'backlink_approval':'YES — target link is present','live_target_url':chosen['url'],
                     'detected_anchor':chosen['anchor'],'detected_link_rel':rel,
                     'verification_note':str(len(matching))+' link(s) to the expected target found in returned HTML'})
    elif exact_target and same_domain_links:
        base.update({'placement_status':'Target page mismatch','link_state':'Different page on same domain linked',
                     'backlink_approval':'NO — expected target page not linked',
                     'verification_note':str(len(same_domain_links))+' link(s) to the target domain were found, but none pointed to the exact Target URL path in the uploaded row.'})
    else:
        base.update({'placement_status':'Target link not found','link_state':'Not found / possibly removed',
                     'backlink_approval':'NO — target link not found',
                     'verification_note':'No link to the expected target was found in returned HTML. JavaScript-rendered links may not be visible to this check.'})
    risk_score = item.get('spam_score')
    reasons, uploaded_score = [], risk_score is not None
    if uploaded_score:
        risk_score = max(0, min(100, int(round(float(risk_score)))))
        reasons.append('Uploaded spam/toxicity score: '+str(risk_score)+'/100')
    else:
        risk_score = 0
        risky = set(re.findall(r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing|online betting|crypto casino)\b',all_text))
        if risky:
            risk_score += min(70, 25*len(risky))
            reasons.append('Risk-related commercial/adult/gambling terms detected on the source page')
        if len(parser.links) >= 120:
            risk_score += 20
            reasons.append('Unusually large number of outgoing links ('+str(len(parser.links))+')')
        elif len(parser.links) >= 60:
            risk_score += 10
            reasons.append('High number of outgoing links ('+str(len(parser.links))+')')
        anchor = (next((x['anchor'] for x in matching if x['anchor']),'') if matching else str(item.get('anchor_text') or '')).lower()
        if re.search(r'\b(cheap|buy now|casino|betting|payday|viagra|best price|loan offer)\b',anchor):
            risk_score += 15
            reasons.append('Aggressive commercial or suspicious anchor text')
        repeat_count = int(item.get('anchor_repeat_count') or 0)
        if repeat_count >= 5 and re.search(r'\b(buy|cheap|casino|betting|loan|viagra|best price)\b',anchor):
            risk_score += 15
            reasons.append('Repeated commercial anchor text used '+str(repeat_count)+' times in the uploaded file')
        if target_domain and not matching:
            risk_score += 10
            reasons.append('Expected backlink was not found on the source page; this is a link-status signal, not by itself proof of spam')
        if noindex:
            risk_score += 10
            reasons.append('Source page has a noindex directive')
        risk_score = min(100, risk_score)
    if noindex and 'Source page has a noindex directive' not in reasons:
        reasons.append('Source page has a noindex directive; this affects SEO value but is not proof of spam')
    if item.get('approval_status') == 'Suspended / disabled':
        reasons.append('The uploaded report marks this backlink or listing as suspended/disabled')
    level = 'High risk' if risk_score >= 60 else ('Review' if risk_score >= 25 else 'No clear red flag')
    reason = '; '.join(reasons) if reasons else 'No strong spam signal was detected in the returned page and link attributes. This is a screening estimate, not a third-party toxicity score.'
    base.update({'risk_level':level,'risk_score':risk_score,
                 'risk_score_type':'Uploaded provider score' if uploaded_score else 'Estimated screening score',
                 'risk_reason':reason})
    if not item.get('anchor_text') and base.get('detected_anchor'):
        base['anchor_text'] = base['detected_anchor']
    if (not item.get('link_type') or item.get('link_type')=='Not provided') and base.get('detected_link_rel'):
        base['link_type'] = base['detected_link_rel']
    return base

@app.post('/api/backlinks/verify-upload')
def verify_uploaded_backlinks(data: dict):
    fallback_target_domain = ''
    if str(data.get('target_site') or '').strip():
        try:
            fallback_target_domain = normalize_site_domain(data.get('target_site') or '')
        except ValueError as exc:
            raise HTTPException(400,'Optional target website: '+str(exc))
    rows = data.get('rows')
    if not isinstance(rows,list) or not rows: raise HTTPException(400,'No backlink rows were provided.')
    if len(rows)>60: raise HTTPException(400,'Verify a maximum of 60 source pages per batch.')
    checked=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures=[pool.submit(_verify_backlink_source,row if isinstance(row,dict) else {},fallback_target_domain) for row in rows]
        for index,future in enumerate(futures):
            try: checked.append({'index':index,**future.result(timeout=35)})
            except Exception as exc:
                checked.append({'index':index,'placement_status':'Could not verify',
                                'backlink_approval':'UNKNOWN — could not verify','source_http_status':None,
                                'verification_note':str(exc)[:180],'risk_level':'Insufficient data',
                                'risk_score':None,'risk_reason':'The source page could not be checked.'})
    return {'ok':True,'target_site':fallback_target_domain or None,'checked_count':len(checked),
            'live_count':sum(x.get('placement_status')=='Backlink found live' for x in checked),
            'missing_count':sum(x.get('placement_status')=='Target link not found' for x in checked),
            'target_missing_count':sum(x.get('placement_status')=='Target URL missing' for x in checked),
            'unavailable_count':sum(x.get('placement_status') in ('Source page unavailable','Could not verify','Not an HTML page') for x in checked),
            'rows':checked}

@app.post('/api/backlinks/analyze-upload')
async def analyze_backlink_upload(site: str = Form(''), file: UploadFile = File(...)):
    filename = (file.filename or 'backlinks').strip()[:255]
    allowed = {'.csv', '.tsv', '.txt', '.xlsx', '.docx', '.pdf'}
    if Path(filename).suffix.lower() not in allowed:
        raise HTTPException(400, 'Supported files: CSV, TSV, TXT, XLSX, DOCX and PDF.')
    raw = await file.read(10_000_001)
    if len(raw) > 10_000_000:
        raise HTTPException(413, 'The upload is too large. Maximum file size is 10 MB.')
    target_domain = ''
    if site.strip():
        try:
            target_domain = normalize_site_domain(site)
        except ValueError as exc:
            raise HTTPException(400, 'Target website: ' + str(exc))
    try:
        source_rows, headers, parser_name = _read_backlink_rows(filename, raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, 'Could not read this backlink document. Please check that it is not password-protected or damaged.')
    if not source_rows:
        raise HTTPException(400, 'No backlink rows or URLs were found in this document.')

    source_col = header_lookup(headers, [
        'Linking page', 'Linking page URL', 'Source URL', 'Source page', 'Source page URL',
        'Page referrer', 'Full referrer', 'Referrer URL', 'Referral URL', 'Referring page URL',
        'Referring page', 'Referring URL', 'Backlink URL', 'Backlink source', 'Source link',
        'From URL', 'From page', 'Referring page address', 'Linking URL',
        'Submitted Link', 'Submitted URL', 'Submitted page URL', 'Listing URL', 'Submission URL',
        'URL', 'Page URL', 'Referring domain', 'Source domain', 'Domain'
    ])
    if not source_col:
        # Some exports use an unlabelled or provider-specific column name.
        best_column = None
        best_count = 0
        for header in headers:
            count = sum(1 for row in source_rows if clean_http_url(str(row.get(header, '') or '')))
            if count > best_count:
                best_column, best_count = header, count
        if best_count:
            source_col = best_column
    if not source_col:
        raise HTTPException(400, 'Could not identify a linking-page URL column. Include a column such as “Source URL”, “Linking page” or “Referring page URL”.')

    target_col = header_lookup(headers, [
        'Target URL', 'Target page', 'Target page URL', 'Destination URL', 'Destination page URL',
        'Target', 'Target page address', 'Target URL (destination)', 'Linked page',
        'Linked URL', 'Target URL if different', 'To URL', 'To page', 'URL to',
        'Destination page', 'Link destination', 'Link target', 'URL target', 'Target site URL'
    ])
    # A submission log may omit a Target URL column. Infer a suggested target
    # only when repeated external URLs occur in other cells in the workbook.
    inferred_target_domain = ''
    if not target_col and not target_domain:
        source_hosts = {host_of(clean_http_url(str(row.get(source_col, '') or '')))
                        for row in source_rows if clean_http_url(str(row.get(source_col, '') or ''))}
        candidate_targets = Counter()
        target_url_pattern = re.compile(r"""https?://[^\s<>"']+|www\.[^\s<>"']+""", re.I)
        for row in source_rows:
            for header in headers:
                if header == source_col:
                    continue
                raw_cell = str(row.get(header, '') or '')
                for match in target_url_pattern.findall(raw_cell):
                    candidate = clean_http_url(match.rstrip('.,;:)]}'))
                    candidate_host = host_of(candidate)
                    if candidate_host and candidate_host not in source_hosts:
                        candidate_targets[candidate_host] += 1
        if candidate_targets:
            candidate_host, candidate_count = candidate_targets.most_common(1)[0]
            if candidate_count >= 2:
                inferred_target_domain = candidate_host
                target_domain = candidate_host
    target_site_source = ('Entered by user' if site.strip() else
                          ('Suggested from repeated target URLs in other workbook cells' if inferred_target_domain else 'Not provided'))

    anchor_col = header_lookup(headers, ['Anchor text', 'Anchor', 'Linking text', 'Link text'])
    spam_col = header_lookup(headers, [
        'Spam score', 'SpamScore', 'Spam risk score', 'Spam score 0-100',
        'Toxicity score', 'Toxic score', 'Toxic Score', 'Toxicity',
        'Backlink toxicity', 'Toxicity rating', 'Spam risk'
    ])
    views_col = header_lookup(headers, [
        'Page views', 'Views', 'Screen page views', 'screenPageViews', 'Referral visits',
        'Referral sessions', 'Referral traffic visits', 'Visits', 'Sessions'
    ])
    approval_col = header_lookup(headers, [
        'Approval status', 'Approval', 'Approved status', 'Approved',
        'Backlink status', 'Link status', 'Live status', 'Placement status',
        'Review status', 'Suspended status', 'State', 'Lost status', 'Status'
    ])
    link_type_col = header_lookup(headers, ['Link type', 'Follow status', 'Rel', 'Link attribute'])
    da_col = header_lookup(headers, ['Domain authority', 'DA', 'Moz DA'])
    dr_col = header_lookup(headers, ['Domain rating', 'DR', 'Ahrefs DR'])

    submission_date_col = header_lookup(headers, ['Submission date', 'Submitted date', 'Date submitted', 'Date'])
    last_submission_date = ''
    normalized = []
    for source_row in source_rows:
        date_value = str(source_row.get(submission_date_col, '') or '').strip() if submission_date_col else ''
        if date_value and date_value.lower() not in {'date', 'none', 'nan'}:
            last_submission_date = date_value[:80]
        source_url = clean_http_url(str(source_row.get(source_col, '') or ''))
        if not source_url:
            continue
        source_domain = host_of(source_url)
        if not source_domain:
            continue
        target_url = clean_http_url(str(source_row.get(target_col, '') or '')) if target_col else ''
        if not target_url and target_domain:
            target_url = 'https://' + target_domain
        if target_url and host_of(target_url) == source_domain:
            continue
        anchor = str(source_row.get(anchor_col, '') or '').strip()[:1000] if anchor_col else ''
        spam_score = _backlink_metric_number(source_row.get(spam_col, '')) if spam_col else None
        views = _backlink_metric_number(source_row.get(views_col, '')) if views_col else None
        approval_raw = str(source_row.get(approval_col, '') or '').strip() if approval_col else ''
        link_type = str(source_row.get(link_type_col, '') or '').strip()[:80] if link_type_col else ''
        da = _backlink_metric_number(source_row.get(da_col, '')) if da_col else None
        dr = _backlink_metric_number(source_row.get(dr_col, '')) if dr_col else None
        normalized.append({
            'source_url': source_url,
            'source_domain': source_domain,
            'source_page_type': _backlink_source_page_type(source_url),
            'submitted_date': last_submission_date,
            'target_url': target_url,
            'anchor_text': anchor,
            'spam_score': spam_score,
            'views': views,
            'approval_status': _backlink_approval(approval_raw) if approval_col else 'Not provided',
            'approval_source': approval_col or '',
            'link_type': link_type or 'Not provided',
            'domain_authority': da,
            'domain_rating': dr
        })
        if len(normalized) > 100000:
            raise HTTPException(413, 'The document contains more than 100,000 backlink rows. Upload a smaller report.')

    if not normalized:
        raise HTTPException(400, 'No usable backlink URLs were found. Check the source URL column and try again.')

    anchor_counts = Counter(
        re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
        for item in normalized if item['anchor_text'].strip()
    )
    risky_terms = re.compile(
        r'\b(casino|gambling|poker|sports betting|adult|porn|xxx|viagra|levitra|payday loan|essay writing)\b',
        flags=re.I
    )
    commercial_terms = re.compile(
        r'\b(buy|cheap|discount|best price|payday|casino|betting|viagra|loan offer)\b',
        flags=re.I
    )
    high_risk_count = review_count = low_risk_count = insufficient_count = approved_count = pending_count = suspended_count = removed_count = 0
    known_views = 0
    rows_with_views = 0
    analyzed = []
    for item in normalized:
        risk_score = item['spam_score']
        reasons = []
        if risk_score is not None:
            reasons.append('Source report spam/toxicity score: ' + str(risk_score))
        else:
            risk_score = 0
            combined_text = item['source_url'] + ' ' + item['anchor_text']
            terms = risky_terms.findall(combined_text)
            if terms:
                risk_score += min(70, len(terms) * 35)
                reasons.append('Potentially risky topic terms found in URL or anchor text')
            anchor_key = re.sub(r'\s+', ' ', item['anchor_text'].lower()).strip()
            if anchor_key and anchor_counts[anchor_key] >= 4 and commercial_terms.search(anchor_key):
                risk_score += 30
                reasons.append('Repeated commercial exact-match anchor text (' + str(anchor_counts[anchor_key]) + ' rows)')
            risk_score = min(100, risk_score)

        if item['spam_score'] is not None:
            if risk_score >= 50:
                risk_level = 'High risk'
                high_risk_count += 1
            elif risk_score >= 20:
                risk_level = 'Review'
                review_count += 1
            else:
                risk_level = 'No clear red flag'
                low_risk_count += 1
        elif risk_score >= 60:
            risk_level = 'High risk'
            high_risk_count += 1
        elif risk_score >= 30:
            risk_level = 'Review'
            review_count += 1
        elif not item['anchor_text']:
            risk_level = 'Insufficient data'
            insufficient_count += 1
            reasons.append('No spam score or anchor text was supplied; inspect the source page manually')
        else:
            risk_level = 'No clear red flag'
            low_risk_count += 1
            if not reasons:
                reasons.append('No obvious spam signal in the supplied URL and anchor fields; this is not proof that the link is safe')

        approval = item['approval_status']
        if str(approval).startswith('Approved'):
            approved_count += 1
        elif str(approval).startswith('Pending'):
            pending_count += 1
        elif str(approval).startswith('Suspended'):
            suspended_count += 1
        elif str(approval).startswith('Not approved'):
            removed_count += 1
        if item['views'] is not None:
            known_views += item['views']
            rows_with_views += 1
        item.update({
            'risk_level': risk_level,
            'risk_score': risk_score if (item['spam_score'] is not None or reasons) else None,
            'risk_reason': '; '.join(reasons) if reasons else 'Insufficient source information for a reliable assessment'
        })
        analyzed.append(item)

    order = {'High risk': 0, 'Review': 1, 'Insufficient data': 2, 'No clear red flag': 3}
    analyzed.sort(key=lambda item: (order.get(item['risk_level'], 4), -int(item.get('risk_score') or 0), item['source_domain']))
    return {
        'ok': True,
        'file_name': filename,
        'target_site': target_domain,
        'target_site_source': target_site_source,
        'suggested_target_site': ('https://' + inferred_target_domain + '/') if inferred_target_domain else '',
        'parser': parser_name,
        'source_rows': len(source_rows),
        'analyzed_backlinks': len(analyzed),
        'unique_source_urls': len({item['source_url'] for item in analyzed}),
        'duplicate_source_rows': max(0, len(analyzed) - len({item['source_url'] for item in analyzed})),
        'high_risk_count': high_risk_count,
        'review_count': review_count,
        'low_risk_count': low_risk_count,
        'insufficient_data_count': insufficient_count,
        'approved_count': approved_count,
        'pending_count': pending_count,
        'suspended_count': suspended_count,
        'removed_count': removed_count,
        'approval_column': approval_col or '',
        'views_column': views_col or '',
        'total_known_views': known_views if views_col else None,
        'rows_with_view_count': rows_with_views,
        'spam_score_column': spam_col or '',
        'detected_columns': {
            'source_url': source_col or '',
            'submission_date': submission_date_col or '',
            'target_url': target_col or '',
            'anchor_text': anchor_col or '',
            'spam_score': spam_col or '',
            'views_or_visits': views_col or '',
            'link_status': approval_col or '',
            'link_type': link_type_col or '',
            'domain_authority': da_col or '',
            'domain_rating': dr_col or ''
        },
        'skipped_rows': max(0, len(source_rows) - len(normalized)),
        'risk_method': 'Uploaded spam/toxicity scores when present; otherwise, after live verification, a limited check of source-page content, outgoing-link count, anchor text and noindex signals. This is an estimated screening score, not a proprietary third-party toxicity rating.',
        'limits': 'A live link does not prove publisher approval. A submitted URL may be a listing, article, form, search page or confirmation page; page type is shown separately. HTTP 403/451 or a timeout does not prove suspension. JavaScript-rendered links may not be visible to this HTML check. Page views are not available unless the file includes them or an analytics export is supplied.',
        'rows_returned': min(len(analyzed), 1000),
        'rows': analyzed[:1000]
    }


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
_OPENSCORE_EXPORT_CACHE = {}
_OPENSCORE_CACHE_TTL = 21600  # 6 hours
_OPENSCORE_EXPORT_LIMIT = 50000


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
def _validate_public_backlink_target(value: str) -> str:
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



class DuckDuckGoResultsParser(HTMLParser):
    """Read public DuckDuckGo HTML result cards without treating snippets as verified facts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capture = None
        self.capture_tag = None

    def _finish_result(self):
        if self.current and self.current.get('url'):
            self.current['title'] = ' '.join(str(self.current.get('title') or '').split()).strip()
            self.current['snippet'] = ' '.join(str(self.current.get('snippet') or '').split()).strip()
            self.results.append(self.current)
        self.current = None
        self.capture = None
        self.capture_tag = None

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result__a' in classes:
            self._finish_result()
            self.current = {'url': str(attrs.get('href') or '').strip(), 'title': '', 'snippet': '', 'type': 'organic'}
            self.capture = 'title'
            self.capture_tag = 'a'
        elif self.current is not None and tag.lower() == 'a' and 'result__snippet' in classes:
            self.capture = 'snippet'
            self.capture_tag = 'a'

    def handle_data(self, data):
        if self.current is not None and self.capture in ('title', 'snippet'):
            self.current[self.capture] += data

    def handle_endtag(self, tag):
        if self.capture_tag == tag.lower():
            self.capture = None
            self.capture_tag = None

    def close(self):
        super().close()
        self._finish_result()



class DuckDuckGoLiteResultsParser(HTMLParser):
    """Read the DuckDuckGo Lite result table (result-link anchors)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def _finish_result(self):
        if self.current:
            title = ' '.join(str(self.current.get('title') or '').split()).strip()
            href = str(self.current.get('url') or '').strip()
            if title and title.lower() != 'more info' and href:
                self.current['title'] = title
                self.results.append(self.current)
        self.current = None
        self.capturing_title = False
        self.capturing_snippet = False

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v if v is not None else '') for k, v in attrs}
        classes = set(str(attrs.get('class') or '').split())
        if tag.lower() == 'a' and 'result-link' in classes:
            self._finish_result()
            self.current = {
                'url': str(attrs.get('href') or '').strip(),
                'title': '',
                'snippet': '',
                'type': 'organic'
            }
            self.capturing_title = True
        elif tag.lower() == 'td' and 'result-snippet' in classes and self.current is not None:
            self.capturing_snippet = True

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self.capturing_title:
            self.capturing_title = False
        elif tag.lower() == 'td' and self.capturing_snippet:
            self.capturing_snippet = False

    def handle_data(self, data):
        if self.current is not None and self.capturing_title:
            self.current['title'] += data
        elif self.current is not None and self.capturing_snippet:
            self.current['snippet'] += data

    def close(self):
        super().close()
        self._finish_result()


_SEARCH_COUNTRY_CODES = {
    'India': 'in', 'United States': 'us', 'United Kingdom': 'uk',
    'Canada': 'ca', 'Australia': 'au', 'Germany': 'de',
    'Singapore': 'sg', 'United Arab Emirates': 'ae', 'Any': 'wt'
}
_DDG_REGIONS = {
    'India': 'in-en', 'United States': 'us-en', 'United Kingdom': 'uk-en',
    'Canada': 'ca-en', 'Australia': 'au-en', 'Germany': 'de-de',
    'Singapore': 'sg-en', 'United Arab Emirates': 'wt-wt', 'Any': 'wt-wt'
}


def _normalize_search_result_url(value: str) -> str:
    raw = str(value or '').strip()
    if not raw:
        return ''
    candidate = urljoin('https://duckduckgo.com/', raw)
    parsed = urlparse(candidate)
    host = (parsed.hostname or '').lower().rstrip('.')
    if host.endswith('duckduckgo.com') and parsed.path.startswith('/l/'):
        redirected = parse_qs(parsed.query).get('uddg', [])
        if redirected:
            candidate = redirected[0]
            parsed = urlparse(candidate)
            host = (parsed.hostname or '').lower().rstrip('.')
    if parsed.scheme not in ('http', 'https') or not host:
        return ''
    if host == 'duckduckgo.com' or host.endswith('.duckduckgo.com'):
        return ''
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost'):
        return ''
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return ''
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9.-]+', host) or '.' not in host:
            return ''
    return parsed._replace(fragment='').geturl()


def _results_from_parser(parsed_items, limit: int = 10):
    results, seen = [], set()
    for item in parsed_items:
        url = _normalize_search_result_url(item.get('url'))
        if not url or url in seen:
            continue
        seen.add(url)
        parsed = urlparse(url)
        results.append({
            'title': str(item.get('title') or parsed.hostname or 'Website')[:300],
            'url': url,
            'description': str(item.get('snippet') or '')[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _duckduckgo_search(query: str, country: str, limit: int = 10):
    """Try both public DuckDuckGo HTML formats; challenged pages are not reported as empty results."""
    region = _DDG_REGIONS.get(country, 'wt-wt')
    user_agent = (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    )
    # First try the regular static HTML endpoint.
    html_request = Request(
        'https://html.duckduckgo.com/html/?' + urlencode({'q': str(query or '')[:700], 'kl': region}),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9'
        }
    )
    try:
        with urlopen(html_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoResultsParser()
        parser.feed(raw)
        parser.close()
        results = _results_from_parser(parser.results, limit)
        if results:
            return results
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        pass

    # Then try the Lite endpoint, which uses a simpler result-link table.
    lite_request = Request(
        'https://lite.duckduckgo.com/lite/',
        data=urlencode({'q': str(query or '')[:700], 'kl': region}).encode('utf-8'),
        headers={
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/x-www-form-urlencoded'
        },
        method='POST'
    )
    try:
        with urlopen(lite_request, timeout=14) as response:
            raw = response.read(2_000_000).decode('utf-8', 'replace')
        parser = DuckDuckGoLiteResultsParser()
        parser.feed(raw)
        parser.close()
        return _results_from_parser(parser.results, limit)
    except (HTTPError, URLError, TimeoutError, socket.timeout):
        return []


def _bing_rss_search(query: str, limit: int = 10):
    """Public Bing RSS feed fallback; no paid Bing Search API is used."""
    request = Request(
        'https://www.bing.com/search?' + urlencode({'format': 'rss', 'q': str(query or '')[:700]}),
        headers={
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8'
        }
    )
    try:
        with urlopen(request, timeout=14) as response:
            raw = response.read(2_000_000)
        root = ET.fromstring(raw)
    except (HTTPError, URLError, TimeoutError, socket.timeout, ET.ParseError):
        return []
    results = []
    for item in root.findall('.//item'):
        title = item.findtext('title') or ''
        link = item.findtext('link') or ''
        description = item.findtext('description') or ''
        url = _normalize_search_result_url(link)
        if not url:
            continue
        results.append({
            'title': str(title)[:300],
            'url': url,
            'description': str(description)[:1200],
            'type': 'organic'
        })
        if len(results) >= max(1, min(limit, 10)):
            break
    return results


def _search_organic_web(query: str, country: str = 'India', limit: int = 10):
    """Use an optional SerpApi key first; otherwise use free keyless public search."""
    api_key = (os.environ.get('SERPAPI_API_KEY') or '').strip()
    serp_error = None
    if api_key:
        params = {
            'engine': 'google', 'q': str(query or '')[:700], 'api_key': api_key,
            'gl': _SEARCH_COUNTRY_CODES.get(country, 'in'), 'hl': 'en',
            'num': max(1, min(limit, 10))
        }
        request = Request(
            'https://serpapi.com/search.json?' + urlencode(params),
            headers={'Accept': 'application/json', 'User-Agent': 'SEO-Master-Pro/1.0'}
        )
        try:
            with urlopen(request, timeout=18) as response:
                payload = json.loads(response.read(3_000_000).decode('utf-8'))
            if isinstance(payload, dict) and payload.get('error'):
                serp_error = 'Optional SerpApi returned an error; switched to free public search.'
            else:
                results, seen = [], set()
                for item in (payload.get('organic_results') or []):
                    if not isinstance(item, dict):
                        continue
                    url = _normalize_search_result_url(item.get('link'))
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    results.append({
                        'title': str(item.get('title') or urlparse(url).hostname or 'Website')[:300],
                        'url': url,
                        'description': str(item.get('snippet') or '')[:1200],
                        'type': 'organic'
                    })
                    if len(results) >= max(1, min(limit, 10)):
                        break
                if results:
                    return results, 'SerpApi Google Search', 'SerpApi usage depends on the plan attached to the API key. No DataForSEO request is made.'
                serp_error = 'Optional SerpApi returned no organic results; switched to free public search.'
        except (HTTPError, URLError, TimeoutError, socket.timeout, json.JSONDecodeError, UnicodeDecodeError):
            serp_error = 'Optional SerpApi could not be reached; switched to free public search.'

    results = _duckduckgo_search(query, country, limit)
    if results:
        note = 'Free public DuckDuckGo HTML/Lite search. Results are best-effort and subject to provider availability. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'DuckDuckGo HTML/Lite search (free)', note

    results = _bing_rss_search(query, limit)
    if results:
        note = 'Free public Bing RSS search fallback. This is not a paid Bing Search API. No DataForSEO request is made.'
        if serp_error:
            note = serp_error + ' ' + note
        return results, 'Bing public RSS search (free)', note

    detail = 'DuckDuckGo HTML, DuckDuckGo Lite and Bing public RSS returned no usable search results. Please retry later.'
    if serp_error:
        detail = serp_error + ' ' + detail
    raise HTTPException(502, detail)


# Free-first web prospect discovery uses DuckDuckGo by default; SerpApi is optional.


# Free-first public web prospect discovery is rate-limited to prevent abuse.
_LINK_PROSPECT_SEARCH_CALLS = []
_LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR = 20
_LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY = 300
_LINK_PROSPECT_SEARCH_TYPES = {
    'all': ('Other', 'relevant websites resources directories guest contribution opportunities'),
    'guest': ('Guest post', 'write for us guest post contributor guidelines editorial contribution'),
    'resource': ('Resource page', 'recommended resources useful links resource page'),
    'directory': ('Business listing', 'relevant business directory submit a listing'),
    'association': ('Industry association', 'professional association member directory'),
    'partner': ('Partner / supplier', 'partner directory industry partners suppliers'),
    'community': ('Community resource', 'community resources useful industry websites'),
    'roundup': ('Expert roundup', 'expert roundup contributor industry experts')
}

def _check_link_prospect_search_limit(request):
    now = datetime.now(timezone.utc)
    current = now.timestamp()
    hour_ago = current - 3600
    day_key = now.date().isoformat()
    global _LINK_PROSPECT_SEARCH_CALLS
    _LINK_PROSPECT_SEARCH_CALLS = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ts'] > current - 86400
    ]
    ip = (request.headers.get('x-forwarded-for') or '').split(',')[0].strip()
    if not ip and request.client:
        ip = request.client.host
    ip = ip or 'unknown'
    recent_ip = [
        item for item in _LINK_PROSPECT_SEARCH_CALLS
        if item['ip'] == ip and item['ts'] > hour_ago
    ]
    if len(recent_ip) >= _LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR:
        raise HTTPException(429, 'This connection has used its 20 prospect searches for the last 60 minutes. Please retry after the hourly window resets.')
    today_count = sum(
        1 for item in _LINK_PROSPECT_SEARCH_CALLS
        if datetime.fromtimestamp(item['ts'], timezone.utc).date().isoformat() == day_key
    )
    if today_count >= _LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY:
        raise HTTPException(429, 'The shared prospect-search allowance of 300 requests for today has been reached. It resets at 00:00 UTC.')
    _LINK_PROSPECT_SEARCH_CALLS.append({'ts': current, 'ip': ip})


_DIRECT_BACKLINK_CATEGORIES = {
    'all': ('All backlink submission opportunities', '("PDF submission" OR "image submission" OR "social bookmarking" OR "business directory" OR "article submission" OR "write for us" OR "resource page")'),
    'pdf': ('PDF and document sharing platforms', '("PDF submission site" OR "submit PDF" OR "upload PDF" OR "document sharing site" OR "share documents online")'),
    'image': ('Image and infographic submission platforms', '("image submission site" OR "submit an image" OR "photo sharing site" OR "infographic submission" OR "submit infographic")'),
    'bookmark': ('Social bookmarking platforms', '("social bookmarking site" OR "submit a bookmark" OR "share a link" OR "save website")'),
    'directory': ('Business and website directories', '("submit website to directory" OR "business directory submit listing" OR "add business listing" OR "free website directory")'),
    'article': ('Article submission and publishing platforms', '("article submission site" OR "submit an article" OR "article directory" OR "publish an article" OR "contribute an article")'),
    'guest': ('Guest articles and editorial contributions', '("write for us" OR "guest post" OR "submit an article" OR "contributor guidelines")'),
    'resource': ('Resource pages', '("recommended resources" OR "useful links" OR "resource page")'),
    'profile': ('Professional and member profiles', '("professional profile" OR "member directory" OR "organization directory")'),
    'community': ('Relevant communities and forums', '("industry community" OR "professional forum" OR "community resources")'),
    'association': ('Industry associations', '("industry association" OR "professional association" OR "member directory")'),
    'partner': ('Partner and supplier directories', '("partner directory" OR "become a partner" OR "supplier directory")'),
    'roundup': ('Expert roundups and contributor pages', '("expert roundup" OR "industry experts" OR "expert contributors")')
}

def _backlink_topic_from_url(website_url, domain):
    """Infer the site topic from its title and H1s; fall back to its domain."""
    try:
        req = Request(website_url, headers={
            'User-Agent': 'SEO-Master-Pro-Prospector/1.0 (+website-topic detection)',
            'Accept': 'text/html,application/xhtml+xml'
        })
        try:
            response = SAFE_OPENER.open(req, timeout=7)
        except HTTPError as exc:
            response = exc
        with response:
            if 'html' not in response.headers.get('Content-Type', '').lower():
                return domain.replace('.', ' ')
            raw = response.read(400000)
        parser = PageParser()
        parser.feed(raw.decode('utf-8', 'replace'))
        parser.close()
        title = ' '.join(' '.join(parser.title_parts).split()).strip()
        h1s = [' '.join(item.split()) for item in parser.headings[1][:2]]
        description = str(parser.meta.get('description') or '').strip()
        topic = re.sub(r'\s+', ' ', ' '.join([title] + h1s + ([description] if description else []))).strip()
        if topic:
            return topic[:240]
    except Exception:
        pass
    return domain.replace('.', ' ')



def _openpagescore_rows(payload):
    """Extract row arrays from documented or wrapped OpenPageScore JSON responses."""
    if not isinstance(payload, dict):
        return []
    for key in ('items', 'results', 'links', 'domains', 'data', 'rows', 'referring_domains'):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            return candidate
        if isinstance(candidate, dict):
            nested = _openpagescore_rows(candidate)
            if nested:
                return nested
    return []


def _normalize_openpagescore_link_rows(payload):
    """Normalize an OpenPageScore link export into unique referring-domain rows."""
    source_rows = payload if isinstance(payload, list) else _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if isinstance(item, str):
            domain = item.strip().lower().rstrip('.')
            item = {}
        elif isinstance(item, dict):
            domain = str(
                item.get('domain') or item.get('referring_domain') or
                item.get('linking_domain') or item.get('source_domain') or
                item.get('host') or ''
            ).strip().lower().rstrip('.')
        else:
            continue
        if not domain or domain in seen:
            continue
        seen.add(domain)
        rows.append({
            'domain': domain,
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen') or item.get('release')
        })
    return rows


def _openpagescore_export_links(domain: str):
    """Load and cache up to 50,000 referring domains from OpenPageScore's export."""
    now = datetime.now(timezone.utc).timestamp()
    cached = _OPENSCORE_EXPORT_CACHE.get(domain)
    if cached and now - cached['cached_at'] < _OPENSCORE_CACHE_TTL:
        return cached['data']

    url = 'https://openpagescore.com/export/links?' + urlencode({
        'domain': domain,
        'direction': 'in',
        'format': 'json',
        'limit': _OPENSCORE_EXPORT_LIMIT
    })
    req = Request(url, headers={
        'User-Agent': 'SEO-Master-Pro/1.2 (backlink export; source attribution: OpenPageScore)',
        'Accept': 'application/json'
    })
    try:
        with urlopen(req, timeout=45) as response:
            raw = response.read(25_000_000)
        payload = json.loads(raw.decode('utf-8-sig'))
    except HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(404, 'This domain was not found in the latest OpenPageScore/Common Crawl link releases.')
        if exc.code == 429:
            raise HTTPException(429, 'The free backlink data source is rate-limited. Please wait and try again.')
        raise HTTPException(502, f'OpenPageScore link export returned HTTP {exc.code}.')
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach the OpenPageScore link export. Please try again.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'The OpenPageScore link export returned unreadable JSON.')
    if not isinstance(payload, (dict, list)):
        raise HTTPException(502, 'The OpenPageScore link export returned an unexpected response.')

    rows = _normalize_openpagescore_link_rows(payload)
    if not rows and payload:
        raise HTTPException(502, 'The OpenPageScore export contained no recognizable referring-domain rows.')
    data = {
        'referring_domains': rows,
        'data_release': payload.get('release') or payload.get('data_release') if isinstance(payload, dict) else None,
        'provider_total': payload.get('total') if isinstance(payload, dict) else None,
        'export_limit': _OPENSCORE_EXPORT_LIMIT
    }
    _OPENSCORE_EXPORT_CACHE[domain] = {'cached_at': now, 'data': data}
    return data



@app.get('/api/backlink-finder')
def backlink_finder(url: str, request: FastAPIRequest, mode: str = 'existing',
                    competitors: str = '', limit: int = 100, offset: int = 0):
    """Find actual referring domains or competitor link-gap domains from OpenPageScore."""
    if mode not in {'existing', 'gap'}:
        raise HTTPException(400, 'Choose existing backlinks or competitor link gap.')
    try:
        target = _validate_public_backlink_target(url)
        target_domain = normalize_site_domain(target)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_public_backlink_rate_limit(request)
    limit = max(1, min(int(limit or 100), 1000))
    offset = max(0, min(int(offset or 0), _OPENSCORE_EXPORT_LIMIT))

    if mode == 'existing':
        # Keep the established metadata/count lookup and load the larger export
        # separately; the export cache prevents each "Generate more" click from
        # repeating the provider download.
        data = public_backlink_lookup(url=target_domain, limit=1000)
        export_data = _openpagescore_export_links(target_domain)
        all_rows = export_data['referring_domains']
        page_rows = all_rows[offset:offset + limit]
        total_count = data.get('referring_domains_total') or export_data.get('provider_total') or len(all_rows)
        try:
            total_count = int(total_count)
        except (TypeError, ValueError):
            total_count = len(all_rows)
        next_offset = offset + len(page_rows)
        has_more = next_offset < len(all_rows)
        return {
            'ok': True,
            'mode': 'existing',
            'target_domain': target_domain,
            'provider': 'OpenPageScore / Common Crawl',
            'data_release': data.get('data_release') or export_data.get('data_release'),
            'total_referring_domains': total_count,
            'total_exported_rows': len(all_rows),
            'referring_domains': page_rows,
            'offset': offset,
            'limit': limit,
            'next_offset': next_offset if has_more else None,
            'has_more': has_more,
            'export_limit': export_data.get('export_limit', _OPENSCORE_EXPORT_LIMIT),
            'export_capped': bool(len(all_rows) >= _OPENSCORE_EXPORT_LIMIT and total_count and total_count > len(all_rows)),
            'scope': 'Domain-level inbound links seen across the last four quarterly releases (about 12 months).',
            'page_level_urls_available': False,
            'notice': (
                'These are actual referring domains in the public Common Crawl link graph. '
                'This free dataset gives domains, not the exact source-page URLs or anchor text, '
                'and it is a sample of the web rather than a complete commercial backlink index. '
                'Generate more loads the next batch of recorded referring domains; it does not create or publish new links.'
            ),
            'source_url': 'https://openpagescore.com/api'
        }

    raw_competitors = [item.strip() for item in re.split(r'[,;\n]+', str(competitors or '')) if item.strip()]
    if not raw_competitors:
        raise HTTPException(400, 'Enter at least one competitor domain for link-gap discovery.')
    if len(raw_competitors) > 10:
        raise HTTPException(400, 'Enter no more than 10 competitor domains.')
    competitor_domains = []
    for raw in raw_competitors:
        try:
            candidate = normalize_site_domain(raw)
        except ValueError:
            raise HTTPException(400, f'Invalid competitor domain: {raw}')
        if candidate == target_domain or candidate in competitor_domains:
            continue
        competitor_domains.append(candidate)
    if not competitor_domains:
        raise HTTPException(400, 'Enter a competitor domain different from your own website.')

    payload = _openpagescore_get('linkgap', {
        'domain': target_domain,
        'competitor': ','.join(competitor_domains),
        'limit': limit
    })
    source_rows = _openpagescore_rows(payload)
    rows, seen = [], set()
    for item in source_rows:
        if not isinstance(item, dict):
            continue
        domain = str(item.get('domain') or item.get('referring_domain') or '').strip().lower().rstrip('.')
        if not domain or domain == target_domain or domain in seen:
            continue
        seen.add(domain)
        links_to = item.get('links_to') or item.get('competitors') or []
        if isinstance(links_to, str):
            links_to = [links_to]
        rows.append({
            'domain': domain,
            'count': item.get('count') if item.get('count') is not None else len(links_to),
            'links_to': links_to if isinstance(links_to, list) else [],
            'openpage_score': item.get('openpage_score') or item.get('openpagescore'),
            'pagerank_score': item.get('pagerank_score'),
            'crawl_priority': item.get('crawl_priority'),
            'last_seen': item.get('last_seen')
        })
        if len(rows) >= limit:
            break
    total = payload.get('total') if isinstance(payload, dict) else None
    if total is None:
        total = len(rows)
    return {
        'ok': True,
        'mode': 'gap',
        'target_domain': target_domain,
        'competitors': competitor_domains,
        'provider': 'OpenPageScore / Common Crawl',
        'data_release': payload.get('release') if isinstance(payload, dict) else None,
        'total_results': total,
        'results': rows,
        'skipped_competitors': payload.get('skipped', []) if isinstance(payload, dict) else [],
        'notice': (
            'These domains already link to one or more selected competitors but were not found '
            'linking to your domain in this public graph. They are relevant outreach prospects, '
            'not guaranteed placements. The source provides referring domains, not the exact '
            'referring-page URLs or anchor text.'
        ),
        'source_url': 'https://openpagescore.com/api'
    }


@app.get('/api/backlink-prospects/direct')
def direct_backlink_prospects(url: str, category: str, country: str,
                              request: FastAPIRequest, topic: str = ''):
    if category not in _DIRECT_BACKLINK_CATEGORIES:
        raise HTTPException(400, 'Choose a valid backlink type.')
    allowed_countries = {
        'India', 'United States', 'United Kingdom', 'Canada',
        'Australia', 'Germany', 'Singapore', 'United Arab Emirates', 'Any'
    }
    if country not in allowed_countries:
        raise HTTPException(400, 'Choose a supported target country.')
    try:
        website_url, target_domain = _link_campaign_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_link_prospect_search_limit(request)
    detected_topic = str(topic or '').strip()[:180]
    if not detected_topic:
        detected_topic = _backlink_topic_from_url(website_url, target_domain)
    opportunity_type, search_operators = _DIRECT_BACKLINK_CATEGORIES[category]
    # Avoid quoting a long title/description as one exact phrase: keep a concise,
    # topic-relevant seed so the submission-site searches can return candidates.
    topic_tokens = re.findall(r'[A-Za-z0-9][A-Za-z0-9+.#-]*', detected_topic)
    topic_query = ' '.join(topic_tokens[:6]) or target_domain.replace('.', ' ')
    market = '' if country == 'Any' else country
    keyword = (topic_query + ' ' + search_operators + ' ' + market + ' -site:' + target_domain).strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    prospects, seen_domains = [], set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain) or domain in seen_domains:
            continue
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': parsed._replace(fragment='').geturl(),
            'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'backlink_type': opportunity_type,
            'source': provider,
            'placement_verified': False
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'target_website': website_url, 'target_domain': target_domain,
        'topic_detected': detected_topic, 'category': category,
        'backlink_type': opportunity_type, 'country': country, 'query': keyword,
        'google_search_url': 'https://www.google.com/search?q=' + quote(keyword, safe=''),
        'google_images_url': ('https://www.google.com/search?tbm=isch&q=' + quote(keyword, safe='')) if category == 'image' else None,
        'provider': provider,
        'google_api_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
        'provider_cost_usd': 0.0 if provider.startswith(('DuckDuckGo', 'Bing public RSS')) else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are websites discovered in public web search. They are potential submission platforms, not confirmed backlink placements or published backlinks. Check whether each site accepts your content type, permits an external link, and is relevant before submitting. Google links open the same search query directly in Google.'
    }


@app.get('/api/backlink-prospects/search')
def search_backlink_prospects(campaign_id: int, category: str = 'all',
                              request: FastAPIRequest = None):
    if category not in _LINK_PROSPECT_SEARCH_TYPES:
        raise HTTPException(400, 'Choose a valid backlink opportunity type.')
    c = db()
    campaign = c.execute(
        'SELECT * FROM backlink_campaigns WHERE id=?', (campaign_id,)
    ).fetchone()
    c.close()
    if not campaign:
        raise HTTPException(404, 'Campaign not found.')
    if request is not None:
        _check_link_prospect_search_limit(request)
    opportunity_type, terms = _LINK_PROSPECT_SEARCH_TYPES[category]
    niche = str(campaign['niche'] or campaign['site_domain']).strip()
    country = str(campaign['country'] or 'India').strip()
    if country.lower() == 'any':
        country = 'India'
    keyword = (f'"{niche}" {terms} {country}').strip()[:700]
    organic_items, provider, provider_note = _search_organic_web(keyword, country, 10)
    target_domain = str(campaign['site_domain'] or '').lower()
    prospects, seen_urls, seen_domains = [], set(), set()
    for item in organic_items:
        candidate = str(item.get('url') or '').strip() if isinstance(item, dict) else ''
        parsed = urlparse(candidate)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        domain = parsed.hostname.lower().rstrip('.')
        if domain == target_domain or domain.endswith('.' + target_domain):
            continue
        normalized_url = parsed._replace(fragment='').geturl()
        if normalized_url in seen_urls or domain in seen_domains:
            continue
        seen_urls.add(normalized_url)
        seen_domains.add(domain)
        prospects.append({
            'title': str(item.get('title') or domain)[:300],
            'url': normalized_url, 'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'opportunity_type': opportunity_type,
            'status': 'Prospect — review submission rules'
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True, 'campaign_id': campaign_id,
        'target_website': campaign['website_url'], 'category': category,
        'opportunity_type': opportunity_type, 'country': country, 'query': keyword,
        'provider': provider,
        'provider_cost_usd': 0.0 if provider.startswith('DuckDuckGo') else None,
        'provider_cost_note': provider_note,
        'results_count': len(prospects), 'results': prospects,
        'notice': 'These are relevant public web search results to review, not verified backlink placements. Check each website’s editorial and submission rules before outreach. No link is published automatically.'
    }



@app.get('/api/providers/status')
def provider_status():
    return {
        'ok': True,
        'keyword_suggestions': {
            'provider': 'Google Autocomplete',
            'available': True,
            'note': 'Phrase ideas only; not search-volume, CPC or difficulty metrics.'
        },
        'web_search': {
            'default_provider': 'DuckDuckGo HTML/Lite public search (free)',
            'fallback_provider': 'Bing public RSS search (free)',
            'optional_provider': 'SerpApi Google Search',
            'serpapi_configured': bool((os.environ.get('SERPAPI_API_KEY') or '').strip()),
            'note': 'SerpApi usage is controlled by the plan attached to the owner-provided key.'
        },
        'backlinks': {
            'public_provider': 'OpenPageScore / Common Crawl',
            'verified_site_provider': 'Bing Webmaster Tools API',
            'note': 'Free link graph and verified-site data do not equal a complete commercial live backlink index.'
        },
        'dataforseo_enabled': False,
        'paid_data_requests_enabled': False
    }


# Lightweight in-memory guardrails for the public free backlink lookup endpoint.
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
def free_backlink_lookup(url: str, request: FastAPIRequest):
    """Free public backlink overview. DataForSEO is deliberately not called."""
    _check_public_backlink_rate_limit(request)
    try:
        target = _validate_public_backlink_target(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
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
            'Free OpenPageScore/Common Crawl data. Referring-domain figures are based on a quarterly '
            'domain-level graph and are not individual backlink or referring-page totals. '
            'No DataForSEO paid request was sent.'
        ),
        'count_definition': free.get('count_definition'),
        'note': free.get('note')
    }
