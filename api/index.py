"""
MotoGarage - Motorcycle Garage Management System
Backend: Flask + PostgreSQL (siap deploy ke Vercel)

Konfigurasi:
    Set environment variable DATABASE_URL (atau POSTGRES_URL), contoh:
    postgresql://user:password@host/dbname?sslmode=require

    Database gratis yang cocok: Neon (via Vercel Marketplace) atau Supabase.
    Jika memakai Neon dari Vercel Marketplace, variabel ini terisi otomatis.

    Login (satu pengguna), semuanya lewat environment variable:
    SECRET_KEY    string acak panjang untuk menandatangani cookie sesi
    APP_USERNAME  username login (default: admin)
    APP_PASSWORD  password login (wajib diisi)

Jalankan lokal:
    pip install -r requirements.txt
    cp .env.example .env   # isi DATABASE_URL
    python app.py
"""

import hmac
import os
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import psycopg2
from flask import Flask, g, jsonify, redirect, render_template, request, session, url_for
from flask.json.provider import DefaultJSONProvider
from jinja2 import TemplateNotFound
from psycopg2.extras import RealDictCursor

try:  # opsional: baca file .env saat development lokal
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Konfigurasi
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")


class AppJSONProvider(DefaultJSONProvider):
    """Serialisasi tanggal dan Decimal (dari PostgreSQL) menjadi JSON biasa."""

    sort_keys = False

    @staticmethod
    def default(o):
        if isinstance(o, (date, datetime)):
            return o.isoformat()
        if isinstance(o, Decimal):
            return float(o)
        return DefaultJSONProvider.default(o)


