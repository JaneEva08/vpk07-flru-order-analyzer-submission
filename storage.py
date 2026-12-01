"""Shared SQLite location and helpers for the FL.ru category-page workflow."""
from pathlib import Path

from tenancy import AccountPath

DB = AccountPath("orders.sqlite3")


def ensure_orders(db):
    db.execute("""CREATE TABLE IF NOT EXISTS orders (
        url TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
        source_category TEXT, published_at TEXT, imported_at TEXT NOT NULL,
        review_status TEXT NOT NULL DEFAULT 'unreviewed', analysis_json TEXT,
        analysis_error TEXT, review_note TEXT)""")


def ensure_profile_orders(db):
    ensure_orders(db)
    exists = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='profile_orders'").fetchone()
    if not exists:
        db.execute("""CREATE TABLE profile_orders (
            profile_id TEXT NOT NULL, url TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'unreviewed', review_note TEXT,
            decision_status TEXT NOT NULL DEFAULT 'considering',
            response_status TEXT NOT NULL DEFAULT 'not_sent',
            work_status TEXT NOT NULL DEFAULT 'not_started',
            archive_status TEXT NOT NULL DEFAULT 'active',
            PRIMARY KEY (profile_id, url))""")
        if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='orders'").fetchone():
            db.execute("""INSERT OR IGNORE INTO profile_orders(profile_id,url,review_status,review_note)
                SELECT 'landing',url,review_status,review_note FROM orders""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(profile_orders)")}
    if "review_status" not in columns:
        db.execute("ALTER TABLE profile_orders ADD COLUMN review_status TEXT NOT NULL DEFAULT 'unreviewed'")
    if "review_note" not in columns:
        db.execute("ALTER TABLE profile_orders ADD COLUMN review_note TEXT")
    if "is_favorite" not in columns:
        db.execute("ALTER TABLE profile_orders ADD COLUMN is_favorite INTEGER NOT NULL DEFAULT 0")
    for name, declaration in (("decision_status", "TEXT NOT NULL DEFAULT 'considering'"),
                              ("response_status", "TEXT NOT NULL DEFAULT 'not_sent'"),
                              ("work_status", "TEXT NOT NULL DEFAULT 'not_started'"),
                              ("archive_status", "TEXT NOT NULL DEFAULT 'active'")):
        if name not in columns:
            db.execute(f"ALTER TABLE profile_orders ADD COLUMN {name} {declaration}")
    db.execute("""UPDATE profile_orders SET decision_status='rejected'
        WHERE review_status='rejected' AND decision_status='considering'""")
    db.execute("""CREATE TABLE IF NOT EXISTS profile_analyses (
        profile_id TEXT NOT NULL, order_url TEXT NOT NULL, analysis_json TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(profile_id,order_url))""")
    db.execute("""CREATE TABLE IF NOT EXISTS profile_order_events (
        id INTEGER PRIMARY KEY, profile_id TEXT NOT NULL, order_url TEXT NOT NULL,
        decision_status TEXT NOT NULL, response_status TEXT NOT NULL,
        work_status TEXT NOT NULL, review_note TEXT,
        archive_status TEXT NOT NULL DEFAULT 'active',
        changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    event_columns = {row[1] for row in db.execute("PRAGMA table_info(profile_order_events)")}
    if "review_note" not in event_columns:
        db.execute("ALTER TABLE profile_order_events ADD COLUMN review_note TEXT")
    if "archive_status" not in event_columns:
        db.execute("ALTER TABLE profile_order_events ADD COLUMN archive_status TEXT NOT NULL DEFAULT 'active'")


def initialize():
    """Create a clean local database on first launch; preserve existing data."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    import sqlite3
    with sqlite3.connect(DB) as db:
        ensure_profile_orders(db)


# Each authenticated request initializes its own database as needed.
# Importing modules must never open or migrate the legacy user's database.
