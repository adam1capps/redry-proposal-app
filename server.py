#!/usr/bin/env python3
"""
ReDry Proposal Builder - Flask API Server
PostgreSQL storage, Stripe payments, SendGrid emails, proposal lifecycle tracking.
"""

from flask import Flask, request, jsonify, send_file, send_from_directory, session
from flask_cors import CORS
from proposal_generator import (generate_proposal_pdf, generate_client_pdf,
    generate_fixed_proposal_pdf, generate_fixed_client_pdf,
    generate_mri_proposal_pdf, generate_mri_client_pdf, safe_float, safe_int)
import os, io, json, uuid, stripe, traceback, psycopg2, psycopg2.extras, hashlib, secrets, functools, hmac, re
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:
    ZoneInfo = None
    ZoneInfoNotFoundError = Exception
from html import escape as html_escape
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__, static_folder="static")
# Render terminates TLS at its edge and forwards plain HTTP to gunicorn, so
# without this Flask reports wsgi.url_scheme='http' and every link we generate
# comes out as http:// -- which browsers show a "Not secure" interstitial for
# and corporate mail filters flag on the way in. Honor the proxy's headers.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(32))
ALLOWED_ORIGINS = os.environ.get("CORS_ORIGINS", "").split(",") if os.environ.get("CORS_ORIGINS") else []
CORS(app, origins=ALLOWED_ORIGINS if ALLOWED_ORIGINS else ["*"], supports_credentials=True)

_PID_RE = re.compile(r'^[a-f0-9]{6,64}$')
_TOKEN_RE = re.compile(r'^[a-f0-9]{32}$')
def validate_pid(pid):
    if not _PID_RE.match(pid):
        return None
    return pid

# ─── Auth ───
TEAM_PASSWORD = os.environ.get("TEAM_PASSWORD", "")
if not TEAM_PASSWORD:
    print("WARNING: TEAM_PASSWORD not set. Auth will be disabled.")

def require_auth(f):
    """Decorator to protect admin/builder routes."""
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if not TEAM_PASSWORD:
            return f(*args, **kwargs)
        token = request.headers.get("X-Auth-Token") or request.cookies.get("auth_token") or ""
        stored = session.get("auth_token", "")
        if not token or not stored or not hmac.compare_digest(token, stored):
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper

stripe.api_key = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_PK = os.environ.get("STRIPE_PUBLISHABLE_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
GOOGLE_MAPS_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
SENDGRID_API_KEY = os.environ.get("SENDGRID_API_KEY", "")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "adam@re-dry.com")
NOTIFY_EMAILS = [e.strip() for e in os.environ.get("NOTIFY_EMAILS", "adam@re-dry.com,regina@re-dry.com").split(",") if e.strip()]
FROM_EMAIL = os.environ.get("FROM_EMAIL", "adam@re-dry.com")
# Set this in production to pin every generated link to one canonical origin
# (e.g. https://proposals.re-dry.com). Wins over anything inferred from the
# request, so a custom domain or a proxy quirk can never emit an http:// link.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1")

def public_base_url():
    """Absolute origin for links handed to clients: proposal links, email
    buttons, PDF footers, and Stripe return URLs.

    Every one of those is read by someone else's browser or mail scanner, so
    an http:// origin gets flagged as unsafe even though the host redirects.
    PUBLIC_BASE_URL wins when set; otherwise take the request origin (ProxyFix
    has already applied X-Forwarded-Proto) and upgrade a stray http:// to
    https:// for any non-local host as a last line of defense. Local
    development keeps http so it stays usable."""
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    base = request.host_url.rstrip("/")
    host = (request.host or "").split(":")[0].lower()
    if base.startswith("http://") and host not in _LOCAL_HOSTS and not host.endswith(".local"):
        base = "https://" + base[len("http://"):]
    return base
REPLY_TO_EMAIL = os.environ.get("REPLY_TO_EMAIL", "adam@re-dry.com")

for name, val in [("STRIPE_SECRET_KEY", stripe.api_key), ("STRIPE_PUBLISHABLE_KEY", STRIPE_PK),
                   ("GOOGLE_MAPS_API_KEY", GOOGLE_MAPS_KEY), ("DATABASE_URL", DATABASE_URL),
                   ("SENDGRID_API_KEY", SENDGRID_API_KEY)]:
    if not val: print(f"WARNING: {name} not set.")

@app.after_request
def _security_headers(resp):
    """Baseline hardening for a site that clients open from an emailed link.

    HSTS is the one that matters for the "not secure" complaint: once a
    browser has seen it, an http:// link to this host is upgraded internally
    and never leaves as an insecure request. Only sent over https so a local
    http dev server can't pin itself.

    No CSP here on purpose -- the SPA is a single inline text/babel script
    compiled in the browser, so any useful policy would need 'unsafe-inline'
    plus 'unsafe-eval' and would buy nothing while risking a blank app.
    """
    if request.is_secure:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp

# ─── Auth Routes ───
@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json() or {}
    pw = data.get("password", "")
    if not TEAM_PASSWORD:
        token = secrets.token_hex(32)
        session["auth_token"] = token
        return jsonify({"ok": True, "token": token})
    if hmac.compare_digest(pw, TEAM_PASSWORD):
        token = secrets.token_hex(32)
        session["auth_token"] = token
        return jsonify({"ok": True, "token": token})
    return jsonify({"error": "Invalid password"}), 401

@app.route("/api/auth/check")
def auth_check():
    if not TEAM_PASSWORD:
        return jsonify({"authenticated": True, "authRequired": False})
    token = request.headers.get("X-Auth-Token") or request.cookies.get("auth_token") or ""
    stored = session.get("auth_token", "")
    if token and stored and hmac.compare_digest(token, stored):
        return jsonify({"authenticated": True, "authRequired": True})
    return jsonify({"authenticated": False, "authRequired": True})

@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("auth_token", None)
    return jsonify({"ok": True})

@app.route("/health")
def health_check():
    return jsonify({"status": "ok"})

# ─── Database ───
def get_db():
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    return conn

_INIT_DB_OK = False
_INIT_DB_LAST_ERROR = None

def _exec_ignore_dup(cur, sql):
    """Run a DDL statement, swallowing duplicate-object errors from races
    between concurrent gunicorn workers. CREATE...IF NOT EXISTS is not
    fully atomic in Postgres' system catalog, so two workers running the
    same DDL at the same time can collide on pg_class_relname_nsp_index."""
    try:
        cur.execute(sql)
    except (psycopg2.errors.DuplicateTable,
            psycopg2.errors.DuplicateObject,
            psycopg2.errors.UniqueViolation) as e:
        print(f"init_db: ignoring expected race on concurrent DDL: {e}")

def init_db():
    global _INIT_DB_OK, _INIT_DB_LAST_ERROR
    if not DATABASE_URL:
        print("WARNING: No DATABASE_URL. Database features disabled.")
        return
    import time
    delays = [0, 2, 4, 8, 16]
    for attempt, delay in enumerate(delays):
        if delay: time.sleep(delay)
        try:
            conn = get_db()
            cur = conn.cursor()
            _exec_ignore_dup(cur, """CREATE TABLE IF NOT EXISTS proposals (
                id TEXT PRIMARY KEY, config JSONB NOT NULL, status TEXT DEFAULT 'draft',
                created_at TIMESTAMPTZ DEFAULT NOW(), sent_at TIMESTAMPTZ,
                viewed_at TIMESTAMPTZ, signed_at TIMESTAMPTZ, paid_at TIMESTAMPTZ)""")
            # Vent map binary lives with the proposal so it survives ephemeral
            # filesystem wipes on Render/Railway free tiers.
            _exec_ignore_dup(cur, "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS vent_map_bytes BYTEA")
            _exec_ignore_dup(cur, "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS vent_map_filename TEXT")
            _exec_ignore_dup(cur, """CREATE TABLE IF NOT EXISTS signatures (
                id SERIAL PRIMARY KEY, proposal_id TEXT REFERENCES proposals(id),
                signer_name TEXT, signer_date TEXT, selected_option INT,
                ip_address TEXT, user_agent TEXT, signed_at TIMESTAMPTZ DEFAULT NOW(), proof JSONB)""")
            _exec_ignore_dup(cur, """CREATE TABLE IF NOT EXISTS payments (
                id SERIAL PRIMARY KEY, proposal_id TEXT REFERENCES proposals(id),
                option_num INT, payment_number INT, amount_cents INT,
                method TEXT, stripe_session_id TEXT, paid_at TIMESTAMPTZ DEFAULT NOW(), details JSONB)""")
            _exec_ignore_dup(cur, """CREATE TABLE IF NOT EXISTS proposal_events (
                id SERIAL PRIMARY KEY, proposal_id TEXT REFERENCES proposals(id),
                event_type TEXT, details JSONB, created_at TIMESTAMPTZ DEFAULT NOW())""")
            _exec_ignore_dup(cur, """CREATE UNIQUE INDEX IF NOT EXISTS payments_stripe_session_unique
                ON payments(stripe_session_id) WHERE stripe_session_id IS NOT NULL AND stripe_session_id != ''""")
            # Supports the engagement aggregates that feed /api/proposals and
            # /api/dashboard view counts. Without it, every dashboard load
            # full-scans proposal_events.
            _exec_ignore_dup(cur, """CREATE INDEX IF NOT EXISTS proposal_events_pid_type
                ON proposal_events(proposal_id, event_type)""")
            # A Roof MRI proposal can cover several addresses, each with its
            # own overhead image, so one BYTEA column on `proposals` no longer
            # suffices. Images are NOT stored in the config JSONB: /api/analytics
            # re-scans every config across 23 time windows on each dashboard
            # load, and photos there would drag every image ever uploaded
            # through Postgres. The legacy vent_map_bytes column is kept and
            # still written for single-image proposals; the read path prefers
            # this table and falls back, so no backfill is required.
            _exec_ignore_dup(cur, """CREATE TABLE IF NOT EXISTS proposal_images (
                id SERIAL PRIMARY KEY, proposal_id TEXT REFERENCES proposals(id),
                sort_order INT NOT NULL DEFAULT 0, label TEXT, filename TEXT,
                mime_type TEXT, image_bytes BYTEA, created_at TIMESTAMPTZ DEFAULT NOW())""")
            _exec_ignore_dup(cur, """CREATE INDEX IF NOT EXISTS proposal_images_pid
                ON proposal_images(proposal_id, sort_order)""")
            # Overview share link. A random 128-bit token, deliberately NOT
            # derivable from the 12-hex proposal id, and deliberately stored
            # in a column rather than the config JSONB: config round-trips to
            # the browser and through _sanitize_incoming_config, so a token
            # there would both leak to the GC and get stripped on save.
            _exec_ignore_dup(cur, "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS share_token TEXT")
            _exec_ignore_dup(cur, """CREATE UNIQUE INDEX IF NOT EXISTS proposals_share_token_unique
                ON proposals(share_token) WHERE share_token IS NOT NULL""")
            conn.close()
            _INIT_DB_OK = True
            _INIT_DB_LAST_ERROR = None
            print("PostgreSQL: Tables ready.")
            return
        except Exception as e:
            _INIT_DB_LAST_ERROR = str(e)
            print(f"PostgreSQL init attempt {attempt + 1}/{len(delays)} failed: {e}")
    print(f"PostgreSQL init: gave up after {len(delays)} attempts. Last error: {_INIT_DB_LAST_ERROR}")

init_db()

def db_store_proposal(pid, config, status="draft", vent_map_bytes=None, vent_map_filename=None):
    """Persist the proposal config (and optional vent map binary) to Postgres.

    Raises on failure so callers can surface the error rather than silently
    handing the user a link that only exists on ephemeral storage.
    """
    if not DATABASE_URL: return
    conn = get_db(); cur = conn.cursor()
    try:
        # Self-heal: ensure the vent_map_* columns exist even if init_db lost
        # a startup race or never completed. Idempotent and cheap.
        _exec_ignore_dup(cur, "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS vent_map_bytes BYTEA")
        _exec_ignore_dup(cur, "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS vent_map_filename TEXT")
        # ON CONFLICT preserves the existing row's `status` and
        # `created_at`. The lifecycle (draft -> sent -> viewed -> signed ->
        # paid) is owned by db_update_status; refreshing a proposal's share
        # link via generate_proposal_link must not bounce status back to
        # 'draft' on an already-sent proposal.
        if vent_map_bytes is not None:
            cur.execute("""INSERT INTO proposals (id, config, status, vent_map_bytes, vent_map_filename)
                           VALUES (%s, %s, %s, %s, %s)
                           ON CONFLICT (id) DO UPDATE SET config=EXCLUDED.config,
                               vent_map_bytes=EXCLUDED.vent_map_bytes, vent_map_filename=EXCLUDED.vent_map_filename""",
                        (pid, json.dumps(config), status, psycopg2.Binary(vent_map_bytes), vent_map_filename))
        else:
            cur.execute("""INSERT INTO proposals (id, config, status) VALUES (%s, %s, %s)
                           ON CONFLICT (id) DO UPDATE SET config=EXCLUDED.config""",
                        (pid, json.dumps(config), status))
    finally:
        conn.close()

def db_load_vent_map(pid):
    """Return (bytes, filename) for the proposal's vent map, or (None, None)."""
    if not DATABASE_URL: return (None, None)
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT vent_map_bytes, vent_map_filename FROM proposals WHERE id=%s", (pid,))
        row = cur.fetchone(); conn.close()
        if not row or row[0] is None: return (None, None)
        return (bytes(row[0]), row[1])
    except Exception as e:
        print(f"DB error (load_vent_map): {e}")
        return (None, None)

def db_store_images(pid, images):
    """Replace the proposal's image set. `images` is a list of
    (filename, bytes, mime_type, label). Called only when the operator
    actually uploaded files, so a regenerate without new uploads preserves
    what is already stored (same contract as vent_map_bytes)."""
    if not DATABASE_URL or not images: return
    try:
        conn = get_db(); cur = conn.cursor()
        _exec_ignore_dup(cur, """CREATE TABLE IF NOT EXISTS proposal_images (
            id SERIAL PRIMARY KEY, proposal_id TEXT REFERENCES proposals(id),
            sort_order INT NOT NULL DEFAULT 0, label TEXT, filename TEXT,
            mime_type TEXT, image_bytes BYTEA, created_at TIMESTAMPTZ DEFAULT NOW())""")
        cur.execute("DELETE FROM proposal_images WHERE proposal_id=%s", (pid,))
        for i, (fname, fbytes, mime, label) in enumerate(images):
            cur.execute("""INSERT INTO proposal_images
                           (proposal_id, sort_order, label, filename, mime_type, image_bytes)
                           VALUES (%s,%s,%s,%s,%s,%s)""",
                        (pid, i, label, fname, mime, psycopg2.Binary(fbytes)))
        conn.close()
    except Exception as e:
        print(f"DB error (store_images): {e}")

def db_load_images(pid):
    """Return [(sort_order, label, filename, mime_type, bytes)] ordered."""
    if not DATABASE_URL: return []
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("""SELECT sort_order, label, filename, mime_type, image_bytes
                       FROM proposal_images WHERE proposal_id=%s ORDER BY sort_order""", (pid,))
        rows = cur.fetchall(); conn.close()
        return [(r[0], r[1], r[2], r[3], bytes(r[4]) if r[4] is not None else None) for r in rows]
    except Exception as e:
        print(f"DB error (load_images): {e}")
        return []

def db_update_status(pid, status, ts_field=None):
    if not DATABASE_URL: return
    try:
        conn = get_db(); cur = conn.cursor(); now = datetime.now(timezone.utc)
        if ts_field:
            cur.execute(f"UPDATE proposals SET status=%s, {ts_field}=%s WHERE id=%s", (status, now, pid))
        else:
            cur.execute("UPDATE proposals SET status=%s WHERE id=%s", (status, pid))
        conn.close()
    except Exception as e: print(f"DB error (update_status): {e}")

_STATUS_ORDER = {"draft": 0, "sent": 1, "viewed": 2, "signed": 3, "paid": 4}
def db_update_status_if_earlier(pid, status, ts_field=None):
    """Only update status if the new status is later in the lifecycle."""
    if not DATABASE_URL: return
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT status FROM proposals WHERE id=%s", (pid,))
        row = cur.fetchone()
        if row and _STATUS_ORDER.get(row[0], -1) >= _STATUS_ORDER.get(status, 0):
            conn.close()
            return
        conn.close()
        db_update_status(pid, status, ts_field)
    except Exception as e: print(f"DB error (update_status_if_earlier): {e}")

