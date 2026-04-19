"""
app.py — Proximity Monitor Mk2.1
Flask + Flask-SocketIO backend.

Features:
  - OUI manufacturer enrichment at detection time
  - Known device labels stored in SQLite
  - Unknown device toast alerts via Socket.IO
  - Per-device probing (GATT for BLE, SDP for Classic BT)
  - APScheduler midnight CSV log saves to ./logs/
  - Log listing and download endpoints
"""

import csv
import io
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory
from flask_socketio import SocketIO
from apscheduler.schedulers.background import BackgroundScheduler

import oui
from scanner import DeviceScanner

# ── Configuration ──────────────────────────────────────────────────────────────

BASE_DIR   = Path(__file__).parent
DB_PATH    = BASE_DIR / "proximity.db"
LOGS_DIR   = BASE_DIR / "logs"
LOG_FORMAT = "%(asctime)s  %(levelname)-8s  %(name)s — %(message)s"

logging.basicConfig(format=LOG_FORMAT, level=logging.INFO)
logger = logging.getLogger("app")

LOGS_DIR.mkdir(exist_ok=True)

# ── Flask / Socket.IO ──────────────────────────────────────────────────────────

app = Flask(__name__)
app.config["SECRET_KEY"] = "prx-mk2-s3cr3t-k3y"
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# ── Database ───────────────────────────────────────────────────────────────────

def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS devices (
                mac          TEXT    PRIMARY KEY,
                name         TEXT,
                type         TEXT,
                rssi         INTEGER,
                manufacturer TEXT    DEFAULT 'Unknown',
                first_seen   TEXT,
                last_seen    TEXT,
                status       TEXT    DEFAULT 'present',
                appearances  INTEGER DEFAULT 1,
                probe_data   TEXT    DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                mac        TEXT,
                name       TEXT,
                type       TEXT,
                event_type TEXT,
                timestamp  TEXT
            );

            CREATE TABLE IF NOT EXISTS known_devices (
                mac      TEXT PRIMARY KEY,
                label    TEXT NOT NULL,
                added_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_events_ts  ON events(timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_events_mac ON events(mac);
        """)

        # Non-destructive migrations for upgrades from earlier versions
        for col, defn in [
            ("manufacturer", "TEXT DEFAULT 'Unknown'"),
            ("probe_data",   "TEXT DEFAULT NULL"),
            ("appearances",  "INTEGER DEFAULT 1"),
        ]:
            try:
                conn.execute(f"ALTER TABLE devices ADD COLUMN {col} {defn}")
                logger.info(f"Migration: added column '{col}'")
            except sqlite3.OperationalError:
                pass  # Column already exists

    logger.info(f"Database ready: {DB_PATH}")


def upsert_device(device: dict) -> None:
    with get_db() as conn:
        conn.execute("""
            INSERT INTO devices
              (mac, name, type, rssi, manufacturer, first_seen, last_seen,
               status, appearances, probe_data)
            VALUES
              (:mac, :name, :type, :rssi, :manufacturer, :first_seen, :last_seen,
               :status, :appearances, :probe_data)
            ON CONFLICT(mac) DO UPDATE SET
                name         = excluded.name,
                rssi         = excluded.rssi,
                manufacturer = excluded.manufacturer,
                last_seen    = excluded.last_seen,
                status       = excluded.status,
                appearances  = excluded.appearances,
                probe_data   = COALESCE(excluded.probe_data, devices.probe_data)
        """, {
            **device,
            "probe_data": (
                json.dumps(device["probe_data"])
                if device.get("probe_data") else None
            ),
        })


def insert_event(event_type: str, device: dict) -> None:
    with get_db() as conn:
        conn.execute("""
            INSERT INTO events (mac, name, type, event_type, timestamp)
            VALUES (?, ?, ?, ?, ?)
        """, (device["mac"], device["name"], device["type"],
              event_type, datetime.now().isoformat()))
        # Rolling window — keep latest 500 events
        conn.execute("""
            DELETE FROM events WHERE id NOT IN (
                SELECT id FROM events ORDER BY timestamp DESC LIMIT 500
            )
        """)


def get_known(mac: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM known_devices WHERE mac = ?", (mac,)
        ).fetchone()
    return dict(row) if row else None


def enrich(dev: dict) -> dict:
    """Attach label, is_known, and deserialise probe_data."""
    known = get_known(dev["mac"])
    dev["label"]    = known["label"] if known else None
    dev["is_known"] = known is not None
    if isinstance(dev.get("probe_data"), str):
        try:
            dev["probe_data"] = json.loads(dev["probe_data"])
        except (json.JSONDecodeError, TypeError):
            dev["probe_data"] = None
    return dev


def row_to_dict(row: sqlite3.Row) -> dict:
    return dict(row)

# ── Daily log export ───────────────────────────────────────────────────────────

def build_csv(date_str: str) -> str:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT
                e.timestamp,
                e.mac,
                COALESCE(k.label, '')         AS label,
                COALESCE(d.manufacturer, '')  AS manufacturer,
                COALESCE(d.appearances, 1)    AS appearances,
                e.type,
                e.event_type
            FROM events e
            LEFT JOIN known_devices k ON e.mac = k.mac
            LEFT JOIN devices       d ON e.mac = d.mac
            WHERE DATE(e.timestamp) = ?
            ORDER BY e.timestamp ASC
        """, (date_str,)).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "timestamp", "mac", "label", "manufacturer",
        "appearances", "type", "event_type",
    ])
    for row in rows:
        writer.writerow(list(row))
    return buf.getvalue()


