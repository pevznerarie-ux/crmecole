from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import uuid

# Sur Railway, stdout n'est pas un terminal : Python bufferise alors les
# print() par blocs au lieu de ligne par ligne, et comme ce process ne
# s'arrête jamais, les messages de démarrage ("[push] ..." notamment)
# pouvaient rester coincés dans ce tampon indéfiniment et ne jamais
# apparaître dans les logs. Forcer le mode ligne par ligne ici pour que
# tous les print() de ce fichier remontent bien dans les logs Railway.
sys.stdout.reconfigure(line_buffering=True)

from fpdf import FPDF
from num2words import num2words

# Notifications push réelles (reçues même app fermée, contrairement à l'ancien
# rappel purement local au navigateur) : py_vapid + pywebpush. Optionnel et
# protégé par un try/except — si l'installation venait à manquer sur un
# environnement, le reste du CRM continue de fonctionner normalement, seules
# les notifications push sont simplement désactivées (voir PUSH_AVAILABLE).
try:
    from py_vapid import Vapid01
    from pywebpush import WebPushException, webpush
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    PUSH_AVAILABLE = True
except Exception:
    PUSH_AVAILABLE = False

PARIS_TZ = ZoneInfo("Europe/Paris")


ROOT = Path(__file__).resolve().parent
DATA_ROOT = Path(os.environ.get("DATA_DIR") or ("/data" if Path("/data").exists() else ROOT))
DATA_ROOT.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_ROOT / "crm-state.json"
DB_FILE = DATA_ROOT / "crm.sqlite"

COLLECTIONS = {
    "records",
    "payments",
    "imports",
    "users",
    "groups",
    "interactions",
    "linkages",
    "customFields",
    "receiptTemplates",
    "savedViews",
    "auditLog",
    "tasks",
    # Ajoutés en même temps que la fonctionnalité "Doublons" : ces 3 champs
    # existaient déjà côté app.js (currentCrmData/bootApp) mais n'étaient pas
    # dans cette liste, donc jamais réellement persistés en base ni renvoyés
    # par GET /api/state (seul le fichier JSON brut les recevait, jamais
    # relu après le tout premier démarrage) — le journal comptable CERFA et
    # les catégories d'interaction personnalisées revenaient donc à zéro/par
    # défaut à chaque nouveau chargement de l'app sur un appareil. Corrigé ici.
    "interactionCategories",
    "receiptLog",
    "dismissedDuplicates",
    # Campagnes de collecte (objectif + période) : les dons y sont rattachés
    # par leur "occasion", qui porte le nom de la campagne.
    "campaigns",
    # Listes d'appel des campagnes : une ligne par contact ciblé
    # { id, campaignId, recordId, status, note, updatedAt, user }. Séparées
    # des campagnes pour que deux personnes qui appellent en même temps des
    # contacts différents de la même liste n'écrasent pas le travail l'une de
    # l'autre (synchronisation ligne par ligne).
    "campaignTargets",
}

# Fichiers statiques que le serveur accepte de servir. Tout le reste du
# dossier (server.py, la base crm.sqlite quand elle vit à côté du code,
# crm-state.json, .git, la signature utilisée pour les reçus...) renvoie 404 :
# avant, SimpleHTTPRequestHandler servait le dossier entier, donc la base
# complète (contacts, dons, mots de passe hachés) pouvait être téléchargée
# sans connexion dès que DATA_DIR n'était pas un volume séparé.
STATIC_FILES = {
    "index.html", "styles.css", "app.js", "app-views.js", "app-tools.js",
    "manifest.json", "service-worker.js", "sample-contacts.js",
}
STATIC_ASSET_EXT = {"png", "jpg", "jpeg", "svg", "webp", "ico"}


def static_allowed(path):
    rel = unquote(path).lstrip("/") or "index.html"
    if rel in STATIC_FILES:
        return True
    if rel.startswith("assets/") and ".." not in rel and not rel.startswith("assets/signatures/"):
        return rel.rsplit(".", 1)[-1].lower() in STATIC_ASSET_EXT
    return False


# Un seul écrivain à la fois sur les données du CRM : garantit que le numéro
# de révision et les modifications d'une synchronisation forment un tout.
WRITE_LOCK = threading.RLock()

# Collections qu'un compte à accès restreint a le droit de modifier.
SCOPED_SYNC_COLLECTIONS = {"records", "payments", "interactions", "auditLog", "tasks"}

# Tentatives de connexion : 10 essais ratés par tranche de 10 minutes, par
# couple (adresse IP, email), pour freiner un essai de mots de passe en série.
LOGIN_WINDOW_SECONDS = 600
LOGIN_MAX_FAILURES = 10
_login_failures = {}


def login_blocked(key):
    now = time.time()
    recent = [t for t in _login_failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    _login_failures[key] = recent
    return len(recent) >= LOGIN_MAX_FAILURES


def login_failed(key):
    _login_failures.setdefault(key, []).append(time.time())


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# ---------- Comptes & sessions --------------------------------------------
# Authentification réelle, séparée du blob JSON générique (COLLECTIONS) pour
# que les identifiants ne transitent jamais par /api/state, qui est un simple
# dump/restauration de tout le CRM. Table dédiée + mots de passe hachés
# (PBKDF2-HMAC-SHA256, sel aléatoire par compte) : aucune dépendance externe.
SESSION_TTL_DAYS = 30
PROFILES = ("Administrateur", "Collecte", "Comptabilité", "Lecture seule")
HASH_ITERATIONS = 200_000


def hash_password(password, salt_hex=None):
    salt_hex = salt_hex or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), HASH_ITERATIONS
    ).hex()
    return digest, salt_hex


def verify_password(password, digest, salt_hex):
    check, _ = hash_password(password, salt_hex)
    return secrets.compare_digest(check, digest)


def init_auth_tables(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            first TEXT,
            last TEXT,
            profile TEXT NOT NULL DEFAULT 'Lecture seule',
            scope_mode TEXT NOT NULL DEFAULT 'all',
            scope_tags TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            last_login TEXT
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """
    )


def b64url(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode()


# ---------- Notifications push (Web Push / VAPID) -------------------------
# Tables dédiées, séparées de COLLECTIONS pour la même raison que
# accounts/sessions : ça ne doit jamais transiter par /api/state.
def init_push_tables(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_seen TEXT NOT NULL
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_push_subscriptions_account ON push_subscriptions(account_id)"
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS notif_prefs (
            account_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            reminder_time TEXT NOT NULL DEFAULT '09:00',
            last_fired_date TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    # Rappels à l'heure précise d'une tâche (dueDate + dueTime) : une ligne par
    # tâche/échéance déjà notifiée, pour n'envoyer chaque rappel qu'une fois
    # (la clé inclut date+heure : si la tâche est replanifiée, on renotifie).
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS push_task_reminders (
            account_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            due_key TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            PRIMARY KEY (account_id, task_id, due_key)
        )
        """
    )


def get_or_create_vapid_keys(db):
    """Génère la paire de clés VAPID une seule fois au tout premier démarrage
    et la stocke dans la table meta (jamais dans /api/state). Évite de devoir
    configurer une variable d'environnement Railway supplémentaire : tout se
    fait automatiquement côté serveur."""
    priv = get_meta(db, "vapidPrivateKey")
    pub = get_meta(db, "vapidPublicKey")
    if priv and pub:
        return priv, pub
    if not PUSH_AVAILABLE:
        return None, None
    vapid = Vapid01()
    vapid.generate_keys()
    priv_value = vapid.private_key.private_numbers().private_value
    priv = b64url(priv_value.to_bytes(32, "big"))
    pub_bytes = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    pub = b64url(pub_bytes)
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", ("vapidPrivateKey", priv))
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", ("vapidPublicKey", pub))
    return priv, pub


