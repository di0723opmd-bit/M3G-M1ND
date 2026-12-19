"""dakarmind_dashboard.py 1.0.0 : page de suivi /tableau pour DakarMind (greffe facultative, lecture seule, aucun appel réseau).

Elle montre : statut, vraie dernière publication, état de chaque fournisseur LLM, file, sauvegardes, bande passante SORTANTE
estimée par destination, dernières erreurs. Elle ne montre jamais de clé, de variable d'environnement ni le texte des brouillons.

Accès : variable DASHBOARD_TOKEN ; jeton accepté dans l'en-tête Authorization: Bearer ou X-Dashboard-Token, ou par un formulaire
(cookie HttpOnly qui ne contient PAS le jeton mais une empreinte HMAC). Jeton absent ou faux : 404. Essais ratés limités par adresse.

Bande passante : Render ne facture que ce que le service ENVOIE. Le compteur additionne la taille des corps de requêtes envoyés
(requests, et httpx s'il est installé) par nom d'hôte, plus les réponses servies par Flask. C'est une ESTIMATION, pas le compteur de
Render (en-têtes, TLS et DNS non comptés). Aucune adresse complète, aucun en-tête ni corps n'est enregistré.
"""

import hashlib
import hmac
import html
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from urllib.parse import urlsplit

logger = logging.getLogger("dakarmind")
VERSION = "1.0.0"
STARTED = time.time()
LOCK = threading.RLock()
RESPONSES_HOST = "(réponses servies)"


def _int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# --------------------------------------------------------------------------- bande passante sortante

class Meter:
    def __init__(self):
        self.meta = None
        self.today = {"day": "", "hosts": {}}      # jour UTC en cours, en mémoire seulement
        self.installed = False

    def attach_meta(self, meta):
        self.meta = meta

    @staticmethod
    def _month():
        return datetime.now(timezone.utc).strftime("%Y-%m")

    @staticmethod
    def _day():
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def add(self, host, size):
        """Jamais d'exception vers l'appelant."""
        try:
            size = int(size)
            host = str(host or "?").lower()[:80]
            if size <= 0:
                return
            with LOCK:
                day = self._day()
                if self.today["day"] != day:
                    self.today = {"day": day, "hosts": {}}
                self.today["hosts"][host] = self.today["hosts"].get(host, 0) + size
                if isinstance(self.meta, dict):
                    box = self.meta.get("bandwidth")
                    month = self._month()
                    if not isinstance(box, dict) or box.get("month") != month or not isinstance(box.get("hosts"), dict):
                        box = self.meta["bandwidth"] = {"month": month, "hosts": {}}
                    box["hosts"][host] = int(box["hosts"].get(host, 0)) + size
        except Exception:                          # noqa: BLE001
            return

    def snapshot(self):
        with LOCK:
            month = {}
            if isinstance(self.meta, dict) and isinstance(self.meta.get("bandwidth"), dict) \
                    and self.meta["bandwidth"].get("month") == self._month():
                month = dict(self.meta["bandwidth"].get("hosts") or {})
            day = dict(self.today["hosts"]) if self.today["day"] == self._day() else {}
        return {"day": day, "month": month}


METER = Meter()


def _body_size(body):
    if body is None:
        return 0
    if isinstance(body, (bytes, bytearray)):
        return len(body)
    if isinstance(body, str):
        return len(body.encode("utf-8", "ignore"))
    return 0                                       # flux ou fichier : taille inconnue, non comptée (estimation par défaut)


def install_hooks():
    """Crochets de comptage sur requests et httpx. Ne changent aucun comportement ; une erreur du compteur est avalée."""
    if METER.installed:
        return
    METER.installed = True
    try:
        import requests

        original = requests.Session.send

        def send(self, request, **kwargs):
            try:
                METER.add(urlsplit(str(request.url)).hostname, _body_size(request.body))
            except Exception:                      # noqa: BLE001
                pass
            return original(self, request, **kwargs)

        requests.Session.send = send
    except Exception as exc:                       # noqa: BLE001
        logger.warning("Tableau : compteur requests non installé (%s)", str(exc)[:80])
    try:
        import httpx

        original_httpx = httpx.Client.send

        def send_httpx(self, request, *args, **kwargs):
            try:
                content = getattr(request, "_content", None)
                METER.add(getattr(request.url, "host", "?"), _body_size(content))
            except Exception:                      # noqa: BLE001
                pass
            return original_httpx(self, request, *args, **kwargs)

        httpx.Client.send = send_httpx
    except Exception:                              # noqa: BLE001 : httpx absent ou autre version : on ignore
        pass


