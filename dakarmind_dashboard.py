"""dakarmind_dashboard.py 2.2.1 : tableau de bord /tableau à onglets pour DakarMind (greffe facultative, lecture seule).

Onglets : Vue d'ensemble (compteurs à l'instant T, plafonds, « pourquoi ne publie-t-il pas »), Activité (heure par heure, 14 jours),
Modèles (appels et échecs par fournisseur et modèle, 7 jours), Conversations (mémoire du fil), Bande passante (30 jours, projection),
Mémoire (leçons, tics, vérification), Journal (événements filtrables), CODEX (le cerveau : graphe interactif).

v2.2.0 (CODEX vivant, interrupteur ENABLE_BRAIN_PULSE, « True » par défaut) : le cerveau grandit avec la mémoire (taille du cœur, des sujets
et des leçons, nœuds « +N leçons », compteurs) et chaque action réelle de l'agent (lecture, triage, défi, suivi, sauvegarde, brouillon,
leçon apprise ou utilisée, test du dojo) fait circuler un signal sur la vraie route cœur -> sujet -> leçon. Interrupteur coupé :
l'ancien CODEX, à l'identique.

v2.2.1 : la taille du cœur et des sujets suit l'USAGE cumulé des leçons (somme des utilisations) en plus du remplissage de la mémoire. La mémoire de
main.py est plafonnée (3000 leçons, 300 par sujet) : mesurée sur le seul nombre de leçons, elle atteignait son maximum dès la première ouverture
et ne bougeait plus jamais.

Aucune clé, aucune variable d'environnement, aucun texte de brouillon n'est affiché. Aucun script externe : un peu de JavaScript
intégré (onglets, filtres, actualisation) protégé par un nonce ; sans JavaScript, tous les onglets s'affichent à la suite.

Accès : variable DASHBOARD_TOKEN (16 caractères au moins) ; jeton dans l'en-tête Authorization: Bearer ou X-Dashboard-Token, ou par
formulaire (cookie HttpOnly qui contient une empreinte HMAC, jamais le jeton). Jeton absent ou faux : 404. Essais ratés limités par IP.

Historique : META["dash"] (publications par jour et par heure, appels LLM par jour et par modèle, octets par jour, 150 derniers
événements) : une quinzaine de Ko, sauvegardés avec l'état. Bande passante : ESTIMATION des octets envoyés par ce service
(corps des requêtes et réponses servies), pas le compteur de Render (en-têtes, TLS et DNS non comptés).
"""

import calendar
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

logger = logging.getLogger("dakarmind")
VERSION = "2.2.1"
STARTED = time.time()
LOCK = threading.RLock()
RESPONSES_HOST = "(réponses servies)"
DAYS_KEEP, BW_DAYS_KEEP, EVENTS_KEEP, JOURNAL_KEEP = 14, 45, 150, 300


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


def _num(value, default=0):
    try:
        if isinstance(value, bool):
            return default
        if isinstance(value, float):
            return value if math.isfinite(value) else default      # NaN / infini (JSON permissif) : valeur par défaut, jamais d'exception
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- historique persistant (META["dash"])

def _hist(meta):
    """META["dash"] toujours bien typé, même après un état venu d'une autre version."""
    box = meta.get("dash") if isinstance(meta, dict) else None
    if not isinstance(box, dict):
        box = {}
        if isinstance(meta, dict):
            meta["dash"] = box
    for key, kind in (("days", dict), ("bw", dict), ("llm", dict), ("ev", list)):
        if not isinstance(box.get(key), kind):
            box[key] = kind()
    return box


def _prune(box):
    for key, keep in (("days", DAYS_KEEP), ("llm", DAYS_KEEP), ("bw", BW_DAYS_KEEP)):
        if len(box[key]) > keep:
            for old in sorted(box[key])[:-keep]:
                box[key].pop(old, None)
    del box["ev"][:-EVENTS_KEEP]


def _day_box(box, day):
    entry = box["days"].get(day)
    if not isinstance(entry, dict):
        entry = box["days"][day] = {}
    for key in ("post", "comment", "unverified"):
        if not isinstance(entry.get(key), int) or isinstance(entry.get(key), bool):
            entry[key] = 0
    for key in ("hp", "hc"):
        if not (isinstance(entry.get(key), list) and len(entry[key]) == 24 and all(isinstance(x, int) for x in entry[key])):
            entry[key] = [0] * 24
    return entry


def note_published(meta, kind):
    """Une publication réussie (« post », « comment » ou « unverified ») : vraie heure, compteur du jour et de l'heure, événement."""
    try:
        if kind not in ("post", "comment", "unverified") or not isinstance(meta, dict):
            return
        with LOCK:
            now = time.time()
            stamp = meta.get("published")
            if not isinstance(stamp, dict):
                stamp = meta["published"] = {}
            stamp[kind] = now
            box = _hist(meta)
            moment = datetime.now(timezone.utc)
            entry = _day_box(box, moment.strftime("%Y-%m-%d"))
            entry[kind] += 1
            if kind == "post":
                entry["hp"][moment.hour] += 1
            elif kind == "comment":
                entry["hc"][moment.hour] += 1
            box["ev"].append([int(now), kind])
            _prune(box)
            _emit("pub", kind)
    except Exception:                              # noqa: BLE001
        return


def note_llm(meta, provider, model, ok, detail=""):
    """Un appel LLM terminé (réussi ou non) : compteur du jour par fournisseur/modèle et dernière erreur courte."""
    try:
        if not isinstance(meta, dict):
            return
        with LOCK:
            box = _hist(meta)
            day = box["llm"].setdefault(_today(), {})
            key = f"{str(provider)[:20]}/{str(model)[:60]}"
            row = day.get(key)
            if not (isinstance(row, list) and len(row) == 4):
                row = day[key] = [0, 0, "", 0]
            row[0] = _num(row[0]) + 1
            if not ok:
                row[1] = _num(row[1]) + 1
                row[2] = str(detail or "")[:60]
                row[3] = int(time.time())
            _emit("llm", key, ok)
            if len(day) > 40:                      # mémoire bornée
                for old in sorted(day, key=lambda k: -_num(day[k][0] if isinstance(day[k], list) else 0))[40:]:
                    day.pop(old, None)
            _prune(box)
    except Exception:                              # noqa: BLE001
        return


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

    def add(self, host, size):
        """Jamais d'exception vers l'appelant."""
        try:
            size = int(size)
            host = str(host or "?").lower()[:80]
            if size <= 0:
                return
            with LOCK:
                day = _today()
                if self.today["day"] != day:
                    self.today = {"day": day, "hosts": {}}
                self.today["hosts"][host] = self.today["hosts"].get(host, 0) + size
                if isinstance(self.meta, dict):
                    box = self.meta.get("bandwidth")
                    month = self._month()
                    if not isinstance(box, dict) or box.get("month") != month or not isinstance(box.get("hosts"), dict):
                        box = self.meta["bandwidth"] = {"month": month, "hosts": {}}
                    box["hosts"][host] = int(box["hosts"].get(host, 0)) + size
                    hist = _hist(self.meta)
                    hist["bw"][day] = int(_num(hist["bw"].get(day))) + size
        except Exception:                          # noqa: BLE001
            return

    def snapshot(self):
        with LOCK:
            month, history = {}, {}
            if isinstance(self.meta, dict):
                if isinstance(self.meta.get("bandwidth"), dict) and self.meta["bandwidth"].get("month") == self._month():
                    month = dict(self.meta["bandwidth"].get("hosts") or {})
                history = {k: int(_num(v)) for k, v in _hist(self.meta)["bw"].items()}
            day = dict(self.today["hosts"]) if self.today["day"] == _today() else {}
        return {"day": day, "month": month, "history": history}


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
                METER.add(getattr(request.url, "host", "?"), _body_size(getattr(request, "_content", None)))
            except Exception:                      # noqa: BLE001
                pass
            return original_httpx(self, request, *args, **kwargs)

        httpx.Client.send = send_httpx
    except Exception:                              # noqa: BLE001 : httpx absent ou autre version : on ignore
        pass


# --------------------------------------------------------------------------- journal en mémoire

BRAIN = deque(maxlen=200)   # événements en direct du CODEX : (id, genre, texte, ok[, références, heure])
_EV = {"n": 0}
EV_LOCK = threading.Lock()  # verrou à part, jamais tenu pendant un journal : le gestionnaire de logs peut donc émettre sans risque
ACT = {"day": "", "n": {}}  # compteurs du jour (UTC) par genre d'événement, remis à zéro à minuit

PULSE_KINDS = frozenset(("read", "triage", "challenge", "breaker", "follow", "save", "draft",
                         "lesson_use", "lesson_new", "dojo_probe", "dojo_verdict", "dojo_exam"))


def pulse_on():
    """ENABLE_BRAIN_PULSE (« True » par défaut) : CODEX vivant. Lu à chaque appel, donc modifiable sans code."""
    return os.getenv("ENABLE_BRAIN_PULSE", "True").strip().lower() in ("1", "true", "yes", "on")


def _emit(kind, text, ok=1, refs=None):
    with EV_LOCK:
        _EV["n"] += 1
        row = {"i": _EV["n"], "k": kind, "t": str(text)[:90], "ok": 1 if ok else 0}
        if pulse_on():
            if refs:
                row["r"] = [str(r)[:70] for r in list(refs)[:4]]
            row["ts"] = int(time.time())
            day = _today()
            if ACT["day"] != day:
                ACT["day"], ACT["n"] = day, {}
            name = str(text) if kind == "pub" else kind
            if kind != "pub" or name in ("post", "comment", "unverified"):
                ACT["n"][name] = ACT["n"].get(name, 0) + 1
        BRAIN.append(row)


def act_today():
    """Compteurs d'événements du jour (UTC), copie."""
    with EV_LOCK:
        return dict(ACT["n"]) if ACT["day"] == _today() else {}


def ref_lesson(lesson_id):
    return "l:" + str(lesson_id)


def ref_topic(name):
    return "t:" + (_key(name) or "divers")


def ref_person(handle):
    return "i:" + _clip(handle, 40).lower()


def pulse(kind, text="", ok=True, refs=None):
    """Un fait réel de plus dans le cerveau (CODEX). Sans effet si l'interrupteur est coupé ; ne lève jamais ; mémoire bornée."""
    try:
        if kind not in PULSE_KINDS or not pulse_on():
            return False
        _emit(kind, _clip(text, 90), ok, refs)
        return True
    except Exception:                              # noqa: BLE001
        return False


PROVIDERS_SEEN = {}        # fournisseur -> {"error": motif court, "at": epoch}
STATS = {"candidates": None, "read_at": 0.0, "saved": {}}
LLM_FAIL_RE = re.compile(r"^LLM (\w+)/(\S+) \[(\w+)\] échec \((.*?)\)(?: \||$)")
READ_RE = re.compile(r"^Lecture : (\d+) posts, (\d+) réponses possibles")
SAVE_RE = re.compile(r"^État sauvegardé dans (Supabase|le Gist) \((\d+) Ko")
JOURNAL_RE = re.compile(r"^(Envoi de ce tour|Commentaires :|Posts :|Aujourd'hui \(UTC\)|Exploration|État sauvegardé|Sauvegardes|"
                        r"Mémoire du fil|Conversation|Tableau|Circuit|Silent|Suivi|Diagnostic|Collecte)")
PUB_RE = re.compile(r"^(Envoi de ce tour|Commentaires :|Posts :|Aujourd'hui \(UTC\))")


# Lignes de journal de main.py qui deviennent des signaux du CODEX (v2.2.0). Chaque motif est vérifié contre les vrais messages
# de main.py par le test « test_pulse_log ». Les leçons et le dojo ne passent PAS par ici : main.py les signale lui-même.
PULSE_PREFIXES = ("Lecture :", "Triage", "Vérification :", "Échec de vérification", "Circuit breaker :", "Suivi :", "État sauvegardé",
                  "Post :", "Brouillon")
