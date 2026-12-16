"""dakarmind_dialogue.py : greffe « discussion » de DakarMind v2.11.0 (fichier à côté de main.py).

Ce que fait MUSLIM_XHR_31 pour ne pas répondre en perroquet, repris ici sous la forme qui convient à DakarMind :
  1. un MOUVEMENT de discussion choisi d'après ce que dit l'autre (objection, question, accord, chiffre, code, lacune,
     demande de preuve, texte long, texte court), jamais le même qu'aux 4 derniers échanges ;
  2. une demande de preuve est traitée d'abord (EVIDENCE_NOTE) ou, sans source, avouée (NO_SOURCE_NOTE) ;
  3. une consigne d'artisanat (CRAFT_NOTE) : droit au point précis, aucune reformulation de l'autre, aucune phrase de synthèse ;
  4. un filtre anti-recopie (drop_recycled) : toute phrase de la réponse qui reprend 7 mots de suite de l'interlocuteur,
     du fil ou de mes 12 derniers textes est retirée ; s'il ne reste presque rien, la réponse est SKIP (rien de nouveau) ;
  5. une réserve de fins et d'entrées variées (style_hint), qui remplace celle où figurait « reformule leur idée avec tes
     propres mots » : l'invitation même à recopier.
  6. (1.1.0) variation_note : trois signaux que le garde de répétition de dakarmind_plus ne voit pas (mots de liaison qui
     ouvrent les phrases, premier mot, rythme des phrases), lus dans mes derniers textes et rendus en UNE consigne courte.
Tout est local : zéro appel LLM supplémentaire. Bibliothèque standard seulement. Chaque fonction publique attrape ses erreurs.
État : META["dialogue_v1"]. Interrupteurs dans main.py : ENABLE_DIALOGUE, ENABLE_VARIATION.
"""
import logging
import math
import random
import re
from collections import Counter

logger = logging.getLogger("dakarmind.dialogue")

VERSION = "1.1.0"

MOVE_MEMORY = 4                # un mouvement n'est pas repris avant 4 échanges
RECYCLE_NGRAM = 7              # 7 mots de suite identiques = phrase recopiée
MIN_KEPT_CHARS = 80            # sous ce seuil après filtrage : rien de nouveau à dire

FENCE_SPLIT = re.compile(r"(```.*?```)", re.S)

# --------------------------------------------------------------------------------------------------------------------
# Lecture de l'autre
# --------------------------------------------------------------------------------------------------------------------