# --------------------------------------------------------------------------- journal en mémoire

PROVIDERS_SEEN = {}        # fournisseur -> {"error": motif court, "at": epoch}
STATS = {"candidates": None, "pending": None, "read_at": 0.0, "saved": {}}
LLM_FAIL_RE = re.compile(r"^LLM (\w+)/(\S+) \[(\w+)\] échec \((.*?)\)(?: \||$)")
READ_RE = re.compile(r"^Lecture : (\d+) posts, (\d+) réponses possibles")
SAVE_RE = re.compile(r"^État sauvegardé dans (Supabase|le Gist) \((\d+) Ko")


class LogRing(logging.Handler):
    def __init__(self, scrub):
        super().__init__(level=logging.INFO)
        self.scrub = scrub
        self.lines = deque(maxlen=50)

    def emit(self, record):
        try:
            message = str(record.getMessage())
            now = time.time()
            found = LLM_FAIL_RE.match(message)
            if found:
                PROVIDERS_SEEN[found.group(1)] = {"error": self.scrub(f"{found.group(2)} [{found.group(3)}] {found.group(4)}")[:90], "at": now}
            found = READ_RE.match(message)
            if found:
                STATS.update(candidates=int(found.group(2)), read_at=now)
            found = SAVE_RE.match(message)
            if found:
                STATS["saved"][found.group(1)] = {"kb": int(found.group(2)), "at": now}
            if record.levelno >= logging.WARNING:
                stamp = datetime.fromtimestamp(record.created, timezone.utc).strftime("%H:%M:%S")
                self.lines.append(f"{stamp} {record.levelname} {self.scrub(message)[:300]}")
        except Exception:                          # noqa: BLE001
            return


RING = None


def note_published(meta, kind):
    """Vraie heure d'une publication réussie (« post », « comment » ou « unverified »), sauvegardée avec l'état."""
    try:
        if kind in ("post", "comment", "unverified") and isinstance(meta, dict):
            box = meta.get("published")
            if not isinstance(box, dict):
                box = meta["published"] = {}
            box[kind] = time.time()
    except Exception:                              # noqa: BLE001
        return


# --------------------------------------------------------------------------- accès

FAILS = {}


def _ip(request):
    forwarded = request.headers.get("X-Forwarded-For", "")
    return (forwarded.split(",")[0].strip() or request.remote_addr or "?")[:64]


def _blocked(ip):
    now = time.time()
    window = _int("DASH_FAIL_WINDOW_S", 600)
    with LOCK:
        queue = FAILS.setdefault(ip, deque())
        while queue and now - queue[0] > window:
            queue.popleft()
        return len(queue) >= _int("DASH_MAX_FAILS", 10)


def _fail(ip):
    with LOCK:
        FAILS.setdefault(ip, deque()).append(time.time())
        if len(FAILS) > 500:                       # mémoire bornée
            for key in list(FAILS)[:100]:
                FAILS.pop(key, None)


def _cookie_value(token):
    return hmac.new(token.encode("utf-8"), b"dakarmind-dashboard-v1", hashlib.sha256).hexdigest()


def _authorized(request, token):
    given = ""
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    given = given or request.headers.get("X-Dashboard-Token", "").strip()
    if given and hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
        return True
    cookie = request.cookies.get("dm_dash", "")
    return bool(cookie) and hmac.compare_digest(cookie.encode("utf-8"), _cookie_value(token).encode("utf-8"))


# --------------------------------------------------------------------------- page

def _ago(epoch, now):
    if not epoch:
        return "jamais vu", None
    seconds = max(0, now - float(epoch))
    hours = seconds / 3600
    text = f"{int(seconds // 60)} min" if hours < 1 else (f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} j")
    return text, hours


def _color(hours):
    if hours is None:
        return "grey"
    if hours > _float("DASH_RED_HOURS", 6):
        return "red"
    if hours > _float("DASH_WARN_HOURS", 3):
        return "orange"
    return "green"


def _mb(size):
    return f"{size / 1048576:.2f} Mo"


