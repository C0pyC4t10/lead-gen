import csv, html, io, json, os, sys, re, subprocess, threading, time, signal, sqlite3
import hashlib, secrets, smtplib, string, hmac, base64
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import requests
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

# Skarbol Tech brand colors (canonical, per kelvin_kb brand guidelines)
BRAND_PRIMARY       = '0A4FD9'   # Skarbol Neural Blue
BRAND_ACCENT        = '00E5FF'   # Fusion Cyan
BRAND_DARK          = '050A14'   # Deep Space
BRAND_SURFACE       = '0E1825'   # Stellar Void
BRAND_TEXT          = 'F8FAFC'   # Photon White
BRAND_TEXT_MUTED    = '94A3B8'   # Steel Vapor
BRAND_FOOTER_TEXT   = '64748B'   # Nebula Gray (footer)
BRAND_ROW_STRIPE    = 'F1F5F9'   # soft slate-50 (light row stripe)
BRAND_QUALIFIED     = '10B981'   # Success Pulse
BRAND_LOST          = 'EF4444'   # Error Signal
BRAND_NEW           = '3B82F6'   # Info Beam
BRAND_CONTACT       = 'FBBF24'   # Warning Amber (used for admin marker)

BRAND_LINE = 'Scraven · Skarbol Tech · Confidential — for internal use only'
BRAND_WEBSITE = 'https://skarboltech.com'

# Agent imports
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lead-gen-agent'))
_AGENT_CACHE = None
_AGENT_RUNNER_CACHE = None

def _get_agent():
    global _AGENT_CACHE
    if _AGENT_CACHE is None:
        from agent import build_agent
        _AGENT_CACHE = build_agent()
    return _AGENT_CACHE

def _get_runner():
    global _AGENT_RUNNER_CACHE
    if _AGENT_RUNNER_CACHE is None:
        import agent_runner
        _AGENT_RUNNER_CACHE = {
            'create_run': agent_runner.create_run,
            'get_run': agent_runner.get_run,
            'get_active_runs': agent_runner.get_active_runs,
        }
    return _AGENT_RUNNER_CACHE
env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
if os.path.exists(env_path):
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                os.environ[k.strip()] = v.strip()

# MongoDB + Cloudinary storage layer (must come after .env load)
try:
    import mongo_db
    import cloudinary_storage
except ImportError:
    mongo_db = None
    cloudinary_storage = None
import leads_db
import auth_db  # unified user storage (mongo or sqlite dispatch)

# Auto-detect: use MongoDB if MONGODB_URI is present (Render envs set it).
USE_MONGO = bool(mongo_db and os.environ.get('MONGODB_URI', '').strip())


def _mongo_alive():
    """True only if Mongo has been initialized by the background thread.

    Request threads NEVER trigger a Mongo connect. They check this flag
    and fall back to SQLite when False. This keeps Render's 30s proxy
    timeout safe — we don't block on Mongo initialization.
    """
    if not USE_MONGO or mongo_db is None:
        return False
    try:
        return mongo_db.is_ready()
    except Exception:
        return False


def _wait_for_mongo(max_ms=2500, step_ms=100):
    """Briefly block waiting for the background Mongo init thread.
    Returns True if Mongo became ready within the budget, False otherwise.
    Prevents the SQLite fallback from returning empty data during the
    ~1-3 second cold start window, which would make /api/leads and
    /api/admin/* look empty for the very first request after deploy.
    """
    if not USE_MONGO or mongo_db is None:
        return False
    try:
        return mongo_db.wait_ready(max_ms=max_ms, step_ms=step_ms)
    except Exception:
        return False


def _backfill_mongo_from_csv():
    """One-time: if Mongo is empty and collected_leads/leads.csv has data, seed it."""
    if not _mongo_alive():
        return
    try:
        db = mongo_db.get_db()
        if db.leads.count_documents({}) > 0:
            print('[mongo-backfill] leads collection already populated — skipping', flush=True)
            return
        csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'collected_leads', 'leads.csv')
        if not os.path.exists(csv_path):
            print('[mongo-backfill] no CSV found, nothing to seed', flush=True)
            return
        added = 0
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                page_url = (row.get('page_url') or '').strip()
                if not page_url:
                    continue
                # Idempotent by (page_url, saved_by_user_id=None)
                existing = db.leads.find_one({'page_url': page_url, 'saved_by_user_id': None, 'deleted_at': None})
                if existing:
                    continue
                doc = {
                    'date': row.get('date') or '',
                    'platform': row.get('platform') or 'facebook',
                    'business_name': row.get('business_name') or '',
                    'page_url': page_url,
                    'category': row.get('category') or '',
                    'followers': str(row.get('followers') or ''),
                    'email': row.get('email') or '',
                    'phone': row.get('phone') or '',
                    'website': row.get('website') or '',
                    'has_website': row.get('has_website') or '',
                    'address': row.get('address') or '',
                    'last_post_date': row.get('last_post_date') or '',
                    'qualification_score': str(row.get('qualification_score') or ''),
                    'status': row.get('status') or 'new',
                    'notes': row.get('notes') or '',
                    'follow_up_date': row.get('follow_up_date') or '',
                    'open_state': row.get('open_state') or '',
                    'hours_text': row.get('hours_text') or '',
                    'deleted_at': None,
                    'saved_by_user_id': None,
                    'saved_by_user_name': row.get('saved_by_user_name') or 'csv-import',
                    'created_at': row.get('date') or mongo_db.now_iso(),
                }
                db.leads.insert_one(doc)
                added += 1
        print(f'[mongo-backfill] seeded {added} leads from CSV into MongoDB', flush=True)
    except Exception as e:
        print(f'[mongo-backfill] failed: {e}', flush=True)


GMAIL_USER = os.environ.get('GMAIL_USER', '')
GMAIL_APP_PASS = os.environ.get('GMAIL_APP_PASS', '')

def send_verification_email(to_email, code):
    if not GMAIL_USER or not GMAIL_APP_PASS:
        print(f"[email] SMTP not configured, skipping verification to {to_email}", flush=True)
        return False
    msg = MIMEText(f'''<div style="font-family:Inter,sans-serif;background:#050A14;padding:32px;text-align:center">
<div style="max-width:400px;margin:0 auto;background:rgba(14,24,37,0.95);border-radius:16px;padding:32px;border:1px solid rgba(226,232,240,0.08)">
<div style="width:48px;height:48px;border-radius:14px;background:linear-gradient(135deg,#0A4FD9,#00E5FF);display:flex;align-items:center;justify-content:center;font-size:24px;font-weight:800;color:#fff;margin:0 auto 16px">S</div>
<h2 style="color:#F8FAFC;font-size:18px;margin:0 0 8px">Verify your email</h2>
<p style="color:#94A3B8;font-size:14px;margin:0 0 20px">Use this code to complete your registration</p>
<div style="background:#0E1825;border-radius:12px;padding:20px;font-size:36px;font-weight:800;color:#00E5FF;letter-spacing:8px">{code}</div>
<p style="color:#475569;font-size:12px;margin-top:20px">This code expires in 10 minutes</p>
</div></div>''', 'html')
    msg['Subject'] = 'Verify your Scraven account'
    msg['From'] = GMAIL_USER
    msg['To'] = to_email
    try:
        with smtplib.SMTP('smtp.gmail.com', 587, timeout=15) as s:
            s.starttls()
            s.login(GMAIL_USER, GMAIL_APP_PASS)
            s.send_message(msg)
        return True
    except Exception as e:
        print(f"[email] Failed to send to {to_email}: {e}", flush=True)
        return False

def send_reset_email(to_email, token, host=None):
    if not GMAIL_USER or not GMAIL_APP_PASS:
        print(f"[email] SMTP not configured, skipping reset to {to_email}", flush=True)
        return False
    base = f'http://{host}' if host else 'http://localhost:8800'
    base = base.rstrip('/')
    reset_link = f'{base}/reset-password?token={token}'
    msg = MIMEText(f'''<div style="font-family:Inter,sans-serif;background:#050A14;padding:32px;text-align:center">
<div style="max-width:400px;margin:0 auto;background:rgba(14,24,37,0.95);border-radius:16px;padding:32px;border:1px solid rgba(226,232,240,0.08)">
<div style="width:48px;height:48px;border-radius:14px;background:linear-gradient(135deg,#0A4FD9,#00E5FF);display:flex;align-items:center;justify-content:center;font-size:24px;font-weight:800;color:#fff;margin:0 auto 16px">S</div>
<h2 style="color:#F8FAFC;font-size:18px;margin:0 0 8px">Reset your password</h2>
<p style="color:#94A3B8;font-size:14px;margin:0 0 20px">Click the button below to reset your password. This link expires in 1 hour.</p>
<a href="{reset_link}" style="display:inline-block;background:linear-gradient(135deg,#0A4FD9,#00E5FF);color:#fff;text-decoration:none;padding:14px 32px;border-radius:10px;font-size:16px;font-weight:700;margin:8px 0">Reset Password</a>
<p style="color:#475569;font-size:12px;margin-top:20px">If you didn't request this, ignore this email.</p>
</div></div>''', 'html')
    msg['Subject'] = 'Reset your Scraven password'
    msg['From'] = GMAIL_USER
    msg['To'] = to_email
    try:
        with smtplib.SMTP('smtp.gmail.com', 587) as s:
            s.starttls()
            s.login(GMAIL_USER, GMAIL_APP_PASS)
            s.send_message(msg)
        return True
    except Exception as e:
        print(f"[email] Failed to send reset to {to_email}: {e}", flush=True)
        return False

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'demo'))
from category_lib import classify_category, detect_trojan_horse

import lead_gen_outreach
from smart_hunt import CATEGORY_QUERIES, CATEGORY_ALIASES

CATEGORY_DISPLAY_NAMES = {
    'baby': 'Baby Products',
    'bags': 'Bags & Handbags',
    'bags_luggage': 'Bags & Luggage',
    'bakery': 'Bakery',
    'boutique': 'Boutique',
    'clothing_brand': 'Clothing Brand',
    'cosmetics': 'Cosmetics',
    'cosmetics_store': 'Cosmetics Store',
    'electronics': 'Electronics',
    'fashion': 'Fashion',
    'food': 'Food',
    'food_beverage': 'Food & Beverage',
    'fruit': 'Fruit',
    'furniture_store': 'Furniture',
    'games_toys': 'Games & Toys',
    'health_beauty': 'Health & Beauty',
    'home': 'Home',
    'home_decor': 'Home Decor',
    'jewelry': 'Jewelry',
    'jewelry_watches': 'Jewelry & Watches',
    'kitchen_cooking': 'Kitchen & Cooking',
    'nursery': 'Nursery',
    'outdoor_sporting': 'Outdoor & Sporting',
    'patio_garden': 'Patio & Garden',
    'perfume': 'Perfume',
    'personal_care': 'Personal Care',
    'skincare': 'Skincare',
    'specialty_grocery': 'Specialty Grocery',
}

CSV_PATH = os.path.join(os.path.dirname(__file__), 'collected_leads', 'leads.csv')
LEADS_DIR = os.path.dirname(CSV_PATH)

def user_csv_path(user_id):
    """Per-user CSV for fully-isolated lead storage. Returns a path inside collected_leads/users/<id>/leads.csv"""
    if not user_id:
        return CSV_PATH
    user_dir = os.path.join(LEADS_DIR, 'users', str(user_id))
    os.makedirs(user_dir, exist_ok=True)
    return os.path.join(user_dir, 'leads.csv')

QUALIFIED_DIR = os.path.join(os.path.dirname(__file__), 'qualified_leads')
QUALIFIED_CSV_PATH = os.path.join(QUALIFIED_DIR, 'qualified_leads.csv')

CSV_COLUMNS = [
    'date', 'platform', 'business_name', 'page_url', 'category', 'followers',
    'email', 'phone', 'website', 'has_website', 'address', 'last_post_date',
    'qualification_score', 'status', 'notes', 'follow_up_date', 'open_state', 'hours_text',
    'deleted_at', 'saved_by_user_id', 'saved_by_user_name',
]

QUALIFIED_COLUMNS = CSV_COLUMNS + ['qualified_at', 'qualified_by']

VALID_STATUSES = ['new', 'contacted', 'qualified', 'meeting', 'proposal', 'won', 'lost']

TELEGRAM_TOKEN = os.environ.get('TELEGRAM_TOKEN', '')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', "-1004334910291")
TELEGRAM_THREAD_ID = int(os.environ.get('TELEGRAM_THREAD_ID', '354') or 354)
# Qualified leads go to a separate chat topic ("Lead Gen Outreach") so the
# qualification pipeline stays out of the general Lead Gen topic. Set via
# env var so deploy-time config can override per-environment.
TELEGRAM_QUALIFIED_THREAD_ID = int(os.environ.get('TELEGRAM_QUALIFIED_THREAD_ID', '355') or 355)

DEMO_DIR = os.path.join(os.path.dirname(__file__), 'demo')
MAPS_CSV_PATH = os.path.join(os.path.dirname(__file__), 'collected_leads', 'maps_leads.csv')

# \u2500\u2500 F-Commerce Configuration \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
FCOMMERCE_CSV_PATH = os.path.join(os.path.dirname(__file__), 'collected_leads', 'fcommerce_leads.csv')

LINKEDIN_CSV_PATH = os.path.join(os.path.dirname(__file__), 'collected_leads', 'linkedin_leads.csv')

LINKEDIN_COLUMNS = ['date', 'name', 'headline', 'company', 'location', 'url', 'kb_score', 'kb_category', 'matched_products', 'status', 'source']

FCOMMERCE_COLUMNS = [
    'date', 'source', 'business_name', 'page_url', 'followers_int',
    'has_website', 'order_method', 'last_post_date', 'product_categories',
    'discovery_source', 'qualification_score', 'priority',
    'opportunity_flags', 'email', 'phone', 'address', 'status', 'notes', 'created_at',
]

FCOMMERCE_PRODUCT_CATEGORIES = [
    'Beauty & Cosmetics', 'Skincare', 'Fashion & Boutique', 'Jewelry',
    'Perfume', 'Bags & Accessories', 'Baby Products', 'Home & Kitchen Products',
]

FCOMMERCE_OPPORTUNITY_FLAGS = [
    'No Website', 'Weak Website', 'E-commerce Upgrade',
    'Weak Branding', 'No Google Presence',
]

FCOMMERCE_DISCOVERY_SOURCES = ['Facebook Ads Library', 'Facebook Search']

FCOMMERCE_SALES_PITCH = (
    "PITCH: E-commerce Website | Online Orders 24/7 | Customer Database "
    "Collection | Better Facebook Ad Performance | Higher Trust & Branding | "
    "Delivery Within 1 Business Day | Starting From \u09F310,000"
)

_last_lead_url = None

SOCIAL_DOMAINS = ['tiktok.com', 'instagram.com', 'facebook.com', 'twitter.com', 'x.com', 'linkedin.com', 'youtube.com', 'youtu.be', 'pinterest.com', 'snapchat.com', 'threads.net']

def set_last_lead_url(url):
    global _last_lead_url
    _last_lead_url = url

def get_last_lead_url():
    global _last_lead_url
    return _last_lead_url

def ensure_csv(path=None):
    if path is None: path = CSV_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        with open(path, 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(CSV_COLUMNS)
    else:
        with open(path, 'r', newline='') as f:
            existing_cols = [c.strip() for c in f.readline().strip().split(',')]
        if existing_cols != CSV_COLUMNS:
            rows = []
            with open(path, 'r', newline='') as f:
                next(f)
                for line in f:
                    vals = [v.strip() for v in line.strip().split(',')]
                    row = {}
                    for i, col in enumerate(existing_cols):
                        if i < len(vals):
                            row[col] = vals[i]
                        else:
                            row[col] = ''
                    for col in CSV_COLUMNS:
                        if col not in row:
                            row[col] = ''
                    rows.append(row)
            with open(path, 'w', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction='ignore')
                writer.writeheader()
                writer.writerows(rows)


def read_csv_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, 'r', newline='') as f:
        reader = csv.DictReader(f)
        return [row for row in reader]