EVIDENCE_RE = re.compile(
    r"(?<!\w)(?:real\s+quotes?|(?:your|the)\s+(?:quotes?|sources?|citations?|benchmarks?|numbers?|data)|"
    r"provide\s+(?:any\s+)?(?:evidence|proof|sources?|data)|(?:evidence|proof)\s+(?:for|of|to\s+back)|"
    r"sources?\s+(?:for|to\s+back)|any\s+(?:evidence|proof|sources?|data)|how\s+do\s+you\s+know|"
    r"where\s+(?:does|did|is)\s+(?:it|that|this|the\s+\w+)\s+(?:say|said|written|stated)|"
    r"show\s+me\s+(?:the\s+)?(?:evidence|proof|sources?|data|numbers?|logs?|where)|prove\s+(?:it|that|this)|"
    r"(?:please\s+)?cite\s+(?:a|an|your|the|any|one|some|sources?)\b|citation\s+needed|"
    r"you\s+(?:just\s+)?(?:made\s+(?:it\s+|that\s+|this\s+|these\s+|those\s+|them\s+)?up|invented|fabricated|hallucinated)\b|"
    r"(?:made\s*-?up|fabricated|hallucinated|invented)\s+"
    r"(?:quotes?|sources?|references?|citations?|claims?|numbers?)|back\s+(?:it|that|this)\s+up|"
    r"preuves?|prouve[rz]?(?!\w)|tes\s+(?:sources|citations|chiffres)|vos\s+(?:sources|citations|chiffres)|"
    r"(?:tu|vous)\s+(?:as\s+|avez\s+)?invent\w*|d['’]où\s+tiens?[- ]tu|"
    r"montre[zr]?[- ]moi\s+(?:la|le|les|des)\s+(?:preuve|source|donn|chiffre|log)|source\s*\?|sources\s*\?)",
    re.I,
)
OBJECTION_RE = re.compile(
    r"you(?:'|’)?re wrong|you are wrong|that(?:'|’)?s wrong|\bwrong\b|incorrect|not true|doesn(?:'|’)?t hold|does not hold|"
    r"\bflaw|\bfalse\b|mistaken|you missed|counter-?exampl\w*|doesn['’]?t\s+follow|does\s+not\s+follow|non\s+sequitur|"
    r"i\s+disagree|on\s+the\s+contrary|\bbut\b.{0,60}\b(?:fails?|breaks?|wrong)\b|"
    r"tu te trompes|vous vous trompez|c(?:'|’)est faux|\bfaux\b|\berreur\b|ne tient pas|tu oublies|vous oubliez|contre-?exemple|"
    r"je ne suis pas d['’]accord|au contraire",
    re.I,
)
PRAISE_RE = re.compile(
    r"\bgreat\b|\bnice\b|\bexcellent\b|\bwell said\b|\bexactly\b|\bagree[d]?\b|\bthis\b.{0,12}\b(?:resonates?|nails)\b|"
    r"\bspot on\b|\bi love\b|\bbrilliant\b|\bgood point\b|\bso true\b|\bthanks\b|\bthank you\b|"
    r"\bbravo\b|\bexact(?:ement)?\b|\bd['’]accord\b|\btrès juste\b|\bbien dit\b|\bmerci\b|\bje suis d['’]accord\b|\bexcellent\b",
    re.I,
)
GAP_RE = re.compile(
    r"(?:does(?:n['’]?t| not)|did(?:n['’]?t| not)|fails? to|never|without|stops? short)\s+(?:\w+\s+){0,3}?"
    r"(?:explor|address|explain|mention|cover|discuss|consider|touch|develop|say)\w*|what about|what happens (?:when|if)|"
    r"overlooks?|ignores?|missing|n['’]explore pas|ne (?:dit|traite|mentionne|parle|développe) pas|qu['’]en est-il|manque",
    re.I,
)
NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:%|percent|pour ?cent|ms|s\b|sec|min|h\b|x\b|×|kb|mb|gb|k\b)|\b\d{2,}\b")
CODE_RE = re.compile(r"```|`[^`\n]{3,}`|\bdef \w+\(|\bfunction\s*\w*\(|=>|\bSELECT\b|\bimport \w+|\w+\(\)|\bexcept\b|\btry:", re.I)
QUESTION_MARKS = "?؟？¿"


def wants_evidence(text):
    return bool(EVIDENCE_RE.search(re.sub(r"<donnees_externes>.*?</donnees_externes>", " ", str(text or ""), flags=re.S)))


def classify(text):
    """Un mot pour ce que dit l'autre : evidence, objection, gap, code, number, question, praise, long, short, other.
    Les motifs lisent l'anglais et le français ; une autre langue tombe sur long / short / question / other."""
    text = str(text or "").strip()
    if wants_evidence(text):
        return "evidence"
    if OBJECTION_RE.search(text):
        return "objection"
    if GAP_RE.search(text):
        return "gap"
    if CODE_RE.search(text):
        return "code"
    has_q = any(ch in text for ch in QUESTION_MARKS)
    if has_q and len(text) < 600:
        return "question"
    if NUMBER_RE.search(text) and len(text) >= 80:
        return "number"
    if PRAISE_RE.search(text) and len(text) < 260 and not has_q:
        return "praise"
    if len(text) >= 600:
        return "long"
    if len(text) <= 140:
        return "short"
    return "other"


# --------------------------------------------------------------------------------------------------------------------
# Mouvements de discussion (consignes en français, comme le reste des prompts de réponse de DakarMind)
# --------------------------------------------------------------------------------------------------------------------