def render(ctx):
    """ctx : dict préparé par snapshot(). Tout le texte affiché passe par html.escape."""
    e = html.escape
    now = ctx["now"]
    rows = []

    def section(title, body):
        rows.append(f"<section><h2>{e(title)}</h2>{body}</section>")

    up = now - STARTED
    section("Statut", f"<p>{e(ctx['agent'])} · version {e(ctx['version'])} · en ligne depuis {up / 3600:.1f} h · tableau {VERSION}</p>")
    act = []
    for kind, label in (("post", "Dernier post"), ("comment", "Dernier commentaire"), ("unverified", "Dernier non vérifié")):
        text, hours = _ago(ctx["published"].get(kind), now)
        act.append(f"<tr><td>{e(label)}</td><td class='{_color(hours) if kind != 'unverified' else 'grey'}'>{e(text)}</td></tr>")
    section("Activité réelle (publications réussies)", f"<table>{''.join(act)}</table>"
            f"<p class='note'>Seuils : orange {_float('DASH_WARN_HOURS', 3):g} h, rouge {_float('DASH_RED_HOURS', 6):g} h. "
            "Les heures commencent après la première publication suivie par cette version.</p>")
    prov = []
    for name, st in sorted(ctx["providers"].items()):
        cool = max(0, float(st.get("cooldown_until", 0) or 0) - now)
        seen = PROVIDERS_SEEN.get(name) or {}
        err = f"{e(seen.get('error', ''))} ({_ago(seen.get('at'), now)[0]})" if seen else "—"
        prov.append(f"<tr><td>{e(name)}</td><td>{int(st.get('calls', 0))}</td><td>{int(st.get('ok', 0))}</td><td>{int(st.get('fails', 0))}</td>"
                    f"<td class='{'red' if cool else 'green'}'>{('pause ' + str(int(cool // 60)) + ' min') if cool else 'libre'}</td><td>{err}</td></tr>")
    section("Fournisseurs LLM", "<table><tr><th>Nom</th><th>Appels</th><th>Réussis</th><th>Échecs</th><th>Cooldown</th><th>Dernière erreur</th></tr>"
            + "".join(prov) + "</table>")
    pending = STATS.get("candidates")
    section("File", f"<table><tr><td>Réponses possibles au dernier cycle</td><td>{e(str(pending) if pending is not None else 'inconnu')}</td></tr>"
            f"<tr><td>Brouillons parqués</td><td>{int(ctx['parked'])}</td></tr>"
            f"<tr><td>Créés mais non vérifiés</td><td>{int(ctx['unverified'])}</td></tr></table>")
    saved = []
    for name in ("Supabase", "le Gist"):
        info = STATS["saved"].get(name)
        saved.append(f"<tr><td>{e(name)}</td><td>{info['kb']} Ko</td><td>il y a {e(_ago(info['at'], now)[0])}</td></tr>" if info
                     else f"<tr><td>{e(name)}</td><td>—</td><td>pas encore vue depuis le démarrage</td></tr>")
    section("Sauvegardes d'état", "<table>" + "".join(saved) + "</table>")
    bw = ctx["bandwidth"]
    limit = _float("DASH_BANDWIDTH_GB", 5.0) * 1073741824
    total = sum(bw["month"].values())
    share = total / limit if limit else 0
    cls = "red" if share > 0.85 else ("orange" if share > 0.6 else "green")
    lines = "".join(f"<tr><td>{e(h)}</td><td>{_mb(bw['day'].get(h, 0))}</td><td>{_mb(v)}</td></tr>"
                    for h, v in sorted(bw["month"].items(), key=lambda kv: -kv[1])[:15])
    section("Bande passante sortante (estimation de ce service)",
            f"<p class='{cls}'>Ce mois : {_mb(total)} sur {limit / 1073741824:g} Go ({share * 100:.1f} %) — ce service seulement : "
            "le quota Render est partagé par tout le workspace.</p>"
            "<table><tr><th>Destination</th><th>Aujourd'hui</th><th>Ce mois</th></tr>" + lines + "</table>"
            "<p class='note'>Estimation : corps des requêtes envoyées + réponses servies. En-têtes, TLS et DNS non comptés.</p>")
    errors = "".join(f"<li>{e(line)}</li>" for line in list(RING.lines)[-50:]) if RING else ""
    section("Dernières alertes (50 max, secrets masqués)", f"<ul class='log'>{errors or '<li>aucune</li>'}</ul>")
    return ("<!doctype html><html lang='fr'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta name='robots' content='noindex,nofollow'><title>Tableau de bord</title><style>"
            "body{font:15px system-ui,sans-serif;margin:0;padding:16px;background:#0f1216;color:#e6e6e6}"
            "section{background:#181d24;border-radius:10px;padding:12px 16px;margin:0 0 14px;max-width:900px}"
            "h1{font-size:20px}h2{font-size:15px;margin:0 0 8px;color:#9fb3c8}table{border-collapse:collapse;width:100%}"
            "td,th{padding:4px 8px;text-align:left;border-bottom:1px solid #26303b;vertical-align:top}"
            ".green{color:#5fd38a}.orange{color:#f0b24a}.red{color:#ff6b6b}.grey{color:#8a97a5}.note{color:#8a97a5;font-size:12px}"
            ".log{padding-left:16px;font:12px ui-monospace,monospace}</style></head><body><h1>Tableau de bord</h1>"
            + "".join(rows) + "</body></html>")