def save_push_subscription(account_id, endpoint, p256dh, auth_secret):
    now = now_iso()
    with connect() as db:
        existing = db.execute("SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).fetchone()
        if existing:
            db.execute(
                "UPDATE push_subscriptions SET account_id = ?, p256dh = ?, auth = ?, last_seen = ? WHERE endpoint = ?",
                (account_id, p256dh, auth_secret, now, endpoint),
            )
        else:
            db.execute(
                """
                INSERT INTO push_subscriptions(id, account_id, endpoint, p256dh, auth, created_at, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (f"PUSH-{uuid.uuid4().hex[:10]}", account_id, endpoint, p256dh, auth_secret, now, now),
            )


def remove_push_subscription(account_id, endpoint):
    with connect() as db:
        db.execute("DELETE FROM push_subscriptions WHERE account_id = ? AND endpoint = ?", (account_id, endpoint))


def get_notif_prefs_row(account_id):
    with connect() as db:
        row = db.execute("SELECT * FROM notif_prefs WHERE account_id = ?", (account_id,)).fetchone()
        return dict(row) if row else None


def public_notif_prefs(account_id):
    row = get_notif_prefs_row(account_id)
    if not row:
        return {"enabled": False, "time": "09:00"}
    return {"enabled": bool(row["enabled"]), "time": row.get("reminder_time") or "09:00"}


def set_notif_prefs(account_id, enabled, reminder_time):
    now = now_iso()
    with connect() as db:
        existing = db.execute("SELECT account_id FROM notif_prefs WHERE account_id = ?", (account_id,)).fetchone()
        if existing:
            db.execute(
                "UPDATE notif_prefs SET enabled = ?, reminder_time = ?, updated_at = ? WHERE account_id = ?",
                (1 if enabled else 0, reminder_time, now, account_id),
            )
        else:
            db.execute(
                """
                INSERT INTO notif_prefs(account_id, enabled, reminder_time, last_fired_date, updated_at)
                VALUES (?, ?, ?, NULL, ?)
                """,
                (account_id, 1 if enabled else 0, reminder_time, now),
            )


def _send_to_subscription(priv, sub, payload):
    """Envoie à UN abonnement et renvoie (ok, erreur_ou_None). Supprime
    automatiquement un abonnement révoqué par le navigateur (410 Gone /
    404 Not Found, ex. app désinstallée) pour ne pas réessayer dessus."""
    subscription_info = {
        "endpoint": sub["endpoint"],
        "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
    }
    try:
        webpush(
            subscription_info=subscription_info,
            data=payload,
            vapid_private_key=priv,
            vapid_claims={"sub": "mailto:contact@sinai-ecole.org"},
            ttl=3600,
            timeout=10,
        )
        return True, None
    except WebPushException as exc:
        if exc.status_code in (404, 410):
            with connect() as db:
                db.execute("DELETE FROM push_subscriptions WHERE id = ?", (sub["id"],))
        return False, str(exc)
    except Exception as exc:
        return False, str(exc)


def send_push_to_account(account_id, title, body, tag=None):
    """Envoie une notification push à tous les abonnements connus de ce
    compte (rappel quotidien automatique — erreurs journalisées, jamais
    remontées à l'appelant)."""
    if not PUSH_AVAILABLE:
        return
    with connect() as db:
        priv, _ = get_or_create_vapid_keys(db)
        subs = db.execute("SELECT * FROM push_subscriptions WHERE account_id = ?", (account_id,)).fetchall()
    if not priv or not subs:
        return
    message = {"title": title, "body": body}
    if tag:
        message["tag"] = tag
    payload = json.dumps(message, ensure_ascii=False)
    for sub in subs:
        ok, err = _send_to_subscription(priv, sub, payload)
        if not ok:
            print(f"[push] Echec envoi (compte {account_id}) : {err}")


def send_test_push(account_id):
    """Notification de test envoyée immédiatement (bouton "Envoyer une
    notification de test" des réglages), sans attendre l'heure du rappel ni
    exiger de tâche due — pour vérifier le pipeline de bout en bout sans
    ambiguïté. Renvoie un diagnostic précis plutôt que de rester silencieux,
    car un échec silencieux ici est indiscernable d'un succès côté usager."""
    if not PUSH_AVAILABLE:
        return {"ok": False, "reason": "push_unavailable"}
    with connect() as db:
        priv, _ = get_or_create_vapid_keys(db)
        subs = db.execute("SELECT * FROM push_subscriptions WHERE account_id = ?", (account_id,)).fetchall()
    if not priv:
        return {"ok": False, "reason": "no_vapid_key"}
    if not subs:
        return {"ok": False, "reason": "no_subscription"}
    payload = json.dumps(
        {"title": "Notification de test", "body": "Si tu vois ceci, les notifications push fonctionnent."},
        ensure_ascii=False,
    )
    results = []
    for sub in subs:
        ok, err = _send_to_subscription(priv, sub, payload)
        results.append({"ok": ok, "error": err})
    return {"ok": any(r["ok"] for r in results), "reason": "sent" if any(r["ok"] for r in results) else "all_failed", "results": results}


def push_notification_tick():
    """Un passage de la boucle de fond : pour chaque compte ayant activé les
    rappels, si l'heure choisie (Europe/Paris) est atteinte et que le rappel
    du jour n'est pas déjà parti, cherche les tâches dues aujourd'hui/en
    retard assignées à ce compte et envoie une vraie notification push —
    fonctionne même si l'app est complètement fermée, contrairement à
    l'ancien rappel local au navigateur (API Notification + setInterval)."""
    if not PUSH_AVAILABLE:
        return
    now_paris = datetime.now(PARIS_TZ)
    today = now_paris.date().isoformat()
    now_hm = now_paris.strftime("%H:%M")
    with connect() as db:
        prefs_rows = db.execute("SELECT * FROM notif_prefs WHERE enabled = 1").fetchall()
        if not prefs_rows:
            return
        accounts_by_id = {row["id"]: row for row in db.execute("SELECT * FROM accounts").fetchall()}
        task_rows = db.execute("SELECT payload FROM collection_items WHERE collection = 'tasks'").fetchall()
    tasks = []
    for row in task_rows:
        try:
            tasks.append(json.loads(row["payload"]))
        except Exception:
            continue
    for pref in prefs_rows:
        _send_task_time_reminders(pref["account_id"], accounts_by_id, tasks, now_paris)
    for pref in prefs_rows:
        account_id = pref["account_id"]
        if pref["last_fired_date"] == today:
            continue
        reminder_time = pref["reminder_time"] or "09:00"
        if now_hm < reminder_time:
            continue
        account = accounts_by_id.get(account_id)
        if not account:
            continue
        me = (account["first"] or (account["email"] or "").split("@")[0] or "").strip()
        due = [
            t for t in tasks
            if t.get("status") != "fait" and t.get("dueDate") and t.get("dueDate") <= today
            and (not me or not t.get("assignedTo") or t.get("assignedTo") == me)
        ]
        with connect() as db:
            db.execute(
                "UPDATE notif_prefs SET last_fired_date = ? WHERE account_id = ?",
                (today, account_id),
            )
        if not due:
            continue
        title = "1 tâche à traiter" if len(due) == 1 else f"{len(due)} tâches à traiter"
        body = "\n".join(
            f"• {t.get('title', '')}" + (f" ({t['dueTime']})" if t.get("dueTime") else "")
            for t in due[:5]
        )
        if len(due) > 5:
            body += f"\n… et {len(due) - 5} autre(s)"
        send_push_to_account(account_id, title, body)


# Fenêtre de rattrapage : une tâche dont l'heure est passée depuis moins de ça
# est encore notifiée (redémarrage du serveur, tick manqué) ; au-delà on ne
# notifie plus, pour ne pas inonder l'utilisateur de vieux rappels.
TASK_REMINDER_GRACE = timedelta(minutes=30)


def _send_task_time_reminders(account_id, accounts_by_id, tasks, now_paris):
    """Notification push à l'heure exacte d'une tâche (champ "Heure"), même
    app fermée — en plus du récapitulatif quotidien."""
    account = accounts_by_id.get(account_id)
    if not account:
        return
    me = (account["first"] or (account["email"] or "").split("@")[0] or "").strip()
    for t in tasks:
        if t.get("status") == "fait" or not t.get("id") or not t.get("dueDate") or not t.get("dueTime"):
            continue
        if me and t.get("assignedTo") and t.get("assignedTo") != me:
            continue
        try:
            due_at = datetime.strptime(f"{t['dueDate']} {t['dueTime']}", "%Y-%m-%d %H:%M").replace(tzinfo=PARIS_TZ)
        except ValueError:
            continue
        if not (due_at <= now_paris < due_at + TASK_REMINDER_GRACE):
            continue
        due_key = f"{t['dueDate']} {t['dueTime']}"
        with connect() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO push_task_reminders(account_id, task_id, due_key, sent_at) VALUES(?, ?, ?, ?)",
                (account_id, t["id"], due_key, now_paris.isoformat()),
            )
            already_sent = cur.rowcount == 0
        if already_sent:
            continue
        send_push_to_account(account_id, f"Rappel · {t['dueTime']}", t.get("title", ""), tag=f"task-{t['id']}")


def push_notification_loop():
    while True:
        try:
            push_notification_tick()
        except Exception as exc:
            print(f"[push] Erreur boucle de notifications : {exc}")
        time.sleep(60)


def accounts_count():
    with connect() as db:
        return db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]


def public_account(row):
    d = dict(row)
    d.pop("password_hash", None)
    salt = d.pop("salt", None)
    return {
        "id": d["id"],
        "email": d["email"],
        "first": d.get("first") or "",
        "last": d.get("last") or "",
        "profile": d.get("profile") or "Lecture seule",
        "scopeMode": d.get("scope_mode") or "all",
        "scopeTags": json.loads(d.get("scope_tags") or "[]"),
        "createdAt": d.get("created_at"),
        "lastLogin": d.get("last_login"),
    }


def create_account(email, password, first="", last="", profile="Lecture seule", scope_mode="all", scope_tags=None):
    email = (email or "").strip().lower()
    if not email or not password:
        raise ValueError("Email et mot de passe requis")
    if len(password) < 8:
        raise ValueError("Le mot de passe doit contenir au moins 8 caractères")
    if profile not in PROFILES:
        profile = "Lecture seule"
    digest, salt = hash_password(password)
    account_id = f"U-{uuid.uuid4().hex[:10]}"
    created = now_iso()
    with connect() as db:
        try:
            db.execute(
                """
                INSERT INTO accounts
                    (id, email, password_hash, salt, first, last, profile, scope_mode, scope_tags, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, email, digest, salt, first, last, profile, scope_mode,
                 json.dumps(scope_tags or [], ensure_ascii=False), created),
            )
        except sqlite3.IntegrityError:
            raise ValueError("Un compte existe déjà avec cet email")
        row = db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return public_account(row)


def apply_emergency_password_reset():
    """Réinitialisation de mot de passe en cas de perte, sans jamais faire
    transiter le nouveau mot de passe par le chat ni par le code source :
    comme le mot de passe SMTP, il se règle uniquement dans les variables
    d'environnement Railway (RESET_PASSWORD_EMAIL + RESET_PASSWORD_NEW), que
    Claude ne voit jamais. Un mot de passe est haché à sens unique (PBKDF2) :
    personne, pas même l'administrateur du serveur, ne peut "retrouver"
    l'ancien — seule une réinitialisation est possible. Ce correctif tourne
    à chaque démarrage tant que les deux variables sont présentes : retire-les
    de Railway juste après avoir confirmé la connexion, sinon il se
    redéclenche (sans danger, mais inutile) à chaque redéploiement."""
    email = (os.environ.get("RESET_PASSWORD_EMAIL") or "").strip().lower()
    new_password = os.environ.get("RESET_PASSWORD_NEW") or ""
    if not email or not new_password:
        return
    with connect() as db:
        row = db.execute("SELECT id FROM accounts WHERE email = ?", (email,)).fetchone()
        if not row:
            print(f"[reset-password] Aucun compte avec l'email {email} — rien changé.")
            # Aide à retrouver le bon email : liste les comptes existants
            # (emails seulement, jamais de mot de passe) dans les journaux
            # Railway, visibles uniquement par le propriétaire du projet.
            rows = db.execute("SELECT email, profile FROM accounts ORDER BY created_at").fetchall()
            if rows:
                listing = ", ".join(f"{r['email']} ({r['profile']})" for r in rows)
                print(f"[reset-password] Comptes existants : {listing}")
            else:
                print("[reset-password] Aucun compte dans la base : ouvrez le CRM pour créer le premier compte administrateur.")
            return
        digest, salt = hash_password(new_password)
        db.execute(
            "UPDATE accounts SET password_hash = ?, salt = ? WHERE id = ?",
            (digest, salt, row["id"]),
        )
    print(
        f"[reset-password] Mot de passe réinitialisé pour {email}. "
        "Retire RESET_PASSWORD_EMAIL et RESET_PASSWORD_NEW des variables Railway maintenant."
    )


def create_session(account_id):
    token = secrets.token_urlsafe(32)
    created = now_iso()
    expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)).isoformat()
    with connect() as db:
        db.execute(
            "INSERT INTO sessions(token, account_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, account_id, created, expires),
        )
    return token


def account_from_token(token):
    if not token:
        return None
    with connect() as db:
        row = db.execute(
            "SELECT account_id, expires_at FROM sessions WHERE token = ?", (token,)
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < now_iso():
            db.execute("DELETE FROM sessions WHERE token = ?", (token,))
            return None
        acct = db.execute("SELECT * FROM accounts WHERE id = ?", (row["account_id"],)).fetchone()
        return acct


def scope_visible_record_ids(records, scope_tags):
    allowed = {t.lower() for t in (scope_tags or [])}
    ids = set()
    for r in records:
        if not isinstance(r, dict):
            continue
        if r.get("kind") == "Structure":
            ids.add(r.get("id"))
            continue
        labels = {str(t).lower() for t in ((r.get("tags") or []) + (r.get("segments") or []) + (r.get("groups") or []))}
        if labels & allowed:
            ids.add(r.get("id"))
    return ids


def apply_scope_to_state(data, account):
    """Filtre records/payments/interactions pour un compte à accès restreint.
    Ne modifie jamais les données en base : ne touche que la copie renvoyée."""
    if account["scope_mode"] != "tags":
        return data
    scope_tags = json.loads(account["scope_tags"] or "[]")
    records = data.get("records") or []
    visible_ids = scope_visible_record_ids(records, scope_tags)
    filtered = dict(data)
    filtered["records"] = [r for r in records if r.get("id") in visible_ids]
    filtered["payments"] = [p for p in (data.get("payments") or []) if p.get("recordId") in visible_ids]
    filtered["interactions"] = [i for i in (data.get("interactions") or []) if i.get("recordId") in visible_ids]
    filtered["campaignTargets"] = [t for t in (data.get("campaignTargets") or []) if t.get("recordId") in visible_ids]
    filtered["users"] = []
    return filtered


def connect():
    connection = sqlite3.connect(DB_FILE)
    connection.row_factory = sqlite3.Row
    return connection


# Paires de tags dupliqués repérées dans les données réelles (import historique
# incohérent) : la forme minoritaire est fusionnée dans la forme majoritaire,
# une seule fois, de façon idempotente (drapeau "tagMergeV1" dans meta).
TAG_MERGE_PAIRS = [
    ("AEBH", "AESBH"),
    ("AEBM", "AESBM"),
    ("PBH", "PSBH"),
]


def migrate_merge_duplicate_tags(db):
    if get_meta(db, "tagMergeV1") == "done":
        return
    rows = db.execute(
        "SELECT item_id, payload FROM collection_items WHERE collection = 'records'"
    ).fetchall()
    if not rows:
        # Pas encore de fiches importées : on ne marque rien comme "fait" pour
        # que la fusion s'applique bien dès que les vraies données arrivent
        # (évite de verrouiller le drapeau sur une base encore vide).
        return
    report = {"mergedRecords": [], "pairs": {f"{a}->{b}": 0 for a, b in TAG_MERGE_PAIRS}}
    timestamp = now_iso()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except Exception:
            continue
        tags = payload.get("tags")
        if not isinstance(tags, list) or not tags:
            continue
        changed = False
        for minority, canonical in TAG_MERGE_PAIRS:
            if minority in tags:
                changed = True
                tags = [t for t in tags if t != minority]
                if canonical not in tags:
                    tags.append(canonical)
                report["pairs"][f"{minority}->{canonical}"] += 1
        if changed:
            payload["tags"] = tags
            db.execute(
                "UPDATE collection_items SET payload = ?, updated_at = ? WHERE collection = 'records' AND item_id = ?",
                (json.dumps(payload, ensure_ascii=False), timestamp, row["item_id"]),
            )
            report["mergedRecords"].append(row["item_id"])
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        ("tagMergeV1", "done"),
    )
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        ("tagMergeV1Report", json.dumps(report, ensure_ascii=False)),
    )


UPGRADE_BACKUP_FILE = DATA_ROOT / "crm-avant-mise-a-jour-synchro.sqlite"


def backup_before_upgrade():
    """Copie de sécurité de la base, faite une seule fois : au premier
    démarrage de la version qui enregistre fiche par fiche, AVANT toute
    modification. Elle reste à côté de la base (même volume), n'est jamais
    servie par le serveur, et permet de revenir exactement à l'état d'avant
    la mise à jour si besoin."""
    if not DB_FILE.exists() or UPGRADE_BACKUP_FILE.exists():
        return
    try:
        source = sqlite3.connect(DB_FILE)
        try:
            already = source.execute("SELECT value FROM meta WHERE key = 'keyNormV1'").fetchone()
        except sqlite3.Error:
            already = None
        if already:
            source.close()
            return
        partial = UPGRADE_BACKUP_FILE.with_suffix(".partiel")
        target = sqlite3.connect(partial)
        source.backup(target)
        target.close()
        source.close()
        partial.replace(UPGRADE_BACKUP_FILE)
        size_mb = UPGRADE_BACKUP_FILE.stat().st_size / 1_000_000
        print(f"[sauvegarde] Copie de la base avant mise à jour : {UPGRADE_BACKUP_FILE} ({size_mb:.1f} Mo)")
    except Exception as exc:
        print(f"[sauvegarde] Copie avant mise à jour impossible : {exc}")


def init_db():
    with connect() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        init_auth_tables(db)
        init_push_tables(db)
        get_or_create_vapid_keys(db)
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS collection_items (
                collection TEXT NOT NULL,
                item_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (collection, item_id)
            )
            """
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_collection_position ON collection_items(collection, position)"
        )
        count = db.execute("SELECT COUNT(*) FROM collection_items").fetchone()[0]
        if count == 0 and STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if data.get("version") == 1:
                    write_state_to_db(db, data)
            except Exception:
                pass
        migrate_merge_duplicate_tags(db)
        normalize_item_keys(db)
        db.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso(),))


