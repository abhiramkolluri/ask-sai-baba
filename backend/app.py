from flask_cors import CORS
from flask import Flask, request, jsonify, redirect
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_mail import Mail, Message
from dotenv import load_dotenv
import os
import logging
from datetime import datetime, timedelta, timezone
from functools import wraps
import json
from urllib.parse import urlencode, quote
import bcrypt
import jwt
import secrets
import hashlib

import requests

from openai import OpenAI
from db import get_client, init_schema
from search import (
    openai_client,
    check_vector_store_health,
    get_full_article,
    search_browse,
    grade_passages_by_id,
    generate_followups,
    extract_quoted_phrase,
    canonical_book,
    get_collections_index,
    list_collection_chapters,
    known_topic,
)
from persistence import (
    load_conversation_history,
    clear_conversation_memory,
)
from chat import handle_user_query
from docexport import (FORMATS as EXPORT_FORMATS, OutlineError, SourceError, generate_outline, resolve_sources,
                       validate_outline)
from docexport.citation import format_attribution
from group_files import FileStore, GroupFiles
from groups import Groups, GroupError, DatabaseRepo, normalise_username, USERNAME_RE

from google.oauth2 import id_token
from google.auth.transport import requests as google_requests

# Initialize Flask app
app = Flask(__name__)

# Apply ProxyFix middleware to handle headers from AWS load balancers
# This allows request.host_url and related functions to use the correct domain/protocol
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)

# loading the env variables
load_dotenv()

app.config['JWT_SECRET_KEY'] = os.getenv('JWT_SECRET_KEY', 'ask-sai-dev-secret-change-this')
app.config['MAIL_SERVER'] = os.getenv('MAIL_SERVER', 'smtp.gmail.com')
app.config['MAIL_PORT'] = int(os.getenv('MAIL_PORT', 587))
app.config['MAIL_USE_TLS'] = os.getenv('MAIL_USE_TLS', 'True').lower() == 'true'
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = os.getenv('MAIL_DEFAULT_SENDER', os.getenv('MAIL_USERNAME'))

mail = Mail(app)

# Setup CORS and Redirection URLs
frontend_urls_raw = os.getenv("FRONTEND_URL", "http://localhost:3000,http://127.0.0.1:3000,https://asksaividya.com,https://develop.d1zpscp56yzv1s.amplifyapp.com,https://staging.d3dlwf25gavin.amplifyapp.com")
frontend_urls = [url.strip() for url in frontend_urls_raw.split(',')]
# Use the first configured frontend URL as the default for redirections
PRIMARY_FRONTEND_URL = frontend_urls[0].rstrip('/') if frontend_urls else "http://localhost:3000"

cors = CORS(app, resources={
    r"/*": {
        "origins": frontend_urls,
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"]
    }
})

init_schema()

groups_api = Groups(DatabaseRepo(get_client), on_invite=lambda *a: send_group_invite_email(*a))
group_files = GroupFiles(groups_api, FileStore())


def _record_google_user(user):
    """Google sign-in never wrote a UserAccount row, so Google users couldn't
    be found to invite. Best-effort: a failure here must not block sign-in."""
    try:
        groups_api.ensure_user(user["email"], user.get("first_name", ""),
                               user.get("last_name", ""), provider="google")
    except Exception as e:
        print(f"Could not record Google user: {e}")

print("Checking vector store health...")
vector_store_healthy = check_vector_store_health()
if vector_store_healthy:
    print("✅ Vector store is healthy and ready for searches")
else:
    print("⚠️  Vector store health check failed - the database may not be responsive.")

def verify_google_token(token):
    try:
        client_id = os.getenv("GOOGLE_CLIENT_ID")
        # If client ID is missing but token is present, fallback mechanism for development.
        if not client_id:
            print("WARNING: GOOGLE_CLIENT_ID not set, authentication is bypassed natively.")
            import jwt
            decoded = jwt.decode(token, options={"verify_signature": False})
            return decoded
        idinfo = id_token.verify_oauth2_token(token, google_requests.Request(), client_id)
        return idinfo
    except Exception as e:
        if "Token expired" not in str(e):
            print(f"Error verifying Google token: {e}")
        return None

def verify_session_token(token):
    try:
        decoded = jwt.decode(token, app.config['JWT_SECRET_KEY'], algorithms=['HS256'])
        if decoded.get('token_type') not in ('manual', 'google'):
            return None
        return decoded
    except Exception:
        return None

def get_verified_identity(token):
    session = verify_session_token(token)
    if session and session.get('email'):
        return {'email': session.get('email'), 'provider': session.get('token_type', 'manual')}

    google_identity = verify_google_token(token)
    if google_identity and google_identity.get('email'):
        return {'email': google_identity.get('email'), 'provider': 'google'}

    return None

def get_user_email_from_request():
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        token = auth_header.split(' ')[1]
        identity = get_verified_identity(token)
        if identity:
            return identity.get('email')
    return None