def db_get_or_create_share_token(pid):
    """Get-or-create this proposal's overview token. Race-safe: the UPDATE is
    guarded on share_token IS NULL and we re-read afterwards, so two
    concurrent callers converge on whichever token won. Returns None when
    there is no database or the row is missing."""
    if not DATABASE_URL: return None
    try:
        conn = get_db(); cur = conn.cursor()
        _exec_ignore_dup(cur, "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS share_token TEXT")
        cur.execute("SELECT share_token FROM proposals WHERE id=%s", (pid,))
        row = cur.fetchone()
        if not row:
            conn.close(); return None
        if row[0]:
            conn.close(); return row[0]
        cur.execute("UPDATE proposals SET share_token=%s WHERE id=%s AND share_token IS NULL",
                    (secrets.token_hex(16), pid))
        cur.execute("SELECT share_token FROM proposals WHERE id=%s", (pid,))
        token = cur.fetchone()[0]
        conn.close()
        return token
    except Exception as e:
        print(f"DB error (share_token): {e}")
        return None

def db_find_by_share_token(token):
    """(pid, config) for a share token, or (None, None)."""
    if not DATABASE_URL: return (None, None)
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT id, config FROM proposals WHERE share_token=%s", (token,))
        row = cur.fetchone(); conn.close()
        if not row: return (None, None)
        cfg = row[1] if isinstance(row[1], dict) else json.loads(row[1] or "{}")
        return (row[0], cfg)
    except Exception as e:
        print(f"DB error (find_by_share_token): {e}")
        return (None, None)

def db_log_event(pid, event_type, details=None):
    if not DATABASE_URL: return
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("INSERT INTO proposal_events (proposal_id, event_type, details) VALUES (%s, %s, %s)",
                    (pid, event_type, json.dumps(details or {})))
        conn.close()
    except Exception as e: print(f"DB error (log_event): {e}")

