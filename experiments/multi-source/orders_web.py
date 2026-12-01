"""Local browser view of imported FL.ru orders."""
import html
import hashlib
import io
import json
import os
import re
import sqlite3
import uuid
import zipfile
from datetime import date
from pathlib import Path
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse
from xml.sax.saxutils import escape as xml_escape

from storage import DB, ensure_profile_orders
from profiles import load_profiles, save_profiles, lines
from fl_category import fetch_category_pages, import_projects, parse_category_pages
from order_documents import (ensure_documents, add_attachment, fetch_attachment,
                             save_full_text, fetch_full_page, analysis_source)
from analyze_order import analyze_text
import auth
from tenancy import request_scope

STYLE = Path(__file__).with_name("ui.css").read_text(encoding="utf-8")
PORT = int(os.environ.get("VPK07_PORT", "8013"))

ATTACHMENT_REFERENCE = re.compile(
    r"(?:\b(?:тз|техническ\w*\s+задан\w*)[^\n.!?]{0,60}"
    r"(?:во вложени|в приложени|прикрепл)|"
    r"\b(?:см\.?\s*вложени|см\.?\s*файл|смотрите\s+(?:файл|вложени)|"
    r"файл\s+во\s+вложени|прикрепл\w*\s+(?:файл|тз|задан)))",
    re.IGNORECASE,
)


def validate_analysis_material(source, full_text_loaded, attachment_count):
    """Block LLM calls until the order page and any mentioned brief are available."""
    if not full_text_loaded:
        raise ValueError("Полное описание FL.ru не загружено; сначала сохраните текст со страницы заказа.")
    if re.search(r"(?:\.{3,}|…)\s*$", source.strip()):
        raise ValueError("Полный текст заканчивается многоточием и может быть обрезан. Проверьте страницу FL.ru и сохраните продолжение перед анализом.")
    if ATTACHMENT_REFERENCE.search(source) and attachment_count == 0:
        raise ValueError("В заказе упомянуто ТЗ или файл во вложении, но текст вложения не загружен. Добавьте файл или ссылку на него, затем запустите анализ.")


def valid_return_to(value):
    return (value == "/" or
            bool(re.fullmatch(r"/order/\d+(?:\?profile_id=[A-Za-z0-9_.-]{1,80})?", value)) or
            bool(re.fullmatch(r"/archive\?bucket=(?:not_taken|completed)&profile_id=[A-Za-z0-9_.-]{1,80}", value)) or
            bool(re.fullmatch(r"/favorites\?profile_id=(?:all|[A-Za-z0-9_.-]{1,80})", value)))


def format_analysis_error(error):
    """Explain analysis failures in user language; keep raw diagnostics available."""
    raw = str(error or "")
    lowered = raw.casefold()
    if any(term in lowered for term in ("apitimeout", "timeout", "timed out", "apiconnectionerror", "connectionerror")):
        message = "Модель не ответила вовремя или соединение с провайдером прервалось. Проверьте настройки API и повторите анализ."
    elif "цитата" in lowered or "отсутствует в исходнике" in lowered:
        message = "Модель вернула требование без подтверждения в тексте заказа. Анализ не сохранён; попробуйте резервную модель или повторите запрос."
    elif any(term in lowered for term in ("json", "schema", "схем", "valueerror", "typeerror")):
        message = "Ответ модели не прошёл проверку структуры. Запись сохранена для проверки; можно повторить анализ."
    elif any(term in lowered for term in ("ключ", "api key", "unauthorized", "401", "403")):
        message = "Провайдер отклонил запрос. Проверьте API-ключ, доступ к модели и лимит аккаунта."
    else:
        message = "Не удалось завершить анализ. Исходный текст и ошибка сохранены в журнале; проверьте настройки и повторите попытку."
    return (f'<div class="friendly-analysis-error"><p>{html.escape(message)}</p>'
            f'<details><summary>Технические подробности</summary><pre>{html.escape(raw[:4000])}</pre></details></div>')


def ensure_profile_analyses(db):
    db.execute("""CREATE TABLE IF NOT EXISTS profile_analyses (
        profile_id TEXT NOT NULL, order_url TEXT NOT NULL, analysis_json TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(profile_id,order_url))""")


