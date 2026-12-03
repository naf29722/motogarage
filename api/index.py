"""
MotoGarage - Motorcycle Garage Management System
Backend: Flask + PostgreSQL (Supabase) - multi-user

Environment variable:
    DATABASE_URL        connection string PostgreSQL (Supabase Transaction Pooler)
    SECRET_KEY          string acak panjang untuk menandatangani cookie sesi
    APP_PASSWORD        dipakai SEKALI: password awal akun 'admin' hasil migrasi.
                        Setelah login pertama, password disimpan sebagai hash
                        di database dan diganti lewat halaman /account.
    ALLOW_REGISTRATION  "true" (default) / "false" untuk menutup pendaftaran

Skema database dibuat lewat supabase_migration_multiuser.sql (SQL Editor Supabase).

Jalankan lokal:
    pip install -r requirements.txt
    python api/index.py
"""

import hmac
import os
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import psycopg2
from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from flask.json.provider import DefaultJSONProvider
from jinja2 import TemplateNotFound
from psycopg2.extras import RealDictCursor
from werkzeug.security import check_password_hash, generate_password_hash

try:  # opsional: baca file .env saat development lokal
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Konfigurasi
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
IS_VERCEL = bool(os.environ.get("VERCEL"))
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").strip().lower() not in ("false", "0", "no")

PW_METHOD = "pbkdf2:sha256"
USERNAME_RE = re.compile(r"^[a-z0-9_]{3,30}$")
CURRENCIES = {"IDR", "USD", "EUR", "SGD", "MYR"}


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


# Aset statis ada di folder public/ (di Vercel dilayani langsung oleh CDN)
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
# Aturan validasi per tabel (whitelist kolom)
# ---------------------------------------------------------------------------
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

# Klausa kepemilikan: motorcycles punya user_id; modifications & maintenance
# dimiliki lewat motor induknya. Parameter-nya selalu satu: id user.
OWNED = {
    "motorcycles": "user_id = %s",
    "modifications": "motorcycle_id IN (SELECT id FROM motorcycles WHERE user_id = %s)",
    "maintenance": "motorcycle_id IN (SELECT id FROM motorcycles WHERE user_id = %s)",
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


# ---------------------------------------------------------------------------
# Autentikasi (multi-user)
# ---------------------------------------------------------------------------
PUBLIC_ENDPOINTS = {"static", "page_login", "page_register", "api_health"}


def uid():
    return session["uid"]


def _same(a, b):
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def start_session(user_id, username):
    session.clear()
    session["uid"] = user_id
    session["username"] = username
    session.permanent = True


@app.before_request
def guard():
    """Semua halaman dan API wajib login, kecuali endpoint publik."""
    if request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if not session.get("uid"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Belum login."}), 401
        return redirect(url_for("page_login"))
    return None


@app.after_request
def no_store(response):
    # Jangan cache halaman/API: aman untuk perangkat yang dipakai bergantian
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.context_processor
def inject_globals():
    return {"current_username": session.get("username"), "allow_registration": ALLOW_REGISTRATION}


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


def validate_setting(key, value):
    value = str(value).strip()
    if key == "currency" and value not in CURRENCIES:
        raise ValidationError("Mata uang tidak didukung.")
    if key in ("service_interval_km", "service_interval_days"):
        value = value or "0"
        if not value.isdigit() or len(value) > 7:
            raise ValidationError(f"'{key}' harus berupa angka bulat.")
    if key == "owner_name":
        value = value[:60]
    return value


def owns_motorcycle(moto_id):
    row = fetchone("SELECT 1 AS ok FROM motorcycles WHERE id = %s AND user_id = %s", (moto_id, uid()))
    return row is not None


def bump_odometer(moto_id, odometer):
    """Odometer motor tidak pernah turun; naik otomatis saat servis mencatat km lebih tinggi."""
    if odometer is None:
        return
    execute(
        "UPDATE motorcycles SET odometer = GREATEST(COALESCE(odometer, 0), %s) "
        "WHERE id = %s AND user_id = %s",
        (odometer, moto_id, uid()),
    )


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
# Generic CRUD (semua query dibatasi ke data milik user yang login)
# ---------------------------------------------------------------------------
def list_items(table, order="id DESC"):
    sql = f"SELECT * FROM {table} WHERE {OWNED[table]}"
    params = [uid()]
    moto_id = request.args.get("motorcycle_id", type=int)
    if moto_id and table != "motorcycles":
        sql += " AND motorcycle_id = %s"
        params.append(moto_id)
    return jsonify(fetchall(f"{sql} ORDER BY {order}", params))


def get_item(table, item_id):
    row = fetchone(f"SELECT * FROM {table} WHERE id = %s AND {OWNED[table]}", (item_id, uid()))
    if row is None:
        return jsonify({"error": "Data tidak ditemukan."}), 404
    return jsonify(row)


def create_item(table):
    data = clean_payload(table, request.get_json(silent=True))
    if table == "motorcycles":
        data["user_id"] = uid()
    elif not owns_motorcycle(data["motorcycle_id"]):
        raise ValidationError("Motor tidak ditemukan.")

    columns = ", ".join(data.keys())
    placeholders = ", ".join(["%s"] * len(data))
    cur = execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) RETURNING *",
        list(data.values()),
    )
    row = dict(cur.fetchone())
    if table == "maintenance":
        bump_odometer(row["motorcycle_id"], row["odometer"])
    get_db().commit()
    return jsonify(row), 201


