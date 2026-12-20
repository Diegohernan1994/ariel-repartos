import contextlib
import json
import os
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Argentina/Cordoba")

DEFAULT_SETTINGS = {
    "business_name": "Ariel Repartos",
    "origin_address": "Misswapas, Córdoba, Argentina",
    "origin_lat": -31.4626313,
    "origin_lng": -64.1537029,
    "google_maps_api_key": "",
    "ai_provider": "openai",
    "ai_api_key": "",
    "ai_model": "gpt-4o-mini",
    "telegram_bot_token": "",
    "telegram_allowed_chat_ids": "",
    "support_email": "ctapls2021@gmail.com",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_user": "",
    "smtp_pass": "",
}


def now_cordoba() -> datetime:
    return datetime.now(TZ)


def today_cordoba() -> str:
    return now_cordoba().date().isoformat()


def now_iso() -> str:
    return now_cordoba().isoformat(timespec="seconds")


def get_data_dir() -> str:
    data_dir = os.environ.get("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def get_db_path() -> str:
    return os.path.join(get_data_dir(), "repartos.sqlite3")


@contextlib.contextmanager
def get_conn():
    conn = sqlite3.connect(get_db_path(), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                delivery_date TEXT NOT NULL,
                customer_name TEXT NOT NULL DEFAULT '',
                customer_phone TEXT NOT NULL DEFAULT '',
                address_raw TEXT NOT NULL,
                address_normalized TEXT NOT NULL DEFAULT '',
                locality TEXT NOT NULL DEFAULT 'Córdoba',
                lat REAL,
                lng REAL,
                geocode_status TEXT NOT NULL DEFAULT 'pending',
                time_from TEXT NOT NULL DEFAULT '',
                time_to TEXT NOT NULL DEFAULT '',
                time_slot TEXT NOT NULL DEFAULT 'cualquiera',
                facebook_profile TEXT NOT NULL DEFAULT '',
                product_summary TEXT NOT NULL DEFAULT '',
                amount_ars INTEGER NOT NULL DEFAULT 0,
                payment_status TEXT NOT NULL DEFAULT 'contra_entrega',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pendiente',
                route_order INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'web',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(deliveries)").fetchall()}
        if "archived" not in cols:
            conn.execute("ALTER TABLE deliveries ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_deliveries_date ON deliveries(delivery_date, status)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS geocode_cache (
                query_key TEXT PRIMARY KEY,
                formatted_address TEXT NOT NULL,
                locality TEXT NOT NULL,
                lat REAL NOT NULL,
                lng REAL NOT NULL,
                provider TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS support_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'Soporte',
                description TEXT NOT NULL,
                context_detail TEXT NOT NULL DEFAULT '',
                app_date TEXT NOT NULL DEFAULT '',
                device_info TEXT NOT NULL DEFAULT '',
                attachments_count INTEGER NOT NULL DEFAULT 0,
                target_email TEXT NOT NULL DEFAULT 'ctapls2021@gmail.com',
                email_sent INTEGER NOT NULL DEFAULT 0,
                email_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        for key, default_val in DEFAULT_SETTINGS.items():
            cur = conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone()
            if not cur:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    (key, json.dumps(default_val, ensure_ascii=False)),
                )
        # Update legacy default Plaza San Martín origin to Misswapas exact location
        orig_row = conn.execute("SELECT value FROM settings WHERE key = 'origin_address'").fetchone()
        if orig_row:
            try:
                orig_val = json.loads(orig_row["value"])
            except Exception:
                orig_val = orig_row["value"]
            if orig_val == "Plaza San Martín, Córdoba, Argentina":
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'origin_address'",
                    (json.dumps("Misswapas, Córdoba, Argentina", ensure_ascii=False),),
                )
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'origin_lat'",
                    (json.dumps(-31.4626313),),
                )
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'origin_lng'",
                    (json.dumps(-64.1537029),),
                )
        conn.commit()