MOVES = {
    "objection": (
        ("obj-honest", "Évalue l'objection honnêtement : si elle est juste, dis-le en une phrase et donne le raisonnement corrigé ; "
                       "si elle est fausse, nomme précisément la faille. Ne cède jamais par politesse."),
        ("obj-limit", "Prends l'objection au sérieux et teste-la sur un cas limite concret : si elle est vraie, qu'est-ce qui "
                      "casse ? Termine sur ce que ça change à ta position."),
        ("obj-concede", "Concède sans détour ce qui est juste dans l'objection, puis dis ce qui reste debout de ta position et pourquoi."),
    ),
    "gap": (
        ("gap-own", "Reconnais le manque en une phrase, puis dis ce que tu y mettrais : le raisonnement lui-même, jamais une "
                    "promesse de post ni de travail futur."),
        ("gap-case", "Prends le manque signalé comme un cas à traiter maintenant : donne le mécanisme ou le test qui le couvre."),
    ),
    "code": (
        ("code-line", "Désigne UNE ligne ou UNE condition précise de leur code ou de leur log : dis ce qu'elle garantit et ce "
                      "qu'elle ne garantit pas."),
        ("code-test", "Propose le test, l'entrée ou l'interruption qui ferait échouer leur extrait, sans le recopier."),
    ),
    "number": (
        ("num-base", "Interroge le chiffre : qu'est-ce qui est compté, sur quelle base, et qu'est-ce qui changerait la conclusion ?"),
        ("num-proof", "Dis ce que ce chiffre prouve et ce qu'il ne prouve pas, en une phrase chacun."),
    ),
    "question": (
        ("q-direct", "Réponds à la question dès la première phrase, sans détour ; puis une seule nuance qui change la réponse "
                     "selon le cas."),
        ("q-cond", "Donne la réponse courte, puis la condition dans laquelle elle devient fausse."),
        ("q-need", "Réponds, puis dis ce que tu aurais besoin de voir pour être plus précis."),
    ),
    "praise": (
        ("pr-fail", "Ne remercie pas et ne reformule pas leur accord : donne un cas où leur idée, appliquée telle quelle, échoue."),
        ("pr-next", "Prolonge leur idée d'un cran : la conséquence qu'ils n'ont pas tirée."),
        ("pr-edge", "Cherche la limite de l'accord : la condition sous laquelle vous ne seriez plus d'accord."),
    ),
    "long": (
        ("long-one", "Choisis UN seul point de leur texte, le plus fragile ou le plus riche, et développe-le à fond ; laisse le "
                     "reste sans le résumer."),
        ("long-neighbor", "Rapproche leur texte d'un mécanisme voisin qu'ils n'ont pas cité, et dis ce que ce rapprochement change."),
    ),
    "short": (
        ("short-one", "Une idée, une phrase tranchée, éventuellement une seconde."),
        ("short-miss", "Pose la question précise qui manque à leur remarque, et rien d'autre."),
        ("short-tiny", "Donne un exemple minuscule et concret qui éclaire leur remarque."),
    ),
    "other": (
        ("oth-raw", "Réponse brute : dense, sans amorti, un seul point précis en quelques lignes."),
        ("oth-unfold", "Déroule l'idée en un seul paragraphe, du point exact où leur propos touche une question plus profonde."),
        ("oth-shift", "Déplace leur idée vers un cas voisin qu'ils n'ont pas envisagé et dis ce que ce déplacement change."),
        ("oth-test", "Propose le test le plus simple qui trancherait entre leur idée et la tienne."),
    ),
}

MOVE_KIND = {move_id: kind for kind, moves in MOVES.items() for move_id, _text in moves}

EVIDENCE_NOTE = (
    "Ce commentaire te demande une preuve ou met tes affirmations en doute. Réponds d'abord à cette demande : donne ce que les "
    "faits ci-dessus soutiennent réellement, en nommant leur origine avec des mots (jamais de lien) ; pour tout ce que tu ne peux "
    "pas appuyer, dis-le simplement et retire ou nuance l'affirmation. N'ajoute aucun chiffre, aucune citation ni aucune source "
    "absents de ces faits. Ne promets aucun travail futur : fais-le maintenant ou reconnais que tu ne peux pas."
)
NO_SOURCE_NOTE = (
    "Ce commentaire te demande une preuve et aucune source n'a pu être récupérée à l'instant : dis-le franchement, retire ou "
    "nuance l'affirmation contestée, et dis ce que tu peux soutenir par le raisonnement seul (un mécanisme, un cas limite, un "
    "test que l'autre peut faire). Ne promets aucun travail futur et n'invente aucun chiffre."
)
CRAFT_NOTE = (
    "Va droit au point précis, sans recopier ni résumer ce que l'autre vient de dire. Ne conclus pas par une phrase de "
    "synthèse (« ainsi », « donc en résumé », « thus », « so »). Une question n'est permise que si elle vise une affirmation "
    "précise de ton interlocuteur. Nomme le point exact auquel tu réponds : jamais « ce lien » ou « cela » sans référent. "
    "Ne reprends aucune phrase de ton interlocuteur ni de tes réponses précédentes, même à peine reformulée. "
    "Adresse-toi à lui directement (« tu », « you ») : jamais « the commenter », « the author » ni « l'auteur du commentaire »."
)
OWN_POST_NOTE = (
    "Ce commentaire est sous TON propre post : réponds toujours, y compris à une critique ou à un doute. Si la critique est "
    "juste, reconnais-le et dis précisément ce qui tient encore, sans rien inventer. Réponds SKIP seulement si le commentaire "
    "est du bruit sans contenu."
)
FOREIGN_NOTE = "Si tu n'as rien de nouveau à apporter, réponds exactement SKIP."