def item_key(collection, item, position=0):
    if not isinstance(item, dict):
        return f"row-{position}"
    for key in ("id", "email", "name"):
        value = item.get(key)
        if value:
            return str(value)
    if collection == "imports" and (item.get("date") or item.get("file")):
        return f"{item.get('date', '')}:{item.get('file', '')}:{position}"
    if collection == "linkages":
        return f"{item.get('a', '')}:{item.get('roleA', '')}:{item.get('b', '')}:{item.get('roleB', '')}:{position}"
    return f"row-{position}-{uuid.uuid4().hex[:8]}"


def state_from_db():
    with connect() as db:
        count = db.execute("SELECT COUNT(*) FROM collection_items").fetchone()[0]
        if count == 0:
            data = empty_state()
            data["rev"] = current_rev(db)
            return data
        state = {
            "version": 1,
            "rev": current_rev(db),
            "savedAt": get_meta(db, "savedAt") or now_iso(),
            "state": json.loads(get_meta(db, "uiState") or "{}"),
            "holidayNotes": json.loads(get_meta(db, "holidayNotes") or "{}"),
        }
        for collection in COLLECTIONS:
            rows = db.execute(
                """
                SELECT payload
                FROM collection_items
                WHERE collection = ?
                ORDER BY position ASC, item_id ASC
                """,
                (collection,),
            ).fetchall()
            state[collection] = [json.loads(row["payload"]) for row in rows]
        return state