def get_settings() -> dict:
    init_db()
    result = dict(DEFAULT_SETTINGS)
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        for row in rows:
            try:
                result[row["key"]] = json.loads(row["value"])
            except Exception:
                result[row["key"]] = row["value"]

    # Env vars act as fallback if empty in DB
    env_map = {
        "google_maps_api_key": "GOOGLE_MAPS_API_KEY",
        "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
        "telegram_allowed_chat_ids": "TELEGRAM_ALLOWED_CHAT_IDS",
        "support_email": "SUPPORT_EMAIL",
        "smtp_host": "SMTP_HOST",
        "smtp_port": "SMTP_PORT",
        "smtp_user": "SMTP_USER",
        "smtp_pass": "SMTP_PASS",
    }
    for k, env_name in env_map.items():
        if not result.get(k) and os.environ.get(env_name):
            result[k] = os.environ.get(env_name, "").strip()
    # La clave del entorno, el motor y el modelo deben quedar asociados, incluso en
    # instalaciones que guardaron el modelo predeterminado de otro proveedor.
    if not result.get("ai_api_key"):
        for provider in ("openai", "gemini"):
            key = os.environ.get(provider.upper() + "_API_KEY", "").strip()
            if key:
                result.update(ai_api_key=key, ai_provider=provider)
                break
    model = (result.get("ai_model") or "").strip()
    if result["ai_provider"] == "openai" and (not model or model.startswith("gemini")):
        result["ai_model"] = "gpt-4o-mini"
    elif result["ai_provider"] == "gemini" and (not model or model.startswith("gpt-")):
        result["ai_model"] = "gemini-2.5-flash"
    return result


def update_settings(patch: dict) -> dict:
    init_db()
    allowed = set(DEFAULT_SETTINGS.keys())
    with get_conn() as conn:
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k == "facebook_profiles" and isinstance(v, str):
                v = [x.strip() for x in v.split(",") if x.strip()]
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, json.dumps(v, ensure_ascii=False)),
            )
        conn.commit()
    return get_settings()


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in row.keys()}


def list_deliveries(delivery_date: str = "") -> list[dict]:
    init_db()
    target_date = delivery_date or today_cordoba()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM deliveries
            WHERE delivery_date = ? AND COALESCE(archived, 0) = 0
            ORDER BY
                CASE WHEN status IN ('pendiente', 'en_camino') THEN 0 ELSE 1 END,
                CASE WHEN route_order > 0 THEN 0 ELSE 1 END,
                route_order ASC,
                CASE WHEN time_from != '' THEN time_from ELSE '99:99' END ASC,
                id ASC
            """,
            (target_date,),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_deliveries_history(
    date_from: str = "",
    date_to: str = "",
    status: str = "",
    facebook_profile: str = "",
    query: str = "",
    limit: int = 300,
) -> dict:
    init_db()
    where = []
    params: list = []
    if date_from:
        where.append("delivery_date >= ?")
        params.append(date_from.strip())
    if date_to:
        where.append("delivery_date <= ?")
        params.append(date_to.strip())
    if status and status != "all":
        if status == "archivado":
            where.append("COALESCE(archived, 0) = 1")
        else:
            where.append("status = ?")
            params.append(status.strip())
    if facebook_profile and facebook_profile != "all":
        where.append("LOWER(facebook_profile) = LOWER(?)")
        params.append(facebook_profile.strip())
    if query:
        like = f"%{query.strip()}%"
        where.append(
            "(address_raw LIKE ? OR locality LIKE ? OR customer_name LIKE ? OR customer_phone LIKE ? OR product_summary LIKE ? OR notes LIKE ?)"
        )
        params.extend([like, like, like, like, like, like])

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"""
        SELECT * FROM deliveries
        {where_sql}
        ORDER BY delivery_date DESC, id DESC
        LIMIT ?
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params + [int(limit)]).fetchall()
    items = [_row_to_dict(r) for r in rows]

    delivered = sum(1 for d in items if d["status"] == "entregado")
    pending = sum(1 for d in items if d["status"] in ("pendiente", "en_camino"))
    cancelled = sum(1 for d in items if d["status"] == "cancelado")
    collected_ars = sum(
        int(d.get("amount_ars") or 0)
        for d in items
        if d["status"] != "cancelado" and (d["status"] == "entregado" or d.get("payment_status") == "pagado")
    )
    pending_ars = sum(
        int(d.get("amount_ars") or 0)
        for d in items
        if d["status"] in ("pendiente", "en_camino") and d.get("payment_status") != "pagado"
    )

    by_profile: dict[str, dict] = {}
    for d in items:
        if d["status"] == "cancelado":
            continue
        prof = d.get("facebook_profile") or "Sin perfil"
        bucket = by_profile.setdefault(prof, {"profile": prof, "total": 0, "delivered": 0, "amount_ars": 0})
        bucket["total"] += 1
        if d["status"] == "entregado":
            bucket["delivered"] += 1
        bucket["amount_ars"] += int(d.get("amount_ars") or 0)

    with get_conn() as conn:
        prof_rows = conn.execute(
            "SELECT DISTINCT facebook_profile FROM deliveries WHERE TRIM(facebook_profile) != '' ORDER BY facebook_profile ASC"
        ).fetchall()
    distinct_profiles = [r["facebook_profile"] for r in prof_rows]

    return {
        "deliveries": items,
        "summary": {
            "total": len(items),
            "delivered": delivered,
            "pending": pending,
            "cancelled": cancelled,
            "collected_ars": collected_ars,
            "pending_ars": pending_ars,
        },
        "by_profile": sorted(by_profile.values(), key=lambda x: (-x["total"], x["profile"])),
        "known_profiles": distinct_profiles,
    }