def ensure_processing_log(db):
    """Keep an auditable input/result/status row for each processing attempt."""
    db.execute("""CREATE TABLE IF NOT EXISTS processing_log (
        id INTEGER PRIMARY KEY, profile_id TEXT NOT NULL, order_url TEXT NOT NULL,
        source_text TEXT NOT NULL, result_json TEXT, status TEXT NOT NULL,
        error TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        source_text_version INTEGER)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(processing_log)")}
    if "source_text_version" not in columns:
        db.execute("ALTER TABLE processing_log ADD COLUMN source_text_version INTEGER")
    # Make analyses saved before the journal existed visible as historical results.
    # These rows are labelled as saved results, not as contemporaneous audit events.
    db.execute("""INSERT INTO processing_log(profile_id,order_url,source_text,result_json,status,error,created_at)
        SELECT pa.profile_id,pa.order_url,
               coalesce(d.extracted_text,o.description,o.title,''),pa.analysis_json,
               'saved_result',NULL,pa.updated_at
        FROM profile_analyses pa JOIN orders o ON o.url=pa.order_url
        LEFT JOIN order_documents d ON d.order_url=o.url AND d.kind='full_text'
        WHERE NOT EXISTS (SELECT 1 FROM processing_log l
                          WHERE l.profile_id=pa.profile_id AND l.order_url=pa.order_url
                            AND l.status IN ('saved_result','completed','escalated'))""")
    # Earlier runs could record a failed safe-result as an escalation because
    # it also has escalate=true. Keep historical errors out of the escalation bucket.
    for row in db.execute("SELECT id,error,result_json FROM processing_log WHERE status='escalated'").fetchall():
        failed = bool(row[1])
        if not failed and row[2]:
            try:
                failed = bool(json.loads(row[2]).get("analysis_error"))
            except (TypeError, ValueError, AttributeError):
                pass
        if failed:
            db.execute("UPDATE processing_log SET status='error' WHERE id=?", (row[0],))


def xlsx_text(value):
    text = "" if value is None else str(value)
    return "".join(ch for ch in text if ch in "\t\n\r" or (ord(ch) >= 32 and ord(ch) not in (0xFFFE, 0xFFFF)))


def xlsx_col(number):
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def xlsx_cell(row_number, column_number, value, style=None):
    address = f"{xlsx_col(column_number)}{row_number}"
    style_attr = f' s="{style}"' if style is not None else ""
    value = xml_escape(xlsx_text(value))
    return f'<c r="{address}" t="inlineStr"{style_attr}><is><t xml:space="preserve">{value}</t></is></c>'


def xlsx_sheet(headers, data_rows, widths):
    rows_xml = ['<row r="1">' + ''.join(xlsx_cell(1, col, val, 1) for col, val in enumerate(headers, 1)) + '</row>']
    for row_number, values in enumerate(data_rows, 2):
        rows_xml.append(f'<row r="{row_number}">' + ''.join(
            xlsx_cell(row_number, col, value) for col, value in enumerate(values, 1)) + '</row>')
    last_col = xlsx_col(len(headers))
    last_row = max(1, len(data_rows) + 1)
    cols_xml = ''.join(f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
                       for index, width in enumerate(widths, 1))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews>'
            f'<cols>{cols_xml}</cols><sheetData>{"".join(rows_xml)}</sheetData>'
            f'<autoFilter ref="A1:{last_col}{last_row}"/></worksheet>')


def build_processing_xlsx(rows, profile_names):
    summary_headers = ["ID записи", "Дата и время", "Рубрика", "Заказ", "Ссылка", "Статус",
                       "Сводка", "Рекомендация", "Уверенность", "Эскалация", "Следующее действие", "Ошибка"]
    summary_rows, raw_rows = [], []
    for row in rows:
        try:
            result = json.loads(row['result_json']) if row['result_json'] else {}
        except (TypeError, ValueError):
            result = {}
        fit = result.get('fit_assessment') or {}
        key = fit.get('recommendation') or result.get('recommendation') or ''
        recommendation = {'consider':'Рассмотреть','reject':'Отказ','clarify':'Уточнить'}.get(key, key)
        status = {'completed':'Успешно','escalated':'Эскалация человеку','error':'Ошибка / эскалация','saved_result':'Сохранённый результат'}.get(
            row['status'], row['status'])
        summary_rows.append([row['id'], row['created_at'], profile_names.get(row['profile_id'], row['profile_id']),
                             row['title'] or '', row['order_url'], status,
                             result.get('summary') or result.get('goal') or result.get('intent') or '',
                             recommendation, result.get('confidence', ''), result.get('escalate', ''),
                             result.get('next_action', ''), row['error'] or ''])
        for label, value in (("Исходный текст", row['source_text']),
                             ("JSON-результат", json.dumps(result, ensure_ascii=False, indent=2) if result else "")):
            value = xlsx_text(value)
            pieces = [value[i:i + 30000] for i in range(0, len(value), 30000)] or [""]
            raw_rows.extend([[row['id'], row['created_at'], label, part, piece]
                             for part, piece in enumerate(pieces, 1)])
    sheets = [
        ("Обработки", summary_headers, summary_rows, [11, 21, 25, 44, 48, 24, 46, 22, 15, 12, 36, 48]),
        ("Вход и JSON", ["ID записи", "Дата и время", "Поле", "Часть", "Текст"], raw_rows,
         [11, 21, 20, 10, 100]),
    ]
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<bookViews><workbookView activeTab="0"/></bookViews><sheets>'
                '<sheet name="Обработки" sheetId="1" r:id="rId1"/><sheet name="Вход и JSON" sheetId="2" r:id="rId2"/>'
                '</sheets></workbook>')
    relationships = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                     '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                     '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
                     '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                     '</Relationships>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                 '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                 '</Relationships>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                     '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                     '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                     '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                     '</Types>')
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts>'
              '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF24396D"/><bgColor indexed="64"/></patternFill></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
              '<xf numFmtId="0" fontId="1" fillId="1" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>'
              '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', content_types)
        archive.writestr('_rels/.rels', root_rels)
        archive.writestr('xl/workbook.xml', workbook)
        archive.writestr('xl/_rels/workbook.xml.rels', relationships)
        archive.writestr('xl/styles.xml', styles)
        for index, (_, headers, data, widths) in enumerate(sheets, 1):
            archive.writestr(f'xl/worksheets/sheet{index}.xml', xlsx_sheet(headers, data, widths))
    return output.getvalue()


def results_page(query=None):
    query = query or {}
    settings = load_profiles()
    with sqlite3.connect(DB) as db:
        db.row_factory = sqlite3.Row
        ensure_profile_orders(db)
        ensure_documents(db)
        ensure_profile_analyses(db)
        ensure_processing_log(db)
        rows = db.execute("""SELECT l.*,o.title FROM processing_log l
            LEFT JOIN orders o ON o.url=l.order_url
            ORDER BY l.created_at DESC,l.id DESC LIMIT 500""").fetchall()
    esc = html.escape
    names = {key: value['name'] for key, value in settings['profiles'].items()}
    selected_log_profile = query.get('log_profile', ['all'])[0]
    selected_log_status = query.get('log_status', ['all'])[0]
    status_filters = {
        'all': 'Все результаты', 'successful': 'Успешные',
        'escalated': 'Эскалация человеку', 'error': 'Ошибки',
        'saved_result': 'Сохранённые ранее',
    }
    if selected_log_profile not in ('all', *settings['profiles']):
        selected_log_profile = 'all'
    if selected_log_status not in status_filters:
        selected_log_status = 'all'
    rows = [row for row in rows
            if (selected_log_profile == 'all' or row['profile_id'] == selected_log_profile)
            and (selected_log_status == 'all' or
                 (selected_log_status == 'successful' and row['status'] in ('completed', 'saved_result')) or
                 (selected_log_status == 'error' and (row['status'] == 'error' or bool(row['error']))) or
                 (selected_log_status == 'escalated' and row['status'] == 'escalated' and not row['error']) or
                 (selected_log_status == 'saved_result' and row['status'] == 'saved_result'))]
    log_profile_options = '<option value="all">Все рубрики</option>' + ''.join(
        f'<option value="{esc(key, quote=True)}" {"selected" if key == selected_log_profile else ""}>{esc(value["name"])}</option>'
        for key, value in settings['profiles'].items())
    log_status_options = ''.join(
        f'<option value="{esc(key, quote=True)}" {"selected" if key == selected_log_status else ""}>{esc(label)}</option>'
        for key, label in status_filters.items())
    log_filters = (f'<form class="results-filters" action="/results">'
                   f'<label>Рубрика<select name="log_profile">{log_profile_options}</select></label>'
                   f'<label>Результат<select name="log_status">{log_status_options}</select></label>'
                   f'<button type="submit">Показать</button>'
                   f'<a href="/results">Сбросить</a></form>'
                   f'<p class="results-filter-note">Показано {len(rows)} записей из последних 500.</p>')
    profile_options = ''.join(
        f'<label class="export-profile-option"><input class="export-profile-check" type="checkbox" name="profile_id" '
        f'value="{esc(key, quote=True)}"> <span>{esc(value["name"])}</span></label>'
        for key, value in settings['profiles'].items())
    entries = []
    for row in rows:
        try:
            result = json.loads(row['result_json']) if row['result_json'] else {}
        except (TypeError, ValueError):
            result = {}
        fit = result.get('fit_assessment') or {}
        recommendation = {'consider':'Рассмотреть','reject':'Отказ','clarify':'Уточнить'}.get(fit.get('recommendation'), '')
        status = {'completed':'Успешно','escalated':'Эскалация человеку','error':'Ошибка обработки','saved_result':'Результат, сохранённый до появления журнала'}.get(row['status'], row['status'])
        order_link = f'<a href="{esc(row["order_url"], quote=True)}" target="_blank" rel="noopener noreferrer">{esc(row["title"] or row["order_url"])} ↗</a>'
        detail_link = ''
        match = re.search(r'/projects/(\d+)/', row['order_url'])
        if match:
            detail_link = f'<a href="/order/{match.group(1)}">Карточка →</a>'
        summary = result.get('summary') or result.get('goal') or ''
        fields = json.dumps(result, ensure_ascii=False, indent=2) if result else (row['error'] or 'Результат не сохранён')
        version_note = (f'<br><small>Текст задания · версия {row["source_text_version"]}</small>'
                        if row["source_text_version"] else '')
        entries.append(f'<tr><td>{esc(row["created_at"])}</td><td>{esc(names.get(row["profile_id"], row["profile_id"]))}{version_note}</td>'
                       f'<td>{order_link}<br>{detail_link}</td><td>{esc(status)}{(" · " + esc(recommendation)) if recommendation else ""}</td>'
                       f'<td>{esc(summary)}</td><td><details><summary>Вход и JSON</summary><h4>Исходный текст</h4>'
                       f'<pre>{esc(row["source_text"][:12000])}</pre><h4>Результат / ошибка</h4><pre>{esc(fields[:16000])}</pre></details></td></tr>')
    table = ''.join(entries) or '<tr><td colspan="6">Записей пока нет. Запусти анализ из карточки заказа.</td></tr>'
    export_error = query.get('export_error', [''])[0]
    export_error_html = f'<p class="collection-error">{html.escape(export_error)}</p>' if export_error else ''
    export_controls = ('<section class="export-bar"><div><h2>Выгрузка Excel</h2>'
                       '<p>Выбери рубрики и период выгрузки.</p></div>'
                       '<form id="export-form" action="/results/export" method="get">'
                       '<details class="export-profiles"><summary><span>Рубрики</span><strong id="export-profile-summary">Все рубрики</strong></summary>'
                       '<div class="export-profile-menu"><label class="export-profile-search-label">'
                       '<span class="visually-hidden">Поиск рубрики</span><input id="export-profile-search" type="search" placeholder="Найти рубрику…" autocomplete="off"></label>'
                       '<div class="export-profile-options">'
                       '<label class="export-profile-option export-all-option"><input id="export-all-profiles" type="checkbox" name="profile_id" value="all" checked> <span>Все рубрики</span></label>'
                       f'{profile_options}</div></div></details>'
                       '<label>Период<select id="export-period" name="period" required>'
                       '<option value="" selected disabled>Выбери период</option>'
                       '<option value="all">Весь период</option><option value="range">Диапазон дат</option></select></label>'
                       '<label>С даты<input type="date" name="start" id="export-start" disabled></label>'
                       '<label>По дату<input type="date" name="end" id="export-end" disabled></label>'
                       '<button class="btn-primary" type="submit">Скачать .xlsx</button></form>'
                       '<script>const p=document.getElementById("export-period"),a=document.getElementById("export-start"),b=document.getElementById("export-end");'
                       'function syncPeriod(){const r=p.value==="range";a.disabled=b.disabled=!r;a.required=b.required=r;}'
                       'p.addEventListener("change",syncPeriod);syncPeriod();'
                       'const allProfiles=document.getElementById("export-all-profiles"),profileChecks=[...document.querySelectorAll(".export-profile-check")],'
                       'profileSummary=document.getElementById("export-profile-summary"),profileSearch=document.getElementById("export-profile-search");'
                       'function syncProfiles(){const selected=profileChecks.filter(x=>x.checked);allProfiles.checked=selected.length===0;'
                       'profileSummary.textContent=allProfiles.checked?"Все рубрики":selected.length===1?selected[0].nextElementSibling.textContent:`Выбрано: ${selected.length}`;}'
                       'allProfiles.addEventListener("change",()=>{if(allProfiles.checked)profileChecks.forEach(x=>x.checked=false);syncProfiles();});'
                       'profileChecks.forEach(x=>x.addEventListener("change",syncProfiles));'
                       'profileSearch.addEventListener("input",()=>{const q=profileSearch.value.trim().toLocaleLowerCase();'
                       'document.querySelectorAll(".export-profile-option:not(.export-all-option)").forEach(label=>{label.hidden=!label.textContent.toLocaleLowerCase().includes(q);});});'
                       'syncProfiles();</script></section>')
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>Журнал обработки</title><style>{STYLE}</style><main class="app-shell">{account_bar()}<header class="hero"><p class="eyebrow">VPk07 · действие и аудит</p>'
            f'<h1>Журнал обработки</h1><p>Входной текст, сохранённый результат и статус каждой обработки.</p></header>'
            f'<nav class="tabs"><a class="add-tab" href="/">← Заказы</a><a class="add-tab selected" href="/results">Журнал обработки ({len(rows)})</a></nav>'
            f'{export_error_html}{export_controls}{log_filters}'
            f'<section class="results-wrap"><table class="results-table"><thead><tr><th>Время</th><th>Рубрика</th><th>Заказ</th>'
            f'<th>Статус</th><th>Сводка</th><th>Данные обработки</th></tr></thead><tbody>{table}</tbody></table></section></main>')


def processing_export(period, start_value=None, end_value=None, profile_ids=None):
    if period not in ('all', 'range'):
        raise ValueError('Выбери период выгрузки: весь журнал или диапазон дат.')
    start_date = end_date = None
    if period == 'range':
        try:
            start_date, end_date = date.fromisoformat(start_value or ''), date.fromisoformat(end_value or '')
        except ValueError:
            raise ValueError('Для выгрузки за период укажи обе даты.')
        if start_date > end_date:
            raise ValueError('Начальная дата не может быть позже конечной.')
    settings = load_profiles()
    requested_profiles = list(dict.fromkeys(profile_ids or []))
    selected_profiles = [] if not requested_profiles or 'all' in requested_profiles else requested_profiles
    unknown_profiles = set(selected_profiles) - set(settings['profiles'])
    if unknown_profiles:
        raise ValueError('Выбрана неизвестная рубрика. Обнови страницу и попробуй снова.')
    with sqlite3.connect(DB) as db:
        db.row_factory = sqlite3.Row
        ensure_profile_orders(db)
        ensure_documents(db)
        ensure_profile_analyses(db)
        ensure_processing_log(db)
        conditions, params = [], []
        if period == 'range':
            conditions.append('date(l.created_at) BETWEEN ? AND ?')
            params.extend((start_date.isoformat(), end_date.isoformat()))
        if selected_profiles:
            conditions.append('l.profile_id IN (' + ','.join('?' for _ in selected_profiles) + ')')
            params.extend(selected_profiles)
        where = (' WHERE ' + ' AND '.join(conditions)) if conditions else ''
        rows = db.execute("""SELECT l.*,o.title FROM processing_log l LEFT JOIN orders o ON o.url=l.order_url"""
                          + where + ' ORDER BY l.created_at,l.id', params).fetchall()
    names = {key: value['name'] for key, value in settings['profiles'].items()}
    return build_processing_xlsx(rows, names), start_date, end_date


def site_type(title, description, profile=None):
    if profile is None:
        settings = load_profiles()
        profile = settings["profiles"][settings["active"]]
    text = f"{title} {description}".lower()
    for kind, words in profile["type_rules"].items():
        if any(word.casefold() in text for word in words):
            return kind
    return "Не определён"


def budget_rub(title, description):
    text = f"{title} {description}".replace("\xa0", " ")
    match = re.search(r"(?:бюджет|оплата|стоимость)\s*[:—-]?\s*([\d\s]{3,})\s*(?:₽|руб)", text, re.I)
    return int(re.sub(r"\s", "", match.group(1))) if match else None


def priority(kind, profile=None):
    if profile is None:
        settings = load_profiles()
        profile = settings["profiles"][settings["active"]]
    return profile["priorities"].get(kind)


def matches_profile(title, description, profile):
    if not profile.get("include_terms"):
        return True
    text = f"{title} {description}".casefold()
    for term in profile["include_terms"]:
        normalized = term.casefold().strip()
        # The substring "бот" also occurs inside unrelated words such as
        # "работа". Match its inflections as a standalone Russian word.
        if normalized == "бот":
            if re.search(r"(?<![а-яёa-z0-9])бот(?:а|у|ом|е|ы|ов|ам|ами|ах)?(?![а-яёa-z0-9])", text):
                return True
        elif normalized and normalized in text:
            return True
    return False


SOURCE_LABELS = {
    "saity": "Сайты",
    "avtomatizaciya-biznesa": "Автоматизация бизнеса",
    "ai-iskusstvenniy-intellekt": "AI",
}


def source_label(url):
    path = urlparse(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    return SOURCE_LABELS.get(slug, slug or "FL.ru")


def ensure_order_sources(db):
    db.execute("""CREATE TABLE IF NOT EXISTS order_sources (
        order_url TEXT NOT NULL, profile_id TEXT NOT NULL, source_url TEXT NOT NULL,
        source_label TEXT NOT NULL, first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(order_url,profile_id,source_url))""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_scan_state (
        profile_id TEXT NOT NULL, source_url TEXT NOT NULL, latest_order_url TEXT,
        initial_scan_completed INTEGER NOT NULL DEFAULT 0,
        last_scanned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(profile_id,source_url))""")


def similar_feedback(db, profile_id, order_url, title, source, limit=4):
    """Build a small same-profile example set from completed user decisions."""
    tokens = lambda value: set(re.findall(r"[a-zа-яё0-9]{3,}", (value or "").casefold()))
    current = tokens(title + " " + source)
    if not current:
        return []
    rows = db.execute("""SELECT o.url,o.title,o.description,p.decision_status,p.response_status,
        p.work_status,p.review_note,d.extracted_text
        FROM profile_orders p JOIN orders o ON o.url=p.url
        LEFT JOIN order_documents d ON d.order_url=o.url AND d.kind='full_text'
        WHERE p.profile_id=? AND p.url<>? AND
        (p.decision_status<>'considering' OR trim(coalesce(p.review_note,''))<>'')""",
                      (profile_id, order_url)).fetchall()
    ranked = []
    for row in rows:
        past = tokens(row[1] + " " + (row[7] or row[2]))
        overlap = current & past
        if not overlap:
            continue
        title_overlap = len(tokens(title) & tokens(row[1]))
        score = (len(overlap) + title_overlap * 2) / max(1, len(current | past) ** 0.5)
        ranked.append((score, row))
    ranked.sort(key=lambda item: item[0], reverse=True)
    examples = []
    for _, row in ranked[:limit]:
        history = db.execute("""SELECT decision_status,response_status,work_status,review_note,changed_at
            FROM profile_order_events WHERE profile_id=? AND order_url=?
            ORDER BY id DESC LIMIT 6""", (profile_id, row[0])).fetchall()
        examples.append({"url": row[0], "title": row[1][:180], "decision": row[3], "response": row[4],
                         "work": row[5], "comment": (row[6] or "")[:500],
                         "history": [{"decision": event[0], "response": event[1], "work": event[2],
                                      "comment": (event[3] or "")[:500], "changed_at": event[4]}
                                     for event in reversed(history)]})
    return examples


def format_feedback(examples):
    labels = {"considering": "рассматривала", "rejected": "отказ",
              "applied": "отклик отправлен"}
    response = {"not_sent": "не отправлялся", "pending": "ждёт ответа",
                "no_reply": "ответа нет", "client_rejected": "отказ заказчика",
                "hired": "заказчик выбрал", "withdrawn": "отклик снят"}
    work = {"not_started": "не начат", "in_progress": "в работе",
            "completed": "завершён", "problem": "возникла проблема", "cancelled": "отменён"}
    blocks = []
    for item in examples:
        events = item["history"] or [{"decision": item["decision"], "response": item["response"],
                                      "work": item["work"], "comment": item["comment"]}]
        timeline = " | ".join(f'{labels.get(event["decision"], event["decision"])} → '
                              f'{response.get(event["response"], event["response"])} → '
                              f'{work.get(event["work"], event["work"])}; комментарий: '
                              f'{event["comment"] or "не оставлен"}' for event in events)
        blocks.append(f'- Заказ: {item["title"]}; ссылка: {item["url"]}; история: {timeline}')
    return "\n".join(blocks)


def explicit_landing(title, description):
    profile = load_profiles()["profiles"][load_profiles()["active"]]
    return matches_profile(title, description, profile)


def page(query, requested_order_url=None, archive_bucket=None):
    settings = load_profiles()
    requested_profile_id = query.get("profile_id", [""])[0]
    favorites_view = archive_bucket == "favorites"
    favorites_all = favorites_view and requested_profile_id in ("", "all")
    profile_id = requested_profile_id if requested_profile_id in settings["profiles"] else settings["active"]
    profile = settings["profiles"][profile_id]
    selected = query.get("type", [""])[0]
    sort = query.get("sort", ["new"])[0]
    review = query.get("review", [""])[0]
    landing_only = query.get("landing", ["1"])[0] != "0"
    counts = {}
    archive_profile_counts = {key: {"not_taken": 0, "completed": 0} for key in settings["profiles"]}
    favorite_profile_counts = {key: 0 for key in settings["profiles"]}
    favorites_count = 0
    text_version_rows = []
    source_labels_by_order = {}
    with sqlite3.connect(DB) as db:
        db.row_factory = sqlite3.Row
        ensure_review_column(db)
        ensure_profile_orders(db)
        ensure_documents(db)
        ensure_profile_analyses(db)
        ensure_order_sources(db)
        if favorites_all:
            source_rows = db.execute("SELECT order_url,source_label FROM order_sources")
        else:
            source_rows = db.execute("SELECT order_url,source_label FROM order_sources WHERE profile_id=?", (profile_id,))
        for source_row in source_rows:
            source_labels_by_order.setdefault(source_row[0], set()).add(source_row[1])
        # Tab badges follow the visible list mode and indicate unreviewed,
        # undecided orders within that same scope.
        counts = {}
        for key, configured_profile in settings["profiles"].items():
            rows_for_count = db.execute("""SELECT o.title,COALESCE(d.extracted_text,o.description),p.archive_status,
                p.decision_status,p.response_status,p.work_status,p.review_status
                FROM profile_orders p JOIN orders o ON o.url=p.url
                LEFT JOIN order_documents d ON d.order_url=o.url AND d.kind='full_text'
                WHERE p.profile_id=?""", (key,)).fetchall()
            matching_active = [row for row in rows_for_count
                if (not landing_only or matches_profile(row[0], row[1], configured_profile))
                and row[2] == "active" and row[3] != "rejected"
                and row[4] not in ("no_reply", "client_rejected", "withdrawn")
                and row[5] not in ("completed", "cancelled")]
            undecided = sum(1 for row in matching_active
                            if row[6] == "unreviewed" and row[3] == "considering")
            counts[key] = (len(matching_active), undecided)
            for row in rows_for_count:
                completed = row[5] == "completed"
                not_taken = (not completed and
                             (row[2] == "not_taken" or row[3] == "rejected" or
                              row[4] in ("no_reply", "client_rejected", "withdrawn") or
                              row[5] == "cancelled"))
                if completed:
                    archive_profile_counts[key]["completed"] += 1
                elif not_taken:
                    archive_profile_counts[key]["not_taken"] += 1
            favorite_profile_counts[key] = db.execute(
                "SELECT count(*) FROM profile_orders WHERE profile_id=? AND is_favorite=1", (key,)
            ).fetchone()[0]
        favorites_count = db.execute("SELECT count(DISTINCT url) FROM profile_orders WHERE is_favorite=1").fetchone()[0]
        try:
            where_order = " AND orders.url=?" if requested_order_url else ""
            where_profile = "" if favorites_all else "p.profile_id=? AND "
            where_favorite = " AND p.is_favorite=1" if favorites_view else ""
            params = (() if favorites_all else (profile_id,)) + ((requested_order_url,) if requested_order_url else ())
            orders = db.execute(f"""SELECT orders.url,orders.title,orders.description,
                orders.source_category,orders.published_at,orders.imported_at,
                COALESCE(pa.analysis_json,orders.analysis_json) AS analysis_json,
                orders.analysis_error,p.review_status,p.review_note,
                p.decision_status,p.response_status,p.work_status,p.archive_status,
                COALESCE(d.extracted_text,orders.description) AS display_description,
                p.is_favorite,p.profile_id AS card_profile_id
                FROM orders JOIN profile_orders p ON p.url=orders.url
                LEFT JOIN order_documents d ON d.order_url=orders.url AND d.kind='full_text'
                LEFT JOIN profile_analyses pa ON pa.order_url=orders.url AND pa.profile_id=p.profile_id
                WHERE {where_profile}1=1{where_order}{where_favorite}
                ORDER BY COALESCE(NULLIF(published_at,''), imported_at) DESC, imported_at DESC""", params).fetchall()
            ensure_processing_log(db)
            processing_rows = db.execute("""SELECT id,profile_id,order_url,result_json,status,error,created_at,source_text_version
                FROM processing_log ORDER BY id""").fetchall()
            text_version_rows = db.execute("""SELECT id,order_url,version,text,source_url,added_at
                FROM order_text_versions ORDER BY order_url,version""").fetchall()
        except sqlite3.OperationalError:
            orders = []
            processing_rows = []
            text_version_rows = []
    analysis_history = {}
    for row in processing_rows:
        if row[4] not in ("saved_result", "completed", "escalated") or not row[3]:
            continue
        try:
            version_result = json.loads(row[3])
        except (TypeError, ValueError):
            continue
        if not isinstance(version_result, dict) or version_result.get("analysis_error"):
            continue
        history_key = (row[1], row[2])
        analysis_history.setdefault(history_key, []).append({
            "id": row[0], "result": version_result, "created_at": row[6], "status": row[4],
            "source_text_version": row[7]})
    for history_key, versions_for_order in analysis_history.items():
        attempts = [item for item in versions_for_order if item["status"] != "saved_result"]
        historical = [item for item in versions_for_order if item["status"] == "saved_result"]
        if attempts and historical:
            first_attempt = attempts[0]
            historical = [item for item in historical if not (
                item["created_at"] == first_attempt["created_at"] and
                item["source_text_version"] in (None, first_attempt["source_text_version"]) and
                item["result"] == first_attempt["result"])]
            analysis_history[history_key] = sorted(historical + attempts, key=lambda item: item["id"])
    text_history = {}
    for row in text_version_rows:
        text_history.setdefault(row[1], []).append({
            "id": row[0], "version": row[2], "text": row[3],
            "source_url": row[4], "added_at": row[5]})
    if sort == "price_asc":
        orders = sorted(orders, key=lambda o: (budget_rub(o["title"], o["display_description"]) is None,
                                                 budget_rub(o["title"], o["display_description"]) or 0))
    elif sort == "price_desc":
        orders = sorted(orders, key=lambda o: (budget_rub(o["title"], o["display_description"]) is None,
                                                 -(budget_rub(o["title"], o["display_description"]) or 0)))
    elif sort == "priority":
        orders = sorted(orders, key=lambda o: -(priority(
            site_type(o["title"], o["display_description"], settings["profiles"].get(o["card_profile_id"], profile)),
            settings["profiles"].get(o["card_profile_id"], profile)) or 0))
    cards = []
    archive_counts = {"not_taken": 0, "completed": 0}
    for order in orders:
        if order["work_status"] == "completed":
            archive_counts["completed"] += 1
        elif (order["archive_status"] == "not_taken" or order["decision_status"] == "rejected" or
              order["response_status"] in ("no_reply", "client_rejected", "withdrawn") or
              order["work_status"] == "cancelled"):
            archive_counts["not_taken"] += 1
    active_orders = [order for order in orders
        if order["archive_status"] == "active" and order["decision_status"] != "rejected"
        and order["response_status"] not in ("no_reply", "client_rejected", "withdrawn")
        and order["work_status"] not in ("completed", "cancelled")]
    if landing_only:
        active_orders = [order for order in active_orders
                         if matches_profile(order["title"], order["display_description"], profile)]
    active_count = len(active_orders)
    undecided_count = sum(1 for order in active_orders
                          if order["review_status"] == "unreviewed" and order["decision_status"] == "considering")
    for order in orders:
        if favorites_view and not order["is_favorite"]:
            continue
        completed = order["work_status"] == "completed"
        not_taken = (not completed and
                     (order["archive_status"] == "not_taken" or order["decision_status"] == "rejected" or
                      order["response_status"] in ("no_reply", "client_rejected", "withdrawn") or
                      order["work_status"] == "cancelled"))
        if requested_order_url is None:
            if archive_bucket == "favorites":
                pass
            elif archive_bucket == "completed" and not completed:
                continue
            if archive_bucket == "not_taken" and not not_taken:
                continue
            if archive_bucket is None and (completed or not_taken):
                continue
        card_profile_id = order["card_profile_id"] if "card_profile_id" in order.keys() else profile_id
        card_profile = settings["profiles"].get(card_profile_id, profile)
        project_id = re.search(r"/projects/(\d+)/", order["url"])
        version_suffix = project_id.group(1) if project_id else hashlib.sha1(
            f'{card_profile_id}:{order["url"]}'.encode("utf-8")).hexdigest()[:12]
        text_version_key = f'tv_{version_suffix}_{card_profile_id}'
        available_text_versions = text_history.get(order["url"], [])
        selected_text_number = query.get(text_version_key, [""])[0]
        selected_text_version = next((item for item in available_text_versions
                                      if str(item["version"]) == selected_text_number), None)
        if selected_text_version is None and available_text_versions:
            selected_text_version = available_text_versions[-1]
        display_text = (selected_text_version["text"] if selected_text_version else
                        order["display_description"] or "Описание отсутствует")
        kind = site_type(order["title"], order["display_description"], card_profile)
        if selected and kind != selected:
            continue
        if archive_bucket is None and landing_only and not matches_profile(order["title"], order["display_description"], profile):
            continue
        if review and order["review_status"] != review:
            continue
        esc = html.escape
        url = esc(order["url"], quote=True)
        budget = budget_rub(order["title"], order["display_description"])
        score = priority(kind, card_profile)
        review_label = {"rejected": "Не подходит", "deferred": "Под вопросом",
                        "interested": "Интересно"}.get(order["review_status"], "Не оценён")
        review_note = order["review_note"] or ""
        truncated = (display_text or "").rstrip().endswith("...")
        history_key = (card_profile_id, order["url"])
        versions = analysis_history.get(history_key, [])
        analysis = None
        version_suffix = project_id.group(1) if project_id else hashlib.sha1(
            f'{card_profile_id}:{order["url"]}'.encode("utf-8")).hexdigest()[:12]
        version_key = f'av_{version_suffix}_{card_profile_id}'
        requested_version = query.get(version_key, [""])[0]
        selected_version = next((item for item in versions if str(item["id"]) == requested_version), None)
        if selected_version:
            analysis = selected_version["result"]
        elif versions:
            analysis = versions[-1]["result"]
            selected_version = versions[-1]
        elif "analysis_json" in order.keys() and order["analysis_json"]:
            try:
                analysis = json.loads(order["analysis_json"])
            except ValueError:
                pass
        details = ""
        with sqlite3.connect(DB) as docs_db:
            docs = docs_db.execute("""SELECT kind,filename,extraction_status,extracted_text FROM order_documents
                WHERE order_url=? ORDER BY id""", (order["url"],)).fetchall()
        full_text_saved = any(doc[0] == "full_text" and doc[2] == "ready" and doc[3].strip()
                              for doc in docs)
        text_refresh_status = query.get("text_refresh", [""])[0] if requested_order_url else ""
        text_refresh_notice = ""
        if text_refresh_status == "same":
            text_refresh_notice = (f'<p class="text-refresh-notice">Текст задания не изменился. '
                                   f'Версия {selected_text_version["version"] if selected_text_version else 1} остаётся актуальной.</p>')
        elif text_refresh_status == "updated":
            text_refresh_notice = (f'<p class="text-refresh-notice updated">Найдено изменение — сохранена версия текста '
                                   f'{selected_text_version["version"] if selected_text_version else ""}. '
                                   f'Анализ ТЗ можно запустить отдельно.</p>')
        elif text_refresh_status == "failed":
            text_refresh_notice = '<p class="text-refresh-notice failed">Не удалось обновить текст задания. Проверь доступность страницы FL.ru и повтори попытку.</p>'
        text_version_control = ""
        if len(available_text_versions) > 1:
            text_options = "".join(
                f'<option value="{item["version"]}" {"selected" if selected_text_version and item["version"] == selected_text_version["version"] else ""}>'
                f'Версия {item["version"]}</option>' for item in available_text_versions)
            page_path = (f'/order/{project_id.group(1)}' if requested_order_url and project_id else
                         '/favorites' if favorites_view else
                         '/archive' if archive_bucket else '/')
            hidden_query = "".join(
                f'<input type="hidden" name="{html.escape(key, quote=True)}" value="{html.escape(value, quote=True)}">'
                for key, values in query.items() if key != text_version_key for value in values)
            text_version_control = (f'<form class="order-text-version-form" method="get" action="{page_path}">'
                                    f'<label>Текст задания'
                                    f'<select name="{text_version_key}" aria-label="Версия текста задания" '
                                    f'onchange="this.form.submit()">{text_options}</select></label>{hidden_query}</form>')
        displayed_text_number = selected_text_version["version"] if selected_text_version else 1
        source_check = (f"Показан краткий просмотр текста (до 6 строк). Полная версия {displayed_text_number} сохранена и используется при анализе." if full_text_saved else
                        "Показан краткий текст заказа. Перед анализом сервис попробует получить полную страницу FL.ru; если это не удастся, запрос к модели не отправится.")
        document_list = "".join(f'<li>{esc(doc[1])}: '
                                f'{"текст извлечён" if doc[2] == "ready" else "нет текстового слоя — проверить вручную"}</li>'
                                for doc in docs)
        if analysis:
            requirements = "".join(f'<li>{esc(r["description"])} <small>({esc(r["status"])})</small></li>'
                                   for r in analysis.get("requirements", []))
            questions = "".join(f'<li>{esc(q["question"])}</li>' for q in analysis.get("clarifications", []))
            fit = analysis.get("fit_assessment") or {}
            fit_labels = {"consider": "Рассмотреть", "reject": "Отказ", "clarify": "Нужно уточнить"}
            example_by_url = {item["url"]: item for item in analysis.get("feedback_examples", [])}
            references = "".join(f'<li><a href="{esc(ref, quote=True)}" target="_blank" rel="noopener noreferrer">'
                                  f'{esc(example_by_url[ref]["title"])} ↗</a> — '
                                  f'{esc(example_by_url[ref]["comment"] or "без комментария пользователя")}</li>'
                                  for ref in fit.get("reference_urls", []) if ref in example_by_url)
            fit_html = (f'<section class="fit-assessment"><h3>2. Сверка с прошлыми решениями</h3>'
                        f'<b>Рекомендация:</b> '
                        f'{esc(fit_labels.get(fit.get("recommendation", ""), "Нет персональной оценки"))}'
                        f'<p>{esc(fit.get("reason", ""))}</p>'
                        f'{"<blockquote>" + esc(fit["evidence"]) + "</blockquote>" if fit.get("evidence") else ""}'
                        f'{"<b>Использованные примеры:</b><ul>" + references + "</ul>" if references else ("<small>Для этой рубрики пока нет прошлых решений.</small>" if not analysis.get("feedback_examples") else "<small>Модель не выбрала прошлые примеры как основание для этой рекомендации.</small>")}'
                        f'</section>'
                        if fit else "")
            escalation_note = (" · требуется ручная проверка" if analysis.get("escalate") else "")
            latest_error = order["analysis_error"] if "analysis_error" in order.keys() else ""
            retry_note = " · последний повтор не завершился" if latest_error and not analysis.get("analysis_error") else ""
            temperature_note = (" · температура 0.2" if analysis.get("temperature_mode") == "0.2" else
                                " · температура по умолчанию модели" if analysis.get("temperature_mode") == "default" else "")
            failure_notice = (f'<p class="analysis-error-note"><b>Последняя попытка анализа не завершилась.</b> '
                              f'Ниже показан ранее сохранённый результат.</p>{format_analysis_error(latest_error)}'
                              if latest_error and not analysis.get("analysis_error") else "")
            analysis_notice = query.get("analysis_status", [""])[0]
            analysis_notice_html = ""
            if analysis_notice == "completed":
                analysis_notice_html = '<p class="analysis-success-notice">Анализ завершён и сохранён в журнале обработки.</p>'
            elif analysis_notice == "escalated":
                analysis_notice_html = '<p class="analysis-escalation-notice">Анализ завершён и сохранён в журнале. Нужна ручная проверка результата.</p>'
            elif analysis_notice == "failed":
                analysis_notice_html = '<p class="collection-error">Повторный анализ не завершился. Подробности сохранены в журнале обработки.</p>'
            details_open = " open" if analysis_notice in ("completed", "escalated") or requested_version else ""
            version_number = versions.index(selected_version) + 1 if selected_version and versions else 1
            version_control = ""
            if len(versions) > 1:
                version_options = "".join(
                    f'<option value="{item["id"]}" {"selected" if selected_version and item["id"] == selected_version["id"] else ""}>'
                    f'{index} версия</option>' for index, item in enumerate(versions, 1))
                page_path = (f'/order/{project_id.group(1)}' if requested_order_url and project_id else
                             '/favorites' if favorites_view else
                             '/archive' if archive_bucket else '/')
                hidden_query = "".join(
                    f'<input type="hidden" name="{html.escape(key, quote=True)}" value="{html.escape(value, quote=True)}">'
                    for key, values in query.items() if key != version_key for value in values)
                version_control = (f'<form class="analysis-version-form" method="get" action="{page_path}">'
                                   f'<span>Версия анализа</span>'
                                   f'<select name="{version_key}" aria-label="Версия анализа" '
                                   f'onchange="this.form.submit()">{version_options}</select>'
                                   f'{hidden_query}'
                                   f'</form>')
            linked_text_version = (selected_version.get("source_text_version") if selected_version else
                                   analysis.get("source_text_version"))
            text_version_note = (f' · текст задания, версия {linked_text_version}'
                                 if linked_text_version else ' · версия текста неизвестна')
            mismatch_note = (f'<p class="version-mismatch-note">Сейчас открыт текст задания версии '
                            f'{selected_text_version["version"] if selected_text_version else 1}, а этот анализ выполнен по версии {linked_text_version}. '
                            f'Для актуального результата выбери соответствующую версию текста или запусти новый анализ.</p>'
                            if linked_text_version and selected_text_version and
                            linked_text_version != selected_text_version["version"] else "")
            details = (f'<div class="analysis-version-block">{version_control}{mismatch_note}'
                       f'<details{details_open}><summary>Анализ ТЗ · версия {version_number}{text_version_note} · {len(analysis.get("requirements", []))} требований{esc(escalation_note + retry_note)}</summary>'
                       f'{analysis_notice_html}'
                       f'{failure_notice}'
                       f'<p><b>Сводка:</b> {esc(analysis.get("summary", ""))}</p>'
                       f'<p><b>Приоритет:</b> {esc(analysis.get("priority", "не указан"))} · '
                       f'<b>Уверенность:</b> {esc(analysis.get("confidence", "не указана"))} · '
                       f'<b>Следующее действие:</b> {esc(analysis.get("next_action", "не указано"))}</p>'
                       f'<p><b>Источник анализа:</b> '
                       f'{"полный текст страницы" if analysis.get("source_completeness") == "full_text" else "неполный источник"}; '
                       f'вложений с текстом: {analysis.get("attachment_count", 0)}</p>'
                       f'<p><b>Модель:</b> {esc(str(analysis.get("provider", "неизвестно")))} / '
                       f'{esc(str(analysis.get("model", "неизвестно")))}'
                       f'{" · резервная" if analysis.get("fallback_used") else ""}{esc(temperature_note)}</p>'
                       f'<h3>1. Самостоятельный разбор текущего заказа</h3>'
                       f'<p><b>Цель:</b> {esc(analysis.get("goal", ""))}</p>'
                       f'<p><b>Бюджет:</b> {esc(str(analysis.get("budget", {}).get("value") or "Не указан"))}; '
                       f'<b>срок:</b> {esc(str(analysis.get("deadline", {}).get("value") or "Не указан"))}</p>'
                       f'<h4>Требования</h4><ul>{requirements}</ul><h4>Вопросы</h4><ul>{questions}</ul>'
                       f'{fit_html}</details></div>')
        elif "analysis_error" in order.keys() and order["analysis_error"]:
            failed_notice = ('<p class="collection-error">Повторный анализ не завершился. Подробности сохранены в журнале обработки.</p>'
                             if query.get("analysis_status", [""])[0] == "failed" else "")
            details = f'{failed_notice}{format_analysis_error(order["analysis_error"])}'
        analyze_label = ("Повторить анализ" if analysis else "Анализировать ТЗ") if full_text_saved else "Проверить полный текст и анализировать"
        return_to = (f'/order/{project_id.group(1)}?profile_id={quote(card_profile_id)}' if project_id else "/")
        if archive_bucket == "favorites":
            favorite_filter_id = "all" if favorites_all else card_profile_id
            return_to = f'/favorites?profile_id={quote(favorite_filter_id)}'
        elif archive_bucket:
            return_to = f'/archive?bucket={archive_bucket}&profile_id={quote(profile_id)}'
        action = (f'<form class="analyze-form" method="post" action="/analyze"><input type="hidden" name="url" value="{url}">'
                  f'<input type="hidden" name="profile_id" value="{esc(card_profile_id, quote=True)}">'
                  f'<input type="hidden" name="source_text_version" value="{selected_text_version["version"] if selected_text_version else 1}">'
                  f'<input type="hidden" name="return_to" value="{esc(return_to, quote=True)}">'
                  f'<button type="submit">{analyze_label}</button></form>')
        review_choices = (("unreviewed", "Не оценён"), ("interested", "Интересно"),
                          ("deferred", "Под вопросом"), ("rejected", "Не подходит"))
        review_select = "".join(f'<option value="{key}" {"selected" if key == order["review_status"] else ""}>{label}</option>'
                                for key, label in review_choices)
        decision_labels = {"considering": "Рассматриваю", "rejected": "Отказ",
                           "applied": "Отклик отправлен"}
        response_labels = {"not_sent": "Не отправлен", "pending": "Жду ответа",
                           "no_reply": "Нет ответа", "client_rejected": "Отказ заказчика",
                           "hired": "Заказчик выбрал меня", "withdrawn": "Сняла отклик"}
        work_labels = {"not_started": "Не начат", "in_progress": "В работе",
                       "completed": "Завершён", "problem": "Проблема", "cancelled": "Отменён"}
        decision_options = "".join(f'<option value="{key}" {"selected" if key == order["decision_status"] else ""}>{label}</option>'
                                   for key, label in decision_labels.items())
        response_locked = order["decision_status"] != "applied"
        response_options = "".join(f'<option value="{key}" {"selected" if key == order["response_status"] else ""}>{label}</option>'
                                   for key, label in response_labels.items())
        work_options = "".join(f'<option value="{key}" {"selected" if key == order["work_status"] else ""}>{label}</option>'
                               for key, label in work_labels.items())
        card_id = f'order-{project_id.group(1)}' if project_id else "order-" + str(abs(hash(order["url"])))
        if favorites_view and favorites_all:
            card_id += "-" + re.sub(r"[^A-Za-z0-9_-]", "", card_profile_id)
        is_favorite = bool(order["is_favorite"])
        favorite_return = return_to if favorites_view else (return_to if requested_order_url else "/")
        favorite_action = (f'<form class="favorite-toggle" method="post" action="/favorite-toggle">'
                           f'<input type="hidden" name="url" value="{url}">'
                           f'<input type="hidden" name="profile_id" value="{esc(card_profile_id, quote=True)}">'
                           f'<input type="hidden" name="return_to" value="{esc(favorite_return, quote=True)}">'
                           f'<button type="submit" class="favorite-star{" is-favorite" if is_favorite else ""}" '
                           f'aria-label="{"Убрать из избранного" if is_favorite else "Добавить в избранное"}" '
                           f'title="{"Убрать из избранного" if is_favorite else "Добавить в избранное"}">'
                           f'{"★" if is_favorite else "☆"}</button></form>')
        workflow_form = (f'<details class="workflow" {"open" if requested_order_url else ""}><summary>Решение и результат</summary>'
                         f'<form class="workflow-form" method="post" action="/workflow">'
                         f'<input type="hidden" name="url" value="{url}"><input type="hidden" name="profile_id" value="{esc(card_profile_id, quote=True)}">'
                         f'<input type="hidden" name="return_to" value="{return_to}">'
                         f'<label>Решение<select name="decision">{decision_options}</select></label>'
                         f'<label>Результат отклика<select name="response" {"disabled" if response_locked else ""} title="Выберите «Отклик отправлен», чтобы указать результат">{response_options}</select></label>'
                         f'<label>Результат заказа<select name="work">{work_options}</select></label>'
                         f'<label class="wide">Почему приняла это решение? <input name="note" value="{esc(review_note, quote=True)}" maxlength="500" placeholder="Комментарий для будущих похожих заказов"></label>'
                         f'<button>Сохранить статус</button></form></details>')
        workflow_form = workflow_form.replace(
            '</form></details>',
            '<script>(function(){const f=document.currentScript.closest("details").querySelector("form"),d=f.elements.decision,r=f.elements.response;'
            'function sync(){const enabled=d.value==="applied";r.disabled=!enabled;if(!enabled)r.value="not_sent";}'
            'd.addEventListener("change",sync);sync();})();</script></form></details>')
        archive_return = return_to
        archive_action = ""
        if not completed and not not_taken:
            archive_action = (f'<form class="archive-action" method="post" action="/archive-state">'
                              f'<input type="hidden" name="url" value="{url}">'
                              f'<input type="hidden" name="profile_id" value="{html.escape(card_profile_id, quote=True)}">'
                              f'<input type="hidden" name="archive_status" value="not_taken">'
                              f'<input type="hidden" name="return_to" value="{archive_return}">'
                              f'<button>Убрать из активных · не беру</button></form>')
        elif not completed and order["archive_status"] == "not_taken":
            archive_action = (f'<form class="archive-action" method="post" action="/archive-state">'
                              f'<input type="hidden" name="url" value="{url}">'
                              f'<input type="hidden" name="profile_id" value="{html.escape(card_profile_id, quote=True)}">'
                              f'<input type="hidden" name="archive_status" value="active">'
                              f'<input type="hidden" name="return_to" value="{archive_return}">'
                              f'<button>Вернуть в активные</button></form>')
        materials = (f'<details><summary>Полный текст и вложения · {len(docs)}</summary>'
                     f'<p>{"Полный текст страницы сохранён" if full_text_saved else "Полный текст страницы ещё не загружен"}</p>'
                     f'<ul>{document_list}</ul>'
                     f'<form method="post" action="/save-full-text">'
                     f'<input type="hidden" name="url" value="{url}">'
                     f'<label>Полный текст со страницы заказа<br><textarea name="text" rows="7" cols="70" required></textarea></label><br>'
                     f'<button>Сохранить текст</button></form>'
                     f'<form method="post" action="/upload" enctype="multipart/form-data">'
                     f'<input type="hidden" name="url" value="{url}">'
                     f'<input type="file" name="file" accept=".pdf,.docx,.txt,.md" required> '
                     f'<button>Добавить файл ТЗ</button></form>'
                     f'<form method="post" action="/fetch-attachment">'
                     f'<input type="hidden" name="url" value="{url}">'
                     f'<input type="url" name="attachment_url" placeholder="https://.../tz.pdf" size="55" required> '
                     f'<button>Скачать ТЗ по ссылке</button></form></details>')
        review_status = order["review_status"] if order["review_status"] in ("interested", "deferred", "rejected") else ""
        title_html = esc(order["title"])
        if project_id:
            card_href = f'/order/{project_id.group(1)}?profile_id={quote(card_profile_id)}'
            title_html = f'<a class="order-title-link" href="{esc(card_href, quote=True)}">{title_html}</a>'
        fl_link_html = (f'<a class="source-link source-link-fl" href="{url}" target="_blank" '
                        f'rel="noopener noreferrer">Открыть заказ на FL.ru ↗</a>')
        refresh_return = (f'/order/{project_id.group(1)}?profile_id={quote(card_profile_id)}' if project_id else "/")
        refresh_action = (f'<form class="refresh-order-text" method="post" action="/refresh-order-text">'
                          f'<input type="hidden" name="url" value="{url}">'
                          f'<input type="hidden" name="profile_id" value="{html.escape(card_profile_id, quote=True)}">'
                          f'<input type="hidden" name="return_to" value="{html.escape(refresh_return, quote=True)}">'
                          f'<button type="submit">Обновить текст</button></form>'
                          if project_id and (order["url"].startswith("https://www.fl.ru/") or
                                             order["url"].startswith("https://fl.ru/")) else "")
        description_text = display_text
        description_html = (f'<details class="description-disclosure"><summary>'
                            f'<span class="description-preview">{esc(description_text)}</span>'
                            f'<span class="description-more">Показать полностью</span>'
                            f'<span class="description-less">Свернуть</span></summary>'
                            f'<div class="description-full">{esc(description_text)}</div></details>')
        rubric_badge = f'<span class="badge favorite-profile">{esc(card_profile["name"])}</span>' if favorites_view and favorites_all else ""
        source_tags = "".join(f'<span class="source-tag">Источник: {esc(label)}</span>'
                              for label in sorted(source_labels_by_order.get(order["url"], set())))
        cards.append(f'<article class="order-card" id="{esc(card_id, quote=True)}"><div class="card-top"><div class="card-title-block"><h2>{title_html}</h2><div class="source-actions">{fl_link_html}{refresh_action}</div>{text_refresh_notice}{text_version_control}</div>'
                     f'{favorite_action}<div class="badges"><span class="badge score">Приоритет {score if score is not None else "—"}</span>'
                     f'<span class="badge">{esc(decision_labels[order["decision_status"]])}</span></div></div>'
                     f'<p class="meta-line">{rubric_badge}<span>{esc(kind)}</span><span>{esc(order["source_category"] or "Рубрика не указана")}</span>{source_tags}'
                     f'<span>{esc(order["published_at"] or "Дата не указана")}</span>'
                     f'<span>Бюджет: {f"{budget:,} ₽".replace(",", " ") if budget is not None else "не указан"}</span></p>'
                     f'{"<p class=\"review-note\">Комментарий: " + esc(review_note) + "</p>" if review_note else ""}'
                     f'{description_html}'
                     f'{"<p class=\"flag\">Описание может быть обрезано. Проверьте полное задание.</p>" if truncated else ""}'
                     f'<p class="source-note">{esc(source_check)}</p>'
                     f'<div class="card-controls">{archive_action}{workflow_form}{materials}{details}{action}</div></article>')
    types = ("", *profile["type_rules"].keys(), "Не определён")
    options = "".join(f'<option value="{html.escape(t)}" {"selected" if t == selected else ""}>'
                      f'{html.escape(t or "Все типы")}</option>' for t in types)
    sorts = (("new", "Сначала новые"), ("priority", "Приоритет типа"),
             ("price_asc", "Цена: по возрастанию"), ("price_desc", "Цена: по убыванию"))
    sort_options = "".join(f'<option value="{key}" {"selected" if key == sort else ""}>{label}</option>'
                           for key, label in sorts)
    reviews = (("", "Все оценки"), ("unreviewed", "Не оценены"),
               ("interested", "Интересно"), ("deferred", "Под вопросом"),
               ("rejected", "Не подходят"))
    review_options = "".join(f'<option value="{key}" {"selected" if key == review else ""}>{label}</option>'
                             for key, label in reviews)
    rubric_options = "".join(
        f'<option value="{html.escape(key, quote=True)}" '
        f'{"selected" if key == profile_id else ""}>'
        f'{html.escape(value["name"])} · {counts.get(key, (0, 0))[0]}</option>'
        for key, value in settings["profiles"].items() if not value.get("archived"))
    landing_switch = (f'<div class="scope-switch"><span>Показать</span><nav class="segmented" aria-label="Фильтр заказов">'
                      f'<a class="{"selected" if landing_only else ""}" href="/?landing=1" aria-current="{"page" if landing_only else "false"}">По ключевым словам</a>'
                      f'<a class="{"selected" if not landing_only else ""}" href="/?landing=0" aria-current="{"page" if not landing_only else "false"}">Все заказы</a>'
                      f'</nav></div>')
    collected = query.get("collected", [""])[0]
    added = query.get("added", [""])[0]
    pages_count = query.get("pages", [""])[0]
    sources_count = query.get("sources", [""])[0]
    initial_skipped = query.get("initial_skipped", ["0"])[0]
    more_pages = query.get("more_pages", ["0"])[0] == "1"
    full_loaded = query.get("full_text_loaded", [""])[0]
    full_attempted = query.get("full_text_attempted", [""])[0]
    full_pending = query.get("full_text_pending", [""])[0]
    collection_notice = (f'<p class="collection-notice">Сбор завершён: найдено уникальных заказов — {html.escape(collected)}, '
                         f'новых добавлено — {html.escape(added)}; источников — {html.escape(sources_count)}, страниц — {html.escape(pages_count)}. '
                         f'{"На первом проходе пропущено карточек для теста курсора — " + html.escape(initial_skipped) + ". " if initial_skipped.isdigit() and int(initial_skipped) else ""}'
                         f'Полный текст загружен для {html.escape(full_loaded)} из {html.escape(full_attempted)} попыток; '
                         f'в очереди осталось {html.escape(full_pending)}.'
                         f'{"Достигнут лимит страниц: продолжение списка в этой версии не сохраняется." if more_pages else ""} '
                         f'Доступность полного текста всё равно проверь вручную.</p>'
                         if collected.isdigit() and added.isdigit() else "")
    collection_error = query.get("collection_error", [""])[0]
    collection_error_notice = (f'<p class="collection-error">Сбор не выполнен: {html.escape(collection_error)}</p>'
                               if collection_error else "")
    analysis_status = query.get("analysis_status", [""])[0]
    page_analysis_notice = ({
        "completed": '<p class="analysis-success-notice">Анализ завершён и сохранён в журнале обработки.</p>',
        "escalated": '<p class="analysis-escalation-notice">Анализ завершён и сохранён в журнале. Нужна ручная проверка результата.</p>',
        "failed": '<p class="collection-error">Повторный анализ не завершился. Подробности сохранены в журнале обработки.</p>',
    }.get(analysis_status, "") if requested_order_url is None else "")
    if requested_order_url:
        top = (f'<header class="hero"><p class="eyebrow">FL.ru · карточка заказа</p>'
               f'<h1>Решение по заказу</h1><p>Сохрани решение, комментарий и результат отклика здесь.</p></header>'
               f'<p><a class="back-link" href="/">← Вернуться к списку заказов</a></p>')
        workspace = f'<section class="workspace-head"><div><h2>{html.escape(profile["name"])}</h2><p>Решение сохраняется в этой рубрике.</p></div></section>'
        toolbar = '<p class="source-note">Перед откликом проверь актуальный статус заказа на FL.ru.</p>'
    elif archive_bucket:
        bucket_title = ("Избранное" if favorites_view else
                        "Выполненные" if archive_bucket == "completed" else "Не взяты в работу")
        if favorites_view:
            favorite_scope = "all" if favorites_all else profile_id
            archive_profile_options = ('<option value="all" selected>Все рубрики · '
                                       f'{favorites_count}</option>' if favorites_all else
                                       f'<option value="all">Все рубрики · {favorites_count}</option>')
            archive_profile_options += "".join(
                f'<option value="{html.escape(key, quote=True)}" {"selected" if key == profile_id and not favorites_all else ""}>'
                f'{html.escape(value["name"])} · {favorite_profile_counts[key]}</option>'
                for key, value in settings["profiles"].items())
            visible_favorites = favorites_count if favorites_all else favorite_profile_counts.get(profile_id, 0)
            nav_not_taken = (sum(value["not_taken"] for value in archive_profile_counts.values())
                             if favorites_all else archive_profile_counts[profile_id]["not_taken"])
            nav_completed = (sum(value["completed"] for value in archive_profile_counts.values())
                             if favorites_all else archive_profile_counts[profile_id]["completed"])
            filter_action = "/favorites"
            status_note = "Избранные заказы остаются здесь при ожидании ответа и в работе."
        else:
            favorite_scope = profile_id
            archive_profile_options = "".join(
                f'<option value="{html.escape(key, quote=True)}" {"selected" if key == profile_id else ""}>'
                f'{html.escape(value["name"])} · {archive_profile_counts[key][archive_bucket]}</option>'
                for key, value in settings["profiles"].items())
            visible_favorites = archive_counts[archive_bucket]
            nav_not_taken = archive_counts["not_taken"]
            nav_completed = archive_counts["completed"]
            filter_action = "/archive"
            status_note = "Архивные карточки остаются в базе и могут участвовать в персональном анализе."
        filter_hidden = (f'<input type="hidden" name="bucket" value="{archive_bucket}">' if not favorites_view else "")
        archive_profile_filter = (f'<form class="archive-profile-filter" action="{filter_action}">{filter_hidden}'
                                  f'<label>Рубрика<select name="profile_id" onchange="this.form.submit()">{archive_profile_options}</select></label></form>')
        archive_nav = (f'<nav class="tabs archive-tabs"><a class="add-tab" href="/">← Активные заказы</a>'
                       f'<a class="add-tab {"selected" if favorites_view else ""}" href="/favorites?profile_id={quote(favorite_scope)}">Избранное ({favorites_count})</a>'
                       f'<a class="add-tab {"selected" if archive_bucket == "not_taken" else ""}" href="/archive?bucket=not_taken&profile_id={quote(profile_id)}">Не взяты в работу ({nav_not_taken})</a>'
                       f'<a class="add-tab {"selected" if archive_bucket == "completed" else ""}" href="/archive?bucket=completed&profile_id={quote(profile_id)}">Выполненные ({nav_completed})</a></nav>')
        top = (f'<header class="hero"><p class="eyebrow">FL.ru · заказы</p>'
               f'<h1>{bucket_title}</h1><p>{"Сохраняй важные заказы и следи за их статусом в одном месте." if favorites_view else "Неактивные карточки сохранены для истории и анализа решений."}</p></header>'
               f'{archive_nav}')
        scope_name = "Все рубрики" if favorites_view and favorites_all else html.escape(profile["name"])
        workspace = (f'<section class="workspace-head"><div><h2>{bucket_title}</h2>'
                     f'<p>{visible_favorites} записей · {scope_name}</p></div>'
                     f'{archive_profile_filter}</section>')
        toolbar = f'<p class="source-note">{status_note}</p>'
    else:
        top = (f'<header class="hero"><p class="eyebrow">FL.ru · локальный анализ заказов</p>'
               f'<h1>Заказы по рубрикам</h1><p>Собирайте проекты, изучайте полные задания и отмечайте те, '
               f'которые стоит рассмотреть.</p></header>'
               f'<section class="rubric-switcher" aria-label="Выбор рубрики">'
               f'<form class="rubric-picker" method="post" action="/select-profile">'
               f'<input type="hidden" name="landing" value="{"1" if landing_only else "0"}">'
               f'<label for="active-rubric">Рубрика</label>'
               f'<select id="active-rubric" name="profile_id" onchange="this.form.submit()">{rubric_options}</select>'
               f'</form><div class="rubric-create-row"><a class="add-tab" href="/settings">+ Добавить рубрику</a></div></section>'
               f'<nav class="tabs workspace-nav" aria-label="Разделы">'
               f'<a class="add-tab" href="/archive?bucket=not_taken">Архив · не взяты ({archive_counts["not_taken"]})</a>'
               f'<a class="add-tab" href="/archive?bucket=completed">Выполненные ({archive_counts["completed"]})</a>'
                f'<a class="add-tab" href="/favorites?profile_id=all">Избранное ({favorites_count})</a>'
               f'<a class="add-tab" href="/results">Журнал обработки</a></nav>')
        workspace = (f'<section class="workspace-head"><div><h2>{html.escape(profile["name"])}</h2>'
                      f'<p>{active_count} активных заказов · {undecided_count} ещё не оценены вами · '
                     f'{"показаны заказы с ключевыми словами" if landing_only else "показаны все заказы"}</p></div>'
                     f'<a href="/settings">Настройки рубрики →</a></section>')
        toolbar = (f'<section class="toolbar"><div class="toolbar-actions">'
                   f'<form id="collection-form" method="post" action="/ingest"><button class="btn-primary" type="submit">Запустить сбор новых заказов</button></form>'
                   f'</div><div id="collection-progress" class="collection-progress" role="status" aria-live="polite"></div>'
                   f'{collection_notice}{collection_error_notice}{page_analysis_notice}<p class="source-note">Первый сбор проходит по доступным страницам каждого источника. При следующих сборах поиск новых публикаций останавливается на последнем сохранённом заказе отдельно для каждого источника. Одинаковая карточка из разных источников добавляется один раз. Полный текст загружается отдельно: до 20 карточек без текста за запуск; старые карточки тоже попадают в очередь. Проверь вручную полноту текста и тип записи на FL.ru.</p>'
                   f'{landing_switch}<form class="filters"><label>Тип сайта<select name="type" onchange="this.form.submit()">{options}</select></label>'
                   f'<label>Сортировка<select name="sort" onchange="this.form.submit()">{sort_options}</select></label>'
                   f'<label>Моя оценка<select name="review" onchange="this.form.submit()">{review_options}</select></label></form>'
                   f'<p class="source-note">Статус заказа здесь не проверен. Перед откликом откройте его на FL.ru.</p>'
                   f'<script>(function(){{const f=document.getElementById("collection-form"),s=document.getElementById("collection-progress");if(!f||!s)return;'
                   f'f.addEventListener("submit",async e=>{{e.preventDefault();const b=f.querySelector("button");b.disabled=true;b.textContent="Сбор выполняется…";'
                   f's.className="collection-progress is-running";s.textContent="Сервис получает страницы рубрики и по очереди загружает полные тексты. Не нажимайте кнопку повторно.";'
                   f'try{{const r=await fetch(f.action,{{method:"POST",headers:{{"X-Requested-With":"XMLHttpRequest"}},body:new FormData(f),credentials:"same-origin"}});'
                   f'const d=await r.json();if(!r.ok||!d.ok){{s.className="collection-progress is-error";s.textContent="Сбор не завершён. Проверьте доступность страницы рубрики FL.ru и повторите попытку.";'
                   f'if(d.details){{const x=document.createElement("details"),q=document.createElement("summary"),pre=document.createElement("pre");q.textContent="Технические подробности";pre.textContent=d.details;x.append(q,pre);s.append(x)}}b.disabled=false;b.textContent="Повторить сбор";return}}'
                   f'location.assign("/?collected="+encodeURIComponent(d.found)+"&added="+encodeURIComponent(d.added)+"&pages="+encodeURIComponent(d.pages)+"&sources="+encodeURIComponent(d.sources)+"&initial_skipped="+encodeURIComponent(d.initial_skipped)+"&more_pages="+(d.more_pages?"1":"0")+"&full_text_loaded="+encodeURIComponent(d.full_text_loaded)+"&full_text_attempted="+encodeURIComponent(d.full_text_attempted)+"&full_text_pending="+encodeURIComponent(d.full_text_pending));'
                   f'}}catch(_){{s.className="collection-progress is-error";s.textContent="Не удалось получить ответ сервиса. Обновите страницу и проверьте, появились ли новые заказы.";b.disabled=false;b.textContent="Повторить сбор"}}}});}})();</script>'
                   f'</section>')
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>{"Карточка заказа" if requested_order_url else "Заказы"} — {html.escape(profile["name"])}</title>'
            f'<style>{STYLE}</style><main class="app-shell {"detail-shell" if requested_order_url else ""}">{account_bar()}{top}{workspace}{toolbar}'
            f'<section class="orders-list">{"".join(cards) or "<p class=\"empty\">По выбранным фильтрам заказов пока нет.</p>"}</section>'
            f'</main></html>')


def ensure_review_column(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
    if "review_note" not in columns and columns:
        db.execute("ALTER TABLE orders ADD COLUMN review_note TEXT")


def account_bar():
    return (f'<nav class="account-bar"><span>Вошли как {html.escape(auth.username())}</span>'
            '<a href="/settings/api">Провайдеры и API</a>'
            '<form method="post" action="/logout"><button class="quiet-button">Выйти</button></form></nav>')


def auth_page(title, heading, description, fields, action, error=""):
    error_html = f'<p class="collection-error">{html.escape(error)}</p>' if error else ''
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>{html.escape(title)}</title><style>{STYLE}</style><main class="settings-layout auth-layout">'
            f'<header class="hero"><h1>{html.escape(heading)}</h1>'
            f'<p>{html.escape(description)}</p></header>{error_html}'
            f'<section class="settings-card"><form class="settings-form" method="post" action="{action}">{fields}'
            '<button class="btn-primary" type="submit">Продолжить</button></form></section></main></html>')


def setup_page(error=""):
    fields = ('<label class="field">Логин<input name="username" required minlength="3" maxlength="80" autocomplete="username"></label>'
              '<label class="field">Пароль<input type="password" name="password" required minlength="12" autocomplete="new-password"></label>'
              '<label class="field">Повтори пароль<input type="password" name="password_confirm" required minlength="12" autocomplete="new-password"></label>'
              '<p class="settings-help wide">Пароль защищает вход и шифрует API-ключи. Он не отправляется во внешние API. Запомни его: без него сохраненные ключи нельзя расшифровать.</p>')
    return auth_page("Первоначальная настройка", "Создай учетную запись", "Личный кабинет: свои заказы, рубрики, анализы и API-ключи.", fields, "/setup", error)


def login_page(error=""):
    return start_page(True, error)


def start_page(account_exists, error=""):
    error_html = f'<p class="collection-error">{html.escape(error)}</p>' if error else ''
    register_link = '<p class="register-prompt">Нет аккаунта? <a href="/register">Зарегистрироваться</a></p>'
    login_form = ('<section class="settings-card start-card"><h2>Вход</h2>'
                  '<p>Продолжи работу со своими рубриками и оценками заказов.</p>'
                  '<form class="settings-form" method="post" action="/login">'
                  '<label class="field wide">Логин<input name="username" required autocomplete="username"></label>'
                  '<label class="field wide">Пароль<input type="password" name="password" required autocomplete="current-password"></label>'
                  f'<button class="btn-primary" type="submit">Войти</button></form>{register_link}</section>')
    return ('<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>FL.ru — оценка заказов</title><style>' + STYLE + '</style>'
            '<main class="settings-layout start-layout"><header class="hero">'
            '<p class="eyebrow">FL.ru · помощник по оценке заказов</p>'
            '<h1>Находи подходящие проекты быстрее</h1>'
            '<p>Сервис собирает заказы из выбранных рубрик FL.ru, проверяет полный текст и вложения, '
            'а затем помогает оценить соответствие твоим критериям с помощью LLM.</p></header>'
            '<section class="start-features" aria-label="Возможности сервиса">'
            '<article><strong>Сбор по рубрикам</strong><span>Обновляй список проектов вручную.</span></article>'
            '<article><strong>Анализ и оценка</strong><span>Изучай требования, сроки, бюджет, риски и вопросы заказчику.</span></article>'
            '<article><strong>История решений</strong><span>Сохраняй оценки и выгружай журнал в Excel.</span></article></section>'
            f'{error_html}<section class="start-grid">{login_form}</section></main></html>')


def register_page(error=""):
    fields = ('<label class="field">Логин<input name="username" required minlength="3" maxlength="80" autocomplete="username"></label>'
              '<label class="field">Пароль<input type="password" name="password" required minlength="8" autocomplete="new-password"></label>'
              '<label class="field">Повтори пароль<input type="password" name="password_confirm" required minlength="8" autocomplete="new-password"></label>'
              '<p class="settings-help wide">Минимум 8 символов. Запомни пароль: он используется для шифрования API-ключей.</p>')
    page = auth_page("Регистрация", "Создать аккаунт", "Личный кабинет: свои заказы, рубрики, анализы и API-ключи.", fields, "/setup", error)
    return page.replace('</form></section></main></html>',
                        '</form><p class="register-prompt">Уже есть аккаунт? <a href="/">Войти</a></p></section></main></html>')


def provider_settings_page(query=None):
    query = query or {}
    view = auth.settings_view()
    esc = html.escape
    message = query.get("saved", [""])[0]
    status = '<p class="success-note">Настройки провайдеров сохранены. Ключи зашифрованы локально.</p>' if message else ''
    blocks = []
    for role, label in (("primary", "Основная модель"), ("backup", "Резервная модель")):
        item = view.get(role, {})
        provider = item.get("provider", "openai")
        choices = ''.join(f'<option value="{value}" {"selected" if provider == value else ""}>{name}</option>'
                          for value, name in (("openai", "OpenAI-совместимый API"), ("anthropic", "Anthropic")))
        key_status = "Ключ сохранен в зашифрованном виде" if item.get("key_saved") else "Ключ пока не задан"
        clear_key_button = (f'<button class="danger-button" type="submit" name="{role}_clear_key" value="on" '
                            f'onclick="return confirm(\'Удалить сохраненный API-ключ?\')">Удалить API-ключ</button>'
                            if item.get("key_saved") else "")
        action_buttons = f'<div class="provider-actions">{clear_key_button}</div>' if clear_key_button else ""
        test_result = query.get(f"test_{role}", [""])[0]
        if test_result == "ok":
            test_note = '<p class="api-test-result success">Проверка пройдена: ключ принят, модель ответила.</p>'
        elif test_result == "ok_default_temperature":
            test_note = '<p class="api-test-result success">Проверка пройдена. Модель ответила; температура — значение по умолчанию для этой модели.</p>'
        elif test_result:
            detail = "Ключ не задан" if test_result == "missing_key" else f"Проверка не пройдена: {html.escape(test_result)}"
            test_note = f'<p class="api-test-result error">{detail}</p>'
        else:
            test_note = ""
        blocks.append(f'<section class="settings-card provider-card"><h2>{label}</h2>'
                      f'<label class="field">Провайдер<select name="{role}_provider">{choices}</select></label>'
                      f'<label class="field">Модель<input name="{role}_model" required maxlength="160" value="{esc(item.get("model", ""), quote=True)}"></label>'
                      f'<label class="field wide">Базовый URL API *<input name="{role}_base_url" required value=""></label>'
                      f'<label class="field wide">Ключ API <small>· {esc(key_status)}</small>'
                      f'<input type="password" name="{role}_api_key" autocomplete="new-password" placeholder="Вставь новый ключ; сохраненный ключ не показывается"></label>'
                      f'{action_buttons}<div class="api-test-actions"><button class="api-test-button" type="button" data-api-test="{role}">Проверить ключ и модель</button>'
                      f'{test_note}</div></section>')
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>Провайдеры и API</title><style>{STYLE}</style><main class="settings-layout">{account_bar()}'
            '<header class="hero"><p class="eyebrow">Модели и резервирование</p><h1>Настройки API</h1>'
            '<p>Выбери основную и резервную модель. Провайдеры могут совпадать; у каждой роли своя модель, URL и ключ.</p></header>'
            '<p><a href="/">← Вернуться к заказам</a> · <a href="/settings">Настройки рубрик</a></p>'
            f'{status}<form class="api-settings-form" method="post" action="/save-api-settings">{"".join(blocks)}'
            '<button class="btn-primary api-settings-submit" type="submit">Сохранить настройки API</button></form>'
            '<p class="settings-help">Каждая кнопка проверяет только свою пару «ключ + модель» коротким запросом.</p>'
            '<script>document.addEventListener("click",async event=>{const button=event.target.closest("[data-api-test]");if(!button)return;const form=button.closest("form.api-settings-form");const data=new FormData(form);data.set("test_role",button.dataset.apiTest);for(const role of ["primary","backup"]){const previous=new URLSearchParams(location.search).get("test_"+role);if(previous)data.set("previous_test_"+role,previous)}button.disabled=true;button.textContent="Проверяем…";try{const response=await fetch("/test-api-settings",{method:"POST",body:new URLSearchParams(data),credentials:"same-origin"});if(response.redirected){location.assign(response.url)}else{location.reload()}}catch(_){button.disabled=false;button.textContent="Проверить ключ и модель";const note=document.createElement("p");note.className="api-test-result error";note.textContent="Не удалось выполнить проверку.";button.parentElement.append(note)}});</script>'
            '<p class="settings-help">Ключи шифруются паролем учетной записи и не отображаются после сохранения. Не вставляй пароль в поле API-ключа.</p></main></html>')


def profile_reference_count(profile_id):
    count = 0
    with sqlite3.connect(DB) as db:
        for table in ("profile_orders", "processing_log", "order_sources", "source_scan_state",
                      "profile_analyses", "profile_order_events"):
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not exists:
                continue
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "profile_id" in columns:
                count += db.execute(f"SELECT COUNT(*) FROM {table} WHERE profile_id=?", (profile_id,)).fetchone()[0]
    return count


def settings_page(selected_profile_id=None, status=""):
    data = load_profiles()
    selected_profile_id = selected_profile_id if selected_profile_id in data["profiles"] else data["active"]
    profile = data["profiles"][selected_profile_id]
    esc = html.escape
    choices = "".join(f'<option value="{esc(key)}" {"selected" if key == selected_profile_id else ""}>'
                      f'{esc(value["name"])}{" — в архиве" if value.get("archived") else ""}</option>'
                      for key, value in data["profiles"].items())
    has_data = profile_reference_count(selected_profile_id) > 0
    archived = bool(profile.get("archived"))
    active_profile_count = sum(1 for item in data["profiles"].values() if not item.get("archived"))
    can_delete = (not has_data and len(data["profiles"]) > 1
                  and (archived or selected_profile_id != data["active"] or active_profile_count > 1))
    management_label = "Вернуть из архива" if archived else "В архив"
    management_action = "unarchive" if archived else "archive"
    notice_text = {"archived": "Рубрика отправлена в архив.",
                   "restored": "Рубрика возвращена из архива.",
                   "deleted": "Пустая рубрика удалена."}.get(status, "")
    notice = f'<p class="success-note">{notice_text}</p>' if notice_text else ""
    delete_help = ("В рубрике сохранены заказы или история. Удаление недоступно; можно отправить её в архив."
                   if has_data else "Удалить можно только пустую рубрику. Последнюю активную рубрику удалить нельзя."
                   if not can_delete else "Удалить можно только пустую рубрику без заказов и записей журнала.")
    delete_control = ('<button type="button" class="btn-danger" data-open-delete-rubric>Удалить рубрику</button>'
                      if can_delete else
                      '<button type="button" class="btn-danger" disabled>Удалить рубрику</button>')
    fields = {
        "general": (("name", "Название рубрики", profile["name"]),),
        "source": (("category_urls", "Страницы категорий FL.ru: по одной ссылке на строке", "\n".join(profile.get("category_urls", [profile.get("category_url", "")] ))),
                   ("include_terms", "Ключевые слова для показа: по одному на строке", "\n".join(profile["include_terms"]))),
        "review": (("capabilities", "Что умеем делать: по одному на строке", "\n".join(profile["capabilities"])),),
        "types": (("type_rules", "Типы заказов и слова для определения: Тип=слово,слово", "\n".join(
                      f'{kind}={",".join(words)}' for kind,words in profile["type_rules"].items())),
                  ("priorities", "Приоритет типов: Тип=балл", "\n".join(f"{k}={v}" for k,v in profile["priorities"].items()))),
    }
    def render_fields(group):
        return "".join(f'<label class="field {"wide" if key in ("type_rules", "priorities") else ""}">'
                       f'{esc(label)}<textarea name="{key}" rows="{5 if key in ("type_rules", "priorities") else 3}">'
                       f'{esc(value)}</textarea></label>' for key,label,value in fields[group])
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>Настройки рубрик</title><style>{STYLE}</style><main class="settings-layout">{account_bar()}'
            f'<header class="hero"><p class="eyebrow">Источники и критерии</p><h1>Настройки рубрик</h1>'
             f'<p>Настройки разделены по этапам: откуда брать заказы, какие показывать и как оценивать.</p></header>'
            f'<p><a href="/">← Вернуться к заказам</a></p>'
            f'{notice}<section class="settings-card"><h2>Рубрики</h2><div class="settings-actions">'
            f'<form method="get" action="/settings"><select class="settings-select" name="profile_id">{choices}</select>'
            f'<button>Открыть настройки</button></form>'
            f'<form method="post" action="/create-profile"><input type="hidden" name="action" value="create">'
            f'<button type="submit">+ Создать рубрику</button></form>'
             f'</div><p class="settings-help">Активные рубрики видны во вкладках заказов. Архивные доступны здесь для восстановления.</p>'
             f'<div class="rubric-management"><form method="post" action="/manage-profile">'
             f'<input type="hidden" name="profile_id" value="{esc(selected_profile_id, quote=True)}">'
             f'<input type="hidden" name="operation" value="{management_action}">'
             f'<button type="submit">{management_label}</button></form>{delete_control}'
             f'<span class="settings-help">{delete_help}</span></div></section>'
             f'<form class="settings-form rubric-settings-form" method="post" action="/save-settings">'
             f'<input type="hidden" name="profile_id" value="{esc(selected_profile_id, quote=True)}">'
             f'<section class="settings-card"><h2>Общие</h2>{render_fields("general")}</section>'
             f'<section class="settings-card"><h2>Источники и отбор</h2><p class="settings-help">Можно указать несколько страниц категорий FL.ru — по одной на строке. Сервис собирает публикации со всех страниц, а одинаковая карточка попадает в список один раз с метками источников. В категориях встречаются заказы и вакансии; перед оценкой проверь тип публикации на FL.ru.</p>{render_fields("source")}</section>'
            f'<section class="settings-card"><h2>Возможности</h2><p class="settings-help">Список помогает описать, какие задачи и функции тебе уже по силам.</p>{render_fields("review")}</section>'
             f'<section class="settings-card"><h2>Типы и приоритеты</h2><p class="settings-help">Сначала задаются слова для определения типа, затем баллы приоритета для этих типов.</p>{render_fields("types")}</section>'
             f'<div class="settings-submit-row"><button>Сохранить настройки</button></div></form>'
             f'<p class="settings-help">Ключи API задаются отдельно в настройках провайдеров. Новая рубрика получает собственную выборку заказов и оценки.</p>'
             f'<dialog class="confirm-dialog" id="delete-rubric-dialog"><form method="post" action="/manage-profile">'
             f'<input type="hidden" name="profile_id" value="{esc(selected_profile_id, quote=True)}">'
             f'<input type="hidden" name="operation" value="delete"><h2>Удалить пустую рубрику?</h2>'
             f'<p>Настройки этой рубрики будут удалены. Удалить рубрику с заказами или историей нельзя.</p>'
             f'<div class="settings-actions"><button type="button" data-close-delete-rubric>Отмена</button>'
             f'<button type="submit" class="btn-danger">Удалить</button></div></form></dialog>'
             f'<script>const d=document.getElementById("delete-rubric-dialog");document.querySelector("[data-open-delete-rubric]")?.addEventListener("click",()=>d.showModal());document.querySelector("[data-close-delete-rubric]")?.addEventListener("click",()=>d.close());</script>'
             f'</main></html>')


class Handler(BaseHTTPRequestHandler):
    def end_headers(self):
        # Private pages and exports must not survive a switch of accounts in cache.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        # HTTP reason phrases are Latin-1; localized details belong in the body.
        if message and not message.isascii():
            explain, message = message, None
        super().send_error(code, message, explain)

    @request_scope
    def do_POST(self):
        if self.path not in ("/setup", "/login", "/logout", "/save-api-settings", "/test-api-settings", "/analyze", "/ingest", "/review", "/workflow", "/archive-state", "/favorite-toggle", "/save-settings", "/create-profile", "/manage-profile",
                             "/select-profile", "/save-full-text", "/fetch-full-page", "/refresh-order-text",
                             "/upload", "/fetch-attachment"):
            self.send_error(404)
            return
        origin = self.headers.get("Origin", "")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            self.send_error(403)
            return
        if self.path in ("/setup", "/login"):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length < 16384:
                    raise ValueError("Проверь заполнение формы.")
                form = parse_qs(self.rfile.read(length).decode("utf-8"))
                if self.path == "/setup":
                    password = form.get("password", [""])[0]
                    if password != form.get("password_confirm", [""])[0]:
                        raise ValueError("Пароли не совпадают.")
                    token = auth.setup(form.get("username", [""])[0], password)
                else:
                    token = auth.login(form.get("username", [""])[0], form.get("password", [""])[0])
            except ValueError as exc:
                page_html = register_page(str(exc)) if self.path == "/setup" else start_page(auth.is_initialized(), str(exc))
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(page_html.encode("utf-8"))
                return
            self.send_response(303)
            self.send_header("Set-Cookie", f"{auth.SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={auth.SESSION_SECONDS}")
            self.send_header("Location", "/")
            self.end_headers()
            return
        if self.path == "/logout":
            auth.logout(self.headers.get("Cookie", ""))
            self.send_response(303)
            self.send_header("Set-Cookie", f"{auth.SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if not auth.session_valid(self.headers.get("Cookie", "")):
            self.send_response(303)
            self.send_header("Location", "/setup" if not auth.is_initialized() else "/login")
            self.end_headers()
            return
        if self.path == "/test-api-settings":
            from auth import provider_profiles
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length < 16384:
                self.send_error(400)
                return
            form = parse_qs(self.rfile.read(length).decode("utf-8"))
            role = form.get("test_role", [""])[0]
            if role not in ("primary", "backup"):
                self.send_error(400)
                return
            config = next(item for item in provider_profiles() if item.get("role") == role)
            posted_key = form.get(f"{role}_api_key", [""])[0].strip()
            config["api_key"] = posted_key or config.get("api_key", "")
            config["model"] = form.get(f"{role}_model", [config.get("model", "")])[0].strip()
            config["base_url"] = form.get(f"{role}_base_url", [""])[0].strip() or config.get("base_url", "")
            config["provider"] = form.get(f"{role}_provider", [config.get("provider", "")])[0]
            result = "missing_key"
            if config.get("api_key"):
                try:
                    if config.get("provider") == "openai":
                        from openai import OpenAI
                        client = OpenAI(api_key=config["api_key"], base_url=config.get("base_url") or None,
                                        timeout=25, max_retries=0)
                        response = client.chat.completions.create(
                            model=config["model"],
                            messages=[{"role": "user", "content": 'Ответь только JSON: {"ok":true}'}],
                            response_format={"type": "json_object"}, temperature=0.2, max_tokens=16)
                        content = response.choices[0].message.content or ""
                        valid = json.loads(content).get("ok") is True
                    elif config.get("provider") == "anthropic":
                        from anthropic import Anthropic
                        from analyze_order import anthropic_create_message
                        client = Anthropic(api_key=config["api_key"], base_url=config.get("base_url") or None,
                                           timeout=25, max_retries=0)
                        response, temperature_mode = anthropic_create_message(client,
                            model=config["model"], max_tokens=8,
                            messages=[{"role": "user", "content": "Ответь только OK"}])
                        valid = any(block.type == "text" and block.text.strip()
                                    for block in response.content)
                    else:
                        raise ValueError("Unknown provider")
                    result = ("ok_default_temperature" if config.get("provider") == "anthropic"
                              and temperature_mode == "default" else "ok") if valid else "empty_response"
                except Exception as exc:
                    status_code = getattr(exc, "status_code", None)
                    result = f"HTTP {status_code}" if status_code else type(exc).__name__
            results = {}
            for prior_role in ("primary", "backup"):
                previous = form.get(f"previous_test_{prior_role}", [""])[0]
                if re.fullmatch(r"(?:ok|ok_default_temperature|missing_key|empty_response|HTTP \d{3}|[A-Za-z][A-Za-z0-9]+)", previous):
                    results[f"test_{prior_role}"] = previous
            results[f"test_{role}"] = result
            self.send_response(303)
            self.send_header("Location", "/settings/api?" + urlencode(results))
            self.end_headers()
            return
        if self.path == "/ingest":
            is_ajax = self.headers.get("X-Requested-With") == "XMLHttpRequest"
            try:
                settings = load_profiles()
                profile_id = settings["active"]
                profile = settings["profiles"][profile_id]
                category_urls = profile.get("category_urls") or ([profile["category_url"]] if profile.get("category_url") else [])
                if not category_urls:
                    raise ValueError("Добавь хотя бы одну страницу FL.ru в настройках рубрики")
                projects = {}
                source_map = {}
                scan_state_updates = {}
                page_count = 0
                initial_skipped_count = 0
                has_more_pages = False
                for category_url in category_urls:
                    with sqlite3.connect(DB) as db:
                        ensure_order_sources(db)
                        scan_state = db.execute("""SELECT latest_order_url,initial_scan_completed
                            FROM source_scan_state WHERE profile_id=? AND source_url=?""",
                                                (profile_id, category_url)).fetchone()
                        already_seen = {row[0] for row in db.execute("""SELECT order_url FROM order_sources
                            WHERE profile_id=? AND source_url=?""", (profile_id, category_url))}
                    anchor_url = scan_state[0] if scan_state and scan_state[1] else None
                    category_pages, source_has_more = fetch_category_pages(
                        category_url, stop_order_urls={anchor_url} if anchor_url else None)
                    page_count += len(category_pages)
                    has_more_pages = has_more_pages or source_has_more
                    source_projects = parse_category_pages(category_pages)
                    is_initial_scan = not (scan_state and scan_state[1])
                    skip_first = int(profile.get("initial_skip_first", 0)) if is_initial_scan else 0
                    if skip_first > 0 and category_pages:
                        first_page_projects = parse_category_pages(category_pages[:1])
                        skipped_urls = set(list(first_page_projects)[:skip_first])
                        initial_skipped_count += len(skipped_urls)
                        source_projects = {url: title for url, title in source_projects.items()
                                           if url not in skipped_urls}
                    new_source_projects = {url: title for url, title in source_projects.items()
                                           if url not in already_seen}
                    for project_url, title in new_source_projects.items():
                        projects.setdefault(project_url, title)
                        source_map.setdefault(project_url, set()).add(category_url)
                    latest_order_url = next(iter(new_source_projects), anchor_url)
                    scan_state_updates[category_url] = (latest_order_url, 1)
                found_count, added_count = import_projects(projects, DB, profile_id)
                with sqlite3.connect(DB) as db:
                    ensure_documents(db)
                    ensure_order_sources(db)
                    for order_url, source_urls in source_map.items():
                        for source_url in source_urls:
                            db.execute("""INSERT INTO order_sources(order_url,profile_id,source_url,source_label)
                                VALUES (?,?,?,?) ON CONFLICT(order_url,profile_id,source_url) DO UPDATE SET
                                last_seen_at=CURRENT_TIMESTAMP""", (order_url, profile_id, source_url, source_label(source_url)))
                    for source_url, (latest_order_url, initial_complete) in scan_state_updates.items():
                        db.execute("""INSERT INTO source_scan_state
                            (profile_id,source_url,latest_order_url,initial_scan_completed)
                            VALUES (?,?,?,?) ON CONFLICT(profile_id,source_url) DO UPDATE SET
                            latest_order_url=coalesce(excluded.latest_order_url,source_scan_state.latest_order_url),
                            initial_scan_completed=excluded.initial_scan_completed,
                            last_scanned_at=CURRENT_TIMESTAMP""",
                                   (profile_id, source_url, latest_order_url, initial_complete))
                    db.execute("""CREATE TABLE IF NOT EXISTS full_page_fetch_attempts (
                        order_url TEXT PRIMARY KEY, attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        error TEXT)""")
                    missing_count = db.execute("""SELECT COUNT(DISTINCT o.url)
                        FROM orders o JOIN profile_orders po ON po.url=o.url
                        LEFT JOIN order_documents d ON d.order_url=o.url AND d.kind='full_text'
                        WHERE po.profile_id=? AND d.id IS NULL""", (profile_id,)).fetchone()[0]
                    missing = [row[0] for row in db.execute("""SELECT o.url
                        FROM orders o JOIN profile_orders po ON po.url=o.url
                        LEFT JOIN order_documents d ON d.order_url=o.url AND d.kind='full_text'
                        LEFT JOIN full_page_fetch_attempts a ON a.order_url=o.url
                        WHERE po.profile_id=? AND d.id IS NULL
                        GROUP BY o.url ORDER BY COALESCE(a.attempted_at,''),o.url LIMIT 20""", (profile_id,))]
                attempted_count = 0
                full_text_count = 0
                for url in missing:
                    attempted_count += 1
                    try:
                        fetch_full_page(url)
                        full_text_count += 1
                        error = None
                    except Exception as exc:
                        error = f"{type(exc).__name__}: {exc}"[:500]
                    with sqlite3.connect(DB) as db:
                        db.execute("""INSERT INTO full_page_fetch_attempts(order_url,attempted_at,error)
                            VALUES (?,CURRENT_TIMESTAMP,?) ON CONFLICT(order_url) DO UPDATE SET
                            attempted_at=CURRENT_TIMESTAMP,error=excluded.error""", (url, error))
                pending_count = max(0, missing_count - attempted_count)
                # On this profile, the current collection and source badges represent
                # the union of all configured pages. Keyword matching stays an optional
                # view filter, so empty include_terms means "show everything".
            except Exception as exc:
                if is_ajax:
                    payload = json.dumps({"ok": False, "details": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(303)
                self.send_header("Location", f"/?collection_error={quote(str(exc)[:400])}")
                self.end_headers()
                return
            if is_ajax:
                payload = json.dumps({"ok": True, "found": found_count, "added": added_count,
                                      "pages": page_count, "sources": len(category_urls), "more_pages": has_more_pages,
                                      "initial_skipped": initial_skipped_count,
                                      "full_text_loaded": full_text_count, "full_text_attempted": attempted_count,
                                      "full_text_pending": pending_count}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(303)
            self.send_header("Location", f"/?collected={found_count}&added={added_count}&pages={page_count}&sources={len(category_urls)}&initial_skipped={initial_skipped_count}&more_pages={int(has_more_pages)}&full_text_loaded={full_text_count}&full_text_attempted={attempted_count}&full_text_pending={pending_count}")
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        limit = 8_500_000 if self.path == "/upload" else 120_000 if self.path == "/save-full-text" else 16384
        if not 0 < length < limit:
            self.send_error(400)
            return
        body = self.rfile.read(length)
        if self.path == "/upload":
            content_type = self.headers.get("Content-Type", "")
            if not content_type.startswith("multipart/form-data;"):
                self.send_error(400)
                return
            message = BytesParser(policy=email_policy).parsebytes(
                b"Content-Type: " + content_type.encode("ascii", "ignore") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
            fields = {part.get_param("name", header="content-disposition"): part
                      for part in message.iter_parts()}
            try:
                url = fields["url"].get_content().strip()
                part = fields["file"]
                status = add_attachment(url, part.get_filename() or "", part.get_payload(decode=True) or b"")
            except Exception as exc:
                self.send_error(400, f"Вложение не обработано: {type(exc).__name__}: {exc}")
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        form = parse_qs(body.decode("utf-8"))
        if self.path == "/manage-profile":
            try:
                settings = load_profiles()
                profile_id = form.get("profile_id", [""])[0]
                operation = form.get("operation", [""])[0]
                profile = settings["profiles"].get(profile_id)
                if not profile:
                    raise ValueError("Рубрика не найдена")
                if operation == "archive":
                    if profile.get("archived"):
                        raise ValueError("Рубрика уже в архиве")
                    active_ids = [key for key, item in settings["profiles"].items()
                                  if not item.get("archived") and key != profile_id]
                    if not active_ids:
                        raise ValueError("Нельзя архивировать последнюю активную рубрику")
                    profile["archived"] = True
                    if settings["active"] == profile_id:
                        settings["active"] = active_ids[0]
                    status = "archived"
                elif operation == "unarchive":
                    if not profile.get("archived"):
                        raise ValueError("Рубрика уже активна")
                    profile["archived"] = False
                    status = "restored"
                elif operation == "delete":
                    if profile_reference_count(profile_id):
                        raise ValueError("В рубрике есть заказы или история. Сначала отправь её в архив")
                    if len(settings["profiles"]) <= 1:
                        raise ValueError("Нельзя удалить последнюю рубрику")
                    if settings["active"] == profile_id and not any(
                            key != profile_id and not item.get("archived")
                            for key, item in settings["profiles"].items()):
                        raise ValueError("Нельзя удалить последнюю активную рубрику")
                    del settings["profiles"][profile_id]
                    if settings["active"] == profile_id:
                        settings["active"] = next(key for key, item in settings["profiles"].items()
                                                  if not item.get("archived"))
                    status = "deleted"
                else:
                    raise ValueError("Неизвестное действие")
                save_profiles(settings)
            except (ValueError, StopIteration) as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", f"/settings?rubric_status={status}")
            self.end_headers()
            return
        if self.path == "/save-api-settings":
            try:
                auth.save_provider_settings({key: values[-1] for key, values in form.items()})
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", "/settings/api?saved=1")
            self.end_headers()
            return
        if self.path == "/review":
            try:
                settings = load_profiles()
                profile_id = form.get("profile_id", [""])[0]
                url = form.get("url", [""])[0]
                return_to = form.get("return_to", ["/"])[0]
                status = form.get("status", [""])[0]
                note = form.get("note", [""])[0].strip()
                if profile_id != settings["active"] or status not in ("unreviewed", "interested", "deferred", "rejected") or len(note) > 500:
                    raise ValueError("Некорректная оценка или рубрика")
                with sqlite3.connect(DB) as db:
                    cursor = db.execute("""UPDATE profile_orders SET review_status=?,review_note=?
                        WHERE profile_id=? AND url=?""", (status, note, profile_id, url))
                    if cursor.rowcount != 1:
                        raise ValueError("Заказ не найден в выбранной рубрике")
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        if self.path == "/favorite-toggle":
            try:
                settings = load_profiles()
                profile_id = form.get("profile_id", [""])[0]
                url = form.get("url", [""])[0]
                return_to = form.get("return_to", ["/"])[0]
                if profile_id not in settings["profiles"] or not valid_return_to(return_to):
                    raise ValueError("Некорректная рубрика или адрес возврата")
                with sqlite3.connect(DB) as db:
                    ensure_profile_orders(db)
                    row = db.execute("SELECT is_favorite FROM profile_orders WHERE profile_id=? AND url=?",
                                     (profile_id, url)).fetchone()
                    if row is None:
                        raise ValueError("Заказ не найден в выбранной рубрике")
                    db.execute("UPDATE profile_orders SET is_favorite=? WHERE profile_id=? AND url=?",
                               (0 if row[0] else 1, profile_id, url))
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", return_to)
            self.end_headers()
            return
        if self.path == "/archive-state":
            try:
                settings = load_profiles()
                profile_id = form.get("profile_id", [""])[0]
                url = form.get("url", [""])[0]
                archive_status = form.get("archive_status", [""])[0]
                return_to = form.get("return_to", ["/"])[0]
                if profile_id not in settings["profiles"] or archive_status not in ("active", "not_taken"):
                    raise ValueError("Некорректная рубрика или состояние архива")
                if not valid_return_to(return_to):
                    raise ValueError("Некорректный адрес возврата")
                with sqlite3.connect(DB) as db:
                    ensure_profile_orders(db)
                    before = db.execute("""SELECT decision_status,response_status,work_status,review_note,archive_status
                        FROM profile_orders WHERE profile_id=? AND url=?""", (profile_id, url)).fetchone()
                    if not before:
                        raise ValueError("Заказ не найден в выбранной рубрике")
                    if before[4] != archive_status:
                        db.execute("UPDATE profile_orders SET archive_status=? WHERE profile_id=? AND url=?",
                                   (archive_status, profile_id, url))
                        db.execute("""INSERT INTO profile_order_events
                            (profile_id,order_url,decision_status,response_status,work_status,review_note,archive_status)
                            VALUES (?,?,?,?,?,?,?)""", (profile_id, url, *before[:4], archive_status))
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", return_to)
            self.end_headers()
            return
        if self.path == "/workflow":
            decisions = {"considering", "rejected", "applied"}
            responses = {"not_sent", "pending", "no_reply", "client_rejected", "hired", "withdrawn"}
            work_states = {"not_started", "in_progress", "completed", "problem", "cancelled"}
            try:
                settings = load_profiles()
                profile_id = form.get("profile_id", [""])[0]
                url = form.get("url", [""])[0]
                return_to = form.get("return_to", ["/"])[0]
                decision, response, work = (form.get(key, [""])[0] for key in ("decision", "response", "work"))
                note = form.get("note", [""])[0].strip()
                if profile_id not in settings["profiles"] or decision not in decisions or response not in responses or work not in work_states or len(note) > 500:
                    raise ValueError("Некорректный статус или рубрика")
                if decision != "applied" and response != "not_sent":
                    raise ValueError("Результат отклика можно указать после отправки отклика")
                if response != "hired" and work != "not_started":
                    raise ValueError("Результат работы указывается после выбора исполнителя")
                if not valid_return_to(return_to):
                    raise ValueError("Некорректный адрес возврата")
                with sqlite3.connect(DB) as db:
                    ensure_profile_orders(db)
                    before = db.execute("SELECT decision_status,response_status,work_status,review_note,archive_status FROM profile_orders WHERE profile_id=? AND url=?",
                                        (profile_id, url)).fetchone()
                    if not before:
                        raise ValueError("Заказ не найден в рубрике")
                    after = (decision, response, work, note)
                    if before[:4] != after:
                        archive_status = before[4]
                        if ((before[0] == "rejected" and decision != "rejected") or
                            (before[1] in ("no_reply", "client_rejected", "withdrawn") and response not in ("no_reply", "client_rejected", "withdrawn")) or
                            (before[2] == "cancelled" and work != "cancelled")):
                            archive_status = "active"
                        db.execute("""UPDATE profile_orders SET decision_status=?,response_status=?,work_status=?,
                            review_note=?,review_status=?,archive_status=? WHERE profile_id=? AND url=?""",
                                   (*after[:3], note, {"rejected":"rejected","considering":"deferred","applied":"interested"}[decision], archive_status, profile_id, url))
                        db.execute("""INSERT INTO profile_order_events
                            (profile_id,order_url,decision_status,response_status,work_status,review_note,archive_status)
                            VALUES (?,?,?,?,?,?,?)""", (profile_id, url, *after, archive_status))
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", return_to)
            self.end_headers()
            return
        if self.path == "/refresh-order-text":
            url = form.get("url", [""])[0]
            profile_id = form.get("profile_id", [""])[0]
            return_to = form.get("return_to", ["/"])[0]
            settings = load_profiles()
            project_id = re.search(r"/projects/(\d+)/", url)
            if (profile_id not in settings["profiles"] or not valid_return_to(return_to) or
                    not project_id or not re.search(rf"^/order/{project_id.group(1)}\?profile_id=", return_to)):
                self.send_error(400, "Некорректный заказ или адрес возврата")
                return
            try:
                with sqlite3.connect(DB) as db:
                    if not db.execute("SELECT 1 FROM profile_orders WHERE profile_id=? AND url=?",
                                      (profile_id, url)).fetchone():
                        raise ValueError("Заказ не найден в выбранной рубрике")
                refreshed = fetch_full_page(url, return_details=True)
                status = "updated" if refreshed["changed"] else "same"
                version_key = f'tv_{project_id.group(1)}_{profile_id}'
                params = {"text_refresh": status, version_key: str(refreshed["version"])}
            except Exception as exc:
                print(f"Не удалось обновить текст FL.ru: {type(exc).__name__}: {exc}")
                params = {"text_refresh": "failed"}
            separator = "&" if "?" in return_to else "?"
            self.send_response(303)
            self.send_header("Location", f"{return_to}{separator}{urlencode(params)}")
            self.end_headers()
            return
        if self.path == "/fetch-full-page":
            try:
                url = form.get("url", [""])[0]
                with sqlite3.connect(DB) as db:
                    if not db.execute("SELECT 1 FROM orders WHERE url=?", (url,)).fetchone():
                        raise ValueError("Заказ не найден")
                    ensure_documents(db)
                    if db.execute("SELECT 1 FROM order_documents WHERE order_url=? AND kind='full_text'", (url,)).fetchone():
                        raise ValueError("Полный текст уже сохранён; автоматическая загрузка не заменяет его")
                fetch_full_page(url)
            except Exception as exc:
                self.send_error(400, f"Не удалось получить страницу: {type(exc).__name__}: {exc}")
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        if self.path == "/fetch-attachment":
            try:
                fetch_attachment(form.get("url", [""])[0], form.get("attachment_url", [""])[0])
            except Exception as exc:
                self.send_error(400, f"Не удалось скачать вложение: {type(exc).__name__}: {exc}")
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        if self.path == "/save-full-text":
            try:
                save_full_text(form.get("url", [""])[0], form.get("text", [""])[0])
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        if self.path in ("/save-settings", "/create-profile", "/select-profile"):
            try:
                settings = load_profiles()
                if self.path == "/create-profile":
                    profile_id = uuid.uuid4().hex[:12]
                    settings["profiles"][profile_id] = {
                        "name": "Новая ниша", "category_url": "", "category_urls": [],
                        "include_terms": [], "capabilities": [],
                        "type_rules": {}, "priorities": {}, "archived": False}
                    settings["active"] = profile_id
                elif self.path == "/select-profile":
                    profile_id = form.get("profile_id", [""])[0]
                    if profile_id not in settings["profiles"] or settings["profiles"][profile_id].get("archived"):
                        raise ValueError("Неизвестный профиль")
                    settings["active"] = profile_id
                else:
                    profile_id = form.get("profile_id", [settings["active"]])[0]
                    if profile_id not in settings["profiles"]:
                        raise ValueError("Неизвестный профиль")
                    profile = settings["profiles"][profile_id]
                    fields = {key: form.get(key, [""])[0].strip() for key in
                              ("name", "category_urls", "include_terms", "capabilities", "type_rules", "priorities")}
                    if not fields["name"]:
                        raise ValueError("Укажите название ниши")
                    category_urls = lines(fields["category_urls"])
                    if not category_urls:
                        raise ValueError("Добавь хотя бы одну страницу FL.ru")
                    for category_url in category_urls:
                        from urllib.parse import urlparse
                        parsed = urlparse(category_url)
                        if parsed.scheme != "https" or parsed.hostname not in ("fl.ru", "www.fl.ru") or not parsed.path.startswith("/projects/category/"):
                            raise ValueError("Нужны HTTPS-ссылки на страницы категорий FL.ru")
                    priorities = {}
                    type_rules = {}
                    for line in lines(fields["type_rules"]):
                        kind, separator, words = line.partition("=")
                        if not separator or not kind.strip() or not lines(words.replace(",", "\n")):
                            raise ValueError("Типы задаются как Тип=слово,слово")
                        type_rules[kind.strip()] = lines(words.replace(",", "\n"))
                    for line in lines(fields["priorities"]):
                        kind, separator, score = line.partition("=")
                        if not separator or not kind.strip() or not score.strip().isdigit():
                            raise ValueError("Приоритеты задаются как Тип=целый балл")
                        priorities[kind.strip()] = int(score.strip())
                    profile.update(name=fields["name"], category_url=category_urls[0], category_urls=category_urls,
                                   include_terms=lines(fields["include_terms"]),
                                   capabilities=lines(fields["capabilities"]), type_rules=type_rules,
                                   priorities=priorities)
                save_profiles(settings)
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            self.send_response(303)
            destination = "/" if self.path == "/select-profile" else "/settings"
            if self.path == "/save-settings":
                destination = f"/settings?profile_id={quote(profile_id)}"
            if self.path == "/select-profile":
                landing_mode = form.get("landing", ["1"])[0]
                destination = "/?landing=0" if landing_mode == "0" else "/?landing=1"
            self.send_header("Location", destination)
            self.end_headers()
            return
        url = form.get("url", [""])[0]
        settings = load_profiles()
        profile_id = form.get("profile_id", [settings["active"]])[0]
        return_to = form.get("return_to", ["/"])[0]
        if profile_id not in settings["profiles"] or not valid_return_to(return_to):
            self.send_error(400, "Некорректная рубрика или адрес возврата")
            return
        source = ""
        source_text_version = None
        try:
            with sqlite3.connect(DB) as db:
                ensure_profile_orders(db)
                ensure_documents(db)
                if not db.execute("SELECT 1 FROM profile_orders WHERE profile_id=? AND url=?", (profile_id, url)).fetchone():
                    raise ValueError("Заказ не найден в выбранной рубрике")
                row = db.execute("SELECT title,description FROM orders WHERE url=?", (url,)).fetchone()
                if row is None:
                    self.send_error(404)
                    return
                source = f"{row[0]}\n\n{row[1]}"
                page_saved = db.execute("SELECT 1 FROM order_documents WHERE order_url=? AND kind='full_text'", (url,)).fetchone()
                requested_text_version = form.get("source_text_version", [""])[0].strip()
                if requested_text_version:
                    if not requested_text_version.isdigit() or int(requested_text_version) < 1:
                        raise ValueError("Некорректная версия текста задания")
                    source_text_version = int(requested_text_version)
                else:
                    latest_text_version = db.execute("SELECT max(version) FROM order_text_versions WHERE order_url=?", (url,)).fetchone()[0]
                    source_text_version = latest_text_version or None
            if not page_saved:
                fetch_full_page(url)
                if source_text_version is None:
                    with sqlite3.connect(DB) as db:
                        source_text_version = db.execute("SELECT max(version) FROM order_text_versions WHERE order_url=?", (url,)).fetchone()[0]
            with sqlite3.connect(DB) as db:
                row = db.execute("SELECT title,description FROM orders WHERE url=?", (url,)).fetchone()
                source, full, attached = analysis_source(db, url, row[0], row[1], text_version=source_text_version)
                validate_analysis_material(source, full, attached)
                ensure_profile_analyses(db)
                ensure_processing_log(db)
                examples = similar_feedback(db, profile_id, url, row[0], source)
                context = (format_feedback(examples) if examples else
                           "Подходящих прошлых решений в этой рубрике пока нет. "
                           "Не делай персональный вывод без таких примеров; верни recommendation='clarify', "
                           "объясни отсутствие истории, evidence пустую строку и reference_urls пустой список.")
                result = analyze_text(source, feedback_context=context,
                                      allowed_references=[item["url"] for item in examples],
                                      category=load_profiles()["profiles"][profile_id]["name"])
                result["feedback_examples"] = examples
                result["source_completeness"] = "full_text" if full else "incomplete"
                result["attachment_count"] = attached
                result["source_text_version"] = source_text_version
                if result.get("analysis_error"):
                    # Keep the last valid analysis visible; the failed attempt is still audited below.
                    db.execute("UPDATE orders SET analysis_error=? WHERE url=?",
                               (str(result["analysis_error"])[:500], url))
                else:
                    ensure_profile_analyses(db)
                    db.execute("""INSERT INTO profile_analyses(profile_id,order_url,analysis_json,updated_at)
                        VALUES (?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(profile_id,order_url) DO UPDATE SET
                        analysis_json=excluded.analysis_json,updated_at=CURRENT_TIMESTAMP""",
                               (profile_id, url, json.dumps(result, ensure_ascii=False)))
                    generic = dict(result)
                    generic.pop("fit_assessment", None)
                    generic.pop("feedback_examples", None)
                    db.execute("UPDATE orders SET analysis_json=?,analysis_error=NULL WHERE url=?",
                               (json.dumps(generic, ensure_ascii=False), url))
                status = ("error" if result.get("analysis_error") else
                          "escalated" if result.get("escalate") else "completed")
                db.execute("""INSERT INTO processing_log(profile_id,order_url,source_text,result_json,status,error,source_text_version)
                    VALUES (?,?,?,?,?,?,?)""",
                           (profile_id, url, source, json.dumps(result, ensure_ascii=False), status,
                            result.get("analysis_error"), source_text_version))
        except Exception as exc:
            from analyze_order import safe_result
            result = safe_result(load_profiles()["profiles"].get(profile_id, {}).get("name", ""), str(exc))
            result["analysis_error"] = str(exc)[:2000]
            with sqlite3.connect(DB) as db:
                ensure_profile_analyses(db)
                ensure_documents(db)
                ensure_processing_log(db)
                db.execute("UPDATE orders SET analysis_error=? WHERE url=?", (str(exc)[:500], url))
                result["source_text_version"] = source_text_version
                db.execute("""INSERT INTO processing_log(profile_id,order_url,source_text,result_json,status,error,source_text_version)
                    VALUES (?,?,?,?,'error',?,?)""",
                           (profile_id, url, source, json.dumps(result, ensure_ascii=False),
                            str(exc)[:2000], source_text_version))
        analysis_status = ("failed" if result.get("analysis_error") else
                           "escalated" if result.get("escalate") else "completed")
        separator = "&" if "?" in return_to else "?"
        redirect_to = f"{return_to}{separator}analysis_status={analysis_status}"
        self.send_response(303)
        self.send_header("Location", redirect_to)
        self.end_headers()

    @request_scope
    def do_GET(self):
        parsed = urlparse(self.path)
        logged_in = auth.session_valid(self.headers.get("Cookie", ""))
        if parsed.path in ("/setup", "/register"):
            body = register_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/" and not logged_in:
            body = start_page(True).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/login":
            if logged_in:
                self.send_response(303)
                self.send_header("Location", "/")
                self.end_headers()
                return
            body = login_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if not logged_in:
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        if parsed.path == "/settings/api":
            body = provider_settings_page(parse_qs(parsed.query)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/results/export":
            query = parse_qs(parsed.query)
            period = query.get("period", [""])[0]
            profile_ids = query.get("profile_id", ["all"])
            selected_profiles = bool(profile_ids) and "all" not in profile_ids
            try:
                content, start_date, end_date = processing_export(
                    period, query.get("start", [""])[0], query.get("end", [""])[0], profile_ids)
            except ValueError as exc:
                self.send_response(303)
                self.send_header("Location", f"/results?export_error={quote(str(exc))}")
                self.end_headers()
                return
            suffix = "_selected_rubrics" if selected_profiles else ""
            filename = (f"processing_log{suffix}_all.xlsx" if period == "all" else
                        f"processing_log{suffix}_{start_date:%Y%m%d}_{end_date:%Y%m%d}.xlsx")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        detail_match = re.fullmatch(r"/order/(\d+)", parsed.path)
        if detail_match:
            settings = load_profiles()
            profile_id = parse_qs(parsed.query).get("profile_id", [settings["active"]])[0]
            if profile_id not in settings["profiles"]:
                self.send_error(404, "Рубрика не найдена")
                return
            with sqlite3.connect(DB) as db:
                ensure_profile_orders(db)
                row = db.execute("""SELECT o.url FROM orders o JOIN profile_orders p ON p.url=o.url
        WHERE p.profile_id=? AND o.url LIKE ? LIMIT 1""",
                    (profile_id, f"%/projects/{detail_match.group(1)}/%")).fetchone()
            if not row:
                self.send_error(404, "Карточка заказа не найдена в активной рубрике")
                return
            detail_query = parse_qs(parsed.query)
            detail_query["landing"] = ["0"]
            detail_query["profile_id"] = [profile_id]
            body = page(detail_query, requested_order_url=row[0]).encode("utf-8")
        elif parsed.path in ("/", "/settings", "/archive", "/favorites", "/results"):
            if parsed.path == "/settings":
                query = parse_qs(parsed.query)
                rendered = settings_page(query.get("profile_id", [None])[0],
                                         query.get("rubric_status", [""])[0])
            elif parsed.path == "/results":
                rendered = results_page(parse_qs(parsed.query))
            elif parsed.path == "/favorites":
                rendered = page(parse_qs(parsed.query), archive_bucket="favorites")
            elif parsed.path == "/archive":
                bucket = parse_qs(parsed.query).get("bucket", ["not_taken"])[0]
                if bucket not in ("not_taken", "completed"):
                    self.send_error(400, "Неизвестный раздел архива")
                    return
                rendered = page(parse_qs(parsed.query), archive_bucket=bucket)
            else:
                rendered = page(parse_qs(parsed.query))
            body = rendered.encode("utf-8")
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"Откройте http://127.0.0.1:{PORT}/")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