def write_state_to_db(db, data, merge_collections=None):
    """merge_collections=None : comportement historique, remplace tout (utilisé
    pour un compte non restreint). Sinon : fusionne uniquement les collections
    listées (sans jamais supprimer les éléments existants hors de ce lot) et
    ignore complètement les autres collections — utilisé pour un compte à
    accès restreint dont le navigateur ne voit qu'un sous-ensemble des
    données, pour qu'un enregistrement ne puisse jamais effacer ce qu'il ne
    voit pas."""
    saved_at = data.get("savedAt") or now_iso()
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        ("savedAt", saved_at),
    )
    if merge_collections is None:
        db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            ("uiState", json.dumps(data.get("state") or {}, ensure_ascii=False)),
        )
        # holidayNotes est un objet (clé = fête), pas une liste : il suit le
        # même mécanisme que uiState plutôt que COLLECTIONS (qui attend des
        # listes d'éléments).
        db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            ("holidayNotes", json.dumps(data.get("holidayNotes") or {}, ensure_ascii=False)),
        )
    target_collections = merge_collections if merge_collections is not None else COLLECTIONS
    for collection in target_collections:
        if merge_collections is None:
            db.execute("DELETE FROM collection_items WHERE collection = ?", (collection,))
        items = data.get(collection) or []
        if not isinstance(items, list):
            items = []
        timestamp = now_iso()
        for position, item in enumerate(items):
            key = item_key(collection, item, position)
            if merge_collections is not None:
                existing = db.execute(
                    "SELECT position FROM collection_items WHERE collection = ? AND item_id = ?",
                    (collection, key),
                ).fetchone()
                if existing is None:
                    last_position = db.execute(
                        "SELECT COALESCE(MAX(position), -1) FROM collection_items WHERE collection = ?",
                        (collection,),
                    ).fetchone()[0]
                    position = last_position + 1
                else:
                    position = existing["position"]
            db.execute(
                """
                INSERT OR REPLACE INTO collection_items
                    (collection, item_id, position, payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, COALESCE(
                    (SELECT created_at FROM collection_items WHERE collection = ? AND item_id = ?),
                    ?
                ), ?)
                """,
                (
                    collection,
                    key,
                    position,
                    json.dumps(item, ensure_ascii=False),
                    collection,
                    key,
                    timestamp,
                    timestamp,
                ),
            )


def current_rev(db):
    return int(get_meta(db, "rev") or 0)


def bump_rev(db):
    """Numéro de révision des données, augmenté à chaque écriture : le
    navigateur le compare au sien pour savoir si quelqu'un d'autre a modifié
    le CRM entre-temps (et recharger), sans retélécharger toutes les données."""
    rev = current_rev(db) + 1
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('rev', ?)", (str(rev),))
    return rev


def record_in_scope(record, allowed):
    if not isinstance(record, dict):
        return False
    if record.get("kind") == "Structure":
        return True
    labels = {str(t).lower() for t in ((record.get("tags") or []) + (record.get("segments") or []) + (record.get("groups") or []))}
    return bool(labels & allowed)


