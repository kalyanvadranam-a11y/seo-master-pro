from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request as FastAPIRequest
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
from urllib.parse import quote, urlparse, urlencode, urljoin
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from html.parser import HTMLParser
import base64, json, sqlite3, re, ssl, socket, ipaddress, concurrent.futures, os, csv, io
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
            if name in ('description', 'robots', 'googlebot', 'viewport'):
                self.meta[name] = str(a.get('content') or '').strip()
                self.meta_counts[name] = self.meta_counts.get(name, 0) + 1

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

def _safe_read_url(url, max_bytes=500000, accept='*/*'):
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
            response = SAFE_OPENER.open(req, timeout=8)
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


def fetch(url):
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
    for href in parser.link_hrefs:
        target = urlparse(urljoin(final, href))
        if target.scheme in ('http', 'https') and target.hostname:
            if target.hostname.lower() == final_host:
                internal_links += 1
            else:
                external_links += 1

    viewport = parser.meta.get('viewport', '')
    viewport_mobile = bool(re.search(r'width\s*=\s*device-width', viewport, flags=re.I))
    lang = str(parser.html_attrs.get('lang') or '').strip()
    title_length = len(title)
    desc_length = len(desc)

    checks = []
    def add_check(name, passed, weight, evidence, advice, category):
        passed = bool(passed)
        checks.append({
            'name': name,
            'status': 'pass' if passed else 'warning',
            'passed': passed,
            'points': weight if passed else 0,
            'max_points': weight,
            'evidence': str(evidence),
            'advice': advice if not passed else '',
            'category': category
        })

    # Internal weights form a technical checklist only; these are not Google
    # ranking factors, ranking probabilities, or indexation guarantees.
    add_check('HTTP response', 200 <= int(status) < 300, 15,
        f'HTTP {status}', 'Make sure the page returns a successful 2xx response to visitors and crawlers.', 'Crawlability')
    add_check('Indexing directive', not noindex, 20,
        ('No noindex directive found in returned HTML or X-Robots-Tag.' if not noindex else 'A noindex directive was found in robots meta or X-Robots-Tag.'),
        'Remove noindex only if this page is intended to appear in search results. Also check robots.txt and Search Console.', 'Indexability')
    add_check('HTML title element', bool(title), 15,
        (f'Title element found ({title_length} characters): {title}' if title else 'No non-empty title element was found.'),
        'Add a unique, concise title that accurately describes the page. Google may use other page signals when generating a title link.', 'Search appearance')
    add_check('Primary H1 heading', len(h1) >= 1, 10,
        (f'{len(h1)} H1 heading(s) found: ' + ' | '.join(h1[:3])) if h1 else 'No H1 heading text was found in returned HTML.',
        'Add a clear, visible main heading that describes the page. Multiple H1 elements are reported separately; they are not automatically treated as an SEO error.', 'Content structure')
    add_check('HTTPS', urlparse(final).scheme.lower() == 'https', 10,
        f'Final URL: {final}', 'Use HTTPS for the public version of the page and redirect HTTP to HTTPS where appropriate.', 'Security')
    add_check('Mobile viewport', viewport_mobile, 10,
        (f'Viewport meta: {viewport}' if viewport else 'No viewport meta tag was found.'),
        'Add a viewport meta tag such as width=device-width, initial-scale=1 so the page can size correctly on mobile devices.', 'Mobile')
    add_check('HTML language', bool(lang), 5,
        (f'<html lang="{lang}">' if lang else 'The root html element has no lang attribute.'),
        'Set the correct language code on the root html element, for example lang="en" or lang="te".', 'Accessibility')
    add_check('Image alt attributes', parser.images_missing_alt == 0, 10,
        f'{parser.images} image(s) found; {parser.images_missing_alt} without an alt attribute; {parser.images_empty_alt} with an empty alt attribute.',
        'Add descriptive alt text to informative images. Keep alt="" for decorative images; an empty alt is not automatically an error.', 'Accessibility')
    add_check('Meta description', bool(desc), 5,
        (f'Meta description found ({desc_length} characters): {desc}' if desc else 'No meta description was found.'),
        'Consider adding a unique, accurate summary. Google may use page text instead; a meta description does not guarantee the search-result snippet.', 'Search appearance')
    score = sum(x['points'] for x in checks)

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

    robots_result, sitemap_results = _robots_sitemap_info(final)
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
        'score': score, 'score_label': 'Technical checklist score',
        'score_note': 'A weighted checklist of observable HTML and response signals. It is not a Google score, ranking factor, indexing guarantee, or ranking prediction.',
        'checks': checks, 'observations': observations,
        'title': title, 'title_length': title_length, 'title_count': parser.title_count,
        'description': desc, 'description_length': desc_length,
        'h1': h1, 'h2': h2[:50], 'h3': h3[:50],
        'word_count': len(words),
        'images': parser.images, 'images_missing_alt': parser.images_missing_alt,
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