def update_item(table, item_id):
    data = clean_payload(table, request.get_json(silent=True), partial=True)
    if not data:
        raise ValidationError("Tidak ada data untuk diperbarui.")

    for field in TABLES[table]["required"]:
        if field in data and data[field] in (None, ""):
            raise ValidationError(f"'{field}' wajib diisi.")
    if table != "motorcycles" and "motorcycle_id" in data and not owns_motorcycle(data["motorcycle_id"]):
        raise ValidationError("Motor tidak ditemukan.")

    assignments = ", ".join(f"{col} = %s" for col in data)
    cur = execute(
        f"UPDATE {table} SET {assignments} WHERE id = %s AND {OWNED[table]} RETURNING *",
        [*data.values(), item_id, uid()],
    )
    row = cur.fetchone()
    if row is None:
        get_db().rollback()
        return jsonify({"error": "Data tidak ditemukan."}), 404
    row = dict(row)
    if table == "maintenance":
        bump_odometer(row["motorcycle_id"], row["odometer"])
    get_db().commit()
    return jsonify(row)


def delete_item(table, item_id):
    cur = execute(f"DELETE FROM {table} WHERE id = %s AND {OWNED[table]} RETURNING id", (item_id, uid()))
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
        WHERE m.user_id = %s
        ORDER BY m.id DESC
        """,
        (uid(),),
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
# API: Summary / Analytics (total dihitung otomatis lewat SQL, per user)
# ---------------------------------------------------------------------------
@app.get("/api/summary")
def api_summary():
    p = {"u": uid()}

    totals = fetchone(
        """
        SELECT
            (SELECT COUNT(*) FROM motorcycles WHERE user_id = %(u)s) AS motorcycles,
            (SELECT COALESCE(SUM(x.cost), 0) FROM modifications x
               JOIN motorcycles m ON m.id = x.motorcycle_id WHERE m.user_id = %(u)s) AS total_modifications,
            (SELECT COALESCE(SUM(x.cost), 0) FROM maintenance x
               JOIN motorcycles m ON m.id = x.motorcycle_id WHERE m.user_id = %(u)s) AS total_maintenance,
            (SELECT COALESCE(SUM(purchase_price), 0) FROM motorcycles WHERE user_id = %(u)s) AS total_purchase,
            (SELECT COUNT(*) FROM modifications x
               JOIN motorcycles m ON m.id = x.motorcycle_id WHERE m.user_id = %(u)s) AS modification_count,
            (SELECT COUNT(*) FROM maintenance x
               JOIN motorcycles m ON m.id = x.motorcycle_id WHERE m.user_id = %(u)s) AS maintenance_count
        """,
        p,
    )
    totals["total_expenses"] = totals["total_modifications"] + totals["total_maintenance"]

    per_motorcycle = fetchall(
        """
        SELECT m.id, m.brand, m.model,
               COALESCE((SELECT SUM(cost) FROM modifications WHERE motorcycle_id = m.id), 0) AS modifications,
               COALESCE((SELECT SUM(cost) FROM maintenance   WHERE motorcycle_id = m.id), 0) AS maintenance
        FROM motorcycles m
        WHERE m.user_id = %(u)s
        ORDER BY m.id
        """,
        p,
    )

    monthly = fetchall(
        """
        SELECT month,
               SUM(modifications) AS modifications,
               SUM(maintenance)   AS maintenance
        FROM (
            SELECT to_char(x.date, 'YYYY-MM') AS month, x.cost AS modifications, 0 AS maintenance
            FROM modifications x JOIN motorcycles m ON m.id = x.motorcycle_id
            WHERE m.user_id = %(u)s AND x.date IS NOT NULL
            UNION ALL
            SELECT to_char(x.date, 'YYYY-MM') AS month, 0 AS modifications, x.cost AS maintenance
            FROM maintenance x JOIN motorcycles m ON m.id = x.motorcycle_id
            WHERE m.user_id = %(u)s AND x.date IS NOT NULL
        ) AS t
        GROUP BY month
        ORDER BY month
        """,
        p,
    )

    by_category = fetchall(
        """
        SELECT COALESCE(x.category, 'Lainnya') AS category, SUM(x.cost) AS total
        FROM modifications x JOIN motorcycles m ON m.id = x.motorcycle_id
        WHERE m.user_id = %(u)s
        GROUP BY COALESCE(x.category, 'Lainnya')
        ORDER BY total DESC
        """,
        p,
    )

    # Servis terbaru per motor + jenis servis (catatan lama yang sudah digantikan
    # tidak ikut). Yang sudah lewat target tetap tampil, urut dari yang paling mendesak.
    upcoming_services = fetchall(
        """
        SELECT * FROM (
            SELECT DISTINCT ON (s.motorcycle_id, s.service_type)
                   s.id, s.motorcycle_id, m.brand, m.model,
                   COALESCE(m.odometer, 0) AS current_odometer,
                   s.service_type, s.next_service_odometer
            FROM maintenance s
            JOIN motorcycles m ON m.id = s.motorcycle_id
            WHERE m.user_id = %(u)s
            ORDER BY s.motorcycle_id, s.service_type, s.date DESC NULLS LAST, s.id DESC
        ) AS latest
        WHERE next_service_odometer IS NOT NULL
        ORDER BY (next_service_odometer - current_odometer) ASC
        LIMIT 5
        """,
        p,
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
# API: Settings (per user)
# ---------------------------------------------------------------------------
def load_settings():
    rows = fetchall("SELECT key, value FROM settings WHERE user_id = %s", (uid(),))
    merged = dict(DEFAULT_SETTINGS)
    merged.update({r["key"]: r["value"] for r in rows if r["key"] in DEFAULT_SETTINGS})
    return merged


def save_setting(key, value):
    execute(
        "INSERT INTO settings (user_id, key, value) VALUES (%s, %s, %s) "
        "ON CONFLICT (user_id, key) DO UPDATE SET value = EXCLUDED.value",
        (uid(), key, value),
    )


@app.get("/api/settings")
def api_settings_get():
    return jsonify(load_settings())


@app.put("/api/settings")
def api_settings_update():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValidationError("Body harus berupa JSON object.")
    cleaned = {}
    for key, value in data.items():
        if key not in DEFAULT_SETTINGS:
            raise ValidationError(f"Pengaturan '{key}' tidak dikenal.")
        cleaned[key] = validate_setting(key, value)
    for key, value in cleaned.items():
        save_setting(key, value)
    get_db().commit()
    return jsonify(load_settings())


# ---------------------------------------------------------------------------
# API: Export / Import / Reset (hanya data milik user yang login)
# ---------------------------------------------------------------------------
@app.get("/api/export")
def api_export():
    u = (uid(),)
    payload = {
        "app": "MotoGarage",
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "motorcycles": fetchall(
            "SELECT id, brand, model, year, plate, color, engine_cc, odometer, purchase_price, "
            "purchase_date, notes FROM motorcycles WHERE user_id = %s ORDER BY id", u),
        "modifications": fetchall(
            f"SELECT * FROM modifications WHERE {OWNED['modifications']} ORDER BY id", u),
        "maintenance": fetchall(
            f"SELECT * FROM maintenance WHERE {OWNED['maintenance']} ORDER BY id", u),
        "settings": load_settings(),
    }
    response = jsonify(payload)
    response.headers["Content-Disposition"] = "attachment; filename=motogarage-backup.json"
    return response


@app.post("/api/import")
def api_import():
    """Ganti seluruh data MILIKMU dengan isi file backup. ID baru dibuat otomatis
    (tidak bentrok dengan user lain) dan relasi motor-modifikasi-servis dipetakan ulang."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("app") != "MotoGarage":
        raise ValidationError("File backup tidak valid.")

    db = get_db()
    try:
        execute("DELETE FROM motorcycles WHERE user_id = %s", (uid(),))  # modifikasi & servis ikut terhapus

        id_map = {}
        for item in data.get("motorcycles", []):
            cleaned = clean_payload("motorcycles", item)
            cleaned["user_id"] = uid()
            columns = ", ".join(cleaned.keys())
            placeholders = ", ".join(["%s"] * len(cleaned))
            cur = execute(
                f"INSERT INTO motorcycles ({columns}) VALUES ({placeholders}) RETURNING id",
                list(cleaned.values()),
            )
            id_map[int(item["id"])] = cur.fetchone()["id"]

        for table in ("modifications", "maintenance"):
            for item in data.get(table, []):
                new_moto = id_map.get(int(item.get("motorcycle_id", -1)))
                if new_moto is None:
                    raise ValidationError("ada catatan yang motornya tidak ada di file backup.")
                cleaned = clean_payload(table, {**item, "motorcycle_id": new_moto})
                columns = ", ".join(cleaned.keys())
                placeholders = ", ".join(["%s"] * len(cleaned))
                execute(
                    f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
                    list(cleaned.values()),
                )

        for key, value in (data.get("settings") or {}).items():
            if key in DEFAULT_SETTINGS:
                try:
                    save_setting(key, validate_setting(key, value))
                except ValidationError:
                    continue
        db.commit()
    except (ValidationError, psycopg2.Error, KeyError, ValueError, TypeError) as exc:
        db.rollback()
        if isinstance(exc, psycopg2.Error):
            app.logger.error("Import error: %s", exc)
            raise ValidationError("Import gagal: isi file backup tidak sesuai.")
        raise ValidationError(f"Import gagal: {exc}")

    return jsonify({"imported": True})


