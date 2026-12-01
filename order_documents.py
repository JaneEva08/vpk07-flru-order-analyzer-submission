"""Local order source material; attachments are never executed."""
import hashlib
import io
import json
import re
import sqlite3
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse, unquote

from storage import DB, ensure_profile_orders
from profiles import validate_public_https_url

ROOT = Path(__file__).resolve().parent
from tenancy import AccountPath

ATTACHMENTS = AccountPath("attachments")
MAX_FILE = 8_000_000
MAX_TEXT = 100_000
MAX_SOURCE = 120_000


class FLOrderDescription(HTMLParser):
    """Extract the visible description block used by FL.ru project/vacancy pages."""
    def __init__(self, project_id):
        super().__init__(convert_charrefs=True)
        self.target_id = f"projectp{project_id}"
        self.depth = 0
        self.parts = []
        self.candidates = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        is_target = tag == "div" and (
            attributes.get("id") == self.target_id or "projectp" in classes
        )
        if is_target and self.depth == 0:
            self.depth = 1
            self.parts = []
            return
        if self.depth:
            if tag == "div":
                self.parts.append("\n")
                self.depth += 1
            if tag in {"br", "p", "li"}:
                self.parts.append("\n")

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag in {"p", "li"}:
            self.parts.append("\n")
        if tag == "div":
            self.parts.append("\n")
            self.depth -= 1
            if self.depth == 0:
                candidate = re.sub(r"[ \t\xa0]+", " ", "".join(self.parts))
                candidate = re.sub(r" *\n *", "\n", candidate).strip()
                if candidate:
                    self.candidates.append(candidate)

    def handle_data(self, data):
        if self.depth and data.strip():
            self.parts.append(data)


def extract_fl_description(markup, project_id):
    descriptions = []
    for block in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                            markup, re.I | re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        values = data if isinstance(data, list) else [data]
        for value in values:
            if isinstance(value, dict) and isinstance(value.get("description"), str):
                descriptions.append(value["description"].strip())

    parser = FLOrderDescription(project_id)
    parser.feed(markup)
    descriptions.extend(parser.candidates)
    text = max(descriptions, key=len, default="")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def ensure_documents(db):
    db.execute("""CREATE TABLE IF NOT EXISTS order_documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_url TEXT NOT NULL,
        kind TEXT NOT NULL, filename TEXT NOT NULL, sha256 TEXT,
        source_url TEXT,
        extracted_text TEXT NOT NULL, extraction_status TEXT NOT NULL,
        added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(order_url,kind,sha256))""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(order_documents)")}
    if "source_url" not in columns:
        db.execute("ALTER TABLE order_documents ADD COLUMN source_url TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS order_text_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_url TEXT NOT NULL,
        version INTEGER NOT NULL, text TEXT NOT NULL, sha256 TEXT NOT NULL,
        source_url TEXT, added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(order_url,version))""")
    legacy = db.execute("""SELECT id,order_url,source_url,extracted_text,added_at
        FROM order_documents WHERE kind='full_text' ORDER BY id""").fetchall()
    for row in legacy:
        if db.execute("SELECT 1 FROM order_text_versions WHERE order_url=? LIMIT 1", (row[1],)).fetchone():
            continue
        text = row[3] or ""
        if text.strip():
            digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
            db.execute("""INSERT INTO order_text_versions
                (order_url,version,text,sha256,source_url,added_at) VALUES (?,1,?,?,?,?)""",
                       (row[1], text.strip(), digest, row[2], row[4]))


def extract_text(filename, data):
    suffix = Path(filename).suffix.lower()
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError("Файл пуст или больше 8 МБ")
    if suffix in (".txt", ".md"):
        text = data.decode("utf-8-sig")
    elif suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted or len(reader.pages) > 50:
            raise ValueError("PDF зашифрован или содержит больше 50 страниц")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    elif suffix == ".docx":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if any(info.file_size > 20_000_000 for info in archive.infolist()):
                raise ValueError("DOCX содержит слишком большой файл")
            raw = archive.read("word/document.xml")
            root = ET.fromstring(raw)
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            text = "\n".join("".join(node.text or "" for node in paragraph.iter(ns + "t"))
                             for paragraph in root.iter(ns + "p"))
    else:
        raise ValueError("Поддерживаются PDF, DOCX, TXT и MD")
    if len(text) > MAX_TEXT:
        raise ValueError("Извлечённый текст длиннее 100 000 символов")
    if not text.strip():
        return "", "no_text"
    return text.strip(), "ready"


def add_attachment(url, filename, data, db_path=DB, source_url=None):
    safe_name = Path(filename.replace("\\", "/")).name
    text, status = extract_text(safe_name, data)
    digest = hashlib.sha256(data).hexdigest()
    with sqlite3.connect(db_path) as db:
        ensure_documents(db)
        if not db.execute("SELECT 1 FROM orders WHERE url=?", (url,)).fetchone():
            raise ValueError("Заказ не найден")
        existing = db.execute("SELECT id FROM order_documents WHERE order_url=? AND kind='attachment' AND sha256=?",
                              (url, digest)).fetchone()
        if existing:
            return status
        count = db.execute("SELECT COUNT(*) FROM order_documents WHERE order_url=? AND kind='attachment'",
                           (url,)).fetchone()[0]
        if count >= 5:
            raise ValueError("К одному заказу можно добавить до пяти вложений")
        folder = ATTACHMENTS / digest[:2] / digest
        folder.mkdir(parents=True, exist_ok=True)
        (folder / safe_name).write_bytes(data)
        db.execute("""INSERT INTO order_documents(order_url,kind,filename,sha256,source_url,extracted_text,extraction_status)
            VALUES (?,'attachment',?,?,?,?,?)""", (url, safe_name, digest, source_url, text, status))
        db.execute("UPDATE orders SET analysis_json=NULL,analysis_error=NULL WHERE url=?", (url,))
        ensure_profile_orders(db)
        db.execute("DELETE FROM profile_analyses WHERE order_url=?", (url,))
    return status