def _dataforseo_http_error_detail(exc: HTTPError, endpoint: str) -> str:
    """Summarize provider errors without exposing Authorization or request secrets."""
    try:
        raw = exc.read(20000).decode('utf-8', errors='replace').strip()
    except Exception:
        raw = ''
    provider_code = None
    provider_message = ''
    try:
        body = json.loads(raw) if raw else {}
        if isinstance(body, dict):
            provider_code = body.get('status_code')
            provider_message = str(body.get('status_message') or body.get('message') or body.get('error') or '')
    except Exception:
        pass
    parts = [f'DataForSEO endpoint {endpoint} returned HTTP {exc.code}.']
    if provider_code is not None:
        parts.append(f'Provider status {provider_code}.')
    if provider_message:
        parts.append(provider_message[:350])
    elif exc.code == 401:
        parts.append('The provider returned HTTP 401 Unauthorized. Confirm the API login and API password.')
    elif exc.code == 403:
        parts.append('The provider returned HTTP 403 Forbidden. The separate free account-authentication test may pass; this response does not by itself prove that the API login/password are wrong. Check DataForSEO API Access/IP restrictions and the provider Errors page.')
    elif exc.code == 402:
        parts.append('The provider returned HTTP 402 Payment Required. Check balance and API spending limits.')
    elif raw and not raw.lstrip().startswith('<'):
        parts.append(raw[:250])
    else:
        parts.append('The provider returned a non-JSON gateway response. Check DataForSEO Errors/Usage for the request.')
    return ' '.join(parts)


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
            'User-Agent': 'SEO-Master-Pro/1.5'
        },
        method='POST'
    )
    try:
        with urlopen(req, timeout=30) as response:
            response_data = json.loads(response.read(4_000_000).decode('utf-8'))
    except HTTPError as exc:
        status = 402 if exc.code == 402 else 502
        raise HTTPException(status, _dataforseo_http_error_detail(exc, endpoint))
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, f'Could not reach DataForSEO endpoint {endpoint}. Try again shortly.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, f'DataForSEO endpoint {endpoint} returned an unreadable response.')
    if not isinstance(response_data, dict):
        raise HTTPException(502, 'DataForSEO returned an unexpected response.')
    if response_data.get('status_code') != 20000:
        code = response_data.get('status_code')
        message = str(response_data.get('status_message') or 'DataForSEO request failed.')[:400]
        raise HTTPException(502, f'DataForSEO status {code} for {endpoint}: {message}')
    tasks = response_data.get('tasks') or []
    if not tasks:
        raise HTTPException(502, f'DataForSEO returned no task result for {endpoint}.')
    task = tasks[0]
    if task.get('status_code') != 20000:
        code = task.get('status_code')
        message = str(task.get('status_message') or 'DataForSEO task failed.')[:400]
        raise HTTPException(502, f'DataForSEO task status {code} for {endpoint}: {message}')
    results = task.get('result') or []
    result = results[0] if results and isinstance(results[0], dict) else {}
    try:
        cost = float(task.get('cost') or 0)
    except (TypeError, ValueError):
        cost = 0.0
    return result, cost



# Live prospect discovery uses the existing DataForSEO credentials and is rate-limited
# because each Google SERP lookup may incur a provider charge.
_LINK_PROSPECT_SEARCH_CALLS = []
_LINK_PROSPECT_SEARCH_PER_IP_PER_HOUR = 3
_LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY = 20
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
        raise HTTPException(429, 'Prospect search limit reached for this connection. Try again in an hour.')
    today_count = sum(
        1 for item in _LINK_PROSPECT_SEARCH_CALLS
        if datetime.fromtimestamp(item['ts'], timezone.utc).date().isoformat() == day_key
    )
    if today_count >= _LINK_PROSPECT_SEARCH_GLOBAL_PER_DAY:
        raise HTTPException(429, 'The shared daily prospect-search limit has been reached.')
    _LINK_PROSPECT_SEARCH_CALLS.append({'ts': current, 'ip': ip})