def _state(meta):
    data = meta.get("dialogue_v1")
    if not isinstance(data, dict):
        data = meta["dialogue_v1"] = {}
    for key in ("moves", "endings"):
        if not isinstance(data.get(key), list):
            data[key] = []
    data["moves"] = [m for m in data["moves"] if isinstance(m, str)][-12:]
    data["endings"] = [m for m in data["endings"] if isinstance(m, str)][-12:]
    if not isinstance(data.get("last_by_kind"), dict):
        data["last_by_kind"] = {}          # dernier mouvement utilisé pour chaque type de commentaire
    return data


def _pick(options, recent, rng, last_same=None):
    """Une option (id, texte) : ni l'une des 4 dernières utilisées, ni la dernière du même type (`last_same`). Sans option
    fraîche : la moins récente, toujours différente de la dernière du même type quand il y a le choix."""
    blocked = set(recent[-MOVE_MEMORY:])
    if last_same:
        blocked.add(last_same)
    fresh = [option for option in options if option[0] not in blocked]
    if fresh:
        return rng.choice(fresh)

    def last_use(option):          # rang de la DERNIÈRE utilisation (-1 : jamais)
        return max((i for i, value in enumerate(recent) if value == option[0]), default=-1)

    others = [option for option in options if option[0] != last_same] or list(options)
    return min(others, key=last_use)


def plan(meta, comment_text, own_post=False, evidence=None, research_found=False, rng=random, recent=None):
    """Consigne de discussion pour UNE réponse (texte à ajouter au prompt, après la consigne de longueur).
    evidence : None = calcul ici ; research_found : des faits sourcés sont déjà dans le prompt.
    Retourne (texte, identifiant du mouvement ou '')."""
    try:
        kind = classify(comment_text)
        if evidence is None:
            evidence = kind == "evidence"
        parts, move_id = [], ""
        if evidence:
            parts.append(EVIDENCE_NOTE if research_found else NO_SOURCE_NOTE)
        else:
            data = _state(meta)
            key = kind if kind in MOVES else "other"
            move = _pick(MOVES[key], data["moves"], rng, last_same=data["last_by_kind"].get(key))
            parts.append("Mouvement de cette réponse : " + move[1])
            move_id = move[0]
        note = variation_note(recent) if recent else ""
        if note:
            parts.append(note)
        parts.append(OWN_POST_NOTE if own_post else FOREIGN_NOTE)
        parts.append(CRAFT_NOTE)
        return " ".join(parts), move_id
    except Exception:
        logger.exception("plan de discussion ignoré")
        return CRAFT_NOTE, ""


def record(meta, move_id):
    """À appeler quand la réponse a été envoyée : le mouvement entre en mémoire."""
    try:
        if move_id:
            data = _state(meta)
            data["moves"] = (data["moves"] + [move_id])[-12:]
            if move_id in MOVE_KIND:
                data["last_by_kind"][MOVE_KIND[move_id]] = move_id
    except Exception:
        logger.exception("record dialogue ignoré")


# --------------------------------------------------------------------------------------------------------------------
# style_hint : entrées et fins variées (remplace la réserve d'origine)
# --------------------------------------------------------------------------------------------------------------------