def require_auth(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({'error': 'Authentication required'}), 401

        token = auth_header.split(' ')[1]
        if not token:
            return jsonify({'error': 'Authentication required'}), 401

        identity = get_verified_identity(token)
        if not identity:
            return jsonify({'error': 'Invalid or expired token'}), 401

        return f(*args, **kwargs)
    return decorated_function

def get_frontend_password_reset_url(token):
    """Return the full URL for the frontend password reset page."""
    explicit_reset_url = os.getenv("FRONTEND_PASSWORD_RESET_URL")
    if explicit_reset_url:
        separator = '&' if '?' in explicit_reset_url else '?'
        return f"{explicit_reset_url}{separator}token={quote(token)}"

    return f"{PRIMARY_FRONTEND_URL}/password/newpassword?token={quote(token)}"

def get_base_url():
    """Return the base URL of the current request or from environment."""
    backend_base = os.getenv("BACKEND_BASE_URL")
    if backend_base:
        return backend_base.rstrip('/')

    # Fallback to current request host if available (useful for AWS/Cloud deployment)
    try:
        if request:
            return request.host_url.rstrip('/')
    except Exception:
        pass

    return "http://localhost:8000"

def mail_configured():
    return bool(os.getenv("RESEND_API_KEY") or (app.config.get('MAIL_USERNAME') and app.config.get('MAIL_PASSWORD')))


def deliver(msg):
    """Send through Resend's web API when RESEND_API_KEY is set, because Railway blocks
    mail servers on its cheaper plans; otherwise through the MAIL_* server.
    RESEND_FROM must be an address on a domain verified in Resend."""
    key = os.getenv("RESEND_API_KEY")
    if not key:
        return mail.send(msg)
    reply = requests.post("https://api.resend.com/emails", timeout=15, headers={"Authorization": f"Bearer {key}"}, json={
        "from": os.getenv("RESEND_FROM", "Ask Sai Vidya <noreply@asksaividya.com>"), "to": list(msg.recipients),
        "subject": msg.subject, "text": msg.body, "html": msg.html})
    if not reply.ok:
        raise RuntimeError(f"Resend refused the email ({reply.status_code}): {reply.text[:200]}")


def send_reset_email(email, token):
    if not mail_configured():
        app.logger.error("Password reset email config missing: MAIL_USERNAME/MAIL_PASSWORD")
        return False

    try:
        reset_url = get_frontend_password_reset_url(token)
        msg = Message(
            subject='Password Reset Request - Ask Sai Vidya',
            recipients=[email],
            html=f"""
            <html>
                <body style=\"font-family: Arial, sans-serif; line-height: 1.6; color: #333;\">
                    <div style=\"max-width: 600px; margin: 0 auto; padding: 20px;\">
                        <h2 style=\"color: #fb923c;\">Password Reset Request</h2>
                        <p>Hello,</p>
                        <p>You requested a password reset for Ask Sai Vidya.</p>
                        <p>
                            <a href=\"{reset_url}\" style=\"background-color: #fb923c; color: white; padding: 10px 16px; text-decoration: none; border-radius: 4px;\">
                                Reset Password
                            </a>
                        </p>
                        <p>This link will expire in 1 hour.</p>
                    </div>
                </body>
            </html>
            """
        )
        deliver(msg)
        return True
    except Exception as e:
        app.logger.error(f"Error sending password reset email: {e}")
        return False

def _public_frontend_url():
    """Base URL for links in emails. FRONTEND_URL's first entry may be a local
    dev origin, so prefer an explicit FRONTEND_PUBLIC_URL, then the
    asksaividya.com entry, then any non-local entry, then the production site."""
    explicit = os.getenv("FRONTEND_PUBLIC_URL")
    if explicit:
        return explicit.rstrip('/')
    public = [u for u in frontend_urls if u and 'localhost' not in u and '127.0.0.1' not in u]
    for url in public:
        if 'asksaividya.com' in url:
            return url.rstrip('/')
    return public[0].rstrip('/') if public else "https://asksaividya.com"


def _group_invite_message(to_email, group, inviter, invitee):
    """Build the invite email. Group names and display names are user input,
    so everything interpolated into the HTML is escaped."""
    from html import escape
    inviter_name = Groups.display_name(inviter)
    has_account = bool(invitee.get("id"))
    greeting = f"Hello {Groups.display_name(invitee)}," if has_account else "Hello,"
    how = (
        "You can also join or decline from Study Groups in the left sidebar."
        if has_account else
        f"You'll be asked to sign in first. Continue with Google, or sign up, using {to_email}."
    )
    why = (
        "You're receiving this because someone added your Ask Sai Vidya account to a study group."
        if has_account else
        "You're receiving this because someone entered your email address to invite you. "
        "If you weren't expecting it, you can ignore it."
    )
    group_name = (group.get("name") or "a study group").strip()
    description = (group.get("description") or "").strip()
    # Opens this group's invitation (GroupView), through sign-in if needed.
    link = f"{_public_frontend_url()}/home?tab=groups&group={quote(str(group['id']))}"
    text = (
        f"{greeting}\n\n"
        f"{inviter_name} invited you to join the study group \"{group_name}\" on Ask Sai Vidya.\n"
        + (f"\n{description}\n" if description else "")
        + f"\nOpen the invitation to join or decline: {link}\n\n"
        f"{how}\n\n{why}\n"
    )
    desc_html = (
        f'<p style="color:#555;font-style:italic;margin:0 0 16px;">{escape(description)}</p>' if description else ""
    )
    html = f"""
    <html>
      <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
        <div style="max-width: 560px; margin: 0 auto; padding: 24px;">
          <h2 style="color: #BC5B01; margin-top: 0;">You're invited to a study group</h2>
          <p>{escape(greeting)}</p>
          <p><strong>{escape(inviter_name)}</strong> invited you to join
             <strong>{escape(group_name)}</strong> on Ask Sai Vidya, to read discourses
             together and share highlights and comments.</p>
          {desc_html}
          <p style="margin: 24px 0;">
            <a href="{escape(link, quote=True)}" style="background-color: #BC5B01; color: white; padding: 10px 18px; text-decoration: none; border-radius: 6px;">
              View invitation
            </a>
          </p>
          <p style="font-size: 13px; color: #777;">{escape(how)}
             {escape(why)}</p>
        </div>
      </body>
    </html>
    """
    subject = f"{inviter_name} invited you to \"{group_name}\" on Ask Sai Vidya"
    return subject, text, html


def send_group_invite_email(to_email, group, inviter, invitee):
    """Email a new study-group invitee. Runs in a background thread so a slow
    or failing SMTP server never delays or fails the invite itself."""
    if not mail_configured():
        app.logger.warning("Group invite email skipped: MAIL_USERNAME/MAIL_PASSWORD not set")
        return False
    subject, text, html = _group_invite_message(to_email, group, inviter, invitee)

    def _send():
        with app.app_context():
            try:
                deliver(Message(subject=subject, recipients=[to_email], body=text, html=html))
                app.logger.info("Group invite email sent for group %s", group.get("id"))
            except Exception as e:  # noqa: BLE001
                app.logger.error(f"Error sending group invite email: {e}")

    import threading
    threading.Thread(target=_send, daemon=True).start()
    return True


def _parse_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00'))
        except Exception:
            return None
    return None

def _is_token_used(value):
    return str(value).strip().lower() in {"true", "1", "yes"}

def _is_token_expired(expires_at):
    if not expires_at:
        return False

    if expires_at.tzinfo is not None:
        now = datetime.now(timezone.utc)
        return now > expires_at.astimezone(timezone.utc)

    return datetime.now() > expires_at

def get_frontend_signin_url():
    """Return the frontend signin URL used for OAuth callback redirection."""
    frontend_signin_url = os.getenv("FRONTEND_SIGNIN_URL")
    if frontend_signin_url:
        return frontend_signin_url

    return f"{PRIMARY_FRONTEND_URL}/signin"

def get_google_redirect_uri():
    """Return backend callback URI registered in Google Console."""
    explicit_redirect = os.getenv("GOOGLE_REDIRECT_URI")
    if explicit_redirect:
        return explicit_redirect

    return f"{get_base_url()}/auth/google/callback"

@app.route('/', methods=['GET'])
def index():
    return jsonify({
        "status": "healthy",
        "service": "ask-sai-baba-backend",
        "version": "1.0.0",
        "vector_store_healthy": check_vector_store_health()
    })

@app.route('/auth/google/authorize', methods=['GET'])
def google_authorize():
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    redirect_uri = get_google_redirect_uri()

    if not client_id:
        return jsonify({"error": "Google OAuth is not configured (missing GOOGLE_CLIENT_ID)"}), 500

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "prompt": "select_account",
    }

    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"
    return redirect(auth_url)

@app.route('/auth/google/callback', methods=['GET'])
def google_callback():
    code = request.args.get('code')
    error = request.args.get('error')
    frontend_signin = get_frontend_signin_url()

    if error:
        return redirect(f"{frontend_signin}?error=oauth_failed")

    if not code:
        return redirect(f"{frontend_signin}?error=no_code")

    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = get_google_redirect_uri()

    if not client_id or not client_secret:
        return redirect(f"{frontend_signin}?error=oauth_failed")

    token_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=15,
    )

    if token_resp.status_code != 200:
        return redirect(f"{frontend_signin}?error=oauth_failed")

    token_data = token_resp.json()
    google_id_token = token_data.get("id_token")

    if not google_id_token:
        return redirect(f"{frontend_signin}?error=oauth_failed")

    idinfo = verify_google_token(google_id_token)
    if not idinfo:
        return redirect(f"{frontend_signin}?error=oauth_failed")

    user = {
        "email": idinfo.get("email"),
        "name": idinfo.get("name", ""),
        "first_name": idinfo.get("given_name", ""),
        "last_name": idinfo.get("family_name", ""),
        "picture": idinfo.get("picture", ""),
        "auth_provider": "google",
    }

    if not user.get("email"):
        return redirect(f"{frontend_signin}?error=no_email")
    _record_google_user(user)
    user_encoded = quote(json.dumps(user))

    session_token = jwt.encode({
        'email': user['email'],
        'token_type': 'google',
        'exp': datetime.utcnow() + timedelta(days=30)
    }, app.config['JWT_SECRET_KEY'], algorithm='HS256')

    redirect_url = f"{frontend_signin}?success=true&token={quote(session_token)}&user={user_encoded}"
    return redirect(redirect_url)

@app.route('/auth/google/login', methods=['POST'])
def google_login():
    if not request.is_json:
        return jsonify({'error': 'Request must contain JSON data'}), 400

    token = request.json.get('token')
    if not token:
        return jsonify({'error': 'Google token is required'}), 400

    idinfo = verify_google_token(token)
    if not idinfo:
        return jsonify({'error': 'Invalid or expired Google token'}), 401

    user = {
        "email": idinfo.get("email"),
        "name": idinfo.get("name", ""),
        "first_name": idinfo.get("given_name", ""),
        "last_name": idinfo.get("family_name", ""),
        "picture": idinfo.get("picture", ""),
        "auth_provider": "google",
    }
    if user.get("email"):
        _record_google_user(user)

    session_token = jwt.encode({
        'email': user['email'],
        'token_type': 'google',
        'exp': datetime.utcnow() + timedelta(days=30)
    }, app.config['JWT_SECRET_KEY'], algorithm='HS256')

    return jsonify({
        "token": session_token,
        "user": user,
        "message": "Google login successful"
    }), 200