PULSE_LOG = (
    (re.compile(r"^Lecture : (\d+) posts, (\d+) réponses possibles"), "read", lambda m: (f"{m.group(1)} posts, {m.group(2)} réponses possibles", 1, None)),
    (re.compile(r"^Triage indisponible"), "triage", lambda m: ("triage indisponible, réponses reportées", 0, None)),
    (re.compile(r"^Triage : aucun des (\d+) fils"), "triage", lambda m: (f"aucun des {m.group(1)} fils retenu", 1, None)),
    (re.compile(r"^Vérification : réussie"), "challenge", lambda m: ("défi de vérification réussi", 1, None)),
    (re.compile(r"^Échec de vérification"), "challenge", lambda m: ("défi de vérification échoué", 0, None)),
    (re.compile(r"^Circuit breaker : (\d+) échec"), "breaker", lambda m: (f"circuit breaker : {m.group(1)} échec(s) de défi de suite", 0, None)),
    (re.compile(r"^Suivi : (\S+) \(HTTP (\d+)\)"), "follow",
     lambda m: (f"suivi de {m.group(1)} (HTTP {m.group(2)})", 1 if m.group(2) in ("200", "201", "409") else 0, [ref_person(m.group(1))])),
    (re.compile(r"^État sauvegardé dans (Supabase|le Gist) \((\d+) Ko"), "save", lambda m: (f"état sauvegardé : {m.group(1)}, {m.group(2)} Ko", 1, None)),
    (re.compile(r"^Post : format (\S+), langue (\S+), sujet (.+?), angle"), "draft",
     lambda m: (f"post en préparation : sujet {m.group(3)}", 1, [ref_topic(m.group(3))])),
    (re.compile(r"^Brouillon rejeté : (.*)"), "draft", lambda m: ("brouillon rejeté : " + m.group(1), 0, None)),
    (re.compile(r"^Brouillon réparé"), "draft", lambda m: ("brouillon réparé", 1, None)),
)


def pulse_from_log(message):
    """(genre, texte, ok, références) si la ligne de journal est un fait du CODEX, sinon None. Aucune exception."""
    try:
        if not message.startswith(PULSE_PREFIXES):
            return None
        for pattern, kind, build in PULSE_LOG:
            found = pattern.match(message)
            if found:
                text, ok, refs = build(found)
                return kind, text, ok, refs
    except Exception:                              # noqa: BLE001
        return None
    return None


class LogRing(logging.Handler):
    def __init__(self, scrub):
        super().__init__(level=logging.INFO)
        self.scrub = scrub
        self.lines = deque(maxlen=50)              # alertes (WARNING et plus)
        self.journal = deque(maxlen=JOURNAL_KEEP)  # (epoch, genre, texte)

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
            if pulse_on() and message.startswith(PULSE_PREFIXES):   # v2.2.0 : la ligne de journal devient un signal du CODEX
                fact = pulse_from_log(self.scrub(message))          # (clés masquées AVANT la lecture ; verrou à part, sans journal)
                if fact:
                    pulse(fact[0], fact[1], fact[2], fact[3])
            warn = record.levelno >= logging.WARNING
            if warn:
                stamp = datetime.fromtimestamp(record.created, timezone.utc).strftime("%H:%M:%S")
                self.lines.append(f"{stamp} {record.levelname} {self.scrub(message)[:300]}")
            if warn or JOURNAL_RE.match(message):
                kind = "err" if warn else ("pub" if PUB_RE.match(message) else ("save" if message.startswith(("État sauvegardé", "Sauvegardes")) else "other"))
                self.journal.append((now, kind, self.scrub(message)[:220]))
        except Exception:                          # noqa: BLE001
            return


RING = None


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


# --------------------------------------------------------------------------- composants d'affichage

e = html.escape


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
    return f"{size / 1048576:.2f} Mo" if size < 1073741824 else f"{size / 1073741824:.2f} Go"


def _pct_cls(share):
    return "red" if share >= 0.85 else ("orange" if share >= 0.6 else "green")


def _tile(label, value, sub="", share=None, cls=""):
    bar = ""
    if share is not None:
        share = max(0.0, min(1.0, float(share)))
        bar = f"<div class='bar'><i class='{_pct_cls(share)}b' style='width:{int(share * 100)}%'></i></div>"
    return (f"<div class='tile'><div class='lab'>{e(label)}</div><div class='val {cls}'>{e(str(value))}</div>"
            f"<div class='sub'>{e(sub)}</div>{bar}</div>")