_DIRECT_BACKLINK_CATEGORIES = {
    'all': ('Relevant link opportunities', '("guest post" OR "resource page" OR "business directory" OR "partner directory")'),
    'guest': ('Guest articles and editorial contributions', '("write for us" OR "guest post" OR "submit an article" OR "contributor guidelines")'),
    'resource': ('Resource pages', '("recommended resources" OR "useful links" OR "resource page")'),
    'directory': ('Business and industry directories', '("business directory" OR "submit a listing" OR "add your company")'),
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

def _ensure_dataforseo_api_ready():
    """Block paid SERP/backlink requests until the free provider Sandbox accepts this account."""
    result = dataforseo_connection_test()
    if result.get('ok'):
        return
    auth = result.get('authentication') or {}
    checks = result.get('sandbox_checks') or []
    failures = [
        str(item.get('message') or item.get('name') or 'Sandbox check failed')
        for item in checks if not item.get('ok')
    ]
    if auth.get('ok') and failures:
        detail = 'DataForSEO accepted the API login/password, but has not approved this account for API use yet. ' + ' '.join(failures[:2])
        detail += ' No paid search or backlink request was sent, and this preflight costs $0.'
    else:
        detail = str(auth.get('message') or result.get('message') or 'DataForSEO account verification is not complete.')
        detail += ' No paid search or backlink request was sent, and this preflight costs $0.'
    raise HTTPException(503, detail)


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

    login = (os.environ.get('DATAFORSEO_LOGIN') or '').strip()
    password = (os.environ.get('DATAFORSEO_PASSWORD') or '').strip()
    if not login or not password:
        raise HTTPException(
            503,
            'Live backlink website discovery is not connected. Add DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD in Render → seo-master-pro → Environment, then redeploy. Each live Google search may incur a provider charge.'
        )

    detected_topic = str(topic or '').strip()[:180]
    if not detected_topic:
        detected_topic = _backlink_topic_from_url(website_url, target_domain)
    opportunity_type, search_operators = _DIRECT_BACKLINK_CATEGORIES[category]
    market = '' if country == 'Any' else country
    keyword = ('"' + detected_topic + '" ' + search_operators + ' ' + market).strip()[:700]

    _ensure_dataforseo_api_ready()

    search_result, provider_cost = _dataforseo_request(
        '/v3/serp/google/organic/live/advanced',
        [{
            'keyword': keyword,
            'location_name': 'India' if country == 'Any' else country,
            'language_code': 'en',
            'depth': 10
        }]
    )
    organic_items = search_result.get('items') or []
    if not isinstance(organic_items, list):
        organic_items = []

    prospects, seen_domains = [], set()
    for item in organic_items:
        if not isinstance(item, dict) or item.get('type') != 'organic':
            continue
        candidate = str(item.get('url') or '').strip()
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
            'source': 'Google organic search result',
            'placement_verified': False
        })
        if len(prospects) >= 10:
            break

    return {
        'ok': True,
        'target_website': website_url,
        'target_domain': target_domain,
        'topic_detected': detected_topic,
        'category': category,
        'backlink_type': opportunity_type,
        'country': country,
        'query': keyword,
        'provider': 'DataForSEO Google Organic SERP',
        'provider_cost_usd': round(float(provider_cost or 0), 6),
        'results_count': len(prospects),
        'results': prospects,
        'notice': 'These are websites discovered in relevant Google searches. They are potential places to review, not confirmed backlink opportunities or published backlinks. Check each site’s rules and relevance before submitting or contacting it.'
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
    login = (os.environ.get('DATAFORSEO_LOGIN') or '').strip()
    password = (os.environ.get('DATAFORSEO_PASSWORD') or '').strip()
    if not login or not password:
        raise HTTPException(
            503,
            'Live website discovery needs DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD in Render → seo-master-pro → Environment. Google results are retrieved through DataForSEO, a paid search-data provider. Add credentials only if you accept its per-search charges.'
        )
    opportunity_type, terms = _LINK_PROSPECT_SEARCH_TYPES[category]
    niche = str(campaign['niche'] or campaign['site_domain']).strip()
    country = str(campaign['country'] or 'India').strip()
    if country.lower() == 'any':
        country = 'India'
    keyword = (f'"{niche}" {terms} {country}').strip()[:700]
    _ensure_dataforseo_api_ready()

    search_result, provider_cost = _dataforseo_request(
        '/v3/serp/google/organic/live/advanced',
        [{
            'keyword': keyword,
            'location_name': country,
            'language_code': 'en',
            'depth': 10
        }]
    )
    organic_items = search_result.get('items') or []
    if not isinstance(organic_items, list):
        organic_items = []
    target_domain = str(campaign['site_domain'] or '').lower()
    prospects = []
    seen_urls = set()
    seen_domains = set()
    for item in organic_items:
        if not isinstance(item, dict) or item.get('type') != 'organic':
            continue
        candidate = str(item.get('url') or '').strip()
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
            'url': normalized_url,
            'domain': domain,
            'description': str(item.get('description') or '')[:1200],
            'opportunity_type': opportunity_type,
            'status': 'Prospect — review submission rules'
        })
        if len(prospects) >= 10:
            break
    return {
        'ok': True,
        'campaign_id': campaign_id,
        'target_website': campaign['website_url'],
        'category': category,
        'opportunity_type': opportunity_type,
        'country': country,
        'query': keyword,
        'provider': 'DataForSEO Google Organic SERP',
        'provider_cost_usd': round(float(provider_cost or 0), 6),
        'results_count': len(prospects),
        'results': prospects,
        'notice': 'These are relevant organic search results to review, not verified backlink placements. Check each website’s editorial and submission rules before outreach. No link is published automatically.'
    }