LOGIN_PAGE = ("<!doctype html><html lang='fr'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
              "<meta name='robots' content='noindex,nofollow'><title>Accès</title></head><body style='font:16px system-ui;padding:24px'>"
              "<form method='post' action='/tableau'><label>Jeton <input type='password' name='token' autocomplete='off' autofocus></label> "
              "<button>Entrer</button></form></body></html>")


def install(app, meta, agent_name, version, scrub, snapshot_extra=None):
    """Branche tout. À appeler une fois, après la création de `app` et de META. Ne lève jamais."""
    global RING
    try:
        METER.attach_meta(meta)
        install_hooks()
        RING = LogRing(scrub)
        logging.getLogger().addHandler(RING)
        if not logger.propagate:                   # sinon le gestionnaire de la racine suffit
            logger.addHandler(RING)
        from flask import Response, make_response, request

        @app.after_request
        def _count_responses(response):
            try:
                METER.add(RESPONSES_HOST, response.calculate_content_length() or 0)
            except Exception:                      # noqa: BLE001
                pass
            return response

        def headers(response):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            return response

        def not_found():
            return Response("Not Found", status=404, mimetype="text/plain")

        @app.route("/tableau", methods=["GET", "POST"])
        def _dashboard():
            token = os.getenv("DASHBOARD_TOKEN", "").strip()
            if len(token) < 16:                    # absent ou trop court : la page n'existe pas
                return not_found()
            ip = _ip(request)
            if _blocked(ip):
                return headers(Response("Too Many Requests", status=429, mimetype="text/plain"))
            if request.method == "POST":
                given = (request.form.get("token") or "").strip()
                if given and hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
                    response = make_response("", 303, {"Location": "/tableau"})
                    response.set_cookie("dm_dash", _cookie_value(token), max_age=_int("DASH_COOKIE_S", 43200),
                                        httponly=True, secure=True, samesite="Strict", path="/tableau")
                    return headers(response)
                _fail(ip)
                return not_found()
            if not _authorized(request, token):
                has_creds = bool(request.headers.get("Authorization") or request.headers.get("X-Dashboard-Token") or request.cookies.get("dm_dash"))
                if has_creds:
                    _fail(ip)
                    return not_found()
                return headers(Response(LOGIN_PAGE, mimetype="text/html"))   # formulaire : ne révèle rien du contenu
            with LOCK:
                providers = {k: dict(v) for k, v in (meta.get("providers") or {}).items() if isinstance(v, dict)}
                published = dict(meta.get("published")) if isinstance(meta.get("published"), dict) else {}
            extra = snapshot_extra() if callable(snapshot_extra) else {}
            ctx = {"now": time.time(), "agent": agent_name, "version": version, "providers": providers, "published": published,
                   "bandwidth": METER.snapshot(), "parked": extra.get("parked", 0), "unverified": extra.get("unverified", 0)}
            return headers(Response(render(ctx), mimetype="text/html"))

        logger.info("Tableau de bord : route /tableau %s ; compteur de bande passante actif",
                    "ACTIVE (jeton défini)" if len(os.getenv("DASHBOARD_TOKEN", "").strip()) >= 16 else "fermée (DASHBOARD_TOKEN absent ou trop court)")
        return True
    except Exception as exc:                       # noqa: BLE001
        logger.warning("Tableau de bord non installé : %s", str(exc)[:160])
        return False