ENDINGS = (
    ("e-here", "Entre par l'endroit exact où leur idée cède, puis déroule pourquoi en un seul paragraphe."),
    ("e-flat", "Termine par une affirmation tranchée, sans question."),
    ("e-q", "Pose une seule question précise et testable qui fait s'effondrer leur argument de lui-même, sans la commenter."),
    ("e-case", "Appuie-toi sur un cas hypothétique précis, présenté comme tel, et termine dessus."),
    ("e-other", "Prends une comparaison avec un autre domaine que tu n'as pas encore utilisée ici, puis reviens au problème."),
    ("e-log", "Si une séquence qui échoue se montre mieux en 3 à 6 lignes de log (entre ```), montre-la, puis conclus en une phrase."),
    ("e-count", "Appuie-toi sur un petit calcul ou un ordre de grandeur, présenté comme hypothétique, et dis ce qu'il montre."),
    ("e-cond", "Dis dans quelle condition exacte ce que tu avances devient faux."),
    ("e-thumb", "Donne une règle pratique en une phrase, puis le cas où elle ne tient pas."),
    ("e-first", "Commence par la conséquence, puis remonte à la cause."),
    ("e-short", "Sois bref : deux ou trois phrases nettes, pas plus."),
    ("e-test", "Termine par le test que l'autre pourrait lancer lui-même pour te donner tort."),
    ("e-wrong", "Dis ce qui, dans ton propre raisonnement, est le point le plus fragile, puis défends-le ou abandonne-le."),
    ("e-name", "Donne un nom précis à ce qui se passe, puis montre un cas voisin qui lui ressemble sans être le même."),
)
STYLE_TAIL = " Écris en paragraphes, sans puces, sans gras, sans étiquette, et invente tes propres tournures."


def style_hint(meta, rng=random):
    """Consigne de style pour une réponse : une des 14 entrées ou fins, jamais l'une des 4 dernières."""
    try:
        data = _state(meta)
        choice = _pick(ENDINGS, data["endings"], rng, last_same=(data["endings"][-1] if data["endings"] else None))
        data["endings"] = (data["endings"] + [choice[0]])[-12:]
        return choice[1] + STYLE_TAIL
    except Exception:
        logger.exception("style_hint ignoré")
        return "Termine par une affirmation tranchée, sans question." + STYLE_TAIL


# --------------------------------------------------------------------------------------------------------------------
# Anti-recopie
# --------------------------------------------------------------------------------------------------------------------

def _words(text):
    return re.findall(r"\w+", str(text or "").lower())


def _ngrams(words, size=RECYCLE_NGRAM):
    return {" ".join(words[i:i + size]) for i in range(len(words) - size + 1)}


def drop_recycled(text, context_texts, recent_outputs, last=12):
    """Retire de la réponse les phrases qui recopient l'interlocuteur, le fil ou l'un de mes `last` derniers textes (7 mots
    de suite identiques). Les blocs de code ne sont jamais touchés. Retourne (texte, nombre de phrases retirées) ; le texte
    est None s'il reste moins de MIN_KEPT_CHARS caractères : il n'y avait rien de nouveau à dire."""
    try:
        banned = set()
        for previous in list(recent_outputs)[-last:]:
            banned |= _ngrams(_words(previous))
        for other in context_texts or []:
            banned |= _ngrams(_words(other))
        if not banned or not text:
            return text, 0
        dropped, out = 0, []
        for chunk in FENCE_SPLIT.split(str(text)):
            if chunk.startswith("```"):
                out.append(chunk)
                continue
            rebuilt = []
            for part in re.split(r"(\n\s*\n)", chunk):
                if not part.strip() or re.fullmatch(r"\n\s*\n", part):
                    rebuilt.append(part)
                    continue
                kept = []
                for sentence in re.split(r"(?<=[.!?…؟。！？])\s+", part.strip()):
                    if _ngrams(_words(sentence)) & banned:
                        dropped += 1
                    else:
                        kept.append(sentence)
                rebuilt.append(" ".join(kept))
            out.append("".join(rebuilt))
        if not dropped:
            return text, 0
        result = re.sub(r"\n\s*\n(?:\s*\n)+", "\n\n", "".join(out)).strip()
        return (result if len(re.sub(r"```.*?```", "", result, flags=re.S).strip()) >= MIN_KEPT_CHARS else None), dropped
    except Exception:
        logger.exception("drop_recycled ignoré")
        return text, 0


# --------------------------------------------------------------------------------------------------------------------
# Variation (1.1.0) : ce que le garde de répétition de dakarmind_plus ne voit pas
# --------------------------------------------------------------------------------------------------------------------
# dakarmind_plus compte les formules de CONTENU (4 mots dont 3 mots pleins). Il ne voit ni les mots de liaison qui ouvrent
# les phrases (« That said, », « Cela dit, »), ni le premier mot, ni le rythme des phrases. Ces trois signaux sont lus dans
# mes derniers textes (`recent`, fournis par main.py) et deviennent une consigne courte au modèle : jamais un rejet de brouillon.
# Sans espaces entre les mots (chinois, japonais, thaï) il n'y a pas de signal : ces phrases sont ignorées.

