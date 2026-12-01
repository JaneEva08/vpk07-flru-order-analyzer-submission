"""Import links from a public FL.ru category page; no account or replies."""
import html
import re
import sqlite3
import urllib.request
import urllib.error
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

from profiles import validate_public_https_url
from storage import DB, ensure_profile_orders

PROJECT_PATH = re.compile(r"^/projects/\d+/[^/?#]+\.html$")
REVIEWS_SECTION = re.compile(r"Отзывы\s+пользователей", re.IGNORECASE)


def listing_markup(markup):
    """Exclude customer-review links that point back to older projects."""
    boundary = REVIEWS_SECTION.search(markup)
    return markup[:boundary.start()] if boundary else markup


class ProjectLinks(HTMLParser):
    def __init__(self, current_url="https://www.fl.ru/"):
        super().__init__()
        self.current_url = current_url
        self.links = []
        self.current = None
        self.anchor_href = None
        self.next_page = None
        self.page_candidates = []
        self.current_page_number = self._page_number(current_url)

    @staticmethod
    def _page_number(url):
        parsed = urlparse(url)
        match = re.search(r"/page-(\d+)/?$", parsed.path.rstrip("/") + "/")
        if match:
            return max(1, int(match.group(1)))
        query = parse_qs(parsed.query)
        for key, values in query.items():
            if key.casefold() in ("page", "p", "page_num", "page_number", "pagen_1"):
                try:
                    return max(1, int(values[0]))
                except (ValueError, IndexError):
                    pass
        return 1
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            attributes = dict(attrs)
            href = attributes.get("href", "")
            self.anchor_href = href or None
            absolute = urljoin(self.current_url, href)
            path = urlparse(absolute).path
            self.current = href if PROJECT_PATH.match(path) else None
            label = " ".join((attributes.get(key, "") for key in ("rel", "aria-label", "title", "class"))).casefold()
            if ("next" in label or "следующ" in label or "вперед" in label or "вперёд" in label):
                self.next_page = href
            elif href and self._page_number(absolute) > self.current_page_number:
                # Some FL.ru layouts expose numbered pagination without rel=next.
                self.page_candidates.append((self._page_number(absolute), href))

    def handle_data(self, data):
        if self.current and data.strip():
            self.links.append((self.current, data.strip()))
        label = data.strip().casefold()
        if self.anchor_href and ("следующ" in label or label in ("›", "»", "→")):
            self.next_page = self.anchor_href

    def handle_endtag(self, tag):
        if tag == "a":
            self.current = None
            self.anchor_href = None


def category_root_path(path):
    return re.sub(r"/page-\d+/?$", "", path.rstrip("/"))


def fetch_category(url):
    validate_public_https_url(url)
    parsed = urlparse(url)
    if parsed.hostname not in ("fl.ru", "www.fl.ru") or not parsed.path.startswith("/projects/category/"):
        raise ValueError("Нужна публичная страница рубрики FL.ru")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            raise ValueError("Переадресация рубрики требует проверки")

    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
        data = response.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("Страница рубрики больше 2 МБ")
    return data.decode("utf-8", "replace")


def fetch_category_pages(url, max_pages=None, stop_order_urls=None):
    """Read a category page and follow explicit same-category next-page links.

    FL.ru markup changes over time. The crawler follows recognized same-category
    links and the known /page-N/ pattern, stopping when the next page returns 404.
    It never follows a link outside the category path. When stop_order_urls is
    supplied, it stops after the first page containing a previously seen order.
    """
    first = urlparse(url)
    if first.hostname not in ("fl.ru", "www.fl.ru") or not first.path.startswith("/projects/category/"):
        raise ValueError("Нужна публичная страница рубрики FL.ru")
    pages, visited = [], set()
    stop_order_urls = set(stop_order_urls or ())
    next_url = url
    has_more = False
    while next_url:
        if max_pages is not None and len(pages) >= max(1, int(max_pages)):
            has_more = True
            break
        parsed = urlparse(next_url)
        if (parsed.scheme != "https" or parsed.hostname not in ("fl.ru", "www.fl.ru")
                or category_root_path(parsed.path) != category_root_path(first.path) or next_url in visited):
            break
        visited.add(next_url)
        try:
            markup = fetch_category(next_url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and ProjectLinks._page_number(next_url) > 1:
                break
            raise
        pages.append((next_url, markup))
        parser = ProjectLinks(next_url)
        parser.feed(listing_markup(markup))
        page_order_urls = {urljoin(next_url, href) for href, _ in parser.links}
        if stop_order_urls.intersection(page_order_urls):
            break
        page_link = parser.next_page or (min(parser.page_candidates, key=lambda item: item[0])[1]
                                         if parser.page_candidates else "")
        if page_link:
            candidate = urljoin(next_url, page_link)
        else:
            # FL.ru category pages use /page-N/. Probe the next page when the
            # markup omits a recognizable pager; a 404 on page N ends the scan.
            root = category_root_path(parsed.path)
            next_number = ProjectLinks._page_number(next_url) + 1
            candidate = urlunparse((parsed.scheme, parsed.netloc,
                                    f"{root}/page-{next_number}/", "", parsed.query, ""))
        candidate_parsed = urlparse(candidate)
        if (candidate_parsed.scheme == "https"
                and candidate_parsed.hostname in ("fl.ru", "www.fl.ru")
                and category_root_path(candidate_parsed.path) == category_root_path(first.path)
                and candidate not in visited):
            next_url = candidate
        else:
            next_url = ""
    return pages, has_more


def parse_category(markup):
    parser = ProjectLinks()
    parser.feed(listing_markup(markup))
    found = {}
    for href, title in parser.links:
        url = urljoin("https://www.fl.ru", href)
        if urlparse(url).hostname in ("fl.ru", "www.fl.ru"):
            found.setdefault(url, html.unescape(title))
    return found


def parse_category_pages(pages):
    found = {}
    for base_url, markup in pages:
        parser = ProjectLinks(base_url)
        parser.feed(listing_markup(markup))
        for href, title in parser.links:
            url = urljoin(base_url, href)
            if urlparse(url).hostname in ("fl.ru", "www.fl.ru"):
                found.setdefault(url, html.unescape(title))
    return found


def import_projects(projects, db_path=DB, profile_id="landing"):
    with sqlite3.connect(db_path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS orders (
            url TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
            source_category TEXT, published_at TEXT, imported_at TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'unreviewed',
            analysis_json TEXT, analysis_error TEXT, review_note TEXT)""")
        ensure_profile_orders(db)
        added = 0
        now = datetime.now(timezone.utc).isoformat()
        for url, title in projects.items():
            cursor = db.execute("""INSERT OR IGNORE INTO orders
                (url,title,description,source_category,published_at,imported_at)
                VALUES (?,?,?,'FL.ru: страница рубрики','',?)""", (url, title, "", now))
            added += cursor.rowcount
            db.execute("INSERT OR IGNORE INTO profile_orders(profile_id,url) VALUES (?,?)", (profile_id, url))
    return len(projects), added


def import_category(markup, db_path=DB, profile_id="landing"):
    return import_projects(parse_category(markup), db_path, profile_id)