@app.route('/register', methods=['POST'])
def register():
    first_name = request.json.get('first_name') if request.is_json else request.form.get('first_name')
    last_name = request.json.get('last_name') if request.is_json else request.form.get('last_name')
    email = request.json.get('email') if request.is_json else request.form.get('email')
    password = request.json.get('password') if request.is_json else request.form.get('password')
    raw_username = request.json.get('username') if request.is_json else request.form.get('username')
    username = normalise_username(raw_username) if raw_username else None

    if username and not USERNAME_RE.match(username):
        return jsonify({'error': "Usernames are 3-20 characters: lowercase letters, numbers, '_' and '.'."}), 400
    if not first_name:
        return jsonify({'error': 'First Name is required'}), 400
    if not last_name:
        return jsonify({'error': 'Last Name is required'}), 400
    if not email:
        return jsonify({'error': 'Email is required'}), 400
    if not password:
        return jsonify({'error': 'Password is required'}), 400

    try:
        from db import Filter

        client = get_client()
        users_col = client.collections.get("UserAccount")

        existing = users_col.query.fetch_objects(
            filters=Filter.by_property("email").equal(email),
            limit=1
        )
        if existing.objects:
            return jsonify({'message': 'User already exists'}), 409
        if username and groups_api.username_taken(username):
            return jsonify({'error': 'That username is taken.'}), 409

        password_hash = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        users_col.data.insert(properties={
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "password_hash": password_hash,
            "auth_provider": "manual",
            "created_at": datetime.now(),
            **({"username": username} if username else {}),
        })

        return jsonify({'message': 'User registered successfully'}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/login', methods=['POST'])
def login():
    email = request.json.get('email') if request.is_json else request.form.get('email')
    password = request.json.get('password') if request.is_json else request.form.get('password')

    if not email or not password:
        return jsonify({'message': 'Email and password are required'}), 400

    try:
        from db import Filter

        client = get_client()
        users_col = client.collections.get("UserAccount")
        response = users_col.query.fetch_objects(
            filters=Filter.by_property("email").equal(email),
            limit=1
        )

        if not response.objects:
            return jsonify({'message': 'Invalid email or password'}), 401

        user_obj = response.objects[0]
        stored_hash = user_obj.properties.get('password_hash')
        if not stored_hash or not bcrypt.checkpw(password.encode('utf-8'), stored_hash.encode('utf-8')):
            return jsonify({'message': 'Invalid email or password'}), 401

        token = jwt.encode({
            'email': email,
            'token_type': 'manual',
            'exp': datetime.utcnow() + timedelta(days=7)
        }, app.config['JWT_SECRET_KEY'], algorithm='HS256')

        return jsonify({
            'access_token': token,
            'user': {
                'email': email,
                'first_name': user_obj.properties.get('first_name', ''),
                'last_name': user_obj.properties.get('last_name', '')
            }
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/password/reset/request', methods=['POST'])
def request_password_reset():
    email = request.json.get('email') if request.is_json else request.form.get('email')
    if not email:
        return jsonify({'error': 'Email is required'}), 400

    try:
        from db import Filter

        client = get_client()
        users_col = client.collections.get("UserAccount")
        resets_col = client.collections.get("PasswordResetToken")

        user_lookup = users_col.query.fetch_objects(
            filters=Filter.by_property("email").equal(email),
            limit=1
        )

        if not user_lookup.objects:
            return jsonify({'message': 'If an account exists with this email, a password reset link has been sent.'}), 200

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        now_utc = datetime.now(timezone.utc)
        expires_at = now_utc + timedelta(hours=1)

        resets_col.data.insert(properties={
            "user_email": email,
            "token_hash": token_hash,
            "created_at": now_utc,
            "expires_at": expires_at,
            "used": "false"
        })

        if not send_reset_email(email, token):
            return jsonify({'error': 'Failed to send reset email. Please verify mail configuration.'}), 500

        return jsonify({'message': 'If an account exists with this email, a password reset link has been sent.'}), 200
    except Exception as e:
        app.logger.error(f"Error in password reset request: {e}")
        return jsonify({'error': 'An error occurred. Please try again later.'}), 500

@app.route('/password/reset/verify', methods=['POST'])
def verify_reset_token():
    token = request.json.get('token') if request.is_json else request.form.get('token')
    if not token:
        return jsonify({'valid': False, 'error': 'Token is required'}), 400

    try:
        from db import Filter

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        client = get_client()
        resets_col = client.collections.get("PasswordResetToken")
        response = resets_col.query.fetch_objects(
            filters=Filter.by_property("token_hash").equal(token_hash),
            limit=1
        )

        if not response.objects:
            return jsonify({'valid': False, 'error': 'Invalid or expired reset token'}), 400

        reset_obj = response.objects[0]
        if _is_token_used(reset_obj.properties.get('used', 'false')):
            return jsonify({'valid': False, 'error': 'Invalid or expired reset token'}), 400

        expires_at = _parse_datetime(reset_obj.properties.get('expires_at'))
        if not expires_at:
            created_at = _parse_datetime(reset_obj.properties.get('created_at'))
            if created_at:
                expires_at = created_at + timedelta(hours=1)

        if _is_token_expired(expires_at):
            return jsonify({'valid': False, 'error': 'Reset token has expired'}), 400

        return jsonify({'valid': True, 'email': reset_obj.properties.get('user_email')}), 200
    except Exception as e:
        print(f"Error verifying reset token: {e}")
        return jsonify({'valid': False, 'error': 'An error occurred'}), 500

@app.route('/password/reset/confirm', methods=['POST'])
def confirm_password_reset():
    token = request.json.get('token') if request.is_json else request.form.get('token')
    new_password = request.json.get('password') if request.is_json else request.form.get('password')

    if not token or not new_password:
        return jsonify({'error': 'Token and new password are required'}), 400
    if len(new_password) < 6:
        return jsonify({'error': 'Password must be at least 6 characters long'}), 400

    try:
        from db import Filter

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        client = get_client()
        resets_col = client.collections.get("PasswordResetToken")
        users_col = client.collections.get("UserAccount")

        reset_response = resets_col.query.fetch_objects(
            filters=Filter.by_property("token_hash").equal(token_hash),
            limit=1
        )
        if not reset_response.objects:
            return jsonify({'error': 'Invalid or expired reset token'}), 400

        reset_obj = reset_response.objects[0]
        if _is_token_used(reset_obj.properties.get('used', 'false')):
            return jsonify({'error': 'Invalid or expired reset token'}), 400

        expires_at = _parse_datetime(reset_obj.properties.get('expires_at'))
        if not expires_at:
            created_at = _parse_datetime(reset_obj.properties.get('created_at'))
            if created_at:
                expires_at = created_at + timedelta(hours=1)

        if _is_token_expired(expires_at):
            return jsonify({'error': 'Reset token has expired'}), 400

        user_email = reset_obj.properties.get('user_email')
        user_response = users_col.query.fetch_objects(
            filters=Filter.by_property("email").equal(user_email),
            limit=1
        )
        if not user_response.objects:
            return jsonify({'error': 'User account not found'}), 404

        user_obj = user_response.objects[0]
        password_hash = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

        users_col.data.update(uuid=user_obj.uuid, properties={'password_hash': password_hash})
        resets_col.data.update(
            uuid=reset_obj.uuid,
            properties={'used': 'true', 'used_at': datetime.now(timezone.utc)}
        )

        return jsonify({'message': 'Password has been reset successfully'}), 200
    except Exception as e:
        print(f"Error resetting password: {e}")
        return jsonify({'error': 'An error occurred. Please try again.'}), 500

@app.route('/search', methods=['POST'])
def search_endpoint():
    if request.is_json:
        query = request.json.get('query')
        # Recent prior user questions (optional) for multi-turn query planning.
        history = request.json.get('history') or []
        if not isinstance(history, list):
            history = []
        # Opt-in pipeline transparency: when the client sends include_trace, we
        # return {results, trace} where trace describes how the search ran (planned
        # facets, per-facet counts, grader verdicts, timings — see
        # search/transparency.py). Omitting it preserves the original bare-array
        # response, so older clients are unaffected. Same route/body-only change —
        # no API Gateway/OpenAPI update needed.
        include_trace = bool(request.json.get('include_trace'))
        # Phase 1 of the two-phase response: skip grading and return reranked
        # candidates immediately, so the UI paints in ~1.4s instead of ~5.7s. The
        # client is then expected to POST the returned passage ids to
        # /search/verify. Absent (the default) this is the original single-call
        # behavior, so an older client keeps working unchanged.
        defer_grading = bool(request.json.get('defer_grading'))
        # Optional caller-supplied scope, e.g. the Collections UI searching
        # inside one book: {"book": "Prema Vahini"}. Validated inside
        # search_browse via the router's own _validate_filters, so a client
        # cannot compose arbitrary database filters. Body-only addition on an
        # existing route — no OpenAPI/API Gateway resync needed.
        scope_filters = request.json.get('filters')
        if not isinstance(scope_filters, dict):
            scope_filters = None
        if query:
            exact_phrase = extract_quoted_phrase(query)
            # Browse shows more results than chat; allow_empty stays True so an
            # honest empty result is returned rather than padded.
            if include_trace:
                results, trace = search_browse(
                    query, limit=10, exact_phrase=exact_phrase,
                    history=history, return_trace=True, defer_grading=defer_grading,
                    filters=scope_filters)
                return jsonify({'results': results, 'trace': trace})
            results = search_browse(query, limit=10, exact_phrase=exact_phrase,
                                    history=history, defer_grading=defer_grading,
                                    filters=scope_filters)
            return jsonify(results)
        else:
            return jsonify({'error': 'Query parameter is missing'}), 400
    else:
        return jsonify({'error': 'Request must contain JSON data'}), 400

@app.route('/search/verify', methods=['POST'])
def search_verify_endpoint():
    """Phase 2 of the two-phase search: turn provisional candidates into quotes.

    The client posts the passage ids it got from a `defer_grading` search, each
    paired with the facet that surfaced it, and gets back the SAME shape as
    /search — {results, trace} — so it can replace its provisional list wholesale.

    Passages the grader rejects are simply absent from `results`; that is what
    removes an unverified card. Always 200 with a (possibly empty) list, matching
    /followups' contract, so a verification failure degrades to "no verified
    quotes" rather than breaking the answer the user is already looking at.
    """
    if not request.is_json:
        return jsonify({'error': 'Request must contain JSON data'}), 400

    query = request.json.get('query')
    if not query:
        return jsonify({'error': 'Query parameter is missing'}), 400

    passages = request.json.get('passages') or []
    if not isinstance(passages, list):
        passages = []
    # Accept a bare id list too — the client shouldn't have to send facets when
    # the search only planned one.
    passages = [
        {'passage_id': p, 'facet': query} if isinstance(p, str) else p
        for p in passages
    ]

    try:
        results, trace = grade_passages_by_id(
            query, passages, limit=10, return_trace=True)
        return jsonify({'results': results, 'trace': trace})
    except Exception as e:
        logging.error(f"/search/verify failed: {e}")
        return jsonify({'results': [], 'trace': None}), 200


@app.route('/followups', methods=['POST'])
def followups_endpoint():
    """Generate verified follow-up questions for an answer the user just received.

    The client passes the original query, recent history, and the discourses it got
    back from /search (used to ground candidate generation). Each candidate is then
    verified against the search pipeline so only follow-ups that surface
    directly-answering quotes are returned. Always 200 with a (possibly empty) list.
    """
    if request.is_json:
        query = request.json.get('query')
        history = request.json.get('history') or []
        if not isinstance(history, list):
            history = []
        results = request.json.get('results') or []
        if not isinstance(results, list):
            results = []
        if not query:
            return jsonify({'error': 'Query parameter is missing'}), 400
        # Redirect mode: when /search refused the question as unanswerable there
        # are no results to ground on, so the client passes the trace's intent and
        # the reason it was given, and we suggest questions the corpus CAN answer.
        # Body-only additions — no route change, so no API Gateway sync.
        intent = request.json.get('intent')
        unanswerable_reason = request.json.get('unanswerable_reason')
        followups = generate_followups(
            query, results, history=history,
            intent=intent if isinstance(intent, str) else None,
            unanswerable_reason=unanswerable_reason if isinstance(unanswerable_reason, str) else None,
        )
        return jsonify({'followups': followups})
    else:
        return jsonify({'error': 'Request must contain JSON data'}), 400

@app.route('/query', methods=['POST'])
def query_endpoint():
    if request.is_json:
        query = request.json.get('query')
        session_id = request.json.get('session_id')
        user_id = request.json.get('user_id')
        user_email = request.json.get('user_email')

        if not query:
            return jsonify({'error': 'Query parameter is required'}), 400

        try:
            exact_phrase = extract_quoted_phrase(query)
            # Chat needs grounding context: allow_empty=False so an empty grade
            # result falls back to the top reranked passages.
            search_results = search_browse(query, exact_phrase=exact_phrase, allow_empty=False)
            answer = handle_user_query(
                query=query,
                collection=None,
                session_id=session_id,
                user_id=user_id,
                user_email=user_email,
                search_results=search_results
            )

            return jsonify({
                'response': answer,
                'session_id': session_id
            }), 200
        except Exception as e:
            print(f"Error in query_endpoint: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'An error occurred: {str(e)}'}), 500
    else:
        return jsonify({'error': 'Request must contain JSON data'}), 400

@app.route('/summarize-question', methods=['POST'])
def summarize_question():
    if request.is_json:
        query = request.json.get('query')
        if not query:
            return jsonify({'error': 'Query parameter is required'}), 400
        try:
            from fine_tuning import load_fine_tuned_model_id_from_file
            model_id = load_fine_tuned_model_id_from_file()
            response = openai_client.chat.completions.create(
                model=model_id,
                messages=[
                    {"role": "system", "content": "You are a helpful assistant. Summarize the following question in 3 to 6 words to be used as a chat thread title."},
                    {"role": "user", "content": query}
                ]
            )
            summary = response.choices[0].message.content.strip('"')
            return jsonify({'summary': summary}), 200
        except Exception as e:
            print(f"Error summarizing: {e}")
            return jsonify({'error': str(e)}), 500
    else:
        return jsonify({'error': 'Request must contain JSON data'}), 400

@app.route('/discourses/years', methods=['GET'])
def get_discourse_years():
    """
    Return all years that have at least one discourse, with discourse counts.
    Response: { years: [ { year: "1958", count: 42 }, ... ] }  (sorted asc)
    """
    try:
        client = get_client()
        articles = client.collections.get("Article")

        year_counts = {}
        for obj in articles.iterator(return_properties=["date"]):
            date_str = (obj.properties.get("date") or "").strip()
            year = _extract_year(date_str)
            if year:
                year_counts[year] = year_counts.get(year, 0) + 1

        sorted_years = [
            {"year": y, "count": c}
            for y, c in sorted(year_counts.items())
        ]
        return jsonify({"years": sorted_years})
    except Exception as e:
        print(f"Error fetching discourse years: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/discourses/year/<year>', methods=['GET'])
def get_discourses_by_year(year):
    """
    Return paginated discourses for a given year.
    Query params: page (1-based, default 1), limit (default 20)
    Response: { discourses: [...], total: N, page: N, pages: N }
    """
    try:
        page = max(1, int(request.args.get("page", 1)))
        limit = min(50, max(1, int(request.args.get("limit", 20))))

        client = get_client()
        articles = client.collections.get("Article")

        matching = []
        for obj in articles.iterator(
            return_properties=["title", "date", "location", "occasion", "link", "collection_name"]
        ):
            date_str = (obj.properties.get("date") or "").strip()
            if _extract_year(date_str) == year:
                matching.append({
                    "id": str(obj.uuid),
                    "title": obj.properties.get("title", "Untitled"),
                    "date": date_str,
                    "location": obj.properties.get("location", ""),
                    "occasion": obj.properties.get("occasion", ""),
                    "link": obj.properties.get("link", ""),
                    "collection": obj.properties.get("collection_name", ""),
                })

        # Sort by date string (day month year format — sort by parsed date)
        matching.sort(key=lambda d: _sort_key(d.get("date", "")))

        total = len(matching)
        pages = max(1, (total + limit - 1) // limit)
        start = (page - 1) * limit
        page_items = matching[start: start + limit]

        return jsonify({
            "discourses": page_items,
            "total": total,
            "page": page,
            "pages": pages,
        })
    except Exception as e:
        print(f"Error fetching discourses for year {year}: {e}")
        return jsonify({"error": str(e)}), 500


def _extract_year(date_str: str) -> str:
    """Extract 4-digit year from strings like '17 October 1953' or 'April 1957'."""
    import re
    m = re.search(r'\b(19\d{2}|20\d{2})\b', date_str or "")
    return m.group(1) if m else ""


def _sort_key(date_str: str):
    """Return a sortable tuple (year, month, day) from a date string."""
    import re
    from datetime import datetime
    MONTHS = {
        "january": 1, "february": 2, "march": 3, "april": 4,
        "may": 5, "june": 6, "july": 7, "august": 8,
        "september": 9, "october": 10, "november": 11, "december": 12,
    }
    if not date_str:
        return (9999, 99, 99)
    parts = date_str.strip().split()
    try:
        if len(parts) == 3:   # "17 October 1953"
            day, month_name, year = int(parts[0]), MONTHS.get(parts[1].lower(), 0), int(parts[2])
        elif len(parts) == 2:  # "April 1957"
            day, month_name, year = 0, MONTHS.get(parts[0].lower(), 0), int(parts[1])
        else:
            year = int(re.search(r'\d{4}', date_str).group())
            return (year, 0, 0)
        return (year, month_name, day)
    except Exception:
        return (9999, 99, 99)


@app.route('/collections', methods=['GET'])
def get_collections():
    """The corpus grouped for the Collections tab: Vahinis, Sathya Sai Speaks
    by volume, year-based discourse series, and Chinna Katha — each entry with
    the identifiers (`book`, `volume`, `year`) the chapters endpoint takes.
    Public, like /blog. Cached in-process (see search/collections_index.py).
    """
    try:
        return jsonify(get_collections_index())
    except Exception as e:
        print(f"Error building collections index: {e}")
        return jsonify({'error': 'Collections are temporarily unavailable'}), 503


@app.route('/collections/chapters', methods=['GET'])
def get_collection_chapters():
    """Discourses in reading order, metadata only.

    Query params (all optional): book (canonical or any casing), volume (int,
    Sathya Sai Speaks), year (int, year-based series), topic (one of the index's
    `topics`, across every collection). Without book or topic, the whole
    corpus is returned as lean title rows — this powers the Collections search
    bar client-side. Identifiers go in the query string — never path segments —
    so names with spaces/apostrophes survive the API Gateway proxy unmangled.
    """
    book = (request.args.get('book') or '').strip()
    canon = None
    if book:
        canon = canonical_book(book)
        if not canon:
            return jsonify({'error': f'Unknown book: {book}'}), 404
    topic = (request.args.get('topic') or '').strip()
    try:
        volume = int(request.args['volume']) if 'volume' in request.args else None
        year = int(request.args['year']) if 'year' in request.args else None
    except ValueError:
        return jsonify({'error': 'volume and year must be integers'}), 400
    undated = request.args.get('undated') in ('1', 'true')
    try:
        if topic and not known_topic(topic):
            return jsonify({'error': f'Unknown topic: {topic}'}), 404
        topic = known_topic(topic) if topic else None
        chapters = list_collection_chapters(canon, volume=volume, year=year, undated=undated,
                                            topic=topic)
        return jsonify({
            'book': canon,
            'volume': volume,
            'year': year,
            'topic': topic,
            'count': len(chapters),
            'chapters': chapters,
        })
    except Exception as e:
        print(f"Error listing chapters for {canon!r}: {e}")
        return jsonify({'error': 'An error occurred fetching chapters'}), 500


@app.route('/blog/<id>', methods=['GET'])
def get_article(id):
    if id:
        article = get_full_article(id)
        if article:
            return jsonify(article)
        else:
            return jsonify({'error': 'Article not found'}), 404
    else:
        return jsonify({'error': 'ID parameter is missing'}), 400

# Saved Discourses Endpoints
def _saved_bookmarked(props, highlights):
    """Rows saved before `bookmarked` was stored have no flag. A row with no
    highlights can only exist because it was bookmarked (highlight-only rows
    are deleted when emptied), so treat those as bookmarked."""
    flag = props.get("bookmarked")
    if flag is None or flag == "":
        return not highlights
    # Stored as the strings "true"/"false" (the property was created as TEXT).
    return flag is True or str(flag).lower() == "true"


def _saved_discourse_json(obj_uuid, props):
    highlights_raw = props.get("highlights_json", "[]")
    try:
        highlights = json.loads(highlights_raw) if highlights_raw else []
    except (json.JSONDecodeError, TypeError):
        highlights = []
    saved_at = props.get("saved_at") or datetime.now()
    title = props.get("title", "")
    link = props.get("link", "")
    collection_name = props.get("collection_name", "")
    content_preview = props.get("content_preview", "")
    return {
        "id": str(obj_uuid),
        "article_uuid": props.get("article_uuid", ""),
        "title": title,
        "content_preview": content_preview,
        "link": link,
        "collection_name": collection_name,
        "question_context": props.get("question_context", "") or "",
        "bookmarked": _saved_bookmarked(props, highlights),
        "saved_at": saved_at.isoformat() if hasattr(saved_at, "isoformat") else saved_at,
        # Nested discourse object for frontend compatibility
        "discourse": {
            "title": title,
            "content": content_preview,
            "source_url": link,
            "source_citation": collection_name,
            "highlights": highlights,
        },
    }


@app.route('/saved-discourses/<user_email>', methods=['GET'])
@require_auth
def get_saved_discourses(user_email):
    try:
        request_user_email = get_user_email_from_request()
        if not request_user_email or request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        client = get_client()
        saved_col = client.collections.get("SavedDiscourse")
        from db import Filter, Sort

        response = saved_col.query.fetch_objects(
            filters=Filter.by_property("user_email").equal(user_email),
            sort=Sort.by_property("saved_at", ascending=False)
        )

        results = [_saved_discourse_json(obj.uuid, obj.properties) for obj in response.objects]
        return jsonify(results), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/saved-discourses/<user_email>', methods=['POST'])
@require_auth
def create_saved_discourse(user_email):
    try:
        request_user_email = get_user_email_from_request()
        if not request_user_email or request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        data = request.json
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        # Support both payload formats:
        # New format: {article_uuid, title, content_preview, link, collection_name, ...}
        # Old format: {discourse: {title, content, source_url, source_citation}, question_context, ...}
        discourse = data.get('discourse', {})
        title = data.get('title') or discourse.get('title', '')
        source_url = data.get('link') or discourse.get('source_url', '')
        article_uuid = data.get('article_uuid') or source_url.replace('/blog/', '') or f"saved-{datetime.now().timestamp()}"
        content_preview = data.get('content_preview') or discourse.get('content', '')
        collection_name = data.get('collection_name') or discourse.get('source_citation', '')
        question_context = data.get('question_context', '')
        highlights = data.get('highlights') or discourse.get('highlights', [])
        # The frontend has always sent `bookmarked`, but it was never stored, so
        # bookmarks did not survive a reload.
        bookmarked = bool(data.get('bookmarked', not highlights))

        if not title:
            return jsonify({'error': 'title is required'}), 400

        client = get_client()
        saved_col = client.collections.get("SavedDiscourse")

        now = datetime.now()
        uuid = saved_col.data.insert(properties={
            "user_email": user_email,
            "article_uuid": article_uuid,
            "title": title,
            "content_preview": content_preview,
            "link": source_url,
            "collection_name": collection_name,
            "question_context": question_context,
            "saved_at": now,
            "highlights_json": json.dumps(highlights),
            "bookmarked": "true" if bookmarked else "false",
        })

        return jsonify({
            "id": str(uuid),
            "user_email": user_email,
            "article_uuid": article_uuid,
            "title": title,
            "content_preview": content_preview,
            "link": source_url,
            "collection_name": collection_name,
            "question_context": question_context,
            "bookmarked": bookmarked,
            "saved_at": now.isoformat(),
            # Include nested discourse object for frontend compatibility
            "discourse": {
                "title": title,
                "content": content_preview,
                "source_url": source_url,
                "source_citation": collection_name,
                "highlights": highlights
            }
        }), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/saved-discourses/<user_email>/<discourse_id>', methods=['PUT'])
@require_auth
def update_saved_discourse(user_email, discourse_id):
    try:
        # Verify the authenticated user matches the path's user_email (matches DELETE pattern)
        request_user_email = get_user_email_from_request()
        if not request_user_email or request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        data = request.json
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        client = get_client()
        saved_col = client.collections.get("SavedDiscourse")

        import uuid
        try:
            uuid_obj = uuid.UUID(discourse_id)
        except ValueError:
            return jsonify({'error': 'Invalid discourse ID'}), 400

        obj = saved_col.query.fetch_object_by_id(uuid_obj)
        if not obj or obj.properties.get("user_email") != user_email:
            return jsonify({'error': 'Saved discourse not found'}), 404

        # Build update properties
        update_props = {}
        if 'highlights' in data:
            update_props['highlights_json'] = json.dumps(data['highlights'])
        if 'bookmarked' in data:
            update_props['bookmarked'] = "true" if data['bookmarked'] in (True, "true") else "false"
        if 'question_context' in data:
            update_props['question_context'] = data['question_context'] or ''

        if update_props:
            # Pin the current effective flag before a highlights-only edit, so
            # emptying a legacy (flagless) row's highlights can't flip it.
            if 'bookmarked' not in update_props and obj.properties.get('bookmarked') is None:
                try:
                    current = json.loads(obj.properties.get('highlights_json') or '[]')
                except (TypeError, ValueError):
                    current = []
                update_props['bookmarked'] = "true" if _saved_bookmarked(obj.properties, current) else "false"
            saved_col.data.update(uuid=uuid_obj, properties=update_props)

        # Return the updated record: the frontend maps this response into its
        # state, and the old {'message': ...} body became an empty phantom entry.
        merged = {**obj.properties, **update_props}
        return jsonify(_saved_discourse_json(uuid_obj, merged)), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/saved-discourses/<user_email>/<discourse_id>', methods=['DELETE'])
@require_auth
def delete_saved_discourse(user_email, discourse_id):
    try:
        request_user_email = get_user_email_from_request()
        if not request_user_email or request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        client = get_client()
        saved_col = client.collections.get("SavedDiscourse")

        import uuid
        try:
            uuid_obj = uuid.UUID(discourse_id)
        except ValueError:
            return jsonify({'error': 'Invalid discourse ID'}), 400

        obj = saved_col.query.fetch_object_by_id(uuid_obj)
        if not obj or obj.properties.get("user_email") != user_email:
            return jsonify({'error': 'Saved discourse not found'}), 404

        saved_col.data.delete_by_id(uuid=uuid_obj)
        return jsonify({'message': 'Discourse removed successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# Chat Endpoints
@app.route('/chats/<user_email>', methods=['GET'])
@require_auth
def get_user_chats(user_email):
    # Flask registers GET /chats/<user_email> and GET /chats/<thread_id> as the
    # same rule, so every GET lands here; a value without '@' is a thread id.
    if '@' not in (user_email or ''):
        return get_chat_thread(user_email)
    try:
        request_user_email = get_user_email_from_request()
        if not request_user_email or request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        client = get_client()
        chat_threads = client.collections.get("ChatThread")
        from db import Filter, Sort

        response = chat_threads.query.fetch_objects(
            filters=Filter.by_property("user_email").equal(request_user_email),
            sort=Sort.by_property("created_at", ascending=False)
        )

        results = []
        for obj in response.objects:
            thread = {
                "id": str(obj.uuid),
                "_id": str(obj.uuid),
                "title": obj.properties.get("title", ""),
                "timestamp": obj.properties.get("created_at", datetime.now()).isoformat()
            }
            messages_json = obj.properties.get("messages_json", "[]")
            thread["messages"] = json.loads(messages_json)
            results.append(thread)

        return jsonify(results), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/chats/<thread_id>', methods=['GET'])
@require_auth
def get_chat_thread(thread_id):
    try:
        user_email = get_user_email_from_request()
        if not user_email:
            return jsonify({'error': 'Authentication required'}), 401

        client = get_client()
        chat_threads = client.collections.get("ChatThread")

        import uuid
        try:
            uuid_obj = uuid.UUID(thread_id)
        except ValueError:
            return jsonify({'error': 'Invalid thread ID'}), 400

        obj = chat_threads.query.fetch_object_by_id(uuid_obj)
        if not obj or obj.properties.get("user_email") != user_email:
            return jsonify({'error': 'Chat thread not found'}), 404

        thread = {
            "id": str(obj.uuid),
            "_id": str(obj.uuid),
            "title": obj.properties.get("title", ""),
            "timestamp": obj.properties.get("created_at", datetime.now()).isoformat()
        }
        thread["messages"] = json.loads(obj.properties.get("messages_json", "[]"))

        return jsonify(thread), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/chats/<user_email>', methods=['POST'])
@require_auth
def create_chat_thread(user_email):
    try:
        data = request.json
        # Trust the token, not the body: the body's user_email was the only
        # check, so anyone signed in could create threads for anyone.
        request_user_email = get_user_email_from_request()
        if not request_user_email or request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403
        body_email = data.get('user_email') if data else None
        if body_email and body_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        if not data or 'title' not in data:
            return jsonify({'error': 'Title is required'}), 400

        client = get_client()
        chat_threads = client.collections.get("ChatThread")

        now = datetime.now()
        uuid = chat_threads.data.insert(properties={
            "user_email": user_email,
            "title": data['title'],
            "created_at": now,
            "last_updated": now,
            "messages_json": "[]"
        })

        thread_data = {
            "id": str(uuid),
            "_id": str(uuid),
            "user_email": user_email,
            "title": data['title'],
            "timestamp": now.isoformat(),
            "messages": []
        }
        return jsonify(thread_data), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/chats/<user_email>/<thread_id>/messages', methods=['POST'])
@require_auth
def add_message_to_thread(user_email, thread_id):
    try:
        request_user_email = get_user_email_from_request()
        if not request_user_email:
            return jsonify({'error': 'Authentication required'}), 401

        if request_user_email != user_email:
            return jsonify({'error': 'Unauthorized access'}), 403

        data = request.json
        if not data or 'question' not in data or 'reply' not in data:
            return jsonify({'error': 'Question and reply are required'}), 400

        client = get_client()
        chat_threads = client.collections.get("ChatThread")

        import uuid
        uuid_obj = uuid.UUID(thread_id)
        obj = chat_threads.query.fetch_object_by_id(uuid_obj)

        if not obj or obj.properties.get("user_email") != user_email:
            return jsonify({'error': 'Chat thread not found'}), 404

        messages = json.loads(obj.properties.get("messages_json", "[]"))
        messages.append({
            'question': data['question'],
            'reply': data['reply'],
            'timestamp': datetime.now().isoformat()
        })

        chat_threads.data.update(
            uuid=uuid_obj,
            properties={
                "messages_json": json.dumps(messages),
                "last_updated": datetime.now()
            }
        )
        return jsonify({'message': 'Message added successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/chats/<thread_id>', methods=['PUT'])
@require_auth
def update_chat_thread(thread_id):
    try:
        data = request.json or {}
        # Owner comes from the token; the body's user_email is not proof of
        # anything (anyone who knew an owner's email could edit their thread).
        user_email = get_user_email_from_request()
        if not user_email:
            return jsonify({'error': 'Authentication required'}), 401

        client = get_client()
        chat_threads = client.collections.get("ChatThread")

        import uuid
        uuid_obj = uuid.UUID(thread_id)
        obj = chat_threads.query.fetch_object_by_id(uuid_obj)

        if not obj or obj.properties.get("user_email") != user_email:
            return jsonify({'error': 'Chat thread not found'}), 404

        update_data = {"last_updated": datetime.now()}
        if 'title' in data:
            update_data['title'] = data['title']
        if 'messages' in data:
            update_data['messages_json'] = json.dumps(data['messages'])

        chat_threads.data.update(uuid=uuid_obj, properties=update_data)
        return jsonify({'message': 'Chat thread updated successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/chats/<thread_id>', methods=['DELETE'])
@require_auth
def delete_chat_thread(thread_id):
    try:
        user_email = get_user_email_from_request()
        if not user_email:
            return jsonify({'error': 'Authentication required'}), 401

        client = get_client()
        chat_threads = client.collections.get("ChatThread")

        import uuid
        uuid_obj = uuid.UUID(thread_id)
        obj = chat_threads.query.fetch_object_by_id(uuid_obj)

        if not obj or obj.properties.get("user_email") != user_email:
            return jsonify({'error': 'Chat thread not found'}), 404

        chat_threads.data.delete_by_id(uuid=uuid_obj)
        return jsonify({'message': 'Chat thread deleted successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ---------------------------------------------------------------------------
# Users & study groups (logic in groups.py)
# ---------------------------------------------------------------------------

@app.errorhandler(GroupError)
def handle_group_error(e):
    return jsonify({'error': e.message}), e.status


def _caller():
    email = get_user_email_from_request()
    if not email:
        raise GroupError(401, 'Authentication required')
    return email


@app.route('/users/me', methods=['GET'])
@require_auth
def get_me():
    email = _caller()
    user = groups_api.ensure_user(email)
    return jsonify(groups_api.public_profile(user, include_email=True)), 200


@app.route('/users/me/username', methods=['PUT'])
@require_auth
def set_my_username():
    data = request.json or {}
    user = groups_api.set_username(_caller(), data.get('username'),
                                   data.get('first_name', ''), data.get('last_name', ''))
    return jsonify(groups_api.public_profile(user, include_email=True)), 200


@app.route('/users/username-available', methods=['GET'])
@require_auth
def username_available():
    username = normalise_username(request.args.get('username'))
    if not USERNAME_RE.match(username):
        return jsonify({'available': False, 'reason': 'invalid'}), 200
    taken = groups_api.username_taken(username, by_email=_caller())
    return jsonify({'available': not taken, 'reason': 'taken' if taken else None}), 200


@app.route('/users/lookup', methods=['GET'])
@require_auth
def lookup_user():
    _caller()
    user = groups_api.lookup_user(request.args.get('q'))
    if not user:
        return jsonify({'error': "There's no Ask Sai Vidya user with that username or email."}), 404
    return jsonify(groups_api.public_profile(user)), 200


@app.route('/groups', methods=['GET'])
@require_auth
def list_groups():
    return jsonify(groups_api.list_for(_caller())), 200


@app.route('/groups', methods=['POST'])
@require_auth
def create_group():
    data = request.json or {}
    return jsonify(groups_api.create(_caller(), data.get('name'), data.get('description', ''))), 201


@app.route('/groups/<group_id>', methods=['GET'])
@require_auth
def get_group(group_id):
    return jsonify(groups_api.detail(group_id, _caller())), 200


@app.route('/groups/<group_id>', methods=['PUT'])
@require_auth
def update_group(group_id):
    data = request.json or {}
    return jsonify(groups_api.update(group_id, _caller(), data.get('name'), data.get('description'))), 200


@app.route('/groups/<group_id>', methods=['DELETE'])
@require_auth
def delete_group(group_id):
    groups_api.delete(group_id, _caller())
    group_files.purge(group_id)
    return jsonify({'message': 'Study group deleted'}), 200


@app.route('/groups/<group_id>/invites', methods=['POST'])
@require_auth
def invite_to_group(group_id):
    data = request.json or {}
    query = data.get('username') or data.get('email') or data.get('q')
    return jsonify(groups_api.invite(group_id, _caller(), query)), 201


@app.route('/groups/<group_id>/invites/accept', methods=['POST'])
@require_auth
def accept_group_invite(group_id):
    return jsonify(groups_api.respond(group_id, _caller(), accept=True)), 200


@app.route('/groups/<group_id>/invites/decline', methods=['POST'])
@require_auth
def decline_group_invite(group_id):
    groups_api.respond(group_id, _caller(), accept=False)
    return jsonify({'message': 'Invitation declined'}), 200


@app.route('/groups/<group_id>/members/<member_id>', methods=['DELETE'])
@require_auth
def remove_group_member(group_id, member_id):
    groups_api.remove_member(group_id, _caller(), member_id)
    return jsonify({'message': 'Member removed'}), 200


@app.route('/groups/<group_id>/discourses', methods=['GET'])
@require_auth
def list_group_discourses(group_id):
    return jsonify(groups_api.list_discourses(group_id, _caller())), 200


@app.route('/groups/<group_id>/discourses', methods=['POST'])
@require_auth
def add_group_discourse(group_id):
    return jsonify(groups_api.add_discourse(group_id, _caller(), request.json or {})), 201


@app.route('/groups/<group_id>/discourses/<gd_id>', methods=['GET'])
@require_auth
def get_group_discourse(group_id, gd_id):
    return jsonify(groups_api.get_discourse(group_id, gd_id, _caller())), 200


@app.route('/groups/<group_id>/discourses/<gd_id>', methods=['DELETE'])
@require_auth
def delete_group_discourse(group_id, gd_id):
    groups_api.delete_discourse(group_id, gd_id, _caller())
    return jsonify({'message': 'Removed from group'}), 200


@app.route('/groups/<group_id>/discourses/<gd_id>/annotations', methods=['GET'])
@require_auth
def list_group_annotations(group_id, gd_id):
    return jsonify(groups_api.list_annotations(group_id, gd_id, _caller())), 200


@app.route('/groups/<group_id>/discourses/<gd_id>/annotations', methods=['POST'])
@require_auth
def add_group_annotation(group_id, gd_id):
    data = request.json or {}
    return jsonify(groups_api.add_annotation(group_id, gd_id, _caller(),
                                             data.get('text'), data.get('comment'))), 201


@app.route('/groups/<group_id>/annotations/<ann_id>', methods=['PUT'])
@require_auth
def update_group_annotation(group_id, ann_id):
    data = request.json or {}
    return jsonify(groups_api.update_annotation(group_id, ann_id, _caller(), data.get('comment'))), 200


@app.route('/groups/<group_id>/annotations/<ann_id>', methods=['DELETE'])
@require_auth
def delete_group_annotation(group_id, ann_id):
    groups_api.delete_annotation(group_id, ann_id, _caller())
    return jsonify({'message': 'Annotation deleted'}), 200


@app.route('/groups/<group_id>/threads', methods=['GET'])
@require_auth
def list_group_threads(group_id):
    return jsonify(groups_api.list_threads(group_id, _caller())), 200


@app.route('/groups/<group_id>/threads', methods=['POST'])
@require_auth
def add_group_thread(group_id):
    data = request.json or {}
    return jsonify(groups_api.add_thread(group_id, _caller(), data.get('thread_id'))), 201


@app.route('/groups/<group_id>/threads/<gt_id>', methods=['GET'])
@require_auth
def get_group_thread(group_id, gt_id):
    return jsonify(groups_api.get_thread(group_id, gt_id, _caller())), 200


@app.route('/groups/<group_id>/threads/<gt_id>', methods=['DELETE'])
@require_auth
def delete_group_thread(group_id, gt_id):
    groups_api.delete_thread(group_id, gt_id, _caller())
    return jsonify({'message': 'Removed from group'}), 200


@app.route('/groups/<group_id>/files', methods=['GET'])
@require_auth
def list_group_files(group_id):
    return jsonify(group_files.list(group_id, _caller())), 200


@app.route('/groups/<group_id>/files', methods=['POST'])
@require_auth
def start_group_file_upload(group_id):
    data = request.json or {}
    return jsonify(group_files.start_upload(group_id, _caller(), data.get('name'),
                                            data.get('size'), data.get('folder_id'))), 201


@app.route('/groups/<group_id>/files/<file_id>', methods=['PUT'])
@require_auth
def update_group_file(group_id, file_id):
    return jsonify(group_files.update_file(group_id, file_id, _caller(), request.json or {})), 200


@app.route('/groups/<group_id>/files/<file_id>', methods=['DELETE'])
@require_auth
def delete_group_file(group_id, file_id):
    group_files.delete_file(group_id, file_id, _caller())
    return jsonify({'message': 'File deleted'}), 200


@app.route('/groups/<group_id>/files/<file_id>/complete', methods=['POST'])
@require_auth
def finish_group_file_upload(group_id, file_id):
    return jsonify(group_files.finish_upload(group_id, file_id, _caller())), 200


@app.route('/groups/<group_id>/files/<file_id>/link', methods=['GET'])
@require_auth
def get_group_file_link(group_id, file_id):
    return jsonify(group_files.link(group_id, file_id, _caller(),
                                    download=request.args.get('download') == '1')), 200


@app.route('/groups/<group_id>/folders', methods=['POST'])
@require_auth
def create_group_folder(group_id):
    data = request.json or {}
    return jsonify(group_files.create_folder(group_id, _caller(), data.get('name'), data.get('parent_id'))), 201


@app.route('/groups/<group_id>/folders/<folder_id>', methods=['PUT'])
@require_auth
def rename_group_folder(group_id, folder_id):
    data = request.json or {}
    return jsonify(group_files.rename_folder(group_id, folder_id, _caller(), data.get('name'))), 200


@app.route('/groups/<group_id>/folders/<folder_id>', methods=['DELETE'])
@require_auth
def delete_group_folder(group_id, folder_id):
    group_files.delete_folder(group_id, folder_id, _caller())
    return jsonify({'message': 'Folder deleted'}), 200


@app.route('/groups/<group_id>/activity', methods=['GET'])
@require_auth
def group_activity(group_id):
    return jsonify(groups_api.activity(group_id, _caller(), request.args.get('since'))), 200


@app.route('/conversation/clear', methods=['POST'])
def clear_conversation():
    try:
        data = request.json
        session_id = data.get('session_id')
        user_id = data.get('user_id')

        if not session_id:
            return jsonify({'error': 'session_id is required'}), 400

        success = clear_conversation_memory(session_id, user_id)
        if success:
            return jsonify({'message': 'Conversation cleared successfully'}), 200
        else:
            return jsonify({'error': 'Failed to clear conversation'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/conversation/history', methods=['GET'])
def get_conversation_history():
    try:
        session_id = request.args.get('session_id')
        user_id = request.args.get('user_id')

        if not session_id:
            return jsonify({'error': 'session_id is required'}), 400

        client = get_client()
        conv_col = client.collections.get("Conversation")
        from db import Filter
        response = conv_col.query.fetch_objects(
            filters=Filter.by_property("session_id").equal(session_id),
            limit=1
        )

        if response.objects:
            obj = response.objects[0]
            messages_json = obj.properties.get("messages_json", "[]")
            messages = json.loads(messages_json)
            last_updated = obj.properties.get("last_updated", datetime.now()).isoformat()

            return jsonify({
                'session_id': session_id,
                'user_id': user_id,
                'messages': messages,
                'last_updated': last_updated
            }), 200
        else:
            return jsonify({
                'session_id': session_id,
                'user_id': user_id,
                'messages': [],
                'last_updated': None
            }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/feedback', methods=['POST'])
def submit_feedback():
    try:
        data = request.json
        if not data:
            return jsonify({'error': 'Request body is required'}), 400

        client = get_client()
        feedback_col = client.collections.get("Feedback")

        # Citations (array of objects) are intentionally not stored; the discourse
        # is captured via its title/id/source and the quote (answer) instead.
        feedback_col.data.insert(properties={
            "question": data.get("question") or "",
            "answer": data.get("answer") or "",
            "feedback_type": data.get("feedbackType") or "",
            "reason": data.get("reason") or "",
            "additional_comments": data.get("additionalComments") or "",
            "discourse_title": data.get("discourseTitle") or "",
            "discourse_id": data.get("discourseId") or "",
            "discourse_source": data.get("discourseSource") or "",
            "created_at": datetime.now()
        })

        return jsonify({'message': 'Feedback submitted successfully'}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ---------------------------------------------------------------------------
# Document export (PowerPoint / Word) — see docexport/__init__.py
#
# Two steps, so the outline can be edited in between:
#   POST /export/outline  {sources, format, title?, audience?, topic?} -> {outline, sources}
#   POST /export/render   {sources, format, outline, filename?}      -> {filename, mime, data_base64}
# Both read the sources from the library again; quote text is never taken from the client.
# ---------------------------------------------------------------------------

def _public_source(src):
    return {
        'id': src['id'],
        'title': src.get('title', ''),
        'attribution': format_attribution(src),
        'quotes': src.get('quotes', []),
        'quote_verified': bool(src.get('quote_verified')),
        'link': src.get('link', ''),
        'book': src.get('book', ''),
        'volume': src.get('volume'),
        'chapter_index': src.get('chapter_index'),
        'year': src.get('year'),
        'date': src.get('date', ''),
        'article_id': src.get('article_id', ''),
    }


def _export_body():
    if not request.is_json or not isinstance(request.json, dict):
        raise SourceError('Request must contain JSON data')
    fmt = (request.json.get('format') or '').lower()
    if fmt not in EXPORT_FORMATS:
        raise SourceError("format must be 'pptx' or 'docx'")
    return request.json, fmt


def _handle_export_outline(user_email):
    try:
        body, fmt = _export_body()
        sources = resolve_sources(body.get('sources'), user_email)
        outline = generate_outline(
            sources, fmt,
            title=body.get('title'), audience=body.get('audience'), topic=body.get('topic'))
        return jsonify({'format': fmt, 'outline': outline,
                        'sources': [_public_source(s) for s in sources]})
    except SourceError as e:
        return jsonify({'error': str(e)}), 400
    except OutlineError as e:
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        logging.error(f"/export/outline failed: {e}")
        return jsonify({'error': 'Could not build an outline'}), 500


def _safe_filename(name, fmt):
    import re as _re
    base = _re.sub(r'[^A-Za-z0-9 _.-]+', '', name or '').strip().replace(' ', '_')[:80]
    return f"{base or 'ask-sai-vidya'}.{fmt}"


def _handle_export_render(user_email):
    import base64
    try:
        body, fmt = _export_body()
        sources = resolve_sources(body.get('sources'), user_email)
        outline = validate_outline(body.get('outline'), [s['id'] for s in sources])
        data = EXPORT_FORMATS[fmt]['render'](outline, sources)
        return jsonify({
            'filename': _safe_filename(body.get('filename') or outline['title'], fmt),
            'mime': EXPORT_FORMATS[fmt]['mime'],
            'data_base64': base64.b64encode(data).decode('ascii'),
        })
    except (SourceError, OutlineError) as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logging.error(f"/export/render failed: {e}")
        return jsonify({'error': 'Could not render the file'}), 500


@app.route('/export/outline', methods=['POST'])
@require_auth
def export_outline():
    """Draft a cited slide-deck/document outline from search results or saved discourses."""
    return _handle_export_outline(get_user_email_from_request())


@app.route('/export/render', methods=['POST'])
@require_auth
def export_render():
    """Render an (optionally edited) outline to .pptx or .docx, returned base64-encoded."""
    return _handle_export_render(get_user_email_from_request())


if __name__ == '__main__':
    # When running directly, typically development mode
    port = int(os.environ.get('FLASK_RUN_PORT', 8000))
    host = os.environ.get('FLASK_RUN_HOST', '0.0.0.0')
    debug_enabled = os.environ.get('FLASK_DEBUG', '0').lower() in ('1', 'true', 'yes')
    app.run(debug=debug_enabled, host=host, port=port)