def db_store_signature(pid, sig_data):
    if not DATABASE_URL: return
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("""INSERT INTO signatures (proposal_id, signer_name, signer_date, selected_option,
                       ip_address, user_agent, proof) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (pid, sig_data.get("signerName"), sig_data.get("signerDate"),
                     sig_data.get("selectedOption"), sig_data.get("ipAddress"),
                     sig_data.get("userAgent"), json.dumps(sig_data)))
        conn.close()
    except Exception as e: print(f"DB error (store_signature): {e}")

def db_store_payment(pid, pmt_data):
    if not DATABASE_URL: return True
    try:
        conn = get_db(); cur = conn.cursor()
        sid = pmt_data.get("stripeSessionId") or None
        cur.execute("""INSERT INTO payments (proposal_id, option_num, payment_number, amount_cents,
                       method, stripe_session_id, details) VALUES (%s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT DO NOTHING""",
                    (pid, pmt_data.get("option"), pmt_data.get("paymentNumber"),
                     pmt_data.get("amountCents"), pmt_data.get("method"),
                     sid, json.dumps(pmt_data)))
        inserted = cur.rowcount > 0
        conn.close()
        return inserted
    except Exception as e:
        print(f"DB error (store_payment): {e}")
        return False

# ─── Email (SendGrid) ───
def send_email(to_emails, subject, html_body, attachments=None, reply_to=None):
    if not SENDGRID_API_KEY:
        print(f"SKIP EMAIL (no key): {subject} -> {to_emails}")
        return False
    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import (Mail, Attachment, FileContent, FileName,
            FileType, Disposition, ReplyTo, Header)
        import base64
        if isinstance(to_emails, str): to_emails = [to_emails]

        message = Mail(
            from_email=(FROM_EMAIL, "Adam Capps | ReDry"),
            to_emails=to_emails,
            subject=subject,
            html_content=html_body
        )

        # Reply-To so client replies go to a real person
        message.reply_to = ReplyTo(reply_to or REPLY_TO_EMAIL, "Adam Capps")

        # Deliverability headers
        message.header = Header("X-Priority", "3")  # Normal priority (not spammy)
        message.header = Header("X-Mailer", "ReDry Proposal System")

        if attachments:
            for fname, fbytes, ftype in attachments:
                att = Attachment(FileContent(base64.b64encode(fbytes).decode()), FileName(fname),
                                FileType(ftype or "application/pdf"), Disposition("attachment"))
                message.add_attachment(att)
        sg = SendGridAPIClient(SENDGRID_API_KEY)
        response = sg.send(message)
        print(f"EMAIL SENT ({response.status_code}): {subject} -> {to_emails}")
        return True
    except Exception as e:
        print(f"EMAIL ERROR: {e}")
        traceback.print_exc()
        return False

# ─── File Storage ───
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
LOGO_PATH = os.path.join(BASE_DIR, "redry_logo.jpg")
PROPOSALS_DIR = os.path.join(BASE_DIR, "proposals")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(PROPOSALS_DIR, exist_ok=True)

def load_proposal_config(pid):
    """Load config from Postgres (authoritative) with a local-file fallback
    only when the DB is unreachable. Render's filesystem is ephemeral, so
    stale fixtures on disk must never override durable DB rows."""
    if DATABASE_URL:
        try:
            conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("SELECT config FROM proposals WHERE id=%s", (pid,))
            row = cur.fetchone(); conn.close()
            if row:
                cfg = row["config"]
                if isinstance(cfg, str): cfg = json.loads(cfg)
                print(f"[load_proposal_config] Loaded {pid} from DB")
                return cfg
        except Exception as e:
            print(f"DB error (load_proposal_config): {e}; falling back to local file")
    p = os.path.join(PROPOSALS_DIR, f"{pid}.json")
    if os.path.exists(p):
        print(f"[load_proposal_config] Loaded {pid} from file (DB miss or unreachable)")
        with open(p) as f: return json.load(f)
    return None

def is_proposal_accepted(pid):
    """Check if proposal already accepted. DB signature is authoritative;
    the local _accepted.json marker is only a fallback when the DB is
    unreachable, since ephemeral filesystem markers can disappear on redeploy
    while DB rows persist."""
    if DATABASE_URL:
        try:
            conn = get_db(); cur = conn.cursor()
            cur.execute("SELECT 1 FROM signatures WHERE proposal_id=%s LIMIT 1", (pid,))
            row = cur.fetchone(); conn.close()
            return row is not None
        except Exception as e:
            print(f"DB error (is_proposal_accepted): {e}; falling back to local marker")
    return os.path.exists(os.path.join(PROPOSALS_DIR, f"{pid}_accepted.json"))

def get_or_regenerate_pdf(pid, client_facing=False):
    """Return PDF bytes for the proposal. Uses cached file if available,
    otherwise regenerates from DB config."""
    suffix = "_client.pdf" if client_facing else ".pdf"
    p = os.path.join(PROPOSALS_DIR, f"{pid}{suffix}")
    if os.path.exists(p):
        with open(p, "rb") as f: return f.read()
    cfg = load_proposal_config(pid)
    if not cfg: return None
    lease_type = cfg.get("leaseType", "performance")
    logo = LOGO_PATH if os.path.exists(LOGO_PATH) else None
    vmap = _ensure_vent_map_file(pid, cfg)
    try:
        full_gen, client_gen = PDF_GENERATORS.get(lease_type, PDF_GENERATORS["performance"])
        gen = client_gen if client_facing else full_gen
        if lease_type == "roofmri":
            pdf_bytes = gen(cfg, logo_path=logo, vent_map_paths=_ensure_image_files(pid, cfg))
        else:
            pdf_bytes = gen(cfg, logo_path=logo, vent_map_path=vmap)
        try:
            with open(p, "wb") as f: f.write(pdf_bytes)
        except Exception: pass
        return pdf_bytes
    except Exception as e:
        print(f"PDF regeneration error for {pid}: {e}")
        return None

def _ensure_vent_map_file(pid, cfg):
    """Return a local path to the vent map image, restoring it from the DB
    if the ephemeral file was wiped. Returns None when no vent map exists."""
    vmf = cfg.get("_ventMapFilename")
    if not vmf:
        return None
    vmp = os.path.join(PROPOSALS_DIR, vmf)
    if os.path.exists(vmp):
        return vmp
    data, db_name = db_load_vent_map(pid)
    if not data:
        return None
    target_name = db_name or vmf
    target = os.path.join(PROPOSALS_DIR, target_name)
    try:
        with open(target, "wb") as f: f.write(data)
        return target
    except Exception as e:
        print(f"Vent map restore error for {pid}: {e}")
        return None

def _ensure_image_files(pid, cfg):
    """Materialize every stored overhead image to disk and return the paths in
    order. Prefers the proposal_images table; falls back to the legacy single
    vent-map column so pre-existing proposals keep rendering Exhibit A."""
    paths = []
    for order, label, fname, mime, data in db_load_images(pid):
        if not data:
            continue
        safe = secure_filename(fname or f"{pid}_img{order}.png")
        target = os.path.join(PROPOSALS_DIR, f"{pid}_{order}_{safe}")
        try:
            if not os.path.exists(target):
                with open(target, "wb") as f: f.write(data)
            paths.append(target)
        except Exception as e:
            print(f"Image restore error for {pid} #{order}: {e}")
    if paths:
        return paths
    # No DB rows (or no database at all): fall back to the filenames recorded
    # in config, which still exist on disk until the next redeploy.
    for fname in (cfg.get("_overheadFiles") or []):
        cand = os.path.join(PROPOSALS_DIR, secure_filename(fname))
        if os.path.exists(cand):
            paths.append(cand)
    if paths:
        return paths
    legacy = _ensure_vent_map_file(pid, cfg)
    return [legacy] if legacy else []

STATE_TAX_RATES = {
    "AL": 0.04, "AK": 0.00, "AZ": 0.056, "AR": 0.065, "CA": 0.0725,
    "CO": 0.029, "CT": 0.0635, "DE": 0.00, "FL": 0.06, "GA": 0.04,
    "HI": 0.04, "ID": 0.06, "IL": 0.0625, "IN": 0.07, "IA": 0.06,
    "KS": 0.065, "KY": 0.06, "LA": 0.05, "ME": 0.055, "MD": 0.06,
    "MA": 0.0625, "MI": 0.06, "MN": 0.06875, "MS": 0.07, "MO": 0.04225,
    "MT": 0.00, "NE": 0.055, "NV": 0.0685, "NH": 0.00, "NJ": 0.06625,
    "NM": 0.05125, "NY": 0.04, "NC": 0.0475, "ND": 0.05, "OH": 0.0575,
    "OK": 0.045, "OR": 0.00, "PA": 0.06, "RI": 0.07, "SC": 0.06,
    "SD": 0.045, "TN": 0.07, "TX": 0.0625, "UT": 0.0610, "VT": 0.06,
    "VA": 0.053, "WA": 0.065, "WV": 0.06, "WI": 0.05, "WY": 0.04, "DC": 0.06
}
OPTION_LABELS = {1: "Pay in Full", 2: "50% Now. 50% at Install.", 3: "Let\u2019s Get Going!"}
LEASE_TYPE_LABELS = {"performance": "Performance Lease", "fixed": "Fixed Lease", "roofmri": "Roof MRI Scan"}
# (full_proposal_generator, client_facing_generator) keyed by leaseType. Adding
# a type here is the single place the PDF layer needs to learn about it.
PDF_GENERATORS = {
    "performance": (generate_proposal_pdf, generate_client_pdf),
    "fixed": (generate_fixed_proposal_pdf, generate_fixed_client_pdf),
    "roofmri": (generate_mri_proposal_pdf, generate_mri_client_pdf),
}

# \u2500\u2500\u2500 Roof MRI Scan pricing \u2500\u2500\u2500
# Flat fee per roof, by area. Verified against the 07-09-2026 field training:
# under 100k SF = $4,000; 100k-200k SF = $6,000; over 200k = custom quote.
# Deliberately NOT a per-square-foot rate. A proposal may cover several
# addresses; each address is priced on its own area and the totals are summed,
# with the operator free to override any line.
MRI_TIER_1_MAX_SF = 100000
MRI_TIER_2_MAX_SF = 200000
MRI_TIER_1_PRICE = 4000.0
MRI_TIER_2_PRICE = 6000.0

def mri_baseline_price(sf):
    """Suggested flat fee for one roof of `sf` square feet. Returns 0.0 for
    areas over the published tiers (custom quote) and for missing/garbage
    input, so a blank line never invents revenue."""
    sf = safe_float(sf, 0)
    if sf <= 0:
        return 0.0
    if sf < MRI_TIER_1_MAX_SF:
        return MRI_TIER_1_PRICE
    if sf <= MRI_TIER_2_MAX_SF:
        return MRI_TIER_2_PRICE
    return 0.0

def mri_totals(cfg):
    """Single source of truth for Roof MRI money. Called by proposal_value,
    the send-proposal email, and the approval email so the three cannot drift.

    Each entry in cfg["scanAddresses"] carries its own square footage and an
    optional price override; a blank override falls back to the tier baseline.
    Returns {"lines": [...], "subtotal": float, "totalSF": float}.
    """
    lines = []
    subtotal = 0.0
    total_sf = 0.0
    for row in (cfg.get("scanAddresses") or []):
        if not isinstance(row, dict):
            continue
        sf = safe_float(row.get("sf", 0), 0)
        baseline = mri_baseline_price(sf)
        override = row.get("price", "")
        price = safe_float(override, 0) if str(override).strip() != "" else baseline
        addr = ", ".join([str(row.get(k, "") or "").strip() for k in ("address", "city", "state", "zip")
                          if str(row.get(k, "") or "").strip()])
        lines.append({"address": addr or "(address pending)", "sf": sf,
                      "baseline": baseline, "price": round(price, 2),
                      "custom": str(override).strip() != "" and round(price, 2) != baseline})
        subtotal += price
        total_sf += sf
    return {"lines": lines, "subtotal": round(subtotal, 2), "totalSF": total_sf}

def parse_tax_rate(cfg):
    """Parse tax rate from config. Always stored as a decimal (e.g. 0.085 for 8.5%)."""
    try:
        val = float(cfg.get("taxRate", "") or 0)
    except (ValueError, TypeError):
        return 0
    if val > 1:
        val = val / 100
    return val

# ─── Analytics helpers ───
def proposal_value(cfg):
    """Pre-tax bid value in dollars (float) for analytics.

    Mirrors the send-email "Investment" math (full contract value):
      performance: wetSF*ratePSF + (scanCost*numScans unless waiveScans)
      fixed:       numVents*ventRate + installFee   (leaseTerm is display-only)
    NOTE: the SPA's calcOptions payment-option totals EXCLUDE scan costs (a
    pre-existing divergence between the option totals and the emailed
    Investment table); analytics deliberately uses the full-contract lens.
    Numeric defaults are 0 (NOT the SPA's display defaults) so junk/legacy
    rows don't fabricate phantom revenue. hidePricing rows are $0 — they
    are reframed as complimentary. Pre-tax: tax is pass-through.
    """
    if not isinstance(cfg, dict):
        return 0.0
    def _truthy(v):
        return v is True or v == 1 or (isinstance(v, str) and v.lower() == "true")
    if _truthy(cfg.get("hidePricing")):
        return 0.0
    if cfg.get("leaseType") == "roofmri":
        return mri_totals(cfg)["subtotal"]
    if cfg.get("leaseType") == "fixed":
        return round(safe_int(cfg.get("numVents", 0)) * safe_float(cfg.get("ventRate", 0))
                     + safe_float(cfg.get("installFee", 0)), 2)
    base = safe_float(cfg.get("wetSF", 0)) * safe_float(cfg.get("ratePSF", 0))
    scans = 0.0 if _truthy(cfg.get("waiveScans")) else \
            safe_float(cfg.get("scanCost", 0)) * safe_int(cfg.get("numScans", 0))
    return round(base + scans, 2)

BUSINESS_TZ_NAME = "America/Chicago"
def _business_tz():
    if ZoneInfo is None:
        return timezone.utc
    try:
        return ZoneInfo(BUSINESS_TZ_NAME)
    except ZoneInfoNotFoundError:
        return timezone.utc

def _period_windows(now_local):
    """Return [(key, label, start, end, prev_start, prev_end)] in business-local
    time. Prior windows for to-date buckets (MTD/QTD/YTD) use the SAME elapsed
    duration as the current window so mid-period comparisons are honest (true
    MoM/QoQ/YoY) — CLAMPED to the prior period's end, because the prior period
    can be shorter than the elapsed time (e.g. on Mar 30, Feb 1 + 29 days
    would spill into March and double-count current-month bids in the
    comparison window). lastWeek/lastMonth/lastQuarter/lastYear are the
    previous complete period vs the one before that. Weeks need no clamp:
    elapsed-into-week is always < 7 days.
    """
    tz = now_local.tzinfo
    def D(y, m, d, h=0, mi=0):
        return datetime(y, m, d, h, mi, tzinfo=tz)
    y, m, d = now_local.year, now_local.month, now_local.day
    week_start = D(y, m, d) - timedelta(days=now_local.weekday())  # Monday 00:00
    prev_week_start = week_start - timedelta(days=7)
    elapsed_into_week = now_local - week_start
    prev_week_elapsed_end = prev_week_start + elapsed_into_week
    last_week_end = week_start
    last_week_start = prev_week_start
    week_before_last_start = last_week_start - timedelta(days=7)
    month_start = D(y, m, 1)
    if m == 1:
        prev_month_start = D(y - 1, 12, 1)
    else:
        prev_month_start = D(y, m - 1, 1)
    elapsed_into_month = now_local - month_start
    prev_month_elapsed_end = min(prev_month_start + elapsed_into_month, month_start)
    last_month_start = prev_month_start
    last_month_end = month_start
    if last_month_start.month == 1:
        month_before_last_start = D(last_month_start.year - 1, 12, 1)
    else:
        month_before_last_start = D(last_month_start.year, last_month_start.month - 1, 1)
    qm = ((m - 1) // 3) * 3 + 1
    quarter_start = D(y, qm, 1)
    if qm == 1:
        prev_quarter_start = D(y - 1, 10, 1)
    else:
        prev_quarter_start = D(y, qm - 3, 1)
    elapsed_into_quarter = now_local - quarter_start
    prev_quarter_elapsed_end = min(prev_quarter_start + elapsed_into_quarter, quarter_start)
    last_quarter_start = prev_quarter_start
    last_quarter_end = quarter_start
    if last_quarter_start.month <= 3:
        quarter_before_last_start = D(last_quarter_start.year - 1, last_quarter_start.month + 9, 1)
    else:
        quarter_before_last_start = D(last_quarter_start.year, last_quarter_start.month - 3, 1)
    year_start = D(y, 1, 1)
    prev_year_start = D(y - 1, 1, 1)
    elapsed_into_year = now_local - year_start
    prev_year_elapsed_end = min(prev_year_start + elapsed_into_year, year_start)
    last_year_start = prev_year_start
    last_year_end = year_start
    year_before_last_start = D(y - 2, 1, 1)
    twelve_mo_start = now_local - timedelta(days=365)
    twenty_four_mo_start = now_local - timedelta(days=730)
    epoch = D(1970, 1, 1)
    return [
        ("thisWeek",     "This week",        week_start,     now_local,        prev_week_start,           prev_week_elapsed_end),
        ("lastWeek",     "Last week",        last_week_start, last_week_end,   week_before_last_start,    last_week_start),
        ("mtd",          "Month to date",    month_start,    now_local,        prev_month_start,          prev_month_elapsed_end),
        ("lastMonth",    "Last month",       last_month_start, last_month_end, month_before_last_start,   last_month_start),
        ("qtd",          "Quarter to date",  quarter_start,  now_local,        prev_quarter_start,        prev_quarter_elapsed_end),
        ("lastQuarter",  "Last quarter",     last_quarter_start, last_quarter_end, quarter_before_last_start, last_quarter_start),
        ("ytd",          "Year to date",     year_start,     now_local,        prev_year_start,           prev_year_elapsed_end),
        ("lastYear",     "Last year",        last_year_start, last_year_end,   year_before_last_start,    last_year_start),
        ("last12mo",     "Last 12 months",   twelve_mo_start, now_local,       twenty_four_mo_start,      twelve_mo_start),
        ("lifetime",     "Lifetime",         epoch,          now_local,        None,                      None),
    ]

def _in_window(ts, start, end):
    """True iff a timezone-aware timestamp falls in [start, end). None safe."""
    return ts is not None and start is not None and end is not None and start <= ts < end

def _compute_stale_bids(rows, last_engagement, stale_days, now_utc):
    """Bids that are out the door (sent/viewed) with NO engagement in the last
    stale_days. The filter is on LAST ACTIVITY, not send date — a proposal
    sent a month ago but opened by the client yesterday is not stale, and
    must not trigger a follow-up nudge. daysStale is measured from the same
    last-activity timestamp the filter uses, so the displayed number can
    never contradict the list's inclusion criterion.
    """
    cutoff = now_utc - timedelta(days=stale_days)
    stale = []
    for r in rows:
        st = r["status"] or "draft"
        if st not in ("sent", "viewed"):
            continue
        anchor = r["sent_at"] or r["created_at"]
        if anchor is None:
            continue
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
        last_act = last_engagement.get(r["id"]) or anchor
        if last_act.tzinfo is None:
            last_act = last_act.replace(tzinfo=timezone.utc)
        if last_act > cutoff:
            continue
        stale.append({
            "id": r["id"],
            "projectName": r["project_name"] or "",
            "clientCompany": r["client_company"] or "",
            "status": st,
            "value": proposal_value(r["config"] or {}),
            "sentAt": r["sent_at"].isoformat() if r["sent_at"] else None,
            "lastActivityAt": last_act.isoformat(),
            "daysStale": (now_utc - last_act).days,
        })
    stale.sort(key=lambda s: s["daysStale"], reverse=True)
    return stale

def _request_is_admin():
    """True when the current request carries valid admin credentials. Used to
    keep the owner's own proposal opens (Past Proposals loads, link checks)
    out of the engagement metrics — those would otherwise log 'viewed'
    events and reset stale-bid timers, masquerading as client activity.
    Deliberately returns False when TEAM_PASSWORD is unset: with auth
    disabled we can't tell the owner from a client, and silently dropping
    ALL view logging would be worse than counting self-views.
    """
    if not TEAM_PASSWORD:
        return False
    token = request.headers.get("X-Auth-Token") or request.cookies.get("auth_token") or ""
    stored = session.get("auth_token", "")
    return bool(token and stored and hmac.compare_digest(token, stored))

#─── API Routes ───
@app.route("/api/tax-rate")
def get_tax_rate():
    state = request.args.get("state", "").upper().strip()
    rate = STATE_TAX_RATES.get(state, None)
    if rate is None: return jsonify({"state": state, "rate": 0, "note": "Unknown state"})
    return jsonify({"state": state, "rate": rate, "note": "State base rate. Local rates may apply."})

@app.route("/api/stripe-pk")
@require_auth
def get_stripe_pk():
    return jsonify({"pk": STRIPE_PK})

@app.route("/api/google-maps-key")
@require_auth
def get_google_maps_key():
    return jsonify({"key": GOOGLE_MAPS_KEY})

# ─── PDF Generation ───
# Canonical set of form keys the proposal builder produces. Mirrors the
# SPA's defaultForm + defaultFixedForm objects (static/index.html). Server-set
# metadata (_baseUrl, _createdAt, _ventMapFilename) is deliberately NOT in
# the allowlist — the handlers overwrite those after sanitize, and the client
# has no business sending them. _proposalId is allowed because the SPA round-
# trips it to request an update of an existing proposal.
ALLOWED_CONFIG_KEYS = frozenset({
    # shared
    "leaseType",
    "clientCompany", "clientContact", "clientTitle", "clientPhone", "clientEmail",
    "projectName", "projectAddress", "projectCity", "projectState", "projectZip",
    "projectSection",
    "proposalDate", "validDays", "taxRate",
    # performance-lease
    "wetSF", "ratePSF", "scanCost", "numScans", "scanInterval", "totalVents",
    "waiveScans", "hideScans", "hidePricing", "invoiceSeparately",
    "showOption0", "showOption1", "showOption2",
    "showCustomOption", "customOptionLabel", "customOptionAdj", "customOptionPayments",
    # fixed-lease
    "numVents", "ventRate", "leaseTerm", "installFee",
    "shipAddress", "shipCity", "shipState", "shipZip",
    # roof-mri scan. scanAddresses is an array of objects; the sanitizer
    # filters top-level keys only, so the nested rows pass through intact
    # (same precedent as customOptionPayments).
    "scanAddresses", "roofAccess", "accessNotes", "knownHazards",
    "siteContactName", "siteContactPhone", "reportDays", "includeRedryBid",
    "mriTermsPreset", "scopeNotes",
    # round-trip metadata
    "_proposalId",
})

# ─── Overview share link redaction ───
# INCLUDE-list, not a strip-list: a pricing field added to the builder later is
# redacted by default instead of leaking until someone remembers to blacklist
# it. Everything absent here never leaves the server on the overview endpoint.
#
# Deliberately excluded and worth stating plainly:
#   - every pricing field (ratePSF, scanCost, taxRate, ventRate, installFee,
#     the option flags, customOption*, and per-address scan prices)
#   - client contact PII (clientContact/Title/Phone/Email) -- the GC's people
#     are not the building owner's business
#   - _proposalId, which would let a building owner walk from the redacted
#     overview straight to the priced /proposal/<id> page
OVERVIEW_CONFIG_KEYS = frozenset({
    "leaseType", "clientCompany",
    "projectName", "projectAddress", "projectCity", "projectState", "projectZip",
    "projectSection", "proposalDate", "validDays",
    # scope, not price -- these already appear in the client-facing PDF
    "wetSF", "numScans", "scanInterval", "totalVents", "hideScans",
    "numVents", "leaseTerm",
    # roof-mri scope (per-address prices are stripped below)
    "scanAddresses", "roofAccess",
})

def overview_public_config(cfg):
    """Redacted copy of a proposal config, safe to hand to a third party."""
    if not isinstance(cfg, dict):
        return {}
    out = {k: v for k, v in cfg.items() if k in OVERVIEW_CONFIG_KEYS}
    # scanAddresses rows carry their own `price`, and the top-level filter
    # cannot see inside a list. Rebuild each row from scope fields only.
    if isinstance(out.get("scanAddresses"), list):
        out["scanAddresses"] = [
            {k: r.get(k, "") for k in ("address", "city", "state", "zip", "sf")}
            for r in out["scanAddresses"] if isinstance(r, dict)
        ]
    out["hasVentMap"] = bool(cfg.get("_ventMapFilename") or cfg.get("_overheadFiles"))
    out["imageCount"] = len(cfg.get("_overheadFiles") or []) or (1 if cfg.get("_ventMapFilename") else 0)
    return out

def _sanitize_incoming_config(config):
    """Whitelist filter: drop any keys not in ALLOWED_CONFIG_KEYS.

    Replaces an earlier blacklist that only popped `error`. A blacklist is
    one bug behind by design — when an older SPA bug merged {"error":...}
    into form state and saveForm() persisted it, every subsequent
    /api/generate-proposal-link POST carried the junk into the DB. A
    whitelist closes the class rather than chasing individual keys.
    Mutates `config` in place to preserve the existing caller contract.
    """
    if not isinstance(config, dict):
        return config
    dropped = [k for k in list(config) if k not in ALLOWED_CONFIG_KEYS]
    for k in dropped:
        config.pop(k, None)
    if dropped:
        print(f"[sanitize] dropped non-whitelisted config keys: {dropped}")
    return config

@app.route("/api/generate-pdf", methods=["POST"])
@require_auth
def generate_pdf():
    try:
        if request.content_type and "multipart" in request.content_type:
            config = json.loads(request.form.get("config", "{}"))
            pdf_uploads = [f for f in request.files.getlist("ventMap") if f and f.filename]
            vent_map = pdf_uploads[0] if pdf_uploads else None
        else:
            config = request.get_json() or {}
            pdf_uploads = []
            vent_map = None
        _sanitize_incoming_config(config)
        vent_map_path = None
        if vent_map:
            filename = secure_filename(vent_map.filename)
            vent_map_path = os.path.join(UPLOAD_DIR, f"ventmap_{uuid.uuid4().hex[:8]}_{filename}")
            vent_map.save(vent_map_path)
        config["_baseUrl"] = public_base_url()
        lease_type = config.get("leaseType", "performance")
        if lease_type == "roofmri":
            _paths = []
            for i, fh in enumerate(pdf_uploads):
                fn = secure_filename(fh.filename) or f"overhead{i}.png"
                dest = os.path.join(UPLOAD_DIR, f"ovh_{uuid.uuid4().hex[:8]}_{fn}")
                fh.save(dest); _paths.append(dest)
            pdf_bytes = generate_mri_proposal_pdf(config, logo_path=LOGO_PATH if os.path.exists(LOGO_PATH) else None,
                                                  vent_map_paths=_paths)
        elif lease_type == "fixed":
            pdf_bytes = generate_fixed_proposal_pdf(config, logo_path=LOGO_PATH if os.path.exists(LOGO_PATH) else None, vent_map_path=vent_map_path)
        else:
            pdf_bytes = generate_proposal_pdf(config, logo_path=LOGO_PATH if os.path.exists(LOGO_PATH) else None, vent_map_path=vent_map_path)
        project_name = config.get("projectName", "Project").replace(" ", "_")
        section = config.get("projectSection", "").replace(" ", "_")
        fn = f"ReDry_Proposal_{project_name}_{section}.pdf" if section else f"ReDry_Proposal_{project_name}.pdf"
        pid = uuid.uuid4().hex[:12]
        with open(os.path.join(PROPOSALS_DIR, f"{pid}.pdf"), "wb") as f: f.write(pdf_bytes)
        with open(os.path.join(PROPOSALS_DIR, f"{pid}.json"), "w") as f: json.dump(config, f)
        if vent_map_path:
            import shutil
            shutil.copy2(vent_map_path, os.path.join(PROPOSALS_DIR, f"{pid}_ventmap{os.path.splitext(vent_map_path)[1]}"))
        return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf", as_attachment=True, download_name=fn, max_age=0)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ─── Proposal Link Generation ───
@app.route("/api/generate-proposal-link", methods=["POST"])
@require_auth
def generate_proposal_link():
    try:
        if request.content_type and "multipart" in request.content_type:
            config = json.loads(request.form.get("config", "{}"))
            # A Roof MRI proposal uploads one overhead per address, so read the
            # whole list. Single-image lease proposals keep using [0].
            uploaded = [f for f in request.files.getlist("ventMap") if f and f.filename]
            vent_map = uploaded[0] if uploaded else None
        else:
            config = request.get_json() or {}
            uploaded = []
            vent_map = None
        _sanitize_incoming_config(config)
        # If the client sent a _proposalId AND that row already exists in
        # Postgres, treat this as an update of the existing proposal rather
        # than minting a new UUID. Prevents the duplication-on-every-Get-Link
        # behavior when a user loads an existing proposal from Past Proposals,
        # tweaks something, and re-generates the share link. _proposalId is
        # always server-managed metadata, so pop it off the incoming config
        # either way; we put it back in below at the canonical spot.
        requested_pid = config.pop("_proposalId", None)
        proposal_id = None
        existing_created_at = None
        existing_vent_map_filename = None
        existing_overheads = None
        if requested_pid and validate_pid(requested_pid) and DATABASE_URL:
            try:
                conn = get_db(); cur = conn.cursor()
                cur.execute("SELECT config->>'_createdAt', config->>'_ventMapFilename', config->>'_overheadFiles' FROM proposals WHERE id=%s", (requested_pid,))
                row = cur.fetchone()
                if row is not None:
                    proposal_id = requested_pid
                    existing_created_at = row[0]
                    existing_vent_map_filename = row[1]
                    try:
                        existing_overheads = json.loads(row[2]) if row[2] else None
                    except Exception:
                        existing_overheads = None
                conn.close()
            except Exception as e:
                print(f"generate_proposal_link: lookup of requested_pid {requested_pid} failed, falling back to new: {e}")
        is_update = bool(proposal_id)
        if not proposal_id:
            proposal_id = uuid.uuid4().hex[:12]
        vent_map_filename = None
        vent_map_bytes = None
        if vent_map:
            ext = os.path.splitext(secure_filename(vent_map.filename))[1]
            vent_map_filename = f"{proposal_id}_ventmap{ext}"
            vent_map_bytes = vent_map.read()
            with open(os.path.join(PROPOSALS_DIR, vent_map_filename), "wb") as f:
                f.write(vent_map_bytes)
        # Every uploaded overhead, in the order the addresses were entered.
        # Written to proposal_images below; the first also lands in the legacy
        # vent_map columns above so old read paths keep working.
        extra_images = []
        _addr_labels = [str((r or {}).get("address", "") or "") for r in (config.get("scanAddresses") or [])]
        for i, fh in enumerate(uploaded):
            fn = secure_filename(fh.filename) or f"overhead{i}.png"
            stored = f"{proposal_id}_ovh{i}_{fn}"
            data = vent_map_bytes if (i == 0 and vent_map_bytes is not None) else fh.read()
            try:
                with open(os.path.join(PROPOSALS_DIR, stored), "wb") as f: f.write(data)
            except Exception as e:
                print(f"overhead write failed for {proposal_id} #{i}: {e}")
            extra_images.append((i, _addr_labels[i] if i < len(_addr_labels) else "", stored,
                                 fh.mimetype or "image/png", data))
        # Server-managed pointer list (underscore prefix keeps it out of the
        # incoming whitelist). Lets the disk fallback find the images when
        # Postgres is unavailable; the DB copy is what survives a redeploy.
        if extra_images:
            config["_overheadFiles"] = [f for (_i, _l, f, _m, _b) in extra_images]
        elif existing_overheads:
            config["_overheadFiles"] = existing_overheads
        config["_baseUrl"] = public_base_url()
        lease_type = config.get("leaseType", "performance")
        _logo = LOGO_PATH if os.path.exists(LOGO_PATH) else None
        _vmap = os.path.join(PROPOSALS_DIR, vent_map_filename) if vent_map_filename else None
        _full_gen, _client_gen = PDF_GENERATORS.get(lease_type, PDF_GENERATORS["performance"])
        if lease_type == "roofmri":
            _paths = [os.path.join(PROPOSALS_DIR, f) for (_o, _l, f, _m, _b) in extra_images] if extra_images \
                     else ([_vmap] if _vmap else [])
            pdf_bytes = _full_gen(config, logo_path=_logo, vent_map_paths=_paths)
        else:
            pdf_bytes = _full_gen(config, logo_path=_logo, vent_map_path=_vmap)
        with open(os.path.join(PROPOSALS_DIR, f"{proposal_id}.pdf"), "wb") as f: f.write(pdf_bytes)
        # Only overwrite the image pointer when a new file was actually
        # uploaded. db_store_proposal deliberately PRESERVES vent_map_bytes
        # when none are passed, so blanking the pointer here would orphan the
        # stored image: the bytes stay in Postgres but /ventmap 404s and every
        # regenerated PDF silently loses Exhibit A. Triggered by the ordinary
        # "load from Past Proposals, tweak, Create Client Link" flow.
        if vent_map_filename is not None:
            config["_ventMapFilename"] = vent_map_filename
        elif existing_vent_map_filename:
            config["_ventMapFilename"] = existing_vent_map_filename
        # Preserve the original creation timestamp when updating; only stamp
        # one for genuinely new proposals. The SPA strips _createdAt from
        # cfg on load, so the existing value has to come from the DB
        # lookup above.
        config["_createdAt"] = existing_created_at or datetime.now(timezone.utc).isoformat()
        config["_proposalId"] = proposal_id
        with open(os.path.join(PROPOSALS_DIR, f"{proposal_id}.json"), "w") as f: json.dump(config, f)
        # Render/Railway free tiers wipe the filesystem on every redeploy, so the
        # database is the only durable store. If we can't write to it, fail the
        # request rather than handing back a link that will 404 after the next
        # restart.
        if DATABASE_URL:
            try:
                db_store_proposal(proposal_id, config, "draft",
                                  vent_map_bytes=vent_map_bytes,
                                  vent_map_filename=vent_map_filename)
                # Only replaces the set when files were actually uploaded, so a
                # regenerate without re-uploading keeps the stored overheads.
                db_store_images(proposal_id, [(f, b, m, l) for (_i, l, f, m, b) in extra_images])
            except Exception as e:
                print(f"DB error (store_proposal): {e}")
                traceback.print_exc()
                return jsonify({"error": "Could not save proposal to database. Please try again.", "detail": str(e)}), 503
        db_log_event(proposal_id, "created")
        _token = db_get_or_create_share_token(proposal_id)
        return jsonify({"proposalId": proposal_id, "clientUrl": f"/proposal/{proposal_id}",
                        "pdfUrl": f"/api/proposal/{proposal_id}/pdf",
                        "overviewUrl": f"/overview/{_token}" if _token else None})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500

# ─── Send Proposal via Email ───
@app.route("/api/proposal/<pid>/send", methods=["POST"])
@require_auth
def send_proposal(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    cfg = load_proposal_config(pid)
    if not cfg: return jsonify({"error": "Not found"}), 404
    data = request.get_json() or {}
    to_email = data.get("email") or cfg.get("clientEmail", "")
    if not to_email: return jsonify({"error": "No email address provided"}), 400
    project = html_escape(cfg.get("projectName", "Project"))
    company = html_escape(cfg.get("clientCompany", "Client"))
    contact = html_escape(cfg.get("clientContact", ""))
    section = html_escape(cfg.get("projectSection", ""))
    base_url = public_base_url()
    proposal_url = f"{base_url}/proposal/{pid}"
    # Generate client-facing PDF (no pricing) and save it
    cfg["_baseUrl"] = base_url
    vent_map_filename = cfg.get("_ventMapFilename")
    vent_map_path = os.path.join(PROPOSALS_DIR, vent_map_filename) if vent_map_filename else None
    _logo = LOGO_PATH if os.path.exists(LOGO_PATH) else None
    lease_type = cfg.get("leaseType", "performance")
    if lease_type == "roofmri":
        client_pdf_bytes = generate_mri_client_pdf(cfg, logo_path=_logo,
                                                   vent_map_paths=_ensure_image_files(pid, cfg))
    elif lease_type == "fixed":
        client_pdf_bytes = generate_fixed_client_pdf(cfg, logo_path=_logo, vent_map_path=vent_map_path)
    else:
        client_pdf_bytes = generate_client_pdf(cfg, logo_path=_logo, vent_map_path=vent_map_path)
    client_pdf_path = os.path.join(PROPOSALS_DIR, f"{pid}_client.pdf")
    with open(client_pdf_path, "wb") as f: f.write(client_pdf_bytes)

    # Format helpers
    def fc(v): return f"${v:,.2f}"

    if lease_type == "roofmri":
        _t = mri_totals(cfg)
        grand_total = _t["subtotal"]
        rows = "".join(
            f'<tr><td style="padding:6px 12px;font-size:13px;color:#374151">{html_escape(l["address"])}'
            f'<br><span style="font-size:11px;color:#94a3b8">{l["sf"]:,.0f} SF</span></td>'
            f'<td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(l["price"])}</td></tr>'
            for l in _t["lines"])
        subject = f"Roof MRI Moisture Scan: {project}"
        html = f"""
        <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
          <div style="background:#1B2A4A;padding:20px;text-align:center"><span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span></div>
          <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
            <p style="font-size:15px;line-height:1.7;color:#374151">{f'Hi {contact},' if contact else 'Hello,'}</p>
            <p style="font-size:14px;line-height:1.7;color:#374151">Thank you for the opportunity to scan <strong>{project}</strong>. Your Roof MRI moisture scan proposal is attached and summarized below.</p>
            <p style="font-size:14px;line-height:1.7;color:#374151">We will be physically on your roof for this work. Scanning is non-destructive &mdash; the membrane is not cut or cored &mdash; and subsurface moisture is confirmed with minimally invasive pin-probe readings that are sealed on completion.</p>
            <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
              <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Scope &amp; Investment</p>
              <table style="width:100%;border-collapse:collapse">{rows}
                <tr><td style="padding:8px 12px;font-size:14px;font-weight:700;color:#1B2A4A;border-top:2px solid #E2E8F0">Total ({_t["totalSF"]:,.0f} SF)</td><td style="padding:8px 12px;font-size:14px;font-weight:700;color:#1B2A4A;text-align:right;border-top:2px solid #E2E8F0">{fc(grand_total)}</td></tr>
              </table>
            </div>
            <p style="font-size:13px;line-height:1.7;color:#64748b">{"50% is due prior to the inspection and 50% on delivery of the report. We invoice separately once the agreement is signed, and schedule the roof visit on receipt of the first payment." if str(cfg.get("mriTermsPreset", "") or "") == "contractor" else "Payment is due prior to the inspection &mdash; we invoice separately once the agreement is signed, and schedule the roof visit on receipt."}</p>
            <p style="font-size:14px;line-height:1.7;color:#374151">If the scan finds moisture, drying is an option: on request we will include a ReDry drying proposal alongside your report at no additional cost.</p>
            <div style="margin-top:24px;text-align:center">
              <a href="{proposal_url}" style="display:inline-block;background:#E8943A;color:#fff;padding:14px 32px;border-radius:8px;text-decoration:none;font-weight:700;font-size:15px">Review &amp; Sign Proposal</a>
            </div>
          </div>
          <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
        </div>"""
    elif lease_type == "fixed":
        # Fixed lease pricing
        num_vents = int(cfg.get("numVents", 0) or 0)
        vent_rate = float(cfg.get("ventRate", 1000) or 1000)
        lease_term = int(cfg.get("leaseTerm", 12) or 12)
        install_fee = float(cfg.get("installFee", 0) or 0)
        lease_total = num_vents * vent_rate
        tax_rate_val = parse_tax_rate(cfg)
        tax_amount = round(lease_total * tax_rate_val, 2)
        grand_total = round(lease_total + tax_amount + install_fee, 2)

        install_line = ""
        if install_fee > 0:
            install_line = f'<tr><td style="padding:6px 12px;font-size:13px;color:#374151">Install / Setup Fee</td><td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(install_fee)}</td></tr>'

        ship_addr_parts = [html_escape(cfg.get("shipAddress", "")), ", ".join(filter(None, [html_escape(cfg.get("shipCity", "")), html_escape(cfg.get("shipState", ""))])), html_escape(cfg.get("shipZip", ""))]
        full_ship_addr = ", ".join(filter(None, ship_addr_parts))
        ship_row = f'<tr><td style="padding:4px 0;font-size:13px;color:#64748b">Ship To</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{full_ship_addr}</td></tr>' if full_ship_addr else ''

        subject = f"ReDry Fixed Lease Proposal: {project}{f' - {section}' if section else ''}"
        html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
      <div style="background:#1B2A4A;padding:20px;text-align:center">
        <span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span>
      </div>
      <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
        <p style="font-size:15px;line-height:1.7;color:#374151">{f'Hi {contact},' if contact else 'Hello,'}</p>
        <p style="font-size:14px;line-height:1.7;color:#374151">Thank you for the opportunity to work with {company} on <strong>{project}</strong>{f' ({section})' if section else ''}. We appreciate your trust in ReDry to solve the moisture challenges on this roof.</p>
        <p style="font-size:14px;line-height:1.7;color:#374151">Please find your fixed lease proposal attached and summarized below. You can also review the full details and sign online. Nothing is charged online &mdash; we invoice separately once the agreement is signed.</p>

        <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
          <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Lease Summary</p>
          <table style="width:100%;border-collapse:collapse">
            <tr><td style="padding:4px 0;font-size:13px;color:#64748b">Project</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{project}{f' - {section}' if section else ''}</td></tr>
            <tr><td style="padding:4px 0;font-size:13px;color:#64748b">Vents</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{num_vents}</td></tr>
            <tr><td style="padding:4px 0;font-size:13px;color:#64748b">Rate</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{fc(vent_rate)} / vent</td></tr>
            <tr><td style="padding:4px 0;font-size:13px;color:#64748b">Lease Term</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{lease_term} months</td></tr>
            {ship_row}
          </table>
        </div>

        <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
          <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Investment</p>
          <table style="width:100%;border-collapse:collapse">
            <tr><td style="padding:6px 12px;font-size:13px;color:#374151">Vent Rental ({num_vents} &times; {fc(vent_rate)})</td><td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(lease_total)}</td></tr>
            {f'<tr><td style="padding:6px 12px;font-size:13px;color:#374151">Rental Tax ({tax_rate_val*100:.2f}%)</td><td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(tax_amount)}</td></tr>' if tax_amount > 0 else ''}
            {install_line}
            <tr style="border-top:2px solid #1B2A4A"><td style="padding:10px 12px;font-size:15px;font-weight:800;color:#1B2A4A">Total</td><td style="padding:10px 12px;font-size:15px;font-weight:800;color:#1B2A4A;text-align:right">{fc(grand_total)}</td></tr>
          </table>
          <p style="font-size:13px;color:#374151;margin:12px 0 0 0;line-height:1.6">Payment of <strong>{fc(grand_total)}</strong> is due in full upon contract execution.</p>
        </div>

        <div style="margin:24px 0;text-align:center">
          <a href="{proposal_url}" style="display:inline-block;background:#E8943A;color:#fff;padding:14px 32px;border-radius:8px;text-decoration:none;font-weight:700;font-size:15px">Review &amp; Sign Proposal</a>
        </div>
        <p style="font-size:13px;color:#64748b;line-height:1.6">If you have any questions at all, just reply to this email. We're happy to walk through the proposal with you or adjust anything to fit your needs.</p>
      </div>
      <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
    </div>"""
    else:
        # Performance lease pricing (existing)
        wet_sf = float(cfg.get("wetSF", 0) or 0)
        rate = float(cfg.get("ratePSF", 2.0) or 2.0)
        vent_total = wet_sf * rate
        tax_rate_val = parse_tax_rate(cfg)
        tax_amount = round(vent_total * tax_rate_val, 2)
        subtotal = round(vent_total + tax_amount, 2)
        scan_cost = float(cfg.get("scanCost", 4500) or 4500)
        num_scans = int(cfg.get("numScans", 4) or 4)
        waive_scans = cfg.get("waiveScans", False)
        total_scans = 0 if waive_scans else round(scan_cost * num_scans, 2)
        grand_total = round(subtotal + total_scans, 2)
        total_vents = cfg.get("totalVents", "")
        scan_interval = cfg.get("scanInterval", "3")

        show_pay_full = cfg.get("showOption0", False)
        show_5050 = cfg.get("showOption1", True)
        show_easy = cfg.get("showOption2", False)

        deposit_50 = round(grand_total / 2, 2)

        scan_line = ""
        if not waive_scans:
            scan_line = f"""<tr><td style="padding:6px 12px;font-size:13px;color:#374151">Moisture Monitoring ({num_scans} scans)</td><td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(total_scans)}</td></tr>"""

        payment_teaser = ""
        teasers = []
        if show_pay_full:
            discount_total = round(grand_total * 0.97, 2)
            teasers.append(f'<strong>Pay in Full</strong> and save 3% ({fc(discount_total)})')
        if show_easy:
            easy_start = round(grand_total * 1.03 * 0.10, 2)
            teasers.append(f'<strong>Get started for just {fc(easy_start)}</strong> with our Easy Start plan')
        if teasers:
            teaser_items = "".join(f'<li style="margin-bottom:4px">{t}</li>' for t in teasers)
            payment_teaser = f"""
        <div style="margin-top:16px;padding:14px 16px;background:#FFF7ED;border:1px solid #FED7AA;border-radius:8px">
          <p style="font-size:13px;color:#9A3412;font-weight:700;margin:0 0 6px 0">Additional payment options available:</p>
          <ul style="font-size:13px;color:#374151;margin:0;padding-left:20px;line-height:1.7">{teaser_items}</ul>
          <p style="font-size:12px;color:#9A3412;margin:8px 0 0 0">View the full proposal to see all options.</p>
        </div>"""

        subject = f"ReDry Proposal: {project}{f' - {section}' if section else ''}"
        html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
      <div style="background:#1B2A4A;padding:20px;text-align:center">
        <span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span>
      </div>
      <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
        <p style="font-size:15px;line-height:1.7;color:#374151">{f'Hi {contact},' if contact else 'Hello,'}</p>
        <p style="font-size:14px;line-height:1.7;color:#374151">Thank you for the opportunity to work with {company} on <strong>{project}</strong>{f' ({section})' if section else ''}. We appreciate your trust in ReDry to solve the moisture challenges on this roof.</p>
        <p style="font-size:14px;line-height:1.7;color:#374151">Please find your proposal attached and summarized below. You can also review the full details, choose the payment option that works best for you, and sign online. Nothing is charged online &mdash; we invoice separately once the agreement is signed.</p>

        <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
          <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Project Summary</p>
          <table style="width:100%;border-collapse:collapse">
            <tr><td style="padding:4px 0;font-size:13px;color:#64748b">Project</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{project}{f' - {section}' if section else ''}</td></tr>
            <tr><td style="padding:4px 0;font-size:13px;color:#64748b">Affected Area</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{wet_sf:,.0f} SF</td></tr>
            {f'<tr><td style="padding:4px 0;font-size:13px;color:#64748b">2-Way Vents</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{total_vents}</td></tr>' if total_vents else ''}
            {f'<tr><td style="padding:4px 0;font-size:13px;color:#64748b">Monitoring Program</td><td style="padding:4px 0;font-size:13px;color:#1B2A4A;font-weight:600;text-align:right">{num_scans} scans over {int(num_scans) * int(scan_interval)} months</td></tr>' if not waive_scans else ''}
          </table>
        </div>

        <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
          <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Investment</p>
          <table style="width:100%;border-collapse:collapse">
            <tr><td style="padding:6px 12px;font-size:13px;color:#374151">ReDry 2-Way Vent System ({wet_sf:,.0f} SF)</td><td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(vent_total)}</td></tr>
            {f'<tr><td style="padding:6px 12px;font-size:13px;color:#374151">Rental Tax ({tax_rate_val*100:.2f}%)</td><td style="padding:6px 12px;font-size:13px;color:#374151;text-align:right">{fc(tax_amount)}</td></tr>' if tax_amount > 0 else ''}
            {scan_line}
            <tr style="border-top:2px solid #1B2A4A"><td style="padding:10px 12px;font-size:15px;font-weight:800;color:#1B2A4A">Total</td><td style="padding:10px 12px;font-size:15px;font-weight:800;color:#1B2A4A;text-align:right">{fc(grand_total)}</td></tr>
          </table>
          <p style="font-size:13px;color:#374151;margin:12px 0 0 0;line-height:1.6">Standard terms: <strong>50% deposit</strong> ({fc(deposit_50)}) upon contract execution, with the remaining <strong>50% due at installation</strong>.</p>
          {payment_teaser}
        </div>

        <div style="margin:24px 0;text-align:center">
          <a href="{proposal_url}" style="display:inline-block;background:#E8943A;color:#fff;padding:14px 32px;border-radius:8px;text-decoration:none;font-weight:700;font-size:15px">Review &amp; Sign Proposal</a>
        </div>
        <p style="font-size:13px;color:#64748b;line-height:1.6">If you have any questions at all, just reply to this email. We're happy to walk through the proposal with you or adjust anything to fit your needs.</p>
      </div>
      <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
    </div>"""
    attachments = []
    if client_pdf_bytes:
        pdf_name = f"ReDry_Overview_{project.replace(' ','_')}{'_'+section.replace(' ','_') if section else ''}.pdf"
        attachments.append((pdf_name, client_pdf_bytes, "application/pdf"))
    success = send_email([to_email], subject, html, attachments)
    if success:
        db_update_status(pid, "sent", "sent_at")
        db_log_event(pid, "sent", {"to": to_email})
        send_email(NOTIFY_EMAILS, f"Proposal Sent: {project} | {company}",
            f'<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A"><div style="background:#1B2A4A;padding:16px 20px;text-align:center"><span style="color:#fff;font-size:16px;font-weight:700">RE<span style="color:#E8943A">DRY</span></span></div><div style="padding:20px;background:#fff;border:1px solid #e2e8f0"><p style="font-size:14px;color:#374151"><strong>Proposal sent</strong> to {html_escape(to_email)}</p><p style="font-size:13px;color:#64748b">{project} | {company} | {fc(grand_total)}</p><a href="{proposal_url}" style="font-size:13px;color:#E8943A">View proposal</a></div></div>')
    return jsonify({"sent": success, "to": to_email})

# ─── Send Proposal for Approval ───
@app.route("/api/proposal/<pid>/send-for-approval", methods=["POST"])
@require_auth
def send_for_approval(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    cfg = load_proposal_config(pid)
    if not cfg: return jsonify({"error": "Not found"}), 404
    company = html_escape(cfg.get("clientCompany", "Client"))
    project = html_escape(cfg.get("projectName", "Project"))
    address = html_escape(cfg.get("projectAddress", ""))
    section = html_escape(cfg.get("projectSection", ""))
    contact = html_escape(cfg.get("clientContact", ""))
    client_email = cfg.get("clientEmail", "")
    base_url = public_base_url()
    proposal_url = f"{base_url}/proposal/{pid}"

    # Calculate pricing for summary
    lease_type = cfg.get("leaseType", "performance")
    tax_rate_val = parse_tax_rate(cfg)
    def fc(v): return f"${v:,.2f}"

    if lease_type == "roofmri":
        _t = mri_totals(cfg)
        grand_total = _t["subtotal"]
        pricing_rows = "".join(
            f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">{html_escape(l["address"])}'
            f' ({l["sf"]:,.0f} SF)</td><td style="padding:4px 12px;font-size:13px;color:#374151;'
            f'text-align:right">{fc(l["price"])}</td></tr>' for l in _t["lines"]) or \
            '<tr><td style="padding:4px 12px;font-size:13px;color:#374151">No addresses entered</td>'\
            '<td style="padding:4px 12px;font-size:13px;text-align:right">&mdash;</td></tr>'
    elif lease_type == "fixed":
        num_vents = int(cfg.get("numVents", 0) or 0)
        vent_rate = float(cfg.get("ventRate", 1000) or 1000)
        lease_term = int(cfg.get("leaseTerm", 12) or 12)
        install_fee = float(cfg.get("installFee", 0) or 0)
        lease_total = num_vents * vent_rate
        tax_amount = round(lease_total * tax_rate_val, 2)
        grand_total = round(lease_total + tax_amount + install_fee, 2)
        pricing_rows = f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">Vent Rental ({num_vents} × {fc(vent_rate)})</td><td style="padding:4px 12px;font-size:13px;color:#374151;text-align:right">{fc(lease_total)}</td></tr>'
        if tax_amount > 0:
            pricing_rows += f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">Tax ({tax_rate_val*100:.2f}%)</td><td style="padding:4px 12px;font-size:13px;color:#374151;text-align:right">{fc(tax_amount)}</td></tr>'
        if install_fee > 0:
            pricing_rows += f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">Install / Setup Fee</td><td style="padding:4px 12px;font-size:13px;color:#374151;text-align:right">{fc(install_fee)}</td></tr>'
    else:
        wet_sf = float(cfg.get("wetSF", 0) or 0)
        rate = float(cfg.get("ratePSF", 2.0) or 2.0)
        vent_total = wet_sf * rate
        tax_amount = round(vent_total * tax_rate_val, 2)
        subtotal = round(vent_total + tax_amount, 2)
        scan_cost = float(cfg.get("scanCost", 4500) or 4500)
        num_scans = int(cfg.get("numScans", 4) or 4)
        waive_scans = cfg.get("waiveScans", False)
        total_scans = 0 if waive_scans else round(scan_cost * num_scans, 2)
        grand_total = round(subtotal + total_scans, 2)
        pricing_rows = f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">ReDry Vent System ({wet_sf:,.0f} SF @ {fc(rate)}/SF)</td><td style="padding:4px 12px;font-size:13px;color:#374151;text-align:right">{fc(vent_total)}</td></tr>'
        if tax_amount > 0:
            pricing_rows += f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">Tax ({tax_rate_val*100:.2f}%)</td><td style="padding:4px 12px;font-size:13px;color:#374151;text-align:right">{fc(tax_amount)}</td></tr>'
        if not waive_scans:
            pricing_rows += f'<tr><td style="padding:4px 12px;font-size:13px;color:#374151">Monitoring ({num_scans} scans)</td><td style="padding:4px 12px;font-size:13px;color:#374151;text-align:right">{fc(total_scans)}</td></tr>'

    subject = f"APPROVAL REQUESTED: {company} | {address}"
    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
      <div style="background:#1B2A4A;padding:20px;text-align:center">
        <span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span>
      </div>
      <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
        <div style="padding:12px 16px;background:#FEF3C7;border:1px solid #FCD34D;border-radius:8px;margin-bottom:20px">
          <p style="font-size:14px;font-weight:700;color:#92400E;margin:0">&#9888; Approval Requested</p>
          <p style="font-size:13px;color:#92400E;margin:4px 0 0 0">A team member has submitted this proposal for your review and approval before sending to the client.</p>
        </div>

        <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
          <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Proposal Details</p>
          <table style="width:100%;border-collapse:collapse;font-size:13px;line-height:1.8">
            <tr><td style="font-weight:700;color:#64748b;padding-right:16px">Type:</td><td style="color:#1B2A4A;font-weight:600">{LEASE_TYPE_LABELS.get(lease_type, 'Performance Lease')}</td></tr>
            <tr><td style="font-weight:700;color:#64748b;padding-right:16px">Contractor:</td><td style="color:#1B2A4A;font-weight:600">{company}</td></tr>
            {f'<tr><td style="font-weight:700;color:#64748b;padding-right:16px">Contact:</td><td style="color:#1B2A4A">{contact}</td></tr>' if contact else ''}
            {f'<tr><td style="font-weight:700;color:#64748b;padding-right:16px">Email:</td><td style="color:#1B2A4A">{html_escape(client_email)}</td></tr>' if client_email else ''}
            <tr><td style="font-weight:700;color:#64748b;padding-right:16px">Project:</td><td style="color:#1B2A4A;font-weight:600">{project}{f' - {section}' if section else ''}</td></tr>
            <tr><td style="font-weight:700;color:#64748b;padding-right:16px">Address:</td><td style="color:#1B2A4A">{address}</td></tr>
          </table>
        </div>

        <div style="margin:20px 0;padding:16px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px">
          <p style="font-size:13px;font-weight:700;color:#1B2A4A;margin:0 0 10px 0;text-transform:uppercase;letter-spacing:0.5px">Pricing Summary</p>
          <table style="width:100%;border-collapse:collapse">
            {pricing_rows}
            <tr style="border-top:2px solid #1B2A4A"><td style="padding:10px 12px;font-size:15px;font-weight:800;color:#1B2A4A">Total</td><td style="padding:10px 12px;font-size:15px;font-weight:800;color:#1B2A4A;text-align:right">{fc(grand_total)}</td></tr>
          </table>
        </div>

        <div style="margin:24px 0;text-align:center">
          <a href="{proposal_url}" style="display:inline-block;background:#E8943A;color:#fff;padding:14px 32px;border-radius:8px;text-decoration:none;font-weight:700;font-size:15px">Review Full Proposal</a>
        </div>
        <div style="margin:12px 0;text-align:center">
          <a href="{base_url}/api/proposal/{pid}/pdf" style="font-size:13px;color:#E8943A;font-weight:600;text-decoration:none">Download PDF &#8594;</a>
        </div>
      </div>
      <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
    </div>"""
    success = send_email([ADMIN_EMAIL], subject, html)
    if success:
        db_log_event(pid, "approval_requested", {"to": ADMIN_EMAIL})
    return jsonify({"sent": success, "to": ADMIN_EMAIL})

# ─── Proposal Data & Assets ───
@app.route("/api/proposal/<pid>")
def get_proposal_config(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    cfg = load_proposal_config(pid)
    if not cfg: return jsonify({"error": "Not found"}), 404
    # Engagement metrics mean CLIENT engagement. The owner's own opens (Past
    # Proposals loads in the builder send the admin token) must not promote
    # status to "viewed", bump view counts, or reset stale-bid timers.
    if not _request_is_admin():
        db_update_status_if_earlier(pid, "viewed", "viewed_at")
        db_log_event(pid, "viewed", {"ip": request.headers.get("X-Forwarded-For", request.remote_addr), "ua": request.headers.get("User-Agent", "")[:200]})
    return jsonify(cfg)

@app.route("/api/proposal/<pid>/pdf")
def get_proposal_pdf(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    pdf_bytes = get_or_regenerate_pdf(pid)
    if not pdf_bytes: return jsonify({"error": "Not found"}), 404
    return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf")

@app.route("/api/proposal/<pid>/client-pdf")
def get_client_pdf(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    pdf_bytes = get_or_regenerate_pdf(pid, client_facing=True)
    if not pdf_bytes: return jsonify({"error": "Not found"}), 404
    return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf")

# ─── Overview share link (public, no pricing) ───
@app.route("/api/overview/<token>")
def get_overview(token):
    """Redacted proposal for a third party the GC forwards the link to.
    Public by design. Logs its own event type so overview traffic never
    inflates client 'viewed' counts, and never advances proposal status."""
    if not _TOKEN_RE.match(token or ""):
        return jsonify({"error": "Invalid link"}), 400
    pid, cfg = db_find_by_share_token(token)
    if not cfg:
        return jsonify({"error": "Not found"}), 404
    db_log_event(pid, "overview_viewed", {
        "ip": request.headers.get("X-Forwarded-For", request.remote_addr),
        "ua": request.headers.get("User-Agent", "")[:200]})
    return jsonify(overview_public_config(cfg))

@app.route("/api/overview/<token>/ventmap")
@app.route("/api/overview/<token>/ventmap/<int:idx>")
def get_overview_image(token, idx=0):
    if not _TOKEN_RE.match(token or ""):
        return jsonify({"error": "Invalid link"}), 400
    pid, cfg = db_find_by_share_token(token)
    if not cfg:
        return jsonify({"error": "Not found"}), 404
    paths = _ensure_image_files(pid, cfg)
    if idx < 0 or idx >= len(paths):
        return jsonify({"error": "No image"}), 404
    return send_file(paths[idx])

@app.route("/api/overview/<token>/pdf")
def get_overview_pdf(token):
    """The client-facing PDF, which carries no pricing by construction."""
    if not _TOKEN_RE.match(token or ""):
        return jsonify({"error": "Invalid link"}), 400
    pid, cfg = db_find_by_share_token(token)
    if not cfg:
        return jsonify({"error": "Not found"}), 404
    pdf_bytes = get_or_regenerate_pdf(pid, client_facing=True)
    if not pdf_bytes:
        return jsonify({"error": "Not found"}), 404
    return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf")

@app.route("/api/proposal/<pid>/share-token")
@require_auth
def get_share_token(pid):
    """Mint-or-fetch the overview link for the builder UI."""
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    if not load_proposal_config(pid): return jsonify({"error": "Not found"}), 404
    token = db_get_or_create_share_token(pid)
    return jsonify({"shareToken": token,
                    "overviewUrl": f"/overview/{token}" if token else None})

@app.route("/api/proposal/<pid>/ventmap/<int:idx>")
def get_proposal_image(pid, idx):
    """Nth overhead image for a multi-address Roof MRI proposal. Index 0 also
    resolves through the legacy single-image path, so existing client links
    that only know /ventmap keep working."""
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    paths = _ensure_image_files(pid, load_proposal_config(pid) or {})
    if idx < 0 or idx >= len(paths): return jsonify({"error": "No image"}), 404
    return send_file(paths[idx])

@app.route("/api/proposal/<pid>/ventmap")
def get_proposal_ventmap(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    cfg = load_proposal_config(pid)
    if not cfg: return jsonify({"error": "Not found"}), 404
    if not cfg.get("_ventMapFilename"): return jsonify({"error": "No vent map"}), 404
    vmp = _ensure_vent_map_file(pid, cfg)
    if not vmp: return jsonify({"error": "Vent map file not available"}), 404
    return send_file(vmp)

# ─── Accept / Sign Proposal ───
@app.route("/api/proposal/<pid>/accept", methods=["POST"])
def accept_proposal(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    cfg = load_proposal_config(pid)
    if not cfg: return jsonify({"error": "Not found"}), 404
    if is_proposal_accepted(pid): return jsonify({"error": "already_accepted", "status": "accepted"}), 409
    acc = request.get_json() or {}
    now = datetime.now(timezone.utc)
    # Payment method is a stated preference captured at signing — it drives how
    # we invoice, NOT an immediate charge. warrantyAccepted records that the
    # signer affirmed the Limited Material Warranty incorporated into the
    # proposal terms; keep it in the signature proof for the audit trail.
    pay_method = acc.get("paymentMethod") or ""
    if pay_method not in ("card", "ach"):
        pay_method = ""
    sig_proof = {
        "proposalId": pid, "signerName": acc.get("name", ""), "signerDate": acc.get("date", ""),
        "selectedOption": acc.get("selectedOption", None),
        "paymentMethod": pay_method,
        "warrantyAccepted": bool(acc.get("warrantyAccepted")),
        "warrantyVersion": acc.get("warrantyVersion", ""),
        "ipAddress": request.headers.get("X-Forwarded-For", request.remote_addr),
        "userAgent": request.headers.get("User-Agent", ""),
        "acceptedAtUTC": now.isoformat(), "acceptedAtUnix": int(now.timestamp()),
        "projectName": cfg.get("projectName", ""), "clientCompany": cfg.get("clientCompany", ""),
        "clientContact": cfg.get("clientContact", ""), "clientEmail": cfg.get("clientEmail", ""),
    }
    acc["_acceptedAt"] = now.isoformat()
    acc["_ipAddress"] = sig_proof["ipAddress"]
    acc["_userAgent"] = sig_proof["userAgent"]
    try:
        with open(os.path.join(PROPOSALS_DIR, f"{pid}_accepted.json"), "w") as f: json.dump(acc, f)
    except Exception: pass
    db_store_signature(pid, sig_proof)
    db_update_status(pid, "signed", "signed_at")
    db_log_event(pid, "signed", sig_proof)
    pdf_bytes = get_or_regenerate_pdf(pid)
    project = html_escape(cfg.get("projectName", "Project")); company = html_escape(cfg.get("clientCompany", "Client"))
    contact = html_escape(cfg.get("clientContact", "")); client_email = cfg.get("clientEmail", "")
    section = html_escape(cfg.get("projectSection", "")); signer = html_escape(acc.get("name", "Unknown"))
    option_num = acc.get("selectedOption", "?"); option_label = OPTION_LABELS.get(option_num, f"Option {option_num}")
    base_url = public_base_url()
    # When the operator elected "Invoice sent separately", the client was
    # never asked for a payment method, so don't report one either way.
    invoice_separately = bool(cfg.get("invoiceSeparately"))
    pay_label = {"card": "Credit Card", "ach": "ACH / Bank Transfer"}.get(pay_method, "Not specified")
    if invoice_separately or not pay_method:
        pay_label = "Invoice sent separately"
    option_label_clean = str(option_label).rstrip(". ")
    # No option chosen (operator elected invoice-separately, or a complimentary
    # proposal) -- don't render "Option None" into the client's email.
    if option_num in (None, "?", "") or not OPTION_LABELS.get(option_num):
        option_label_clean = ""
    warranty_url = f"{base_url}/warranty"
    admin_html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
      <div style="background:#1B2A4A;padding:20px;text-align:center"><span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span></div>
      <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
        <h2 style="color:#16a34a;margin-top:0">&#10003; Proposal Signed</h2>
        <table style="font-size:14px;line-height:1.8;border-collapse:collapse;width:100%">
          <tr><td style="font-weight:700;padding-right:16px;white-space:nowrap">Project:</td><td>{project}{f' - {section}' if section else ''}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Client:</td><td>{company}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Signed By:</td><td>{signer}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Date Signed:</td><td>{html_escape(acc.get('date',''))}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Payment Option:</td><td>{option_label}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Billing:</td><td><strong>{pay_label}</strong></td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Warranty Agreed:</td><td>{'Yes' if sig_proof['warrantyAccepted'] else 'Not recorded'}{f" (rev. {html_escape(str(sig_proof['warrantyVersion']))})" if sig_proof['warrantyVersion'] else ''}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Signed At (UTC):</td><td>{now.strftime('%B %d, %Y at %I:%M %p UTC')}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">IP Address:</td><td style="font-size:12px;color:#64748b">{html_escape(sig_proof['ipAddress'])}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">User Agent:</td><td style="font-size:11px;color:#94a3b8">{html_escape(sig_proof['userAgent'][:120])}</td></tr>
        </table>
        <div style="margin-top:20px;padding:12px;background:#fef7ed;border:1px solid #E8943A;border-radius:6px;font-size:13px;color:#7c2d12"><strong>Action required:</strong> send the invoice for this signed agreement. Billing: <strong>{pay_label}</strong>. The client has been told to expect an invoice separately.</div>
        <div style="margin-top:12px;padding:12px;background:#f8fafc;border-radius:6px;font-size:13px;color:#64748b">The signed proposal PDF is attached. This email serves as confirmation that the above individual electronically accepted this proposal and the <a href="{warranty_url}" style="color:#E8943A">Limited Material Warranty Agreement</a>.</div>
        <div style="margin-top:16px;text-align:center"><a href="{base_url}/proposal/{pid}" style="display:inline-block;background:#E8943A;color:#fff;padding:10px 24px;border-radius:6px;text-decoration:none;font-weight:700">View Proposal</a></div>
      </div>
      <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
    </div>"""
    attachments = []
    if pdf_bytes:
        pdf_name = f"ReDry_Proposal_{project.replace(' ','_')}{'_'+section.replace(' ','_') if section else ''}.pdf"
        attachments.append((pdf_name, pdf_bytes, "application/pdf"))
    send_email(NOTIFY_EMAILS, f"Signed: {project} | {company} \u2014 invoice needed", admin_html, attachments)
    if client_email:
        # Complimentary (hidePricing) proposals never generate an invoice, so
        # don't promise one. Everyone else is told payment is handled by
        # separate invoice — nothing was charged at signing.
        if cfg.get("hidePricing"):
            billing_block = """
            <p style="font-size:14px;line-height:1.7;color:#374151">This vent system is provided at no charge as a complimentary service &mdash; there is nothing to pay.</p>"""
        else:
            pay_method_line = ("" if invoice_separately or not pay_method else
                f'<p style="font-size:14px;line-height:1.7;color:#374151;margin:0">Preferred payment method on file: '
                f'<strong>{pay_label}</strong>. If that changes, just reply to this email.</p>')
            billing_block = f"""
            <div style="margin-top:16px;padding:14px 16px;background:#f8fafc;border-left:3px solid #E8943A;border-radius:4px">
              <p style="font-size:14px;line-height:1.7;color:#374151;margin:0 0 6px"><strong>What happens next:</strong> no payment was collected today. We will send an invoice separately{f" for <strong>{option_label_clean}</strong>" if option_label_clean else ""}.</p>
              {pay_method_line}
            </div>"""
        client_html = f"""
        <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
          <div style="background:#1B2A4A;padding:20px;text-align:center"><span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span></div>
          <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
            <h2 style="color:#1B2A4A;margin-top:0">Thank you, {contact or signer}!</h2>
            <p style="font-size:14px;line-height:1.7;color:#374151">Your signed agreement for <strong>{project}</strong> has been received and recorded. A copy of the signed agreement is attached for your files.</p>
            {billing_block}
            <p style="font-size:14px;line-height:1.7;color:#374151">Your agreement includes the ReDry <a href="{warranty_url}" style="color:#E8943A">Limited Material Warranty Agreement</a>, which you can review or print at any time.</p>
            <p style="font-size:14px;line-height:1.7;color:#374151">The ReDry team will be in touch shortly to coordinate scheduling and next steps.</p>
            <div style="margin-top:16px;text-align:center"><a href="{base_url}/proposal/{pid}" style="display:inline-block;background:#E8943A;color:#fff;padding:10px 24px;border-radius:6px;text-decoration:none;font-weight:700">View Your Agreement</a></div>
          </div>
          <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
        </div>"""
        send_email([client_email], f"Your Signed ReDry Agreement: {project}", client_html, attachments)
    return jsonify({"status": "accepted", "acceptedAt": now.isoformat()})

# ─── Stripe Checkout ───
@app.route("/api/create-checkout", methods=["POST"])
def create_checkout_session():
    try:
        data = request.get_json()
        amount_cents = int(data.get("amountCents", 0))
        if amount_cents <= 0: return jsonify({"error": "Invalid amount"}), 400
        proposal_id = data.get("proposalId", "")
        if not validate_pid(proposal_id): return jsonify({"error": "Invalid proposal ID"}), 400
        cfg = load_proposal_config(proposal_id)
        if not cfg: return jsonify({"error": "Proposal not found"}), 404
        option = data.get("option", 2)
        if cfg.get("leaseType") == "fixed" and option != 1:
            return jsonify({"error": "Fixed Lease requires full payment (option 1)"}), 400
        payment_number = data.get("paymentNumber", 1); description = data.get("description", "ReDry Vent System Lease")
        payment_method = data.get("paymentMethod", "card")
        client_company = data.get("clientCompany", ""); project_name = data.get("projectName", "")
        pmt_types = ["us_bank_account"] if payment_method == "ach" else ["card"]
        base_url = public_base_url()
        params = {
            "payment_method_types": pmt_types,
            "line_items": [{"price_data": {"currency": "usd", "product_data": {"name": description, "description": f"{project_name} | {client_company}"}, "unit_amount": amount_cents}, "quantity": 1}],
            "mode": "payment",
            "success_url": f"{base_url}/proposal/{proposal_id}?payment=success&option={option}&pmt={payment_number}&amt={amount_cents}&method={payment_method}&session_id={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{base_url}/proposal/{proposal_id}?payment=cancelled",
            "metadata": {"proposal_id": proposal_id, "option": str(option), "payment_number": str(payment_number)},
        }
        if payment_method == "ach":
            params["payment_method_options"] = {"us_bank_account": {"financial_connections": {"permissions": ["payment_method"]}}}
        session = stripe.checkout.Session.create(**params)
        return jsonify({"url": session.url, "sessionId": session.id})
    except Exception as e:
        print(f"Checkout error: {e}")
        return jsonify({"error": "Could not create checkout session"}), 500

# ─── Payment Confirmation ───
def _record_payment(pid, cfg, option, payment_number, amount, method, ip_address="", stripe_session_id=""):
    """Shared logic for recording a verified payment. Called from both the API route and webhook."""
    now = datetime.now(timezone.utc)
    option_label = OPTION_LABELS.get(option, f"Option {option}")
    payment_labels = {1: "Deposit", 2: "Install Payment", 3: "Final Payment"}
    if option == 1: payment_labels = {1: "Full Payment"}
    elif option == 2: payment_labels = {1: "Deposit (50%)", 2: "Balance (50%)"}
    elif option == 3: payment_labels = {1: "Deposit (10%)", 2: "Install Payment (40%)", 3: "Final Payment (50%)"}
    pmt_label = payment_labels.get(payment_number, f"Payment {payment_number}")
    project = html_escape(cfg.get("projectName", "Project")); company = html_escape(cfg.get("clientCompany", "Client"))
    client_email = cfg.get("clientEmail", ""); section = html_escape(cfg.get("projectSection", ""))
    inserted = db_store_payment(pid, {"proposalId": pid, "option": option, "optionLabel": option_label, "paymentNumber": payment_number,
        "paymentLabel": pmt_label, "amountCents": amount, "method": method, "paidAtUTC": now.isoformat(),
        "ipAddress": ip_address, "stripeSessionId": stripe_session_id})
    if not inserted:
        return False
    db_update_status(pid, "paid", "paid_at")
    db_log_event(pid, "payment", {"option": option, "paymentNumber": payment_number, "amountCents": amount, "method": method})
    amt_str = f"${amount/100:,.2f}" if amount else "Amount pending"
    base_url = os.environ.get("BASE_URL", "https://redry-proposal-app.onrender.com")
    admin_html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
      <div style="background:#1B2A4A;padding:20px;text-align:center"><span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span></div>
      <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
        <h2 style="color:#16a34a;margin-top:0">&#10003; Payment Received</h2>
        <table style="font-size:14px;line-height:1.8;border-collapse:collapse;width:100%">
          <tr><td style="font-weight:700;padding-right:16px">Project:</td><td>{project}{f' - {section}' if section else ''}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Client:</td><td>{company}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Payment:</td><td>{pmt_label}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Amount:</td><td style="font-size:18px;font-weight:800;color:#16a34a">{amt_str}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Method:</td><td>{'ACH / Bank Transfer' if method == 'ach' else 'Credit Card'}</td></tr>
          <tr><td style="font-weight:700;padding-right:16px">Date (UTC):</td><td>{now.strftime('%B %d, %Y at %I:%M %p UTC')}</td></tr>
        </table>
        <div style="margin-top:16px;text-align:center"><a href="{base_url}/proposal/{pid}" style="display:inline-block;background:#E8943A;color:#fff;padding:10px 24px;border-radius:6px;text-decoration:none;font-weight:700">View Proposal</a></div>
      </div>
      <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
    </div>"""
    send_email(NOTIFY_EMAILS, f"Payment Received: {pmt_label} | {project}", admin_html)
    if client_email:
        client_html = f"""
        <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;color:#1B2A4A">
          <div style="background:#1B2A4A;padding:20px;text-align:center"><span style="color:#fff;font-size:18px;font-weight:700;letter-spacing:1px">RE<span style="color:#E8943A">DRY</span></span></div>
          <div style="padding:28px;background:#fff;border:1px solid #e2e8f0">
            <h2 style="color:#1B2A4A;margin-top:0">Payment Confirmation</h2>
            <p style="font-size:14px;line-height:1.7;color:#374151">Thank you! Your payment of <strong>{amt_str}</strong> for <strong>{project}</strong> has been received.</p>
            <table style="font-size:14px;line-height:1.8;border-collapse:collapse;width:100%;margin-top:12px">
              <tr><td style="font-weight:700;padding-right:16px">Payment:</td><td>{pmt_label}</td></tr>
              <tr><td style="font-weight:700;padding-right:16px">Amount:</td><td>{amt_str}</td></tr>
              <tr><td style="font-weight:700;padding-right:16px">Method:</td><td>{'ACH / Bank Transfer' if method == 'ach' else 'Credit Card'}</td></tr>
              <tr><td style="font-weight:700;padding-right:16px">Date:</td><td>{now.strftime('%B %d, %Y')}</td></tr>
            </table>
            <p style="font-size:13px;color:#64748b;margin-top:16px">This serves as your payment receipt. The ReDry team will be in touch regarding next steps.</p>
          </div>
          <div style="padding:16px;text-align:center;font-size:11px;color:#94a3b8">ReDry, LLC | Advancing the Science of Moisture Removal</div>
        </div>"""
        send_email([client_email], f"Payment Receipt: {project} | {pmt_label}", client_html)
    return True

@app.route("/api/proposal/<pid>/payment-confirm", methods=["POST"])
def payment_confirm(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    cfg = load_proposal_config(pid)
    if not cfg: return jsonify({"error": "Not found"}), 404
    data = request.get_json() or {}
    session_id = data.get("sessionId", "")
    if session_id and stripe.api_key:
        try:
            sess = stripe.checkout.Session.retrieve(session_id)
            if sess.payment_status != "paid":
                return jsonify({"error": "Payment not completed"}), 400
            meta = sess.metadata or {}
            if meta.get("proposal_id") != pid:
                return jsonify({"error": "Session does not match proposal"}), 400
            option = int(meta.get("option", data.get("option", 1)))
            payment_number = int(meta.get("payment_number", data.get("paymentNumber", 1)))
            amount = sess.amount_total or 0
            method = "ach" if any(pt == "us_bank_account" for pt in (sess.payment_method_types or [])) else "card"
        except Exception as e:
            print(f"Stripe session verify error: {e}")
            return jsonify({"error": "Could not verify payment"}), 400
    elif not stripe.api_key:
        option = data.get("option", 1); payment_number = data.get("paymentNumber", 1)
        amount = data.get("amount", 0); method = data.get("method", "card")
    else:
        return jsonify({"error": "Missing session ID"}), 400
    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    recorded = _record_payment(pid, cfg, option, payment_number, amount, method, ip, session_id)
    if recorded is False:
        return jsonify({"status": "already_recorded"})
    return jsonify({"status": "confirmed"})

@app.route("/api/stripe-webhook", methods=["POST"])
def stripe_webhook():
    payload = request.get_data(as_text=True)
    sig = request.headers.get("Stripe-Signature", "")
    if not STRIPE_WEBHOOK_SECRET:
        return jsonify({"error": "Webhook not configured"}), 400
    try:
        event = stripe.Webhook.construct_event(payload, sig, STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.error.SignatureVerificationError) as e:
        print(f"Webhook signature verification failed: {e}")
        return jsonify({"error": "Invalid signature"}), 400
    if event["type"] == "checkout.session.completed":
        sess = event["data"]["object"]
        meta = sess.get("metadata", {})
        pid = meta.get("proposal_id", "")
        if pid and validate_pid(pid):
            p = os.path.join(PROPOSALS_DIR, f"{pid}.json")
            if os.path.exists(p):
                with open(p) as f: cfg = json.load(f)
                option = int(meta.get("option", 1))
                payment_number = int(meta.get("payment_number", 1))
                amount = sess.get("amount_total", 0) or 0
                method = "ach" if "us_bank_account" in (sess.get("payment_method_types") or []) else "card"
                stripe_sid = sess.get("id", "")
                _record_payment(pid, cfg, option, payment_number, amount, method, stripe_session_id=stripe_sid)
    return jsonify({"received": True}), 200

# ─── Proposal List / Dashboard ───
@app.route("/api/proposals")
@require_auth
def list_proposals():
    proposals = []
    if DATABASE_URL:
        try:
            conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("""SELECT p.id, p.config->>'projectName' as project_name, p.config->>'clientCompany' as client_company,
                p.config->>'clientEmail' as client_email, p.config->>'clientContact' as client_contact,
                p.status, p.created_at, p.sent_at, p.viewed_at, p.signed_at, p.paid_at,
                COALESCE(v.view_count, 0) AS view_count, v.last_viewed_at,
                COALESCE(o.overview_view_count, 0) AS overview_view_count
                FROM proposals p
                LEFT JOIN (SELECT proposal_id, COUNT(*) AS view_count, MAX(created_at) AS last_viewed_at
                           FROM proposal_events WHERE event_type='viewed' GROUP BY proposal_id) v
                       ON v.proposal_id = p.id
                LEFT JOIN (SELECT proposal_id, COUNT(*) AS overview_view_count
                           FROM proposal_events WHERE event_type='overview_viewed' GROUP BY proposal_id) o
                       ON o.proposal_id = p.id
                ORDER BY p.created_at DESC""")
            for row in cur.fetchall():
                proposals.append({"id": row["id"], "projectName": row["project_name"] or "", "clientCompany": row["client_company"] or "",
                    "clientEmail": row["client_email"] or "", "clientContact": row["client_contact"] or "",
                    "status": row["status"] or "draft",
                    "createdAt": row["created_at"].isoformat() if row["created_at"] else "",
                    "sentAt": row["sent_at"].isoformat() if row["sent_at"] else None,
                    "viewedAt": row["viewed_at"].isoformat() if row["viewed_at"] else None,
                    "signedAt": row["signed_at"].isoformat() if row["signed_at"] else None,
                    "paidAt": row["paid_at"].isoformat() if row["paid_at"] else None,
                    "viewCount": row["view_count"] or 0,
                    "lastViewedAt": row["last_viewed_at"].isoformat() if row["last_viewed_at"] else None,
                    "overviewViews": row["overview_view_count"] or 0})
            conn.close(); return jsonify(proposals)
        except Exception as e: print(f"DB error (list_proposals): {e}")
    for f in os.listdir(PROPOSALS_DIR):
        if f.endswith(".json") and "_accepted" not in f and "_payments" not in f:
            pid = f.replace(".json", "")
            with open(os.path.join(PROPOSALS_DIR, f)) as fh: cfg = json.load(fh)
            proposals.append({"id": pid, "projectName": cfg.get("projectName",""), "clientCompany": cfg.get("clientCompany",""),
                "status": "signed" if os.path.exists(os.path.join(PROPOSALS_DIR, f"{pid}_accepted.json")) else "draft",
                "createdAt": cfg.get("_createdAt","")})
    proposals.sort(key=lambda p: p.get("createdAt",""), reverse=True)
    return jsonify(proposals)

@app.route("/api/proposal/<pid>/events")
@require_auth
def get_proposal_events(pid):
    if not validate_pid(pid): return jsonify({"error": "Invalid ID"}), 400
    if not DATABASE_URL: return jsonify([])
    try:
        conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT event_type, details, created_at FROM proposal_events WHERE proposal_id=%s ORDER BY created_at", (pid,))
        events = [{"type": r["event_type"], "details": r["details"], "at": r["created_at"].isoformat()} for r in cur.fetchall()]
        conn.close(); return jsonify(events)
    except Exception as e: return jsonify({"error": str(e)}), 500

# ─── Dashboard API ───
@app.route("/api/dashboard")
@require_auth
def dashboard_data():
    stats = {"totalProposals": 0, "sent": 0, "viewed": 0, "signed": 0, "paid": 0, "totalRevenue": 0}
    proposals = []; signatures = []; payments = []
    if not DATABASE_URL:
        return jsonify({"stats": stats, "proposals": [], "signatures": [], "payments": []})
    try:
        conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        # Proposals
        cur.execute("""SELECT p.id, p.config->>'projectName' as project_name, p.config->>'clientCompany' as client_company,
            p.config->>'clientContact' as client_contact, p.config->>'clientEmail' as client_email,
            p.status, p.created_at, p.sent_at, p.viewed_at, p.signed_at, p.paid_at,
            COALESCE(v.view_count, 0) AS view_count, v.last_viewed_at,
            COALESCE(o.overview_view_count, 0) AS overview_view_count
            FROM proposals p
            LEFT JOIN (SELECT proposal_id, COUNT(*) AS view_count, MAX(created_at) AS last_viewed_at
                       FROM proposal_events WHERE event_type='viewed' GROUP BY proposal_id) v
                   ON v.proposal_id = p.id
            LEFT JOIN (SELECT proposal_id, COUNT(*) AS overview_view_count
                       FROM proposal_events WHERE event_type='overview_viewed' GROUP BY proposal_id) o
                   ON o.proposal_id = p.id
            ORDER BY p.created_at DESC""")
        for row in cur.fetchall():
            proposals.append({k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in {
                "id": row["id"], "projectName": row["project_name"] or "", "clientCompany": row["client_company"] or "",
                "clientContact": row["client_contact"] or "", "clientEmail": row["client_email"] or "",
                "status": row["status"] or "draft", "createdAt": row["created_at"], "sentAt": row["sent_at"],
                "viewedAt": row["viewed_at"], "signedAt": row["signed_at"], "paidAt": row["paid_at"],
                "viewCount": row["view_count"] or 0,
                "lastViewedAt": row["last_viewed_at"],
                "overviewViews": row["overview_view_count"] or 0,
            }.items()})
        stats["totalProposals"] = len(proposals)
        for p in proposals:
            s = p.get("status","")
            if s in stats: stats[s] += 1
        # Signatures
        cur.execute("""SELECT s.id, s.proposal_id, s.signer_name, s.signer_date, s.selected_option, s.signed_at,
            p.config->>'projectName' as project_name FROM signatures s
            LEFT JOIN proposals p ON p.id = s.proposal_id ORDER BY s.signed_at DESC""")
        for row in cur.fetchall():
            signatures.append({k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in {
                "id": row["id"], "proposalId": row["proposal_id"], "signerName": row["signer_name"],
                "signerDate": row["signer_date"], "selectedOption": row["selected_option"],
                "signedAt": row["signed_at"], "projectName": row["project_name"] or ""
            }.items()})
        # Payments
        cur.execute("""SELECT py.id, py.proposal_id, py.option_num, py.payment_number, py.amount_cents, py.method,
            py.paid_at, p.config->>'projectName' as project_name FROM payments py
            LEFT JOIN proposals p ON p.id = py.proposal_id ORDER BY py.paid_at DESC""")
        for row in cur.fetchall():
            payments.append({k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in {
                "id": row["id"], "proposalId": row["proposal_id"], "optionNum": row["option_num"],
                "paymentNumber": row["payment_number"], "amountCents": row["amount_cents"],
                "method": row["method"], "paidAt": row["paid_at"], "projectName": row["project_name"] or ""
            }.items()})
        stats["totalRevenue"] = sum(p.get("amountCents", 0) or 0 for p in payments)
        conn.close()
    except Exception as e:
        print(f"DB error (dashboard): {e}")
    return jsonify({"stats": stats, "proposals": proposals, "signatures": signatures, "payments": payments})

@app.route("/api/analytics")
@require_auth
def analytics():
    """Pipeline analytics: status funnel, period buckets (WoW/MoM/QoQ/YoY),
    monthly sent-vs-signed series, and stale bids. All bucket boundaries in
    America/Chicago; comparable prior windows use the same elapsed duration
    for to-date buckets so mid-period comparisons are honest. Degrades to a
    shaped empty response when DB is missing or down — never 500s."""
    try:
        stale_days = max(0, min(365, int(request.args.get("staleDays", 10))))
    except (ValueError, TypeError):
        stale_days = 10
    tz = _business_tz()
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    empty = {
        "ok": False, "timezone": BUSINESS_TZ_NAME,
        "generatedAt": now_utc.isoformat(),
        "pipeline": [], "funnel": {}, "staleBids": [], "monthly": [], "periods": [],
    }
    if not DATABASE_URL:
        return jsonify(empty)
    rows = []
    payments_rows = []
    last_engagement = {}
    try:
        conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT id, status, config,
            config->>'projectName' AS project_name,
            config->>'clientCompany' AS client_company,
            created_at, sent_at, viewed_at, signed_at, paid_at
            FROM proposals""")
        rows = cur.fetchall()
        cur.execute("SELECT proposal_id, amount_cents, paid_at FROM payments")
        payments_rows = cur.fetchall()
        cur.execute("""SELECT proposal_id, MAX(created_at) AS last_event_at
            FROM proposal_events WHERE event_type IN ('viewed','overview_viewed')
            GROUP BY proposal_id""")
        for r in cur.fetchall():
            last_engagement[r["proposal_id"]] = r["last_event_at"]
        conn.close()
    except Exception as e:
        print(f"DB error (analytics): {e}")
        return jsonify(empty)

    def _local(ts):
        if ts is None:
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(tz)

    pipeline_buckets = {"draft": [0, 0.0], "sent": [0, 0.0], "viewed": [0, 0.0],
                        "signed": [0, 0.0], "paid": [0, 0.0]}
    for r in rows:
        s = r["status"] or "draft"
        if s not in pipeline_buckets:
            continue
        pipeline_buckets[s][0] += 1
        pipeline_buckets[s][1] += proposal_value(r["config"] or {})
    pipeline = [{"status": k, "count": v[0], "value": round(v[1], 2)}
                for k, v in pipeline_buckets.items()]

    # Conditional rates (numerator is a subset of the denominator, so each is
    # bounded at 100%). A plain viewed/sent ratio can exceed 1.0 because the
    # copy-link flow sets viewed_at on proposals that were never emailed.
    sent_total    = sum(1 for r in rows if r["sent_at"])
    viewed_total  = sum(1 for r in rows if r["viewed_at"])
    signed_total  = sum(1 for r in rows if r["signed_at"])
    sent_viewed   = sum(1 for r in rows if r["sent_at"] and r["viewed_at"])
    viewed_signed = sum(1 for r in rows if r["viewed_at"] and r["signed_at"])
    signed_paid   = sum(1 for r in rows if r["signed_at"] and r["paid_at"])
    sent_signed   = sum(1 for r in rows if r["sent_at"] and r["signed_at"])
    def _safe_div(a, b):
        return round(a / b, 4) if b else None
    funnel = {
        "sentToViewed":  _safe_div(sent_viewed, sent_total),
        "viewedToSigned": _safe_div(viewed_signed, viewed_total),
        "signedToPaid":  _safe_div(signed_paid, signed_total),
        "sentToSigned":  _safe_div(sent_signed, sent_total),
    }

    windows = _period_windows(now_local)
    def _agg(start, end):
        if start is None or end is None:
            return {"sentCount": 0, "sentValue": 0.0, "signedCount": 0, "signedValue": 0.0,
                    "winRate": None, "collectedValue": 0.0}
        sc = sgc = 0; sv_total = sgv_total = 0.0
        for r in rows:
            cfg = r["config"] or {}
            val = proposal_value(cfg)
            sa = _local(r["sent_at"]); ga = _local(r["signed_at"])
            if _in_window(sa, start, end):
                sc += 1; sv_total += val
            if _in_window(ga, start, end):
                sgc += 1; sgv_total += val
        collected = 0.0
        for p in payments_rows:
            pa = _local(p["paid_at"])
            if _in_window(pa, start, end):
                collected += (p["amount_cents"] or 0) / 100.0
        return {"sentCount": sc, "sentValue": round(sv_total, 2),
                "signedCount": sgc, "signedValue": round(sgv_total, 2),
                "winRate": _safe_div(sgc, sc), "collectedValue": round(collected, 2)}
    def _delta(cur, prev):
        out = {"sentCount": cur["sentCount"] - prev["sentCount"],
               "signedCount": cur["signedCount"] - prev["signedCount"]}
        for k_cur, k_pct in (("sentValue", "sentValuePct"), ("signedValue", "signedValuePct"),
                             ("collectedValue", "collectedPct")):
            if prev[k_cur]:
                out[k_pct] = round((cur[k_cur] - prev[k_cur]) / prev[k_cur], 4)
            else:
                out[k_pct] = None
        return out
    # Period ends are exclusive bounds internally; display them as the last
    # day INSIDE the window ("Last month: May 1 – May 31", not "– Jun 1").
    def _disp_date(dt):
        return (dt - timedelta(microseconds=1)).date().isoformat()
    periods = []
    for key, label, start, end, prev_start, prev_end in windows:
        cur_agg = _agg(start, end)
        prev_agg = _agg(prev_start, prev_end)
        entry = {"key": key, "label": label,
                 "start": start.date().isoformat() if start else None,
                 "end": _disp_date(end) if end else None,
                 **cur_agg}
        if prev_start is not None:
            entry["prev"] = {"start": prev_start.date().isoformat(),
                             "end": _disp_date(prev_end), **prev_agg}
            entry["delta"] = _delta(cur_agg, prev_agg)
        periods.append(entry)

    # 12 complete months + the current month in progress (marked with * so
    # the chart's rightmost bar isn't mistaken for a full month).
    monthly = []
    cursor = datetime(now_local.year, now_local.month, 1, tzinfo=tz)
    month_windows = []
    for _ in range(12):
        if cursor.month == 1:
            prev = datetime(cursor.year - 1, 12, 1, tzinfo=tz)
        else:
            prev = datetime(cursor.year, cursor.month - 1, 1, tzinfo=tz)
        month_windows.append((prev, cursor, False))
        cursor = prev
    month_windows.reverse()
    month_windows.append((datetime(now_local.year, now_local.month, 1, tzinfo=tz), now_local, True))
    for start, end, in_progress in month_windows:
        sc = sgc = 0; sv = sgv = 0.0
        for r in rows:
            cfg = r["config"] or {}; val = proposal_value(cfg)
            if _in_window(_local(r["sent_at"]), start, end):
                sc += 1; sv += val
            if _in_window(_local(r["signed_at"]), start, end):
                sgc += 1; sgv += val
        monthly.append({"month": start.strftime("%Y-%m"),
                        "label": start.strftime("%b") + ("*" if in_progress else ""),
                        "inProgress": in_progress,
                        "sentCount": sc, "sentValue": round(sv, 2),
                        "signedCount": sgc, "signedValue": round(sgv, 2)})

    stale = _compute_stale_bids(rows, last_engagement, stale_days, now_utc)

    return jsonify({
        "ok": True, "timezone": BUSINESS_TZ_NAME,
        "generatedAt": now_utc.isoformat(), "staleDays": stale_days,
        "pipeline": pipeline, "funnel": funnel,
        "staleBids": stale, "monthly": monthly, "periods": periods,
    })

# ─── Admin diagnostics ───
def _is_session_authed():
    """True when the current request carries a Flask session that came from
    a successful /api/auth/login. Used for the /admin page so direct browser
    navigation works without an X-Auth-Token header."""
    if not TEAM_PASSWORD:
        return True
    if session.get("auth_token"):
        return True
    token = request.headers.get("X-Auth-Token") or ""
    stored = session.get("auth_token", "")
    return bool(token and stored and hmac.compare_digest(token, stored))

@app.route("/api/admin/diagnostics")
def admin_diagnostics():
    """Read-only snapshot of what's actually in Postgres + which local files
    shadow DB rows. Strictly SELECT only; no writes anywhere on this path."""
    if not _is_session_authed():
        return jsonify({"error": "Unauthorized"}), 401
    out = {
        "databaseConfigured": bool(DATABASE_URL),
        "databaseReachable": False,
        "schemaOk": False,
        "initDbOk": _INIT_DB_OK,
        "initDbLastError": _INIT_DB_LAST_ERROR,
        "totalProposals": 0,
        "rowsWithErrorKey": [],
        "localFiles": [],
        "shadowedIds": [],
        "recent": [],
    }
    try:
        out["localFiles"] = sorted([f[:-5] for f in os.listdir(PROPOSALS_DIR)
                                    if f.endswith(".json") and "_accepted" not in f])
    except Exception as e:
        print(f"diagnostics: listing local files failed: {e}")
    if not DATABASE_URL:
        return jsonify(out)
    try:
        conn = get_db(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='proposals'")
        cols = {r["column_name"] for r in cur.fetchall()}
        out["databaseReachable"] = True
        out["schemaOk"] = {"id", "config", "status", "vent_map_bytes", "vent_map_filename"} <= cols
        cur.execute("SELECT COUNT(*) AS n FROM proposals")
        out["totalProposals"] = cur.fetchone()["n"]
        cur.execute("""SELECT id,
                              config->>'error' AS error_value,
                              config->>'projectName' AS project_name,
                              config->>'clientCompany' AS client_company,
                              created_at
                       FROM proposals WHERE config ? 'error' ORDER BY created_at DESC""")
        out["rowsWithErrorKey"] = [{
            "id": r["id"],
            "errorValue": r["error_value"],
            "projectName": r["project_name"] or "",
            "clientCompany": r["client_company"] or "",
            "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
        } for r in cur.fetchall()]
        cur.execute("""SELECT id, config->>'projectName' AS project_name,
                              config->>'clientCompany' AS client_company,
                              config->>'clientContact' AS client_contact,
                              status, created_at
                       FROM proposals ORDER BY created_at DESC LIMIT 50""")
        out["recent"] = [{
            "id": r["id"],
            "projectName": r["project_name"] or "",
            "clientCompany": r["client_company"] or "",
            "clientContact": r["client_contact"] or "",
            "status": r["status"] or "",
            "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
        } for r in cur.fetchall()]
        # Shadow detection: for each local .json file, fetch the DB row's
        # config and compare projectName / clientCompany. Mismatch = shadow.
        shadows = []
        for fname in out["localFiles"]:
            if not validate_pid(fname): continue
            try:
                with open(os.path.join(PROPOSALS_DIR, f"{fname}.json")) as f:
                    file_cfg = json.load(f)
            except Exception:
                continue
            cur.execute("SELECT config FROM proposals WHERE id=%s", (fname,))
            row = cur.fetchone()
            if not row:
                shadows.append({"id": fname,
                                "fileProject": file_cfg.get("projectName", ""),
                                "fileCompany": file_cfg.get("clientCompany", ""),
                                "dbProject": None, "dbCompany": None,
                                "note": "file exists, no matching DB row"})
                continue
            db_cfg = row["config"]
            if isinstance(db_cfg, str): db_cfg = json.loads(db_cfg)
            if ((file_cfg.get("projectName") or "") != (db_cfg.get("projectName") or "")
                or (file_cfg.get("clientCompany") or "") != (db_cfg.get("clientCompany") or "")):
                shadows.append({"id": fname,
                                "fileProject": file_cfg.get("projectName", ""),
                                "fileCompany": file_cfg.get("clientCompany", ""),
                                "dbProject": db_cfg.get("projectName", ""),
                                "dbCompany": db_cfg.get("clientCompany", ""),
                                "note": "file and DB content differ"})
        out["shadowedIds"] = shadows
        conn.close()
    except Exception as e:
        out["initDbLastError"] = out["initDbLastError"] or str(e)
        print(f"DB error (admin_diagnostics): {e}")
    return jsonify(out)


_ADMIN_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>ReDry Admin Diagnostics</title>
<style>
 body{font:14px -apple-system,BlinkMacSystemFont,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#222}
 h1{margin:0 0 16px;font-size:22px}
 h2{font-size:16px;margin:24px 0 8px;border-bottom:1px solid #ddd;padding-bottom:4px}
 .row{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:16px}
 .card{border:1px solid #ddd;border-radius:6px;padding:12px 16px;min-width:160px}
 .card .label{color:#666;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 .card .v{font-size:20px;font-weight:600;margin-top:4px}
 .ok{color:#15803d} .bad{color:#b91c1c}
 table{width:100%;border-collapse:collapse;font-size:13px}
 th,td{padding:6px 8px;text-align:left;border-bottom:1px solid #eee;vertical-align:top}
 th{background:#f6f6f6}
 code{font:12px ui-monospace,monospace;background:#f3f3f3;padding:1px 5px;border-radius:3px}
 .empty{color:#888;font-style:italic}
 button{padding:6px 12px;border:1px solid #999;border-radius:4px;background:#fff;cursor:pointer}
 #err{background:#fee2e2;color:#7f1d1d;padding:8px 12px;border-radius:4px;display:none;margin:12px 0}
</style></head>
<body>
<h1>ReDry Admin Diagnostics</h1>
<div><button onclick="load()">Refresh</button></div>
<div id="err"></div>
<div id="content"></div>
<script>
function pill(ok){return '<span class="'+(ok?'ok':'bad')+'">'+(ok?'YES':'NO')+'</span>'}
function esc(s){return (s==null?'':String(s)).replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]))}
async function load(){
 document.getElementById('err').style.display='none'
 const r=await fetch('/api/admin/diagnostics',{credentials:'include'})
 if(r.status===401){document.getElementById('err').innerHTML='Not logged in. <a href="/">Open the builder</a>, log in, then come back to <a href="/admin">/admin</a>.';document.getElementById('err').style.display='block';return}
 const d=await r.json()
 const cards=[
  ['DATABASE_URL set',pill(d.databaseConfigured)],
  ['DB reachable',pill(d.databaseReachable)],
  ['Schema OK',pill(d.schemaOk)],
  ['init_db OK',pill(d.initDbOk)],
  ['Total proposals',esc(d.totalProposals)],
 ]
 let html='<div class="row">'+cards.map(c=>'<div class="card"><div class="label">'+c[0]+'</div><div class="v">'+c[1]+'</div></div>').join('')+'</div>'
 if(d.initDbLastError){html+='<div id="err" style="display:block">init_db last error: <code>'+esc(d.initDbLastError)+'</code></div>'}
 html+='<h2>Rows with <code>error</code> key in config ('+d.rowsWithErrorKey.length+')</h2>'
 if(d.rowsWithErrorKey.length){
  html+='<p><button id="cleanup-btn" onclick="cleanup()" style="background:#dc2626;color:#fff;border:none">Delete all '+d.rowsWithErrorKey.length+' contaminated rows</button></p>'
  html+='<table><tr><th>ID</th><th>error value</th><th>Project</th><th>Company</th><th>Created</th></tr>'
  d.rowsWithErrorKey.forEach(r=>{html+='<tr><td><code>'+esc(r.id)+'</code></td><td><code>'+esc(r.errorValue)+'</code></td><td>'+esc(r.projectName)+'</td><td>'+esc(r.clientCompany)+'</td><td>'+esc(r.createdAt)+'</td></tr>'})
  html+='</table>'
 } else { html+='<div class="empty">None.</div>' }
 html+='<h2>Shadowed IDs &mdash; local file disagrees with DB ('+d.shadowedIds.length+')</h2>'
 if(d.shadowedIds.length){
  html+='<table><tr><th>ID</th><th>File: project / company</th><th>DB: project / company</th><th>Note</th></tr>'
  d.shadowedIds.forEach(s=>{html+='<tr><td><code>'+esc(s.id)+'</code></td><td>'+esc(s.fileProject)+' / '+esc(s.fileCompany)+'</td><td>'+esc(s.dbProject)+' / '+esc(s.dbCompany)+'</td><td>'+esc(s.note)+'</td></tr>'})
  html+='</table>'
 } else { html+='<div class="empty">None.</div>' }
 html+='<h2>Local JSON files on this container ('+d.localFiles.length+')</h2>'
 html+=d.localFiles.length?'<ul>'+d.localFiles.map(id=>'<li><code>'+esc(id)+'</code></li>').join('')+'</ul>':'<div class="empty">None.</div>'
 html+='<h2>Recent proposals from DB ('+d.recent.length+')</h2>'
 if(d.recent.length){
  html+='<table><tr><th>ID</th><th>Project</th><th>Client company</th><th>Contact</th><th>Status</th><th>Created</th></tr>'
  d.recent.forEach(p=>{html+='<tr><td><a href="/proposal/'+esc(p.id)+'" target="_blank"><code>'+esc(p.id)+'</code></a></td><td>'+esc(p.projectName)+'</td><td>'+esc(p.clientCompany)+'</td><td>'+esc(p.clientContact)+'</td><td>'+esc(p.status)+'</td><td>'+esc(p.createdAt)+'</td></tr>'})
  html+='</table>'
 } else { html+='<div class="empty">None.</div>' }
 document.getElementById('content').innerHTML=html
}
async function cleanup(){
 const btn=document.getElementById('cleanup-btn')
 if(!confirm('Delete all rows with the legacy `error` key (contaminated duplicates)? This cascades through proposal_events, signatures, payments. Cannot be undone without a DB backup.'))return
 if(btn){btn.disabled=true;btn.textContent='Deleting…'}
 const r=await fetch('/api/admin/cleanup-error-rows',{method:'POST',credentials:'include'})
 if(!r.ok){alert('Cleanup failed: HTTP '+r.status);if(btn){btn.disabled=false;btn.textContent='Retry delete'}return}
 const d=await r.json()
 alert('Deleted '+d.deleted+' proposal rows. Cascaded: '+JSON.stringify(d.cascaded))
 load()
}
load()
</script>
</body></html>"""

@app.route("/admin")
def admin_page():
    return _ADMIN_HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/api/admin/cleanup-error-rows", methods=["POST"])
def admin_cleanup_error_rows():
    """One-shot cleanup of proposals whose config has a stray `error` key.
    Those rows are duplicate junk from the contamination bug fixed in #22 —
    they share project/company with legitimate rows but were created by the
    SPA forwarding 404 form state. Cascades through proposal_events,
    signatures, payments to satisfy the FK constraints, all in a single
    transaction so a mid-run failure rolls back cleanly."""
    if not _is_session_authed():
        return jsonify({"error": "Unauthorized"}), 401
    if not DATABASE_URL:
        return jsonify({"error": "No database configured"}), 400
    conn = get_db()
    conn.autocommit = False
    try:
        cur = conn.cursor()
        # Materialize the target IDs once; the WHERE-IN subquery would
        # otherwise re-run after each dependent table delete and miss rows
        # that some other request races into existence (or, in the trash
        # case, get cleaned before we get to them).
        cur.execute("SELECT id FROM proposals WHERE config ? 'error'")
        target_ids = [r[0] for r in cur.fetchall()]
        if not target_ids:
            conn.close()
            return jsonify({"deleted": 0, "ids": []})
        cur.execute("DELETE FROM proposal_events WHERE proposal_id = ANY(%s)", (target_ids,))
        events_deleted = cur.rowcount
        cur.execute("DELETE FROM signatures WHERE proposal_id = ANY(%s)", (target_ids,))
        sigs_deleted = cur.rowcount
        cur.execute("DELETE FROM payments WHERE proposal_id = ANY(%s)", (target_ids,))
        payments_deleted = cur.rowcount
        cur.execute("DELETE FROM proposals WHERE id = ANY(%s)", (target_ids,))
        proposals_deleted = cur.rowcount
        conn.commit()
        conn.close()
        return jsonify({
            "deleted": proposals_deleted,
            "ids": target_ids,
            "cascaded": {
                "proposal_events": events_deleted,
                "signatures": sigs_deleted,
                "payments": payments_deleted,
            },
        })
    except Exception as e:
        conn.rollback()
        conn.close()
        print(f"admin_cleanup_error_rows: {e}")
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Catch-all for React SPA ───
@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_react(path):
    if path and os.path.exists(os.path.join(app.static_folder, path)):
        return send_from_directory(app.static_folder, path)
    return send_from_directory(app.static_folder, "index.html")

# ─── Backfill proposals missing from the database ───
def backfill_proposals_to_db():
    """Copy any local-only proposals (config + vent map) into Postgres so the
    DB matches the filesystem. Runs on startup so a container that still has
    local files can rescue them before the next redeploy wipes everything."""
    if not DATABASE_URL: return 0
    restored = 0
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT id FROM proposals")
        existing = {row[0] for row in cur.fetchall()}
        conn.close()
    except Exception as e:
        print(f"Backfill: skipping (could not list existing proposals: {e})")
        return 0
    for fname in os.listdir(PROPOSALS_DIR):
        if not fname.endswith(".json") or "_accepted" in fname:
            continue
        pid = fname[:-len(".json")]
        if not validate_pid(pid) or pid in existing:
            continue
        try:
            with open(os.path.join(PROPOSALS_DIR, fname)) as f:
                cfg = json.load(f)
            vm_bytes = None
            vm_name = cfg.get("_ventMapFilename")
            if vm_name:
                vmp = os.path.join(PROPOSALS_DIR, vm_name)
                if os.path.exists(vmp):
                    with open(vmp, "rb") as vf: vm_bytes = vf.read()
            db_store_proposal(pid, cfg, status="draft",
                              vent_map_bytes=vm_bytes, vent_map_filename=vm_name)
            restored += 1
            print(f"  Backfilled proposal {pid} into database")
        except Exception as e:
            print(f"  Backfill error for {pid}: {e}")
    return restored

# ─── Backfill taxRate into existing proposals ───
def backfill_tax_rates():
    """Add taxRate to any proposal config that doesn't have it, using the state tax rate lookup."""
    updated = 0
    for fname in os.listdir(PROPOSALS_DIR):
        if not fname.endswith(".json") or "_accepted" in fname:
            continue
        fpath = os.path.join(PROPOSALS_DIR, fname)
        try:
            with open(fpath) as f:
                cfg = json.load(f)
            # Skip if taxRate already saved
            existing = cfg.get("taxRate")
            if existing and float(existing) > 0:
                continue
            # Look up rate from state
            state = (cfg.get("projectState") or "").upper().strip()
            if state in STATE_TAX_RATES:
                rate = STATE_TAX_RATES[state]
            else:
                rate = 0
            if rate > 0:
                cfg["taxRate"] = str(rate)
                with open(fpath, "w") as f:
                    json.dump(cfg, f)
                # Also update config in database (preserve existing status)
                pid = fname.replace(".json", "")
                try:
                    if DATABASE_URL:
                        conn = get_db(); cur = conn.cursor()
                        cur.execute("UPDATE proposals SET config=%s WHERE id=%s", (json.dumps(cfg), pid))
                        conn.close()
                except Exception:
                    pass
                updated += 1
                print(f"  Backfilled taxRate={rate} for {fname} (state={state})")
        except Exception as e:
            print(f"  Error processing {fname}: {e}")
    return updated

@app.route("/api/admin/backfill-tax", methods=["POST"])
@require_auth
def admin_backfill_tax():
    count = backfill_tax_rates()
    return jsonify({"updated": count, "message": f"Backfilled tax rates for {count} proposals"})

# Run backfills on startup
with app.app_context():
    print("Reconciling local proposals with database...")
    n = backfill_proposals_to_db()
    if n > 0:
        print(f"Backfilled {n} local proposals into the database.")
    else:
        print("Database already has all local proposals.")
    print("Checking proposals for missing tax rates...")
    n = backfill_tax_rates()
    if n > 0:
        print(f"Backfilled tax rates for {n} proposals.")
    else:
        print("All proposals have tax rates set.")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG","false").lower()=="true")