def write_csv_rows(path, rows):
    ensure_csv(path)
    with open(path, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

def ensure_qualified_csv():
    os.makedirs(QUALIFIED_DIR, exist_ok=True)
    if not os.path.exists(QUALIFIED_CSV_PATH):
        with open(QUALIFIED_CSV_PATH, 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(QUALIFIED_COLUMNS)

AUTH_DB_PATH = os.path.join(os.path.dirname(__file__), 'auth.db')
AVATAR_DIR = os.path.join(os.path.dirname(__file__), 'avatars')
AUTH_SECRET = os.environ.get('AUTH_SECRET', hashlib.sha256(AUTH_DB_PATH.encode()).hexdigest())

# \u2500\u2500 Rate limiting \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
_login_attempts = {}  # ip -> [attempt_count, first_attempt_time]
LOGIN_RATE_LIMIT = 999     # max attempts (effectively disabled)
LOGIN_RATE_WINDOW = 900    # window in seconds (15 min)

# \u2500\u2500 Session config \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
SESSION_EXPIRY_DAYS = 30


def _make_token(payload):
    """Create an HMAC-signed stateless token (no DB sessions needed)."""
    payload['iat'] = time.time()
    payload['exp'] = payload['iat'] + SESSION_EXPIRY_DAYS * 86400
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode().rstrip('=')
    sig = hmac.new(AUTH_SECRET.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return raw + '.' + sig


def _verify_token(token):
    """Verify HMAC signature and return decoded payload, or None."""
    if not token or '.' not in token:
        return None
    parts = token.split('.', 1)
    raw, sig = parts[0], parts[1]
    expected = hmac.new(AUTH_SECRET.encode(), raw.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw + '=='))
    except Exception:
        return None
    if payload.get('exp', 0) < time.time():
        return None
    return payload


def create_session(user_id, conn=None):
    """Create a stateless JWT token containing user info (no DB sessions table)."""
    try:
        user = auth_db.get_user_by_id(user_id)
        if not user:
            return None
        payload = {
            'uid': user['id'], 'name': user['name'], 'email': user['email'], 'role': user['role'],
            'ev': bool(user.get('email_verified')), 'lu': int(user.get('leads_used') or 0),
            'st': user.get('subscription_tier') or 'free',
        }
        token = _make_token(payload)
        return token
    except Exception as e:
        print(f"[auth] Session create failed: {e}", flush=True)
        return None


def get_user_from_token(token):
    """Verify stateless token and return user dict (no DB queries)."""
    payload = _verify_token(token)
    if not payload:
        return None
    return {
        'id': payload['uid'], 'name': payload['name'], 'email': payload['email'],
        'role': payload['role'], 'email_verified': payload['ev'],
        'leads_used': payload['lu'], 'subscription_tier': payload['st'],
    }


def init_auth_db():
    import auth_db
    auth_db.init_auth_db()
    _seed_default_users()


def _seed_default_users():
    """Ensure default admin users exist with known-good credentials.
    Idempotent: creates missing admins, refreshes password hash/role for
    existing ones (so a stale seed from an older deployment can't lock
    out the operator).
    """
    try:
        now = datetime.now().isoformat()
        users = [
            ('Jahid', 'jahid.skarbol@gmail.com', 'Jahid@17', 'super_admin'),
            ('Xahid Joy', 'xahidjoy1@gmail.com', 'Jahid@17', 'admin'),
        ]
        seeded = 0
        refreshed = 0
        for name, email, pw, role in users:
            h, salt = hash_password(pw)
            if auth_db.email_exists(email):
                existing = auth_db.get_user_by_email(email)
                if existing:
                    # Refresh password hash, role, and name so the operator
                    # is never permanently locked out by a stale seed.
                    auth_db.update_user_fields(existing['id'],
                        name=name, role=role,
                        password_hash=h, password_salt=salt,
                        email_verified=1)
                    refreshed += 1
            else:
                auth_db.create_user(name, email, h, salt, role=role, email_verified=1)
                seeded += 1
        if seeded:
            print(f'[seed] Seeded {seeded} default users', flush=True)
        if refreshed:
            print(f'[seed] Refreshed credentials for {refreshed} default users', flush=True)
    except Exception as e:
        print(f'[seed] Error: {e}', flush=True)

def hash_password(password, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    h = hashlib.sha256((salt + password).encode()).hexdigest()
    return h, salt

def verify_password(password, hash_val, salt):
    return hash_password(password, salt)[0] == hash_val

def get_lead_limit(user):
    if not user:
        return 10
    if user.get('role') in ('admin', 'super_admin', 'pro'):
        return 999999
    if user.get('subscription_tier') == 'pro':
        return 999999
    return 20

def can_extract_lead(user):
    if user and user.get('role') in ('admin', 'super_admin', 'pro'):
        return True, 999999
    limit = get_lead_limit(user)
    used = user['leads_used'] if user else 0
    remaining = limit - used
    if remaining <= 0:
        return False, 0
    return True, remaining

# ── Role helpers (single source of truth for permissions) ──
# super_admin has full access to every system endpoint and resource.
# admin can manage user/pro accounts but not other admins (unless they
# are super_admin). pro/user have the most limited access.
def is_super_admin(user):
    return bool(user and user.get('role') == 'super_admin')

def is_admin_or_super(user):
    return bool(user and user.get('role') in ('admin', 'super_admin'))

def is_pro_or_admin(user):
    return bool(user and user.get('role') in ('pro', 'admin', 'super_admin'))

def require_auth(self):
    token = None
    auth = self.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        token = auth[7:]
    if not token:
        params = parse_qs(urlparse(self.path).query)
        token = params.get('token', [None])[0]
    user = get_user_from_token(token)
    if not user:
        self._json(401, {'error': 'Unauthorized'})
        return None
    return user

def csv_to_xlsx_bytes(csv_content, *, sheet_name='Leads', report_title=None,
                      report_meta=None, field_labels=None, source_label=None):
    """Convert a CSV string to a brand-styled XLSX.

    Layout (Skarbol Tech brand guidelines, 2026):
      Row 1   — Brand title            (Skarbol Neural Blue fill · Photon White bold 18)
      Row 2   — Tagline                (Deep Space fill · Photon White italic 11)
      Row 3   — divider (Fusion Cyan)
      Rows 4-7 — metadata (Report, Generated, Website, Total)
      Row 8   — divider (Neural Blue)
      Row 9   — column headers         (Neural Blue fill · Photon White bold 12)
      Rows 10+ — alternating stripes   (white / soft slate-50)
      last row — footer (Photon White / Nebula Gray italic 10)
      Auto-filter on header row, header frozen, optimal column widths.

    Args:
        csv_content: CSV text starting at column-header row.
        sheet_name:  Worksheet tab name.
        report_title: Optional explicit report name (defaults to sheet_name).
        report_meta:  Optional dict of extra meta rows to insert (e.g.
                      {"Source": "all_leads.csv", "Saved By": "jahid@..."}).
        field_labels: Optional override of column-header labels (must match
                      CSV column count).
        source_label: Short label for the source file (shown in metadata).
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = (sheet_name or 'Leads')[:31]  # Excel sheet-name limit

    # ── Body data (skip the CSV header row; we'll add our own styled one) ──
    reader = csv.reader(io.StringIO(csv_content))
    rows = list(reader)
    if not rows:
        buf = io.BytesIO(); wb.save(buf); return buf.getvalue()

    raw_headers = rows[0]
    data_rows  = rows[1:]
    headers    = list(field_labels) if field_labels else list(raw_headers)
    ncols      = max(len(headers), 1)

    thin        = Side(style='thin', color='CBD5E1')
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ── Row 1: brand title (full-width merge) ──
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncols)
    c = ws.cell(row=1, column=1, value='SKARBOL TECH')
    c.font = Font(name='Inter', size=18, bold=True, color=BRAND_TEXT)
    c.fill = PatternFill('solid', fgColor=BRAND_PRIMARY)
    c.alignment = Alignment(horizontal='center', vertical='center')

    # ── Row 2: tagline ──
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncols)
    c = ws.cell(row=2, column=1, value='Building Tomorrow\'s Intelligence Today')
    c.font = Font(name='Inter', size=11, italic=True, color=BRAND_TEXT)
    c.fill = PatternFill('solid', fgColor=BRAND_DARK)
    c.alignment = Alignment(horizontal='center', vertical='center')

    # ── Row 3: divider ──
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=ncols)
    c = ws.cell(row=3, column=1, value=None)
    c.fill = PatternFill('solid', fgColor=BRAND_ACCENT)

    # ── Rows 4-7: metadata ──
    title = report_title or sheet_name
    generated_at = datetime.now().strftime('%Y-%m-%d %H:%M')
    meta_pairs = [
        ('Report',      title),
        ('Generated',   generated_at),
        ('Website',     BRAND_WEBSITE),
        ('Source',      source_label or sheet_name),
        ('Total Leads', len(data_rows)),
    ]
    if report_meta:
        meta_pairs.extend(list(report_meta.items())[:5])

    meta_start = 4
    meta_end   = meta_start + len(meta_pairs) - 1
    for i, (k, v) in enumerate(meta_pairs):
        r = meta_start + i
        # Label cell (col A, bold brand-color)
        cl = ws.cell(row=r, column=1, value=k)
        cl.font = Font(name='Inter', size=11, bold=True, color=BRAND_PRIMARY)
        cl.alignment = Alignment(horizontal='left', vertical='center', indent=1)
        # Value cell (cols B..ncols merged)
        if ncols > 1:
            ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=ncols)
        cv = ws.cell(row=r, column=2, value=v)
        cv.font = Font(name='Inter', size=11, color='1E293B')
        cv.alignment = Alignment(horizontal='left', vertical='center', indent=1)

    # ── Divider row ──
    div_row = meta_end + 1
    ws.merge_cells(start_row=div_row, start_column=1, end_row=div_row, end_column=ncols)
    c = ws.cell(row=div_row, column=1, value=None)
    c.fill = PatternFill('solid', fgColor=BRAND_PRIMARY)

    # ── Header row (bold, white text on Neural Blue) ──
    header_row = div_row + 1
    for j, h in enumerate(headers, 1):
        c = ws.cell(row=header_row, column=j, value=h)
        c.font = Font(name='Inter', size=11, bold=True, color=BRAND_TEXT)
        c.fill = PatternFill('solid', fgColor=BRAND_PRIMARY)
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = cell_border

    # ── Body rows: alternating stripe + status color hint ──
    for i, row in enumerate(data_rows):
        r = header_row + 1 + i
        odd = (i % 2 == 1)
        for j in range(ncols):
            val = row[j] if j < len(row) else ''
            c = ws.cell(row=r, column=j + 1, value=val if val != '' else None)
            c.font = Font(name='Inter', size=10, color='1E293B')
            c.alignment = Alignment(horizontal='left' if j in (0, 1) else 'left',
                                    vertical='center', wrap_text=False)
            if odd:
                c.fill = PatternFill('solid', fgColor=BRAND_ROW_STRIPE)
            c.border = cell_border
        # Color-code status cell if known column index
        try:
            from openpyxl.utils import column_index_from_string
            status_col = column_index_from_string('L')  # 'status' assumed at L if no override
            for j, h in enumerate(headers):
                if h and h.strip().lower() == 'status':
                    status_col = j + 1
                    break
            cell = ws.cell(row=r, column=status_col)
            v = (cell.value or '').lower() if isinstance(cell.value, str) else ''
            color = None
            if v in ('qualified', 'won'): color = BRAND_QUALIFIED
            elif v in ('lost',): color = BRAND_LOST
            elif v in ('new',): color = BRAND_NEW
            elif v in ('contacted', 'meeting', 'proposal'): color = BRAND_CONTACT
            if color:
                cell.font = Font(name='Inter', size=10, bold=True, color='FFFFFF')
                cell.fill = PatternFill('solid', fgColor=color)
                cell.alignment = Alignment(horizontal='center', vertical='center')
        except Exception:
            pass

    # ── Footer row: brand line + footer link ──
    footer_row = header_row + 1 + len(data_rows) + 1
    ws.merge_cells(start_row=footer_row, start_column=1, end_row=footer_row, end_column=ncols)
    c = ws.cell(row=footer_row, column=1,
                value=f'{BRAND_LINE} · {BRAND_WEBSITE} · {generated_at}')
    c.font = Font(name='Inter', size=9, italic=True, color=BRAND_FOOTER_TEXT)
    c.fill = PatternFill('solid', fgColor='F8FAFC')
    c.alignment = Alignment(horizontal='center', vertical='center')

    # ── Column widths (auto, capped) ──
    width_overrides = {
        'page_url': 36, 'business_name': 30, 'address': 28,
        'email': 28, 'phone': 18, 'website': 24, 'category': 18,
        'notes': 32, 'follow_up_date': 16, 'qualified_at': 18,
        'deleted_at': 16, 'saved_by_user_name': 20, 'user_id': 14,
        'last_post_date': 14, 'qualification_score': 12, 'has_website': 12,
    }
    for j, h in enumerate(headers, 1):
        col_letter = get_column_letter(j)
        h_low = (h or '').strip().lower()
        if h_low in width_overrides:
            ws.column_dimensions[col_letter].width = width_overrides[h_low]
        else:
            max_len = 14
            for r in data_rows:
                if j - 1 < len(r):
                    max_len = max(max_len, len(str(r[j - 1] or '')))
            ws.column_dimensions[col_letter].width = min(max_len + 3, 50)

    # ── Row heights for the title/tagline rows ──
    ws.row_dimensions[1].height = 32
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[div_row].height = 4
    ws.row_dimensions[header_row].height = 32
    ws.row_dimensions[footer_row].height = 22

    # ── Freeze header row + auto-filter ──
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
    ws.auto_filter.ref = f'A{header_row}:{get_column_letter(ncols)}{header_row + len(data_rows)}'

    # ── Sheet view: hide gridlines for cleaner look ──
    ws.sheet_view.showGridLines = False

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


DAILY_QUALIFIED_COLUMNS = [
    'date', 'platform', 'business_name', 'page_url', 'category', 'followers',
    'email', 'phone', 'website', 'has_website', 'address', 'last_post_date',
    'qualification_score', 'status', 'notes', 'follow_up_date', 'qualified_at', 'qualified_by',
]

def get_daily_qualified_path():
    today = datetime.now()
    day_name = today.strftime('%A')
    return os.path.join(QUALIFIED_DIR, f"{today.strftime('%Y-%m-%d')}_{day_name}.csv")

def append_to_daily_qualified_csv(lead, qualified_by='extension-flow'):
    path = get_daily_qualified_path()
    os.makedirs(QUALIFIED_DIR, exist_ok=True)

    qrow = {}
    for col in DAILY_QUALIFIED_COLUMNS:
        val = lead.get(col, '')
        qrow[col] = str(val) if val is not None else ''

    qrow['qualified_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    qrow['qualified_by'] = qualified_by

    rows = []
    if os.path.exists(path):
        with open(path, 'r', newline='', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for r in reader:
                rows.append(r)

    rows.append(qrow)

    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=DAILY_QUALIFIED_COLUMNS, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)

    date_str = datetime.now().strftime('%Y-%m-%d')
    print(f"  Daily qualified saved: {path} ({len(rows)} leads)", flush=True)

def is_social_website(url):
    if not url: return False
    return any(d in url.lower() for d in SOCIAL_DOMAINS)

def send_telegram_notification(lead, action='saved', user_id=None):
    chat_id = TELEGRAM_CHAT_ID
    # Qualified leads go to a dedicated "Lead Gen Outreach" topic so they
    # don't pollute the general Lead Gen thread. Other actions (saved,
    # duplicate, status_update) stay in the default topic.
    thread_id = TELEGRAM_QUALIFIED_THREAD_ID if action == 'qualified' else TELEGRAM_THREAD_ID
    token = TELEGRAM_TOKEN
    if not token:
        print("  TELEGRAM_TOKEN not set, skipping notification", flush=True)
        return None
    if user_id:
        cfg = leads_db.get_telegram_config(user_id)
        if cfg.get('bot_token'):
            token = cfg['bot_token']
        if cfg.get('chat_id'):
            chat_id = cfg['chat_id']
        # Per-user topic overrides (optional)
        if action == 'qualified' and cfg.get('qualified_thread_id'):
            thread_id = int(cfg['qualified_thread_id'])
    # If the configured chat is unreachable (parvez.skarbol situation
    # — user has a chat_id but bot was kicked/blocked), fall back to
    # the default Skarbol TELEGRAM_CHAT_ID so admins still see the
    # lead notification. The per-user config is preserved, just bypassed.
    user_chat_id = None
    if user_id and cfg and cfg.get('chat_id'):
        user_chat_id = cfg['chat_id']

    try:
        score = int(lead.get('qualification_score', 0))
    except (ValueError, TypeError):
        score = 0
    if score >= 8: star = "\u2b50\u2b50\u2b50"
    elif score >= 6: star = "\u2b50\u2b50"
    else: star = "\u2b50"

    if action == 'duplicate':
        action_emoji, action_text = "\u26a0\ufe0f", "Duplicate Lead Skipped"
    elif action == 'status_update':
        action_emoji, action_text = "\U0001F4CC", "Lead Status Updated"
    elif action == 'qualified':
        action_emoji, action_text = "\U0001F525\U0001F525\U0001F525", "HOT LEAD QUALIFIED"
    else:
        action_emoji, action_text = "\U0001F195", "New Lead Saved"

    fb = lead.get('followers', '') or '-'
    lpd = lead.get('last_post_date', '') or '-'
    open_state = lead.get('open_state', '') or ''
    hours_text = lead.get('hours_text', '') or ''
    website = lead.get('website', '') or ''
    has_site_raw = lead.get('has_website', '')
    is_social = is_social_website(website)
    if has_site_raw == 'true' and is_social: has_site = 'Social'
    elif has_site_raw == 'true': has_site = 'Yes'
    else: has_site = 'No'
    addr = lead.get('address', '') or '-'
    notes = lead.get('notes', '') or ''
    fud = lead.get('follow_up_date', '') or ''

    trojan = detect_trojan_horse(lead.get('business_name', ''), lead.get('category', ''))
    trojan_line = ''
    if trojan and action not in ('status_update', 'qualified'):
        trojan_line = f'\n\U0001F3AF Trojan Horse: <b>{trojan["product"]}</b> ({trojan["entry"]})'
    elif trojan and action in ('status_update', 'qualified'):
        if lead.get('status') == 'qualified':
            trojan_line = f'\n\U0001F3AF Trojan Horse: <b>{trojan["product"]}</b> \u2014 pain: {trojan["pain"]}'

    st = lead.get('status', 'new')

    def h(val):
        return html.escape(str(val) if val is not None else '')

    file_info = f'\n\U0001F4C1 File: {CSV_PATH}' if action == 'duplicate' else ''
    qualified_footer = '\n\n\U0001F4C2 Saved to: <b>qualified_leads/qualified_leads.csv</b>\n\U0001F4DE <b>Contact this lead NOW</b>' if action == 'qualified' else ''

    platform_emoji = {'google_maps': '\U0001F5FA\ufe0f', 'facebook': '\U0001F4D8', 'instagram': '\U0001F4F8', 'linkedin': '\U0001F4BC'}.get(lead.get('platform', ''), '\U0001F50D')
    source_line = f'\n{platform_emoji} Source: <b>{h(lead.get("platform", "unknown"))}</b>'
    saved_by = (lead.get('saved_by_user_name') or '').strip()
    _em_dash = '\u2014'
    saved_by_line = f'\n\U0001F464 Saved by: <b>{h(saved_by) or _em_dash}</b>' if saved_by else ''
    _open_hours_prefix = '\U0001F550 '
    _last_post_prefix = '\U0001F4C5 Last Post: '

    message = f"""{action_emoji} <b>{h(action_text)}</b>{source_line}{saved_by_line}
\U0001F3E2 <b>{h(lead.get('business_name', 'Unknown'))}</b>
\U0001F4CA Score: {score}/10 {star} | Status: <b>{h(st)}</b>
\U0001F4C2 Category: {h(lead.get('category', '-'))}
\U0001F465 Followers: {h(fb)}
\U0001F4DE Phone: {h(lead.get('phone', 'Not found'))}
\U0001F4E7 Email: {h(lead.get('email', 'Not found'))}
\U0001F310 Website: {h(has_site)}{f' ({h(website)})' if website else ''}
\U0001F4CD Address: {h(addr)}
{_open_hours_prefix + h(open_state) + (' (' + h(hours_text) + ')' if hours_text else '') if lead.get('platform') == 'google_maps' and open_state else _last_post_prefix + h(lpd)}
\U0001F4DD Notes: {h(notes)}
\U0001F4CC Follow-up: {h(fud if fud else 'Not set')}
\U0001F517 {h(lead.get('page_url', ''))}{trojan_line}{file_info}{qualified_footer}"""

    if action == 'saved':
        message += "\n\n\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n\u26a1 <b>Quick actions</b> \u2192 tell me: <i>qualify</i> / <i>disqualify</i> / <i>demo</i>"

    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if chat_id == TELEGRAM_CHAT_ID:
        # message_thread_id is only valid for forum topics in the default chat;
        # for action='qualified' this routes to TELEGRAM_QUALIFIED_THREAD_ID.
        payload['message_thread_id'] = thread_id

    # Circuit-breaker: once a chat_id returns 'chat not found' or similar,
    # remember it for the lifetime of this server so the same dead chat
    # doesn't spam the log on every qualify/save. Per-user configs that
    # point at an unreachable chat are dropped after one failure.
    _telegram_blocked = {}

    def _do_send():
        bot_url = f"https://api.telegram.org/bot{token}/sendMessage"

        def _send_to(target_chat_id, use_thread):
            """Send the payload to target_chat_id. Returns (ok, description)."""
            if target_chat_id in _telegram_blocked:
                return False, 'previously marked unreachable'
            try:
                p = dict(payload)
                p['chat_id'] = target_chat_id
                if use_thread:
                    p['message_thread_id'] = thread_id
                resp = requests.post(bot_url, json=p, timeout=10)
                result = resp.json()
                if result.get('ok'):
                    return True, ''
                return False, (result.get('description') or '').lower()
            except Exception as ex:
                return False, str(ex)

        # Try the user's chat first (or default if none configured)
        primary_ok, primary_err = _send_to(chat_id, chat_id == TELEGRAM_CHAT_ID)
        if primary_ok:
            page_url = lead.get('page_url', '')
            set_last_lead_url(page_url)
            print(f"  Telegram notified: {lead.get('business_name')} -> chat {chat_id}", flush=True)
            return

        err_desc = primary_err
        # Only block this chat_id on truly permanent errors. Transient
        # issues (rate limit, malformed payload) retry next time.
        permanent_errors = ('chat not found', 'chat was deleted', 'forbidden',
                            'bot was blocked', 'bot was kicked', 'not enough rights')
        if any(p in err_desc for p in permanent_errors):
            _telegram_blocked[chat_id] = True
            print(f"  Telegram chat {chat_id} marked unreachable: {err_desc}", flush=True)

        # Fallback: if the user's own chat is unreachable AND we have
        # a different default chat, send it there so admins still see it.
        if (user_chat_id
                and chat_id == user_chat_id
                and TELEGRAM_CHAT_ID
                and TELEGRAM_CHAT_ID != user_chat_id):
            print(f"  Falling back to default chat {TELEGRAM_CHAT_ID}", flush=True)
            fb_ok, fb_err = _send_to(TELEGRAM_CHAT_ID, True)
            if fb_ok:
                page_url = lead.get('page_url', '')
                set_last_lead_url(page_url)
                print(f"  Fallback notified: {lead.get('business_name')} -> chat {TELEGRAM_CHAT_ID}", flush=True)
            else:
                if any(p in fb_err for p in permanent_errors):
                    _telegram_blocked[TELEGRAM_CHAT_ID] = True
                print(f"  Fallback chat also failed: {fb_err}", flush=True)
        print(f"  (lead '{lead.get('business_name')}' still saved)", flush=True)
    threading.Thread(target=_do_send, daemon=True).start()


def _save_to_daily_new_leads_files(data):
    """Save newly extracted leads into dedicated daily CSV and Excel files (no duplicates)."""
    try:
        from structured_leads_csv import append_structured_lead, STRUCTURED_COLUMNS
        status, csv_path = append_structured_lead(data)
    except Exception as e:
        print(f"  [daily-file] structured CSV save warning: {e}", flush=True)
        csv_path = os.path.join(LEADS_DIR, f"new_leads_{datetime.now().strftime('%Y-%m-%d')}.csv")

    # Also save to a dedicated daily extension/new-leads file: collected_leads/new_leads_YYYY-MM-DD.csv
    day_str = datetime.now().strftime('%Y-%m-%d')
    new_csv_path = os.path.join(LEADS_DIR, f"new_leads_{day_str}.csv")
    try:
        os.makedirs(LEADS_DIR, exist_ok=True)
        file_exists = os.path.exists(new_csv_path) and os.path.getsize(new_csv_path) > 0
        row_dict = {col: str(data.get(col, '') or '').replace('\r', ' ').replace('\n', ' ') for col in CSV_COLUMNS}
        if not row_dict.get('date'):
            row_dict['date'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with open(new_csv_path, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            if not file_exists:
                writer.writeheader()
            writer.writerow(row_dict)
    except Exception as e:
        print(f"  [daily-file] new_leads CSV write warning: {e}", flush=True)
    return new_csv_path


def append_lead(data, notify_telegram=True, user_id=None):
    page_url = data.get('page_url', '').strip()
    if not page_url:
        return False, 'page_url is required'

    if _mongo_alive() or _wait_for_mongo():
        result = mongo_db.save_lead(data, user_id)
        if result is None:
            return False, 'Database unavailable'
        if isinstance(result, dict) and result.get('duplicate'):
            # Do NOT send duplicate notifications to Telegram
            return False, 'duplicate'
        _save_to_daily_new_leads_files(data)
        print(f"LEAD SAVED: {data.get('business_name') or 'Unknown'} | {page_url} | telegram={notify_telegram} | storage=mongo", flush=True)
        if notify_telegram:
            send_telegram_notification(data, 'saved', user_id=user_id)
        return True, 'Lead saved'

    ok, msg = leads_db.add_lead(data, user_id)
    if msg == 'duplicate':
        # Do NOT send duplicate notifications to Telegram
        return False, 'duplicate'
    if not ok:
        return False, msg

    new_file_path = _save_to_daily_new_leads_files(data)
    print(f"LEAD SAVED: {data.get('business_name') or 'Unknown'} | {page_url} | file={new_file_path} | telegram={notify_telegram} | storage=sqlite", flush=True)
    if notify_telegram:
        send_telegram_notification(data, 'saved', user_id=user_id)
    return True, 'Lead saved'


def delete_lead(page_url, user_id=None, is_admin=False):
    """Hard delete (legacy). Prefer trash_lead()."""
    if USE_MONGO:
        if is_admin:
            from mongo_db import get_db as _mgdb
            _db = _mgdb()
            r = _db.leads.delete_one({'page_url': page_url}) if _db else None
            ok = bool(r and r.deleted_count)
        else:
            ok = mongo_db.bulk_purge([page_url], user_id)
        if ok:
            print(f"LEAD DELETED: {page_url}", flush=True)
        return ok, 'Lead deleted' if ok else 'Lead not found'
    target_path = user_csv_path(user_id) if user_id else CSV_PATH
    rows = read_csv_rows(target_path)
    found = False
    new_rows = []
    for row in rows:
        for col in CSV_COLUMNS:
            if col not in row: row[col] = ''
        if row.get('page_url', '').strip() == page_url:
            found = True
        else:
            new_rows.append(row)
    if not found:
        return False, 'Lead not found'
    write_csv_rows(target_path, new_rows)
    print(f"LEAD DELETED: {page_url} (file={target_path})", flush=True)
    return True, 'Lead deleted'


def trash_lead(page_url, user_id=None, is_admin=False):
    if _mongo_alive():
        ok = mongo_db.trash_lead(page_url, user_id, is_admin=is_admin)
        return (True, 'trashed') if ok else (False, 'Lead not found')
    ok = leads_db.trash_lead(page_url)
    return (True, 'trashed') if ok else (False, 'Lead not found')


def restore_lead(page_url, user_id=None, is_admin=False):
    if _mongo_alive():
        ok = mongo_db.restore_lead(page_url, user_id, is_admin=is_admin)
        return (True, 'restored') if ok else (False, 'Lead not found')
    ok = leads_db.restore_lead(page_url)
    return (True, 'restored') if ok else (False, 'Lead not found')


def purge_lead(page_url, user_id=None, is_admin=False):
    if _mongo_alive():
        ok = mongo_db.purge_lead(page_url, user_id, is_admin=is_admin)
        return (True, 'purged') if ok else (False, 'Lead not found')
    ok = leads_db.delete_lead_permanently(page_url)
    return (True, 'purged') if ok else (False, 'Lead not found')


def read_trashed_leads(user_id=None, include_all_users=False):
    if _mongo_alive():
        rows = mongo_db.list_trashed_leads(user_id=user_id, is_admin=bool(include_all_users))
        return mongo_db.serialize(rows)
    rows = leads_db.get_leads(include_trashed=True, user_id=user_id, include_all_users=include_all_users)
    rows = [r for r in rows if r.get('deleted_at', '')]
    rows.sort(key=lambda r: r.get('deleted_at', ''), reverse=True)
    return rows


def append_qualified_lead(lead):
    page_url = lead.get('page_url', '')
    if _mongo_alive():
        try:
            ok = mongo_db.save_qualified_lead(lead, qualified_by_user_id=lead.get('saved_by_user_id') or lead.get('user_id'))
            if not ok:
                print(f"QUALIFIED FAILED (save_qualified_lead returned False): {lead.get('business_name')} url={page_url}", flush=True)
            else:
                print(f"QUALIFIED OK: {lead.get('business_name')} url={page_url} qualified_by={lead.get('qualified_by_name', '?')}", flush=True)
        except Exception as e:
            print(f"QUALIFIED ERROR: {lead.get('business_name')} url={page_url} err={e}", flush=True)
    else:
        ok = leads_db.qualify_lead(page_url)
        if not ok:
            print(f"QUALIFIED FAILED (sqlite): {lead.get('business_name')} url={page_url}", flush=True)
    print(f"QUALIFIED: {lead.get('business_name')}", flush=True)


def update_lead_status(page_url, new_status, follow_up_date=None, user_id=None, is_admin=False, user_name=''):
    if new_status not in VALID_STATUSES:
        return False, f"Invalid status. Valid: {', '.join(VALID_STATUSES)}"
    if _mongo_alive():
        ok = mongo_db.update_lead_status(page_url, user_id, new_status, follow_up_date, is_admin=is_admin)
        if not ok:
            return False, 'Lead not found'
        # Audit trail — who changed what status when
        try:
            mongo_db.log_status_change(page_url, new_status, user_id, user_name, is_admin=is_admin)
        except Exception:
            pass
        if new_status == 'qualified':
            lead = mongo_db.find_lead_by_url(page_url, user_id, is_admin=True) if is_admin else mongo_db.find_lead_by_url(page_url, user_id)
            if lead:
                serialized = mongo_db.serialize(lead)
                # Attach the qualifiying user's name so the qualified panel
                # can render "Qualified by <user>" immediately, even for fresh
                # records (backfill runs once on connect for legacy rows).
                serialized['qualified_by_name'] = user_name or ''
                append_qualified_lead(serialized)
                send_telegram_notification(serialized, 'qualified', user_id=user_id)
        else:
            lead = mongo_db.find_lead_by_url(page_url, user_id, include_trashed=True, is_admin=is_admin)
            if lead:
                send_telegram_notification(mongo_db.serialize(lead), 'status_update', user_id=user_id)
        return True, f"Status updated to {new_status}"
    ok = leads_db.update_lead_status(page_url, new_status, follow_up_date)
    if not ok:
        return False, 'Lead not found'
    if new_status == 'qualified':
        lead = leads_db.get_lead_by_url(page_url)
        if lead:
            append_qualified_lead(lead)
            send_telegram_notification(lead, 'qualified', user_id=user_id)
    else:
        lead = leads_db.get_lead_by_url(page_url, include_trashed=True)
        if lead:
            send_telegram_notification(lead, 'status_update', user_id=user_id)
    return True, f"Status updated to {new_status}"


def get_funnel_stats(user_id=None, include_all_users=False):
    if _mongo_alive():
        s = mongo_db.funnel_stats(user_id=user_id, is_admin=bool(include_all_users))
        # Normalize to flat {status: count} so front-end consumers don't break
        return s.get('breakdown', {}) if isinstance(s, dict) else {}
    return leads_db.get_funnel_stats(user_id=user_id, is_admin=bool(include_all_users))


def get_qualified_leads():
    if _mongo_alive():
        leads = mongo_db.serialize(mongo_db.list_qualified_leads())
        # Enrich qualified leads with missing fields from the original lead
        # and resolve qualified_by -> user name if still missing (defense-in-depth).
        users_by_id = {}
        def _resolve_user_name(user_id):
            if not user_id:
                return ''
            if user_id in users_by_id:
                return users_by_id[user_id]
            try:
                oid = mongo_db.to_object_id(user_id) if hasattr(mongo_db, 'to_object_id') else None
            except Exception:
                oid = None
            user_doc = None
            if oid is not None:
                user_doc = mongo_db.get_db().users.find_one({'_id': oid}, {'name': 1, 'email': 1})
            if user_doc is None:
                # Fallback: match by string id (older records)
                user_doc = mongo_db.get_db().users.find_one({'id': user_id}, {'name': 1, 'email': 1})
            if not user_doc:
                user_doc = mongo_db.get_db().users.find_one({'_id': user_id}, {'name': 1, 'email': 1})
            name = (user_doc or {}).get('name') or ''
            if not name and user_doc and user_doc.get('email'):
                name = user_doc['email'].split('@')[0]
            users_by_id[user_id] = name or ''
            return name or ''
        for l in leads:
            # Backfill qualified_by_name from the users collection if missing
            if not l.get('qualified_by_name') and l.get('qualified_by'):
                resolved = _resolve_user_name(l['qualified_by'])
                if resolved:
                    l['qualified_by_name'] = resolved
            # Refresh mutable fields from the freshest lead record. Qualified
            # records are snapshots from when they were qualified, so they
            # can hold stale values (followers count, phone, address, etc.)
            # even after the original lead was re-saved with updated data.
            # Always overwrite with the latest from the leads collection so
            # the qualified panel shows the most current info.
            orig = mongo_db.find_lead_by_url(l.get('page_url', ''), user_id=None, is_admin=True)
            if orig:
                orig = mongo_db.serialize(orig)
                # Always overwrite these with the latest from the source lead
                for field in ('followers', 'address', 'website', 'platform',
                              'phone', 'email', 'category', 'business_name',
                              'qualification_score'):
                    if orig.get(field) and orig.get(field) != l.get(field):
                        l[field] = orig[field]
        return leads
    return leads_db.get_qualified_leads()


def read_all_leads(filter_status=None, include_trashed=False, user_id=None, include_all_users=False):
    if _mongo_alive() or _wait_for_mongo():
        rows = mongo_db.list_leads(
            user_id=user_id,
            is_admin=bool(include_all_users),
            status=filter_status,
            include_trashed=bool(include_trashed),
        )
        return mongo_db.serialize(rows)
    return leads_db.get_leads(
        filter_status=filter_status,
        include_trashed=bool(include_trashed),
        user_id=user_id,
        include_all_users=bool(include_all_users),
    )


def read_all_leads_for_stats(limit=2000):
    """Bounded read for admin/stats — never returns > limit rows."""
    if _mongo_alive() or _wait_for_mongo():
        try:
            rows = mongo_db.list_leads(
                user_id=None,
                is_admin=True,
                include_trashed=False,
                limit=int(limit),
            )
            return mongo_db.serialize(rows)
        except Exception:
            return []
    try:
        rows = leads_db.get_leads(include_all_users=True)
        return rows[:int(limit)] if limit else rows
    except Exception:
        return []


def h(val):
    return html.escape(str(val) if val is not None else '')


def _find_lead_by_url(page_url, user_id=None):
    """Find a lead by URL. user_id given \u2192 only that user's CSV. None \u2192 all CSVs (admin)."""
    if USE_MONGO:
        is_admin = user_id is None
        lead = mongo_db.find_lead_by_url(page_url, user_id, is_admin=is_admin)
        if lead:
            return mongo_db.serialize(lead)
        return None
    paths = []
    if user_id is not None:
        paths = [user_csv_path(user_id)]
    else:
        paths = [CSV_PATH]
        users_dir = os.path.join(LEADS_DIR, 'users')
        if os.path.isdir(users_dir):
            for uid in os.listdir(users_dir):
                user_dir = os.path.join(users_dir, uid)
                if not os.path.isdir(user_dir): continue
                p = os.path.join(user_dir, 'leads.csv')
                if os.path.exists(p): paths.append(p)
    for p in paths:
        for row in read_csv_rows(p):
            if row.get('page_url', '').strip() == page_url:
                return row
    if os.path.exists(MAPS_CSV_PATH):
        with open(MAPS_CSV_PATH, 'r') as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get('page_url', '').strip() == page_url:
                    return row
    return None


def _generate_and_send_demo(chat_id, thread_id, lead_info, name, phone, category, address, reply_to=None):
    token = TELEGRAM_TOKEN
    if not token:
        return
    api = f"https://api.telegram.org/bot{token}"
    slug = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')
    out_path = f"/tmp/demo_{slug}.html"
    pdf_path = f"/tmp/demo_{slug}.pdf"
    json_path = f"/tmp/demo_{slug}.json"
    cmd = [
        sys.executable,
        os.path.join(DEMO_DIR, 'generate_demo.py'),
        '--name', name,
        '--phone', phone or 'N/A',
        '--category', category or 'general',
        '--address', address or '',
        '--out', out_path,
        '--pdf',
        '--json',
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
    except subprocess.CalledProcessError as e:
        requests.post(f"{api}/sendMessage", json={"chat_id": chat_id, "message_thread_id": thread_id, "text": f"\u274c Demo failed:\n<code>{h(e.stderr)}</code>", "parse_mode": "HTML"}, timeout=10)
        return
    except Exception as e:
        requests.post(f"{api}/sendMessage", json={"chat_id": chat_id, "message_thread_id": thread_id, "text": f"\u274c Error: {h(str(e))}", "parse_mode": "HTML"}, timeout=10)
        return
    if not os.path.exists(out_path):
        requests.post(f"{api}/sendMessage", json={"chat_id": chat_id, "message_thread_id": thread_id, "text": "\u274c Demo file not created.", "parse_mode": "HTML"}, timeout=10)
        return

    # Read JSON metadata for enriched caption
    caption_html = (
        f"\u2705 <b>Demo Ready: {h(name)}</b>\n"
        f"\U0001F517 Open HTML in browser or share PDF with client"
    )

    # Send HTML file
    html_sent = False
    try:
        with open(out_path, 'rb') as f:
            doc_data = {"chat_id": chat_id, "caption": caption_html, "parse_mode": "HTML"}
            if thread_id:
                doc_data["message_thread_id"] = thread_id
            if reply_to:
                doc_data["reply_to_message_id"] = reply_to
            resp = requests.post(f"{api}/sendDocument", data=doc_data, files={"document": (f"demo_{slug}.html", f)}, timeout=30)
        html_sent = resp.json().get('ok', False)
    except Exception:
        pass

    # Send PDF file
    pdf_sent = False
    if os.path.exists(pdf_path):
        try:
            with open(pdf_path, 'rb') as f:
                doc_data = {"chat_id": chat_id, "caption": "\U0001F4C4 <b>PDF version</b> \u2014 ready to share with client", "parse_mode": "HTML"}
                if thread_id:
                    doc_data["message_thread_id"] = thread_id
                if reply_to:
                    doc_data["reply_to_message_id"] = reply_to
                resp = requests.post(f"{api}/sendDocument", data=doc_data, files={"document": (f"demo_{slug}.pdf", f)}, timeout=30)
            pdf_sent = resp.json().get('ok', False)
        except Exception:
            pass

    if not html_sent and not pdf_sent:
        requests.post(f"{api}/sendMessage", json={"chat_id": chat_id, "message_thread_id": thread_id, "text": f"\u26a0\ufe0f Files at:\n<code>{out_path}</code>\n<code>{pdf_path}</code>", "parse_mode": "HTML"}, timeout=10)


def _find_lead_by_name(name, user_id=None, is_admin=False):
    """Find a lead by business_name. user_id given → only that user's CSV. None or is_admin=True → all CSVs (admin)."""
    name_lower = name.strip().lower()
    if USE_MONGO:
        from db import get_db
        if is_admin or user_id is None:
            q = {'business_name': {'$regex': f'^{name.strip()}$', '$options': 'i'}, 'deleted_at': None}
        else:
            q = {'business_name': {'$regex': f'^{name.strip()}$', '$options': 'i'}, 'saved_by_user_id': to_object_id(user_id), 'deleted_at': None}
        lead = mongo_db.get_db().leads.find_one(q) if mongo_db else None
        return mongo_db.serialize(lead) if lead else None
    paths = []
    if user_id is not None:
        paths = [user_csv_path(user_id)]
    else:
        paths = [CSV_PATH]
        users_dir = os.path.join(LEADS_DIR, 'users')
        if os.path.isdir(users_dir):
            for uid in os.listdir(users_dir):
                user_dir = os.path.join(users_dir, uid)
                if not os.path.isdir(user_dir): continue
                p = os.path.join(user_dir, 'leads.csv')
                if os.path.exists(p): paths.append(p)
    for p in paths:
        for row in read_csv_rows(p):
            bn = (row.get('business_name', '') or '').strip().lower()
            if name_lower == bn or bn.startswith(name_lower) or name_lower in bn:
                return row
    return None


# \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
#  F-COMMERCE LEAD HUNTER
# \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550


def _ensure_fcommerce_csv():
    os.makedirs(os.path.dirname(FCOMMERCE_CSV_PATH), exist_ok=True)
    if not os.path.exists(FCOMMERCE_CSV_PATH):
        with open(FCOMMERCE_CSV_PATH, 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(FCOMMERCE_COLUMNS)


def _fcommerce_is_recent_7days(date_str):
    if not date_str:
        return False
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        return (datetime.now() - dt).days <= 7
    except ValueError:
        pass
    t = str(date_str).lower()
    if 'just now' in t or 'minute' in t or 'hour' in t:
        return True
    if 'day' in t:
        m = re.search(r'(\d+)', t)
        return m and int(m.group(1)) <= 7
    if 'today' in t or 'yesterday' in t:
        return True
    return False


def _score_fcommerce_lead(lead):
    s = 0
    hw = str(lead.get('has_website', '')).strip().lower()
    if hw == 'no':
        s += 4
    elif hw == 'weak':
        s += 2
    try:
        f = int(str(lead.get('followers_int', '0') or '0'))
    except (ValueError, TypeError):
        f = 0
    if f >= 50000:
        s += 3
    elif f >= 20000:
        s += 2
    if _fcommerce_is_recent_7days(lead.get('last_post_date', '')):
        s += 2
    om = str(lead.get('order_method', '')).strip()
    if om in ('Inbox', 'WhatsApp', 'Both'):
        s += 1
    return min(s, 10)


def _fcommerce_auto_flags(lead):
    flags = []
    hw = str(lead.get('has_website', '')).strip().lower()
    if hw == 'no':
        flags.append('No Website')
    elif hw == 'weak':
        flags.append('Weak Website')
    if hw in ('weak', 'no'):
        flags.append('E-commerce Upgrade')
    return '|'.join(flags) if flags else ''


def _send_fcommerce_telegram(lead):
    token = TELEGRAM_TOKEN
    if not token:
        return
    api = f"https://api.telegram.org/bot{token}"

    def hh(val):
        return html.escape(str(val) if val is not None else '')

    score = int(lead.get('qualification_score', 0))
    priority = lead.get('priority', '')
    star = "\U0001F525\U0001F525\U0001F525" if priority == 'HIGH' else ("\U0001F525\U0001F525" if priority == 'MEDIUM' else "\u2b50")
    priority_box = (
        "\n\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        f"<b>\U0001F525 HIGH PRIORITY \u2014 CONTACT NOW</b>\n"
        f"<code>{FCOMMERCE_SALES_PITCH}</code>\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501"
    ) if priority == 'HIGH' else ''

    message = f"""\U0001F6D2 <b>F-Commerce Lead</b>
\U0001F3E2 <b>{hh(lead.get('business_name', 'Unknown'))}</b>
\U0001F4CA Score: {score}/10 {star} | Priority: <b>{hh(priority)}</b>
\U0001F4C2 Product: {hh(lead.get('product_categories', '-'))}
\U0001F465 Followers: {hh(lead.get('followers_int', '-'))}
\U0001F310 Has Website: {hh(lead.get('has_website', '-'))}
\U0001F4E6 Order Method: {hh(lead.get('order_method', '-'))}
\U0001F50D Source: {hh(lead.get('discovery_source', '-'))}
\U0001F4CD Address: {hh(lead.get('address', '-'))}
\U0001F4DE Phone: {hh(lead.get('phone', 'Not found'))}
\U0001F4E7 Email: {hh(lead.get('email', 'Not found'))}
\U0001F3F7\ufe0f Opportunities: {hh(lead.get('opportunity_flags', '-'))}
\U0001F4DD Notes: {hh(lead.get('notes', ''))}
\U0001F517 {hh(lead.get('page_url', ''))}{priority_box}"""

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "message_thread_id": TELEGRAM_THREAD_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(f"{api}/sendMessage", json=payload, timeout=10)
        if resp.json().get('ok'):
            set_last_lead_url(lead.get('page_url', ''))
            print(f"  F-Commerce Telegram notified: {lead.get('business_name')}", flush=True)
            return resp.json()['result'].get('message_id')
    except Exception as e:
        print(f"  F-Commerce Telegram failed: {e}", flush=True)
    return None


def _save_fcommerce_lead(data):
    page_url = str(data.get('page_url', '')).strip()
    if not page_url:
        return False, 'page_url is required', {}

    _ensure_fcommerce_csv()
    rows = []
    found = False
    if os.path.exists(FCOMMERCE_CSV_PATH):
        with open(FCOMMERCE_CSV_PATH, 'r') as f:
            reader = csv.DictReader(f)
            for row in reader:
                for col in FCOMMERCE_COLUMNS:
                    if col not in row:
                        row[col] = ''
                if row.get('page_url', '').strip() == page_url:
                    found = True
                rows.append(row)

    if found:
        return False, 'duplicate', {}

    lead = {col: '' for col in FCOMMERCE_COLUMNS}
    lead['date'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    lead['source'] = 'fcommerce'
    lead['status'] = 'new'
    lead['created_at'] = datetime.now().isoformat()

    for key in FCOMMERCE_COLUMNS:
        if key in data and data[key] not in (None, ''):
            lead[key] = str(data[key])

    score = _score_fcommerce_lead(lead)
    lead['qualification_score'] = str(score)

    if score >= 9:
        lead['priority'] = 'HIGH'
    elif score >= 6:
        lead['priority'] = 'MEDIUM'
    else:
        return False, f'score_too_low ({score}/10 \u2014 below threshold)', lead

    if not lead.get('opportunity_flags', '').strip():
        lead['opportunity_flags'] = _fcommerce_auto_flags(lead)

    rows.append(lead)

    with open(FCOMMERCE_CSV_PATH, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=FCOMMERCE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"F-COMMERCE SAVED: {lead['business_name']} | Score: {score}/10 | Priority: {lead['priority']}", flush=True)
    _send_fcommerce_telegram(lead)
    return True, f'saved (score={score}, priority={lead["priority"]})', lead


def _read_fcommerce_leads(filters=None):
    if not os.path.exists(FCOMMERCE_CSV_PATH):
        return []
    with open(FCOMMERCE_CSV_PATH, 'r') as f:
        reader = csv.DictReader(f)
        leads = [row for row in reader]

    if not filters:
        # Append sales pitch to HIGH priority leads in output
        for lead in leads:
            if lead.get('priority') == 'HIGH':
                existing = lead.get('notes', '') or ''
                if 'PITCH:' not in existing:
                    lead['notes'] = (existing + '\n' + FCOMMERCE_SALES_PITCH).strip()
        return leads

    filtered = []
    for lead in leads:
        match = True
        if 'priority' in filters and filters['priority']:
            if lead.get('priority', '').strip().upper() != filters['priority'].strip().upper():
                match = False
        if 'source' in filters and filters['source']:
            if lead.get('discovery_source', '').strip().lower() != filters['source'].strip().lower():
                match = False
        if 'category' in filters and filters['category']:
            cats = (lead.get('product_categories', '') or '').lower()
            if filters['category'].strip().lower() not in cats:
                match = False
        if match:
            if lead.get('priority') == 'HIGH':
                existing = lead.get('notes', '') or ''
                if 'PITCH:' not in existing:
                    lead['notes'] = (existing + '\n' + FCOMMERCE_SALES_PITCH).strip()
            filtered.append(lead)
    return filtered


def _delete_fcommerce_lead(page_url):
    if not os.path.exists(FCOMMERCE_CSV_PATH):
        return False, 'No F-Commerce leads found'
    rows = []
    found = False
    with open(FCOMMERCE_CSV_PATH, 'r') as f:
        reader = csv.DictReader(f)
        for row in reader:
            for col in FCOMMERCE_COLUMNS:
                if col not in row:
                    row[col] = ''
            if row.get('page_url', '').strip() == page_url:
                found = True
            else:
                rows.append(row)
    if not found:
        return False, 'F-Commerce lead not found'
    with open(FCOMMERCE_CSV_PATH, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=FCOMMERCE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return True, 'deleted'


def _fcommerce_stats():
    stats = {
        'total': 0,
        'by_priority': {'HIGH': 0, 'MEDIUM': 0},
        'by_source': {},
        'by_product_category': {},
    }
    if not os.path.exists(FCOMMERCE_CSV_PATH):
        return stats
    with open(FCOMMERCE_CSV_PATH, 'r') as f:
        reader = csv.DictReader(f)
        for lead in reader:
            stats['total'] += 1
            p = lead.get('priority', '')
            if p in stats['by_priority']:
                stats['by_priority'][p] += 1
            ds = lead.get('discovery_source', '') or 'Unknown'
            stats['by_source'][ds] = stats['by_source'].get(ds, 0) + 1
            for cat in (lead.get('product_categories', '') or '').split('|'):
                cat = cat.strip()
                if cat:
                    stats['by_product_category'][cat] = stats['by_product_category'].get(cat, 0) + 1
    return stats


# \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

_PLAYWRIGHT_LOCAL = threading.local()


def _get_browser():
    """Get the Playwright browser for the current thread.
    Playwright's sync API is bound to the thread that started it
    (greenlet issue), so each thread needs its own browser instance.
    ThreadingHTTPServer reuses threads from a pool, so we get
    one browser per worker thread.
    """
    browser = getattr(_PLAYWRIGHT_LOCAL, 'browser', None)
    if browser is None:
        from playwright.sync_api import sync_playwright
        instance = sync_playwright().start()
        browser = instance.chromium.launch(
            headless=True,
            args=['--disable-blink-features=AutomationControlled']
        )
        _PLAYWRIGHT_LOCAL.instance = instance
        _PLAYWRIGHT_LOCAL.browser = browser
        print('[playwright] Browser launched on thread', threading.get_ident(), flush=True)
    return browser


def _new_page():
    """Create a new browser context + page from the shared browser."""
    browser = _get_browser()
    ctx = browser.new_context(
        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
        viewport={'width': 1920, 'height': 1080},
        locale='en_US',
    )
    ctx.add_init_script(_stealth_init_script())
    _apply_fb_cookies(ctx)
    return ctx, ctx.new_page()


_FB_COOKIES_CACHE = None


def _load_fb_cookies():
    """Load FB cookies. Tries local file first, then Mongo (Render disk is ephemeral)."""
    global _FB_COOKIES_CACHE
    if _FB_COOKIES_CACHE is not None and _FB_COOKIES_CACHE is not False:
        return _FB_COOKIES_CACHE if _FB_COOKIES_CACHE else None

    def _parse_cookies(raw):
        out = []
        for c in raw:
            pc = {
                'name': c.get('name'),
                'value': c.get('value', ''),
                'domain': c.get('domain', '.facebook.com'),
                'path': c.get('path', '/'),
            }
            exp = c.get('expirationDate')
            if exp:
                pc['expires'] = exp
            if c.get('httpOnly'):
                pc['httpOnly'] = True
            if c.get('secure'):
                pc['secure'] = True
            ss = (c.get('sameSite') or '').lower()
            if ss == 'lax':
                pc['sameSite'] = 'Lax'
            elif ss == 'no_restriction':
                pc['sameSite'] = 'None'
            elif ss == 'strict':
                pc['sameSite'] = 'Strict'
            out.append(pc)
        return out

    # 1) Try local file
    cookies_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fb_cookies.json')
    if os.path.exists(cookies_path):
        try:
            with open(cookies_path, 'r') as f:
                raw = json.load(f)
            parsed = _parse_cookies(raw)
            _FB_COOKIES_CACHE = parsed
            print(f"[cookies] loaded {len(parsed)} FB cookies from disk", flush=True)
            return parsed
        except Exception as e:
            print(f"[cookies] local load failed: {e}", flush=True)

    # 2) Fallback to Mongo (handles Render ephemeral disk)
    if USE_MONGO and _mongo_alive():
        try:
            db = mongo_db.get_db()
            doc = db.kv_store.find_one({'_id': 'fb_cookies'})
            if doc and doc.get('value'):
                parsed = _parse_cookies(doc['value'])
                # Also restore local file so subsequent reads are fast
                try:
                    with open(cookies_path, 'w') as f:
                        json.dump(doc['value'], f)
                except Exception:
                    pass
                _FB_COOKIES_CACHE = parsed
                print(f"[cookies] restored {len(parsed)} FB cookies from Mongo", flush=True)
                return parsed
        except Exception as e:
            print(f"[cookies] mongo load failed: {e}", flush=True)

    _FB_COOKIES_CACHE = False
    return None


def _stealth_init_script():
    """JS that runs before any page load to hide Playwright automation signals from Facebook."""
    return '''() => {
        Object.defineProperty(navigator, 'webdriver', { get: () => false });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
        window.chrome = { runtime: {} };
        const origQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (params) => (
            params.name === 'notifications'
                ? Promise.resolve({ state: Notification.permission })
                : origQuery(params)
        );
    }'''




def _apply_fb_cookies(ctx):
    """Apply loaded FB cookies to a Playwright context (best-effort)."""
    cookies = _load_fb_cookies()
    if not cookies:
        return
    try:
        ctx.add_cookies(cookies)
    except Exception as e:
        print(f"[cookies] add failed: {e}", flush=True)



# \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
# Apify Facebook Pages Scraper \u2014 primary extractor (uses FB-internal access)
# \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

APIFY_API_KEY = os.environ.get('APIFY_API_KEY', '')
APIFY_ACTOR_ID = 'apify~facebook-pages-scraper'
APIFY_BASE = 'https://api.apify.com/v2'


def _extract_via_apify(fb_url, timeout=300):
    """Call Apify Facebook Pages Scraper. Returns dict matching _extract_facebook_page shape or None on failure."""
    if not APIFY_API_KEY:
        print('[apify] APIFY_API_KEY not set \u2014 skipping', flush=True)
        return None
    try:
        headers = {'Authorization': f'Bearer {APIFY_API_KEY}', 'Content-Type': 'application/json'}
        # Normalize URL to canonical FB page form
        norm = fb_url.replace('m.facebook.com', 'www.facebook.com').rstrip('/').split('?')[0].split('#')[0]
        # Start the run
        payload = {'startUrls': [{'url': norm}], 'maxPagesPerQuery': 1}
        resp = requests.post(f'{APIFY_BASE}/acts/{APIFY_ACTOR_ID}/runs', headers=headers, json=payload, timeout=30)
        data = resp.json()
        run_id = data.get('data', {}).get('id')
        if not run_id:
            print(f'[apify] start failed: {data.get("error", {})}', flush=True)
            return None
        # Poll for completion
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = requests.get(f'{APIFY_BASE}/actor-runs/{run_id}', headers=headers, timeout=20)
            status = r.json().get('data', {}).get('status', 'UNKNOWN')
            if status == 'SUCCEEDED':
                break
            if status in ('FAILED', 'TIMED-OUT', 'ABORTED'):
                print(f'[apify] run ended: {status}', flush=True)
                return None
            time.sleep(2)
        else:
            print('[apify] timeout', flush=True)
            return None
        # Get results
        r = requests.get(f'{APIFY_BASE}/actor-runs/{run_id}/dataset/items', headers=headers, timeout=20)
        items = r.json()
        if not items:
            return None
        item = items[0]
        # Map Apify fields to our shape
        name = (item.get('title') or item.get('name') or '').strip()
        # Strip "Verified account" suffix and trailing whitespace
        name = re.sub(r'\s*[\u00a0\s]Verified\s*(?:account|page)?\s*$', '', name, flags=re.I).strip()
        # Strip trailing "| City" pipe-suffix (e.g. "Diamond World DNM | Dhaka" \u2014 keep the brand part)
        # Actually keep it as-is; user might want the location info too
        phone = (item.get('phone') or '').strip()
        email = (item.get('email') or '').strip()
        website = (item.get('website') or '').strip()
        address = (item.get('address') or '').strip()
        categories = item.get('categories') or []
        category = categories[0] if categories else (item.get('category') or '').strip()
        followers = item.get('likes') or item.get('followers') or ''
        page_url = item.get('pageUrl') or item.get('facebookUrl') or norm
        # Normalize phone to +880XXXXXXXXX format (strip spaces, dashes, parens)
        if phone:
            p_clean = re.sub(r'[\s\-\(\)\.]', '', phone)
            if re.match(r'^01[3-9]\d{8}$', p_clean):
                phone = '+880' + p_clean[1:]
            elif re.match(r'^\+?8801[3-9]\d{8}$', p_clean):
                phone = '+' + p_clean.lstrip('+')
            elif re.match(r'^\+880[1-9]\d{8,9}$', p_clean):
                phone = p_clean
        # Normalize email to lowercase
        if email: email = email.lower().strip()
        # Clean up category \u2014 skip generic "Page" if there's a more specific one
        if category and category.lower().strip() == 'page' and categories and len(categories) > 1:
            for c in categories:
                if c and c.lower().strip() != 'page':
                    category = c
                    break
        return {
            'url': page_url or fb_url,
            'business_name': name,
            'category': category,
            'followers': str(followers) if followers else '',
            'email': email,
            'phone': phone,
            'website': website,
            'has_website': bool(website),
            'address': address,
            'last_post_date': '',
            'qualification_score': 5,
        }
    except Exception as e:
        print(f'[apify] error: {e}', flush=True)
        return None



def _extract_fb_json_data(html):
    """Parse Facebook page HTML for JSON-embedded business data (phone, email, website, address).
    Only uses narrow, targeted patterns \u2014 avoids broad key searches that pick up random data."""
    out = {}
    # Normalize escaped JSON slashes for matching
    norm_html = html.replace('\\/', '/').replace('\\u0040', '@')
    # Phone: scan for any WhatsApp send URL (api.whatsapp.com/send?phone=NUMBER) \u2014 FB embeds real business phone here
    for wa in re.finditer(r'api\.whatsapp\.com/send\?phone=(\d+)', norm_html):
        num = wa.group(1)
        if num.startswith('880') and len(num) >= 13:
            n = '+' + num
            # Validate BD mobile
            stripped = num.lstrip('880')
            if re.match(r'^1[3-9]\d{8}$', stripped):
                out['phone'] = n
                break
    # Phone that appears in the same JSON block as the email \u2014 likely the real business phone
    if not out.get('phone') and out.get('email'):
        # Email in HTML might use \u0040 instead of @ \u2014 try both forms
        em_pos = norm_html.find('"' + out['email'] + '"')
        if em_pos < 0:
            esc_email = out['email'].replace('@', '\\u0040')
            em_pos = norm_html.find('"' + esc_email + '"')
        if em_pos > 0:
            window = norm_html[max(0, em_pos - 3000):em_pos + 3000]
            clean = re.sub(r'[\s\-\(\)\.]', '', window)
            for m in re.finditer(r'(?:01[3-9]\d{8}|\+?8801[3-9]\d{8})', clean):
                n = m.group(0)
                if n.startswith('01') and len(n) == 11: n = '+880' + n[1:]
                elif n.startswith('880') and not n.startswith('+'): n = '+' + n
                if re.match(r'^\+?8801[3-9]\d{8}$', n):
                    out['phone'] = n
                    break
    # REMOVED frequency-based phone fallback \u2014 was returning wrong phones from FB internal data
    # REMOVED raw-HTML phone scan \u2014 was picking random 11-digit sequences from FB's internal SVG/CSS data
    # Look for email in JSON context (reliable \u2014 email addresses are specific enough to avoid false positives)
    em = re.search(r'"(?:email|email_address|contact_email)"\s*:\s*"([^"]+@[^"]+\.[a-zA-Z]{2,})"', norm_html)
    if em:
        e = em.group(1).replace('\\/', '/').lower()
        if not any(x in e for x in ['facebook', 'fb.com', 'sentry', 'example', 'noreply']):
            out['email'] = e
    if not out.get('email'):
        em2 = re.findall(r'"([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})"', norm_html)
        for e in em2:
            el = e.lower()
            if not any(x in el for x in ['facebook', 'fb.com', 'sentry', 'example', 'noreply']):
                out['email'] = el
                break
    # Look for website in JSON context (specific keys)
    site_excl = ['facebook.com', 'fb.com', 'instagram.com', 'instagram', 'fbcdn', 'maps.google.com', 'google.com/maps', 'youtube.com', 'twitter.com', 'x.com', 'w3.org', 'schema.org', 'dms.net', 'messenger.com', 'm.me', 'mng.com', 'doubleclick.net', 'googleadservices.com', 'googlesyndication.com', 'msn.com', 'live.com', 'bing.com']
    # Hard media/news blocklist \u2014 these are NEVER valid business websites
    media_block = ['msn.com', 'yahoo.com', 'cnn.com', 'bbc.com', 'bbc.co.uk', 'nytimes.com', 'washingtonpost.com', 'foxnews.com', 'nbcnews.com', 'cbsnews.com', 'abcnews.go.com', 'reuters.com', 'apnews.com', 'theguardian.com', 'huffpost.com', 'buzzfeed.com', 'dailymail.co.uk', 'nypost.com', 'usatoday.com', 'forbes.com', 'businessinsider.com', 'techcrunch.com', 'theverge.com', 'engadget.com', 'wired.com', 'mashable.com', 'cnet.com', 'zdnet.com', 'news.google.com', 'news.yahoo.com', 'apple.com', 'microsoft.com', 'google.com', 'support.google', 'policies.google', 'play.google.com', 'developers.facebook', 'about.meta']
    # First try keys that always have protocol \u2014 narrow keys only (link/url are too noisy)
    ws = re.findall(r'"(?:website|website_url|external_url|site_url|vanity_url|display_url)"\s*:\s*"(https?://[^"]+)"', norm_html)
    for u in ws:
        u = u.replace('\\/', '/').lower()
        if not any(e in u for e in site_excl) and not any(m in u for m in media_block) and len(u) < 100:
            out['website'] = u
            break
    # Try page_url separately \u2014 only accept if it looks like the page's own domain (not news/media)
    if not out.get('website'):
        page_urls = re.findall(r'"page_url"\s*:\s*"(https?://[^"]+)"', norm_html)
        for u in page_urls:
            u = u.replace('\\/', '/').lower()
            if not any(e in u for e in site_excl) and not any(m in u for m in media_block) and len(u) < 100:
                if not any(noise in u for noise in ['/article/', '/news/', '/story/', '/post/', '/blog/', '/video/', '/watch/', '/wiki/']):
                    out['website'] = u
                    break
    # Try protocol-less website values (drop page_url from this list \u2014 too noisy)
    if not out.get('website'):
        ws2 = re.findall(r'"(?:website|website_url|external_url|site_url|vanity_url|display_url)"\s*:\s*"((?:[a-zA-Z0-9\-]+\.)+(?:com|bd|net|org|shop|store|app)(?:/[^"]*)?)"', norm_html)
        for u in ws2:
            u = u.replace('\\/', '/').lower()
            if not any(e in u for e in site_excl) and not any(m in u for m in media_block) and len(u) < 80:
                out['website'] = 'https://' + u
                break

    # Look for address in JSON context
    addr = re.search(r'"(?:address|location|street_address|full_address|display_address)"\s*:\s*"([^"]{10,200})"', norm_html)
    if addr:
        a = addr.group(1).replace('\\/', '/').replace('\\n', ', ').replace('\\u00e0', '\u00e0')
        out['address'] = a
    # Look for category in JSON context
    cat = re.search(r'"(?:category|page_category|category_name)"\s*:\s*"([^"]{2,80})"', norm_html)
    if cat: out['category'] = cat.group(1)
    return out


def _extract_facebook_page(fb_url):
    result = {
        'url': fb_url,
        'business_name': '', 'category': '', 'followers': '',
        'email': '', 'phone': '', 'website': '', 'has_website': False,
        'address': '', 'last_post_date': '', 'qualification_score': 5,
    }
    ctx, page = _new_page()
    try:
        page.goto(fb_url, timeout=15000, wait_until='domcontentloaded')

        try:
            page.wait_for_selector('[data-pagelet], time, abbr, [role="main"]', timeout=5000)
        except Exception:
            pass

        try:
            ld_raw = page.evaluate('''() => {
              var out = {};
              var scripts = document.querySelectorAll('script[type="application/ld+json"]');
              for (var si = 0; si < scripts.length; si++) {
                try {
                  var d = JSON.parse(scripts[si].textContent);
                  if (d.name && !out.name) out.name = d.name;
                  if (d.description && !out.description) out.description = d.description;
                  if (d.telephone && !out.telephone) out.telephone = d.telephone;
                  if (d.email && !out.email) out.email = d.email;
                  if (d.url && !out.url) out.url = d.url;
                  if (d.address) {
                    var a = d.address;
                    if (typeof a === 'object') {
                      var parts = [];
                      if (a.streetAddress) parts.push(a.streetAddress);
                      if (a.addressLocality) parts.push(a.addressLocality);
                      if (a.addressRegion) parts.push(a.addressRegion);
                      if (a.postalCode) parts.push(a.postalCode);
                      if (a.addressCountry) parts.push(a.addressCountry);
                      if (parts.length) out.address = parts.join(', ');
                    }
                  }
                  if (d.sameAs && Array.isArray(d.sameAs)) {
                    for (var si2 = 0; si2 < d.sameAs.length; si2++) {
                      var u = d.sameAs[si2];
                      if (/^(https?:\/\/)?(?!.*facebook)/i.test(u) && !out.website) out.website = u;
                    }
                  }
                } catch(e) {}
              }
              return JSON.stringify(out);
            }''')
            ld_data = json.loads(ld_raw)
            if ld_data.get('name'): result['business_name'] = ld_data['name']
            if ld_data.get('telephone'): result['phone'] = ld_data['telephone']
            if ld_data.get('email'): result['email'] = ld_data['email']
            if ld_data.get('website'): result['website'] = ld_data['website']; result['has_website'] = True
            if ld_data.get('address'): result['address'] = ld_data['address']
        except Exception:
            pass

        page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
        page.wait_for_timeout(2000)
        page.evaluate('window.scrollTo(0, Math.ceil(document.body.scrollHeight/2))')
        page.wait_for_timeout(1500)
        page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
        page.wait_for_timeout(1500)
        page.evaluate('window.scrollTo(0, 0)')
        page.wait_for_timeout(1500)
        page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
        page.wait_for_timeout(1500)
        page.evaluate('window.scrollTo(0, 0)')
        page.wait_for_timeout(1500)

        extract_js = '''
        (function() {
          var d = {url: window.location.href.split('?')[0].replace(/\\/+$/, '')};
          var body = document.body ? document.body.innerText || '' : '';
          var ftEl = document.createElement('div');
          ftEl.appendChild(document.body.cloneNode(true));
          var ftScripts = ftEl.querySelectorAll('script,style,svg');
          for (var fi = 0; fi < ftScripts.length; fi++) ftScripts[fi].remove();
          var fullText = ftEl.textContent || '';

          var h = document.querySelector('[data-pagelet="ProfileHeader"],[data-pagelet="CommercialProfile"],header');
          if (h) { var el = h.querySelector('h1,h2,strong'); if (el) d.business_name = el.innerText.trim(); }
          if (!d.business_name) { var og = document.querySelector('meta[property="og:title"]'); if (og) d.business_name = (og.getAttribute('content') || '').trim(); }
          if (!d.business_name) { var h1 = document.querySelector('h1'); if (h1) { var ht = h1.innerText.replace(/\u00a0/g, ' ').replace(/\s+Verified\s*(?:account|page)?\s*$/i, '').replace(/\s+/g, ' ').trim(); if (ht && ht.length > 1) d.business_name = ht; } }
          if (!d.business_name) { var t = document.title.replace(/ \\| Facebook/, '').replace(/ - Facebook/, '').trim(); if (t && !/^search/i.test(t)) d.business_name = t; }

          var cats = ['Beauty Salon','Boutique','Clothing','Store','Shop','Restaurant','Cafe','Bakery','Jewelry','Skincare','Cosmetics','Fashion','Grocery','Pharmacy','Clinic','Fitness','Gym','Salon','Spa','Tailor','Studio'];
          for (var i = 0; i < cats.length; i++) { if (new RegExp('\\\\b' + cats[i] + '\\\\b', 'i').test(body)) { d.category = cats[i]; break; } }
          if (!d.category) { var des = document.querySelector('meta[property="og:description"],meta[name="description"]'); if (des) { var dc = des.getAttribute('content') || ''; for (var i = 0; i < cats.length; i++) { if (new RegExp('\\\\b' + cats[i] + '\\\\b', 'i').test(dc)) { d.category = cats[i]; break; } } } }
          if (!d.category) { for (var ci = 0; ci < cats.length; ci++) { if (new RegExp('\\\\b' + cats[ci] + '\\\\b', 'i').test(fullText)) { d.category = cats[ci]; break; } } }

          var fm = body.match(/([\\d,.]+[KkMmBb]?)\\s*(followers|likes|people follow|\u099c\u09a8 \u09ab\u09b2\u09cb\u09af\u09bc\u09be\u09b0|follower)/i);
          if (!fm) fm = body.match(/([\\d,.]+[KkMmBb]?)\\s*followers?\\s*[\\u2022\\/\\|\\-]\\s*(?:\\d+\\s*)?following/i);
          if (!fm) fm = body.match(/([\\d,.]+[KkMmBb]?)\\s*(?:\\w+\\s+)?(?:followers?|likes?)/i);
          if (!fm) { var fl = body.match(/(\\d[\\d,]*)\\s*(?:people|person)\\s+(?:follow|like)/i); if (fl) fm = fl; }
          if (!fm) { var ogd = (document.querySelector('meta[property="og:description"],meta[name="description"]') || {}).content || ''; var ofm = ogd.match(/([\\d,.]+[KkMmBb]?)\\s*(likes|followers)/i); if (ofm) fm = ofm; }
          if (!fm) { var ftm = fullText.match(/([\\d,.]+[KkMmBb]?)\\s*(followers|likes|people follow|\u099c\u09a8 \u09ab\u09b2\u09cb\u09af\u09bc\u09be\u09b0|follower)/i); if (ftm) fm = ftm; }
          if (!fm) { var ftm = fullText.match(/([\\d,.]+[KkMmBb]?)\\s*followers?\\s*[\\u2022\\/\\|\\-]\\s*(?:\\d+\\s*)?following/i); if (ftm) fm = ftm; }
          if (!fm) { var ftm = fullText.match(/([\\d,.]+[KkMmBb]?)\\s*(?:\\w+\\s+)?(?:followers?|likes?)/i); if (ftm) fm = ftm; }
          if (fm) d.followers = fm[1];

          var emailExcl = ['facebook.com', 'fb.com', 'sentry.io', 'example.com', '.png', '.jpg', '.svg', '.gif', 'w3.org', 'schema.org', 'google.com', 'googleapis.com', 'play.google', 'support.google', 'policies.google', 'developers.facebook', 'about.meta', 'meta.com', 'meta.ai'];
          var emailRe = /[a-zA-Z0-9._%+\\-]+@[a-zA-Z0-9.\\-]+\\.[a-zA-Z]{2,}/g;
          var emailResults = [];
          var emailSeen = {};
          function addEmail(e) {
            var k = e.toLowerCase().trim();
            if (k && !emailSeen[k] && !emailExcl.some(function(x) { return k.indexOf(x) > -1; })) {
              emailSeen[k] = true; emailResults.push(k);
            }
          }
          var mailLinks = document.querySelectorAll('a[href^="mailto:"]');
          for (var mi = 0; mi < mailLinks.length; mi++) {
            var raw = mailLinks[mi].getAttribute('href').replace('mailto:', '').split('?')[0].trim();
            if (raw) addEmail(raw);
          }
          var contactSels = document.querySelectorAll('[data-pagelet="ProfileCards"],[data-pagelet="PageHeader"],[data-pagelet="ProfileSection"],[role="main"],[aria-label*="about" i],[aria-label*="contact" i]');
          for (var ci = 0; ci < contactSels.length; ci++) {
            var ct = contactSels[ci].textContent || '';
            var m = ct.match(emailRe) || [];
            for (var cj = 0; cj < m.length; cj++) addEmail(m[cj]);
          }
          var jsonScripts = document.querySelectorAll('script[type="application/json"]');
          for (var si = 0; si < jsonScripts.length; si++) {
            var raw = jsonScripts[si].textContent || '';
            var m = raw.match(emailRe) || [];
            for (var sj = 0; sj < m.length; sj++) addEmail(m[sj]);
          }
          if (emailResults.length === 0) {
            try {
              var allScripts = document.querySelectorAll('script');
              for (var sk = 0; sk < allScripts.length; sk++) {
                var skText = allScripts[sk].textContent || '';
                var skM = skText.match(emailRe) || [];
                for (var skj = 0; skj < skM.length; skj++) addEmail(skM[skj]);
              }
            } catch(e) {}
          }
          if (emailResults.length === 0) {
            var metaDescs = document.querySelectorAll('meta[property="og:description"],meta[name="description"]');
            for (var mi = 0; mi < metaDescs.length; mi++) {
              var mc = metaDescs[mi].getAttribute('content') || '';
              var mem = mc.match(emailRe) || [];
              for (var mj = 0; mj < mem.length; mj++) addEmail(mem[mj]);
            }
          }
          if (emailResults.length === 0) {
            try {
              var m = fullText.match(emailRe) || [];
              for (var fi = 0; fi < m.length; fi++) addEmail(m[fi]);
            } catch(e) {}
          }
          if (emailResults.length > 0) d.email = emailResults[0];

          function looksReal(s) {
            if (/^0{2,}/.test(s)) return false;
            if (/^(\\d)\\1+$/.test(s)) return false;
            // Reject obvious fake patterns: sequential asc/desc
            if (/^01234567|^12345678|^98765432|^87654321/.test(s)) return false;
            return true;
          }
          var phoneResults = [];
          var phoneSeen = {};
          function addPhone(p) {
            var n = p.replace(/[\\s\\-\\(\\)\\.]/g, '');
            if (!n) return;
            if (n.indexOf('01') === 0 && n.length === 11) n = '+880' + n.slice(1);
            else if (n.indexOf('880') === 0 && n.length === 13) n = '+' + n;
            if (phoneSeen[n]) return;
            var np = n.replace(/^\\+/, '');
            if (np.length < 10) return;
            if (/^8801[3-9]\\d{8}$/.test(np) && looksReal(np.slice(3))) {
              phoneSeen[n] = true; phoneResults.push(n);
            }
          }
          var telLinks = document.querySelectorAll('a[href^="tel:"]');
          for (var ti = 0; ti < telLinks.length; ti++) {
            var raw = telLinks[ti].getAttribute('href').replace('tel:', '').split(/[;,#]/)[0].trim();
            if (raw) addPhone(raw);
          }
          var contactSels2 = document.querySelectorAll('[data-pagelet="ProfileCards"],[data-pagelet="PageHeader"],[role="main"],[aria-label*="about" i]');
          for (var ci = 0; ci < contactSels2.length; ci++) {
            var ct = contactSels2[ci].textContent || '';
            var clean = ct.replace(/[\\s\\-\\(\\)\\.]/g, '');
            var m = clean.match(/(?:01[3-9]\\d{8}|\\+?8801[3-9]\\d{8})/g) || [];
            for (var cj = 0; cj < m.length; cj++) addPhone(m[cj]);
          }
          if (phoneResults.length === 0) {
            var cleanFt = fullText.replace(/[\\s\\-\\(\\)\\.]/g, '');
            var m = cleanFt.match(/(?:01[3-9]\\d{8}|\\+?8801[3-9]\\d{8})/g) || [];
            for (var fi = 0; fi < m.length; fi++) {
              var n = m[fi];
              if (n.indexOf('01') === 0 && n.length === 11) n = '+880' + n.slice(1);
              var np = n.replace(/^\\+/, '');
              if (/^8801[3-9]\\d{8}$/.test(np) && looksReal(np.slice(3))) {
                if (!phoneSeen[n]) { phoneSeen[n] = true; phoneResults.push(n); }
                break;
              }
            }
          }
          if (phoneResults.length > 0) d.phone = phoneResults.join(', ');

          var siteExcl = ['facebook.com','fb.com','fbcdn','instagram','twitter','youtube','whatsapp','wa.me','messenger','google','gmail','maps.google.com','google.com/maps','dms.net','m.me','mng.com','doubleclick.net','googlesyndication.com','googleadservices.com','msn.com','live.com','bing.com','yahoo.com','cnn.com','bbc.com','nypost.com','apple.com','microsoft.com','support.google','policies.google','play.google.com','developers.facebook','about.meta','meta.com','www.meta.com','meta.ai','www.meta.ai','threads.com','www.threads.com','instagram.com','news.'];
          function isExcluded(url) {
            try {
              var u = new URL(url);
              return siteExcl.some(function(e) { return u.hostname.indexOf(e) > -1; });
            } catch(e) { return true; }
          }
          var profileCards = document.querySelectorAll('[data-pagelet="ProfileCards"] a[href]');
          for (var pi = 0; pi < profileCards.length; pi++) {
            var hf = profileCards[pi].href;
            if (hf && hf.indexOf('http') === 0 && !isExcluded(hf)) {
              try { var u = new URL(hf); d.website = u.origin + u.pathname; d.has_website = true; } catch(e) {}
              if (d.website) break;
            }
          }
          if (!d.website) {
            var scopedLinks = document.querySelectorAll('[data-pagelet="ProfileCards"] a[href], [data-pagelet="PageHeader"] a[href], [aria-label*="website" i] a[href], [aria-label*="Website" i]');
            for (var li = 0; li < scopedLinks.length; li++) {
              var hf = scopedLinks[li].href || '';
              if (hf && hf.indexOf('http') === 0 && !isExcluded(hf)) {
                try { var u = new URL(hf); d.website = u.origin + u.pathname; d.has_website = true; break; } catch(e) {}
              }
            }
          }
          if (!d.website) {
            var fbLinks = document.querySelectorAll('a[href*="l.facebook.com/l.php?u="]');
            for (var li = 0; li < fbLinks.length; li++) {
              var m = fbLinks[li].href.match(/[?&]u=([^&]+)/);
              if (m) { try { var u = decodeURIComponent(m[1]); var p = new URL(u); if (!isExcluded(p.href)) { d.website = p.origin + p.pathname; d.has_website = true; break; } } catch(e) {} }
            }
          }
          if (!d.website) {
            var jsonScripts = document.querySelectorAll('script[type="application/json"]');
            for (var si = 0; si < jsonScripts.length; si++) {
              var raw = jsonScripts[si].textContent || '';
              var m = raw.match(/"website"\\s*:\\s*"([^"]+)"/);
              if (m && m[1].indexOf('http') === 0 && !isExcluded(m[1])) { d.website = m[1]; d.has_website = true; break; }
            }
          }

          function splitSegments(s) {
            return (s || '').split(/[\u00b7\u2022|;]/).map(function(x) { return x.trim(); }).filter(function(x) { return x.length > 2; });
          }
          var bodySegs = splitSegments(body);
          var ftSegs = splitSegments(fullText);
          var ogdEl = document.querySelector('meta[property="og:description"],meta[name="description"]');
          var ogd = ogdEl ? (ogdEl.getAttribute('content') || '') : '';
          var ogdSegs = splitSegments(ogd);
          var mapLinks = document.querySelectorAll('a[href*="maps.google.com"], a[href*="maps.app.goo.gl"], a[href*="google.com/maps"]');
          for (var mi = 0; mi < mapLinks.length; mi++) {
            var parent = mapLinks[mi].closest('div,[role="main"]') || mapLinks[mi].parentElement;
            if (!parent) continue;
            var parentText = (parent.textContent || '');
            for (var pi = 0; pi < splitSegments(parentText).length; pi++) {
              var seg = splitSegments(parentText)[pi];
              if (/(Road|House|Floor|Level|Lane|Street|Block|Sector|Building|Village)/i.test(seg) && seg.length < 200) {
                d.address = seg;
                break;
              }
            }
            if (d.address) break;
          }
          if (!d.address) {
            var addrPatterns = [
              /(?:Road|House|Floor|Level|Lane|Street|Block|Sector|Building|Village|Thana|Upazila).{3,120}?(?:Dhaka|Chattogram|Chittagong|Sylhet|Khulna|Rajshahi|Barisal)/i,
              /(?:Gulshan|Banani|Mirpur|Uttara|Dhanmondi|Mohammadpur|Motijheel|Khilgaon|Badda|Bashundhara|Farmgate|Shyamoli|Lalmatia|Malibagh|Rampura|Wari|Jatrabari).{3,80}?(?:Dhaka|Chattogram|Chittagong|Sylhet)/i,
              /(?:Panthapath|Kakrail|Shahbag|Kawran Bazar|Elephant Road|New Market|Azimpur|Green Road|Nikunja|Baridhara|Bonosree|Aftab Nagar).{3,60}?(?:Dhaka|Chattogram)/i,
            ];
            function scanSegs(segs, patterns) {
              for (var si2 = 0; si2 < segs.length; si2++) {
                var seg = segs[si2];
                for (var ai = 0; ai < patterns.length; ai++) {
                  var m = seg.match(patterns[ai]);
                  if (m) return m[0].trim();
                }
              }
              return null;
            }
            d.address = scanSegs(bodySegs, addrPatterns) || scanSegs(ftSegs, addrPatterns) || scanSegs(ogdSegs, addrPatterns);
          }
          if (!d.address) {
            var cityRe = /\\b(Dhaka|Chattogram|Chittagong|Sylhet|Khulna|Rajshahi|Barisal|Rangpur|Mymensingh|Comilla|Narayanganj|Gazipur)\\b/i;
            for (var si3 = 0; si3 < bodySegs.length && !d.address; si3++) { var m = bodySegs[si3].match(cityRe); if (m) d.address = m[0].trim(); }
            if (!d.address) for (var si4 = 0; si4 < ftSegs.length && !d.address; si4++) { var m2 = ftSegs[si4].match(cityRe); if (m2) d.address = m2[0].trim(); }
            if (!d.address) for (var si5 = 0; si5 < ogdSegs.length && !d.address; si5++) { var m3 = ogdSegs[si5].match(cityRe); if (m3) d.address = m3[0].trim(); }
          }

          var timeEls = document.querySelectorAll('time');
          for (var ti = 0; ti < timeEls.length; ti++) {
            var iso = timeEls[ti].getAttribute('datetime') || '';
            if (iso && /\\d{4}/.test(iso)) {
              var dt = new Date(iso);
              var now = new Date();
              var diffMs = now - dt;
              if (!isNaN(dt.getTime()) && diffMs > 0 && diffMs < 730 * 24 * 3600 * 1000) {
                var diffMin = Math.floor(diffMs / 60000);
                var diffHr = Math.floor(diffMin / 60);
                var diffDay = Math.floor(diffHr / 24);
                var diffWk = Math.floor(diffDay / 7);
                var diffMo = Math.floor(diffDay / 30);
                var diffYr = Math.floor(diffDay / 365);
                function ago(n, unit) { return n + ' ' + unit + (n === 1 ? '' : 's') + ' ago'; }
                if (diffYr >= 1) d.last_post_date = ago(diffYr, 'year');
                else if (diffMo >= 1) d.last_post_date = ago(diffMo, 'month');
                else if (diffWk >= 1) d.last_post_date = ago(diffWk, 'week');
                else if (diffDay >= 1) d.last_post_date = ago(diffDay, 'day');
                else if (diffHr >= 1) d.last_post_date = ago(diffHr, 'hour');
                else if (diffMin >= 1) d.last_post_date = ago(diffMin, 'minute');
                else d.last_post_date = 'Just now';
                break;
              }
              var visible = (timeEls[ti].textContent || '').trim();
              if (visible && /\\d/.test(visible)) { d.last_post_date = visible; break; }
            }
          }
          if (!d.last_post_date) {
            var utimeEls = document.querySelectorAll('[data-utime], [data-time], a[href*="/posts/"], a[href*="/permalink/"]');
            var bestPost = null;
            for (var ui = 0; ui < utimeEls.length; ui++) {
              var u = utimeEls[ui].getAttribute('data-utime') || utimeEls[ui].getAttribute('data-time') || '';
              if (u && /^\\d{10,13}$/.test(u)) {
                var ts = parseInt(u.length === 10 ? u + '000' : u);
                var dt2 = new Date(ts);
                if (!isNaN(dt2.getTime())) {
                  var diffMs2 = Date.now() - dt2.getTime();
                  if (diffMs2 > 0 && diffMs2 < 730 * 24 * 3600 * 1000) {
                    if (!bestPost || ts > bestPost) bestPost = ts;
                  }
                }
              }
            }
            if (bestPost) {
              var dt3 = new Date(bestPost);
              var diffMin2 = Math.floor((Date.now() - dt3.getTime()) / 60000);
              var diffHr2 = Math.floor(diffMin2 / 60);
              var diffDay2 = Math.floor(diffHr2 / 24);
              var diffWk2 = Math.floor(diffDay2 / 7);
              var diffMo2 = Math.floor(diffDay2 / 30);
              function ago2(n, unit) { return n + ' ' + unit + (n === 1 ? '' : 's') + ' ago'; }
              if (diffDay2 >= 30) d.last_post_date = ago2(Math.floor(diffDay2/30), 'month');
              else if (diffWk2 >= 1) d.last_post_date = ago2(diffWk2, 'week');
              else if (diffDay2 >= 1) d.last_post_date = ago2(diffDay2, 'day');
              else if (diffHr2 >= 1) d.last_post_date = ago2(diffHr2, 'hour');
              else if (diffMin2 >= 1) d.last_post_date = ago2(diffMin2, 'minute');
              else d.last_post_date = 'Just now';
            }
          }
          if (!d.last_post_date) {
            var abbrs = document.querySelectorAll('abbr');
            for (var i = 0; i < abbrs.length; i++) {
              var t = abbrs[i].getAttribute('aria-label') || abbrs[i].getAttribute('title') || abbrs[i].textContent || '';
              if (t && !/notification/i.test(t)) { if (/\\b(?:about\\s+)?(?:\\d+|an?)\\s+(hours?|minutes?|days?|weeks?|months?|years?)\\s+ago\\b|^just now$/i.test(t)) { d.last_post_date = t; break; } }
            }
          }
          if (!d.last_post_date) {
            var tm = body.match(/\\b(?:about\\s+)?(?:\\d+|an?)\\s+(hours?|minutes?|days?|weeks?|months?|years?)\\s+ago\\b|^just now$/gi);
            if (!tm) tm = fullText.match(/\\b(?:about\\s+)?(?:\\d+|an?)\\s+(hours?|minutes?|days?|weeks?|months?|years?)\\s+ago\\b|^just now$/gi);
            if (tm) d.last_post_date = tm[0];
          }
          if (!d.last_post_date) {
            var abbrRe = body.match(/\\b(?:just now|yesterday)\\b|\\b(\\d+)\\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|y|yr|yrs|year|years)\\b/gi);
            if (abbrRe && abbrRe.length) d.last_post_date = abbrRe[0];
          }
          if (!d.last_post_date) {
            var bnRe = body.match(/\\d+\\s*(\u09b8\u09c7\u0995\u09c7\u09a8\u09cd\u09a1|\u09ae\u09bf\u09a8\u09bf\u099f|\u0998\u09a3\u09cd\u099f\u09be|\u09a6\u09bf\u09a8|\u09b8\u09aa\u09cd\u09a4\u09be\u09b9|\u09ae\u09be\u09b8|\u09ac\u099b\u09b0)\\s*(\u0986\u0997\u09c7|\u09aa\u09c2\u09b0\u09cd\u09ac\u09c7)/);
            if (!bnRe) bnRe = fullText.match(/\\d+\\s*(\u09b8\u09c7\u0995\u09c7\u09a8\u09cd\u09a1|\u09ae\u09bf\u09a8\u09bf\u099f|\u0998\u09a3\u09cd\u099f\u09be|\u09a6\u09bf\u09a8|\u09b8\u09aa\u09cd\u09a4\u09be\u09b9|\u09ae\u09be\u09b8|\u09ac\u099b\u09b0)\\s*(\u0986\u0997\u09c7|\u09aa\u09c2\u09b0\u09cd\u09ac\u09c7)/);
            if (bnRe) d.last_post_date = bnRe[0];
          }
          if (d.last_post_date) {
            var norm = d.last_post_date.trim().toLowerCase();
            var map = { 'just now': 'Just now', 'yesterday': 'Yesterday' };
            if (map[norm]) { d.last_post_date = map[norm]; }
            else {
              var m = norm.match(/^(\\d+)\\s*([a-z]+)/);
              if (m) {
                var n = parseInt(m[1]);
                var unit = m[2];
                var unitMap = {
                  's': 'second', 'sec': 'second', 'secs': 'second', 'second': 'second', 'seconds': 'second',
                  'm': 'minute', 'min': 'minute', 'mins': 'minute', 'minute': 'minute', 'minutes': 'minute',
                  'h': 'hour', 'hr': 'hour', 'hrs': 'hour', 'hour': 'hour', 'hours': 'hour',
                  'd': 'day', 'day': 'day', 'days': 'day',
                  'w': 'week', 'wk': 'week', 'wks': 'week', 'week': 'week', 'weeks': 'week',
                  'mo': 'month', 'mos': 'month', 'month': 'month', 'months': 'month',
                  'y': 'year', 'yr': 'year', 'yrs': 'year', 'year': 'year', 'years': 'year'
                };
                var fullUnit = unitMap[unit] || unit;
                var plural = (n === 1) ? fullUnit : (fullUnit + 's');
                d.last_post_date = n + ' ' + plural + ' ago';
              }
            }
          }

          return JSON.stringify(d);
        })();
        '''
        raw = page.evaluate(extract_js)
        data = json.loads(raw)
        result.update(data)
        result['url'] = fb_url.rstrip('/')

        try:
            html_src = page.content()
            fb_data = _extract_fb_json_data(html_src)
            if not result.get('phone') and fb_data.get('phone'):
                p = re.sub(r'[\s\-\(\)\.]', '', fb_data['phone'])
                if p.startswith('01') and len(p) == 11: p = '+880' + p[1:]
                elif p.startswith('1') and len(p) == 10: p = '+880' + p
                elif p.startswith('880') and not p.startswith('+'): p = '+' + p
                if re.match(r'^\+?8801[3-9]\d{8}$', p): result['phone'] = p
            if not result.get('email') and fb_data.get('email'):
                if re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', fb_data['email']):
                    result['email'] = fb_data['email']
            if not result.get('website') and fb_data.get('website'):
                result['website'] = fb_data['website']
                result['has_website'] = True
            if not result.get('address') and fb_data.get('address'):
                result['address'] = fb_data['address']
            if not result.get('category') and fb_data.get('category'):
                result['category'] = fb_data['category']
        except Exception:
            pass

        # Early exit: if we have phone + email + website, skip the slow fallbacks
        if result.get('phone') and result.get('email') and result.get('website'):
            return result

        if not result.get('phone') or not result.get('email'):
            contact_info_url = fb_url.rstrip('/') + '/directory_contact_info'
            try:
                page.goto(contact_info_url, timeout=8000, wait_until='domcontentloaded')
                page.wait_for_timeout(2000)
                html_ci = page.content()
                fb_ci = _extract_fb_json_data(html_ci)
                if not result.get('phone') and fb_ci.get('phone'):
                    p = re.sub(r'[\s\-\(\)\.]', '', fb_ci['phone'])
                    if p.startswith('01') and len(p) == 11: p = '+880' + p[1:]
                    elif p.startswith('880') and not p.startswith('+'): p = '+' + p
                    if re.match(r'^\+?8801[3-9]\d{8}$', p): result['phone'] = p
                if not result.get('email') and fb_ci.get('email'):
                    if re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', fb_ci['email']):
                        result['email'] = fb_ci['email']
                if not result.get('phone') and fb_ci.get('phone'):
                    p = re.sub(r'[\s\-\(\)\.]', '', fb_ci['phone'])
                    if p.startswith('01') and len(p) == 11: p = '+880' + p[1:]
                    elif p.startswith('880') and not p.startswith('+'): p = '+' + p
                    if re.match(r'^\+?8801[3-9]\d{8}$', p): result['phone'] = p
            except Exception:
                pass
            if result.get('phone') and result.get('email') and result.get('website'):
                return result

        if not result.get('phone') or not result.get('email') or not result.get('website'):
            # Try /info (newer FB layout) — sometimes shows contact details
            info_url = fb_url.rstrip('/') + '/info'
            try:
                page.goto(info_url, timeout=8000, wait_until='domcontentloaded')
                page.wait_for_timeout(2000)
                info_data = page.evaluate('''() => {
                  var d = {};
                  var body = (document.body ? document.body.textContent : '') || '';
                  var em = body.match(/[a-zA-Z0-9._%+\\-]+@[a-zA-Z0-9.\\-\\.]+\\.[a-zA-Z]{2,}/g);
                  if (em) { for (var i = 0; i < em.length; i++) { if (!/(facebook|fb\\.com|sentry|example|meta)/i.test(em[i])) { d.email = em[i]; break; } } }
                  var tels = document.querySelectorAll('a[href^="tel:"]');
                  if (tels.length) d.phone = tels[0].href.replace('tel:', '').split(/[;,#]/)[0].trim();
                  if (!d.phone) {
                    var clean = body.replace(/[\\s\\-\\(\\)\\.]/g, '');
                    var pm = clean.match(/(?:01[3-9]\\d{8}|\\+?8801[3-9]\\d{8})/);
                    if (pm) d.phone = pm[0];
                  }
                  return JSON.stringify(d);
                }''')
                if info_data:
                    try:
                        info_obj = json.loads(info_data)
                        if info_obj.get('email') and not result.get('email'): result['email'] = info_obj['email']
                        if info_obj.get('phone') and not result.get('phone'):
                            p = re.sub(r'[\s\-\(\)\.]', '', info_obj['phone'])
                            if p.startswith('01') and len(p) == 11: p = '+880' + p[1:]
                            elif p.startswith('880') and not p.startswith('+'): p = '+' + p
                            if re.match(r'^\+?8801[3-9]\d{8}$', p): result['phone'] = p
                    except Exception: pass
            except Exception:
                pass

        if not result.get('phone') or not result.get('email') or not result.get('address') or not result.get('website'):
            about_url = fb_url.rstrip('/') + '/about'
            try:
                page.goto(about_url, timeout=8000, wait_until='domcontentloaded')
                page.wait_for_timeout(1500)
                try:
                    clicked = page.evaluate('''() => {
                        for (const el of document.querySelectorAll('span, a, div, [role="tab"]')) {
                            const txt = (el.innerText || '').trim();
                            if (/^Contact\s*info$/i.test(txt) && txt.length < 30 && el.offsetParent !== null) {
                                try { el.click(); return true; } catch(e) {}
                            }
                        }
                        return false;
                    }''')
                    if clicked:
                        page.wait_for_timeout(1500)
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(500)
                except Exception:
                    pass
                about_js = '''() => {
                  var d = {};
                  var body = (document.body ? document.body.textContent : document.documentElement.textContent) || '';
                  var em = body.match(/[a-zA-Z0-9._%+\\-]+@[a-zA-Z0-9.\\-]+\\.[a-zA-Z]{2,}/g);
                  if (em) { for (var i = 0; i < em.length; i++) { if (!/(facebook|fb\\.com|sentry|example)/i.test(em[i])) { d.email = em[i]; break; } } }
                  try {
                    var visEls = document.querySelectorAll('div, span, a, p, td, li');
                    for (var vi = 0; vi < visEls.length; vi++) {
                      var el = visEls[vi];
                      if (el.offsetParent === null) continue;
                      var txt = (el.innerText || '').trim();
                      var clean = txt.replace(/[\\s\\-\\(\\)\\.]/g, '');
                      var pm = clean.match(/(?:01[3-9]\\d{8}|\\+?8801[3-9]\\d{8})/);
                      if (pm) { d.phone = pm[0]; break; }
                    }
                    if (!d.phone) {
                      var tels = document.querySelectorAll('a[href^="tel:"]');
                      if (tels.length) d.phone = tels[0].href.replace('tel:', '').split(/[;,#]/)[0].trim();
                    }
                  } catch(e) {}
                  if (!d.email) {
                    var metaDescs = document.querySelectorAll('meta[property="og:description"],meta[name="description"]');
                    for (var mi = 0; mi < metaDescs.length; mi++) {
                      var mc = metaDescs[mi].getAttribute('content') || '';
                      var mem = mc.match(/[a-zA-Z0-9._%+\\-]+@[a-zA-Z0-9.\\-]+\\.[a-zA-Z]{2,}/g);
                      if (mem) { for (var mj = 0; mj < mem.length; mj++) { if (!/(facebook|fb\\.com|sentry|example)/i.test(mem[mj])) { d.email = mem[mj]; break; } } }
                      if (d.email) break;
                    }
                  }
                  var exc = ['facebook','fb.com','fbcdn','instagram','twitter','youtube','whatsapp','wa.me','messenger','google','gmail','maps.google.com','google.com/maps','dms.net','m.me','mng.com','doubleclick.net','googlesyndication.com','googleadservices.com','msn.com','live.com','bing.com','yahoo.com','cnn.com','bbc.com','nypost.com','apple.com','microsoft.com','support.google','policies.google','play.google.com','developers.facebook','about.meta','meta.com','www.meta.com','meta.ai','www.meta.ai','threads.com','www.threads.com','instagram.com','news.','sky.com','sky.','skynews','nytimes.com','washingtonpost.com','foxnews.com','reuters.com','apnews.com','theguardian.com','huffpost.com','buzzfeed.com','dailymail.co.uk','usatoday.com','forbes.com','businessinsider.com','techcrunch.com','theverge.com','engadget.com','wired.com','mashable.com','cnet.com','zdnet.com','news.yahoo.com','akamaihd.net','cloudfront.net','amazonaws.com','googleusercontent.com','fbcdn.net','fbsbx.com','staticxx.com'];
                  var profileAnchors = document.querySelectorAll('[data-pagelet="ProfileCards"] a[href], [data-pagelet="PageHeader"] a[href], [aria-label*="website" i] a[href], [aria-label*="Website" i]');
                  for (var i = 0; i < profileAnchors.length; i++) {
                    var hf = profileAnchors[i].href;
                    if (hf.indexOf('l.facebook.com/l.php?u=') > -1) {
                      var m = hf.match(/[?&]u=([^&]+)/);
                      if (m) { try { var u = decodeURIComponent(m[1]); var p = new URL(u); if (!exc.some(function(e) { return p.hostname.indexOf(e) > -1; })) { d.website = u; d.has_website = true; break; } } catch(e) {} }
                    } else if (hf.indexOf('http') === 0) {
                      try { var p2 = new URL(hf); if (!exc.some(function(e) { return p2.hostname.indexOf(e) > -1; })) { d.website = p2.origin + p2.pathname; d.has_website = true; break; } } catch(e) {}
                    }
                  }
                  var am = body.match(/(?:Road|House|Floor|Level|Lane|Street|Block|Sector|Building|Village|Thana|Upazila).{5,120}(?:Dhaka|Chattogram|Chittagong|Sylhet|Khulna|Rajshahi|Barisal)/i);
                  if (!am) am = body.match(/(?:Gulshan|Banani|Mirpur|Uttara|Dhanmondi|Mohammadpur|Motijheel|Khilgaon|Badda|Bashundhara|Farmgate|Shyamoli|Lalmatia|Malibagh|Rampura|Wari|Jatrabari).{5,80}(?:Dhaka|Chattogram|Chittagong|Sylhet)/i);
                  if (!am) am = body.match(/(?:Panthapath|Kakrail|Shahbag|Kawran Bazar|Elephant Road|New Market|Azimpur|Green Road|Nikunja|Baridhara|Bonosree|Aftab Nagar).{5,60}(?:Dhaka|Chattogram)/i);
                  if (!am) am = body.match(/\\b(Dhaka|Chattogram|Chittagong|Sylhet|Khulna|Rajshahi|Barisal|Rangpur|Mymensingh|Comilla|Narayanganj|Gazipur)\\b/i);
                  if (am) d.address = decodeURIComponent(am[0].trim());
                  var cats = ['Beauty Salon','Boutique','Clothing','Store','Shop','Restaurant','Cafe','Bakery','Jewelry','Skincare','Cosmetics','Fashion','Grocery','Pharmacy','Clinic','Fitness','Gym','Salon','Spa','Tailor','Studio'];
                  if (!d.category) { for (var i = 0; i < cats.length; i++) { if (new RegExp('\\\\b' + cats[i] + '\\\\b', 'i').test(body)) { d.category = cats[i]; break; } } }
                  return JSON.stringify(d);
                }'''
                about_raw = page.evaluate(about_js)
                about_data = json.loads(about_raw)
                if about_data.get('email') and not result.get('email'): result['email'] = about_data['email']
                if about_data.get('phone') and not result.get('phone'): result['phone'] = about_data['phone']
                if about_data.get('website') and not result.get('website'): result['website'] = about_data['website']; result['has_website'] = True
                if about_data.get('address') and not result.get('address'): result['address'] = about_data['address']
                if about_data.get('category') and not result.get('category'): result['category'] = about_data['category']
            except Exception:
                pass
            if result.get('phone') and result.get('email') and result.get('website'):
                return result

        # Fallback: try mbasic.facebook.com (text-only, harder to block)
        if not result.get('phone') or not result.get('email') or not result.get('website'):
            try:
                mbasic_url = fb_url.replace('www.facebook.com', 'mbasic.facebook.com').replace('facebook.com', 'mbasic.facebook.com')
                page.goto(mbasic_url, timeout=10000, wait_until='domcontentloaded')
                page.wait_for_timeout(1500)
                mbasic_text = page.evaluate('() => document.body ? document.body.innerText : ""')
                mbasic_clean = re.sub(r'\s', '', mbasic_text)
                # Try all BD phone patterns: with/without +88, with spaces/dashes preserved
                if not result.get('phone'):
                    # Strip formatting then match
                    candidates = re.findall(r'(?:\+?88)?0?1[3-9]\d{8}', mbasic_clean)
                    seen = set()
                    for raw in candidates:
                        n = raw.lstrip('+')
                        if n.startswith('880'): n = '+' + n
                        elif n.startswith('01'): n = '+880' + n[1:]
                        else: continue
                        if not re.match(r'^\+8801[3-9]\d{8}$', n): continue
                        digits = n[4:]
                        if not digits or len(set(digits)) < 4: continue
                        if digits == digits[0] * len(digits): continue
                        if n not in seen:
                            seen.add(n)
                            result['phone'] = n
                            break
                if not result.get('email'):
                    em = re.findall(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', mbasic_text)
                    for e in em:
                        lo = e.lower()
                        if any(x in lo for x in ['facebook.com', 'fb.com', 'sentry.io', 'example.com', 'meta.com', 'meta.ai', 'google.com', 'gmail.com']): continue
                        result['email'] = e.lower()
                        break
                if not result.get('website'):
                    site_match = re.search(r'(?:https?://)(?!(?:www\.)?(?:facebook|fb|instagram|twitter|youtube|whatsapp|messenger|google|gmail|maps|meta)\.)[a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)+(?:/[^\s<>"]*)?', mbasic_text)
                    if site_match:
                        u = site_match.group(0)
                        if not any(x in u for x in ['facebook', 'fb.com', 'instagram', 'twitter', 'youtube']):
                            result['website'] = u.rstrip('/')
                            result['has_website'] = True
                if not result.get('business_name'):
                    # mbasic page title often has the business name as h1
                    title_match = re.search(r'<title>([^<]+)</title>', page.content(), re.I)
                    if title_match:
                        nm = title_match.group(1).strip()
                        nm = re.sub(r'\s*\|\s*Facebook\s*$', '', nm, flags=re.I).strip()
                        if nm and not re.match(r'^search', nm, re.I):
                            result['business_name'] = nm
            except Exception:
                pass
    except Exception as e:
        raise Exception(f'Extraction failed: {e}')
    finally:
        ctx.close()

    score = 5
    if not result.get('has_website'):
        score += 1
    if result.get('phone'):
        score += 1
    if result.get('email'):
        score += 1
    if result.get('address'):
        score += 1
    if result.get('category'):
        score += 1
    if result.get('followers'):
        try:
            num = int(re.sub(r'[^0-9]', '', str(result['followers'])))
            if num < 50000:
                score += 1
        except ValueError:
            pass
    result['qualification_score'] = max(1, min(10, score))
    return result


def _extract_instagram_page(ig_url):
    result = {
        'url': ig_url,
        'business_name': '', 'category': '', 'followers': '',
        'email': '', 'phone': '', 'website': '', 'has_website': False,
        'address': '', 'last_post_date': '', 'qualification_score': 5,
    }
    ctx, page = _new_page()
    try:
        page.goto(ig_url, timeout=30000, wait_until='domcontentloaded')
        page.wait_for_timeout(8000)

        # Try to extract whatever is available (may be limited without login)
        try:
            page.evaluate("document.querySelector('article') && document.querySelector('article').scrollIntoView()")
            page.wait_for_timeout(2000)
        except:
            pass

        extract_js = """
        (function() {
          var d = {url: window.location.href.split('?')[0].replace(/\\/+$/, '')};
          var body = (document.body ? document.body.textContent : document.documentElement.textContent) || '';

          // Try Instagram's __NEXT_DATA__ or __INITIAL_STATE__ first
          try {
            var scripts = document.querySelectorAll('script:not([src])');
            for (var si = 0; si < scripts.length; si++) {
              var sc = scripts[si].textContent || '';
              if (sc.indexOf('__INITIAL_STATE__') > -1) {
                var start = sc.indexOf('{'), end = sc.lastIndexOf('}') + 1;
                var state = JSON.parse(sc.substring(start, end));
                var user = state && state.user && Object.values(state.user)[0];
                if (user) {
                  if (user.full_name) d.business_name = user.full_name;
                  if (user.biography) { d.bio = user.biography; }
                  if (user.edge_followed_by && user.edge_followed_by.count !== undefined) {
                    d.followers = String(user.edge_followed_by.count).replace(/\\B(?=(\\d{3})+(?!\\d))/g, ',') + ' followers';
                  }
                  if (user.external_url) { d.website = user.external_url; d.has_website = true; }
                }
              }
            }
          } catch(e) {}

          // Fallback: meta tags
          if (!d.business_name) { var og = document.querySelector('meta[property="og:title"]'); if (og) { var oc = (og.getAttribute('content') || '')
            .replace(/ on Instagram$/, '').replace(/ \u2022 Instagram.*$/, '').replace(/ *\(@[a-zA-Z0-9_.]+\)/, '').trim(); if (oc && oc !== 'Instagram') d.business_name = oc; } }
          if (!d.business_name) { var t = document.title; if (t) { var tc = t.replace(/ \u2022 Instagram.*$/, '').replace(/ *\(@[a-zA-Z0-9_.]+\)/, '').trim(); if (tc && tc !== 'Instagram') d.business_name = tc; } }

          // Meta description for bio/category
          var desc = document.querySelector('meta[property="og:description"],meta[name="description"]');
          var dc = desc ? (desc.getAttribute('content') || '') : '';
          var allText = dc + ' ' + (d.bio || '') + ' ' + body;

          // Category from bio or description
          var catList = ['Beauty Salon','Boutique','Clothing','Store','Shop','Restaurant','Cafe','Bakery','Jewelry','Skincare','Cosmetics','Fashion','Grocery','Pharmacy','Clinic','Fitness','Gym','Salon','Spa','Tailor','Studio','Makeup','Nail','Photography','Decor','Brand','Agency','Service','Consultant','Coach','Travel','Hotel','Real Estate','Tech','IT','Software'];
          for (var ci = 0; ci < catList.length; ci++) {
            var re = new RegExp('\\\\b' + catList[ci] + '\\\\b', 'i');
            if (re.test(allText)) { d.category = catList[ci]; break; }
          }

          // Email from all text sources
          var emails = allText.match(/[a-zA-Z0-9._%+\\-]+@[a-zA-Z0-9.\\-]+\\.[a-zA-Z]{2,}/g);
          if (emails) {
            var seen = {};
            for (var ei = 0; ei < emails.length; ei++) {
              if (!/(facebook|fb\\.com|sentry|example)/i.test(emails[ei]) && !seen[emails[ei]]) {
                seen[emails[ei]] = true;
                d.email = (d.email || '') + (d.email ? ', ' : '') + emails[ei];
              }
            }
          }

          // Phone from body
          var cleanBody = body.replace(/[\\s\\-\\(\\)\\.]/g, '');
          var ph = cleanBody.match(/(?:01[3-9]\\d{8}|\\+?8801[3-9]\\d{8})/);
          if (ph) { var p = ph[0]; if (p.indexOf('+') !== 0 && p.indexOf('880') === 0) p = '+' + p; else if (p.indexOf('01') === 0) p = '+880' + p.slice(1); d.phone = p; }

          // Website from DOM links if not found in state
          // Filter known non-business links
          var exc = ['facebook','fb.com','instagram','twitter','youtube','whatsapp','wa.me','google','gmail','tiktok','snapchat','about.meta','about.facebook'];

          if (!d.website) {
            var links = document.querySelectorAll('a[href]');
            for (var li = 0; li < links.length; li++) {
              var hf = links[li].href;
              if (hf && hf.indexOf('http') === 0 && hf.indexOf('instagram.com') === -1) {
                try { var u = new URL(hf); if (!exc.some(function(e) { return u.hostname.indexOf(e) > -1; })) { d.website = hf; d.has_website = true; break; } } catch(e) {}
              }
            }
            if (!d.website) {
              var wm = allText.match(/(?:https?:\\/\\/)?(?:www\\.)?([a-zA-Z0-9-]+\\.(?:com|bd|net|org|shop|store|app))(?:\\/[^\\s]*)?/gi);
              if (wm) { for (var wi = 0; wi < wm.length; wi++) { try { var u = new URL(wm[wi].indexOf('http') === 0 ? wm[wi] : 'https://' + wm[wi]); if (!exc.some(function(e) { return u.hostname.indexOf(e) > -1; }) && !u.hostname.includes('instagram')) { d.website = u.href; d.has_website = true; break; } } catch(e) {} } }
            }
          }

          // Followers from og:description fallback
          if (!d.followers) { var fm = body.match(/([\\d,.]+[KkMm]?)\\s*followers?/i); if (fm) d.followers = fm[1].trim() + ' followers'; }
          if (!d.followers) { var fm2 = dc.match(/([\\d,.]+[KkMm]?)\\s*(?:follower|like)/i); if (fm2) d.followers = fm2[1].trim() + ' followers'; }

          // Address
          var cityRe = new RegExp('\\\\b(Dhaka|Chattogram|Chittagong|Sylhet|Khulna|Rajshahi|Barisal|Rangpur|Mymensingh|Comilla|Narayanganj|Gazipur|Gulshan|Banani|Mirpur|Uttara|Dhanmondi|Mohammadpur)\\\\b', 'i');
          var am = body.match(cityRe);
          if (am) d.address = am[0].trim();

          // Post date
          var timeEls = document.querySelectorAll('time');
          for (var ti = 0; ti < timeEls.length; ti++) {
            var t = timeEls[ti].getAttribute('datetime') || timeEls[ti].textContent || '';
            if (t) { d.last_post_date = t; break; }
          }
          if (!d.last_post_date) {
            var pdRe = new RegExp('\\\\b(?:about\\\\s+)?(?:\\\\d+|an?)\\\\s+(hours?|minutes?|days?|weeks?|months?|years?)\\\\s+ago\\\\b|^just now$', 'gi');
            var tm = body.match(pdRe);
            if (tm) d.last_post_date = tm[0];
          }

          return JSON.stringify(d);
        })();
        """
        raw = page.evaluate(extract_js)
        data = json.loads(raw)
        result.update(data)
        result['url'] = ig_url.rstrip('/')
    except Exception as e:
        raise Exception(f'Extraction failed: {e}')
    finally:
        ctx.close()

    score = 5
    if not result.get('has_website'):
        score += 1
    if result.get('phone'):
        score += 1
    if result.get('email'):
        score += 1
    if result.get('category'):
        score += 1
    if result.get('followers'):
        try:
            num = int(re.sub(r'[^0-9]', '', str(result['followers'])))
            if num < 50000:
                score += 1
        except ValueError:
            pass
    result['qualification_score'] = max(1, min(10, score))
    return result


class Handler(BaseHTTPRequestHandler):

    def _cors_headers(self):
        origin = self.headers.get('Origin', '')
        allowed_origins = os.environ.get('ALLOWED_ORIGINS', '*').split(',')
        allowed_origins = [o.strip() for o in allowed_origins if o.strip()]
        if origin in allowed_origins or '*' in allowed_origins:
            self.send_header('Access-Control-Allow-Origin', origin if origin and '*' not in allowed_origins else '*')
        else:
            self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, PATCH, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-Requested-With')
        self.send_header('Access-Control-Allow-Credentials', 'true')
        self.send_header('Access-Control-Max-Age', '86400')

    def _security_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
        self.send_header('Permissions-Policy', 'geolocation=(), microphone=(), camera=(), payment=()')

    def _json(self, code, body):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self._cors_headers()
        self._security_headers()
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def _read_body(self):
        length = int(self.headers.get('Content-Length', 0))
        if length == 0: return None
        body = self.rfile.read(length)
        try: return json.loads(body)
        except json.JSONDecodeError: return None

    def _serve_static(self, filename):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
        if not os.path.exists(path):
            self._json(404, {'error': 'File not found'})
            return
        with open(path, 'rb') as f:
            content = f.read()
        ext = filename.split('.')[-1]
        mime_map = {'html': 'text/html', 'css': 'text/css', 'js': 'application/javascript', 'png': 'image/png', 'svg': 'image/svg+xml'}
        self.send_response(200)
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        if ext == 'html':
            ts = str(int(time.time() * 1000))
            content = content.replace(b'</head>', b'<!-- v=' + ts.encode() + b' --></head>')
        self.send_header('Content-Type', mime_map.get(ext, 'application/octet-stream'))
        self.send_header('Content-Length', str(len(content)))
        self._cors_headers()
        self._security_headers()
        self.end_headers()
        self.wfile.write(content)

    def _serve_bookmarklet_js(self):
        host = self.headers.get('Host', '127.0.0.1:8800')
        base = f'http://{host}'
        bm_js = f'''(function(){{
  var d={{url:window.location.href.split('?')[0].replace(/\\/+$/,'')}};

  /* \u2500\u2500 Business Name \u2500\u2500 */
  var h=document.querySelector('[data-pagelet="ProfileHeader"],[data-pagelet="CommercialProfile"]');
  if(h){{var el=h.querySelector('h1,h2,strong');if(el)d.business_name=el.innerText.trim();}}
  if(!d.business_name){{var og=document.querySelector('meta[property="og:title"]');if(og)d.business_name=(og.getAttribute('content')||'').trim();}}
  if(!d.business_name){{var h1=document.querySelector('h1');if(h1)d.business_name=h1.innerText.trim();}}
  if(!d.business_name){{var t=document.title.replace(/ \\| Facebook$/,'').replace(/ - Facebook$/,'').trim();if(t&&!/^search/i.test(t))d.business_name=t;}}

  /* \u2500\u2500 Category \u2500\u2500 */
  var cats=['Beauty Salon','Boutique','Clothing','Store','Shop','Restaurant','Cafe','Bakery','Jewelry','Skincare','Cosmetics','Fashion','Grocery','Pharmacy','Clinic','Fitness','Gym','Salon','Spa','Tailor','Studio'];
  var body=document.body.innerText||'';
  for(var i=0;i<cats.length;i++){{if(new RegExp('\\\\b'+cats[i]+'\\\\b','i').test(body)){{d.category=cats[i];break;}}}}
  if(!d.category){{var desc=document.querySelector('meta[property="og:description"]');if(desc){{var dc=desc.getAttribute('content')||'';for(var i=0;i<cats.length;i++){{if(new RegExp('\\\\b'+cats[i]+'\\\\b','i').test(dc)){{d.category=cats[i];break;}}}}}}}}

  /* \u2500\u2500 Followers \u2500\u2500 */
  var fm=body.match(/([\\d,.]+[KkMmBb]?)\\s*(followers|likes|people follow|\u099c\u09a8 \u09ab\u09b2\u09cb\u09af\u09bc\u09be\u09b0|follower)/i);
  if(!fm)fm=body.match(/([\\d,.]+[KkMmBb]?)\\s*followers?\\s*[\\u2022\\/\\|\\-]\\s*(?:\\d+\\s*)?following/i);
  if(!fm)fm=body.match(/([\\d,.]+[KkMmBb]?)\\s*(?:\\w+\\s+)?(?:followers?|likes?)/i);
  if(fm)d.followers=fm[1];
  // Fallback: og:description (e.g. "Pearl Kingdom, Dhaka. 266,936 likes ...")
  if(!d.followers){{var ogd=(document.querySelector('meta[property="og:description"],meta[name="description"]')||{{}}).content||'';var ofm=ogd.match(/([\\d,.]+[KkMmBb]?)\\s*(likes|followers)/i);if(ofm)d.followers=ofm[1];}}

  /* \u2500\u2500 Email \u2500\u2500 */
  var em=body.match(/[a-zA-Z0-9._%+\\-]+@[a-zA-Z0-9.\\-]+\\.[a-zA-Z]{{2,}}/g);
  if(em){{for(var i=0;i<em.length;i++){{if(!/(facebook|fb\\.com|sentry|example)/i.test(em[i])){{d.email=em[i];break;}}}}}}

  /* \u2500\u2500 Phone (BD format) \u2500\u2500 */
  var ph=body.replace(/[\\s\\-\\(\\)\\.]/g,'').match(/(?:01[3-9]\\d{{8}}|\\+?8801[3-9]\\d{{8}})/);
  if(ph){{var p=ph[0];if(p.indexOf('+')!==0&&p.indexOf('880')===0)p='+'+p;else if(p.indexOf('01')===0)p='+880'+p.slice(1);d.phone=p;}}

  /* \u2500\u2500 Website \u2500\u2500 */
  var excl=['facebook','fb\\.com','fbcdn','instagram','twitter','youtube','whatsapp','wa\\.me','messenger','google','gmail'];
  var links=document.querySelectorAll('a[href]');
  for(var i=0;i<links.length;i++){{var hf=links[i].href;if(hf.indexOf('l.facebook.com/l.php?u=')>-1){{var m=hf.match(/[?&]u=([^&]+)/);if(m){{try{{var u=decodeURIComponent(m[1]);var p=new URL(u);if(!excl.some(function(e){{return p.hostname.indexOf(e)>-1}})){{d.website=u;d.has_website=true;break;}}}}catch(e){{}}}}}}}}
  /* REMOVED body-text regex fallback \u2014 too noisy (grabbed random URLs like ncl.com, sky.com, msn.com). Instagram typically provides website via external_url above. */

  /* \u2500\u2500 Address \u2500\u2500 */
  var am=body.match(/(?:Road|House|Floor|Level|Lane|Street|Block|Sector|Building|Village|Thana|Upazila).{{5,120}}(?:Dhaka|Chattogram|Chittagong|Sylhet|Khulna|Rajshahi|Barisal)/i);
  if(!am){{var ogd=(document.querySelector('meta[property="og:description"],meta[name="description"]')||{{}}).content||'';var am2=ogd.match(/(?:Shop|House|Building|Road|Block|Sector|Floor|Gulshan|Banani|Mirpur|Uttara|Dhanmondi|Bashundhara).{{3,90}}(?:Dhaka|Chattogram)/i);if(am2)am=am2;}}
  if(am)d.address=am[0].trim();

  /* \u2500\u2500 Last Post Date \u2500\u2500 */
  var abbrs=document.querySelectorAll('abbr');
  for(var i=0;i<abbrs.length;i++){{var t=abbrs[i].getAttribute('aria-label')||abbrs[i].getAttribute('title')||abbrs[i].textContent||'';if(t&&!/notification/i.test(t)){{if(/\\b(?:about\\s+)?(?:\\d+|an?)\\s+(hours?|minutes?|days?|weeks?|months?|years?)\\s+ago\\b|^just now$/i.test(t)){{d.last_post_date=t;break;}}}}}}
  if(!d.last_post_date){{var timeEls=document.querySelectorAll('time');for(var ti=0;ti<timeEls.length;ti++){{var iso=timeEls[ti].getAttribute('datetime')||'';if(iso&&/\\d{{4}}/.test(iso)){{d.last_post_date=iso;break;}}}}}}
  if(!d.last_post_date){{var tm=body.match(/\\b(?:about\\s+)?(?:\\d+|an?)\\s+(hours?|minutes?|days?|weeks?|months?|years?)\\s+ago\\b|^just now$/gi);if(tm)d.last_post_date=tm[0];}}
  if(!d.last_post_date){{var abbrRe=body.match(/\\b(?:just now|yesterday)\\b|\\b(\\d+)\\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|y|yr|yrs|year|years)\\b/gi);if(abbrRe&&abbrRe.length)d.last_post_date=abbrRe[0];}}
  if(!d.last_post_date){{var bnRe=body.match(/\\d+\\s*(\u09b8\u09c7\u0995\u09c7\u09a8\u09cd\u09a1|\u09ae\u09bf\u09a8\u09bf\u099f|\u0998\u09a3\u09cd\u099f\u09be|\u09a6\u09bf\u09a8|\u09b8\u09aa\u09cd\u09a4\u09be\u09b9|\u09ae\u09be\u09b8|\u09ac\u099b\u09b0)\\s*(\u0986\u0997\u09c7|\u09aa\u09c2\u09b0\u09cd\u09ac\u09c7)/);if(bnRe)d.last_post_date=bnRe[0];}}
  if(d.last_post_date){{var norm=d.last_post_date.trim().toLowerCase();var map={{'just now':'Just now','yesterday':'Yesterday'}};if(map[norm]){{d.last_post_date=map[norm];}}else{{var m=norm.match(/^(\\d+)\\s*([a-z]+)/);if(m){{var n=parseInt(m[1]);var unit=m[2];var unitMap={{s:'second',sec:'second',secs:'second',second:'second',seconds:'second',m:'minute',min:'minute',mins:'minute',minute:'minute',minutes:'minute',h:'hour',hr:'hour',hrs:'hour',hour:'hour',hours:'hour',d:'day',day:'day',days:'day',w:'week',wk:'week',wks:'week',week:'week',weeks:'week',mo:'month',mos:'month',month:'month',months:'month',y:'year',yr:'year',yrs:'year',year:'year',years:'year'}};var fullUnit=unitMap[unit]||unit;d.last_post_date=n+' '+fullUnit+(n===1?'':'s')+' ago';}}}}}}

  /* \u2500\u2500 Score \u2500\u2500 */
  var sc=5;
  if(!d.has_website)sc++;
  if(d.phone)sc++;
  if(d.email)sc++;
  if(d.address)sc++;
  if(d.category)sc++;
  if(d.followers){{var n=parseInt(d.followers.replace(/[^0-9]/g,''));if(!isNaN(n)&&n<50000)sc++;}}
  if(d.last_post_date){{var days=999;if(/just now|min|hour/i.test(d.last_post_date))days=0;else{{var nu=parseInt(d.last_post_date.match(/\\d+/)?.[0]||'0');if(/day/i.test(d.last_post_date))days=nu;else if(/week/i.test(d.last_post_date))days=nu*7;else if(/month/i.test(d.last_post_date))days=nu*30;else if(/year/i.test(d.last_post_date))days=nu*365;}}if(days>90)sc-=4;else if(days>50)sc-=2;}}
  d.qualification_score=Math.max(1,Math.min(10,sc));

  /* \u2500\u2500 Navigate \u2500\u2500 */
  var enc=encodeURIComponent(JSON.stringify(d));
  window.location.href='{base}/extract?data='+enc;
}})();'''
        self.send_response(200)
        self.send_header('Content-Type', 'application/javascript')
        self.send_header('Content-Length', str(len(bm_js)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(bm_js.encode())

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/health':
            self._json(200, {'status': 'ok'})
        elif parsed.path == '/api/lead':
            params = parse_qs(parsed.query)
            url_param = params.get('url', [None])[0]
            if url_param:
                user = require_auth(self)
                if not user: return
                is_admin = user['role'] in ('admin', 'super_admin')
                url_norm = leads_db._norm_url(url_param)
                leads = read_all_leads(user_id=user['id'], include_all_users=is_admin)
                lead = next((l for l in leads if l.get('page_url', '').strip() == url_param or (url_norm and leads_db._norm_url(l.get('page_url', '')) == url_norm)), None)
                if lead:
                    self._json(200, lead)
                else:
                    self._json(404, {'error': 'Lead not found'})
            else:
                self._json(400, {'error': 'url parameter required'})
        elif parsed.path == '/api/leads':
            user = require_auth(self)
            if not user: return
            params = parse_qs(parsed.query)
            status_filter = params.get('status', [None])[0]
            is_admin = user['role'] in ('admin', 'super_admin')
            if is_admin:
                leads = read_all_leads(filter_status=status_filter, include_all_users=True)
            else:
                leads = read_all_leads(filter_status=status_filter, user_id=user['id'])
            # Enrich each lead with its latest contact note (from status_history)
            try:
                urls = [l.get('page_url') for l in (leads or []) if l.get('page_url')]
                if urls:
                    notes = mongo_db.latest_contact_notes(urls) if _mongo_alive() else {}
                    enriched = 0
                    for l in leads:
                        n = notes.get(l.get('page_url') or '')
                        if n and n.get('note'):
                            l['contact_note'] = n['note']
                            l['contact_note_at'] = n['at']
                            l['contact_note_by'] = n['by_name']
                            enriched += 1
                    print(f"[/api/leads] enriched {enriched}/{len(leads or [])} leads with contact notes (urls={len(urls)})", flush=True)
            except Exception as e:
                print(f"[/api/leads] enrich notes failed: {e}", flush=True)
            self._json(200, leads)
        elif parsed.path == '/api/leads/trash':
            user = require_auth(self)
            if not user: return
            is_admin = user['role'] in ('admin', 'super_admin')
            if is_admin:
                self._json(200, read_trashed_leads(include_all_users=True))
            else:
                self._json(200, read_trashed_leads(user_id=user['id']))
        elif parsed.path == '/api/trash/stats':
            user = require_auth(self)
            if not user: return
            is_admin = user['role'] in ('admin', 'super_admin')
            if is_admin:
                all_leads = read_all_leads(include_trashed=True, include_all_users=True)
            else:
                all_leads = read_all_leads(include_trashed=True, user_id=user['id'])
            trashed = [l for l in all_leads if (l.get('deleted_at') or '').strip()]
            self._json(200, {'trashed_count': len(trashed)})
        elif parsed.path == '/api/funnel':
            user = require_auth(self)
            if not user: return
            is_admin = user['role'] in ('admin', 'super_admin')
            self._json(200, get_funnel_stats(user_id=user['id'], include_all_users=is_admin))
        elif parsed.path == '/api/leads/qualified':
            self._json(200, get_qualified_leads())
        elif parsed.path == '/api/outreach':
            # List outreach logs (filterable by ?page_url=... and ?user_id=...)
            user = require_auth(self)
            if not user: return
            params = parse_qs(parsed.query or '')
            page_url = (params.get('page_url', [None])[0]) or None
            # Admins can see everyone's logs; non-admins only their own
            is_admin = user.get('role') in ('admin', 'super_admin')
            user_filter = None if is_admin else user.get('id')
            logs = mongo_db.list_outreach_logs(page_url=page_url, user_id=user_filter, limit=500)
            self._json(200, [mongo_db.serialize(x) for x in logs])
        elif parsed.path == '/api/remarks':
            # List standard-quality remarks for a lead (or all for admin)
            user = require_auth(self)
            if not user: return
            params = parse_qs(parsed.query or '')
            page_url = (params.get('page_url', [None])[0]) or None
            is_admin = user.get('role') in ('admin', 'super_admin')
            user_filter = None if is_admin else user.get('id')
            remarks = mongo_db.list_qualified_remarks(page_url=page_url, user_id=user_filter, limit=500)
            self._json(200, [mongo_db.serialize(r) for r in remarks])
        elif parsed.path == '/api/last-lead':
            url = get_last_lead_url()
            if url:
                self._json(200, {'page_url': url})
            else:
                self._json(404, {'error': 'No recent lead'})
        elif parsed.path == '/api/leads/export':
            user = require_auth(self)
            if not user: return
            is_admin = user.get('role') in ('admin', 'super_admin')
            params = parse_qs(parsed.query)
            status_filter = params.get('status', [None])[0]
            fmt = (params.get('format', ['xlsx'])[0] or 'xlsx').lower()
            include_activity = (params.get('include_activity', ['0'])[0] or '0').lower() in ('1', 'true', 'yes')

            # ── Branch 1: POST — client sends pre-built rows (e.g. the
            # qualified-leads page sends already-enriched rows with outreach
            # + remarks summary inline so we can render a CRM-grade report).
            client_rows = None
            if self.command == 'POST':
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    raw = self.rfile.read(length) if length else b''
                    payload = json.loads(raw.decode('utf-8') or '{}')
                    if isinstance(payload, dict) and isinstance(payload.get('leads'), list):
                        client_rows = payload['leads']
                except Exception:
                    client_rows = None

            if client_rows is not None and len(client_rows) > 0:
                leads = client_rows
            else:
                if not client_rows:
                    pass  # fall through to server-side fetch
                leads = read_all_leads(
                    filter_status=status_filter,
                    include_all_users=is_admin,
                    user_id=None if is_admin else user['id'],
                )
                # For qualified-status server-side fetch, also enrich each
                # row with outreach + remarks so the export is professional.
                if include_activity and status_filter == 'qualified' and leads:
                    enriched = []
                    for l in leads:
                        page_url = l.get('page_url') or l.get('url')
                        logs = mongo_db.list_outreach_logs(page_url=page_url, limit=500) if page_url else []
                        remarks = mongo_db.list_qualified_remarks(page_url=page_url, limit=500) if page_url else []
                        l['outreach_count'] = len(logs)
                        l['outreach_logs'] = [mongo_db.serialize(x) for x in logs]
                        l['remarks_count'] = len(remarks)
                        l['remarks'] = [mongo_db.serialize(x) for x in remarks]
                        if logs:
                            last = logs[0]
                            l['last_outreach_type'] = last.get('type')
                            l['last_outreach_outcome'] = last.get('outcome')
                            l['last_outreach_at'] = last.get('created_at')
                            l['last_outreach_by'] = last.get('logged_by_name') or last.get('logged_by_user_id')
                        if remarks:
                            l['last_remark'] = (remarks[0].get('text') or '')[:200]
                            l['last_remark_by'] = remarks[0].get('author_name') or remarks[0].get('author_user_id')
                            l['last_remark_at'] = remarks[0].get('created_at')
                        # Quality grade (mirrors qualified.html computeGrade)
                        score = l.get('qualification_score') or 0
                        has_contact = bool(l.get('phone') or l.get('email') or l.get('website'))
                        try:
                            score_n = int(score) if not isinstance(score, (int, float)) else score
                        except Exception:
                            score_n = 0
                        if score_n >= 8 and has_contact:
                            l['grade'] = 'A'
                        elif score_n >= 7:
                            l['grade'] = 'B'
                        elif score_n >= 5:
                            l['grade'] = 'C'
                        else:
                            l['grade'] = 'D'
                        enriched.append(l)
                    leads = enriched

            if not leads:
                self._json(404, {'error': 'No leads to export'}); return

            # ── Column set: richer when activity is included (qualified
            # leads page) so the export has CRM-grade outreach tracking.
            if include_activity or status_filter == 'qualified':
                cols = [
                    'date', 'grade', 'platform', 'business_name', 'page_url',
                    'category', 'qualification_score', 'followers',
                    'phone', 'email', 'website', 'has_website', 'address',
                    'outreach_count', 'last_outreach_type', 'last_outreach_outcome',
                    'last_outreach_at', 'last_outreach_by',
                    'remarks_count', 'last_remark', 'last_remark_by', 'last_remark_at',
                    'status', 'notes', 'follow_up_date', 'saved_by',
                ]
                labels = {
                    'date': 'Qualified Date', 'grade': 'Grade',
                    'platform': 'Platform', 'business_name': 'Business Name',
                    'page_url': 'Page URL', 'category': 'Category',
                    'qualification_score': 'Score', 'followers': 'Followers',
                    'phone': 'Phone', 'email': 'Email', 'website': 'Website',
                    'has_website': 'Has Website', 'address': 'Address',
                    'outreach_count': 'Outreach Attempts',
                    'last_outreach_type': 'Last Channel',
                    'last_outreach_outcome': 'Last Outcome',
                    'last_outreach_at': 'Last Contacted',
                    'last_outreach_by': 'Last Contacted By',
                    'remarks_count': 'Remarks Count',
                    'last_remark': 'Latest Remark',
                    'last_remark_by': 'Remark By',
                    'last_remark_at': 'Remark Date',
                    'status': 'Status', 'notes': 'Notes',
                    'follow_up_date': 'Follow-up',
                    'saved_by': 'Saved By',
                }
            else:
                cols = [
                    'date', 'platform', 'business_name', 'page_url', 'category',
                    'followers', 'email', 'phone', 'website', 'has_website',
                    'address', 'last_post_date', 'qualification_score', 'status',
                    'notes', 'follow_up_date', 'saved_by_user_name',
                ]
                labels = {
                    'date': 'Date', 'platform': 'Platform', 'business_name': 'Business Name',
                    'page_url': 'Page URL', 'category': 'Category', 'followers': 'Followers',
                    'email': 'Email', 'phone': 'Phone', 'website': 'Website',
                    'has_website': 'Has Website', 'address': 'Address',
                    'last_post_date': 'Last Post', 'qualification_score': 'Score',
                    'status': 'Status', 'notes': 'Notes', 'follow_up_date': 'Follow-up',
                    'saved_by_user_name': 'Saved By',
                }

            buf = io.StringIO()
            fieldnames = list(cols)
            writer = csv.DictWriter(buf, fieldnames=fieldnames, quoting=csv.QUOTE_ALL, extrasaction='ignore')
            writer.writeheader()
            for l in leads:
                row = {}
                for k in fieldnames:
                    v = l.get(k)
                    if v is None:
                        v = ''
                    elif isinstance(v, list):
                        # flatten activity lists to a single-line summary
                        v = '; '.join(str(x) for x in v)[:300]
                    row[k] = v
                # fallback: infer platform from page_url for old leads
                if not row.get('platform') and ('facebook.com' in (row.get('page_url') or '').lower() or 'fb.com' in (row.get('page_url') or '').lower()):
                    row['platform'] = 'facebook'
                writer.writerow(row)
            csv_content = buf.getvalue()

            sheet_title = (
                'Qualified Leads' if status_filter == 'qualified' else
                'Contacted Leads' if status_filter == 'contacted' else
                'All Leads' if is_admin else 'My Leads'
            )
            timestamp = datetime.now().strftime('%Y%m%d_%H%M')

            if fmt == 'csv':
                # Total = qualified + outreach contact rate for context
                qualified_count = sum(1 for l in leads if l.get('grade') in ('A', 'B', 'C', 'D') or status_filter == 'qualified')
                contacted_count = sum(1 for l in leads if (l.get('outreach_count') or 0) > 0)
                replied_count = sum(1 for l in leads if l.get('last_outreach_outcome') == 'replied')
                brand_block = (
                    'SKARBOL TECH\r\n'
                    "Building Tomorrow's Intelligence Today\r\n"
                    '\r\n'
                    f'Report,{sheet_title}\r\n'
                    f'Generated,{datetime.now().strftime("%Y-%m-%d %H:%M")}\r\n'
                    f'Website,{BRAND_WEBSITE}\r\n'
                    f'Total Leads,{len(leads)}\r\n'
                    f'Contacted,{contacted_count}\r\n'
                    f'Replied,{replied_count}\r\n'
                    f'Contact Rate,{(contacted_count * 100 // max(len(leads), 1))}%\r\n'
                    f'Saved By,"{user.get("name","")} ({user.get("email","")})"\r\n'
                    f'Status Filter,{status_filter or "all"}\r\n'
                    f'Activity Included,{"Yes" if include_activity else "No"}\r\n'
                    '\r\n'
                )
                csv_text = brand_block + csv_content.lstrip() + f'\r\n# {BRAND_LINE}\r\n'
                csv_bytes = b'\xef\xbb\xbf' + csv_text.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/csv; charset=utf-8')
                self.send_header('Content-Disposition',
                                 f'attachment; filename="scraven_{status_filter or "all"}_{timestamp}.csv"')
                self.send_header('Content-Length', str(len(csv_bytes)))
                self._cors_headers()
                self.end_headers()
                self.wfile.write(csv_bytes)
                return

            xlsx_bytes = csv_to_xlsx_bytes(
                csv_content,
                sheet_name=sheet_title[:31],
                report_title=sheet_title,
                source_label='all_users' if is_admin else 'user_only',
                report_meta={
                    'Saved By': f"{user.get('name','')} ({user.get('email','')})",
                    'Status Filter': status_filter or 'all',
                    'Activity Included': 'Yes' if include_activity else 'No',
                },
                field_labels=[labels.get(c, c.title()) for c in cols],
            )
            self.send_response(200)
            self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            self.send_header('Content-Disposition',
                             f'attachment; filename="scraven_{status_filter or "all"}_{timestamp}.xlsx"')
            self.send_header('Content-Length', str(len(xlsx_bytes)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(xlsx_bytes)
            return
        # \u2500\u2500 F-Commerce GET endpoints \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        elif parsed.path == '/api/fcommerce/leads':
            params = parse_qs(parsed.query)
            filters = {
                'priority': params.get('priority', [None])[0],
                'source': params.get('source', [None])[0],
                'category': params.get('category', [None])[0],
            }
            if not any(filters.values()):
                filters = None
            leads = _read_fcommerce_leads(filters=filters)
            self._json(200, leads)
        elif parsed.path == '/api/fcommerce/stats':
            self._json(200, _fcommerce_stats())
        elif parsed.path == '/api/fcommerce/export':
            leads = _read_fcommerce_leads()
            output = io.StringIO()
            # Professional brand-styled CSV — Excel-friendly (BOM + CRLF),
            # brand title block at top, blank separator, header row,
            # blank separator, body. Reader-friendly when opened as plain
            # text too.
            generated_at = datetime.now().strftime('%Y-%m-%d %H:%M')
            header_rows = [
                ['SKARBOL TECH'],
                ['Building Tomorrow\'s Intelligence Today'],
                [],
                ['Report',     'F-Commerce Lead Vault'],
                ['Generated',  generated_at],
                ['Website',    BRAND_WEBSITE],
                ['Total Leads', len(leads)],
                ['Source',     'fcommerce_leads.csv'],
                [],
            ]
            for row in header_rows:
                output.write(csv.writer(output).writerow([str(c) if c is not None else '' for c in row]).rstrip('\r\n') + '\r\n')
            body_writer = csv.DictWriter(output, fieldnames=FCOMMERCE_COLUMNS, quoting=csv.QUOTE_ALL)
            body_writer.writeheader()
            for lead in leads:
                body_writer.writerow({k: (lead.get(k, '') if lead else '') for k in FCOMMERCE_COLUMNS})
            output.write('\r\n')
            output.write(f'# {BRAND_LINE}\r\n')
            csv_text = output.getvalue()
            # Prepend UTF-8 BOM so Excel reliably opens with correct encoding
            csv_bytes = b'\xef\xbb\xbf' + csv_text.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv; charset=utf-8')
            self.send_header('Content-Disposition',
                             f'attachment; filename="fcommerce_leads_{datetime.now().strftime("%Y%m%d_%H%M")}.csv"')
            self.send_header('Content-Length', str(len(csv_bytes)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(csv_bytes)
            return
        elif parsed.path == '/api/outreach/status':
            token_ok = lead_gen_outreach.get_netlify_token() is not None
            self._json(200, {
                'netlify_token_configured': token_ok,
                'telegram_configured': bool(TELEGRAM_TOKEN),
            })
        elif parsed.path == '/':
            self._serve_static('index.html')
        elif parsed.path == '/extract':
            self._serve_static('extract.html')
        elif parsed.path == '/leads':
            self._serve_static('leads.html')
        elif parsed.path == '/trash':
            self._serve_static('trash.html')
        elif parsed.path == '/qualified':
            self._serve_static('qualified.html')
        elif parsed.path == '/login':
            self._serve_static('login.html')
        elif parsed.path == '/register':
            self._serve_static('register.html')
        elif parsed.path == '/profile':
            self._serve_static('profile.html')
        elif parsed.path == '/pricing':
            self._serve_static('pricing.html')
        elif parsed.path == '/forgot-password':
            self._serve_static('forgot-password.html')
        elif parsed.path == '/reset-password':
            self._serve_static('reset-password.html')
        elif parsed.path == '/admin':
            self._serve_static('admin.html')
        elif parsed.path == '/chat':
            self._serve_static('chat.html')
        elif parsed.path == '/history':
            self._serve_static('history.html')
        elif parsed.path == '/api/auth/me':
            user = require_auth(self)
            if not user: return
            self._json(200, user)
        elif parsed.path == '/api/debug/sessions':
            # Sessions are stateless JWTs — only the SQLite fallback persists this old table.
            rows = []
            total = 0
            try:
                conn = auth_db._sqlite_conn()
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute('SELECT * FROM sessions ORDER BY id DESC LIMIT 10')
                rows = [dict(r) for r in c.fetchall()]
                c.execute('SELECT COUNT(*) as cnt FROM sessions')
                total = c.fetchone()['cnt']
                conn.close()
            except Exception:
                pass
            self._json(200, {'total_sessions': total, 'sessions': rows, 'db_path': AUTH_DB_PATH, 'note': 'Sessions are stateless JWTs (not stored on Mongo).'})
        elif parsed.path == '/api/auth/leads-remaining':
            user = require_auth(self)
            if not user: return
            limit = get_lead_limit(user)
            remaining = max(0, limit - user['leads_used'])
            self._json(200, {'leads_used': user['leads_used'], 'leads_limit': limit, 'leads_remaining': remaining, 'tier': user.get('subscription_tier', 'free')})
        elif parsed.path == '/api/dev/reseed_admins':
            # Convenience endpoint to force-refresh admin credentials.
            # Gated by ?admin_email= query param matching ADMIN_EMAIL env.
            admin_email_env = (os.environ.get('ADMIN_EMAIL') or '').lower()
            qs = parse_qs(parsed.query or '')
            provided = ((qs.get('admin_email') or [''])[0]).lower()
            if not admin_email_env or provided != admin_email_env:
                self._json(403, {'error': 'Forbidden — provide ?admin_email= matching ADMIN_EMAIL env'})
                return
            try:
                _seed_default_users()
                self._json(200, {'status': 'reseeded'})
            except Exception as e:
                self._json(500, {'error': f'seed failed: {e}'})
        elif parsed.path == '/api/admin/users':
            user = require_auth(self)
            if not user: return
            if user['role'] not in ('admin', 'super_admin'):
                self._json(403, {'error': 'Forbidden'})
                return
            try:
                users = auth_db.list_users_for_admin()
                self._json(200, users or [])
            except Exception:
                self._json(200, [])
        elif parsed.path == '/api/admin/users/trash':
            user = require_auth(self)
            if not user: return
            if user['role'] not in ('admin', 'super_admin'):
                self._json(403, {'error': 'Forbidden'})
                return
            try:
                users = auth_db.list_trashed_users()
                self._json(200, users or [])
            except Exception:
                self._json(200, [])
        elif parsed.path == '/api/admin/stats':
            user = require_auth(self)
            if not user: return
            if user['role'] not in ('admin', 'super_admin'):
                self._json(403, {'error': 'Forbidden'})
                return
            now = datetime.now()
            month_prefix = now.strftime('%Y-%m')
            warnings = []
            print(f"[/api/admin/stats] user={user.get('email')} mongo_alive={_mongo_alive()}", flush=True)

            # ── Lead list (Mongo primary, SQLite fallback) — never raises
            try:
                leads = read_all_leads_for_stats(limit=2000)
            except Exception as e:
                leads = []
                warnings.append(f'leads:{e}')

            # ── Total users — has its own try so a Mongo hiccup doesn't
            # zero-out the response
            try:
                user_count = auth_db.count_users()
            except Exception as e:
                user_count = 0
                warnings.append(f'count_users:{e}')

            # ── Qualified count from qualified_leads collection (source of truth
            # for the Qualified page). Replaces the in-memory statuses['qualified']
            # count which only catches leads with leads.status='qualified' — those
            # can drift out of sync if save_qualified_lead fails silently.
            qualified_count = 0
            try:
                if _mongo_alive():
                    qualified_count = mongo_db.get_db().qualified_leads.count_documents({})
                else:
                    qualified_count = len(leads_db.get_qualified_leads() or [])
            except Exception as e:
                warnings.append(f'qualified_count:{e}')

            # ── Role counts — separate try so one failure doesn't blank
            # out the other stats
            try:
                role_counts = auth_db.count_users_by_role()
            except Exception as e:
                role_counts = {}
                warnings.append(f'role_counts:{e}')

            # ── Aggregate (in-memory, can't fail on bad Mongo state)
            statuses = {}
            this_month = 0
            for l in (leads or []):
                try:
                    s = l.get('status', 'unknown')
                    statuses[s] = statuses.get(s, 0) + 1
                    d = (l.get('date') or '').strip()
                    if d.startswith(month_prefix):
                        this_month += 1
                except Exception:
                    continue

            note_parts = []
            if leads and len(leads) >= 2000:
                note_parts.append('capped at 2000 leads')
            if warnings:
                note_parts.append('partial: ' + '; '.join(warnings))
            note = ' · '.join(note_parts) if note_parts else None

            self._json(200, {
                'total_leads': len(leads or []),
                'total_users': user_count,
                'role_counts': role_counts,
                'statuses': statuses,
                'this_month': this_month,
                'month_label': now.strftime('%B %Y'),
                'qualified_total': qualified_count,
                'note': note,
            })
            print(f"[/api/admin/stats] total_leads={len(leads or [])} total_users={user_count} statuses={statuses} role_counts={role_counts} qualified_from_leads={statuses.get('qualified', 0)} qualified_total={qualified_count}", flush=True)
            return
        elif parsed.path == '/api/bookmarklet-extract':
            self._serve_bookmarklet_js()
        elif parsed.path == '/api/qualified/daily-files':
            files = []
            if os.path.exists(QUALIFIED_DIR):
                for fname in os.listdir(QUALIFIED_DIR):
                    if fname.endswith('.csv') and fname != 'qualified_leads.csv':
                        fpath = os.path.join(QUALIFIED_DIR, fname)
                        fsize = os.path.getsize(fpath)
                        with open(fpath, 'r', newline='', encoding='utf-8') as f:
                            row_count = sum(1 for _ in csv.DictReader(f))
                        files.append({
                            'filename': fname,
                            'date': fname.split('_')[0],
                            'day': fname.replace('.csv', '').split('_', 1)[1] if '_' in fname else '',
                            'records': row_count,
                            'size_bytes': fsize,
                        })
            self._json(200, sorted(files, key=lambda x: x['filename'], reverse=True))
        elif parsed.path == '/api/qualified/daily':
            params = parse_qs(parsed.query)
            req_date = params.get('date', [None])[0]
            if not req_date:
                self._json(400, {'error': 'date parameter required (YYYY-MM-DD)'})
                return
            if not os.path.exists(QUALIFIED_DIR):
                self._json(404, {'error': f'No daily file found for {req_date}'})
                return
            for fname in os.listdir(QUALIFIED_DIR):
                if fname.startswith(req_date) and fname.endswith('.csv'):
                    fpath = os.path.join(QUALIFIED_DIR, fname)
                    with open(fpath, 'r', newline='', encoding='utf-8') as f:
                        reader = csv.DictReader(f)
                        leads = [r for r in reader]
                    self._json(200, {'filename': fname, 'date': req_date, 'leads': leads})
                    return
            self._json(404, {'error': f'No daily file found for {req_date}'})
        elif parsed.path == '/api/user/preferences':
            user = require_auth(self)
            if not user: return
            config = leads_db.get_telegram_config(user['id'])
            tg_enabled = auth_db.get_telegram_notifications(user['id'])
            self._json(200, {
                'telegram_notifications': tg_enabled,
                'telegram_bot_token': config.get('bot_token') or '',
                'telegram_chat_id': config.get('chat_id') or '',
            })
        elif parsed.path == '/api/cookies/status':
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fb_cookies.json')
            exists = os.path.exists(path)
            count = 0
            if exists:
                try:
                    with open(path) as f:
                        count = len(json.load(f))
                except Exception:
                    pass
            # Mongo fallback (Render disk is ephemeral)
            if count == 0 and USE_MONGO and _mongo_alive():
                try:
                    db = mongo_db.get_db()
                    doc = db.kv_store.find_one({'_id': 'fb_cookies'})
                    if doc and doc.get('value'):
                        count = len(doc['value'])
                        exists = True
                except Exception:
                    pass
            self._json(200, {'cookies_exists': exists, 'cookies_count': count})
        elif parsed.path.startswith('/api/avatars/'):
            fname = os.path.basename(parsed.path)
            # Cloudinary first (URL redirect)
            if USE_MONGO and cloudinary_storage and cloudinary_storage.is_configured():
                user_id = fname.rsplit('.', 1)[0]
                url = cloudinary_storage.get_avatar_url(user_id)
                if url:
                    self.send_response(302)
                    self.send_header('Location', url)
                    self.send_header('Cache-Control', 'public, max-age=86400')
                    self._cors_headers()
                    self.end_headers()
                    return
            # Local file
            fpath = os.path.join(AVATAR_DIR, fname)
            content = None
            mime = 'image/jpeg'
            if os.path.exists(fpath):
                try:
                    with open(fpath, 'rb') as f:
                        content = f.read()
                except Exception:
                    content = None
            # Mongo fallback — survives Render restarts (no _mongo_alive() check:
            # get_user_by_id internally returns None if the DB handle doesn't exist yet)
            if content is None and USE_MONGO:
                try:
                    user_id = fname.rsplit('.', 1)[0]
                    u = mongo_db.get_user_by_id(user_id)
                    if u and u.get('avatar_data'):
                        import base64 as _b64
                        content = _b64.b64decode(u['avatar_data'])
                        mime = u.get('avatar_mime') or 'image/jpeg'
                        print(f'[avatar] served from Mongo for user {user_id} ({len(content)} bytes)', flush=True)
                except Exception as e:
                    print(f'[avatar] mongo fallback failed: {e}', flush=True)
            if content is None:
                self._json(404, {'error': 'Not found'})
                return
            ext = fname.split('.')[-1].lower()
            mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}.get(ext, mime)
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'public, max-age=86400')
            self._cors_headers()
            self.end_headers()
            self.wfile.write(content)
            return
        elif parsed.path.startswith('/assets/'):
            # Serve files from the project's assets/ directory (js, css, icons, etc.)
            rel = parsed.path[len('/assets/'):]
            # Prevent path traversal
            if '..' in rel or rel.startswith('/'):
                self._json(404, {'error': 'Not found'})
                return
            fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets', rel)
            if not os.path.exists(fpath) or not os.path.isfile(fpath):
                self._json(404, {'error': 'Not found'})
                return
            with open(fpath, 'rb') as f:
                content = f.read()
            ext = rel.split('.')[-1].lower()
            mime = {'js': 'application/javascript', 'css': 'text/css', 'png': 'image/png', 'svg': 'image/svg+xml', 'ico': 'image/x-icon', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp'}.get(ext, 'application/octet-stream')
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'public, max-age=3600')
            self._cors_headers()
            self.end_headers()
            self.wfile.write(content)
            return
        elif parsed.path.startswith('/static/'):
            filename = parsed.path.lstrip('/')
            self._serve_static(filename)
        else:
            self._json(404, {'error': 'Not found'})

    def _handle_avatar_upload(self):
        user = require_auth(self)
        if not user: return
        length = int(self.headers.get('Content-Length', 0))
        if length == 0:
            self._json(400, {'error': 'No file data'})
            return
        content_type = self.headers.get('Content-Type', '')
        raw = self.rfile.read(length)
        boundary = None
        for part in content_type.split(';'):
            part = part.strip()
            if part.startswith('boundary='):
                boundary = part[9:].strip()
                if boundary.startswith('"') and boundary.endswith('"'):
                    boundary = boundary[1:-1]
                break
        if not boundary:
            self._json(400, {'error': 'No boundary in Content-Type'})
            return
        delimiter = b'--' + boundary.encode()
        parts = raw.split(delimiter)
        for part in parts:
            if b'name="avatar"' in part:
                idx = part.find(b'\r\n\r\n')
                if idx > -1:
                    fdata = part[idx + 4:].rstrip(b'\r\n--')
                    public_url = None
                    # 1) Try Cloudinary first
                    if USE_MONGO and cloudinary_storage and cloudinary_storage.is_configured():
                        public_url = cloudinary_storage.upload_avatar(user['id'], fdata)
                        if public_url and USE_MONGO:
                            mongo_db.update_user(user['id'], {'avatar_url': public_url})
                    # 2) Local + Mongo persistence (Render disk is ephemeral,
                    #    so we MUST persist to Mongo to survive restarts)
                    if not public_url:
                        local_url = f'/api/avatars/{user["id"]}.jpg'
                        try:
                            os.makedirs(AVATAR_DIR, exist_ok=True)
                            fpath = os.path.join(AVATAR_DIR, f'{user["id"]}.jpg')
                            with open(fpath, 'wb') as fout:
                                fout.write(fdata)
                        except Exception as e:
                            print(f'[avatar] local save failed (non-fatal): {e}', flush=True)
                        # Persist binary in Mongo as base64 so it survives restart
                        if USE_MONGO:
                            try:
                                import base64
                                mongo_db.update_user(str(user['id']), {
                                    'avatar_url': local_url,
                                    'avatar_data': base64.b64encode(fdata).decode('ascii'),
                                    'avatar_mime': 'image/jpeg',
                                    'avatar_updated_at': mongo_db.now_iso(),
                                })
                                print(f'[avatar] saved avatar to Mongo for user {user["id"]} ({len(fdata)} bytes)', flush=True)
                            except Exception as e:
                                print(f'[avatar] mongo persist failed: {e}', flush=True)
                        elif auth_db and not USE_MONGO:
                            # SQLite fallback — save base64 alongside avatar_url
                            try:
                                import base64
                                auth_db.update_user_fields(user['id'],
                                    avatar_url=local_url,
                                    avatar_data=base64.b64encode(fdata).decode('ascii'),
                                    avatar_mime='image/jpeg')
                            except Exception as e:
                                print(f'[avatar] sqlite persist failed (col may not exist): {e}', flush=True)
                        public_url = local_url
                    self._json(200, {'status': 'uploaded', 'url': public_url})
                    return
        self._json(400, {'error': 'avatar field not found in upload'})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/auth/avatar':
            self._handle_avatar_upload()
            return
        data = self._read_body()

        if parsed.path == '/api/outreach':
            # Log a new outreach attempt (phone/WhatsApp/FB/email)
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'}); return
            page_url = (data.get('page_url') or '').strip()
            otype = (data.get('type') or '').strip()
            outcome = (data.get('outcome') or 'no_reply').strip()
            notes = (data.get('notes') or '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url is required'}); return
            if otype not in mongo_db.VALID_OUTREACH_TYPES:
                self._json(400, {'error': 'Invalid type. Must be one of: ' + ', '.join(sorted(mongo_db.VALID_OUTREACH_TYPES))}); return
            if outcome not in mongo_db.VALID_OUTREACH_OUTCOMES:
                self._json(400, {'error': 'Invalid outcome. Must be one of: ' + ', '.join(sorted(mongo_db.VALID_OUTREACH_OUTCOMES))}); return
            # Find qualified_lead_id for the page_url (so we can link logs → leads)
            qlead_id = None
            try:
                db = mongo_db.get_db()
                if db is not None:
                    qlead = db.qualified_leads.find_one({'page_url': page_url}, {'_id': 1})
                    if qlead and qlead.get('_id'):
                        qlead_id = str(qlead['_id'])
            except Exception:
                pass
            log = mongo_db.save_outreach_log(
                page_url=page_url,
                outreach_type=otype,
                outcome=outcome,
                notes=notes,
                user_id=user.get('id'),
                user_name=user.get('name', ''),
                qualified_lead_id=qlead_id,
            )
            if not log:
                self._json(500, {'error': 'Failed to save outreach log'}); return
            self._json(201, {'status': 'saved', 'log': mongo_db.serialize(log)})
            return
        if parsed.path == '/api/outreach/delete':
            # Delete an outreach log (owner-only unless admin)
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'}); return
            log_id = (data.get('id') or data.get('_id') or '').strip()
            if not log_id:
                self._json(400, {'error': 'id is required'}); return
            is_admin = user.get('role') in ('admin', 'super_admin')
            ok = mongo_db.delete_outreach_log(
                log_id,
                user_id=None if is_admin else user.get('id'),
                is_admin=is_admin,
            )
            if not ok:
                self._json(404, {'error': 'Log not found or not authorized'}); return
            self._json(200, {'status': 'deleted'})
            return

        if parsed.path == '/api/remarks':
            # Add a new standard-quality remark
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'}); return
            page_url = (data.get('page_url') or '').strip()
            text = (data.get('text') or '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url is required'}); return
            if not text:
                self._json(400, {'error': 'text is required'}); return
            if len(text) > 4000:
                self._json(400, {'error': 'text too long (max 4000 chars)'}); return
            qlead_id = None
            try:
                db = mongo_db.get_db()
                if db is not None:
                    qlead = db.qualified_leads.find_one({'page_url': page_url}, {'_id': 1})
                    if qlead and qlead.get('_id'):
                        qlead_id = str(qlead['_id'])
            except Exception:
                pass
            remark = mongo_db.save_qualified_remark(
                page_url=page_url,
                text=text,
                user_id=user.get('id'),
                user_name=user.get('name', ''),
                qualified_lead_id=qlead_id,
            )
            if not remark:
                self._json(500, {'error': 'Failed to save remark'}); return
            self._json(201, {'status': 'saved', 'remark': mongo_db.serialize(remark)})
            return

        if parsed.path == '/api/remarks/delete':
            # Delete a remark (owner-only unless admin)
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'}); return
            remark_id = (data.get('id') or data.get('_id') or '').strip()
            if not remark_id:
                self._json(400, {'error': 'id is required'}); return
            is_admin = user.get('role') in ('admin', 'super_admin')
            ok = mongo_db.delete_qualified_remark(
                remark_id,
                user_id=None if is_admin else user.get('id'),
                is_admin=is_admin,
            )
            if not ok:
                self._json(404, {'error': 'Remark not found or not authorized'}); return
            self._json(200, {'status': 'deleted'})
            return

        if parsed.path == '/api/lead':
            try:
                if data is None:
                    self._json(400, {'error': 'Invalid JSON'})
                    return
                user = require_auth(self)
                if not user:
                    return
                if not user.get('email_verified'):
                    self._json(403, {'error': 'Please verify your email before saving leads', 'verify_required': True})
                    return
                ok, remaining = can_extract_lead(user)
                if not ok:
                    self._json(403, {'error': f'Lead limit reached ({get_lead_limit(user)}). Upgrade to Pro for unlimited leads.', 'limit_reached': True, 'tier': user.get('subscription_tier', 'free')})
                    return
                ensure_csv()
                is_admin_or_super = user.get('role') in ('admin', 'super_admin')
                if is_admin_or_super:
                    if 'notify_telegram' in data:
                        user_notify = bool(data.get('notify_telegram'))
                    else:
                        user_notify = auth_db.get_telegram_notifications(user['id'])
                else:
                    user_notify = False
                data['_saved_by_name'] = user.get('name', '') or ''
                data['_saved_by_id'] = user.get('id', 0)
                data['saved_by_user_name'] = data['_saved_by_name']
                data['saved_by_user_id'] = data['_saved_by_id']
                is_new, msg = append_lead(data, notify_telegram=user_notify, user_id=user['id'])
                if msg == 'duplicate':
                    self._json(200, {'status': 'duplicate', 'message': 'Lead already exists, skipped'})
                elif is_new:
                    auth_db.increment_leads_used(user['id'])
                    self._json(201, {'status': 'saved', 'message': msg, 'leads_remaining': remaining - 1})
                else:
                    self._json(400, {'status': 'error', 'message': msg})
            except Exception as e:
                self._json(500, {'status': 'error', 'error': 'Save failed: ' + str(e)})
        elif parsed.path == '/api/lead/status':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            page_url = data.get('page_url', '').strip()
            new_status = data.get('status', '').strip().lower()
            follow_up = data.get('follow_up_date', '').strip()
            if not page_url or not new_status:
                self._json(400, {'error': 'page_url and status required'})
                return
            ok, msg = update_lead_status(page_url, new_status, follow_up, user_id=user['id'], is_admin=user.get('role') in ('admin', 'super_admin'), user_name=user.get('name', ''))
            if ok:
                self._json(200, {'status': 'updated', 'message': msg})
            else:
                self._json(400, {'error': msg})
        elif parsed.path == '/api/lead/update':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            is_admin = user.get('role') in ('admin', 'super_admin')
            ALLOWED_FIELDS = ('business_name', 'platform', 'category', 'followers',
                              'email', 'phone', 'website', 'has_website',
                              'address', 'last_post_date', 'notes',
                              'qualification_score')
            updates = {k: data[k] for k in ALLOWED_FIELDS if k in data}
            if not updates:
                self._json(400, {'error': 'no editable fields supplied'})
                return
            ok = mongo_db.update_lead_fields(page_url, user['id'], updates, is_admin=is_admin)
            if ok:
                self._json(200, {'status': 'updated', 'message': 'Lead saved'})
            else:
                self._json(404, {'error': 'Lead not found or no permission'})
        elif parsed.path == '/api/lead/contacted':
            # Toggle the independent 'contacted' flag on a lead. Coexists
            # with status (qualified/won/etc.) so both can show in history.
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            page_url = data.get('page_url', '').strip()
            contacted = bool(data.get('contacted', True))
            note = (data.get('note') or '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            is_admin = user.get('role') in ('admin', 'super_admin')
            print(f"[/api/lead/contacted] user={user.get('email')} url={page_url} contacted={contacted} note_len={len(note)}", flush=True)
            if _mongo_alive():
                ok = mongo_db.set_lead_contacted(page_url, contacted, user_id=user['id'], user_name=user.get('name', ''), is_admin=is_admin)
                print(f"[/api/lead/contacted] set_lead_contacted ok={ok}", flush=True)
                if ok:
                    try:
                        ev_id = mongo_db.log_status_change(page_url, 'contacted' if contacted else 'uncontacted', user['id'], user.get('name', ''), note=note, is_admin=is_admin)
                        print(f"[/api/lead/contacted] log_status_change ev_id={ev_id}", flush=True)
                    except Exception as e:
                        print(f"[/api/lead/contacted] log_status_change ERROR: {e}", flush=True)
                    self._json(200, {'status': 'ok', 'contacted': contacted})
                else:
                    self._json(404, {'error': 'Lead not found'})
            else:
                self._json(503, {'error': 'Mongo not available'})
        elif parsed.path == '/api/lead/status-history':
            user = require_auth(self)
            if not user: return
            params = parse_qs(parsed.query or '')
            page_url = (params.get('page_url', [None])[0]) or None
            is_admin = user.get('role') in ('admin', 'super_admin')
            user_filter = None if is_admin else user.get('id')
            if _mongo_alive():
                rows = mongo_db.list_status_history(page_url=page_url, user_id=user_filter, limit=200)
                self._json(200, [mongo_db.serialize(x) for x in rows])
            else:
                self._json(200, [])
        elif parsed.path == '/api/admin/dedupe-qualified':
            user = require_auth(self)
            if not user: return
            if user.get('role') not in ('admin', 'super_admin'):
                self._json(403, {'error': 'admin only'})
                return
            if _mongo_alive():
                removed = mongo_db.dedupe_qualified_leads()
                self._json(200, {'status': 'ok', 'duplicates_removed': removed})
            else:
                self._json(200, {'status': 'ok', 'duplicates_removed': 0})
        elif parsed.path == '/api/admin/backfill-qualified-by':
            user = require_auth(self)
            if not user: return
            if user.get('role') not in ('admin', 'super_admin'):
                self._json(403, {'error': 'admin only'})
                return
            if _mongo_alive():
                updated = mongo_db.backfill_qualified_by_names()
                self._json(200, {'status': 'ok', 'backfilled': updated})
            else:
                self._json(200, {'status': 'ok', 'backfilled': 0})
        elif parsed.path == '/api/lead/delete':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            ok, msg = trash_lead(page_url, user_id=user['id'])
            if not ok and is_admin:
                ok, msg = trash_lead(page_url, is_admin=True)
            if ok:
                self._json(200, {'status': 'trashed', 'message': 'Moved to Trash \u2014 recoverable', 'page_url': page_url})
            else:
                self._json(400, {'error': msg})
        elif parsed.path == '/api/lead/trash':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            ok, msg = trash_lead(page_url, user_id=user['id'])
            if not ok and is_admin:
                ok, msg = trash_lead(page_url, is_admin=True)
            if ok:
                self._json(200, {'status': 'trashed', 'message': 'Moved to Trash', 'page_url': page_url})
            else:
                self._json(400, {'error': msg})
        elif parsed.path == '/api/lead/disqualify':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            ok = mongo_db.disqualify_lead(page_url) if _mongo_alive() else False
            if ok:
                self._json(200, {'status': 'disqualified', 'message': 'Removed from qualified pipeline, still in History'})
            else:
                self._json(400, {'error': 'Lead not found in qualified pipeline'})
        elif parsed.path == '/api/lead/restore':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            ok, msg = restore_lead(page_url, user_id=user['id'])
            if not ok and is_admin:
                ok, msg = restore_lead(page_url, is_admin=True)
            if ok:
                self._json(200, {'status': 'restored', 'message': 'Recovered from Trash', 'page_url': page_url})
            else:
                self._json(400, {'error': msg})
        elif parsed.path == '/api/lead/purge':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            ok, msg = purge_lead(page_url, user_id=user['id'])
            if not ok and is_admin:
                ok, msg = purge_lead(page_url, is_admin=True)
            if ok:
                self._json(200, {'status': 'purged', 'message': 'Permanently deleted', 'page_url': page_url})
            else:
                self._json(400, {'error': msg})
        elif parsed.path == '/api/lead/bulk-trash':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_urls = data.get('page_urls', [])
            if not isinstance(page_urls, list) or not page_urls:
                self._json(400, {'error': 'page_urls must be a non-empty list'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            moved = []
            failed = []
            for url in page_urls:
                url = (url or '').strip()
                if not url:
                    continue
                ok, msg = trash_lead(url, user_id=user['id'])
                if not ok and is_admin:
                    ok, msg = trash_lead(url, is_admin=True)
                if ok:
                    moved.append(url)
                else:
                    failed.append({'page_url': url, 'reason': msg})
            self._json(200, {'status': 'ok', 'moved_count': len(moved), 'failed_count': len(failed), 'moved': moved, 'failed': failed})
        elif parsed.path == '/api/lead/bulk-restore':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_urls = data.get('page_urls', [])
            if not isinstance(page_urls, list) or not page_urls:
                self._json(400, {'error': 'page_urls must be a non-empty list'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            restored = []
            failed = []
            for url in page_urls:
                url = (url or '').strip()
                if not url:
                    continue
                ok, msg = restore_lead(url, user_id=user['id'])
                if not ok and is_admin:
                    ok, msg = restore_lead(url, is_admin=True)
                if ok:
                    restored.append(url)
                else:
                    failed.append({'page_url': url, 'reason': msg})
            self._json(200, {'status': 'ok', 'restored_count': len(restored), 'failed_count': len(failed), 'restored': restored, 'failed': failed})
        elif parsed.path == '/api/lead/bulk-purge':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_urls = data.get('page_urls', [])
            if not isinstance(page_urls, list) or not page_urls:
                self._json(400, {'error': 'page_urls must be a non-empty list'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            purged = []
            failed = []
            for url in page_urls:
                url = (url or '').strip()
                if not url:
                    continue
                ok, msg = purge_lead(url, user_id=user['id'])
                if not ok and is_admin:
                    ok, msg = purge_lead(url, is_admin=True)
                if ok:
                    purged.append(url)
                else:
                    failed.append({'page_url': url, 'reason': msg})
            self._json(200, {'status': 'ok', 'purged_count': len(purged), 'failed_count': len(failed), 'purged': purged, 'failed': failed})
        elif parsed.path == '/api/lead/bulk-delete':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            page_urls = data.get('page_urls', [])
            if not isinstance(page_urls, list) or not page_urls:
                self._json(400, {'error': 'page_urls must be a non-empty list'})
                return
            is_admin = user['role'] in ('admin', 'super_admin')
            moved = []
            failed = []
            for url in page_urls:
                url = (url or '').strip()
                if not url:
                    continue
                ok, msg = trash_lead(url, user_id=user['id'])
                if not ok and is_admin:
                    ok, msg = trash_lead(url, is_admin=True)
                if ok:
                    moved.append(url)
                else:
                    failed.append({'page_url': url, 'reason': msg})
            self._json(200, {'status': 'ok', 'deleted_count': len(moved), 'failed_count': len(failed), 'deleted': moved, 'failed': failed, 'note': 'Moved to Trash \u2014 recoverable from /trash'})
        elif parsed.path == '/api/lead/action':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            action = data.get('action', '').strip().lower()
            name = data.get('business_name', '').strip()
            if not action or not name:
                self._json(400, {'error': 'action and business_name required'})
                return
            if action not in ('qualify', 'disqualify', 'demo'):
                self._json(400, {'error': "action must be qualify, disqualify, or demo"})
                return

            is_admin = user.get('role') in ('admin', 'super_admin')
            lead = _find_lead_by_name(name, user_id=user['id'], is_admin=is_admin)
            if not lead:
                self._json(404, {'error': f'Lead "{name}" not found'})
                return

            page_url = lead.get('page_url', '').strip()

            if action == 'qualify':
                ok, msg = update_lead_status(page_url, 'qualified', user_id=user['id'], is_admin=user.get('role') in ('admin', 'super_admin'), user_name=user.get('name', ''))
                if ok:
                    self._json(200, {'status': 'qualified', 'message': f'\u2705 {lead["business_name"]} qualified & saved to vault'})
                else:
                    self._json(400, {'error': msg})
            elif action == 'disqualify':
                ok = mongo_db.disqualify_lead(page_url) if _mongo_alive() else False
                if ok:
                    self._json(200, {'status': 'disqualified', 'message': f'\u274c {lead["business_name"]} removed from qualified pipeline'})
                else:
                    self._json(400, {'error': 'Lead not found in qualified pipeline'})
            elif action == 'demo':
                n = lead.get('business_name', '') or lead.get('name', '')
                p = lead.get('phone', '')
                cat = lead.get('category', '')
                addr = lead.get('address', '')
                _generate_and_send_demo(TELEGRAM_CHAT_ID, TELEGRAM_THREAD_ID, lead, n, p, cat, addr)
                self._json(200, {'status': 'demo_generated', 'message': f'\U0001F310 Demo for {n} sent to Dashboard'})
        # \u2500\u2500 F-Commerce POST / DELETE endpoints \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        elif parsed.path == '/api/fcommerce/lead':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            ok, msg, result = _save_fcommerce_lead(data)
            if msg == 'duplicate':
                self._json(200, {'status': 'duplicate', 'message': 'F-Commerce lead already exists'})
            elif msg.startswith('score_too_low'):
                self._json(400, {
                    'status': 'rejected',
                    'message': msg,
                    'warning': 'Lead rejected \u2014 score below 6. Improve website status, followers, or post recency to qualify.'
                })
            elif ok:
                self._json(201, {
                    'status': 'saved',
                    'message': msg,
                    'lead': result,
                })
            else:
                self._json(400, {'status': 'error', 'message': msg})
        elif parsed.path == '/api/fcommerce/lead/delete':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            page_url = data.get('page_url', '').strip()
            if not page_url:
                self._json(400, {'error': 'page_url required'})
                return
            ok, msg = _delete_fcommerce_lead(page_url)
            if ok:
                self._json(200, {'status': 'deleted', 'message': msg})
            else:
                self._json(400, {'error': msg})
        # \u2500\u2500 Lead Gen Outreach \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        elif parsed.path == '/api/outreach':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            text = data.get('text', '').strip()
            if not text:
                self._json(400, {'error': 'text (lead card) required'})
                return
            intent = data.get('intent', '').strip().lower()
            print(f"\n{'='*60}", flush=True)
            print(f"OUTREACH: Lead card received ({len(text)} chars)", flush=True)
            if intent:
                print(f"  Intent provided: {intent}", flush=True)
            print(f"{'='*60}", flush=True)
            # Parse + ask \u2014 do NOT auto-execute unless intent is clearly demo
            result = lead_gen_outreach.process_lead_init(text, intent=intent)
            if result.get('error') == 'NETLIFY_TOKEN_REQUIRED':
                self._json(412, {'status': 'token_required', 'message': result.get('message', '')})
            elif result.get('success') and result.get('netlify_url'):
                self._json(200, {
                    'status': 'deployed',
                    'netlify_url': result['netlify_url'],
                    'build_time': result['build_time'],
                    'business_name': result.get('lead', {}).get('business_name', ''),
                })
            elif result.get('success') and result.get('lead_id'):
                self._json(202, {
                    'status': 'pending',
                    'lead_id': result['lead_id'],
                    'business_name': result.get('lead', {}).get('business_name', ''),
                    'message': 'Lead received. Choose action: POST /api/outreach/action with lead_id and action (demo/outreach/qualify/all)',
                })
            else:
                self._json(400, {
                    'status': 'error',
                    'error': result.get('error', 'Could not parse lead card'),
                })
        elif parsed.path == '/api/outreach/action':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            lead_id = data.get('lead_id', '').strip()
            action = data.get('action', '').strip().lower()
            if not lead_id or not action:
                self._json(400, {'error': 'lead_id and action required'})
                return
            print(f"OUTREACH ACTION: {action} for lead {lead_id}", flush=True)
            result = lead_gen_outreach.execute_lead_action(lead_id, action)
            if result.get('error') == 'NETLIFY_TOKEN_REQUIRED':
                self._json(412, {'status': 'token_required', 'message': result.get('message', '')})
            elif result.get('success'):
                self._json(200, result)
            else:
                self._json(400, {'status': 'error', 'error': result.get('error', 'Unknown error')})
        elif parsed.path == '/api/outreach/token':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            token = data.get('token', '').strip()
            if not token:
                self._json(400, {'error': 'token required'})
                return
            lead_gen_outreach.set_netlify_token(token)
            self._json(200, {'status': 'saved', 'message': 'Netlify token saved to .env'})
        elif parsed.path == '/api/outreach/audit':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            url = data.get('url', '').strip()
            coverage = data.get('coverage', 'quick').strip()
            if not url:
                self._json(400, {'error': 'url is required'})
                return
            _tg_send(f"\U0001F50D <b>Auditing website...</b>\n<code>{h(url)}</code>")
            audit = lead_gen_outreach.audit_website(url, coverage)
            name = data.get('name', url)
            msg = lead_gen_outreach.format_audit_result(name, audit)
            _tg_send(msg, disable_preview=False)
            if audit['success']:
                self._json(200, {
                    'status': 'complete',
                    'url': url,
                    'time': audit.get('time', '?'),
                    'report_preview': audit['report'][:500],
                })
            else:
                self._json(400, {
                    'status': 'error',
                    'error': audit['error'],
                })
        elif parsed.path == '/api/linkedin/save':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            name = data.get('name', '').strip()
            url = data.get('url', '').strip()
            if not name or not url:
                self._json(400, {'error': 'name and url required'})
                return
            os.makedirs(os.path.dirname(LINKEDIN_CSV_PATH), exist_ok=True)
            existing_urls = set()
            if os.path.exists(LINKEDIN_CSV_PATH):
                with open(LINKEDIN_CSV_PATH, 'r', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        u = row.get('url', '').strip()
                        if u:
                            existing_urls.add(u)
            if url in existing_urls:
                self._json(200, {'status': 'duplicate', 'message': 'Lead already exists'})
                return
            row = {col: '' for col in LINKEDIN_COLUMNS}
            row['date'] = datetime.now().isoformat()
            row['source'] = 'linkedin_google_dork'
            row['status'] = 'new'
            matched = data.get('matched_products', [])
            if isinstance(matched, list):
                row['matched_products'] = '|'.join(matched)
            else:
                row['matched_products'] = str(matched)
            for key in LINKEDIN_COLUMNS:
                if key in data and data[key] not in (None, ''):
                    row[key] = str(data[key])
            file_exists = os.path.exists(LINKEDIN_CSV_PATH) and os.path.getsize(LINKEDIN_CSV_PATH) > 0
            with open(LINKEDIN_CSV_PATH, 'a', newline='', encoding='utf-8') as f:
                writer = csv.DictWriter(f, fieldnames=LINKEDIN_COLUMNS)
                if not file_exists:
                    writer.writeheader()
                writer.writerow(row)
            kb_score = data.get('kb_score', 0)
            try:
                score_val = float(kb_score)
            except (ValueError, TypeError):
                score_val = 0
            if score_val >= 8.0:
                token = TELEGRAM_TOKEN
                if token:
                    msg = f"\U0001F525 HIGH SCORE LinkedIn Lead: {name} | {data.get('headline', '')} | Score: {kb_score}/10\n\U0001F517 {url}"
                    try:
                        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=10)
                    except Exception:
                        pass
            self._json(201, {'status': 'ok', 'saved': name, 'score': kb_score})
        elif parsed.path == '/api/extract-facebook':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            fb_url = data.get('url', '').strip()
            if not fb_url or 'facebook.com' not in fb_url:
                self._json(400, {'error': 'Valid Facebook URL required'})
                return
            try:
                # Playwright only — fast (~20-30s). For missing fields, user clicks "Try Apify" or fills manual.
                result = _extract_facebook_page(fb_url)
                if result is not None:
                    result['source'] = 'playwright'
                self._json(200, {'ok': True, 'data': result})
            except Exception as e:
                self._json(500, {'ok': False, 'error': str(e)})
        elif parsed.path == '/api/extract-facebook/apify':
            # Slower but more reliable — uses FB-internal API via Apify
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            fb_url = data.get('url', '').strip()
            if not fb_url or 'facebook.com' not in fb_url:
                self._json(400, {'error': 'Valid Facebook URL required'})
                return
            if not APIFY_API_KEY:
                self._json(503, {'ok': False, 'error': 'APIFY_API_KEY not set on server. Add it in Render dashboard → Environment.'})
                return
            result = _extract_via_apify(fb_url, timeout=60)
            if result is None:
                self._json(500, {'ok': False, 'error': 'Apify extraction failed or timed out. Check server logs.'})
                return
            result['source'] = 'apify'
            self._json(200, {'ok': True, 'data': result})
        elif parsed.path == '/api/extract-facebook/manual':
            # Manual save with user-supplied fields
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            url = data.get('url', '').strip()
            if not url:
                self._json(400, {'error': 'url required'})
                return
            result = {
                'url': url,
                'business_name': data.get('business_name', '').strip(),
                'category': data.get('category', '').strip(),
                'followers': data.get('followers', '').strip(),
                'email': data.get('email', '').strip(),
                'phone': data.get('phone', '').strip(),
                'website': data.get('website', '').strip(),
                'has_website': bool(data.get('website', '').strip()),
                'address': data.get('address', '').strip(),
                'last_post_date': data.get('last_post_date', '').strip(),
                'qualification_score': 5,
                'source': 'manual',
            }
            self._json(200, {'ok': True, 'data': result})
        elif parsed.path == '/api/extract-instagram':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            ig_url = data.get('url', '').strip()
            if not ig_url or 'instagram.com' not in ig_url:
                self._json(400, {'error': 'Valid Instagram URL required'})
                return
            try:
                result = _extract_instagram_page(ig_url)
                self._json(200, {'ok': True, 'data': result})
            except Exception as e:
                self._json(500, {'ok': False, 'error': str(e)})
        # \u2500\u2500 Auth POST endpoints \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        elif parsed.path == '/api/auth/register':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            try:
                name = data.get('name', '').strip()
                email = data.get('email', '').strip().lower()
                password = data.get('password', '')
                if not name or not email or not password:
                    self._json(400, {'error': 'name, email, and password required'})
                    return
                if len(password) < 6:
                    self._json(400, {'error': 'Password must be at least 6 characters'})
                    return
                if auth_db.email_exists(email):
                    self._json(409, {'error': 'Email already registered'})
                    return
                h, salt = hash_password(password)
                role = 'admin' if os.environ.get('ADMIN_EMAIL', '').lower() == email else 'user'
                user_id = auth_db.create_user(name, email, h, salt, role=role)
                if not user_id:
                    self._json(500, {'error': 'Failed to create user'})
                    return
                token = create_session(user_id)
                if not token:
                    self._json(500, {'error': 'Failed to create session'})
                    return
                self._json(201, {'token': token,
                                 'user': {'id': str(user_id), 'name': name, 'email': email, 'role': role,
                                          'email_verified': True},
                                 'message': 'Account created.'})
            except Exception as e:
                print(f"[auth] Register failed: {e}", flush=True)
                import traceback
                traceback.print_exc()
                self._json(500, {'error': 'Registration failed'})
        elif parsed.path == '/api/auth/verify-email':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user = require_auth(self)
            if not user: return
            code = data.get('code', '').strip()
            if not code:
                self._json(400, {'error': 'Verification code required'})
                return
            stored_code, expires_str = auth_db.get_verification_code(user['id'])
            if not stored_code:
                self._json(400, {'error': 'No verification pending'})
                return
            if stored_code == 'verified':
                self._json(200, {'status': 'already_verified'})
                return
            if stored_code != code:
                self._json(400, {'error': 'Invalid verification code'})
                return
            if expires_str:
                try:
                    if float(expires_str) < time.time():
                        self._json(400, {'error': 'Verification code expired. Request a new one.'})
                        return
                except Exception:
                    pass
            auth_db.update_user_fields(user['id'], email_verified=1, verification_code='verified')
            self._json(200, {'status': 'verified'})
        elif parsed.path == '/api/auth/resend-verification':
            user = require_auth(self)
            if not user: return
            if user.get('email_verified'):
                self._json(200, {'status': 'already_verified'})
                return
            code = ''.join(secrets.choice(string.digits) for _ in range(6))
            exp = str(datetime.now().timestamp() + 600)
            auth_db.set_verification_code(user['id'], code, exp)
            sent = send_verification_email(user['email'], code)
            self._json(200, {'status': 'resent' if sent else 'failed', 'message': 'Check your email' if sent else 'Failed to send. Try again later.'})
        elif parsed.path == '/api/auth/leads-remaining':
            user = require_auth(self)
            if not user: return
            limit = get_lead_limit(user)
            remaining = max(0, limit - user['leads_used'])
            self._json(200, {'leads_used': user['leads_used'], 'leads_limit': limit, 'leads_remaining': remaining, 'tier': user.get('subscription_tier', 'free')})
        elif parsed.path == '/api/auth/login':
            client_ip = self.client_address[0]
            now = time.time()
            if client_ip in _login_attempts:
                cnt, first = _login_attempts[client_ip]
                if now - first > LOGIN_RATE_WINDOW:
                    _login_attempts[client_ip] = [1, now]
                elif cnt >= LOGIN_RATE_LIMIT:
                    self._json(429, {'error': 'Too many login attempts. Try again in 15 minutes.'})
                    return
                else:
                    _login_attempts[client_ip][0] = cnt + 1
            else:
                _login_attempts[client_ip] = [1, now]
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            email = data.get('email', '').strip().lower()
            password = data.get('password', '')
            if not email or not password:
                self._json(400, {'error': 'Email and password required'})
                return
            row = auth_db.get_user_by_email(email)
            if not row:
                self._json(401, {'error': 'Invalid email or password'})
                return
            if not verify_password(password, row.get('password_hash', ''), row.get('password_salt', '')):
                self._json(401, {'error': 'Invalid email or password'})
                return
            _login_attempts.pop(client_ip, None)
            print(f"[auth] LOGIN success: user={row['id']} email={email}", flush=True)
            token = create_session(row['id'])
            if not token:
                print(f"[auth] Login FAILED: session creation returned None", flush=True)
                self._json(500, {'error': 'Failed to create session'})
                return
            print(f"[auth] Login response: token={token[:20]}... user={row.get('name')}", flush=True)
            self._json(200, {'token': token, 'user': {
                'id': row['id'], 'name': row.get('name'), 'email': row.get('email'),
                'role': row.get('role'), 'email_verified': bool(row.get('email_verified')),
                'leads_used': int(row.get('leads_used') or 0),
                'subscription_tier': row.get('subscription_tier') or 'free',
            }})
        elif parsed.path == '/api/auth/refresh':
            user = require_auth(self)
            if not user: return
            new_token = create_session(user['id'])
            if not new_token:
                self._json(500, {'error': 'Failed to create token'})
                return
            user['email_verified'] = bool(user.get('email_verified'))
            self._json(200, {'token': new_token, 'user': user})
        elif parsed.path == '/api/auth/extension-token':
            self._json(200, {
                'instructions': 'GET your bearer token from /api/auth/refresh once, then paste into the extension popup to authorize it.',
                'how_to': 'In your browser, after logging into the web app, open DevTools and run: localStorage.getItem("token"). Paste that value into the extension popup.'
            })
            return
        elif parsed.path == '/api/user/preferences':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            tg = data.get('telegram_notifications')
            if tg is None:
                self._json(400, {'error': 'telegram_notifications required'})
                return
            auth_db.update_user_fields(user['id'], telegram_notifications=1 if tg else 0)
            self._json(200, {'telegram_notifications': bool(tg)})
        elif parsed.path == '/api/user/telegram-bot':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            bot_token = (data.get('bot_token') or '').strip()
            chat_id = (data.get('chat_id') or '').strip()
            leads_db.update_telegram_config(user['id'], bot_token, chat_id)
            self._json(200, {'status': 'saved'})
        elif parsed.path == '/api/cookies/facebook':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            cookies = data.get('cookies', [])
            if not isinstance(cookies, list) or len(cookies) == 0:
                self._json(400, {'error': 'cookies must be a non-empty array'})
                return
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fb_cookies.json')
            # 1) Local file (fast path)
            try:
                with open(path, 'w') as f:
                    json.dump(cookies, f)
            except Exception as e:
                print(f"[cookies] local save failed (will persist to Mongo): {e}", flush=True)
            # 2) Mongo (survives Render restarts)
            if USE_MONGO and _mongo_alive():
                try:
                    db = mongo_db.get_db()
                    db.kv_store.update_one(
                        {'_id': 'fb_cookies'},
                        {'$set': {'value': cookies, 'updated_at': mongo_db.now_iso(), 'updated_by': user['id']}},
                        upsert=True
                    )
                    print(f"[cookies] persisted {len(cookies)} FB cookies to Mongo", flush=True)
                except Exception as e:
                    print(f"[cookies] mongo persist failed: {e}", flush=True)
            elif auth_db and auth_db.is_ready if hasattr(auth_db, 'is_ready') else True:
                # SQLite fallback — would need a kv table, skip for now (data still saved locally)
                pass
            global _FB_COOKIES_CACHE
            _FB_COOKIES_CACHE = None
            print(f"[cookies] saved {len(cookies)} cookies", flush=True)
            self._json(200, {'status': 'saved', 'count': len(cookies)})
        elif parsed.path == '/api/auth/logout':
            self._json(200, {'status': 'logged_out'})
        elif parsed.path == '/api/auth/profile':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            name = data.get('name', '').strip()
            email = data.get('email', '').strip().lower()
            if not name:
                self._json(400, {'error': 'Name is required'})
                return
            if email and email != user.get('email', '').lower():
                if auth_db.email_exists(email, exclude_uid=user['id']):
                    self._json(409, {'error': 'Email already in use'})
                    return
            fields = {'name': name}
            if email:
                fields['email'] = email
            auth_db.update_user_fields(user['id'], **fields)
            self._json(200, {'status': 'updated', 'user': {'name': name, 'email': email or user.get('email')}})
        elif parsed.path == '/api/auth/forgot-password':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            email = data.get('email', '').strip().lower()
            if not email:
                self._json(400, {'error': 'Email required'})
                return
            row = auth_db.get_user_by_email(email)
            if not row:
                self._json(200, {'status': 'sent', 'message': 'If that email is registered, a reset link has been sent.'})
                return
            token = secrets.token_hex(32)
            exp = str(time.time() + 3600)
            auth_db.update_user_fields(row['id'], password_reset_token=token, password_reset_expires=exp)
            host = self.headers.get('Host', 'localhost:8800')
            sent = send_reset_email(email, token, host)
            self._json(200, {'status': 'sent' if sent else 'failed', 'message': 'If that email is registered, a reset link has been sent.' if sent else 'Failed to send email. Try again later.'})
        elif parsed.path == '/api/auth/reset-password':
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            token = data.get('token', '').strip()
            new_password = data.get('new_password', '')
            if not token or not new_password:
                self._json(400, {'error': 'token and new_password required'})
                return
            if len(new_password) < 6:
                self._json(400, {'error': 'Password must be at least 6 characters'})
                return
            row = auth_db.get_user_by_reset_token(token)
            if not row:
                self._json(400, {'error': 'Invalid or expired reset token'})
                return
            expires = row.get('password_reset_expires')
            try:
                if not expires or float(expires) < time.time():
                    self._json(400, {'error': 'Reset token expired. Request a new one.'})
                    return
            except Exception:
                self._json(400, {'error': 'Invalid token expiry'})
                return
            h, salt = hash_password(new_password)
            auth_db.update_password(row['id'], h, salt)
            self._json(200, {'status': 'reset', 'message': 'Password updated successfully.'})
        elif parsed.path == '/api/auth/change-password':
            user = require_auth(self)
            if not user: return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            old_password = data.get('old_password', '')
            new_password = data.get('new_password', '')
            if not old_password or not new_password:
                self._json(400, {'error': 'old_password and new_password required'})
                return
            if len(new_password) < 6:
                self._json(400, {'error': 'New password must be at least 6 characters'})
                return
            row = auth_db.get_user_by_id(user['id'])
            if not row or not verify_password(old_password, row.get('password_hash', ''), row.get('password_salt', '')):
                self._json(401, {'error': 'Current password is incorrect'})
                return
            h, salt = hash_password(new_password)
            auth_db.update_password(user['id'], h, salt)
            self._json(200, {'status': 'password_updated'})
        elif parsed.path == '/api/admin/users/delete':
            user = require_auth(self)
            if not user: return
            if user['role'] not in ('admin', 'super_admin'):
                self._json(403, {'error': 'Forbidden'})
                return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user_id = data.get('user_id')
            if not user_id:
                self._json(400, {'error': 'user_id required'})
                return
            if str(user_id) == str(user['id']):
                self._json(400, {'error': 'Cannot delete yourself'})
                return
            target = auth_db.get_user_by_id(user_id)
            if not target:
                self._json(404, {'error': 'User not found'})
                return
            target_role = target.get('role')
            if user['role'] == 'admin' and target_role not in ('user', 'pro'):
                self._json(403, {'error': 'Admins can only remove regular users'})
                return
            try:
                auth_db.delete_user(user_id)
                self._json(200, {'status': 'deleted', 'message': 'User moved to trash'})
            except Exception as e:
                self._json(500, {'error': 'Delete failed: ' + str(e)})
        elif parsed.path == '/api/admin/users/restore':
            user = require_auth(self)
            if not user: return
            if user['role'] not in ('admin', 'super_admin'):
                self._json(403, {'error': 'Forbidden'})
                return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            user_id = data.get('user_id')
            if not user_id:
                self._json(400, {'error': 'user_id required'})
                return
            try:
                auth_db.restore_user(user_id)
                self._json(200, {'status': 'restored', 'message': 'User restored'})
            except Exception as e:
                self._json(500, {'error': 'Restore failed: ' + str(e)})
        elif parsed.path == '/api/admin/users/role':
            user = require_auth(self)
            if not user: return
            if user['role'] not in ('admin', 'super_admin'):
                self._json(403, {'error': 'Forbidden'})
                return
            if data is None:
                self._json(400, {'error': 'Invalid JSON'})
                return
            target_id = data.get('user_id')
            new_role = data.get('role')
            if not target_id or new_role not in ('user', 'pro', 'admin', 'super_admin'):
                self._json(400, {'error': 'Invalid user_id or role'})
                return
            if str(target_id) == str(user['id']):
                self._json(400, {'error': 'Cannot change your own role'})
                return
            target = auth_db.get_user_by_id(target_id)
            if not target:
                self._json(404, {'error': 'User not found'})
                return
            target_curr_role = target.get('role')
            if user['role'] == 'admin':
                if target_curr_role not in ('user', 'pro') or new_role not in ('user', 'pro'):
                    self._json(403, {'error': 'Admins can only toggle users between user and pro'})
                    return
            try:
                auth_db.update_user_fields(target_id, role=new_role)
                self._json(200, {'status': 'updated', 'message': 'Role updated to ' + new_role})
            except Exception as e:
                self._json(500, {'error': 'Role change failed: ' + str(e)})
        else:
            self._json(404, {'error': 'Not found'})


# \u2500\u2500 Telegram Polling (incoming message handler) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
BOT_API = os.environ.get('TELEGRAM_BOT_API', 'https://api.telegram.org/bot')
_last_update_offset = 0


def send_xlsx_document(chat_id, thread_id, xlsx_bytes, filename, caption):
    token = TELEGRAM_TOKEN
    if not token:
        return False
    try:
        url = f"{BOT_API}{token}/sendDocument"
        files = {'document': (filename, io.BytesIO(xlsx_bytes), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        data = {
            'chat_id': chat_id,
            'message_thread_id': thread_id,
            'caption': caption,
            'parse_mode': 'HTML',
        }
        resp = requests.post(url, data=data, files=files, timeout=30)
        ok = resp.json().get('ok', False)
        if ok:
            print(f"  XLSX sent: {filename} ({len(xlsx_bytes)} bytes)", flush=True)
        else:
            print(f"  sendDocument failed: {resp.json()}", flush=True)
        return ok
    except Exception as e:
        print(f"  sendDocument error: {e}", flush=True)
        return False


def get_last_n_leads_csv(n):
    today_path = get_daily_qualified_path()
    sources = []

    if os.path.exists(today_path):
        sources.append(('daily', today_path, "Today's Qualified Leads"))
    if os.path.exists(QUALIFIED_CSV_PATH):
        sources.append(('qualified', QUALIFIED_CSV_PATH, 'Qualified Leads (all-time)'))
    if os.path.exists(CSV_PATH):
        sources.append(('all', CSV_PATH, 'Lead Vault (all extracted)'))

    for label, path, title in sources:
        with open(path, 'r', newline='', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        if rows:
            last_n = rows[-n:]
            with open(path, 'r', newline='') as f:
                raw_header = f.readline().strip()
            fieldnames = [fn.strip().strip('"') for fn in raw_header.split(',')]
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
            writer.writeheader()
            writer.writerows(last_n)
            csv_content = out.getvalue()
            xlsx_bytes = csv_to_xlsx_bytes(
                csv_content,
                sheet_name=title[:31],
                report_title=title,
                source_label=os.path.basename(path),
                report_meta={'Top N': f'last {n} rows'},
            )
            return xlsx_bytes, label
    return None, None


def send_telegram_text(chat_id, thread_id, text):
    token = TELEGRAM_TOKEN
    if not token:
        return
    try:
        requests.post(f"{BOT_API}{token}/sendMessage", json={
            'chat_id': chat_id,
            'message_thread_id': thread_id,
            'text': text,
        }, timeout=10)
    except Exception as e:
        print(f"  sendMessage error: {e}", flush=True)


def get_today_leads():
    today = datetime.now().strftime('%Y-%m-%d')
    day_name = datetime.now().strftime('%A')
    daily_path = os.path.join(QUALIFIED_DIR, f'{today}_{day_name}.csv')

    if os.path.exists(daily_path):
        with open(daily_path, 'r', newline='', encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        return rows, daily_path

    if os.path.exists(CSV_PATH):
        rows = []
        with open(CSV_PATH, 'r', newline='', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get('date', '').strip().startswith(today):
                    rows.append(row)
        return rows, CSV_PATH

    return [], None


CIRCLED_NUMS = ['\u2460', '\u2461', '\u2462', '\u2463', '\u2464', '\u2465', '\u2466', '\u2467', '\u2468', '\u2469',
                '\u246a', '\u246b', '\u246c', '\u246d', '\u246e', '\u246f', '\u2470', '\u2471', '\u2472', '\u2473']


def _has_real_website(row):
    hw = row.get('has_website', '').strip().lower()
    website = row.get('website', '').strip().lower()
    if hw != 'true' or not website:
        return False
    social_domains = ('tiktok.com', 'instagram.com', 'facebook.com', 'twitter.com',
                      'x.com', 'linkedin.com', 'youtube.com', 'youtu.be',
                      'pinterest.com', 'snapchat.com', 'threads.net')
    return not any(d in website for d in social_domains)


def format_today_count(rows):
    if not rows:
        return "No leads found today."

    today = datetime.now()
    date_str = today.strftime('%Y-%m-%d')
    month_day = today.strftime('%b %d')

    daily_path = os.path.join(QUALIFIED_DIR, f'{date_str}_{today.strftime("%A")}.csv')
    daily_path_abs = os.path.abspath(daily_path)

    lines = [
        '\U0001f4bb terminal',
        f'grep "^{date_str}" {daily_path_abs}',
        '',
        f'{len(rows)} leads today ({month_day}):',
        '',
    ]

    hot_count = 0
    for i, row in enumerate(rows):
        num = CIRCLED_NUMS[i] if i < len(CIRCLED_NUMS) else f'{i + 1}.'
        name = row.get('business_name', 'Unknown').strip() or 'Unknown'
        raw_date = row.get('date', '').strip()
        raw_qat = row.get('qualified_at', '').strip()
        found_time = raw_qat if not raw_date or len(raw_date) <= 10 else raw_date
        platform = row.get('platform', 'facebook').strip() or 'facebook'
        phone = row.get('phone', '').strip()
        phone_display = phone if phone else ''

        has_site = _has_real_website(row)
        if has_site:
            site_status = 'true'
        else:
            site_status = '\u274c no website'
            hot_count += 1

        lines.append(f'{num} {name} | {found_time} | {platform} | {site_status} | {phone_display}')

    lines.append('')
    lines.append(f'\U0001f525 {hot_count} hot leads (no website). Anything you want to do with these?')

    return '\n'.join(lines)


SMART_HUNT_SCRIPT = os.path.join(os.path.dirname(__file__), 'smart_hunt.py')
_pending_hunt = {}
_last_hunt_summary = {}


def _parse_hunt_output(stdout):
    lines = stdout.strip().split('\n')
    summary = []
    urls = []
    in_separator = False
    for line in lines:
        s = line.strip()
        if s.startswith('==='):
            in_separator = not in_separator
            continue
        if s.startswith('[') and '/22]' in s and '|' in s and 'http' in s:
            for p in s.split(' | '):
                if p.strip().startswith('http'):
                    urls.append(p.strip().rstrip('/'))
        elif any(k in s for k in ('Smart Hunt Complete', 'URLs found', 'Enriched', 'Saved leads', 'PREMIUM', 'HIGH', 'MEDIUM', 'Time', '\U0001F525', '\u2b50', '\U0001F7E1', '\u23ed')):
            summary.append(s)
    result = '\n'.join(summary)
    if urls:
        result += '\n\n' + '\n'.join(f'\u2022 {u}' for u in urls)
    return result if result else (stdout[:500] if stdout else 'No results.')


def _run_hunt(cat, chat_id, thread_id, extra_args, count):
    send_telegram_text(chat_id, thread_id, f"\U0001F50D Hunting <b>{cat}</b> for {count} lead(s)...")
    cmd = [sys.executable, SMART_HUNT_SCRIPT, '--category', cat, '--count', str(count)]
    cmd += extra_args
    print(f"  Running: {' '.join(cmd)}", flush=True)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        msg = _parse_hunt_output(result.stdout or '')
        send_telegram_text(chat_id, thread_id, msg)
        _last_hunt_summary[(chat_id, thread_id)] = msg
    except subprocess.TimeoutExpired:
        send_telegram_text(chat_id, thread_id, '\u23f1 Hunt timed out after 10 minutes.')
    except Exception as e:
        send_telegram_text(chat_id, thread_id, f'\u274c Hunt error: {e}')
        print(f"  Hunt error: {e}", flush=True)


def _resolve_cat(raw):
    r = raw.strip().lower()
    for alias, canon in CATEGORY_ALIASES.items():
        if r != alias.lower():
            continue
        candidates = canon if isinstance(canon, (list, tuple)) else [canon]
        for candidate in candidates:
            if candidate in CATEGORY_QUERIES:
                return candidate
        return None
    for key in CATEGORY_QUERIES:
        if r == key.lower():
            return key
        display = CATEGORY_DISPLAY_NAMES.get(key, '').lower()
        if r == display:
            return key
    return None

def handle_dashboard_message(chat_id, thread_id, text):
    text_clean = text.strip().lower()
    text_raw = text.strip()

    # Greetings
    if re.match(r'^(?:hi|hello|hey|yo|assalamu|salam|sup|good\s+(?:morning|afternoon|evening))\b', text_clean):
        send_telegram_text(chat_id, thread_id,
            "Hey! \U0001F44B I can hunt leads by category, show today's finds, or export. "
            "Try \"find fashion leads\", \"how many today?\", or \"send csv\".")
        return

    # Export intent: send/give/export (all/last N) leads (csv/xlsx) \u2014 no category mentioned
    export = re.match(r'(?:give|send|export|get)\s+(?:me\s+)?(?:all|the\s+)?(?:last\s+)?(\d+)?\s*leads?(?:\s*(?:in|to|as)\s*(?:csv|xlsx|excel|file))?\s*$', text_clean)
    if not export:
        export = re.match(r'(?:last\s+)?(\d+)?\s*leads?(?:\s*csv|xlsx)?\s*$', text_clean)
    if export:
        n = int(export.group(1)) if export.group(1) else 200
        n = max(1, min(n, 200))
        xlsx_bytes, source_label = get_last_n_leads_csv(n)
        if xlsx_bytes is None:
            send_telegram_text(chat_id, thread_id, "No leads found yet.")
            return
        today = datetime.now().strftime('%Y-%m-%d')
        filename = f"leads_{today}.xlsx"
        source_map = {'daily': '\U0001F4CB Today\'s Qualified', 'qualified': '\U0001F4CB Qualified Master', 'all': '\U0001F4CB All Leads'}
        _chart_emoji = '\U0001F4CA'
        caption = f"{source_map.get(source_label, _chart_emoji)} \u2014 Last {n} leads ({today})"
        send_xlsx_document(chat_id, thread_id, xlsx_bytes, filename, caption)
        return

    # Find/hunt/search [category] (leads) \u2014 triggers smart hunt
    hunt_cat = re.match(r'(?:find|hunt|search|look\s+for)\s+(?:me\s+)?(?:for\s+)?(.+?)\s*(?:leads?|business(?:es)?|pages?)?\s*$', text_clean)
    if not hunt_cat:
        hunt_cat = re.match(r'^(.+?)\s*leads?\s*$', text_clean)
    if hunt_cat:
        raw_cat = hunt_cat.group(1).strip().lower()
        resolved = _resolve_cat(raw_cat)
        if not resolved:
            for key, display in CATEGORY_DISPLAY_NAMES.items():
                if raw_cat in display.lower() or display.lower() in raw_cat:
                    resolved = key
                    break
        if not resolved:
            for key in CATEGORY_QUERIES:
                if raw_cat in key.lower() or key.lower() in raw_cat:
                    resolved = key
                    break
        if resolved:
            _pending_hunt[(chat_id, thread_id)] = {'state': 'pick_count', 'cat': resolved, 'extra_args': []}
            send_telegram_text(chat_id, thread_id, f"\u2753 How many <b>{CATEGORY_DISPLAY_NAMES.get(resolved, resolved)}</b> leads? (1-100)")
            return
        cats = sorted(CATEGORY_QUERIES.keys())
        lines = [f"{i}) {CATEGORY_DISPLAY_NAMES.get(c, c)}" for i, c in enumerate(cats, 1)]
        send_telegram_text(chat_id, thread_id,
            f"Not sure about \"{raw_cat}\". Available:\n" + '\n'.join(lines) +
            "\nReply a number or name.")
        return

    # Number reply to pending hunt
    nums = [int(n) for n in re.findall(r'\d+', text_clean) if n.isdigit()]
    if (chat_id, thread_id) in _pending_hunt and nums:
        pending = _pending_hunt.pop((chat_id, thread_id))
        if pending.get('state') == 'pick_count':
            _run_hunt(pending['cat'], chat_id, thread_id, pending.get('extra_args', []), min(max(nums[0], 1), 100))
        return

    # "how many (leads) (today)?" / "count" / "total"
    if re.search(r'(?:how\s+many|count|total)', text_clean):
        rows, src = get_today_leads()
        msg = format_today_count(rows)
        send_telegram_text(chat_id, thread_id, msg)
        return

    # Fallback
    send_telegram_text(chat_id, thread_id,
        f"Not sure about \"{h(text_raw[:50])}\". Try:\n"
        f"\u2022 \"find fashion leads\" \u2014 hunt\n"
        f"\u2022 \"how many today?\" \u2014 count\n"
        f"\u2022 \"send csv\" \u2014 export")


def poll_dashboard():
    global _last_update_offset
    token = TELEGRAM_TOKEN
    if not token:
        return

    print("  Telegram polling started (Lead Gen Dashboard + Lead Finder)", flush=True)
    api = f"https://api.telegram.org/bot{token}"

    while True:
        try:
            resp = requests.get(f"{api}/getUpdates", params={
                'offset': _last_update_offset,
                'timeout': 30,
                'allowed_updates': ['message'],
            }, timeout=35)
            result = resp.json()

            if not result.get('ok'):
                time.sleep(3)
                continue

            for update in result.get('result', []):
                _last_update_offset = update['update_id'] + 1
                msg = update.get('message', {})
                chat = msg.get('chat', {})
                cid = str(chat.get('id', ''))
                tid = msg.get('message_thread_id')
                txt = msg.get('text', '')

                if cid == TELEGRAM_CHAT_ID and tid in (TELEGRAM_THREAD_ID, 382) and txt:
                    label = 'Dashboard' if tid == TELEGRAM_THREAD_ID else 'Lead Finder'
                    print(f"  \u2190 {label} message: {txt[:120]}", flush=True)
                    handle_dashboard_message(cid, tid, txt)

        except requests.Timeout:
            pass
        except Exception as e:
            print(f"  Polling error: {e}", flush=True)
            time.sleep(5)


if __name__ == '__main__':
    if not TELEGRAM_TOKEN:
        print("WARNING: TELEGRAM_TOKEN not set. Notifications disabled.", flush=True)

    # CRITICAL: bind the port FIRST so Render sees an open port immediately.
    # Mongo / SQLite init work happens in a background thread afterwards.
    port = int(os.environ.get('PORT', 8800))
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    print(f'Skarbol Lead Gen server listening on http://0.0.0.0:{port}', flush=True)
    print(f'  DATABASE_URL: {"set" if os.environ.get("DATABASE_URL") else "not set (using SQLite)"}', flush=True)
    print(f'  ALLOWED_ORIGINS: {os.environ.get("ALLOWED_ORIGINS", "*")}', flush=True)
    print(f'  MONGODB_URI:    {"set" if USE_MONGO else "not set"}', flush=True)

    def _background_init():
        """Mongo + auth + leads init that doesn't block the HTTP listener."""
        try:
            if USE_MONGO:
                db = mongo_db.init_and_get_db() if mongo_db else None
                if db is not None:
                    print(f"MongoDB layer active (DB: {os.environ.get('MONGODB_DB','scraven')})", flush=True)
                    try:
                        _backfill_mongo_from_csv()
                    except Exception as e:
                        print(f"[init] backfill failed (non-fatal): {e}", flush=True)
                    try:
                        init_auth_db()
                        _seed_default_users()
                    except Exception as e:
                        print(f"[init] auth/seed failed (non-fatal): {e}", flush=True)
                else:
                    print("MongoDB NOT reachable — falling back to SQLite auth.db + leads.db (ephemeral!)", flush=True)
                    try:
                        ensure_csv()
                    except Exception:
                        pass
                    try:
                        init_auth_db()
                    except Exception:
                        pass
                    try:
                        leads_db.init_db()
                    except Exception:
                        pass
            else:
                try:
                    ensure_csv()
                except Exception:
                    pass
                try:
                    init_auth_db()
                except Exception:
                    pass
                try:
                    leads_db.init_db()
                except Exception:
                    pass
        except Exception as e:
            print(f"[init] background init crashed: {e}", flush=True)

        # Register Telegram bot commands (network call, don't block HTTP)
        if TELEGRAM_TOKEN:
            for api_base in (BOT_API, "https://api.telegram.org/bot"):
                try:
                    requests.post(f"{api_base}{TELEGRAM_TOKEN}/deleteWebhook?drop_pending_updates=true", timeout=5)
                    resp = requests.post(f"{api_base}{TELEGRAM_TOKEN}/setMyCommands", json={
                        "commands": [
                            {"command": "help", "description": "Show what I can do"},
                        ],
                    }, timeout=10)
                    if resp.json().get('ok'):
                        print(f"  Commands registered via {api_base}", flush=True)
                        break
                except Exception as e:
                    print(f"  Command reg via {api_base} failed: {e}", flush=True)
                    continue

    init_thread = threading.Thread(target=_background_init, daemon=True)
    init_thread.start()

    def _shutdown(signum, frame):
        print(f'\nReceived signal {signum}, shutting down gracefully...', flush=True)
        try:
            server.shutdown()
        except Exception:
            pass
        server.server_close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        while server_thread.is_alive():
            server_thread.join(1)
    except KeyboardInterrupt:
        print('\nShutting down…', flush=True)
        server.server_close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f'Skarbol Lead Gen server running on http://0.0.0.0:{port}', flush=True)
    print(f'  DATABASE_URL: {"set" if os.environ.get("DATABASE_URL") else "not set (using SQLite)"}', flush=True)
    print(f'  ALLOWED_ORIGINS: {os.environ.get("ALLOWED_ORIGINS", "*")}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nShutting down\u2026', flush=True)
        server.server_close()