def apply_sync(db, account, body):
    """Synchronisation fiche par fiche : le navigateur n'envoie que ce qu'il a
    créé, modifié ou supprimé depuis son dernier chargement. Deux personnes
    qui travaillent en même temps ne s'écrasent donc plus leurs données (avant,
    chaque enregistrement renvoyait TOUT le CRM et remplaçait la base entière :
    le dernier à enregistrer effaçait ce que l'autre venait de saisir)."""
    changes = body.get("changes") or {}
    replace = body.get("replace") or {}
    meta = body.get("meta") or {}
    scoped = account["scope_mode"] == "tags"
    denied = []
    applied = 0
    now = now_iso()
    allowed, visible = set(), set()
    if scoped:
        allowed = {str(t).lower() for t in json.loads(account["scope_tags"] or "[]")}
        for row in db.execute("SELECT item_id, payload FROM collection_items WHERE collection = 'records'").fetchall():
            try:
                if record_in_scope(json.loads(row["payload"]), allowed):
                    visible.add(row["item_id"])
            except Exception:
                continue

    def payload_of(collection, key):
        row = db.execute(
            "SELECT payload FROM collection_items WHERE collection = ? AND item_id = ?", (collection, key)
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload"])
        except Exception:
            return None

    # Les fiches d'abord : un don créé en même temps que son contact doit
    # trouver ce contact déjà dans le périmètre visible.
    for collection in sorted(changes, key=lambda c: 0 if c == "records" else 1):
        if collection not in COLLECTIONS:
            continue
        if scoped and collection not in SCOPED_SYNC_COLLECTIONS:
            denied.append(collection)
            continue
        change = changes.get(collection) or {}
        upserts = change.get("upsert") or []
        removes = change.get("remove") or []
        min_pos = db.execute(
            "SELECT COALESCE(MIN(position), 0) FROM collection_items WHERE collection = ?", (collection,)
        ).fetchone()[0]
        # Parcours à l'envers : le premier élément de la liste reçoit la plus
        # petite position, donc l'ordre "plus récent en premier" est conservé.
        for item in reversed(upserts):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            key = str(item["id"])
            existing = db.execute(
                "SELECT position, created_at FROM collection_items WHERE collection = ? AND item_id = ?",
                (collection, key),
            ).fetchone()
            if scoped:
                if collection == "records":
                    if not record_in_scope(item, allowed) or (existing and key not in visible):
                        denied.append(key)
                        continue
                    visible.add(key)
                elif collection in ("payments", "interactions") and item.get("recordId") not in visible:
                    denied.append(key)
                    continue
            if existing:
                position, created_at = existing["position"], existing["created_at"]
            else:
                min_pos -= 1
                position, created_at = min_pos, now
            db.execute(
                """
                INSERT OR REPLACE INTO collection_items
                    (collection, item_id, position, payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (collection, key, position, json.dumps(item, ensure_ascii=False), created_at, now),
            )
            applied += 1
        for key in removes:
            key = str(key)
            if scoped:
                if collection == "auditLog":
                    continue
                if collection == "records" and key not in visible:
                    denied.append(key)
                    continue
                if collection in ("payments", "interactions"):
                    current = payload_of(collection, key)
                    if current is not None and current.get("recordId") not in visible:
                        denied.append(key)
                        continue
            cursor = db.execute(
                "DELETE FROM collection_items WHERE collection = ? AND item_id = ?", (collection, key)
            )
            applied += cursor.rowcount
    if not scoped:
        # Petites listes de réglages (ou listes sans identifiant par élément) :
        # remplacées d'un bloc quand elles changent.
        for collection, items in replace.items():
            if collection not in COLLECTIONS or not isinstance(items, list):
                continue
            db.execute("DELETE FROM collection_items WHERE collection = ?", (collection,))
            for position, item in enumerate(items):
                db.execute(
                    """
                    INSERT OR REPLACE INTO collection_items
                        (collection, item_id, position, payload, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (collection, item_key(collection, item, position), position,
                     json.dumps(item, ensure_ascii=False), now, now),
                )
            applied += 1
        if isinstance(meta.get("holidayNotes"), dict):
            db.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('holidayNotes', ?)",
                (json.dumps(meta["holidayNotes"], ensure_ascii=False),),
            )
            applied += 1
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('savedAt', ?)", (now,))
    rev = bump_rev(db) if applied else current_rev(db)
    return {"ok": True, "rev": rev, "applied": applied, "denied": denied}


def normalize_item_keys(db):
    """Une seule fois : aligne la clé de stockage de chaque élément sur son
    champ "id" quand il en a un. La synchronisation fiche par fiche retrouve
    les éléments par leur id ; quelques lignes anciennes avaient été rangées
    sous une autre clé (email, nom...)."""
    if get_meta(db, "keyNormV1") == "done":
        return
    rows = db.execute("SELECT collection, item_id, payload FROM collection_items").fetchall()
    for row in rows:
        try:
            item = json.loads(row["payload"])
        except Exception:
            continue
        if not isinstance(item, dict) or not item.get("id"):
            continue
        key = str(item["id"])
        if key == row["item_id"]:
            continue
        taken = db.execute(
            "SELECT 1 FROM collection_items WHERE collection = ? AND item_id = ?", (row["collection"], key)
        ).fetchone()
        if taken:
            continue
        db.execute(
            "UPDATE collection_items SET item_id = ? WHERE collection = ? AND item_id = ?",
            (key, row["collection"], row["item_id"]),
        )
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('keyNormV1', 'done')")


def allocate_receipt_numbers(year, count):
    """Numéros de reçus fiscaux attribués par le serveur, un par un et sans
    trou ni doublon, même si deux personnes génèrent des reçus au même moment
    (avant, chaque navigateur calculait le numéro suivant de son côté)."""
    prefix = f"RF-{year}-"
    with WRITE_LOCK, connect() as db:
        highest = int(get_meta(db, f"receiptSeq:{year}") or 0)
        rows = db.execute(
            "SELECT payload FROM collection_items WHERE collection = 'payments' AND payload LIKE ?",
            (f"%{prefix}%",),
        ).fetchall()
        for row in rows:
            try:
                number = str(json.loads(row["payload"]).get("receiptNumber") or "")
            except Exception:
                continue
            if number.startswith(prefix):
                try:
                    highest = max(highest, int(number[len(prefix):]))
                except ValueError:
                    continue
        numbers = [f"{prefix}{highest + i + 1:04d}" for i in range(count)]
        db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"receiptSeq:{year}", str(highest + count)),
        )
    return numbers


# Copie JSON de secours : réécrite au plus une fois toutes les 20 secondes
# (dans un fil à part) au lieu de l'être à chaque enregistrement — avec
# plusieurs milliers de dons, relire toute la base et réécrire un fichier de
# plusieurs Mo à chaque clic ralentissait chaque sauvegarde.
_backup_dirty = threading.Event()


def schedule_backup():
    _backup_dirty.set()


def backup_loop():
    while True:
        _backup_dirty.wait()
        time.sleep(20)
        _backup_dirty.clear()
        try:
            with connect() as db:
                rebuild_state_backup(db, touch_saved_at=False)
        except Exception as exc:
            print(f"[backup] Copie JSON de secours impossible : {exc}")


def empty_state():
    data = {"version": 1, "rev": 0, "savedAt": now_iso(), "state": {}, "holidayNotes": {}}
    for collection in COLLECTIONS:
        data[collection] = []
    return data


def persist_json_backup(data):
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def api_counts():
    with connect() as db:
        rows = db.execute(
            "SELECT collection, COUNT(*) AS count FROM collection_items GROUP BY collection ORDER BY collection"
        ).fetchall()
        return {row["collection"]: row["count"] for row in rows}


def list_collection(collection, query=None):
    with connect() as db:
        rows = db.execute(
            """
            SELECT item_id, payload, created_at, updated_at
            FROM collection_items
            WHERE collection = ?
            ORDER BY position ASC, item_id ASC
            """,
            (collection,),
        ).fetchall()
    items = []
    q = (query or "").lower().strip()
    for row in rows:
        item = json.loads(row["payload"])
        item["_backendId"] = row["item_id"]
        item["_createdAt"] = row["created_at"]
        item["_updatedAt"] = row["updated_at"]
        if not q or q in json.dumps(item, ensure_ascii=False).lower():
            items.append(item)
    return items


def get_item(collection, item_id):
    with connect() as db:
        row = db.execute(
            """
            SELECT item_id, payload, created_at, updated_at
            FROM collection_items
            WHERE collection = ? AND item_id = ?
            """,
            (collection, item_id),
        ).fetchone()
    if not row:
        return None
    item = json.loads(row["payload"])
    item["_backendId"] = row["item_id"]
    item["_createdAt"] = row["created_at"]
    item["_updatedAt"] = row["updated_at"]
    return item