def fetch_attachment(order_url, attachment_url, db_path=DB):
    validate_public_https_url(attachment_url)
    order_host = (urlparse(order_url).hostname or "").lower()
    attachment_host = (urlparse(attachment_url).hostname or "").lower()
    allowed = (attachment_host == order_host or
               (order_host.endswith(".fl.ru") and
                (attachment_host == "fl.ru" or attachment_host.endswith(".fl.ru"))))
    if not allowed:
        raise ValueError("Вложение должно находиться на домене площадки заказа")
    name = Path(unquote(urlparse(attachment_url).path)).name
    if Path(name).suffix.lower() not in (".pdf", ".docx", ".txt", ".md"):
        raise ValueError("Ссылка должна вести на PDF, DOCX, TXT или MD")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            raise ValueError("Переадресация вложения требует проверки")
    request = urllib.request.Request(attachment_url, headers={"User-Agent": "VPk07-Order-Reader/0.1"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
        data = response.read(MAX_FILE + 1)
    return add_attachment(order_url, name, data, db_path, attachment_url)


def save_full_text(url, text, db_path=DB, source_url=None):
    if not text.strip() or len(text) > MAX_TEXT:
        raise ValueError("Полный текст пуст или длиннее 100 000 символов")
    with sqlite3.connect(db_path) as db:
        ensure_documents(db)
        if not db.execute("SELECT 1 FROM orders WHERE url=?", (url,)).fetchone():
            raise ValueError("Заказ не найден")
        latest = db.execute("""SELECT version,text FROM order_text_versions
            WHERE order_url=? ORDER BY version DESC LIMIT 1""", (url,)).fetchone()
        if latest and re.sub(r"\s+", " ", latest[1]).strip() == re.sub(r"\s+", " ", text).strip():
            return {"changed": False, "version": latest[0]}
        version = db.execute("SELECT coalesce(max(version),0)+1 FROM order_text_versions WHERE order_url=?",
                             (url,)).fetchone()[0]
        cleaned = text.strip()
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        db.execute("""INSERT INTO order_text_versions
            (order_url,version,text,sha256,source_url) VALUES (?,?,?,?,?)""",
                   (url, version, cleaned, digest, source_url))
        db.execute("DELETE FROM order_documents WHERE order_url=? AND kind='full_text'", (url,))
        db.execute("""INSERT INTO order_documents(order_url,kind,filename,sha256,source_url,extracted_text,extraction_status)
            VALUES (?,'full_text','Страница заказа',?,?,?,'ready')""", (url, digest, source_url, cleaned))
        db.execute("UPDATE orders SET analysis_json=NULL,analysis_error=NULL WHERE url=?", (url,))
        ensure_profile_orders(db)
        db.execute("DELETE FROM profile_analyses WHERE order_url=?", (url,))
        return {"changed": True, "version": version}


def fetch_full_page(order_url, db_path=DB, return_details=False):
    validate_public_https_url(order_url)
    host = (urlparse(order_url).hostname or "").lower()
    if host != "fl.ru" and not host.endswith(".fl.ru"):
        raise ValueError("Автозагрузка полного текста пока поддерживается для FL.ru")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            raise ValueError("Переадресация страницы требует проверки")
    request = urllib.request.Request(order_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
        page = response.read(2_000_001)
    if len(page) > 2_000_000:
        raise ValueError("Страница больше 2 МБ")
    markup = page.decode("utf-8", "replace")
    project_id = re.search(r"/projects/(\d+)/", order_url).group(1)
    text = extract_fl_description(markup, project_id)
    if not text:
        raise ValueError("Полное описание не найдено в разметке FL.ru")
    saved = save_full_text(order_url, text, db_path, source_url=order_url)
    return saved if return_details else len(text)


def analysis_source(db, url, title, short_description, text_version=None):
    ensure_documents(db)
    rows = db.execute("""SELECT kind,filename,extracted_text FROM order_documents
        WHERE order_url=? AND extraction_status='ready' ORDER BY id""", (url,)).fetchall()
    full = next((row[2] for row in rows if row[0] == "full_text"), None)
    if text_version is not None:
        version_row = db.execute("""SELECT text FROM order_text_versions
            WHERE order_url=? AND version=?""", (url, int(text_version))).fetchone()
        if version_row is None:
            raise ValueError("Выбранная версия текста задания не найдена. Обнови карточку и повтори анализ.")
        full = version_row[0]
    base = full if full else short_description
    parts = [title, base]
    parts.extend(f"Вложение: {row[1]}\n{row[2]}" for row in rows if row[0] == "attachment")
    source = "\n\n".join(parts)
    if len(source) > MAX_SOURCE:
        raise ValueError("Текст заказа и вложений длиннее 120 000 символов; нужен ручной отбор разделов ТЗ")
    return source, bool(full), sum(row[0] == "attachment" for row in rows)