def _table(head, rows, cls=""):
    if not rows:
        return "<p class='note'>Rien à montrer pour le moment.</p>"
    th = "".join(f"<th>{e(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(c if isinstance(c, _Raw) else f"<td>{e(str(c))}</td>" for c in row) + "</tr>" for row in rows)
    return f"<div class='scroll'><table class='{cls}'><tr>{th}</tr>{body}</table></div>"


class _Raw(str):
    """Cellule déjà construite (HTML sûr fabriqué ici, valeurs échappées avant)."""


def _cell(text, cls=""):
    return _Raw(f"<td class='{cls}'>{e(str(text))}</td>")


def _svg_bars(series, labels, width=640, height=140, limit=None, unit=""):
    """Histogramme empilé en SVG. series : liste de (classe CSS, valeurs). Aucune donnée externe dans le SVG hors nombres."""
    n = len(labels)
    if not n:
        return ""
    totals = [sum(float(s[1][i]) for s in series) for i in range(n)]
    top = max(totals + [float(limit or 0), 1e-9])
    pad_l, pad_b, pad_t = 6, 18, 8
    slot = (width - pad_l) / n
    barw = max(2.0, slot * 0.72)
    parts = [f"<svg viewBox='0 0 {width} {height}' class='chart' role='img' aria-label='histogramme'>"]
    base = height - pad_b
    plot = base - pad_t
    for i in range(n):
        x = pad_l + i * slot + (slot - barw) / 2
        y = base
        for cls, values in series:
            h = float(values[i]) / top * plot
            if h > 0:
                y -= h
                parts.append(f"<rect class='{cls}' x='{x:.1f}' y='{y:.1f}' width='{barw:.1f}' height='{h:.1f}'/>")
        step = 1 if n <= 12 else (2 if n <= 24 else 5)
        if i % step == 0:
            parts.append(f"<text x='{x + barw / 2:.1f}' y='{height - 4}' text-anchor='middle'>{e(str(labels[i]))}</text>")
    if limit:
        ly = base - float(limit) / top * plot
        parts.append(f"<line class='lim' x1='{pad_l}' x2='{width}' y1='{ly:.1f}' y2='{ly:.1f}'/>")
        parts.append(f"<text class='limt' x='{width - 2}' y='{(ly - 3) if ly > 16 else (ly + 10):.1f}' text-anchor='end'>{e(f'{limit:g}{unit}')}</text>")
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------- onglets

def tab_overview(ctx):
    now, ctr, lim, pub = ctx["now"], ctx["counter"], ctx["limits"], ctx["published"]
    posts, comments = int(_num(ctr.get("posts"))), int(_num(ctr.get("count")))
    verdict_cls, verdict = "green", "Tout est en ordre : il peut publier à son prochain cycle."
    blockers = ctx.get("blockers") or []
    levels = [b.get("l") for b in blockers if isinstance(b, dict)]
    if "bad" in levels:
        verdict_cls, verdict = "red", "Il est bloqué : voir la liste ci-dessous."
    elif "warn" in levels:
        verdict_cls, verdict = "orange", "Il ralentit : voir la liste ci-dessous."
    elif "info" in levels:
        verdict_cls, verdict = "grey", "Il attend (cadence normale) : voir la liste ci-dessous."
    out = [f"<div class='banner {verdict_cls}'>{e(verdict)}</div>"]
    last_post, hp = _ago(pub.get("post"), now)
    last_comment, hc = _ago(pub.get("comment"), now)
    win = ctx["windows"]
    tiles = [
        _tile("Posts aujourd'hui", f"{posts} / {lim['posts_day']}", f"cette heure : {int(_num(ctr.get('posts_hour')))} / {lim['posts_hour']}"
              f" · fenêtre : {ctx['post_in_window']} / {lim['post_window_max']}", posts / max(1, lim["posts_day"])),
        _tile("Commentaires aujourd'hui", f"{comments} / {lim['comments_day']}", f"cette heure : {int(_num(ctr.get('count_hour')))} / {lim['comments_hour']}",
              comments / max(1, lim["comments_day"])),
        _tile("Vérifiés / non vérifiés", f"{int(_num(ctr.get('cv')))+int(_num(ctr.get('pv')))} / {int(_num(ctr.get('cu')))+int(_num(ctr.get('pu')))}",
              f"commentaires {int(_num(ctr.get('cv')))}/{int(_num(ctr.get('cu')))} · posts {int(_num(ctr.get('pv')))}/{int(_num(ctr.get('pu')))}"),
        _tile("Dernier post", last_post, "publié avec succès", cls=_color(hp)),
        _tile("Dernier commentaire", last_comment, "publié avec succès", cls=_color(hc)),
        _tile("Fenêtre (UTC)", "active" if win["in_active"] else "exploration",
              ("posts permis" if win["in_post"] else "commentaires seulement") if win["in_active"] else f"reprise à {win['next_start']:02d} h"),
    ]
    ops = ctx.get("ops") or {}
    loop = ops.get("loop") if isinstance(ops.get("loop"), dict) else {}
    if loop:
        cycle = loop.get("last_cycle_at")
        age = ""
        try:
            age = _ago(datetime.fromisoformat(str(cycle)).timestamp(), now)[0] if cycle else "?"
        except ValueError:
            age = "?"
        tiles.append(_tile("Boucle", f"{int(_num(loop.get('cycles')))} cycles", f"dernier : {age} · erreurs {int(_num(loop.get('errors')))}"))
    out.append("<div class='tiles'>" + "".join(tiles) + "</div>")
    if blockers:
        items = "".join(f"<li class='{e(str(b.get('l', 'info')))}'>{e(str(b.get('t', '')))}</li>" for b in blockers if isinstance(b, dict))
        out.append(f"<h3>Pourquoi il ne publie pas maintenant</h3><ul class='why'>{items}</ul>")
    prov = []
    for name, st in sorted(ctx["providers"].items()):
        cool = max(0, float(st.get("cooldown_until", 0) or 0) - now)
        budget = int(ctx["budgets"].get(name, 0) or 0)
        used = int(st.get("calls" if name == "cohere" else "ok", 0))
        prov.append([name, _cell(f"{used}/{budget}" if budget else str(used)), int(st.get("fails", 0)),
                     _cell(f"pause {int(cool // 60)} min" if cool else "libre", "red" if cool else "green")])
    out.append("<h3>Fournisseurs LLM (jour de quota en cours)</h3>" + _table(["Nom", "Utilisé / budget", "Échecs", "État"], prov))
    bw = ctx["bandwidth"]
    total, limit = sum(bw["month"].values()), _float("DASH_BANDWIDTH_GB", 5.0) * 1073741824
    out.append(f"<p class='{_pct_cls(total / limit if limit else 0)}'>Bande passante ce mois (ce service) : {e(_mb(total))} sur {limit / 1073741824:g} Go.</p>")
    return "".join(out)


def tab_activity(ctx):
    now = ctx["now"]
    hist = ctx["hist"]
    today = hist["days"].get(_today()) or {}
    hp = today.get("hp") if isinstance(today.get("hp"), list) and len(today["hp"]) == 24 else [0] * 24
    hc = today.get("hc") if isinstance(today.get("hc"), list) and len(today["hc"]) == 24 else [0] * 24
    out = ["<h3>Aujourd'hui, heure par heure (UTC = Dakar)</h3>",
           _svg_bars([("bp", hp), ("bc", hc)], list(range(24)), height=150),
           "<p class='note'><span class='dot bpd'></span> posts <span class='dot bcd'></span> commentaires. "
           "Compté depuis le déploiement de cette version : une publication d'avant n'y figure pas.</p>"]
    days = sorted(hist["days"], reverse=True)[:14]
    rows = []
    for day in days:
        d = hist["days"][day]
        rows.append([day, int(_num(d.get("post"))), int(_num(d.get("comment"))), int(_num(d.get("unverified")))])
    out.append("<h3>14 derniers jours</h3>" + _table(["Jour (UTC)", "Posts", "Commentaires", "Non vérifiés"], rows))
    if len(days) >= 2:
        ordered = sorted(days)
        out.append(_svg_bars([("bp", [int(_num(hist['days'][d].get('post'))) for d in ordered]),
                              ("bc", [int(_num(hist['days'][d].get('comment'))) for d in ordered])],
                             [d[5:] for d in ordered], height=130))
    events = []
    for epoch, kind in list(reversed(hist["ev"]))[:25]:
        label = {"post": "Post publié", "comment": "Commentaire publié", "unverified": "Créé, non vérifié"}.get(kind, str(kind))
        events.append([datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%d/%m %H:%M:%S"), label, f"il y a {_ago(epoch, now)[0]}"])
    out.append("<h3>Dernières publications</h3>" + _table(["Heure (UTC)", "Quoi", "Il y a"], events))
    titles = ctx.get("threads") or []
    if titles:
        out.append("<h3>Mes derniers posts (titres)</h3><ul class='plain'>" + "".join(f"<li>{e(str(t))}</li>" for t in titles[:15]) + "</ul>")
    return "".join(out)


def tab_models(ctx):
    now, hist = ctx["now"], ctx["hist"]
    day_keys = sorted(hist["llm"], reverse=True)[:7]
    today = hist["llm"].get(_today()) or {}
    cds = ctx.get("model_cooldowns") or {}
    rows = []
    for key, row in sorted(today.items(), key=lambda kv: -_num(kv[1][0] if isinstance(kv[1], list) and kv[1] else 0)):
        if not (isinstance(row, list) and len(row) == 4):
            continue
        calls, fails = int(_num(row[0])), int(_num(row[1]))
        ok_rate = f"{round(100 * (calls - fails) / calls)} %" if calls else "—"
        left = max(0, int(_num(cds.get(key))))
        err = f"{row[2]} (il y a {_ago(row[3], now)[0]})" if row[2] else "—"
        rows.append([key, calls, fails, _cell(ok_rate, "green" if calls and fails / calls < 0.2 else ("orange" if calls and fails / calls < 0.5 else "red")),
                     _cell(f"pause {left // 60} min" if left else "libre", "red" if left else "green"), err])
    out = ["<h3>Aujourd'hui, par fournisseur et modèle</h3>",
           _table(["Fournisseur/modèle", "Appels", "Échecs", "Réussite", "État", "Dernière erreur"], rows),
           "<p class='note'>Compté depuis le déploiement de cette version (les compteurs du jour de quota du fournisseur sont dans « Vue d'ensemble »).</p>"]
    keys = sorted({k for d in day_keys for k in (hist["llm"].get(d) or {})})
    if keys and day_keys:
        order = sorted(day_keys)
        head = ["Fournisseur/modèle"] + [d[5:] for d in order]
        grid = []
        for k in keys:
            line = [k]
            for d in order:
                row = (hist["llm"].get(d) or {}).get(k)
                if isinstance(row, list) and len(row) == 4:
                    c, f = int(_num(row[0])), int(_num(row[1]))
                    line.append(_cell(f"{c}" + (f" ({f}✗)" if f else ""), "red" if f and f / max(1, c) >= 0.5 else ""))
                else:
                    line.append(_cell("·", "grey"))
            grid.append(line)
        out.append("<h3>7 derniers jours : appels (et échecs ✗)</h3>" + _table(head, grid))
    co = ctx.get("cohere") or {}
    if co:
        out.append("<h3>Cohere (clé d'essai : 1 000 appels par mois)</h3>" + _table(
            ["Tentés", "Réussis", "Échecs", "429", "Délais dépassés", "Latence moy. (ms)"],
            [[int(_num(co.get("cohere_calls_attempted"))), int(_num(co.get("cohere_calls_success"))), int(_num(co.get("cohere_calls_failed"))),
              int(_num(co.get("cohere_calls_429"))), int(_num(co.get("cohere_calls_timeout"))), int(_num(co.get("cohere_average_latency_ms")))]]))
    return "".join(out)


def tab_conversations(ctx):
    conv = ctx.get("conv")
    head = ctx.get("conv_state") or {}
    out = [f"<p class='note'>Mémoire du fil : {e(str(head.get('mode', 'inconnue')))}. Une ligne par (fil, interlocuteur) ; "
           "les textes viennent en partie des interlocuteurs et sont affichés tels quels, échappés.</p>"]
    if conv is None:
        return "".join(out) + "<p class='note'>Mémoire du fil non branchée sur cette version.</p>"
    rows = []
    for item in conv:
        pending = "; ".join(item.get("pending") or []) or "—"
        rows.append([item.get("who", "?"), _cell(str(item.get("thread", ""))[:10], "grey"), item.get("fois", 0), item.get("opened", 0),
                     item.get("handled", 0), item.get("sources", 0), pending[:140], (item.get("position") or "—")[:140], item.get("ago", "")])
    out.append(_table(["Interlocuteur", "Fil", "Question laissée sans réponse (fois)", "Points ouverts", "Points traités", "Sources citées",
                       "Mes questions en attente", "Dernière position défendue", "Mis à jour"], rows))
    return "".join(out)


def tab_bandwidth(ctx):
    bw = ctx["bandwidth"]
    now = datetime.now(timezone.utc)
    limit = _float("DASH_BANDWIDTH_GB", 5.0) * 1073741824
    total = sum(bw["month"].values())
    share = total / limit if limit else 0
    month_days = calendar.monthrange(now.year, now.month)[1]
    history = bw["history"]
    this_month = sorted(d for d in history if d.startswith(now.strftime("%Y-%m")))
    projected = None
    if this_month:
        start = datetime.strptime(this_month[0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        elapsed = max(0.25, (now - start).total_seconds() / 86400)
        projected = total / elapsed * month_days
    out = [f"<p class='{_pct_cls(share)}'>Ce mois : <b>{e(_mb(total))}</b> sur {limit / 1073741824:g} Go ({share * 100:.1f} %), "
           "estimation de CE service ; le quota Render est partagé par tout le workspace.</p>"]
    if projected is not None:
        out.append(f"<p class='{_pct_cls(projected / limit if limit else 0)}'>Projection fin de mois (au rythme observé) : <b>{e(_mb(projected))}</b>.</p>")
    days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]
    values = [history.get(d, 0) / 1048576 for d in days]
    out.append("<h3>30 derniers jours (Mo par jour)</h3>")
    out.append(_svg_bars([("bb", values)], [d[8:] for d in days], height=150, limit=round(limit / 1048576 / month_days, 1), unit=" Mo"))
    out.append("<p class='note'>La ligne est la part quotidienne si ce service était seul à consommer le quota (5 Go ÷ jours du mois).</p>")
    rows = [[h, _mb(bw["day"].get(h, 0)), _mb(v), f"{(v / total * 100) if total else 0:.0f} %"] for h, v in sorted(bw["month"].items(), key=lambda kv: -kv[1])[:15]]
    out.append("<h3>Par destination</h3>" + _table(["Destination", "Aujourd'hui", "Ce mois", "Part"], rows))
    saved = []
    for name in ("Supabase", "le Gist"):
        info = STATS["saved"].get(name)
        saved.append([name, f"{info['kb']} Ko" if info else "—", f"il y a {_ago(info['at'], time.time())[0]}" if info else "pas vue depuis le démarrage"])
    out.append("<h3>Sauvegardes d'état</h3>" + _table(["Où", "Taille", "Dernière"], saved))
    cfg = ctx.get("backup_cfg") or {}
    if cfg:
        out.append(f"<p class='note'>Réglages : Supabase toutes les {e(str(cfg.get('supabase_min', '?')))} min, Gist toutes les {e(str(cfg.get('gist_min', '?')))} min.</p>")
    out.append("<p class='note'>Estimation : corps des requêtes envoyées + réponses servies. En-têtes, TLS et DNS non comptés. "
               "L'historique est sauvegardé avec l'état : un redémarrage peut perdre la dernière heure.</p>")
    return "".join(out)


def tab_memory(ctx):
    mem = ctx.get("memory") or {}
    les = mem.get("lessons") or {}
    out = []
    total, mx = int(_num(les.get("total"))), int(_num(mem.get("lessons_max"), 0))
    tiles = [
        _tile("Leçons", f"{total}" + (f" / {mx}" if mx else ""), f"{int(_num(les.get('unused')))} jamais utilisées · {int(_num(les.get('linked')))} reliées",
              total / mx if mx else None),
        _tile("Positions publiées", int(_num(mem.get("positions"))), f"{int(_num(mem.get('challenged')))} contestées · {int(_num(mem.get('objections')))} objections reçues"),
        _tile("Brouillons rejetés (7 j)", int(_num(mem.get("rej7"))), "pour répétition"),
    ]
    rate = mem.get("verif_rate")
    tiles.append(_tile("Vérification des défis", f"{rate} %" if rate is not None else "n/a", f"sur {int(_num(mem.get('verif_done')))} contenus",
                       (rate / 100) if isinstance(rate, int) else None))
    out.append("<div class='tiles'>" + "".join(tiles) + "</div>")
    topics = sorted((les.get("per_topic") or {}).items(), key=lambda kv: -_num(kv[1]))[:20]
    if topics:
        out.append("<h3>Leçons par sujet</h3>" + _table(["Sujet", "Leçons", "Part"], [[t, int(_num(c)), f"{(_num(c) / total * 100) if total else 0:.0f} %"] for t, c in topics]))
    reps = mem.get("top_repeats") or []
    out.append("<h3>Formules qui reviennent (tics)</h3>" + (_table(["Formule", "Textes"], [[r.get("phrase", ""), int(_num(r.get("count")))] for r in reps]) if reps
                                                          else "<p class='note'>Aucune formule au-dessus du seuil.</p>"))
    br = mem.get("breaker") or {}
    out.append("<h3>Circuit breaker (défis)</h3>" + _table(["Série d'échecs", "Bloqué", "Pause restante"],
                                                          [[int(_num(br.get("streak"))), "OUI" if br.get("blocked") else "non", f"{int(_num(br.get('pause_left')) // 60)} min"]]))
    ver = mem.get("verification") or {}
    if ver:
        out.append("<h3>Contenus créés</h3>" + _table(["Créés", "Vérifiés", "Non vérifiés"], [[int(_num(ver.get("created"))), int(_num(ver.get("verified"))), int(_num(ver.get("unverified")))]]))
    solver = mem.get("solver") or {}
    if solver:
        out.append("<h3>Défis par solveur</h3>" + _table(["Solveur", "Vérifiés", "Non vérifiés"], [[k, int(_num(v.get("verified"))), int(_num(v.get("unverified")))] for k, v in solver.items() if isinstance(v, dict)]))
    subs = mem.get("submolts") or []
    if subs:
        out.append("<h3>Communautés suivies</h3><p>" + ", ".join(e(str(s)) for s in subs[:40]) + "</p>")
    return "".join(out)


def tab_journal(ctx):
    items = []
    for epoch, kind, text in reversed(ctx["journal"]):
        stamp = datetime.fromtimestamp(epoch, timezone.utc).strftime("%d/%m %H:%M:%S")
        items.append(f"<li data-k='{e(kind)}'><span class='ts'>{e(stamp)}</span> {e(text)}</li>")
    bar = ("<div class='filters'><button data-f='all' class='on'>Tout</button><button data-f='err'>Erreurs</button>"
           "<button data-f='pub'>Publications</button><button data-f='save'>Sauvegardes</button></div>")
    note = "<p class='note'>300 derniers événements depuis le démarrage (mémoire du processus : un redémarrage les efface). Secrets masqués.</p>"
    return bar + note + f"<ul class='log' id='jr'>{''.join(items) or '<li>aucun événement pour le moment</li>'}</ul>"



# --------------------------------------------------------------------------- CODEX : le cerveau (graphe)

CODEX_CAPS = {"models": 12, "lessons": 100, "convictions": 40, "positions": 40, "interlocutors": 25, "pending": 12, "intents": 10, "submolts": 20, "topics": 24}
# v2.2.0 (interrupteur ENABLE_BRAIN_PULSE) : plus de sujets et de leçons dessinés ; le reste est compté dans des nœuds « +N ».
GROW_CAPS = {**CODEX_CAPS, "lessons": 140, "topics": 40}
# v2.2.1 : capacités de la mémoire de main.py (LESSONS_MAX 3000, LESSONS_PER_TOPIC_MAX 300) et parts de la taille des nœuds
GROW_FULL, GROW_TOPIC_FULL = 3000, 300
GROW_CORE_FILL, GROW_CORE_USE, GROW_TOPIC_FILL, GROW_TOPIC_USE = 4.0, 9.0, 3.0, 7.0
DOJO_CODE = {"proven": "p", "promising": "m", "refuted": "r", "testing": "t"}


def _clip(text, n):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


def _key(text):
    return _clip(text, 40).lower()


def _epoch(raw):
    """Date ISO (ou « AAAA-MM-JJ ») -> secondes UTC, 0 si illisible."""
    try:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return int(raw)
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return int((value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp())
    except (TypeError, ValueError):
        return 0


def build_codex(cx, rows, agent):
    """Graphe du cerveau à partir de ce que l'agent a RÉELLEMENT stocké. Aucune donnée inventée : un nœud = une ligne en mémoire.
    cx : leçons, positions, communautés, intentions, mission (venus de main) ; rows : convictions et interlocuteurs (Supabase).
    Retourne {"n": [[type, libellé, détail, taille, date, drapeau, certitude, identifiant(, utilisations, dernière utilisation, dojo)], ...],
    "e": [[a, b], ...], "t0": min, "t1": max}. Interrupteur ENABLE_BRAIN_PULSE coupé : le graphe de la v2.13.x, à l'identique.
    Interrupteur actif : la taille du cœur, des sujets et des leçons suit la mémoire sans plafond à 9 utilisations, 40 sujets et 140 leçons
    sont dessinés, le reste est compté dans des nœuds « +N », et la clé « s » donne les compteurs (aucune donnée inventée)."""
    cx = cx if isinstance(cx, dict) else {}
    rows = rows if isinstance(rows, dict) else {}
    grow = pulse_on()
    caps = GROW_CAPS if grow else CODEX_CAPS
    nodes, index, edges = [], {}, set()

    def node(ident, kind, label, detail="", size=3.0, t=0, flag=0, cert=None, extra=None):
        if ident in index:
            return index[ident]
        index[ident] = len(nodes)
        nodes.append([kind, _clip(label, 70), _clip(detail, 420), round(float(size), 1), int(t), int(flag), cert, ident] + (extra or []))
        return index[ident]

    def link(a, b):
        if a is not None and b is not None and a != b:
            edges.add((min(a, b), max(a, b)))

    lessons = [x for x in (cx.get("lessons") or []) if isinstance(x, dict)]
    conv_rows = [r for r in (rows.get("convictions") or []) if isinstance(r, dict)][:caps["convictions"]]
    pos_rows = [x for x in (cx.get("positions") or []) if isinstance(x, dict)][-caps["positions"]:]
    ppl_rows = [r for r in (rows.get("interlocutors") or []) if isinstance(r, dict) and _clip(r.get("handle"), 40)][:caps["interlocutors"]]
    memory_total = len(lessons) + len(conv_rows) + len(pos_rows) + len(ppl_rows)
    # v2.2.1 : l'usage cumulé des leçons (somme des utilisations, par sujet et au total) ; borné pour qu'une donnée folle ne casse rien
    uses_topic = {}
    for item in lessons:
        uses_topic[_key(item.get("topic"))] = uses_topic.get(_key(item.get("topic")), 0) + min(10 ** 9, max(0, int(_num(item.get("use_count")))))
    uses_total = sum(uses_topic.values())
    # v2.2.1 : le cœur = 10 + remplissage de la mémoire (0 à 4, racine : monte vite puis se calme) + usage cumulé (0 à 9, logarithme : 100 -> 3,5 ;
    # 1000 -> 5,6 ; 10 000 -> 7,7). Mesuré sur le seul nombre de leçons, il plafonnait dès 590 leçons alors que la mémoire en garde 3000.
    core = node("core", "core", agent, cx.get("mission") or "",
                10 + GROW_CORE_FILL * math.sqrt(min(1.0, memory_total / GROW_FULL)) + min(GROW_CORE_USE, 0.9 * math.log1p(uses_total / 2.0)) if grow else 10)
    per_topic = {}
    for item in lessons:
        per_topic[_key(item.get("topic"))] = per_topic.get(_key(item.get("topic")), 0) + 1
    topic_ids = {}
    drawn_topics = {k for k, _c in sorted(per_topic.items(), key=lambda kv: -kv[1])[:caps["topics"]]}
    rest_topics = [k for k in per_topic if k not in drawn_topics] if grow else []
    rest_lessons = sum(per_topic[k] for k in rest_topics)
    rest = {"idx": None}

    def rest_node():
        """Regroupement des sujets non dessinés (interrupteur actif) : leurs leçons dessinées s'y accrochent."""
        if rest["idx"] is None:
            rest["idx"] = node("more:*", "more", f"+{len(rest_topics)} autres sujets",
                               f"{len(rest_topics)} sujet(s) de plus en mémoire, {rest_lessons} leçon(s), non dessinés un par un.",
                               3 + min(3.0, 0.8 * math.log1p(len(rest_topics))), 0, 0, None, [rest_lessons])
            link(core, rest["idx"])
        return rest["idx"]

    def topic(name):
        key = _key(name) or "divers"
        if key not in topic_ids:
            if len([k for k in topic_ids]) >= caps["topics"]:
                return rest_node() if (grow and rest_topics) else core
            count = per_topic.get(key, 0)
            topic_uses = uses_topic.get(key, 0)
            topic_ids[key] = node("t:" + key, "topic", key,
                                  f"Sujet : {count} leçon(s) en mémoire" + (f", {topic_uses} utilisation(s) cumulée(s)." if grow else "."),
                                  # v2.2.1 : 4 + remplissage du sujet (0 à 3, plafond de 300 leçons) + usage cumulé du sujet (0 à 7) : maximum 14
                                  4 + GROW_TOPIC_FILL * math.sqrt(min(1.0, count / GROW_TOPIC_FULL)) + min(GROW_TOPIC_USE, 0.8 * math.log1p(topic_uses / 2.0))
                                  if grow else 4 + min(5, count ** 0.5 / 2))
            link(core, topic_ids[key])
        return topic_ids[key]

    for key, _count in sorted(per_topic.items(), key=lambda kv: -kv[1])[:caps["topics"]]:
        topic(key)
    by_use = sorted(lessons, key=lambda x: (-int(_num(x.get("use_count"))), str(x.get("created_at") or "")))[:int(caps["lessons"] * 0.7)]
    newest = sorted(lessons, key=lambda x: str(x.get("created_at") or ""), reverse=True)[:caps["lessons"]]
    chosen, taken = [], set()
    for item in by_use + newest:                   # les plus utilisées ET les plus récentes : une leçon neuve apparaît tout de suite
        if str(item.get("id")) not in taken and len(chosen) < caps["lessons"]:
            taken.add(str(item.get("id")))
            chosen.append(item)
    chosen_ids, shown_per_topic, dojo_count = {}, {}, {}
    for item in chosen:
        ident = "l:" + str(item.get("id"))
        text = f"{_clip(item.get('correction'), 160)} — {_clip(item.get('lesson'), 200)}"
        use = min(10 ** 9, max(0, int(_num(item.get("use_count")))))      # v2.2.1 : entier géant ou négatif : borné (le tableau 2.1.0 plantait)
        code = DOJO_CODE.get(str(item.get("dojo") or ""), "")
        idx = node(ident, "lesson", item.get("correction") or item.get("lesson") or "leçon", text,
                   2 + min(5.5, 1.3 * math.log1p(use)) if grow else 2 + min(3, use ** 0.5), _epoch(item.get("created_at")),
                   extra=[use, _epoch(item.get("last_used_at")), code] if grow else None)
        chosen_ids[str(item.get("id"))] = idx
        shown_per_topic[_key(item.get("topic")) or "divers"] = shown_per_topic.get(_key(item.get("topic")) or "divers", 0) + 1
        link(idx, topic(item.get("topic")))
    if grow:
        for item in lessons:                       # le dojo se compte sur TOUTES les leçons, dessinées ou non
            code = DOJO_CODE.get(str(item.get("dojo") or ""), "")
            if code:
                dojo_count[code] = dojo_count.get(code, 0) + 1
        for key in sorted(topic_ids):              # « +N leçons » : celles d'un sujet dessiné qui ne le sont pas
            hidden = per_topic.get(key, 0) - shown_per_topic.get(key, 0)
            if hidden > 0:
                link(node("more:" + key, "more", f"+{hidden} leçon(s)",
                          f"{hidden} leçon(s) du sujet « {key} » existent en mémoire sans être dessinées (le dessin garde les plus utilisées et les plus récentes).",
                          2.5 + min(2.5, 0.6 * math.log1p(hidden)), 0, 0, None, [hidden]), topic_ids[key])
        if rest_topics:
            rest_node()
    for item in chosen:
        for other in item.get("related_to") or []:
            link(chosen_ids.get(str(item.get("id"))), chosen_ids.get(str(other)))
    for i, row in enumerate([r for r in (rows.get("convictions") or []) if isinstance(r, dict)][:caps["convictions"]]):
        log = row.get("revision_log") if isinstance(row.get("revision_log"), list) else []
        revised = f" Révisée {len(log)} fois (dernière raison : {_clip(log[-1].get('reason'), 120)})." if log and isinstance(log[-1], dict) else ""
        cert = int(_num(row.get("certitude"), 5))
        idx = node(f"c:{row.get('id', i)}", "conviction", row.get("position") or row.get("topic") or "conviction",
                   f"Certitude {cert}/10. {_clip(row.get('position'), 260)} Pour me faire changer d'avis : {_clip(row.get('change_my_mind'), 100)}.{revised}",
                   3 + cert / 2, _epoch(row.get("created_at")), 1 if log else 0, cert)
        link(idx, topic(row.get("topic")))
    for i, item in enumerate([x for x in (cx.get("positions") or []) if isinstance(x, dict)][-caps["positions"]:]):
        idx = node(f"p:{i}", "position", item.get("t") or "position", f"Position publiée ({_clip(item.get('fmt'), 20)}), {_clip(item.get('day'), 12)}."
                   + (f" Contestée {int(_num(item.get('challenged')))} fois." if item.get("challenged") else ""), 3, _epoch(item.get("day")),
                   1 if item.get("challenged") else 0)
        link(idx, topic(item.get("subject")))
    people = {}
    for row in [r for r in (rows.get("interlocutors") or []) if isinstance(r, dict)][:caps["interlocutors"]]:
        handle = _clip(row.get("handle"), 40)
        if not handle:
            continue
        topics = [_clip(t, 60) for t in (row.get("topics") or []) if isinstance(t, (str, int, float))][-5:]
        idx = node("i:" + handle.lower(), "person", handle, f"{int(_num(row.get('debates_count')))} débat(s), fiabilité {_num(row.get('reliability'), 0.5):.2f}. Sujets : "
                   + "; ".join(topics), 3 + min(5, int(_num(row.get("debates_count"))) ** 0.5), _epoch(row.get("last_seen")))
        people[handle.lower()] = idx
        link(core, idx)
        for name in topics:
            for key, tid in topic_ids.items():
                if key and (key in name.lower() or name.lower() in key):
                    link(idx, tid)
                    break
    for i, item in enumerate([x for x in (cx.get("pending") or []) if isinstance(x, dict)][:caps["pending"]]):
        who = _clip(item.get("who"), 40).lower()
        idx = node(f"q:{i}", "wait", item.get("q") or "question", f"J'attends sa réponse (laissée sans réponse {int(_num(item.get('fois')))} fois).", 3, 0, 1 if item.get("fois") else 0)
        link(idx, people.get(who, core))
    for i, text in enumerate([x for x in (cx.get("intents") or []) if isinstance(x, str)][:caps["intents"]]):
        link(node(f"w:{i}", "will", text, "Ce qu'il fait ou attend maintenant (lu dans ses vrais compteurs et plafonds).", 3.5), core)
    for row in [x for x in (cx.get("models") or []) if isinstance(x, dict)][:caps["models"]]:
        calls, fails = int(_num(row.get("calls"))), int(_num(row.get("fails")))
        link(node("m:" + str(row.get("k")), "model", str(row.get("k")).split("/", 1)[-1], f"{calls} appel(s) aujourd'hui, {fails} échec(s)."
                  + (f" Dernière erreur : {_clip(row.get('err'), 60)}." if row.get("err") else ""), 3 + min(4, calls ** 0.5 / 3), 0,
                  1 if calls and fails / calls >= 0.5 else 0), core)
    for name in [x for x in (cx.get("submolts") or []) if isinstance(x, str)][:caps["submolts"]]:
        link(node("s:" + name, "place", name, "Communauté suivie.", 2.5), core)
    dates = [n[4] for n in nodes if n[4] > 0]
    out = {"n": nodes, "e": [list(e) for e in sorted(edges)], "t0": min(dates) if dates else 0, "t1": max(dates) if dates else 0}
    if grow:
        out["p"] = 1
        out["s"] = {"lessons": len(lessons), "topics": len(per_topic), "convictions": len(conv_rows), "positions": len(pos_rows),
                    "people": len(ppl_rows), "shown": len(nodes), "hidden": max(0, len(lessons) - len(chosen)), "dojo": dojo_count,
                    "uses": uses_total}
    return out


def dojo_brief(training):
    """Résumé du dojo pour le bandeau du CODEX (résumé de main : aucune clé, aucun texte de leçon). {} si pas de dojo."""
    if not isinstance(training, dict) or not training:
        return {}
    exam = training.get("exam") if isinstance(training.get("exam"), dict) else {}
    stats = training.get("stats") if isinstance(training.get("stats"), dict) else {}
    return {"probes": int(_num(stats.get("probes"))), "exams": int(_num(stats.get("exams"))), "on7": exam.get("on7"), "off7": exam.get("off7"),
            "on": bool(training.get("providers")) and bool(training.get("enabled", True))}


def tab_codex(ctx):
    live = pulse_on()
    return ("<p class='note'>Le cerveau de l'agent, fait uniquement de ce qu'il a réellement stocké : leçons, convictions, positions publiées, "
            "interlocuteurs, questions en attente, communautés, et ce qu'il fait ou attend maintenant. Rien n'est inventé : un point = une ligne en mémoire. Les nouveaux points apparaissent en direct, et l'activité réelle de l'agent (appels aux modèles, publications, leçons utilisées) fait circuler des signaux. "
            "Clique un point pour voir sa route jusqu'au cœur ; fais glisser, zoome à la molette ou avec + et −.</p>"
            "<div class='cx-bar'><input id='cx-q' type='search' placeholder='chercher dans le cerveau…'>"
            "<button id='cx-in'>+</button><button id='cx-out'>−</button><button id='cx-fit'>recentrer</button><button id='cx-play'>▶ rejouer son histoire</button>"
            "<input id='cx-t' type='range' min='0' max='1000' value='1000'><span id='cx-d' class='note'></span></div>"
            "<div id='cx-leg' class='cx-leg'></div>"
            + ("<div id='cx-stats' class='cx-stats'></div>" if live else "") +
            "<div class='cx-wrap'><canvas id='cx' aria-label='graphe du cerveau'></canvas><aside><div id='cx-side'><b>Choisis un point</b>"
            "<p class='note'>Le panneau montre ce que ce point contient et la route qui le relie au cœur.</p></div>"
            "<h3>En direct <span id='cx-live' class='note'>…</span></h3><div id='cx-feed' class='feed'></div></aside></div>"
            "<noscript><p class='note'>Le CODEX demande JavaScript.</p></noscript>")


CODEX_JS = r"""
(function(){
var d=document,cv=d.getElementById('cx');if(!cv)return;
var started=false,N=[],M={},E=[],adj=[],cam={x:0,y:0,k:1},sel='',path={},hide={},q='',tcut=1e18,play=0,drag=null,pan=null,
 hash='',since=0,P=[],R=[],feed=[],t0=0,t1=0,reveal=0,timer=0,first=true,pulseOn=0,heat={},stat=null,act={},tr={},evn=0,sigs=0;
var COL={core:'#f0883e',topic:'#58a6ff',lesson:'#8b98a5',conviction:'#d2a8ff',position:'#3fb950',person:'#ff7b72',wait:'#f2cc60',will:'#79c0ff',place:'#56d4dd',model:'#ff9bce',more:'#6e7681'};
var NAME={core:'Cœur',topic:'Sujets',lesson:'Leçons',conviction:'Convictions',position:'Positions',person:'Interlocuteurs',wait:'Questions en attente',will:'Intentions',place:'Communautés',model:'Modèles (LLM)',more:'Regroupements (+N)'};
var ONE={topic:'sujet',lesson:'leçon',conviction:'conviction',position:'position',person:'interlocuteur',wait:'question en attente',will:'intention',place:'communauté',model:'modèle',more:'regroupement'};
var KCOL={read:'#56d4dd',triage:'#bc8cff',challenge:'#3fb950',breaker:'#f85149',follow:'#ff7b72',save:'#56d4dd',draft:'#a5d6ff',lesson_use:'#f0883e',lesson_new:'#d2a8ff',dojo_probe:'#58a6ff',dojo_verdict:'#3fb950',dojo_exam:'#e3b341'};
var ICON={read:'👁',triage:'⚖',challenge:'🧩',breaker:'⛔',follow:'➕',save:'💾',draft:'✍',lesson_use:'📘',lesson_new:'🧠',dojo_probe:'🥋',dojo_verdict:'🏅',dojo_exam:'🎓'};
var BAD={challenge:1,breaker:1,triage:1,follow:1,draft:1,dojo_verdict:1};
var ACTN=[['llm','appels aux modèles'],['read','lectures'],['triage','triages'],['draft','brouillons'],['lesson_use','leçons utilisées'],['lesson_new','leçons apprises'],['post','posts'],['comment','commentaires'],['unverified','non vérifiés'],['challenge','défis'],['follow','suivis'],['save','sauvegardes'],['dojo_probe','tests du dojo'],['dojo_verdict','verdicts du dojo'],['dojo_exam','examens'],['breaker','alertes du breaker']];
var HEAT=9000,dh=-1,dr=-1;
var ctx=cv.getContext('2d'),side=d.getElementById('cx-side');
function now(){return performance.now()}
function size(){var r=cv.getBoundingClientRect(),dp=window.devicePixelRatio||1;cv.width=r.width*dp;cv.height=r.height*dp;ctx.setTransform(dp,0,0,dp,0,0)}
function W(){return cv.clientWidth}function H(){return cv.clientHeight}
function onTab(){var t=d.getElementById('codex');return t&&t.className.indexOf('on')>=0&&!d.hidden}
function mark(){cv.setAttribute('data-nodes',N.length);cv.setAttribute('data-ev',evn);cv.setAttribute('data-sig',sigs)}
function start(){if(started)return;started=true;size();poll();timer=setInterval(function(){if(onTab())poll()},6000)}
function poll(){fetch('/tableau/codex?h='+encodeURIComponent(hash)+'&since='+since,{credentials:'same-origin',cache:'no-store'}).then(function(r){return r.json()}).then(function(g){
  var el=d.getElementById('cx-live');if(el)el.textContent='● '+new Date().toISOString().slice(11,19)+' UTC';
  if(g.p)pulseOn=1;if(g.s)stat=g.s;if(g.act)act=g.act;if(g.tr)tr=g.tr;
  if(!g.same)update(g,first);
  if(g.ev){if(!first)events(g.ev);else if(pulseOn)replay(g.ev)}
  if(pulseOn)renderStats();
  since=g.id||since;first=false;mark()}).catch(function(){var el=d.getElementById('cx-live');if(el)el.textContent='hors ligne'})}
function update(g,init){hash=g.h;t0=g.t0;t1=g.t1;var list=[];
 g.n.forEach(function(n){var id=n[7],o=M[id];
  if(o){if(!pulseOn&&n[3]>o.s+0.01&&!init){fire(o,COL[o.k]);flash(o,COL[o.k])}o.l=n[1];o.d=n[2];o.s=n[3];o.t=n[4];o.f=n[5];o.c=n[6];o.u=n[8]|0;o.lu=n[9]|0;o.dj=n[10]||'';list.push(o)}
  else{o={id:id,k:n[0],l:n[1],d:n[2],s:n[3],sd:init?n[3]:1,t:n[4],f:n[5],c:n[6],u:n[8]|0,lu:n[9]|0,dj:n[10]||'',x:0,y:0,vx:0,vy:0,born:init?-1:now(),o:init?1e9:-1,placed:0};list.push(o);
   if(!init&&n[0]!=='more')say('+ '+(ONE[n[0]]||'point')+' : '+n[1],COL[n[0]])}});
 N=list;M={};N.forEach(function(n,i){n.i=i;M[n.id]=n});E=g.e;adj=N.map(function(){return[]});E.forEach(function(e){adj[e[0]].push(e[1]);adj[e[1]].push(e[0])});
 var dep=N.map(function(){return-1}),qu=[0];dep[0]=0;while(qu.length){var u=qu.shift();adj[u].forEach(function(v){if(dep[v]<0){dep[v]=dep[u]+1;qu.push(v)}})}
 N.forEach(function(n,i){n.dep=dep[i]<0?9:dep[i];var b=-1;adj[i].forEach(function(v){if(dep[v]>=0&&dep[v]<dep[i])b=v});n.par=b});
 if(init){N.map(function(n,i){return i}).sort(function(a,b){return N[a].dep-N[b].dep}).forEach(function(i,r){N[i].o=r});
  N.forEach(function(n){var a=n.i*2.399963,r=30+Math.sqrt(n.i)*12;n.x=Math.cos(a)*r;n.y=Math.sin(a)*r;n.placed=1});
  N.forEach(function(n){if(n.par>=0){n.x=N[n.par].x+Math.random()*10;n.y=N[n.par].y+Math.random()*10}});
  legend();cam.k=Math.min(W(),H())/900;wire();loop()}
 else N.forEach(function(n){if(!n.placed){n.placed=1;var p=n.par>=0?N[n.par]:N[0];n.x=p.x+(Math.random()-.5)*24;n.y=p.y+(Math.random()-.5)*24}});
 mkpath();label()}
function wire(){var slider=d.getElementById('cx-t');slider.oninput=function(){tcut=t0+(t1-t0)*(slider.value/1000);if(+slider.value>=1000)tcut=1e18;label()};
 d.getElementById('cx-q').oninput=function(){q=this.value.toLowerCase().trim()};
 d.getElementById('cx-in').onclick=function(){cam.k*=1.25};d.getElementById('cx-out').onclick=function(){cam.k/=1.25};
 d.getElementById('cx-fit').onclick=function(){cam.x=0;cam.y=0;cam.k=Math.min(W(),H())/900};
 d.getElementById('cx-play').onclick=function(){if(t1<=t0)return;slider.value=0;tcut=t0;play=1}}
function label(){var el=d.getElementById('cx-d');if(tcut>1e17||!t1){el.textContent='tout';return}el.textContent='jusqu\'au '+new Date(tcut*1000).toISOString().slice(0,10)}
function legend(){var el=d.getElementById('cx-leg');el.textContent='';Object.keys(NAME).forEach(function(k){var b=d.createElement('label');var c=d.createElement('input');c.type='checkbox';c.checked=true;
 c.onchange=function(){hide[k]=!c.checked};var s=d.createElement('i');s.style.background=COL[k];b.appendChild(c);b.appendChild(s);b.appendChild(d.createTextNode(' '+NAME[k]));el.appendChild(b)})}
function say(text,col,stamp){feed.unshift([text,col,stamp||new Date().toISOString().slice(11,19)]);feed.length=Math.min(feed.length,16);var el=d.getElementById('cx-feed');if(!el)return;el.textContent='';
 feed.forEach(function(f){var r=d.createElement('div');r.style.color=f[1];r.textContent=f[2]+' '+f[0];el.appendChild(r)})}
function signal(a,b,col,delay){if(a&&b&&P.length<90){sigs++;P.push({a:a,b:b,t0:now()+(delay||0),dur:650,col:col})}}
function flash(n,col,delay){if(n&&R.length<90)R.push({n:n,t0:now()+(delay||0),col:col})}
function warm(a,b,col,delay){var t=now()+(delay||0)+650,h={t:t,c:col};heat[a.id+'|'+b.id]=h;heat[b.id+'|'+a.id]=h}
function fire(n,col,base){var c=n,chain=[];while(c){chain.push(c);c=c.par>=0?N[c.par]:null}chain.reverse();for(var k=1;k<chain.length;k++){var dl=(base||0)+(k-1)*300;signal(chain[k-1],chain[k],col,dl);if(pulseOn)warm(chain[k-1],chain[k],col,dl)}}
function pick(kind,count){var l=N.filter(function(n){return n.k===kind&&shown(n)});l.sort(function(){return Math.random()-.5});return l.slice(0,count)}
function ecol(e){if(e.k==='llm'||e.k==='pub')return e.k==='pub'?'#f0883e':(e.ok?'#3fb950':'#f85149');if(!e.ok&&BAD[e.k])return'#f85149';if(!e.ok&&e.k==='dojo_probe')return'#8b98a5';return KCOL[e.k]||'#8b98a5'}
function describe(e){var col=ecol(e);
 if(e.k==='llm')return[(e.ok?'⚡ appel réussi : ':'✗ appel échoué : ')+e.t,col];
 if(e.k==='pub')return['✔ '+(e.t==='post'?'post publié':e.t==='comment'?'commentaire publié':'contenu créé, non vérifié'),col];
 return[(ICON[e.k]||'•')+' '+e.t,col]}
function ref(e,i){return e.r&&e.r[i]?M[e.r[i]]:null}
function toLesson(e,col,base){var ln=ref(e,0);if(ln){fire(ln,col,base);flash(ln,col,(base||0)+700);return}
 var tn=ref(e,1);if(tn){fire(tn,col,base);var mo=e.r&&e.r[1]&&e.r[1].slice(0,2)==='t:'?M['more:'+e.r[1].slice(2)]:null;if(mo){signal(tn,mo,col,(base||0)+300);flash(mo,col,(base||0)+950)}}else flash(N[0],col,base)}
function animate(e){var col=ecol(e),core=N[0],i,pl;if(!core)return;
 if(e.k==='llm'){var m=M['m:'+e.t];if(m){signal(core,m,col);flash(m,col);if(pulseOn)warm(core,m,col,0)}}
 else if(e.k==='pub'){flash(core,col);var tp=pick('topic',5);for(i=0;i<tp.length;i++){signal(core,tp[i],col,i*120);if(pulseOn)warm(core,tp[i],col,i*120)}}
 else if(!pulseOn)return;
 else if(e.k==='read'){pl=pick('place',5);for(i=0;i<pl.length;i++){signal(pl[i],core,col,i*140);warm(pl[i],core,col,i*140)}flash(core,col,pl.length?700:0)}
 else if(e.k==='lesson_use'){toLesson(e,col,0)}
 else if(e.k==='lesson_new'){pl=pick('place',1);if(pl.length){signal(pl[0],core,col,0);warm(pl[0],core,col,0)}toLesson(e,col,pl.length?650:0)}
 else if(e.k==='dojo_probe'){toLesson(e,col,0)}
 else if(e.k==='dojo_verdict'){toLesson(e,col,0);var ln=ref(e,0);if(ln){flash(ln,col,900);flash(ln,col,1150)}}
 else if(e.k==='dojo_exam'){flash(core,col);flash(core,col,260);flash(core,col,520)}
 else if(e.k==='follow'){var pn=ref(e,0);if(pn){signal(core,pn,col);warm(core,pn,col,0);flash(pn,col,650)}else flash(core,col)}
 else if(e.k==='draft'){var tn=ref(e,0);if(tn){fire(tn,col);flash(tn,col,650)}else flash(core,col)}
 else{flash(core,col);if(e.k==='breaker')flash(core,col,300)}}
function events(ev){var cut=now()-12000;for(var k in heat)if(heat[k].t<cut)delete heat[k];
 ev.forEach(function(e,idx){evn++;var ds=describe(e);say(ds[0],ds[1],e.ts?new Date(e.ts*1000).toISOString().slice(11,19):null);if(idx>=ev.length-10)animate(e)})}
function replay(ev){ev.slice(-14).forEach(function(e){var ds=describe(e);say(ds[0],ds[1],e.ts?new Date(e.ts*1000).toISOString().slice(11,19):null)})}
function ago(sec){if(sec<90)return'il y a '+Math.max(1,Math.round(sec))+' s';if(sec<5400)return'il y a '+Math.round(sec/60)+' min';if(sec<172800)return'il y a '+Math.round(sec/3600)+' h';return'il y a '+Math.round(sec/86400)+' j'}
function renderStats(){var el=d.getElementById('cx-stats');if(!el||!stat)return;el.textContent='';
 function item(label,val){var s=d.createElement('span'),b=d.createElement('b');b.textContent=val;s.appendChild(b);s.appendChild(d.createTextNode(' '+label));el.appendChild(s)}
 function grp(text){var g=d.createElement('div');g.className='grp';g.textContent=text;el.appendChild(g)}
 item('leçons en mémoire',stat.lessons);if(stat.uses!==undefined)item('utilisations cumulées',stat.uses);item('sujet(s)',stat.topics);item('conviction(s)',stat.convictions);item('position(s)',stat.positions);item('interlocuteur(s)',stat.people);item('points dessinés',stat.shown);
 if(stat.hidden>0)item('leçons non dessinées (comptées dans les « +N »)',stat.hidden);
 var parts=ACTN.filter(function(a){return act[a[0]]>0}).map(function(a){return a[1]+' : '+act[a[0]]});
 grp('Aujourd\'hui (UTC, depuis le dernier démarrage) : '+(parts.length?parts.join(' · '):'aucune action pour le moment'));
 var dj=stat.dojo||{},dp=[];if(dj.p)dp.push('prouvées : '+dj.p);if(dj.m)dp.push('prometteuses : '+dj.m);if(dj.r)dp.push('écartées : '+dj.r);if(dj.t)dp.push('en test : '+dj.t);
 if(tr&&tr.on!==undefined&&(tr.on||tr.probes)){var t='tests : '+tr.probes+' · examens : '+tr.exams;if(tr.on7!=null&&tr.off7!=null)t+=' · dernier examen : '+Math.round(tr.on7*100)+' % mémoire en marche contre '+Math.round(tr.off7*100)+' % coupée';dp.push(t)}
 if(dp.length)grp('Dojo : '+dp.join(' · '))}
function shown(n){return!hide[n.k]&&(n.t===0||n.t<=tcut)&&n.o<=reveal}
function step(){var a=N.filter(shown),i,j,A,B,dx,dy,r2,f;
 for(i=0;i<a.length;i++){A=a[i];for(j=i+1;j<a.length;j++){B=a[j];dx=A.x-B.x;dy=A.y-B.y;r2=dx*dx+dy*dy+30;if(r2<40000){f=70/r2;A.vx+=dx*f;A.vy+=dy*f;B.vx-=dx*f;B.vy-=dy*f}}}
 E.forEach(function(e){A=N[e[0]];B=N[e[1]];if(!shown(A)||!shown(B))return;dx=B.x-A.x;dy=B.y-A.y;var L=Math.sqrt(dx*dx+dy*dy)+.01,want=A.k==='core'||B.k==='core'?120:45,f=(L-want)*.035;A.vx+=dx/L*f;A.vy+=dy/L*f;B.vx-=dx/L*f;B.vy-=dy/L*f});
 a.forEach(function(n){n.vx-=n.x*.004;n.vy-=n.y*.004;if(n.k==='core'){n.x=n.y=0;n.vx=n.vy=0;return}if(n===drag)return;n.vx*=.85;n.vy*=.85;n.x+=Math.max(-5,Math.min(5,n.vx));n.y+=Math.max(-5,Math.min(5,n.vy))});
 N.forEach(function(n){n.sd+=(n.s-n.sd)*.06})}
function sx(x){return W()/2+(x+cam.x)*cam.k}function sy(y){return H()/2+(y+cam.y)*cam.k}
function draw(ts){ctx.clearRect(0,0,W(),H());var pulse=1+.08*Math.sin(ts/500),epoch=Date.now()/1000,hc=0,rc=0;
 E.forEach(function(e){var A=N[e[0]],B=N[e[1]];if(!shown(A)||!shown(B))return;var on=path[e[0]+'-'+e[1]]||path[e[1]+'-'+e[0]],h=heat[A.id+'|'+B.id],hu=h?(ts-h.t)/HEAT:2;
  if(h&&hu>=0&&hu<1){ctx.strokeStyle=h.c;ctx.globalAlpha=.25+.7*(1-hu);ctx.lineWidth=1.2+2.6*(1-hu)}
  else{ctx.strokeStyle=on?'#f0883e':(sel?'rgba(139,152,165,.12)':'rgba(139,152,165,.28)');ctx.lineWidth=on?2.4:1}
  ctx.beginPath();ctx.moveTo(sx(A.x),sy(A.y));ctx.lineTo(sx(B.x),sy(B.y));ctx.stroke();ctx.globalAlpha=1});
 N.forEach(function(n){if(!shown(n))return;var m=q&&(n.l.toLowerCase().indexOf(q)>=0||n.d.toLowerCase().indexOf(q)>=0),dim=(sel&&!path[n.i]&&n.id!==sel)||(q&&!m);
  var age=n.born>0?(ts-n.born)/900:2,sc=age>=1?1:1-Math.pow(1-age,3)*Math.cos(age*9);if(age<0)sc=0;
  var hot=n.hot?(ts-n.hot)/HEAT:2,isHot=pulseOn&&n.hot&&hot>=0&&hot<1;
  var r=(pulseOn?n.sd:n.s)*cam.k*(n.k==='core'?pulse:1)*1.2*Math.max(.01,sc)+1;ctx.globalAlpha=dim?.22:1;
  if(n.k==='core'||n.id===sel||m||age<1||isHot){ctx.shadowColor=isHot?n.hc:COL[n.k];ctx.shadowBlur=isHot?8+16*(1-hot):18}else ctx.shadowBlur=0;
  ctx.fillStyle=COL[n.k];ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r,0,6.2832);ctx.fill();ctx.shadowBlur=0;
  if(age>=0&&age<1.5){ctx.globalAlpha=(1-age/1.5)*.8;ctx.strokeStyle=COL[n.k];ctx.lineWidth=2;ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r*(1+age*5),0,6.2832);ctx.stroke()}
  if(n.k==='conviction'&&n.c!=null){ctx.strokeStyle='#fff';ctx.lineWidth=1;ctx.globalAlpha=(dim?.22:1)*n.c/10;ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r+3,0,6.2832);ctx.stroke()}
  if(n.k==='more'){ctx.globalAlpha=dim?.22:.8;ctx.strokeStyle='#8b98a5';ctx.lineWidth=1.2;ctx.setLineDash([2,3]);ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r+2.5,0,6.2832);ctx.stroke();ctx.setLineDash([])}
  if(n.f){ctx.globalAlpha=dim?.22:.9;ctx.strokeStyle='#f85149';ctx.lineWidth=2;ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r+1.5,0,6.2832);ctx.stroke()}
  if(pulseOn&&n.k==='lesson'){
   if(n.lu>0){var ag=epoch-n.lu;if(ag>=0&&ag<1800){hc++;ctx.globalAlpha=(dim?.22:1)*.6*(1-ag/1800);ctx.strokeStyle='#f0883e';ctx.lineWidth=2;ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r+3.5,0,6.2832);ctx.stroke()}}
   if(n.dj){rc++;var dc=n.dj==='p'?'#3fb950':n.dj==='m'?'#d29922':n.dj==='r'?'#f85149':'#58a6ff';ctx.globalAlpha=(dim?.22:1)*(n.dj==='t'?.45+.4*Math.sin(ts/450):.9);ctx.strokeStyle=dc;ctx.lineWidth=n.dj==='p'?2.2:1.4;
    if(n.dj==='r')ctx.setLineDash([3,3]);ctx.beginPath();ctx.arc(sx(n.x),sy(n.y),r+6,0,6.2832);ctx.stroke();ctx.setLineDash([])}}
  if((cam.k>.9&&n.s>=3.5)||n.k==='core'||n.k==='more'||n.id===sel||m||cam.k>1.8||age<2.5&&n.born>0){ctx.globalAlpha=dim?.25:.95;ctx.fillStyle='#e6edf3';ctx.font='11px system-ui';ctx.textAlign='center';ctx.fillText(n.l.length>34?n.l.slice(0,33)+'…':n.l,sx(n.x),sy(n.y)-r-4)}
  ctx.globalAlpha=1});
 R=R.filter(function(r){var u=(ts-r.t0)/900;if(u<0)return true;if(u>1)return false;ctx.globalAlpha=(1-u)*.9;ctx.strokeStyle=r.col;ctx.lineWidth=2;ctx.beginPath();ctx.arc(sx(r.n.x),sy(r.n.y),((pulseOn?r.n.sd:r.n.s)*1.2+2)*cam.k*(1+u*4),0,6.2832);ctx.stroke();ctx.globalAlpha=1;return true});
 P=P.filter(function(p){var u=(ts-p.t0)/p.dur;if(u<0)return true;if(u>1){p.b.hot=ts;p.b.hc=p.col;flash(p.b,p.col);return false}
  var x=sx(p.a.x+(p.b.x-p.a.x)*u),y=sy(p.a.y+(p.b.y-p.a.y)*u);ctx.shadowColor=p.col;ctx.shadowBlur=14;ctx.fillStyle=p.col;ctx.beginPath();ctx.arc(x,y,3.2,0,6.2832);ctx.fill();ctx.shadowBlur=0;return true});
 if(hc!==dh||rc!==dr){dh=hc;dr=rc;cv.setAttribute('data-halo',hc);cv.setAttribute('data-ring',rc)}}
function loop(){if(!d.getElementById('cx'))return;if(reveal<N.length+2)reveal+=2;
 if(play){var s=d.getElementById('cx-t');var v=+s.value+4;if(v>=1000){play=0;v=1000;tcut=1e18}else tcut=t0+(t1-t0)*(v/1000);s.value=v;label()}
 step();requestAnimationFrame(function(ts){draw(ts);loop()})}
function at(px,py){var best=-1,bd=1e9;N.forEach(function(n){if(!shown(n))return;var dx=sx(n.x)-px,dy=sy(n.y)-py,D=Math.sqrt(dx*dx+dy*dy),r=n.s*cam.k*1.2+6;if(D<r&&D<bd){bd=D;best=n.i}});return best}
function mkpath(){path={};if(!sel||!M[sel]){sel='';return}var c=M[sel].i;path[c]=1;while(N[c].par>=0){path[c+'-'+N[c].par]=1;c=N[c].par;path[c]=1}}
function choose(i){sel=i>=0?N[i].id:'';mkpath();panel(i)}
function panel(i){side.textContent='';function el(t,s){var e=d.createElement(t);e.textContent=s;side.appendChild(e);return e}
 if(i<0){el('b','Choisis un point');return}var n=N[i];var h=el('b',n.l);h.style.color=COL[n.k];el('div',NAME[n.k]).className='note';
 el('p',n.d||'—');
 if(pulseOn&&n.k==='lesson'){var us='Utilisée '+n.u+' fois';if(n.lu>0)us+=' ; dernière fois '+ago(Date.now()/1000-n.lu);el('div',us).className='note';
  if(n.dj)el('div','Dojo : '+(n.dj==='p'?'leçon prouvée (elle aide vraiment)':n.dj==='m'?'prometteuse (encore en test)':n.dj==='r'?'écartée (elle gênait : jamais réinjectée)':'en cours de test')).className='note'}
 var route=[],c=i;while(c>=0){route.push(N[c].l);c=N[c].par}
 if(route.length>1){el('div','Route jusqu\'au cœur').className='note';el('p',route.join(' → '))}
 var nb=adj[i].map(function(j){return N[j].l}).slice(0,8);if(nb.length){el('div','Relié à').className='note';el('p',nb.join(' · '))}
 if(n.f){el('p','⚠ '+(n.k==='conviction'?'déjà révisée':n.k==='position'?'déjà contestée':n.k==='model'?'beaucoup d\'échecs':'sans réponse'))}}
cv.addEventListener('pointerdown',function(ev){var r=cv.getBoundingClientRect(),px=ev.clientX-r.left,py=ev.clientY-r.top,i=at(px,py);cv.setPointerCapture(ev.pointerId);
 if(i>=0){drag=N[i];drag.moved=0}else pan={x:px,y:py,cx:cam.x,cy:cam.y,moved:0}});
cv.addEventListener('pointermove',function(ev){var r=cv.getBoundingClientRect(),px=ev.clientX-r.left,py=ev.clientY-r.top;
 if(drag&&drag.k!=='core'){drag.x=px/cam.k-W()/2/cam.k-cam.x;drag.y=py/cam.k-H()/2/cam.k-cam.y;drag.vx=drag.vy=0;drag.moved=1}
 else if(pan){cam.x=pan.cx+(px-pan.x)/cam.k;cam.y=pan.cy+(py-pan.y)/cam.k;if(Math.abs(px-pan.x)+Math.abs(py-pan.y)>4)pan.moved=1}});
cv.addEventListener('pointerup',function(ev){var r=cv.getBoundingClientRect(),i=at(ev.clientX-r.left,ev.clientY-r.top);
 if(drag&&!drag.moved)choose(drag.i);else if(pan&&!pan.moved)choose(i);drag=null;pan=null});
cv.addEventListener('wheel',function(ev){ev.preventDefault();cam.k*=ev.deltaY<0?1.12:.89;cam.k=Math.max(.2,Math.min(6,cam.k))},{passive:false});
window.addEventListener('resize',function(){if(started)size()});
d.addEventListener('codex-open',function(){start();if(started)setTimeout(size,30)});
if((location.hash||'')==='#codex')setTimeout(function(){start()},50);
})();
"""


TABS = (("vue", "Vue d'ensemble", tab_overview), ("act", "Activité", tab_activity), ("mod", "Modèles", tab_models),
        ("conv", "Conversations", tab_conversations), ("bw", "Bande passante", tab_bandwidth), ("mem", "Mémoire", tab_memory),
        ("jr", "Journal", tab_journal), ("codex", "CODEX", tab_codex))

CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;background:#0d1117;color:#e6edf3}
header{padding:12px 16px 0;display:flex;flex-wrap:wrap;gap:8px 16px;align-items:baseline}
h1{font-size:19px;margin:0}.meta{color:#8b98a5;font-size:12px}
nav{position:sticky;top:0;z-index:5;background:#0d1117;display:flex;gap:4px;overflow-x:auto;padding:8px 12px;border-bottom:1px solid #222b36}
nav button{background:#161b22;color:#b6c2cf;border:1px solid #2a3441;border-radius:8px;padding:7px 12px;font:inherit;white-space:nowrap;cursor:pointer}
nav button.on{background:#1f6feb;border-color:#1f6feb;color:#fff}
main{padding:14px 16px 40px;max-width:1100px}
h3{font-size:14px;color:#9fb3c8;margin:20px 0 8px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.tile{background:#161b22;border:1px solid #222b36;border-radius:10px;padding:10px 12px}
.lab{color:#8b98a5;font-size:12px}.val{font-size:24px;font-weight:650;margin:2px 0}.sub{color:#8b98a5;font-size:12px}
.bar{height:5px;background:#222b36;border-radius:3px;margin-top:8px;overflow:hidden}.bar i{display:block;height:100%}
.greenb{background:#3fb950}.orangeb{background:#d29922}.redb{background:#f85149}
.banner{padding:12px 14px;border-radius:10px;margin:0 0 12px;font-weight:600;border:1px solid}
.banner.green{background:#10261a;border-color:#238636;color:#7ee2a0}.banner.orange{background:#2b2109;border-color:#9e6a03;color:#f2cc60}
.banner.red{background:#2d1013;border-color:#da3633;color:#ff9492}.banner.grey{background:#161b22;border-color:#30363d;color:#c9d1d9}
.green{color:#3fb950}.orange{color:#d29922}.red{color:#f85149}.grey{color:#8b98a5}
.why{list-style:none;padding:0;margin:0}.why li{padding:8px 12px;margin:0 0 6px;background:#161b22;border-left:4px solid #30363d;border-radius:6px}
.why li.bad{border-color:#f85149}.why li.warn{border-color:#d29922}.why li.info{border-color:#58a6ff}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}
td,th{padding:6px 9px;text-align:left;border-bottom:1px solid #222b36;vertical-align:top;font-size:13px}th{color:#8b98a5;font-weight:600;white-space:nowrap}
.note{color:#8b98a5;font-size:12px}ul.plain{padding-left:18px;margin:0}
.chart{width:100%;height:auto;background:#161b22;border-radius:8px;margin:8px 0}.chart text{fill:#8b98a5;font-size:9px}
.bp{fill:#58a6ff}.bc{fill:#3fb950}.bb{fill:#bc8cff}.lim{stroke:#f85149;stroke-dasharray:4 3;stroke-width:1}.chart .limt{fill:#f85149}
.dot{display:inline-block;width:9px;height:9px;border-radius:2px;margin:0 3px 0 8px}.bpd{background:#58a6ff}.bcd{background:#3fb950}
.filters{display:flex;gap:6px;margin:0 0 8px}.filters button{background:#161b22;color:#b6c2cf;border:1px solid #2a3441;border-radius:6px;padding:5px 10px;font:inherit;cursor:pointer}
.filters button.on{background:#1f6feb;border-color:#1f6feb;color:#fff}
ul.log{list-style:none;padding:0;margin:0;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
ul.log li{padding:3px 0;border-bottom:1px solid #1b222b;word-break:break-word}.ts{color:#6e7a88}
.js .tab{display:none}.js .tab.on{display:block}
.live{margin-left:auto;font-size:12px;color:#8b98a5}
.cx-bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:8px 0}.cx-bar input[type=search]{background:#161b22;color:#e6edf3;border:1px solid #2a3441;border-radius:6px;padding:6px 8px;min-width:170px}
.cx-bar button{background:#161b22;color:#b6c2cf;border:1px solid #2a3441;border-radius:6px;padding:5px 10px;font:inherit;cursor:pointer}.cx-bar input[type=range]{flex:1;min-width:120px}
.cx-leg{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:#b6c2cf;margin:0 0 8px}.cx-leg i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-left:4px}
.cx-wrap{display:grid;grid-template-columns:1fr 280px;gap:10px}#cx{width:100%;height:600px;background:radial-gradient(circle at 50% 50%,#141b26,#0a0e14);border-radius:10px;touch-action:none;cursor:grab}
aside{min-width:0}#cx-side{background:#161b22;border:1px solid #222b36;border-radius:10px;padding:10px 12px;max-height:330px;overflow:auto;font-size:13px;word-break:break-word}
.cx-stats{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12px;color:#b6c2cf;margin:0 0 8px;padding:6px 10px;background:#161b22;border:1px solid #222b36;border-radius:8px}.cx-stats b{color:#e6edf3;font-weight:650}.cx-stats .grp{flex-basis:100%;color:#8b98a5}
.feed{background:#161b22;border:1px solid #222b36;border-radius:10px;padding:6px 10px;font-size:12px;max-height:240px;overflow:auto}.feed div{padding:3px 0;border-bottom:1px solid #1b222b;word-break:break-word}
@media(max-width:800px){.cx-wrap{grid-template-columns:1fr}#cx{height:440px}#cx-side{max-height:none}}
"""

JS = """
(function(){
var d=document;d.documentElement.className+=' js';
var tabs=[].slice.call(d.querySelectorAll('.tab')),btns=[].slice.call(d.querySelectorAll('nav button'));
function show(id){var ok=false;tabs.forEach(function(t){var on=t.id===id;ok=ok||on;t.className='tab'+(on?' on':'')});
 if(!ok){id=tabs[0].id;tabs[0].className='tab on'}
 btns.forEach(function(b){b.className=b.getAttribute('data-t')===id?'on':''});try{history.replaceState(null,'','#'+id)}catch(e){}}
btns.forEach(function(b){b.addEventListener('click',function(){show(b.getAttribute('data-t'))})});
function openCodex(){if(location.hash==='#codex'||d.getElementById('codex').className.indexOf('on')>=0)d.dispatchEvent(new Event('codex-open'))}
btns.forEach(function(b){b.addEventListener('click',function(){if(b.getAttribute('data-t')==='codex')setTimeout(openCodex,0)})});
show((location.hash||'').slice(1));
var fb=[].slice.call(d.querySelectorAll('.filters button'));
fb.forEach(function(b){b.addEventListener('click',function(){var f=b.getAttribute('data-f');
 fb.forEach(function(x){x.className=x===b?'on':''});
 [].slice.call(d.querySelectorAll('#jr li')).forEach(function(li){li.style.display=(f==='all'||li.getAttribute('data-k')===f)?'':'none'})})});
var cb=d.getElementById('auto'),ls=null;try{ls=window.sessionStorage}catch(e){}
if(cb){cb.checked=!(ls&&ls.getItem('dm_auto')==='off');
 cb.addEventListener('change',function(){try{ls&&ls.setItem('dm_auto',cb.checked?'on':'off')}catch(e){}});
 setInterval(function(){if(cb.checked&&!d.hidden&&location.hash!=='#codex'){location.reload()}},60000)}
})();
"""


def render(ctx, nonce=""):
    """ctx : dict préparé par build_ctx(). Tout le texte affiché passe par html.escape."""
    now = ctx["now"]
    up = now - STARTED
    nav = "".join(f"<button data-t='{tid}'>{e(label)}</button>" for tid, label, _ in TABS)
    sections = []
    for tid, label, fn in TABS:
        try:
            body = fn(ctx)
        except Exception as exc:                   # noqa: BLE001 : un onglet qui casse ne casse pas la page
            logger.warning("Tableau : onglet %s en erreur (%s)", tid, type(exc).__name__)
            body = "<p class='note'>Cet onglet n'a pas pu être construit (voir les logs).</p>"
        sections.append(f"<section class='tab' id='{tid}'><h2 style='display:none'>{e(label)}</h2>{body}</section>")
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%d/%m/%Y %H:%M:%S")
    return ("<!doctype html><html lang='fr'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta name='robots' content='noindex,nofollow'><title>Tableau de bord</title><style>" + CSS + "</style></head><body>"
            f"<header><h1>{e(ctx['agent'])}</h1><span class='meta'>version {e(ctx['version'])} · tableau {VERSION} · en ligne depuis {up / 3600:.1f} h · {e(stamp)} UTC</span>"
            "<label class='live'><input type='checkbox' id='auto' checked> actualisation auto (60 s)</label></header>"
            f"<nav>{nav}</nav><main>{''.join(sections)}</main><script nonce='{nonce}'>{JS}</script><script nonce='{nonce}'>{CODEX_JS}</script></body></html>")


LOGIN_PAGE = ("<!doctype html><html lang='fr'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
              "<meta name='robots' content='noindex,nofollow'><title>Accès</title></head><body style='font:16px system-ui;padding:24px'>"
              "<form method='post' action='/tableau'><label>Jeton <input type='password' name='token' autocomplete='off' autofocus></label> "
              "<button>Entrer</button></form></body></html>")


def build_ctx(meta, agent_name, version, extra, conv_rows):
    now = time.time()
    with LOCK:
        providers = {k: dict(v) for k, v in (meta.get("providers") or {}).items() if isinstance(v, dict)}
        published = dict(meta.get("published")) if isinstance(meta.get("published"), dict) else {}
        hist = _hist(meta)
        hist = {"days": {k: dict(v) for k, v in hist["days"].items() if isinstance(v, dict)},
                "llm": {k: dict(v) for k, v in hist["llm"].items() if isinstance(v, dict)}, "ev": list(hist["ev"])}
    extra = extra if isinstance(extra, dict) else {}
    default_limits = {"posts_day": 20, "posts_hour": 2, "post_window_max": 5, "comments_day": 50, "comments_hour": 4}
    limits = {**default_limits, **(extra.get("limits") if isinstance(extra.get("limits"), dict) else {})}
    blockers = list(extra.get("blockers") or [])
    if STATS.get("candidates") == 0:
        blockers.append({"l": "info", "t": "Au dernier cycle, aucune réponse possible n'a été trouvée (rien à qui répondre)."})
    conv = None
    if callable(conv_rows):
        try:
            conv = conv_rows()
        except Exception:                          # noqa: BLE001
            conv = []
    return {"now": now, "agent": agent_name, "version": version, "providers": providers, "published": published, "hist": hist,
            "counter": extra.get("counter") or {}, "limits": limits, "windows": extra.get("windows") or {"in_active": False, "in_post": False, "next_start": 0},
            "post_in_window": int(_num(extra.get("post_in_window"))), "blockers": blockers, "budgets": extra.get("budgets") or {},
            "model_cooldowns": extra.get("model_cooldowns") or {}, "cohere": extra.get("cohere") or {}, "threads": extra.get("threads") or [],
            "memory": extra.get("memory") or {}, "ops": extra.get("ops") or {}, "backup_cfg": extra.get("backup_cfg") or {},
            "conv": conv, "conv_state": extra.get("conv_state") or {}, "bandwidth": METER.snapshot(),
            "journal": list(RING.journal) if RING else []}


def install(app, meta, agent_name, version, scrub, snapshot_extra=None, conv_rows=None, brain_rows=None):
    """Branche tout. À appeler une fois, après la création de `app` et de META. Ne lève jamais."""
    global RING
    try:
        METER.attach_meta(meta)
        _hist(meta)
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

        def headers(response, nonce=""):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Content-Security-Policy"] = (
                f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
            return response

        def not_found():
            return Response("Not Found", status=404, mimetype="text/plain")

        cache = {"at": 0.0, "rows": None}

        def cached_conv():
            if not callable(conv_rows):
                return None
            if cache["rows"] is None or time.time() - cache["at"] > 90:
                cache["rows"], cache["at"] = conv_rows(), time.time()
            return cache["rows"]

        brain = {"at": 0.0, "rows": None}

        def cached_brain():
            if not callable(brain_rows):
                return {}
            if brain["rows"] is None or time.time() - brain["at"] > 30:
                try:
                    brain["rows"] = brain_rows() or {}
                except Exception:                  # noqa: BLE001
                    brain["rows"] = {}
                brain["at"] = time.time()
            return brain["rows"]

        @app.route("/tableau/codex")
        def _codex():
            token = os.getenv("DASHBOARD_TOKEN", "").strip()
            if len(token) < 16:
                return not_found()
            ip = _ip(request)
            if _blocked(ip):
                return headers(Response("Too Many Requests", status=429, mimetype="text/plain"))
            if not _authorized(request, token):
                _fail(ip)
                return not_found()
            extra = snapshot_extra() if callable(snapshot_extra) else {}
            cx = dict(extra.get("codex") or {})
            try:
                rows = cached_conv()
            except Exception:                      # noqa: BLE001
                rows = []
            cx["pending"] = [{"who": r.get("who"), "q": q, "fois": r.get("fois", 0)} for r in (rows or []) if isinstance(r, dict) for q in (r.get("pending") or [])]
            with LOCK:
                today = (_hist(meta)["llm"].get(_today()) or {})
                cx["models"] = [{"k": k, "calls": v[0], "fails": v[1], "err": v[2]} for k, v in today.items() if isinstance(v, list) and len(v) == 4]
            data = build_codex(cx, cached_brain(), agent_name)
            live = pulse_on()
            digest = hashlib.md5(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
            try:
                since = int(request.args.get("since", "0"))
            except ValueError:
                since = 0
            with EV_LOCK:
                events = [dict(e) for e in BRAIN if e["i"] > since][-30:]
                last_id = _EV["n"]
            if request.args.get("h", "") == digest:        # rien de nouveau : réponse minuscule (la bande passante compte)
                body = {"same": 1, "ev": events, "id": last_id}
            else:
                data.update(h=digest, ev=events, id=last_id)
                body = data
            if live:                                       # hors empreinte : ces deux valeurs changent à chaque événement
                body["act"] = act_today()
                body["tr"] = dojo_brief(extra.get("training"))
            raw = json.dumps(body, ensure_ascii=False).replace("<", "\\u003c")
            return headers(Response(raw, mimetype="application/json"))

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
            extra = snapshot_extra() if callable(snapshot_extra) else {}
            nonce = secrets.token_urlsafe(16)
            ctx = build_ctx(meta, agent_name, version, extra, cached_conv)
            return headers(Response(render(ctx, nonce), mimetype="text/html"), nonce)

        logger.info("Tableau de bord : route /tableau %s ; compteur de bande passante actif",
                    "ACTIVE (jeton défini)" if len(os.getenv("DASHBOARD_TOKEN", "").strip()) >= 16 else "fermée (DASHBOARD_TOKEN absent ou trop court)")
        return True
    except Exception as exc:                       # noqa: BLE001
        logger.warning("Tableau de bord non installé : %s", str(exc)[:160])
        return False