def get_delivery(delivery_id: int) -> dict | None:
    init_db()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    return _row_to_dict(row) if row else None


def create_delivery(data: dict) -> dict:
    init_db()
    ts = now_iso()
    fields = {
        "delivery_date": (data.get("delivery_date") or today_cordoba()).strip(),
        "customer_name": (data.get("customer_name") or "").strip(),
        "customer_phone": (data.get("customer_phone") or "").strip(),
        "address_raw": (data.get("address_raw") or "").strip(),
        "address_normalized": (data.get("address_normalized") or "").strip(),
        "locality": (data.get("locality") or "Córdoba").strip(),
        "lat": data.get("lat"),
        "lng": data.get("lng"),
        "geocode_status": (data.get("geocode_status") or "pending").strip(),
        "time_from": (data.get("time_from") or "").strip(),
        "time_to": (data.get("time_to") or "").strip(),
        "time_slot": (data.get("time_slot") or "cualquiera").strip(),
        "facebook_profile": (data.get("facebook_profile") or "").strip(),
        "product_summary": (data.get("product_summary") or "").strip(),
        "amount_ars": int(data.get("amount_ars") or 0),
        "payment_status": (data.get("payment_status") or "contra_entrega").strip(),
        "notes": (data.get("notes") or "").strip(),
        "status": (data.get("status") or "pendiente").strip(),
        "route_order": int(data.get("route_order") or 0),
        "source": (data.get("source") or "web").strip(),
        "created_at": ts,
        "updated_at": ts,
    }
    if not fields["address_raw"]:
        raise ValueError("La dirección es obligatoria.")

    cols = ", ".join(fields.keys())
    placeholders = ", ".join(["?"] * len(fields))
    with get_conn() as conn:
        cur = conn.execute(
            f"INSERT INTO deliveries ({cols}) VALUES ({placeholders})",
            tuple(fields.values()),
        )
        new_id = cur.lastrowid
        conn.commit()
    return get_delivery(new_id)


def update_delivery(delivery_id: int, patch: dict) -> dict | None:
    init_db()
    allowed = {
        "delivery_date",
        "customer_name",
        "customer_phone",
        "address_raw",
        "address_normalized",
        "locality",
        "lat",
        "lng",
        "geocode_status",
        "time_from",
        "time_to",
        "time_slot",
        "facebook_profile",
        "product_summary",
        "amount_ars",
        "payment_status",
        "notes",
        "status",
        "route_order",
        "archived",
    }
    updates = {}
    for k, v in patch.items():
        if k in allowed:
            if k in ("amount_ars", "route_order", "archived"):
                updates[k] = int(v or 0)
            elif k in ("lat", "lng"):
                updates[k] = float(v) if v is not None and v != "" else None
            else:
                updates[k] = (v or "").strip() if isinstance(v, str) else v
    if not updates:
        return get_delivery(delivery_id)
    updates["updated_at"] = now_iso()

    set_clause = ", ".join([f"{k} = ?" for k in updates.keys()])
    values = list(updates.values()) + [delivery_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE deliveries SET {set_clause} WHERE id = ?", values)
        conn.commit()
    return get_delivery(delivery_id)


def delete_delivery(delivery_id: int) -> bool:
    init_db()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))
        conn.commit()
        return cur.rowcount > 0