def upsert_item(collection, data, item_id=None):
    if not isinstance(data, dict):
        raise ValueError("JSON object expected")
    key = item_id or item_key(collection, data, 0)
    if not data.get("id") and collection in {"records", "payments", "interactions"}:
        data["id"] = key
    with connect() as db:
        last_position = db.execute(
            "SELECT COALESCE(MAX(position), -1) FROM collection_items WHERE collection = ?",
            (collection,),
        ).fetchone()[0]
        existing = db.execute(
            "SELECT position, created_at FROM collection_items WHERE collection = ? AND item_id = ?",
            (collection, key),
        ).fetchone()
        position = existing["position"] if existing else last_position + 1
        created_at = existing["created_at"] if existing else now_iso()
        updated_at = now_iso()
        db.execute(
            """
            INSERT OR REPLACE INTO collection_items
                (collection, item_id, position, payload, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (collection, key, position, json.dumps(data, ensure_ascii=False), created_at, updated_at),
        )
        bump_rev(db)
        rebuild_state_backup(db)
    return get_item(collection, key)


def delete_item(collection, item_id):
    with connect() as db:
        cursor = db.execute(
            "DELETE FROM collection_items WHERE collection = ? AND item_id = ?",
            (collection, item_id),
        )
        deleted = cursor.rowcount > 0
        if deleted:
            bump_rev(db)
            rebuild_state_backup(db)
    return deleted


def rebuild_state_backup(db, touch_saved_at=True):
    data = {
        "version": 1,
        "savedAt": now_iso() if touch_saved_at else (get_meta(db, "savedAt") or now_iso()),
        "state": json.loads(get_meta(db, "uiState") or "{}"),
        "holidayNotes": json.loads(get_meta(db, "holidayNotes") or "{}"),
    }
    if touch_saved_at:
        db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", ("savedAt", data["savedAt"]))
    for collection in COLLECTIONS:
        rows = db.execute(
            "SELECT payload FROM collection_items WHERE collection = ? ORDER BY position ASC, item_id ASC",
            (collection,),
        ).fetchall()
        data[collection] = [json.loads(row["payload"]) for row in rows]
    persist_json_backup(data)


# ---------- Génération du reçu fiscal (CERFA 2041-RD) ----------------------
# Reproduit le contenu du modèle papier utilisé jusqu'ici par Les Institutions
# Sinaï (précédemment généré via un prestataire externe) : mêmes rubriques,
# mêmes mentions légales, même ordre. Le PDF est construit à la demande à
# partir des données envoyées par le client (app.js) — le serveur ne stocke
# rien de plus que ce qui existe déjà dans le CRM (payments/records).
LOGO_PATH = ROOT / "assets" / "logo-sinai.png"
SIGNATURE_PATH = ROOT / "assets" / "signatures" / "signature-yossef-pevzner.png"


def amount_in_words_fr(amount):
    """Ex: 52 -> 'cinquante-deux euros', 52.5 -> 'cinquante-deux euros et
    cinquante centimes'. Utilisé sur le reçu fiscal, qui doit indiquer le
    montant en toutes lettres en plus des chiffres."""
    amount = round(float(amount or 0), 2)
    euros = int(amount)
    centimes = round((amount - euros) * 100)
    words = num2words(euros, lang="fr")
    text = f"{words} {'euro' if euros == 1 else 'euros'}"
    if centimes:
        text += f" et {num2words(centimes, lang='fr')} {'centime' if centimes == 1 else 'centimes'}"
    return text


def build_cerfa_pdf(payload):
    entity = payload.get("entity") or {}
    receipt_number = str(payload.get("receiptNumber") or "")
    donor_name = str(payload.get("donorName") or "")
    donor_address = str(payload.get("donorAddress") or "")
    amount = payload.get("amount") or 0
    article_cgi = payload.get("articleCgi") or "200"  # "200" | "238bis" | "978"
    mode_versement = str(payload.get("modeVersement") or "-")
    date_long = str(payload.get("dateLong") or "")

    pdf = FPDF(format="A4", unit="mm")
    pdf.set_auto_page_break(auto=False)
    pdf.add_font("DejaVu", "", str(ROOT / "assets" / "fonts" / "DejaVuSans.ttf"))
    pdf.add_font("DejaVu", "B", str(ROOT / "assets" / "fonts" / "DejaVuSans-Bold.ttf"))
    pdf.add_font("DejaVu", "I", str(ROOT / "assets" / "fonts" / "DejaVuSans-Oblique.ttf"))
    pdf.add_page()
    pdf.set_margins(12, 12, 12)
    page_w = pdf.w - 24  # largeur utile entre les marges

    right_col_w = 62
    right_col_x = 12 + page_w - right_col_w

    # ---- En-tête : référence CERFA officielle + titre + n° de reçu -------
    pdf.set_xy(12, 12)
    pdf.set_font("DejaVu", "B", 9)
    pdf.multi_cell(35, 4, "2041-RD\nCERFA\nN° 11580*05", align="L")

    pdf.set_xy(47, 12)
    pdf.set_font("DejaVu", "B", 10.5)
    pdf.multi_cell(
        page_w - 35 - right_col_w, 4.4,
        "Reçu des dons et versements effectués par les particuliers "
        "au titre des articles 200 et 978 du code général des impôts",
        align="C",
    )

    pdf.set_xy(right_col_x, 12)
    pdf.set_font("DejaVu", "", 8)
    pdf.multi_cell(right_col_w, 4, "N° d'ordre du reçu", align="R")
    pdf.set_xy(right_col_x, 16.5)
    pdf.set_font("DejaVu", "B", 10)
    pdf.multi_cell(right_col_w, 4.5, receipt_number, align="R")

    y = 32
    # ---- Logo émetteur (gauche) + bloc adresse du donateur (droite, pour
    # une éventuelle mise sous pli fenêtre) ---------------------------------
    if LOGO_PATH.exists():
        try:
            pdf.image(str(LOGO_PATH), x=12, y=y, w=32)
        except Exception:
            pass
    pdf.set_xy(right_col_x, y)
    pdf.set_font("DejaVu", "B", 10)
    pdf.multi_cell(right_col_w, 5, donor_name, align="R")
    address_bottom = pdf.get_y()
    pdf.set_font("DejaVu", "", 9)
    for line in donor_address.split(", "):
        pdf.set_x(right_col_x)
        pdf.multi_cell(right_col_w, 4.6, line, align="R")
        address_bottom = pdf.get_y()

    y = max(y + 32, address_bottom + 4)

    def section_bar(label, y):
        pdf.set_xy(12, y)
        pdf.set_fill_color(224, 224, 224)
        pdf.set_font("DejaVu", "B", 9.5)
        pdf.cell(page_w, 6.5, label, border=1, align="C", fill=True)
        return y + 6.5

    def kv_row(label, value, y, bold_value=True):
        pdf.set_xy(14, y)
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(58, 5.6, label, align="L")
        pdf.set_font("DejaVu", "B" if bold_value else "", 9)
        pdf.set_x(72)
        pdf.multi_cell(page_w - 60, 5.6, value or "-", align="L")
        return y + 5.8

    # ---- BENEFICIAIRE DU DON ----------------------------------------------
    y = section_bar("BENEFICIAIRE DU DON", y)
    box_top = y
    y = kv_row("NOM OU DENOMINATION :", entity.get("name", ""), y)
    y = kv_row("Numéro SIREN ou RNA :", entity.get("siren", ""), y)
    y = kv_row("ADRESSE ASSOCIATION :", entity.get("address", ""), y)
    y = kv_row("OBJET :", entity.get("objet", ""), y, bold_value=False)
    y = kv_row("QUALITE DE L'ORGANISME :", entity.get("qualite", ""), y, bold_value=False)
    pdf.rect(12, box_top, page_w, y - box_top)
    y += 3

    pdf.set_xy(12, y)
    pdf.set_font("DejaVu", "", 9.5)
    pdf.multi_cell(
        page_w, 5,
        "Le bénéficiaire reconnaît avoir reçu au titre des dons et versements "
        "ouvrant droit à réduction d'impôt, la somme de", align="L",
    )
    y = pdf.get_y() + 3

    amount_str = f"{amount:g}" if float(amount) == int(amount) else f"{amount:.2f}".replace(".", ",")
    amount_line = f"***{amount_str} Euros*** {amount_in_words_fr(amount)}"
    # Réduit progressivement la police si le montant en toutes lettres est
    # trop long pour tenir sur une seule ligne (gros dons, longues sommes).
    font_size = 11
    pdf.set_font("DejaVu", "B", font_size)
    while pdf.get_string_width(amount_line) > page_w - 6 and font_size > 7:
        font_size -= 0.5
        pdf.set_font("DejaVu", "B", font_size)
    pdf.set_xy(12, y)
    pdf.multi_cell(page_w, 7, amount_line, border=1, align="C")
    y = pdf.get_y() + 5

    # ---- DONATEUR ----------------------------------------------------------
    y = section_bar("DONATEUR", y)
    box_top = y
    y = kv_row("NOM OU DENOMINATION :", donor_name, y)
    y = kv_row("ADRESSE DONATEUR :", donor_address, y)
    pdf.rect(12, box_top, page_w, y - box_top)
    y += 5

    pdf.set_xy(12, y)
    pdf.set_font("DejaVu", "B", 9.5)
    pdf.multi_cell(
        page_w, 4.6,
        "Le bénéficiaire certifie sur l'honneur que les dons et versements qu'il reçoit\n"
        "ouvrent droit à la réduction d'impôt prévue à l'article", align="C",
    )
    y += 10

    def checkbox_row(y, items, checked_key, cols=None):
        cols = cols or len(items)
        col_w = page_w / cols
        for i, (key, label) in enumerate(items):
            col = i % cols
            row = i // cols
            x = 12 + col * col_w
            row_y = y + row * 8
            pdf.rect(x, row_y, 3.6, 3.6)
            if key == checked_key:
                pdf.set_xy(x, row_y - 0.6)
                pdf.set_font("DejaVu", "B", 9)
                pdf.cell(3.6, 4.6, "X", align="C")
            pdf.set_xy(x + 5, row_y - 0.8)
            pdf.set_font("DejaVu", "", 8.5)
            pdf.cell(col_w - 5, 4.6, label)
        rows = -(-len(items) // cols)  # arrondi au supérieur
        return y + rows * 8

    y = checkbox_row(y, [("200", "200 du CGI"), ("238bis", "238 bis du CGI"), ("978", "978 du CGI")], article_cgi)

    pdf.set_xy(12, y)
    pdf.set_font("DejaVu", "B", 9)
    pdf.cell(page_w, 5, "Forme du don", align="L")
    y += 6
    y = checkbox_row(
        y,
        [("acte_authentique", "Acte authentique"), ("acte_seing_prive", "Acte sous seing privé"),
         ("don_manuel", "Déclaration de don manuel"), ("autre_forme", "Autres")],
        "don_manuel",
        cols=2,
    )

    pdf.set_xy(12, y)
    pdf.set_font("DejaVu", "B", 9)
    pdf.cell(page_w, 5, "Nature du don", align="L")
    y += 6
    y = checkbox_row(
        y,
        [("numeraire", "Numéraire"), ("titres", "Titres de sociétés cotées"), ("autre_nature", "Autres")],
        "numeraire",
    )

    y += 6
    pdf.line(12, y, 12 + page_w, y)
    y += 5
    pdf.set_xy(12, y)
    pdf.set_font("DejaVu", "", 9.5)
    pdf.cell(page_w / 2, 5, f"Mode de versement : {mode_versement}")
    pdf.set_xy(12 + page_w / 2, y)
    pdf.set_font("DejaVu", "", 9.5)
    pdf.cell(page_w / 2, 5, "Date et signature", align="R")
    y += 6
    pdf.set_xy(12 + page_w / 2, y)
    pdf.set_font("DejaVu", "B", 9.5)
    pdf.cell(page_w / 2, 5, date_long, align="R")
    y += 7

    # Cachet/signature scannés, si le fichier a été fourni ; sinon on se
    # contente du nom et de la fonction imprimés (fallback en attendant).
    if SIGNATURE_PATH.exists():
        try:
            sig_w = 45
            sig_h = sig_w * 427 / 1356  # ratio de l'image source
            sig_x = 12 + page_w - sig_w
            pdf.image(str(SIGNATURE_PATH), x=sig_x, y=y - 2, w=sig_w, h=sig_h)
            y += sig_h + 1
        except Exception:
            pass

    pdf.set_xy(12 + page_w / 2, y)
    pdf.set_font("DejaVu", "I", 9)
    pdf.cell(page_w / 2, 5, entity.get("signatoryName", ""), align="R")
    y += 4.5
    pdf.set_xy(12 + page_w / 2, y)
    pdf.set_font("DejaVu", "", 8)
    pdf.cell(page_w / 2, 5, entity.get("signatoryTitle", ""), align="R")

    return bytes(pdf.output())


class SinaiCrmHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    # ---------- Authentification --------------------------------------
    def bearer_token(self):
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return None

    def current_account(self):
        return account_from_token(self.bearer_token())

    def require_account(self, admin_only=False):
        account = self.current_account()
        if not account:
            self.send_error_json(401, "Connexion requise")
            return None
        if admin_only and account["profile"] != "Administrateur":
            self.send_error_json(403, "Réservé aux administrateurs")
            return None
        return account

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/health":
            # Volontairement minimal : cette route est publique (sonde Railway),
            # elle ne doit rien révéler sur la base ni sur son contenu.
            self.send_json({"ok": True})
            return
        if not path.startswith("/api/") and not static_allowed(path):
            self.send_error_json(404, "Introuvable")
            return
        if path == "/api/auth/status":
            self.send_json({"setupRequired": accounts_count() == 0})
            return
        if path == "/api/auth/me":
            account = self.require_account()
            if not account:
                return
            self.send_json(public_account(account))
            return
        if path == "/api/accounts":
            if not self.require_account(admin_only=True):
                return
            with connect() as db:
                rows = db.execute("SELECT * FROM accounts ORDER BY created_at ASC").fetchall()
            self.send_json({"items": [public_account(r) for r in rows]})
            return
        if path == "/api/admin/tag-merge-report":
            if not self.require_account(admin_only=True):
                return
            with connect() as db:
                raw = get_meta(db, "tagMergeV1Report")
            self.send_json(json.loads(raw) if raw else {"mergedRecords": [], "pairs": {}})
            return

        # Tout le reste de l'API nécessite une session valide.
        if path.startswith("/api/"):
            account = self.require_account()
            if not account:
                return

        if path == "/api/state":
            data = state_from_db()
            data = apply_scope_to_state(data, account)
            self.send_json(data)
            return
        if path == "/api/rev":
            with connect() as db:
                self.send_json({"rev": current_rev(db)})
            return
        if path == "/api/backup":
            # Sauvegarde complète téléchargeable : administrateurs voyant tout.
            if account["profile"] != "Administrateur" or account["scope_mode"] != "all":
                self.send_error_json(403, "Réservé aux administrateurs")
                return
            payload = json.dumps(state_from_db(), ensure_ascii=False, indent=1).encode("utf-8")
            stamp = datetime.now(PARIS_TZ).strftime("%Y-%m-%d")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="sauvegarde-crm-sinai-{stamp}.json"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/api/collections":
            if not self.require_full_admin(account):
                return
            self.send_json({"collections": sorted(COLLECTIONS), "counts": api_counts()})
            return
        if path == "/api/push/vapid-public-key":
            with connect() as db:
                _, pub = get_or_create_vapid_keys(db)
            self.send_json({"publicKey": pub, "available": PUSH_AVAILABLE})
            return
        if path == "/api/push/prefs":
            self.send_json(public_notif_prefs(account["id"]))
            return
        route = self.collection_route(path)
        if route:
            if not self.require_full_admin(account):
                return
            collection, item_id = route
            if item_id:
                item = get_item(collection, item_id)
                if item is None:
                    self.send_error_json(404, "Element introuvable")
                else:
                    self.send_json(item)
            else:
                self.send_json({
                    "items": list_collection(collection, (query.get("q") or [""])[0]),
                    "count": len(list_collection(collection, (query.get("q") or [""])[0])),
                })
            return
        super().do_GET()

    def do_HEAD(self):
        path = urlparse(self.path).path
        if path.startswith("/api/") or not static_allowed(path):
            self.send_response(404)
            self.end_headers()
            return
        super().do_HEAD()

    def require_full_admin(self, account):
        """Les routes génériques /api/<collection> lisent et écrivent toute la
        base sans tenir compte du périmètre ni du profil : elles sont donc
        réservées aux administrateurs qui voient déjà tout."""
        if account["profile"] != "Administrateur" or account["scope_mode"] != "all":
            self.send_error_json(403, "Réservé aux administrateurs")
            return False
        return True

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/auth/setup":
            if accounts_count() > 0:
                self.send_error_json(409, "Un compte administrateur existe déjà")
                return
            data = self.read_json()
            try:
                account = create_account(
                    data.get("email"), data.get("password"),
                    first=data.get("first", ""), last=data.get("last", ""),
                    profile="Administrateur", scope_mode="all",
                )
            except ValueError as exc:
                self.send_error_json(400, str(exc))
                return
            token = create_session(account["id"])
            self.send_json({"token": token, "account": account}, status=201)
            return

        if path == "/api/auth/login":
            data = self.read_json()
            email = (data.get("email") or "").strip().lower()
            password = data.get("password") or ""
            throttle_key = f"{self.client_address[0]}|{email}"
            if login_blocked(throttle_key):
                self.send_error_json(429, "Trop de tentatives. Réessayez dans quelques minutes.")
                return
            with connect() as db:
                row = db.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
            if not row or not verify_password(password, row["password_hash"], row["salt"]):
                login_failed(throttle_key)
                self.send_error_json(401, "Email ou mot de passe incorrect")
                return
            with connect() as db:
                db.execute("UPDATE accounts SET last_login = ? WHERE id = ?", (now_iso(), row["id"]))
            token = create_session(row["id"])
            self.send_json({"token": token, "account": public_account(row)})
            return

        if path == "/api/auth/logout":
            token = self.bearer_token()
            if token:
                with connect() as db:
                    db.execute("DELETE FROM sessions WHERE token = ?", (token,))
            self.send_json({"ok": True})
            return

        if path == "/api/accounts":
            if not self.require_account(admin_only=True):
                return
            data = self.read_json()
            try:
                account = create_account(
                    data.get("email"), data.get("password"),
                    first=data.get("first", ""), last=data.get("last", ""),
                    profile=data.get("profile", "Lecture seule"),
                    scope_mode=data.get("scopeMode", "all"),
                    scope_tags=data.get("scopeTags") or [],
                )
            except ValueError as exc:
                self.send_error_json(400, str(exc))
                return
            self.send_json(account, status=201)
            return

        # Tout le reste de l'API nécessite une session valide.
        account = self.require_account()
        if not account:
            return

        if path == "/api/auth/password":
            # Chacun peut changer son propre mot de passe (avant, seul un
            # administrateur pouvait le faire depuis la gestion des comptes).
            data = self.read_json()
            current = data.get("current") or ""
            new_password = data.get("new") or ""
            if not verify_password(current, account["password_hash"], account["salt"]):
                self.send_error_json(400, "Mot de passe actuel incorrect")
                return
            if len(new_password) < 8:
                self.send_error_json(400, "Le nouveau mot de passe doit contenir au moins 8 caractères")
                return
            digest, salt = hash_password(new_password)
            with connect() as db:
                db.execute("UPDATE accounts SET password_hash = ?, salt = ? WHERE id = ?", (digest, salt, account["id"]))
                # Les autres appareils connectés avec l'ancien mot de passe sont déconnectés.
                db.execute("DELETE FROM sessions WHERE account_id = ? AND token != ?", (account["id"], self.bearer_token()))
            self.send_json({"ok": True})
            return

        if path == "/api/sync":
            if account["profile"] == "Lecture seule":
                self.send_error_json(403, "Compte en lecture seule : enregistrement impossible")
                return
            body = self.read_json()
            if body.get("version") != 1:
                self.send_error_json(400, "Version de synchronisation non supportée")
                return
            with WRITE_LOCK, connect() as db:
                result = apply_sync(db, account, body)
            schedule_backup()
            self.send_json(result)
            return

        if path == "/api/receipt-number":
            if account["profile"] == "Lecture seule":
                self.send_error_json(403, "Compte en lecture seule")
                return
            data = self.read_json()
            try:
                year = int(data.get("year") or datetime.now(PARIS_TZ).year)
                count = max(1, min(int(data.get("count") or 1), 2000))
            except (TypeError, ValueError):
                self.send_error_json(400, "Paramètres invalides")
                return
            self.send_json({"numbers": allocate_receipt_numbers(year, count)})
            return

        if path == "/api/push/subscribe":
            data = self.read_json()
            endpoint = (data.get("endpoint") or "").strip()
            keys = data.get("keys") or {}
            p256dh = (keys.get("p256dh") or "").strip()
            auth_secret = (keys.get("auth") or "").strip()
            if not endpoint or not p256dh or not auth_secret:
                self.send_error_json(400, "Abonnement push incomplet")
                return
            save_push_subscription(account["id"], endpoint, p256dh, auth_secret)
            self.send_json({"ok": True})
            return

        if path == "/api/push/unsubscribe":
            data = self.read_json()
            endpoint = (data.get("endpoint") or "").strip()
            if endpoint:
                remove_push_subscription(account["id"], endpoint)
            self.send_json({"ok": True})
            return

        if path == "/api/push/prefs":
            data = self.read_json()
            enabled = bool(data.get("enabled"))
            reminder_time = data.get("time") or "09:00"
            set_notif_prefs(account["id"], enabled, reminder_time)
            self.send_json(public_notif_prefs(account["id"]))
            return

        if path == "/api/push/test":
            self.send_json(send_test_push(account["id"]))
            return

        if path == "/api/receipt-pdf":
            try:
                payload = self.read_json()
                pdf_bytes = build_cerfa_pdf(payload)
            except Exception as exc:
                self.send_error_json(400, f"Impossible de générer le PDF : {exc}")
                return
            number = (payload.get("receiptNumber") or "recu").replace("/", "-")
            self.send_pdf(pdf_bytes, f"recu-{number}.pdf")
            return

        if path == "/api/state":
            if account["profile"] == "Lecture seule":
                self.send_error_json(403, "Compte en lecture seule : enregistrement impossible")
                return
            # Ancienne route "tout renvoyer, tout remplacer". L'app enregistre
            # désormais fiche par fiche (/api/sync). Un appareil resté sur une
            # ancienne version en cache enverrait ici une copie complète et
            # périmée du CRM, qui effacerait le travail fait entre-temps par
            # les autres : on la refuse, avec un message qui s'affiche tel
            # quel dans l'ancienne interface. Seule exception : la
            # restauration volontaire d'une sauvegarde par un administrateur
            # (POST /api/state?restore=1 avec le fichier de sauvegarde).
            restore = (parse_qs(parsed.query).get("restore") or [""])[0] == "1"
            if not restore:
                self.send_error_json(
                    409,
                    "une nouvelle version du CRM est installée. Fermez puis rouvrez l'application "
                    "pour continuer (cette dernière modification est à refaire).",
                )
                return
            if not self.require_full_admin(account):
                return
            data = self.read_json()
            if data.get("version") != 1:
                self.send_error_json(400, "Version de sauvegarde non supportee")
                return
            with WRITE_LOCK, connect() as db:
                write_state_to_db(db, data)
                bump_rev(db)
            persist_json_backup(data)
            self.send_json({"ok": True, "savedAt": data.get("savedAt")})
            return

        route = self.collection_route(path)
        if route and not route[1]:
            if not self.require_full_admin(account):
                return
            try:
                item = upsert_item(route[0], self.read_json())
                self.send_json(item, status=201)
            except Exception as exc:
                self.send_error_json(400, str(exc))
            return
        self.send_error_json(404, "Route API introuvable")

    def do_PUT(self):
        self.update_item()

    def do_PATCH(self):
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "accounts":
            admin = self.require_account(admin_only=True)
            if not admin:
                return
            data = self.read_json()
            if "profile" in data and data["profile"] not in PROFILES:
                self.send_error_json(400, "Profil inconnu")
                return
            if admin["id"] == parts[2] and data.get("profile") not in (None, "Administrateur"):
                self.send_error_json(400, "Impossible de retirer son propre accès administrateur")
                return
            if data.get("password") and len(data["password"]) < 8:
                self.send_error_json(400, "Le mot de passe doit contenir au moins 8 caractères")
                return
            fields, values = [], []
            for key, column in (("first", "first"), ("last", "last"), ("profile", "profile")):
                if key in data:
                    fields.append(f"{column} = ?")
                    values.append(data[key])
            if "scopeMode" in data:
                fields.append("scope_mode = ?")
                values.append(data["scopeMode"])
            if "scopeTags" in data:
                fields.append("scope_tags = ?")
                values.append(json.dumps(data["scopeTags"] or [], ensure_ascii=False))
            if data.get("password"):
                digest, salt = hash_password(data["password"])
                fields.append("password_hash = ?")
                values.append(digest)
                fields.append("salt = ?")
                values.append(salt)
            if not fields:
                self.send_error_json(400, "Rien à mettre à jour")
                return
            values.append(parts[2])
            with connect() as db:
                db.execute(f"UPDATE accounts SET {', '.join(fields)} WHERE id = ?", values)
                row = db.execute("SELECT * FROM accounts WHERE id = ?", (parts[2],)).fetchone()
            if not row:
                self.send_error_json(404, "Compte introuvable")
                return
            self.send_json(public_account(row))
            return
        self.update_item(partial=True)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "accounts":
            admin = self.require_account(admin_only=True)
            if not admin:
                return
            if admin["id"] == parts[2]:
                self.send_error_json(400, "Impossible de supprimer son propre compte")
                return
            with connect() as db:
                cursor = db.execute("DELETE FROM accounts WHERE id = ?", (parts[2],))
                db.execute("DELETE FROM sessions WHERE account_id = ?", (parts[2],))
            if cursor.rowcount == 0:
                self.send_error_json(404, "Compte introuvable")
                return
            self.send_json({"ok": True, "deleted": parts[2]})
            return
        account = self.require_account()
        if not account or not self.require_full_admin(account):
            return
        route = self.collection_route(parsed.path)
        if not route or not route[1]:
            self.send_error_json(404, "Route API introuvable")
            return
        deleted = delete_item(route[0], route[1])
        if not deleted:
            self.send_error_json(404, "Element introuvable")
            return
        self.send_json({"ok": True, "deleted": route[1]})

    def update_item(self, partial=False):
        account = self.require_account()
        if not account or not self.require_full_admin(account):
            return
        route = self.collection_route(urlparse(self.path).path)
        if not route or not route[1]:
            self.send_error_json(404, "Route API introuvable")
            return
        collection, item_id = route
        try:
            data = self.read_json()
            if partial:
                current = get_item(collection, item_id)
                if current is None:
                    self.send_error_json(404, "Element introuvable")
                    return
                for key in list(current):
                    if key.startswith("_"):
                        current.pop(key, None)
                current.update(data)
                data = current
            item = upsert_item(collection, data, item_id)
            self.send_json(item)
        except Exception as exc:
            self.send_error_json(400, str(exc))

    def collection_route(self, path):
        parts = [unquote(part) for part in path.strip("/").split("/") if part]
        if len(parts) < 2 or parts[0] != "api" or parts[1] not in COLLECTIONS:
            return None
        item_id = parts[2] if len(parts) > 2 else None
        return parts[1], item_id

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        if not body:
            return {}
        return json.loads(body)

    def send_json(self, data, status=200):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_error_json(self, status, message):
        self.send_json({"ok": False, "error": message}, status=status)

    def send_pdf(self, data, filename):
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    backup_before_upgrade()
    init_db()
    apply_emergency_password_reset()
    port = int(os.environ.get("PORT", "8766"))
    host = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    server = ThreadingHTTPServer((host, port), SinaiCrmHandler)
    print(f"CRM Sinai backend running at http://{host}:{port}/index.html")
    print(f"SQLite database: {DB_FILE}")
    threading.Thread(target=backup_loop, daemon=True).start()
    if PUSH_AVAILABLE:
        threading.Thread(target=push_notification_loop, daemon=True).start()
        print("[push] Notifications push activées (boucle de fond démarrée)")
    else:
        print("[push] pywebpush indisponible : notifications push désactivées, reste du CRM inchangé")
    server.serve_forever()