IS_VERCEL = bool(os.environ.get("VERCEL"))
APP_USERNAME = os.environ.get("APP_USERNAME", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

# Aset statis ada di folder public/ (di Vercel folder ini dilayani langsung oleh CDN)
app = Flask(__name__, static_folder="../public", static_url_path="", template_folder="../templates")
app.json = AppJSONProvider(app)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or (None if IS_VERCEL else "dev-only-secret"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=4 * 1024 * 1024,
)

# ---------------------------------------------------------------------------
# Skema tabel dan aturan validasi
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS motorcycles (
    id             SERIAL PRIMARY KEY,
    brand          TEXT NOT NULL,
    model          TEXT NOT NULL,
    year           INTEGER,
    plate          TEXT,
    color          TEXT,
    engine_cc      INTEGER,
    odometer       INTEGER DEFAULT 0,
    purchase_price NUMERIC(14,2) DEFAULT 0,
    purchase_date  DATE,
    notes          TEXT,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS modifications (
    id            SERIAL PRIMARY KEY,
    motorcycle_id INTEGER NOT NULL REFERENCES motorcycles(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    category      TEXT,
    cost          NUMERIC(14,2) DEFAULT 0,
    date          DATE,
    shop          TEXT,
    notes         TEXT,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS maintenance (
    id                SERIAL PRIMARY KEY,
    motorcycle_id     INTEGER NOT NULL REFERENCES motorcycles(id) ON DELETE CASCADE,
    service_type      TEXT NOT NULL,
    cost              NUMERIC(14,2) DEFAULT 0,
    date              DATE,
    odometer          INTEGER,
    workshop          TEXT,
    next_service_odometer INTEGER,
    notes             TEXT,
    created_at        TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_mod_moto ON modifications(motorcycle_id);
CREATE INDEX IF NOT EXISTS idx_mnt_moto ON maintenance(motorcycle_id);
"""

# Whitelist kolom per tabel: required, text, int, float, date
TABLES = {
    "motorcycles": {
        "required": ["brand", "model"],
        "text": ["brand", "model", "plate", "color", "notes"],
        "int": ["year", "engine_cc", "odometer"],
        "float": ["purchase_price"],
        "date": ["purchase_date"],
    },
    "modifications": {
        "required": ["motorcycle_id", "name"],
        "text": ["name", "category", "shop", "notes"],
        "int": ["motorcycle_id"],
        "float": ["cost"],
        "date": ["date"],
    },
    "maintenance": {
        "required": ["motorcycle_id", "service_type"],
        "text": ["service_type", "workshop", "notes"],
        "int": ["motorcycle_id", "odometer", "next_service_odometer"], 
        "float": ["cost"],
        "date": ["date"],
 },
}

DEFAULT_SETTINGS = {
    "currency": "IDR",
    "owner_name": "",
    "service_interval_km": "2000",
    "service_interval_days": "90",
}


# ---------------------------------------------------------------------------
# Error khusus
# ---------------------------------------------------------------------------
class ValidationError(Exception):
    pass


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
_schema_ready = False


def get_db():
    if "db" not in g:
        if not DATABASE_URL:
            raise ConfigError(
                "DATABASE_URL belum diatur. Isi environment variable DATABASE_URL "
                "dengan connection string PostgreSQL."
            )
        g.db = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor, connect_timeout=10)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()  # transaksi yang belum di-commit otomatis dibatalkan


def execute(sql, params=()):
    cur = get_db().cursor()
    cur.execute(sql, params)
    return cur


def fetchall(sql, params=()):
    return [dict(r) for r in execute(sql, params).fetchall()]


def fetchone(sql, params=()):
    row = execute(sql, params).fetchone()
    return dict(row) if row else None


def ensure_schema():
    """Buat tabel dan pengaturan default sekali per instance (aman dipanggil berulang)."""
    global _schema_ready
    if _schema_ready:
        return
    db = get_db()
    cur = db.cursor()
    cur.execute(SCHEMA)
    for key, value in DEFAULT_SETTINGS.items():
        cur.execute(
            "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
            (key, value),
        )
    db.commit()
    _schema_ready = True


PUBLIC_ENDPOINTS = {"static", "page_login", "api_health"}


@app.before_request
def guard():
    """Semua halaman dan API wajib login, kecuali endpoint publik."""
    if request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if not session.get("auth"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Belum login."}), 401
        return redirect(url_for("page_login"))
    if request.path.startswith("/api/"):
        ensure_schema()
    return None


# ---------------------------------------------------------------------------
# Validasi input
# ---------------------------------------------------------------------------
def clean_payload(table, data, partial=False):
    """Validasi dan normalisasi payload JSON sesuai whitelist tabel."""
    rules = TABLES[table]
    if not isinstance(data, dict):
        raise ValidationError("Body harus berupa JSON object.")

    cleaned = {}

    for field in rules["text"]:
        if field in data:
            value = data[field]
            cleaned[field] = str(value).strip() if value not in (None, "") else None

    for field in rules["int"]:
        if field in data:
            value = data[field]
            if value in (None, ""):
                cleaned[field] = None
            else:
                try:
                    cleaned[field] = int(float(value))
                except (TypeError, ValueError):
                    raise ValidationError(f"'{field}' harus berupa angka.")

    for field in rules["float"]:
        if field in data:
            value = data[field]
            if value in (None, ""):
                cleaned[field] = 0.0
            else:
                try:
                    cleaned[field] = float(value)
                except (TypeError, ValueError):
                    raise ValidationError(f"'{field}' harus berupa angka.")
                if cleaned[field] < 0:
                    raise ValidationError(f"'{field}' tidak boleh negatif.")

    for field in rules["date"]:
        if field in data:
            value = data[field]
            if value in (None, ""):
                cleaned[field] = None
            else:
                try:
                    cleaned[field] = date.fromisoformat(str(value)[:10])
                except ValueError:
                    raise ValidationError(f"'{field}' harus berformat YYYY-MM-DD.")

    if not partial:
        for field in rules["required"]:
            if cleaned.get(field) in (None, ""):
                raise ValidationError(f"'{field}' wajib diisi.")

    return cleaned


def motorcycle_exists(moto_id):
    return fetchone("SELECT 1 AS ok FROM motorcycles WHERE id = %s", (moto_id,)) is not None


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------
@app.errorhandler(ValidationError)
def handle_validation(err):
    return jsonify({"error": str(err)}), 400


@app.errorhandler(ConfigError)
def handle_config(err):
    return jsonify({"error": str(err)}), 503


@app.errorhandler(psycopg2.Error)
def handle_db_error(err):
    app.logger.error("Database error: %s", err)
    return jsonify({"error": "Terjadi kesalahan pada database."}), 500


@app.errorhandler(404)
def handle_404(_err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Endpoint tidak ditemukan."}), 404
    return "Halaman tidak ditemukan.", 404


# ---------------------------------------------------------------------------
# Generic CRUD
# ---------------------------------------------------------------------------
def list_items(table, order="id DESC"):
    moto_id = request.args.get("motorcycle_id", type=int)
    if moto_id and table != "motorcycles":
        rows = fetchall(
            f"SELECT * FROM {table} WHERE motorcycle_id = %s ORDER BY {order}", (moto_id,)
        )
    else:
        rows = fetchall(f"SELECT * FROM {table} ORDER BY {order}")
    return jsonify(rows)


def get_item(table, item_id):
    row = fetchone(f"SELECT * FROM {table} WHERE id = %s", (item_id,))
    if row is None:
        return jsonify({"error": "Data tidak ditemukan."}), 404
    return jsonify(row)


def create_item(table):
    data = clean_payload(table, request.get_json(silent=True))
    if table != "motorcycles" and not motorcycle_exists(data["motorcycle_id"]):
        raise ValidationError("Motor tidak ditemukan.")

    columns = ", ".join(data.keys())
    placeholders = ", ".join(["%s"] * len(data))
    cur = execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) RETURNING *",
        list(data.values()),
    )
    row = dict(cur.fetchone())
    get_db().commit()
    return jsonify(row), 201


def update_item(table, item_id):
    data = clean_payload(table, request.get_json(silent=True), partial=True)
    if not data:
        raise ValidationError("Tidak ada data untuk diperbarui.")

    for field in TABLES[table]["required"]:
        if field in data and data[field] in (None, ""):
            raise ValidationError(f"'{field}' wajib diisi.")
    if table != "motorcycles" and "motorcycle_id" in data and not motorcycle_exists(data["motorcycle_id"]):
        raise ValidationError("Motor tidak ditemukan.")

    assignments = ", ".join(f"{col} = %s" for col in data)
    cur = execute(
        f"UPDATE {table} SET {assignments} WHERE id = %s RETURNING *",
        [*data.values(), item_id],
    )
    row = cur.fetchone()
    get_db().commit()
    if row is None:
        return jsonify({"error": "Data tidak ditemukan."}), 404
    return jsonify(dict(row))


def delete_item(table, item_id):
    cur = execute(f"DELETE FROM {table} WHERE id = %s RETURNING id", (item_id,))
    row = cur.fetchone()
    get_db().commit()
    if row is None:
        return jsonify({"error": "Data tidak ditemukan."}), 404
    return jsonify({"deleted": item_id})


# ---------------------------------------------------------------------------
# API: Motorcycles
# ---------------------------------------------------------------------------
@app.get("/api/motorcycles")
def api_motorcycles_list():
    rows = fetchall(
        """
        SELECT m.*,
               COALESCE((SELECT SUM(cost) FROM modifications WHERE motorcycle_id = m.id), 0) AS total_modifications,
               COALESCE((SELECT SUM(cost) FROM maintenance   WHERE motorcycle_id = m.id), 0) AS total_maintenance
        FROM motorcycles m
        ORDER BY m.id DESC
        """
    )
    for row in rows:
        row["total_spent"] = row["total_modifications"] + row["total_maintenance"]
    return jsonify(rows)


@app.post("/api/motorcycles")
def api_motorcycles_create():
    return create_item("motorcycles")


@app.get("/api/motorcycles/<int:item_id>")
def api_motorcycles_get(item_id):
    return get_item("motorcycles", item_id)


@app.put("/api/motorcycles/<int:item_id>")
def api_motorcycles_update(item_id):
    return update_item("motorcycles", item_id)


@app.delete("/api/motorcycles/<int:item_id>")
def api_motorcycles_delete(item_id):
    return delete_item("motorcycles", item_id)


# ---------------------------------------------------------------------------
# API: Modifications
# ---------------------------------------------------------------------------
@app.get("/api/modifications")
def api_modifications_list():
    return list_items("modifications", order="date DESC NULLS LAST, id DESC")


@app.post("/api/modifications")
def api_modifications_create():
    return create_item("modifications")


@app.get("/api/modifications/<int:item_id>")
def api_modifications_get(item_id):
    return get_item("modifications", item_id)


@app.put("/api/modifications/<int:item_id>")
def api_modifications_update(item_id):
    return update_item("modifications", item_id)


@app.delete("/api/modifications/<int:item_id>")
def api_modifications_delete(item_id):
    return delete_item("modifications", item_id)


# ---------------------------------------------------------------------------
# API: Maintenance
# ---------------------------------------------------------------------------
@app.get("/api/maintenance")
def api_maintenance_list():
    return list_items("maintenance", order="date DESC NULLS LAST, id DESC")


@app.post("/api/maintenance")
def api_maintenance_create():
    return create_item("maintenance")


@app.get("/api/maintenance/<int:item_id>")
def api_maintenance_get(item_id):
    return get_item("maintenance", item_id)


@app.put("/api/maintenance/<int:item_id>")
def api_maintenance_update(item_id):
    return update_item("maintenance", item_id)


@app.delete("/api/maintenance/<int:item_id>")
def api_maintenance_delete(item_id):
    return delete_item("maintenance", item_id)


# ---------------------------------------------------------------------------
# API: Summary / Analytics (total dihitung otomatis lewat SQL)
# ---------------------------------------------------------------------------
@app.get("/api/summary")
def api_summary():
    totals = fetchone(
        """
        SELECT
            (SELECT COUNT(*) FROM motorcycles)                         AS motorcycles,
            (SELECT COALESCE(SUM(cost), 0) FROM modifications)         AS total_modifications,
            (SELECT COALESCE(SUM(cost), 0) FROM maintenance)           AS total_maintenance,
            (SELECT COALESCE(SUM(purchase_price), 0) FROM motorcycles) AS total_purchase,
            (SELECT COUNT(*) FROM modifications)                       AS modification_count,
            (SELECT COUNT(*) FROM maintenance)                         AS maintenance_count
        """
    )
    totals["total_expenses"] = totals["total_modifications"] + totals["total_maintenance"]

    per_motorcycle = fetchall(
        """
        SELECT m.id, m.brand, m.model,
               COALESCE((SELECT SUM(cost) FROM modifications WHERE motorcycle_id = m.id), 0) AS modifications,
               COALESCE((SELECT SUM(cost) FROM maintenance   WHERE motorcycle_id = m.id), 0) AS maintenance
        FROM motorcycles m
        ORDER BY m.id
        """
    )

    monthly = fetchall(
        """
        SELECT month,
               SUM(modifications) AS modifications,
               SUM(maintenance)   AS maintenance
        FROM (
            SELECT to_char(date, 'YYYY-MM') AS month, cost AS modifications, 0 AS maintenance
            FROM modifications WHERE date IS NOT NULL
            UNION ALL
            SELECT to_char(date, 'YYYY-MM') AS month, 0 AS modifications, cost AS maintenance
            FROM maintenance WHERE date IS NOT NULL
        ) AS t
        GROUP BY month
        ORDER BY month
        """
    )

    by_category = fetchall(
        """
        SELECT COALESCE(category, 'Lainnya') AS category, SUM(cost) AS total
        FROM modifications
        GROUP BY COALESCE(category, 'Lainnya')
        ORDER BY total DESC
        """
    )

    upcoming_services = fetchall(
        """
        SELECT s.id, s.motorcycle_id, m.brand, m.model, m.odometer AS current_odometer,
               s.service_type, s.next_service_odometer
        FROM maintenance s
        JOIN motorcycles m ON m.id = s.motorcycle_id
        WHERE s.next_service_odometer IS NOT NULL AND s.next_service_odometer >= m.odometer
        ORDER BY (s.next_service_odometer - m.odometer) ASC
        LIMIT 5
        """
    )

    return jsonify(
        {
            "totals": totals,
            "per_motorcycle": per_motorcycle,
            "monthly": monthly,
            "modification_by_category": by_category,
            "upcoming_services": upcoming_services,
        }
    )
# ---------------------------------------------------------------------------
# API: Settings
# ---------------------------------------------------------------------------
@app.get("/api/settings")
def api_settings_get():
    rows = fetchall("SELECT key, value FROM settings")
    return jsonify({r["key"]: r["value"] for r in rows})


@app.put("/api/settings")
def api_settings_update():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValidationError("Body harus berupa JSON object.")
    for key in data:
        if key not in DEFAULT_SETTINGS:
            raise ValidationError(f"Pengaturan '{key}' tidak dikenal.")
    for key, value in data.items():
        execute(
            "INSERT INTO settings (key, value) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, str(value)),
        )
    get_db().commit()
    return api_settings_get()


# ---------------------------------------------------------------------------
# API: Export / Import / Reset (backup data)
# ---------------------------------------------------------------------------
@app.get("/api/export")
def api_export():
    payload = {
        "app": "MotoGarage",
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "motorcycles": fetchall("SELECT * FROM motorcycles ORDER BY id"),
        "modifications": fetchall("SELECT * FROM modifications ORDER BY id"),
        "maintenance": fetchall("SELECT * FROM maintenance ORDER BY id"),
        "settings": {r["key"]: r["value"] for r in fetchall("SELECT key, value FROM settings")},
    }
    response = jsonify(payload)
    response.headers["Content-Disposition"] = "attachment; filename=motogarage-backup.json"
    return response


@app.post("/api/import")
def api_import():
    """Ganti seluruh data dengan isi file backup (id lama dipertahankan)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("app") != "MotoGarage":
        raise ValidationError("File backup tidak valid.")

    db = get_db()
    try:
        execute("DELETE FROM maintenance")
        execute("DELETE FROM modifications")
        execute("DELETE FROM motorcycles")

        for table in ("motorcycles", "modifications", "maintenance"):
            for item in data.get(table, []):
                cleaned = clean_payload(table, item)
                if "id" in item:
                    cleaned["id"] = int(item["id"])
                columns = ", ".join(cleaned.keys())
                placeholders = ", ".join(["%s"] * len(cleaned))
                execute(
                    f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
                    list(cleaned.values()),
                )
            # sinkronkan sequence setelah insert dengan id eksplisit
            execute(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {table}), 1), "
                f"(SELECT MAX(id) FROM {table}) IS NOT NULL)"
            )

        for key, value in (data.get("settings") or {}).items():
            if key in DEFAULT_SETTINGS:
                execute(
                    "INSERT INTO settings (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (key, str(value)),
                )
        db.commit()
    except (ValidationError, psycopg2.Error, ValueError, TypeError) as exc:
        db.rollback()
        if isinstance(exc, psycopg2.Error):
            app.logger.error("Import error: %s", exc)
            raise ValidationError("Import gagal: isi file backup tidak sesuai.")
        raise ValidationError(f"Import gagal: {exc}")

    return jsonify({"imported": True})


@app.post("/api/reset")
def api_reset():
    execute("DELETE FROM maintenance")
    execute("DELETE FROM modifications")
    execute("DELETE FROM motorcycles")
    get_db().commit()
    return jsonify({"reset": True})


@app.get("/api/health")
def api_health():
    return jsonify({"status": "ok", "app": "MotoGarage", "database_configured": bool(DATABASE_URL)})


# ---------------------------------------------------------------------------
# Halaman (dirender dari folder templates/)
# ---------------------------------------------------------------------------
PAGES = {
    "dashboard": ("/", "Dashboard"),
    "garage": ("/garage", "My Garage"),
    "modifications": ("/modifications", "Modification Tracker"),
    "maintenance": ("/maintenance", "Maintenance Log"),
    "analytics": ("/analytics", "Expense Analytics"),
    "settings": ("/settings", "Settings"),
}


def render_page(key):
    _path, title = PAGES[key]
    try:
        return render_template(f"{key}.html", page=key, title=title, pages=PAGES)
    except TemplateNotFound:
        return (
            f"<h1>{title}</h1><p>Template <code>templates/{key}.html</code> belum dibuat. "
            f"API aktif, cek <a href='/api/health'>/api/health</a>.</p>",
            200,
        )


@app.get("/")
def page_dashboard():
    return render_page("dashboard")


@app.get("/garage")
def page_garage():
    return render_page("garage")


@app.get("/modifications")
def page_modifications():
    return render_page("modifications")


@app.get("/maintenance")
def page_maintenance():
    return render_page("maintenance")


@app.get("/analytics")
def page_analytics():
    return render_page("analytics")


@app.get("/settings")
def page_settings():
    return render_page("settings")


# ---------------------------------------------------------------------------
# Login / Logout (satu pengguna, kredensial dari environment variable)
# ---------------------------------------------------------------------------
def _same(a, b):
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@app.route("/login", methods=["GET", "POST"])
def page_login():
    error = None
    if request.method == "POST":
        if not APP_PASSWORD or not app.config.get("SECRET_KEY"):
            error = "Server belum dikonfigurasi: isi APP_PASSWORD dan SECRET_KEY."
        else:
            user_ok = _same(request.form.get("username", ""), APP_USERNAME)
            pass_ok = _same(request.form.get("password", ""), APP_PASSWORD)
            if user_ok and pass_ok:
                session.clear()
                session["auth"] = True
                session.permanent = True
                return redirect(url_for("page_dashboard"))
            time.sleep(1)  # perlambat tebakan password
            error = "Username atau password salah."
    elif session.get("auth"):
        return redirect(url_for("page_dashboard"))
    return render_template("login.html", error=error)


@app.post("/logout")
def do_logout():
    session.clear()
    return redirect(url_for("page_login"))


# ---------------------------------------------------------------------------
# Entry point (lokal). Di Vercel, variabel `app` dipakai langsung.
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