@app.post("/api/reset")
def api_reset():
    execute("DELETE FROM motorcycles WHERE user_id = %s", (uid(),))  # modifikasi & servis ikut terhapus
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
    "account": ("/account", "Akun"),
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


@app.get("/account")
def page_account():
    return render_page("account")


# ---------------------------------------------------------------------------
# Login / Register / Logout / Ganti password
# ---------------------------------------------------------------------------
_dummy_hash = None


def _burn_hash_time(password):
    """Samakan waktu proses saat username tidak ditemukan (cegah tebakan username)."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = generate_password_hash("dummy-password", method=PW_METHOD)
    check_password_hash(_dummy_hash, password)


@app.route("/login", methods=["GET", "POST"])
def page_login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        if not app.config.get("SECRET_KEY"):
            error = "Server belum dikonfigurasi: isi SECRET_KEY."
        else:
            user = fetchone(
                "SELECT id, username, password_hash FROM users WHERE lower(username) = %s", (username,)
            )
            ok = False
            if user is None:
                _burn_hash_time(password)
            elif user["password_hash"] == "!":
                # Akun hasil migrasi (admin) yang belum punya password:
                # login pertama memakai APP_PASSWORD, lalu disimpan sebagai hash.
                if APP_PASSWORD and _same(password, APP_PASSWORD):
                    execute(
                        "UPDATE users SET password_hash = %s WHERE id = %s AND password_hash = '!'",
                        (generate_password_hash(password, method=PW_METHOD), user["id"]),
                    )
                    get_db().commit()
                    ok = True
            else:
                ok = check_password_hash(user["password_hash"], password)

            if ok:
                start_session(user["id"], user["username"])
                return redirect(url_for("page_dashboard"))
            time.sleep(1)  # perlambat tebakan password
            error = "Username atau password salah."
    elif session.get("uid"):
        return redirect(url_for("page_dashboard"))
    return render_template("login.html", error=error)


@app.route("/register", methods=["GET", "POST"])
def page_register():
    if session.get("uid"):
        return redirect(url_for("page_dashboard"))
    if not ALLOW_REGISTRATION:
        return render_template("register.html", error="Pendaftaran sedang ditutup.", closed=True), 403

    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        if not app.config.get("SECRET_KEY"):
            error = "Server belum dikonfigurasi: isi SECRET_KEY."
        elif not USERNAME_RE.match(username):
            error = "Username 3-30 karakter: huruf kecil, angka, atau underscore."
        elif not 8 <= len(password) <= 128:
            error = "Password minimal 8 karakter."
        elif password != confirm:
            error = "Konfirmasi password tidak sama."
        else:
            row = fetchone(
                "INSERT INTO users (username, password_hash) VALUES (%s, %s) "
                "ON CONFLICT (lower(username)) DO NOTHING RETURNING id",
                (username, generate_password_hash(password, method=PW_METHOD)),
            )
            if row is None:
                error = "Username sudah dipakai."
            else:
                execute(
                    "INSERT INTO settings (user_id, key, value) VALUES (%s, 'owner_name', %s)",
                    (row["id"], username),
                )
                get_db().commit()
                start_session(row["id"], username)
                return redirect(url_for("page_dashboard"))
    return render_template("register.html", error=error, closed=False)


@app.post("/logout")
def do_logout():
    session.clear()
    return redirect(url_for("page_login"))


@app.post("/account/password")
def do_change_password():
    current = request.form.get("current_password", "")
    new = request.form.get("new_password", "")
    confirm = request.form.get("confirm_password", "")
    user = fetchone("SELECT password_hash FROM users WHERE id = %s", (uid(),))

    if not user or not check_password_hash(user["password_hash"], current):
        time.sleep(1)
        flash("Password saat ini salah.", "error")
    elif not 8 <= len(new) <= 128:
        flash("Password baru minimal 8 karakter.", "error")
    elif new != confirm:
        flash("Konfirmasi password baru tidak sama.", "error")
    else:
        execute(
            "UPDATE users SET password_hash = %s WHERE id = %s",
            (generate_password_hash(new, method=PW_METHOD), uid()),
        )
        get_db().commit()
        flash("Password berhasil diganti.", "success")
    return redirect(url_for("page_account"))


# ---------------------------------------------------------------------------
# Entry point (lokal). Di Vercel, variabel `app` dipakai lewat api/vercel.py.
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
