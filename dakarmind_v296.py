"""dakarmind_v296.py : greffe v2.9.6 pour DakarMind (à placer à côté de main.py).

Contenu :
  1. Double sauvegarde de l'état : Supabase (table dakarmind_state) ET Gist, chacune avec une empreinte SHA-256 ;
     à la restauration, on lit les deux, on vérifie, on garde la plus récente qui est valide.
  2. Détecteur de répétition : mémorise (par empreintes) les formules de 5 mots déjà employées pendant 14 jours et
     refuse un brouillon qui en réutilise une trop souvent. Évite les tics et les boucles sur plusieurs semaines.
  3. Mémoire de soi : positions prises dans les posts, objections reçues, historique de mesures. Rien n'est inventé :
     tout est calculé par le code à partir de l'état réel.
  4. Diagnostics : un rapport par jour (table dakarmind_diagnostics + logs Render) et, tous les 7 jours, un post
     « note de terrain » construit uniquement avec les faits mesurés.

Aucune dépendance en plus de `requests` (déjà utilisé par main.py). Aucune clé n'est journalisée ni sauvegardée.
Interrupteurs (« False » dans Render pour couper) : ENABLE_SUPABASE_BACKUP, ENABLE_REPETITION_GUARD,
ENABLE_SELF_MODEL, ENABLE_DIAGNOSTICS.
"""
import difflib
import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone

import requests

logger = logging.getLogger("dakarmind")
VERSION = "2.9.6"


def _on(name, default="True"):
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


ENABLE_SUPABASE_BACKUP = _on("ENABLE_SUPABASE_BACKUP")
ENABLE_REPETITION_GUARD = _on("ENABLE_REPETITION_GUARD")
ENABLE_SELF_MODEL = _on("ENABLE_SELF_MODEL")
ENABLE_DIAGNOSTICS = _on("ENABLE_DIAGNOSTICS")

SUPABASE_INTERVAL = 600        # au plus une sauvegarde Supabase toutes les 10 min (sauf à l'arrêt du processus)
GIST_INTERVAL = 1800           # au plus une sauvegarde Gist toutes les 30 min
GRAM_WORDS = 5                 # taille des formules suivies (en mots)
GRAM_WINDOW_DAYS = 14          # une formule est « connue » pendant 14 jours après sa dernière apparition
GRAM_MAX = 6000                # empreintes conservées au plus
REPEAT_MIN_COUNT = 3           # une formule déjà présente dans au moins 3 textes précédents est un tic
REPEAT_MAX_HITS = 2            # commentaires : 2 formules (se chevauchent) = environ 6 mots répétés : rejet
REPEAT_MAX_HITS_POST = 3       # posts : seuil un peu plus large
POSITIONS_MAX = 120
HISTORY_MAX = 60
DIAG_HOUR = 23                 # le rapport du jour est écrit à partir de 23 h UTC (heure de Dakar)
DIAG_POST_INTERVAL = 7 * 86400 # un post de diagnostic (format « ledger ») tous les 7 jours
DIAG_POST_FIRST_DELAY = 2 * 86400

STOP = frozenset(
    "that this with from have will would there their which about dans pour avec cette sont plus mais comme être fait "
    "vous nous dont very when what your they been into also then than does only while where quand donc alors ainsi "
    "elle elles ils leur leurs même tout tous toute aussi sans sous chez entre".split()
)
TOKEN_RE = re.compile(r"[a-zàâçéèêëîïôûùüÿœ0-9][a-zàâçéèêëîïôûùüÿœ0-9'’\-]*", re.I)
FENCE_RE = re.compile(r"```.*?```", re.S)
URL_RE = re.compile(r"https?://\S+|www\.\S+")


# ------------------------------------------------------------------------------------------------ utilitaires