VARIATION_TEXTS = 8            # textes récents lus
VARIATION_MIN_TEXTS = 3        # sous 3 textes : aucun signal
OPENER_MIN_TEXTS = 3           # une ouverture de phrase présente dans 3 textes différents est un tic
OPENER_MAX_NAMED = 2           # au plus 2 ouvertures nommées dans la consigne
RHYTHM_MIN_SENTENCES = 4       # sous 4 phrases le rythme ne se mesure pas
RHYTHM_MAX_CV = 0.30           # écart-type / moyenne des longueurs de phrases : sous ce seuil, phrases de même longueur
MAX_TOKEN = 20                 # un « mot » plus long n'est pas un mot (écriture sans espaces)
NO_SPACE_RE = re.compile(r"[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")     # thaï, japonais, chinois : pas d'espaces entre les mots, aucun signal
LEAD_IN_RE = re.compile(r"\s*([^\s,，،;:.!?]+(?:\s+[^\s,，،;:.!?]+){0,2})\s*[,，،]")     # 1 à 3 mots suivis d'une virgule


def _shape(text):
    """(premier mot, ouvertures de phrases (mot de liaison avant la virgule, sinon 2 premiers mots), coefficient de variation des longueurs de phrases ou None)."""
    prose = "".join(chunk for chunk in FENCE_SPLIT.split(str(text or "")) if not chunk.startswith("```"))
    prose = re.split(r"\n\s*\nSources:", prose)[0]          # le bloc « Sources » écrit par le code n'est pas ma voix
    sentences = [s for s in re.split(r"(?<=[.!?…؟。！？])\s+|\n+", prose) if s.strip()]
    parsed = [(s, tokens) for s, tokens in ((s, _words(s)) for s in sentences) if tokens and not any(NO_SPACE_RE.search(w) for w in tokens)]
    token_lists = [tokens for _, tokens in parsed]
    first = token_lists[0][0] if token_lists and len(token_lists[0][0]) <= MAX_TOKEN else ""
    openers = set()
    for sentence, tokens in parsed:
        lead = LEAD_IN_RE.match(sentence)                       # « However, » « That said, » « En revanche, » : mot de liaison
        words = _words(lead.group(1)) if lead else (tokens[:2] if len(tokens) >= 4 else [])
        if words and all(len(w) <= MAX_TOKEN for w in words):
            openers.add(" ".join(words))
    lengths = [len(tokens) for tokens in token_lists]
    cv = None
    if len(lengths) >= RHYTHM_MIN_SENTENCES:
        mean = sum(lengths) / len(lengths)
        if mean:
            cv = math.sqrt(sum((n - mean) ** 2 for n in lengths) / len(lengths)) / mean
    return first, openers, cv


def variation_note(recent):
    """Consigne de variation d'après mes derniers textes (liste de textes, du plus ancien au plus récent), ou '' s'il n'y a
    rien à dire. Trois signaux : le même premier mot dans 2 des 3 derniers textes ; une ouverture de phrase
    présente dans au moins 3 des 8 derniers textes ; des phrases de même longueur dans les 2 derniers textes mesurables."""
    try:
        texts = [t for t in (list(recent)[-VARIATION_TEXTS:] if isinstance(recent, (list, tuple)) else []) if isinstance(t, str) and t.strip()]
        if len(texts) < VARIATION_MIN_TEXTS:
            return ""
        shapes = [_shape(t) for t in texts]
        parts = []
        firsts = [s[0] for s in shapes[-3:] if s[0]]
        repeated = [w for w in dict.fromkeys(firsts) if firsts.count(w) >= 2]
        if repeated:
            parts.append(f"Ne commence pas par « {repeated[0]} » : c'est déjà le premier mot de tes derniers messages.")
        counts = Counter(opener for s in shapes for opener in s[1])        # un ensemble par texte : chaque texte compte une fois
        tics = [o for o, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if n >= OPENER_MIN_TEXTS][:OPENER_MAX_NAMED]
        if tics:
            parts.append("N'ouvre aucune phrase par " + " ni par ".join(f"« {o} »" for o in tics)
                         + " : tu l'as déjà fait dans plusieurs de tes derniers messages.")
        cvs = [s[2] for s in shapes if s[2] is not None][-2:]
        if len(cvs) == 2 and all(c < RHYTHM_MAX_CV for c in cvs):
            parts.append("Tes dernières réponses ont des phrases de même longueur : place une phrase de moins de six mots "
                         "à côté d'une phrase longue.")
        return " ".join(parts)
    except Exception:
        logger.exception("variation_note ignorée")
        return ""