@app.get('/api/dataforseo/connection-test')
def dataforseo_connection_test():
    """Free credential + free Sandbox API checks. No production API calls or charges."""
    login = (os.environ.get('DATAFORSEO_LOGIN') or '').strip()
    password = (os.environ.get('DATAFORSEO_PASSWORD') or '').strip()
    if not login or not password:
        raise HTTPException(503, 'Render is missing DATAFORSEO_LOGIN or DATAFORSEO_PASSWORD.')

    token = base64.b64encode(f'{login}:{password}'.encode('utf-8')).decode('ascii')
    auth_headers = {
        'Authorization': 'Basic ' + token,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SEO-Master-Pro/1.5'
    }
    auth_req = Request(
        'https://api.dataforseo.com/v3/appendix/user_data',
        headers=auth_headers,
        method='GET'
    )
    try:
        with urlopen(auth_req, timeout=20) as response:
            auth_payload = json.loads(response.read(2_000_000).decode('utf-8'))
    except HTTPError as exc:
        detail = _dataforseo_http_error_detail(exc, '/v3/appendix/user_data')
        return {'ok': False, 'provider': 'DataForSEO', 'authentication': {'ok': False, 'message': detail}, 'sandbox_checks': [], 'check_cost_usd': 0}
    except (URLError, TimeoutError, socket.timeout):
        raise HTTPException(502, 'Could not reach the free DataForSEO account-authentication endpoint.')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(502, 'DataForSEO returned an unreadable account-authentication response.')

    auth_code = auth_payload.get('status_code') if isinstance(auth_payload, dict) else None
    if auth_code != 20000:
        message = str((auth_payload or {}).get('status_message') or 'Account authentication failed.')[:350]
        return {
            'ok': False, 'provider': 'DataForSEO',
            'authentication': {'ok': False, 'provider_status_code': auth_code, 'message': message},
            'sandbox_checks': [], 'check_cost_usd': 0
        }

    def sandbox_check(name, endpoint, payload):
        req = Request(
            'https://sandbox.dataforseo.com' + endpoint,
            data=json.dumps(payload).encode('utf-8'),
            headers=auth_headers,
            method='POST'
        )
        try:
            with urlopen(req, timeout=25) as response:
                body = json.loads(response.read(2_000_000).decode('utf-8'))
        except HTTPError as exc:
            return {'name': name, 'ok': False, 'message': _dataforseo_http_error_detail(exc, 'sandbox' + endpoint)}
        except (URLError, TimeoutError, socket.timeout):
            return {'name': name, 'ok': False, 'message': 'Could not reach DataForSEO Sandbox.'}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {'name': name, 'ok': False, 'message': 'Sandbox returned an unreadable response.'}

        code = body.get('status_code') if isinstance(body, dict) else None
        tasks = (body or {}).get('tasks') or []
        task_code = tasks[0].get('status_code') if tasks and isinstance(tasks[0], dict) else None
        task_message = str(tasks[0].get('status_message') or '')[:300] if tasks and isinstance(tasks[0], dict) else ''
        message = str((body or {}).get('status_message') or '')[:300]
        ok = code == 20000 and (task_code is None or task_code == 20000)
        return {
            'name': name, 'ok': ok, 'http_response': 'received',
            'provider_status_code': code, 'task_status_code': task_code,
            'message': task_message or message or ('Sandbox accepted the endpoint.' if ok else 'Sandbox rejected the endpoint.')
        }

    serp_test = sandbox_check(
        'Google Organic SERP endpoint',
        '/v3/serp/google/organic/live/advanced',
        [{'keyword': 'interior design', 'location_name': 'India', 'language_code': 'en', 'depth': 10}]
    )
    backlink_test = sandbox_check(
        'Backlinks Summary endpoint',
        '/v3/backlinks/summary/live',
        [{'target': 'example.com', 'include_subdomains': True,
          'backlinks_status_type': 'live', 'internal_list_limit': 10}]
    )
    checks = [serp_test, backlink_test]
    return {
        'ok': all(item.get('ok') for item in checks),
        'provider': 'DataForSEO',
        'authentication': {'ok': True, 'message': 'API credentials accepted by the free account endpoint.'},
        'sandbox_checks': checks,
        'check_cost_usd': 0,
        'notice': 'Sandbox returns sample data only. No live SERP or backlink query was submitted and no account balance was charged.'
    }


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

    _ensure_dataforseo_api_ready()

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