def save_daily_log(date_str: str | None = None) -> None:
    if date_str is None:
        date_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    path = LOGS_DIR / f"{date_str}.csv"
    content = build_csv(date_str)
    path.write_text(content, encoding="utf-8")
    logger.info(f"Daily log saved: {path} ({len(content):,} bytes)")


def schedule_daily_logs() -> BackgroundScheduler:
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        save_daily_log, "cron",
        hour=0, minute=0,
        id="daily_log", replace_existing=True,
    )
    scheduler.start()
    logger.info("Daily log scheduler started — runs at midnight")
    return scheduler

# ── Scanner callbacks ──────────────────────────────────────────────────────────

def on_device_update(event_type: str, device: dict) -> None:
    upsert_device(device)
    enrich(device)

    if event_type in ("appeared", "disappeared"):
        insert_event(event_type, device)

    # Alert on first appearance of any unlabelled device
    if event_type == "appeared" and not device["is_known"]:
        socketio.emit("unknown_device_alert", device)

    socketio.emit("device_event", {
        "event":     event_type,
        "device":    device,
        "timestamp": datetime.now().isoformat(),
    })


def on_probe_result(mac: str, probe_data: dict) -> None:
    """Called by scanner thread pool when a probe completes."""
    with get_db() as conn:
        conn.execute(
            "UPDATE devices SET probe_data = ? WHERE mac = ?",
            (json.dumps(probe_data), mac),
        )
    socketio.emit("probe_result", {"mac": mac, "probe_data": probe_data})
    logger.info(f"Probe complete: {mac} — success={probe_data.get('success')}")