def _scope_sql(scope: str) -> str:
    if scope == "done":
        return "AND status = 'entregado'"
    if scope == "cancelled":
        return "AND status = 'cancelado'"
    if scope == "pending":
        return "AND status IN ('pendiente', 'en_camino')"
    return ""


def archive_deliveries_for_date(delivery_date: str, scope: str = "all") -> int:
    init_db()
    target_date = (delivery_date or today_cordoba()).strip()
    extra = _scope_sql(scope)
    with get_conn() as conn:
        cur = conn.execute(
            f"""
            UPDATE deliveries
            SET archived = 1, route_order = 0, updated_at = ?
            WHERE delivery_date = ? AND COALESCE(archived, 0) = 0 {extra}
            """,
            (now_iso(), target_date),
        )
        conn.commit()
        return cur.rowcount


def clear_route_order(delivery_date: str) -> int:
    init_db()
    target_date = (delivery_date or today_cordoba()).strip()
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE deliveries
            SET route_order = 0, updated_at = ?
            WHERE delivery_date = ? AND COALESCE(archived, 0) = 0
            """,
            (now_iso(), target_date),
        )
        conn.commit()
        return cur.rowcount


def delete_deliveries_for_date(delivery_date: str, scope: str = "all") -> int:
    init_db()
    target_date = (delivery_date or today_cordoba()).strip()
    extra = _scope_sql(scope)
    with get_conn() as conn:
        cur = conn.execute(
            f"""
            DELETE FROM deliveries
            WHERE delivery_date = ? AND COALESCE(archived, 0) = 0 {extra}
            """,
            (target_date,),
        )
        conn.commit()
        return cur.rowcount


def get_cached_geocode(query_key: str) -> dict | None:
    init_db()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM geocode_cache WHERE query_key = ?",
            (query_key,),
        ).fetchone()
    return _row_to_dict(row) if row else None


def save_cached_geocode(query_key: str, formatted_address: str, locality: str, lat: float, lng: float, provider: str) -> None:
    init_db()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO geocode_cache (query_key, formatted_address, locality, lat, lng, provider, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(query_key) DO UPDATE SET
                formatted_address = excluded.formatted_address,
                locality = excluded.locality,
                lat = excluded.lat,
                lng = excluded.lng,
                provider = excluded.provider,
                updated_at = excluded.updated_at
            """,
            (query_key, formatted_address, locality, float(lat), float(lng), provider, now_iso()),
        )
        conn.commit()


def create_support_report(data: dict) -> dict:
    init_db()
    ts = now_iso()
    fields = {
        "category": (data.get("category") or "Soporte").strip(),
        "description": (data.get("description") or "").strip(),
        "context_detail": (data.get("context_detail") or "").strip(),
        "app_date": (data.get("app_date") or "").strip(),
        "device_info": (data.get("device_info") or "").strip(),
        "attachments_count": int(data.get("attachments_count") or 0),
        "target_email": (data.get("target_email") or "ctapls2021@gmail.com").strip(),
        "email_sent": int(data.get("email_sent") or 0),
        "email_error": (data.get("email_error") or "").strip(),
        "created_at": ts,
    }
    cols = ", ".join(fields.keys())
    placeholders = ", ".join(["?"] * len(fields))
    with get_conn() as conn:
        cur = conn.execute(
            f"INSERT INTO support_reports ({cols}) VALUES ({placeholders})",
            tuple(fields.values()),
        )
        new_id = cur.lastrowid
        row = conn.execute("SELECT * FROM support_reports WHERE id = ?", (new_id,)).fetchone()
        conn.commit()
    return _row_to_dict(row)


def update_support_report(report_id: int, patch: dict) -> dict | None:
    init_db()
    allowed = {"email_sent", "email_error"}
    updates = {k: patch[k] for k in allowed if k in patch}
    if not updates:
        return None
    set_clause = ", ".join([f"{k} = ?" for k in updates.keys()])
    values = list(updates.values()) + [int(report_id)]
    with get_conn() as conn:
        conn.execute(f"UPDATE support_reports SET {set_clause} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM support_reports WHERE id = ?", (int(report_id),)).fetchone()
        conn.commit()
    return _row_to_dict(row) if row else None


def list_support_reports(limit: int = 50) -> list[dict]:
    init_db()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM support_reports ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]