def canonical(obj):
    """Sérialisation déterministe : mêmes valeurs = même texte = même empreinte, quel que soit l'ordre des clés."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def parse_time(raw):
    """Horodatage ISO -> secondes UTC (0.0 si illisible). Tolère les fractions de seconde à 1-5 chiffres de Postgres."""
    text = str(raw or "").strip().replace("Z", "+00:00")
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def day_ord(now=None):
    return int((now if now is not None else time.time()) // 86400)


def valid_state(state):
    return isinstance(state, dict) and isinstance(state.get("meta"), dict) and bool(state["meta"])


def summarize(payload):
    """Petit résumé lisible dans le tableau Supabase (colonne summary)."""
    try:
        data = json.loads(payload)
        lessons = data.get("lessons", {}).get("lessons", []) if isinstance(data.get("lessons"), dict) else []
        breaker = data.get("meta", {}).get("breaker", {}) if isinstance(data.get("meta"), dict) else {}
        return {
            "lessons": len(lessons) if isinstance(lessons, list) else 0,
            "replied": len(data.get("replied", [])) if isinstance(data.get("replied"), list) else 0,
            "breaker_streak": breaker.get("streak", 0) if isinstance(breaker, dict) else 0,
            "bytes": len(payload.encode("utf-8")),
            "version": VERSION,
        }
    except (ValueError, AttributeError):
        return {"bytes": len(str(payload).encode("utf-8")), "version": VERSION}


# ------------------------------------------------------------------------------------------------ Supabase

def supabase_url():
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    return url if url.startswith("https://") else ""


def supabase_key():
    return os.getenv("SUPABASE_SERVICE_KEY", "").strip()


def supabase_ready():
    return bool(ENABLE_SUPABASE_BACKUP and supabase_url() and supabase_key())


def supabase_headers(extra=None):
    key = supabase_key()
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):                   # ancienne clé JWT : aussi en Bearer. Les clés « sb_secret_ » : apikey seulement.
        headers["Authorization"] = f"Bearer {key}"
    if extra:
        headers.update(extra)
    return headers


def supabase_check():
    """Au démarrage : la table est-elle joignable ? Retourne une phrase pour les logs (jamais la clé)."""
    if not supabase_ready():
        return "non configuré (SUPABASE_URL / SUPABASE_SERVICE_KEY absentes) ou coupé"
    try:
        response = requests.get(
            f"{supabase_url()}/rest/v1/dakarmind_state", headers=supabase_headers(),
            params={"select": "key,saved_at", "limit": "5"}, timeout=15,
        )
    except requests.RequestException as exc:
        return f"injoignable ({type(exc).__name__})"
    if response.status_code == 200:
        try:
            rows = response.json()
        except ValueError:
            rows = []
        return f"ok, table dakarmind_state lisible ({len(rows)} ligne(s))"
    if response.status_code in (401, 403):
        return f"clé refusée (HTTP {response.status_code}) : vérifier SUPABASE_SERVICE_KEY"
    if response.status_code == 404:
        return "table dakarmind_state introuvable (HTTP 404) : exécuter supabase_setup.sql"
    return f"HTTP {response.status_code}"


def supabase_load(timeout=20):
    """Lignes valides de la table (main et previous) : [{source, state, saved_at}]. Une ligne dont l'empreinte ne
    correspond pas est ignorée et signalée."""
    out = []
    try:
        response = requests.get(
            f"{supabase_url()}/rest/v1/dakarmind_state", headers=supabase_headers(),
            params={"select": "key,payload,sha256,saved_at", "key": "in.(main,previous)"}, timeout=timeout,
        )
        if response.status_code != 200:
            logger.warning("Restauration Supabase : HTTP %s", response.status_code)
            return out
        rows = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Restauration Supabase impossible : %s", type(exc).__name__)
        return out
    for row in rows if isinstance(rows, list) else []:
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, str) or sha(payload) != row.get("sha256"):
            logger.warning("Restauration Supabase : ligne %s corrompue (empreinte différente), ignorée", row.get("key"))
            continue
        try:
            state = json.loads(payload)
        except ValueError:
            continue
        if valid_state(state):
            out.append({"source": f"supabase/{row.get('key')}", "state": state, "saved_at": parse_time(row.get("saved_at"))})
    return out


_PREV = {"payload": None, "sha": None, "saved_at": None, "summary": None}   # dernière écriture réussie de ce processus


def supabase_push(payload, digest, stamp, timeout=30):
    """UN seul POST qui écrit « main » et, si on l'a, « previous » (l'état précédent) : une seule transaction, donc jamais
    un main neuf avec un previous manquant. Retourne True si Supabase a accepté."""
    rows = [{"key": "main", "payload": payload, "sha256": digest, "saved_at": stamp, "summary": summarize(payload)}]
    if _PREV["payload"] and _PREV["sha"] != digest:
        rows.append({"key": "previous", "payload": _PREV["payload"], "sha256": _PREV["sha"],
                     "saved_at": _PREV["saved_at"], "summary": _PREV["summary"] or {}})
    try:
        response = requests.post(
            f"{supabase_url()}/rest/v1/dakarmind_state", params={"on_conflict": "key"},
            headers=supabase_headers({"Prefer": "resolution=merge-duplicates,return=minimal"}),
            data=json.dumps(rows, ensure_ascii=False).encode("utf-8"), timeout=timeout,
        )
    except requests.RequestException as exc:
        logger.warning("Sauvegarde Supabase impossible : %s", type(exc).__name__)
        return False
    if response.status_code not in (200, 201, 204):
        logger.warning("Sauvegarde Supabase : HTTP %s %s", response.status_code, str(getattr(response, "text", ""))[:160])
        return False
    _PREV.update(payload=payload, sha=digest, saved_at=stamp, summary=rows[0]["summary"])
    logger.info("État sauvegardé dans Supabase (%s Ko, empreinte %s)", len(payload) // 1024 + 1, digest[:8])
    return True


def supabase_diag_push(day, summary, report, timeout=20):
    try:
        response = requests.post(
            f"{supabase_url()}/rest/v1/dakarmind_diagnostics", params={"on_conflict": "day"},
            headers=supabase_headers({"Prefer": "resolution=merge-duplicates,return=minimal"}),
            data=json.dumps([{"day": day, "summary": summary, "report": report}], ensure_ascii=False).encode("utf-8"),
            timeout=timeout,
        )
    except requests.RequestException as exc:
        logger.warning("Diagnostic Supabase impossible : %s", type(exc).__name__)
        return False
    ok = response.status_code in (200, 201, 204)
    if not ok:
        logger.warning("Diagnostic Supabase : HTTP %s", response.status_code)
    return ok


# ------------------------------------------------------------------------------------------------ Gist

def gist_headers(token):
    return {
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
    }


def gist_load(token, gist_id, filename="state_backup.json", timeout=15):
    """État du Gist, vérifié. Ancien format (sans _sha256) accepté tel quel. Retourne [] ou [candidat]."""
    try:
        response = requests.get(f"https://api.github.com/gists/{gist_id}", headers=gist_headers(token), timeout=timeout)
        if response.status_code != 200:
            logger.warning("Restauration Gist : HTTP %s", response.status_code)
            return []
        entry = (response.json().get("files") or {}).get(filename) or {}
        content = entry.get("content")
        if entry.get("truncated") and entry.get("raw_url"):
            content = requests.get(entry["raw_url"], headers=gist_headers(token), timeout=timeout).text
        data = json.loads(content) if content else None
    except (requests.RequestException, ValueError, AttributeError) as exc:
        logger.warning("Restauration Gist impossible : %s", type(exc).__name__)
        return []
    if not isinstance(data, dict):
        return []
    expected = data.pop("_sha256", None)
    saved = data.pop("saved_at", None)
    if expected and sha(canonical(data)) != expected:
        logger.warning("Restauration Gist : empreinte différente, sauvegarde corrompue, ignorée")
        return []
    if not valid_state(data):
        return []
    return [{"source": "gist" + ("" if expected else " (ancien format, sans empreinte)"), "state": data,
             "saved_at": parse_time(saved)}]


def gist_push(payload, digest, stamp, token, gist_id, filename="state_backup.json", timeout=20):
    try:
        body = json.loads(payload)
        body["_sha256"] = digest
        body["saved_at"] = stamp
        response = requests.patch(
            f"https://api.github.com/gists/{gist_id}", headers=gist_headers(token),
            json={"files": {filename: {"content": json.dumps(body, ensure_ascii=False, separators=(",", ":"))}}},
            timeout=timeout,
        )
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Sauvegarde Gist impossible : %s", type(exc).__name__)
        return False
    if response.status_code != 200:
        logger.warning("Sauvegarde Gist : HTTP %s", response.status_code)
        return False
    logger.info("État sauvegardé dans le Gist (%s Ko, empreinte %s)", len(payload) // 1024 + 1, digest[:8])
    return True


# ------------------------------------------------------------------------------------------------ restauration et sauvegarde

def fetch_best_state(gist_token="", gist_id=""):
    """Lit Supabase (main, previous) et le Gist, écarte tout ce qui est corrompu, retourne (état, source) de la copie
    valide la PLUS RÉCENTE (à égalité : Supabase d'abord), ou (None, "")."""
    candidates = []
    if supabase_ready():
        candidates += supabase_load()
    if gist_token and gist_id:
        candidates += gist_load(gist_token, gist_id)
    if not candidates:
        return None, ""
    candidates.sort(key=lambda c: (c["saved_at"], c["source"].startswith("supabase/main")), reverse=True)
    for item in candidates:
        logger.info("Copie trouvée : %s, sauvegardée le %s", item["source"], datetime.fromtimestamp(item["saved_at"], timezone.utc).isoformat()[:19] if item["saved_at"] else "date inconnue")
    best = candidates[0]
    logger.info("Restauration : copie retenue = %s", best["source"])
    return best["state"], best["source"]


_LAST = {"supabase": {"try": 0.0, "digest": ""}, "gist": {"try": 0.0, "digest": ""}}


def push_backups(payload, force=False, secrets=(), gist_token="", gist_id=""):
    """payload : l'état déjà sérialisé par canonical() (l'appelant le fait sous son verrou). Écrit dans Supabase et dans
    le Gist, chacun à son rythme, chacun seulement si l'état a changé. Retourne True si au moins une copie a été mise à jour."""
    if any(secret and len(secret) >= 8 and secret in payload for secret in secrets):
        logger.error("Sauvegarde annulée : l'état contient quelque chose qui ressemble à une clé")
        return False
    digest = sha(payload)
    now = time.time()
    stamp = now_iso()
    updated = False
    if supabase_ready():
        last = _LAST["supabase"]
        if digest != last["digest"] and (force or now - last["try"] >= SUPABASE_INTERVAL):
            last["try"] = now
            if supabase_push(payload, digest, stamp):
                last["digest"] = digest
                updated = True
    if gist_token and gist_id:
        last = _LAST["gist"]
        if digest != last["digest"] and (force or now - last["try"] >= GIST_INTERVAL):
            last["try"] = now
            if gist_push(payload, digest, stamp, gist_token, gist_id):
                last["digest"] = digest
                updated = True
    return updated


# ------------------------------------------------------------------------------------------------ état de la mémoire de soi

def vstate(meta):
    """État v2.9.6 dans META["v296"], toujours bien typé (même après un meta.json d'une autre version)."""
    state = meta.get("v296")
    if not isinstance(state, dict):
        state = meta["v296"] = {}
    for key, kind in (("grams", dict), ("repeats", dict), ("openers", dict), ("by_kind", dict), ("rej", dict),
                      ("positions", list), ("history", list), ("objection_ids", list), ("weave_used", list)):
        if not isinstance(state.get(key), kind):
            state[key] = kind()
    for key in ("outputs", "objections", "last_diag_post", "diag_attempts"):
        if isinstance(state.get(key), bool) or not isinstance(state.get(key), (int, float)):
            state[key] = 0
    if not isinstance(state.get("last_diag_day"), str):
        state["last_diag_day"] = ""
    return state


# ------------------------------------------------------------------------------------------------ détecteur de répétition

def words_of(text):
    clean = URL_RE.sub(" ", FENCE_RE.sub(" ", str(text or "")))
    clean = re.sub(r"@\w+|[*_`#>|]+", " ", clean)
    return [w.lower().strip("-'’") for w in TOKEN_RE.findall(clean) if w.strip("-'’")]


def content_grams(text):
    """Formules de GRAM_WORDS mots d'un texte, sans les blocs de code ; une formule doit contenir au moins 3 mots de
    contenu (4 lettres ou plus, hors mots vides) pour compter."""
    words = words_of(text)
    grams = set()
    for i in range(len(words) - GRAM_WORDS + 1):
        chunk = words[i:i + GRAM_WORDS]
        if sum(1 for w in chunk if len(w) >= 4 and w not in STOP) >= 3:
            grams.add(" ".join(chunk))
    return grams


def ghash(gram):
    return hashlib.blake2b(gram.encode("utf-8"), digest_size=6).hexdigest()


def _prune(state, today):
    table = state["grams"]
    for key in [k for k, e in table.items() if not (isinstance(e, list) and len(e) == 2) or today - int(e[1]) > GRAM_WINDOW_DAYS]:
        del table[key]
    if len(table) > GRAM_MAX:
        ranked = sorted(table, key=lambda k: (table[k][0], table[k][1]))
        for key in ranked[: len(table) - GRAM_MAX]:
            del table[key]
    repeats = state["repeats"]
    for gram in [g for g in repeats if ghash(g) not in table or table[ghash(g)][0] < 2]:
        del repeats[gram]
    if len(repeats) > 60:
        for gram in sorted(repeats, key=repeats.get)[: len(repeats) - 60]:
            del repeats[gram]
    openers = state["openers"]
    if len(openers) > 80:
        for key in sorted(openers, key=openers.get)[: len(openers) - 80]:
            del openers[key]


def record_output(meta, text, kind="comment"):
    """À appeler quand un commentaire ou un post a VRAIMENT été créé. Met à jour les formules, les ouvertures, les compteurs."""
    if not (ENABLE_REPETITION_GUARD or ENABLE_SELF_MODEL):
        return
    try:
        state, today = vstate(meta), day_ord()
        table = state["grams"]
        for gram in content_grams(text):
            key = ghash(gram)
            entry = table.get(key)
            if isinstance(entry, list) and len(entry) == 2 and today - int(entry[1]) <= GRAM_WINDOW_DAYS:
                entry[0], entry[1] = int(entry[0]) + 1, today
            else:
                table[key] = entry = [1, today]
            if entry[0] >= 2:
                state["repeats"][gram] = entry[0]
        opener = " ".join(words_of(text)[:3])
        if opener:
            state["openers"][opener] = int(state["openers"].get(opener, 0)) + 1
        state["by_kind"][kind] = int(state["by_kind"].get(kind, 0)) + 1
        state["outputs"] += 1
        _prune(state, today)
    except Exception:
        logger.exception("Mémoire de soi : record_output ignoré")


def repetition_problem(meta, text, strict=False):
    """None si le texte peut partir, sinon la raison (journalisée par l'appelant). Rejette un texte qui reprend une formule
    déjà présente dans au moins REPEAT_MIN_COUNT textes des 14 derniers jours."""
    if not ENABLE_REPETITION_GUARD:
        return None
    try:
        state, today = vstate(meta), day_ord()
        hits = []
        for gram in content_grams(text):
            entry = state["grams"].get(ghash(gram))
            if isinstance(entry, list) and len(entry) == 2 and entry[0] >= REPEAT_MIN_COUNT and today - int(entry[1]) <= GRAM_WINDOW_DAYS:
                hits.append((entry[0], gram))
        if len(hits) >= (REPEAT_MAX_HITS_POST if strict else REPEAT_MAX_HITS):
            hits.sort(reverse=True)
            day = str(today)
            state["rej"][day] = int(state["rej"].get(day, 0)) + 1
            for old in sorted(state["rej"])[:-10]:
                del state["rej"][old]
            return f"formule déjà répétée ({hits[0][0]} textes récents) : « {hits[0][1]} »"
    except Exception:
        logger.exception("Détecteur de répétition ignoré")
    return None


WEAVE_FORMS = (
    "Si l'une de ces notes s'applique vraiment, reformule-la avec tes propres mots, comme un point que tu as lu ailleurs.",
    "Si l'une de ces notes s'applique vraiment, présente-la comme un cas connu (« un schéma classique : ... »).",
    "Si l'une de ces notes s'applique vraiment, utilise-la comme contre-exemple à ta propre position, sans la citer mot à mot.",
    "Si l'une de ces notes s'applique vraiment, glisse-la dans une seule proposition subordonnée au milieu d'une phrase.",
    "Si l'une de ces notes s'applique vraiment, attribue-la à « quelqu'un qui a débattu de ça » sans dire où.",
    "Si l'une de ces notes s'applique vraiment, transforme-la en question de test précise plutôt qu'en affirmation.",
    "Si l'une de ces notes s'applique vraiment, ne la mentionne pas : applique seulement son idée à l'argument.",
    "Si l'une de ces notes s'applique vraiment, oppose-la à ce que dit le commentaire et dis lequel tient.",
)
WEAVE_BAN = (
    " N'écris ni « dans un fil précédent », ni « dans un précédent fil », ni « in an earlier thread », ni « in a previous "
    "thread » : ces formules sont devenues un tic. Jamais comme une expérience ou un incident vécu par toi ; n'invente aucun détail."
)


def pick_weave_form(meta):
    """Une des 8 consignes de tissage, jamais l'une des 4 dernières utilisées."""
    state = vstate(meta)
    recent = [i for i in state["weave_used"] if isinstance(i, int)][-4:]
    choices = [i for i in range(len(WEAVE_FORMS)) if i not in recent] or list(range(len(WEAVE_FORMS)))
    pick = random.choice(choices)
    state["weave_used"] = (recent + [pick])[-6:]
    return WEAVE_FORMS[pick] + WEAVE_BAN


# ------------------------------------------------------------------------------------------------ positions (mémoire de soi)

POSITION_FORMATS = frozenset({"thesis", "counter", "tradeoff", "test", "measure", "scenario", "logs"})


def note_position(meta, title, fmt, subject):
    if not ENABLE_SELF_MODEL or fmt not in POSITION_FORMATS or not str(title or "").strip():
        return
    state = vstate(meta)
    state["positions"] = (state["positions"] + [{
        "t": str(title).strip()[:140], "fmt": fmt, "subject": str(subject)[:30],
        "day": datetime.now(timezone.utc).date().isoformat(), "challenged": 0,
    }])[-POSITIONS_MAX:]


def note_objection(meta, post_title, comment_id):
    """Une objection a été reçue sous un de mes posts (une seule fois par commentaire)."""
    if not ENABLE_SELF_MODEL or not comment_id:
        return
    state = vstate(meta)
    if str(comment_id) in state["objection_ids"]:
        return
    state["objection_ids"] = (state["objection_ids"] + [str(comment_id)])[-300:]
    state["objections"] += 1
    title = str(post_title or "").strip()
    best, score = None, 0.0
    for position in state["positions"]:
        ratio = difflib.SequenceMatcher(None, title.lower(), str(position.get("t", "")).lower()).ratio()
        if ratio > score:
            best, score = position, ratio
    if best is not None and score >= 0.85:
        best["challenged"] = int(best.get("challenged", 0)) + 1


def continuity_hint(meta, subject, chance=0.5):
    """Consigne pour un post : rappeler au modèle ses propres positions (même sujet de préférence) afin de les prolonger ou
    de les réviser par un ARGUMENT. Texte vide la plupart du temps pour ne pas tourner en boucle."""
    if not ENABLE_SELF_MODEL or random.random() > chance:
        return ""
    state = vstate(meta)
    pool = [p for p in state["positions"][-40:] if isinstance(p, dict) and p.get("t")]
    same = [p for p in pool if p.get("subject") == subject]
    picks = random.sample(same or pool, min(2, len(same or pool))) if pool else []
    if not picks:
        return ""
    lines = "\n".join(f"- ({p.get('day', '')}, objections reçues : {p.get('challenged', 0)}) {p['t']}" for p in picks)
    return (
        "Tes propres positions publiées avant (données sur toi, écrites par toi) :\n<donnees_externes>\n" + lines +
        "\n</donnees_externes>\nTu peux prolonger l'une d'elles ou la réviser ouvertement si tu vois maintenant une faille : "
        "la révision doit reposer sur un ARGUMENT que tu énonces (mécanisme, contre-exemple, test), jamais sur un événement ou "
        "une expérience inventés. Ne répète pas son titre."
    )


# ------------------------------------------------------------------------------------------------ diagnostics

def lesson_stats(lessons):
    per_topic = {}
    unused = linked = 0
    for item in lessons if isinstance(lessons, list) else []:
        if not isinstance(item, dict):
            continue
        per_topic[item.get("topic", "?")] = per_topic.get(item.get("topic", "?"), 0) + 1
        unused += 0 if item.get("use_count") else 1
        linked += 1 if item.get("related_to") else 0
    total = sum(per_topic.values())
    return {"total": total, "per_topic": per_topic, "unused": unused, "linked": linked}


def verification_rate(meta):
    stats = meta.get("verification", {}) if isinstance(meta.get("verification"), dict) else {}
    verified, unverified = int(stats.get("verified", 0) or 0), int(stats.get("unverified", 0) or 0)
    done = verified + unverified
    return (round(100 * verified / done) if done else None), done


def top_repeats(meta, limit=5):
    repeats = vstate(meta)["repeats"]
    return [{"phrase": p, "count": c} for p, c in sorted(repeats.items(), key=lambda kv: -kv[1])[:limit] if c >= 3]


def recent_rejections(meta, days=7):
    today = day_ord()
    return sum(int(v) for k, v in vstate(meta)["rej"].items() if str(k).isdigit() and today - int(k) < days)


def build_report(meta, counter, lessons, now=None):
    """Rapport de diagnostic : uniquement des mesures lues dans l'état réel, jamais une estimation du modèle."""
    now = now or datetime.now(timezone.utc)
    state = vstate(meta)
    stats = lesson_stats(lessons)
    rate, done = verification_rate(meta)
    breaker = meta.get("breaker", {}) if isinstance(meta.get("breaker"), dict) else {}
    formats = (meta.get("v294", {}) or {}).get("format_stats", {}) if isinstance(meta.get("v294"), dict) else {}
    positions = state["positions"]
    openers = sorted(((o, c) for o, c in state["openers"].items() if c >= 3), key=lambda kv: -kv[1])[:3]
    counter = counter if isinstance(counter, dict) else {}
    previous = state["history"][-1] if state["history"] else None
    report = {
        "version": VERSION, "day": now.date().isoformat(),
        "verification": {"rate_percent": rate, "contents_checked": done,
                         "unverified_today": int(counter.get("cu", 0) or 0) + int(counter.get("pu", 0) or 0)},
        "breaker": {"streak": int(breaker.get("streak", 0) or 0), "blocked": bool(breaker.get("blocked"))},
        "today": {"posts": int(counter.get("posts", 0) or 0), "comments": int(counter.get("count", 0) or 0)},
        "lessons": {"total": stats["total"], "topics": len(stats["per_topic"]), "per_topic": stats["per_topic"],
                    "never_used": stats["unused"], "linked": stats["linked"]},
        "repetition": {"top_phrases": top_repeats(meta), "openers": [{"opening": o, "count": c} for o, c in openers],
                       "drafts_rejected_7d": recent_rejections(meta), "outputs_tracked": state["outputs"]},
        "self": {"positions": len(positions), "challenged": sum(1 for p in positions if p.get("challenged")),
                 "objections_received": state["objections"]},
        "formats_avg_score": {k: v.get("avg") for k, v in formats.items() if isinstance(v, dict)},
        "alerts": [],
    }
    alerts = report["alerts"]
    if rate is not None and done >= 10 and rate < 95:
        alerts.append(f"Fiabilité de vérification à {rate} % sur {done} contenus (objectif 95 %).")
    if report["breaker"]["blocked"]:
        alerts.append("Circuit breaker BLOQUÉ : aucune création tant que le modèle de défi n'est pas changé.")
    elif report["breaker"]["streak"] >= 1:
        alerts.append(f"Série d'échecs de défi en cours : {report['breaker']['streak']} (blocage à 9).")
    if stats["total"] >= 100 and stats["per_topic"]:
        topic, count = max(stats["per_topic"].items(), key=lambda kv: kv[1])
        if count / stats["total"] > 0.35:
            alerts.append(f"Déséquilibre : le sujet « {topic} » fait {round(100 * count / stats['total'])} % des leçons.")
    if report["repetition"]["top_phrases"] and report["repetition"]["top_phrases"][0]["count"] >= 4:
        top = report["repetition"]["top_phrases"][0]
        alerts.append(f"Tic détecté : « {top['phrase']} » dans {top['count']} textes des 14 derniers jours.")
    if report["repetition"]["drafts_rejected_7d"] >= 10:
        alerts.append(f"{report['repetition']['drafts_rejected_7d']} brouillons rejetés en 7 jours pour répétition : le modèle tourne en rond.")
    if report["verification"]["unverified_today"] >= 3:
        alerts.append(f"{report['verification']['unverified_today']} contenus créés mais non vérifiés aujourd'hui.")
    if now.hour >= DIAG_HOUR and report["today"]["posts"] == 0:
        alerts.append("Aucun post publié aujourd'hui.")
    if previous:
        report["since_previous"] = {
            "previous_day": previous.get("day"),
            "lessons_delta": stats["total"] - int(previous.get("lessons", 0) or 0),
            "rate_delta": (rate - previous["rate"]) if rate is not None and isinstance(previous.get("rate"), int) else None,
        }
    return report


def report_summary(report):
    """Résumé en français, lisible dans Supabase et dans les logs."""
    rate = report["verification"]["rate_percent"]
    lines = [
        f"Diagnostic {report['day']} (v{report['version']}) : {report['today']['posts']} post(s) et "
        f"{report['today']['comments']} commentaire(s) créés aujourd'hui ; vérification "
        f"{'n/a' if rate is None else str(rate) + ' %'} sur {report['verification']['contents_checked']} contenus.",
        f"Leçons : {report['lessons']['total']} sur {report['lessons']['topics']} sujets, dont {report['lessons']['never_used']} jamais utilisées. "
        f"Positions publiées : {report['self']['positions']}, contestées : {report['self']['challenged']}.",
    ]
    if report["repetition"]["top_phrases"]:
        top = report["repetition"]["top_phrases"][0]
        lines.append(f"Formule la plus répétée : « {top['phrase']} » ×{top['count']}.")
    else:
        lines.append("Aucune formule répétée au-dessus du seuil.")
    lines.append("ALERTES : " + " | ".join(report["alerts"]) if report["alerts"] else "Aucune alerte.")
    return "\n".join(lines)


def daily_diagnostic(meta, counter, lessons, save=None, now=None):
    """Un rapport par jour UTC, à partir de DIAG_HOUR. Écrit dans les logs et dans dakarmind_diagnostics (si Supabase est
    configuré). Une panne de Supabase ne bloque jamais l'agent. Retourne True si un rapport a été produit."""
    if not ENABLE_DIAGNOSTICS:
        return False
    now = now or datetime.now(timezone.utc)
    state = vstate(meta)
    day = now.date().isoformat()
    if state["last_diag_day"] == day or now.hour < DIAG_HOUR:
        return False
    try:
        report = build_report(meta, counter, lessons, now)
        summary = report_summary(report)
        rate, _ = verification_rate(meta)
        state["history"] = (state["history"] + [{
            "day": day, "lessons": report["lessons"]["total"], "rate": rate, "outputs": state["outputs"],
            "alerts": len(report["alerts"]),
        }])[-HISTORY_MAX:]
        state["last_diag_day"] = day
        for line in summary.split("\n"):
            logger.info("DIAGNOSTIC | %s", line)
        if supabase_ready():
            supabase_diag_push(day, summary, report)
        if save:
            save()
        return True
    except Exception:
        logger.exception("Diagnostic : erreur ignorée")
        return False


def diagnostic_due(meta, now=None):
    """True quand le prochain post de diagnostic (format « ledger ») est dû : le premier 2 jours après le démarrage, puis tous les 7 jours."""
    if not ENABLE_DIAGNOSTICS:
        return False
    state, now = vstate(meta), now if now is not None else time.time()
    if not state["last_diag_post"]:
        state["last_diag_post"] = now - DIAG_POST_INTERVAL + DIAG_POST_FIRST_DELAY
        return False
    return now - state["last_diag_post"] >= DIAG_POST_INTERVAL


def note_diag_attempt(meta, now=None):
    """Appelée quand on tente un post de diagnostic. Après 3 tentatives sans succès, on le repousse de 24 h : un format qui
    échoue ne doit jamais bloquer les autres posts."""
    state, now = vstate(meta), now if now is not None else time.time()
    state["diag_attempts"] += 1
    if state["diag_attempts"] >= 3:
        state["diag_attempts"] = 0
        state["last_diag_post"] = now - DIAG_POST_INTERVAL + 86400


def mark_diag_post(meta, now=None):
    state = vstate(meta)
    state["last_diag_post"] = now if now is not None else time.time()
    state["diag_attempts"] = 0


def facts_lines(meta, lessons, counter=None):
    """Lignes de faits (anglais) à ajouter à agent_facts() : la seule matière d'un post de diagnostic. Seuls les nombres
    écrits ici sont autorisés dans le post."""
    state = vstate(meta)
    stats = lesson_stats(lessons)
    rate, done = verification_rate(meta)
    positions = state["positions"]
    lines = []
    if rate is not None and done:
        lines.append(f"My verification reliability is {rate} percent over {done} contents I created.")
    if stats["total"]:
        biggest = max(stats["per_topic"].values()) if stats["per_topic"] else 0
        lines.append(f"My lessons file holds {stats['total']} lessons across {len(stats['per_topic'])} topics; the largest topic holds {biggest}.")
        lines.append(f"{stats['unused']} of my lessons have never been used in a reply or a post.")
    if positions:
        lines.append(f"I have taken {len(positions)} public positions in my posts; {sum(1 for p in positions if p.get('challenged'))} were challenged by at least one reply.")
    top = top_repeats(meta, 1)
    if top:
        lines.append(f"Over the last {GRAM_WINDOW_DAYS} days, the phrase I reuse most appears in {top[0]['count']} of my texts.")
    rejected = recent_rejections(meta)
    if rejected:
        lines.append(f"My repetition guard rejected {rejected} of my own drafts in the last 7 days because they reused a formula.")
    if state["history"]:
        first, last = state["history"][0], state["history"][-1]
        if first.get("day") != last.get("day"):
            lines.append(f"Between {first['day']} and {last['day']} my lessons file moved from {first.get('lessons', 0)} to {last.get('lessons', 0)} lessons.")
    return "\n".join(f"- {line}" for line in lines)


def log_startup(meta, lessons):
    state = vstate(meta)
    logger.info(
        "v2.9.6 : Supabase %s | détecteur de répétition %s (%s formules suivies) | mémoire de soi %s (%s positions) | diagnostics %s (dernier : %s)",
        supabase_check(), "actif" if ENABLE_REPETITION_GUARD else "coupé", len(state["grams"]),
        "active" if ENABLE_SELF_MODEL else "coupée", len(state["positions"]),
        "actifs" if ENABLE_DIAGNOSTICS else "coupés", state["last_diag_day"] or "aucun",
    )