# ── HTTP routes: devices ───────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/devices")
def api_devices():
    status_filter = request.args.get("status")
    with get_db() as conn:
        if status_filter:
            rows = conn.execute(
                "SELECT * FROM devices WHERE status = ? ORDER BY last_seen DESC",
                (status_filter,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM devices ORDER BY last_seen DESC"
            ).fetchall()
    return jsonify([enrich(row_to_dict(r)) for r in rows])


@app.route("/api/devices/<mac>", methods=["DELETE"])
def api_forget_device(mac: str):
    mac = mac.upper()
    with get_db() as conn:
        conn.execute("DELETE FROM devices        WHERE mac = ?", (mac,))
        conn.execute("DELETE FROM events         WHERE mac = ?", (mac,))
        conn.execute("DELETE FROM known_devices  WHERE mac = ?", (mac,))
    socketio.emit("device_removed", {"mac": mac})
    return jsonify({"ok": True})

# ── HTTP routes: probing ───────────────────────────────────────────────────────

@app.route("/api/devices/<mac>/probe", methods=["POST"])
def api_probe_device(mac: str):
    mac = mac.upper()
    with get_db() as conn:
        row = conn.execute(
            "SELECT type FROM devices WHERE mac = ?", (mac,)
        ).fetchone()
    if not row:
        return jsonify({"error": "device not found"}), 404
    dtype = row["type"]
    socketio.emit("probe_started", {"mac": mac})
    scanner.probe_device(mac, dtype, on_probe_result)
    return jsonify({"ok": True, "mac": mac, "type": dtype})

# ── HTTP routes: labels ────────────────────────────────────────────────────────

@app.route("/api/devices/<mac>/label", methods=["PUT"])
def api_set_label(mac: str):
    mac   = mac.upper()
    body  = request.get_json(force=True) or {}
    label = (body.get("label") or "").strip()
    if not label:
        return jsonify({"error": "label required"}), 400
    with get_db() as conn:
        conn.execute("""
            INSERT INTO known_devices (mac, label, added_at) VALUES (?, ?, ?)
            ON CONFLICT(mac) DO UPDATE SET label = excluded.label
        """, (mac, label, datetime.now().isoformat()))
    socketio.emit("device_labelled", {"mac": mac, "label": label})
    return jsonify({"ok": True, "mac": mac, "label": label})


@app.route("/api/devices/<mac>/label", methods=["DELETE"])
def api_remove_label(mac: str):
    mac = mac.upper()
    with get_db() as conn:
        conn.execute("DELETE FROM known_devices WHERE mac = ?", (mac,))
    socketio.emit("device_unlabelled", {"mac": mac})
    return jsonify({"ok": True})

# ── HTTP routes: stats ─────────────────────────────────────────────────────────

@app.route("/api/stats")
def api_stats():
    with get_db() as conn:
        active  = conn.execute("SELECT COUNT(*) FROM devices WHERE status='present'").fetchone()[0]
        total   = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        unknown = conn.execute("""
            SELECT COUNT(*) FROM devices
            WHERE status = 'present'
            AND mac NOT IN (SELECT mac FROM known_devices)
        """).fetchone()[0]
        bt      = conn.execute("SELECT COUNT(*) FROM devices WHERE type='bluetooth' AND status='present'").fetchone()[0]
        ble     = conn.execute("SELECT COUNT(*) FROM devices WHERE type='ble'       AND status='present'").fetchone()[0]
        today   = conn.execute(
            "SELECT COUNT(*) FROM events WHERE DATE(timestamp) = DATE('now')"
        ).fetchone()[0]
    return jsonify({
        "active":       active,
        "total_seen":   total,
        "unknown":      unknown,
        "today_events": today,
        "by_type":      {"bluetooth": bt, "ble": ble, "wifi": 0},
    })

# ── HTTP routes: events ────────────────────────────────────────────────────────

@app.route("/api/events")
def api_events():
    limit = min(int(request.args.get("limit", 100)), 500)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY timestamp DESC LIMIT ?", (limit,)
        ).fetchall()
    return jsonify([row_to_dict(r) for r in rows])

# ── HTTP routes: logs ──────────────────────────────────────────────────────────

@app.route("/api/logs")
def api_list_logs():
    files = sorted(LOGS_DIR.glob("*.csv"), reverse=True)
    return jsonify([{
        "filename": f.name,
        "date":     f.stem,
        "size":     f.stat().st_size,
        "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
    } for f in files])


@app.route("/api/logs/<filename>")
def api_download_log(filename: str):
    if not filename.endswith(".csv") or "/" in filename or ".." in filename:
        return jsonify({"error": "invalid filename"}), 400
    return send_from_directory(LOGS_DIR, filename, as_attachment=True)


@app.route("/api/logs/export-now", methods=["POST"])
def api_export_now():
    today = datetime.now().strftime("%Y-%m-%d")
    save_daily_log(today)
    return jsonify({"ok": True, "filename": f"{today}.csv"})

# ── Socket.IO events ───────────────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    logger.info(f"Client connected: {request.sid}")
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM devices ORDER BY last_seen DESC"
        ).fetchall()
    snapshot = [enrich(row_to_dict(r)) for r in rows]
    socketio.emit("snapshot", snapshot, room=request.sid)


@socketio.on("disconnect")
def on_disconnect():
    logger.info(f"Client disconnected: {request.sid}")

# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    oui.load()
    init_db()
    schedule_daily_logs()

    scanner = DeviceScanner(on_device_update)
    scan_thread = threading.Thread(
        target=scanner.run, daemon=True, name="scanner"
    )
    scan_thread.start()
    logger.info("Scanner thread started")

    logger.info("Web server starting on http://0.0.0.0:5000")
    socketio.run(
        app,
        host="0.0.0.0",
        port=5000,
        debug=False,
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
