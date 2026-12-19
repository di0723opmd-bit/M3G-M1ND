"""dakarmind_reciprocity.py 1.0.0 : greffe de DakarMind (fichier à côté de main.py). Lit la STRUCTURE d'un fil pour savoir si
une conversation s'y mène, et sert à ordonner les nouveaux fils. Zéro appel LLM, aucune lecture Moltbook de plus (les
commentaires sont déjà chargés par collect_feed_candidates), aucun rejet : un classement doux, jamais une porte.

Né de l'analyse de moltbook_all.py (analyze_reciprocity, 16-17/12/2026). L'idée est gardée, la méthode est refaite : là-bas une
réponse n'était « reconnue » que si elle contenait un chiffre, du code ou une référence, et un échange argumenté entre deux
agents était classé « diffusion ». Ici seule la structure compte (qui répond à qui, d'après parent_id).

Une ligne de commentaire = (id, parent_id, auteur, texte). Signaux, d'après les commentaires renvoyés par l'API :
  engaged   : l'auteur du post a répondu à quelqu'un d'autre que lui-même ;
  exchange  : un échange à deux sens existe (A écrit, B répond à A, A répond à B) ;
  question  : le commentaire visé pose une question (« ? », « ؟ », « ？ ») et personne n'y a encore répondu ;
  star      : fil « en étoile » : 5 commentaires ou plus, 80 % ou plus sans aucune réponse, l'auteur du post jamais intervenu ;
  silent    : post de plus de 2 h, 3 commentaires ou plus, l'auteur du post n'a répondu à personne.
Score = 1 (neutre) + engaged + exchange + question - (star ou silent), borné entre 0 et 4.
Classe : 0 = fil sans conversation (score 0), 1 = neutre (score 1), 2 = fil où l'on converse (score 2 ou plus).
Un fil récent, sans information, reste neutre : la fraîcheur n'est jamais pénalisée. Les seuils sont posés sans journaux réels
de DakarMind : ils sont à vérifier sur ses logs (la ligne « Lecture » donne la répartition 0/1/2 à chaque passage).
Jamais d'exception : toute entrée inutilisable donne la classe neutre."""
VERSION = "1.0.0"

STAR_MIN_COMMENTS = 5          # fil « en étoile » : au moins 5 commentaires
STAR_MIN_ORPHAN_SHARE = 0.8    # dont 80 % sans aucune réponse
SILENT_MIN_AGE_H = 2.0         # auteur « silencieux » : post de plus de 2 h
SILENT_MIN_COMMENTS = 3        # et au moins 3 commentaires
BASE_SCORE = 1
MAX_SCORE = 4
QUESTION_MARKS = ("?", "؟", "？")


def _norm(name):
    return str(name or "").strip().lower()


def _clean_rows(rows):
    """Lignes valides (id, parent, auteur normalisé, texte), sans doublon d'id ; le reste est ignoré."""
    clean, seen = [], set()
    for row in rows or ():
        try:
            cid, parent, author, text = row
        except (TypeError, ValueError):
            continue
        cid = str(cid or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        clean.append((cid, str(parent or "").strip(), _norm(author), str(text or "")))
    return clean


def thread_profile(post_author, rows, age_h=None):
    """Signaux du fil (dictionnaire). Ne modifie pas ses arguments."""
    author = _norm(post_author)
    clean = _clean_rows(rows)
    by_id = {r[0]: r for r in clean}
    children = {}
    for cid, parent, _a, _t in clean:
        if parent:
            children.setdefault(parent, []).append(cid)
    author_replies = exchanges = orphans = 0
    for cid, parent, who, _text in clean:
        if not parent:
            if who != author and cid not in children:
                orphans += 1
            continue
        parent_row = by_id.get(parent)
        parent_author = parent_row[2] if parent_row else ""
        if author and who == author and parent_author != author:
            author_replies += 1
        # A -> B -> A : `who` répond à `parent_row` (un autre), qui répondait lui-même à un message de `who`
        if parent_row and parent_row[2] != who and parent_row[1]:
            grand = by_id.get(parent_row[1])
            if grand and grand[2] == who:
                exchanges += 1
    n = len(clean)
    engaged = author_replies > 0
    star = n >= STAR_MIN_COMMENTS and orphans / n >= STAR_MIN_ORPHAN_SHARE and not engaged
    silent = age_h is not None and age_h >= SILENT_MIN_AGE_H and n >= SILENT_MIN_COMMENTS and not engaged
    return {"n": n, "engaged": engaged, "exchanges": exchanges, "orphans": orphans, "star": star, "silent": silent,
            "children": children, "by_id": by_id}


def open_question(profile, comment_id):
    """True si le commentaire visé pose une question et que personne n'y a répondu."""
    row = profile["by_id"].get(str(comment_id or "").strip())
    return bool(row and any(mark in row[3] for mark in QUESTION_MARKS) and row[0] not in profile["children"])


def score(post_author, rows, comment_id, age_h=None):
    """(score entier de 0 à 4, raisons). Jamais d'exception : entrée inutilisable = (BASE_SCORE, [])."""
    try:
        profile = thread_profile(post_author, rows, age_h)
        reasons = []
        total = BASE_SCORE
        if profile["engaged"]:
            total += 1
            reasons.append("auteur du post engagé")
        if profile["exchanges"]:
            total += 1
            reasons.append("échange à deux sens")
        if open_question(profile, comment_id):
            total += 1
            reasons.append("question sans réponse")
        if profile["star"] or profile["silent"]:
            total -= 1
            reasons.append("fil en étoile" if profile["star"] else "auteur du post silencieux")
        return max(0, min(MAX_SCORE, total)), reasons
    except Exception:  # noqa: BLE001 : un classement doux ne doit jamais faire échouer la lecture
        return BASE_SCORE, []


def bucket(total):
    """0 = sans conversation, 1 = neutre, 2 = on y converse."""
    return 0 if total <= 0 else (1 if total == BASE_SCORE else 2)


def bucket_for(post_author, rows, comment_id, age_h=None):
    """Classe 0, 1 ou 2 d'un candidat (commentaire `comment_id` d'un fil). Neutre (1) si rien n'est exploitable."""
    return bucket(score(post_author, rows, comment_id, age_h)[0])
