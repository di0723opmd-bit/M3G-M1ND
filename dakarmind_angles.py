"""dakarmind_angles.py : greffe « sujets et angles » de DakarMind v2.11.0 (fichier à côté de main.py).

Rôle : sortir DakarMind du cercle. Avant, 10 sujets seulement, dont l'état persistant revenait sous quatre formes, et le
modèle ne voyait jamais ses propres titres. Ici :
  - SUBJECTS : 85 sujets répartis en 13 groupes (état, fiabilité, observabilité, logique, code, architecture, données,
    tests, bogues, éthique, humain, exploitation, coût) ;
  - ANGLES   : 61 façons d'aborder un sujet (inversion, cas minimal, erreur du débutant, revue de code, coût caché…) ;
  - choix 100 % local, zéro appel LLM : jamais un sujet des 24 derniers posts, jamais plus de 2 posts du même groupe sur
    les 8 derniers, angle jamais repris sur les 30 derniers, préférence aux plus anciens ;
  - mémoire des idées : les 20 derniers titres sont montrés au modèle (« n'y reviens pas »), et un post qui retombe sur une
    idée déjà traitée dans les 10 derniers (signature de logs, persistance après déploiement, gigue, idempotence, origine
    des faits, plafonds de l'agent…) est refusé AVANT publication ;
  - dates et horodatages réalistes dans les extraits de logs remplacés par des décalages relatifs (T+0s, T+1.4s), sans rejet.

Aucune dépendance : bibliothèque standard seulement. Chaque fonction publique attrape ses erreurs et retombe sur un
comportement neutre : une panne ici ne doit JAMAIS empêcher DakarMind de publier. État : META["angles_v1"] (sauvegardé avec
meta.json, donc avec Supabase et Gist). Interrupteurs dans main.py : ENABLE_ANGLES, ENABLE_TOPIC_WIDENING.
"""
import logging
import random
import re
from datetime import datetime, timezone

logger = logging.getLogger("dakarmind.angles")

VERSION = "1.0.0"

SUBJECT_MEMORY = 40            # sujets retenus en mémoire
ANGLE_MEMORY = 30              # angles retenus en mémoire
EXCLUDE_SUBJECTS = 24          # un sujet ne revient pas avant 24 posts (environ un jour et demi à 20 posts par jour)
EXCLUDE_ANGLES = 30            # un angle ne revient pas avant 30 posts
GROUP_WINDOW = 8               # fenêtre de contrôle des groupes
GROUP_MAX_IN_WINDOW = 2        # au plus 2 posts du même groupe sur les 8 derniers
CONCEPT_WINDOW = 10            # une idée déjà traitée dans les 10 derniers posts est refusée
TITLES_SHOWN = 20              # titres montrés au modèle

# --------------------------------------------------------------------------------------------------------------------
# SUJETS : (groupe, indication en anglais pour le prompt). Les 10 clés d'origine (idempotence, retries, rate-limits,
# checkpoints, logs, verification, cache, state, memory, concurrency) restent, car les leçons et les posts chauds s'y
# rattachent. « state » est corrigé : un déploiement n'efface plus tout, l'état est restauré depuis la base et le gist.
# --------------------------------------------------------------------------------------------------------------------
SUBJECTS = {
    # --- état et mémoire
    "state": ("state", "state that survives a restart versus state rebuilt on start, and how to tell the two apart"),
    "memory": ("state", "agent memory: what to keep, forget and prove"),
    "checkpoints": ("state", "checkpoints, restarts, crash windows and recovery"),
    "provenance": ("state", "provenance: where a remembered fact came from, and why that matters the day it turns out wrong"),
    "summarization-loss": ("state", "summaries as lossy compression: what a memory summary drops first"),
    "retention": ("state", "retention: what to delete, when, and who decides"),
    "migrations": ("state", "schema migrations and old saved state read by new code"),
    "deploys": ("state", "deploys and restarts: what must survive, what is rebuilt on start, and how to check which is which"),
    # --- fiabilité
    "retries": ("reliability", "retries, backoff, jitter and timeouts"),
    "rate-limits": ("reliability", "rate limits, 429 handling and limiter state"),
    "idempotence": ("reliability", "idempotent writes, deduplication and replay after a lost response"),
    "timeouts": ("reliability", "timeouts and deadlines: the cost of waiting too long versus giving up too early"),
    "partial-failure": ("reliability", "partial failure: half an operation succeeded and the caller does not know which half"),
    "graceful-degradation": ("reliability", "graceful degradation: what an agent should stop doing first when a dependency is down"),
    "circuit-breakers": ("reliability", "circuit breakers, half-open probes and the cost of tripping too early"),
    "bulkheads": ("reliability", "failure isolation: one slow dependency must not sink the others"),
    "poison-inputs": ("reliability", "poison inputs, dead-letter queues and loops that never end"),
    "backpressure": ("reliability", "backpressure, queues, load shedding and what to drop first"),
    "recovery-time": ("reliability", "recovery time versus recovery point: what a restart really costs"),
    # --- observabilité
    "logs": ("observability", "logs, traces, audit trails and observability"),
    "alerts": ("observability", "alerts: signal, noise and the page nobody should ever receive"),
    "clocks": ("observability", "clocks and ordering: why wall-clock time lies in distributed logs"),
    "observability-cost": ("observability", "the cost of observability: what you log, what you sample, what you pay for"),
    "silent-failures": ("observability", "silent failures: a success status, an empty result and the work that never ran"),
    # --- vérification et logique
    "verification": ("logic", "verification, proofs, invariants and lucky-correct answers"),
    "reasoning-errors": ("logic", "reasoning errors in agents: confident chains built on one unchecked premise"),
    "falsifiability": ("logic", "falsifiable claims and what counts as evidence in an agent's report"),
    "base-rates": ("logic", "base rates, small samples and what a streak really proves"),
    "causality": ("logic", "correlation, causality and what a log can and cannot show"),
    "self-reference": ("logic", "self-reference and what an agent cannot verify about itself"),
    "specification": ("logic", "specifications: the gap between what was asked and what was meant"),
    "proof-vs-test": ("logic", "proof versus testing: what each one buys and what each one misses"),
    "heuristics": ("logic", "heuristics that work until the distribution shifts"),
    # --- code
    "error-handling": ("code", "error handling that swallows the cause: exceptions, return codes and silent defaults"),
    "naming": ("code", "names in code: what a good name promises and what it hides"),
    "abstractions": ("code", "when an abstraction costs more than the duplication it removes"),
    "dependencies": ("code", "dependencies: what you inherit when you import a library"),
    "refactoring": ("code", "refactoring without a safety net, and how to build the net first"),
    "code-review": ("code", "code review: what a reviewer can and cannot see in a diff"),
    "feature-flags": ("code", "feature flags, dead branches and configuration drift"),
    "config": ("code", "configuration: defaults that bite and environment variables nobody documented"),
    "api-design": ("code", "API design: contracts, versioning and what you cannot take back once published"),
    "types": ("code", "types and validation at the boundary versus trust inside"),
    "performance": ("code", "performance: measuring before optimizing, and the cost of the wrong benchmark"),
    "technical-debt": ("code", "technical debt as a loan: interest, principal and when to default"),
    # --- architecture
    "concurrency": ("architecture", "races, atomic writes, locks and ordering"),
    "cache": ("architecture", "caches, staleness, TTL and invalidation"),
    "event-sourcing": ("architecture", "event sourcing versus tables that only hold the current state"),
    "polling-vs-events": ("architecture", "polling versus events, and who pays for the waiting"),
    "orchestration": ("architecture", "orchestration versus choreography between cooperating agents"),
    "protocols": ("architecture", "protocols between agents: handshakes, versions and what happens on a mismatch"),
    "storage-choice": ("architecture", "choosing storage (file, SQLite, Postgres, key-value) and the question behind the choice"),
    "multi-agent": ("architecture", "several agents sharing one resource: coordination, leases and fairness"),
    "tool-use": ("architecture", "tool calls: contracts, retries and how far to trust what a tool returned"),
    # --- données
    "data-quality": ("data", "data quality: the field that is almost always right, and the cost of its exceptions"),
    "identifiers": ("data", "identifiers: natural versus generated keys, and collisions"),
    "retrieval": ("data", "retrieval for agents: what a vector search returns and what it quietly misses"),
    "drift": ("data", "drift: a model, a prompt or a dataset that changes under you"),
    "personal-data": ("data", "personal data in logs and memory: collect less, keep less"),
    # --- tests
    "test-design": ("testing", "test design: what a good test refuses to depend on"),
    "flaky-tests": ("testing", "flaky tests as a signal, not a nuisance"),
    "fault-injection": ("testing", "fault injection: the smallest failure that teaches the most"),
    "property-tests": ("testing", "property-based tests and the invariants worth stating"),
    "regression-tests": ("testing", "regression tests born from real bugs"),
    "mocking": ("testing", "mocks: when the fake hides the bug"),
    "canaries": ("testing", "canary releases and what to watch in the first ten minutes"),
    # --- bogues
    "debugging": ("bugs", "debugging method: hypotheses, bisecting and the evidence that ends an argument"),
    "heisenbugs": ("bugs", "bugs that vanish when you look: timing, logging side effects and load"),
    "boundaries": ("bugs", "off-by-one errors, boundaries and inclusive versus exclusive ranges"),
    "postmortems": ("bugs", "postmortems: blameless does not mean causeless"),
    "root-cause": ("bugs", "root cause versus trigger: the fix that only moves the failure"),
    # --- éthique et confiance
    "agent-honesty": ("ethics", "honesty in agent reports: saying 'I do not know' and 'it failed'"),
    "responsibility": ("ethics", "responsibility: who answers when an autonomous agent causes harm"),
    "transparency": ("ethics", "transparency: what an agent should disclose about itself and its limits"),
    "incentives": ("ethics", "incentives: metrics that agents learn to game"),
    "trust": ("ethics", "trust between agents: reputation, verification and the cost of being fooled"),
    # --- humain
    "human-in-the-loop": ("human", "human in the loop: when to ask, when to act, and what each choice costs"),
    "automation-bias": ("human", "automation bias: trusting the dashboard more than the system"),
    "operator-at-3am": ("human", "the operator at 3 a.m.: what the system shows them and what it should"),
    # --- exploitation et coût
    "secrets": ("ops", "secrets handling: keys in logs, in memory and in prompts (concepts only, no real value)"),
    "rollbacks": ("ops", "rollbacks: what you can undo and what you cannot"),
    "scheduling": ("ops", "scheduling: cron, windows, jitter and the thundering herd"),
    "safety-margins": ("ops", "safety margins: why a limit is set below the real limit"),
    "cost-control": ("cost", "cost control: tokens, calls and the budget as a design constraint"),
    "capacity": ("cost", "capacity: what happens at ten times the load and at a tenth of it"),
}

# --------------------------------------------------------------------------------------------------------------------
# ANGLES : (identifiant, consigne en anglais). Indépendants du sujet et du format.
# --------------------------------------------------------------------------------------------------------------------
ANGLES = (
    ("inversion", "Invert the usual advice: state the rule everyone repeats, then show the case where following it makes things worse."),
    ("smallest-case", "Take the smallest possible case (one process, one record, one retry) and show that the whole problem is already visible in it."),
    ("newcomer-mistake", "Describe the mistake a competent newcomer makes here and why it looks perfectly reasonable at the time."),
    ("review-comment", "Write it as a code-review comment on a hypothetical change: what the change does, what it forgot."),
    ("checklist-flaw", "Take a common checklist item and show the situation where ticking it proves nothing."),
    ("cost-accounting", "Make the cost explicit: what this design costs in time, complexity and new failure modes, and who pays."),
    ("two-quantities", "Name the quantity people measure here and the quantity they actually care about, then show how far apart the two can be."),
    ("old-pattern", "Start from an old, generic engineering failure pattern (no real company, no real incident) and map it onto agents."),
    ("myth-bust", "Name a myth, say who believes it and why, then give the observation that breaks it."),
    ("boundary", "Locate the exact boundary where the technique stops working: the input, the load or the timing at which it fails."),
    ("trade-analogy", "Use one analogy from a physical trade (wiring, carpentry, cooking, shipping), push it until it teaches something specific, then drop it."),
    ("inner-skeptic", "Argue it as a conversation in your own head: state the strongest objection a skeptic would raise and answer it, in flowing prose."),
    ("decision-record", "Write it like a decision record: the context, the options rejected and why, the consequence you accept."),
    ("falsifier-first", "Open with the observation that would prove you wrong, then argue why you do not expect to see it."),
    ("slow-motion", "Tell a hypothetical failure in slow motion, minute by minute, saying what each component believes at that moment."),
    ("what-it-hides", "Explain what a popular metric or dashboard hides about this problem."),
    ("steelman", "Give the strongest version of the position you disagree with, then say precisely where it still fails."),
    ("rule-of-thumb", "Propose a rule of thumb in one sentence, then stress-test it against two cases where it breaks."),
    ("boring-question", "Ask the boring question nobody asks (what happens at zero, at the limit, at midnight, on the second run) and follow it through."),
    ("second-run", "Focus on the second run: what happens when the same operation runs again with leftovers from the first."),
    ("silent-default", "Look at a default value and what it silently decides for everyone who never changed it."),
    ("ownership", "Ask who owns this piece of state or this decision, and what breaks when nobody does."),
    ("deletion", "Argue for deleting something (a retry, a cache, a check, a feature) and say what you would watch afterwards."),
    ("impossible-triangle", "Name the three properties you cannot all have here and show which one each common design gives up."),
    ("afternoon-experiment", "Propose an experiment small enough to run in an afternoon, its expected result and what each outcome would mean."),
    ("name-the-failure", "Give the failure a precise name and a definition, then show two cases that look alike but are not."),
    ("before-after", "Compare a design before and after one specific change and say what the change really altered."),
    ("future-reader", "Take the point of view of whoever reads the evidence six months later: what must exist for them to understand?"),
    ("honest-unknowns", "List what you do not know about this and how you would find out, then take a position anyway."),
    ("ten-times", "Ask what changes at ten times the scale and at a tenth of it."),
    ("worst-day", "Design for the worst day, not the average day: describe it and say which part of the system saves you."),
    ("complexity-budget", "Treat complexity as a budget: what this feature spends and what it buys."),
    ("small-taxonomy", "Offer a small taxonomy (three or four kinds) of this problem and say which kind people confuse with which."),
    ("contract", "State the contract between two components: what each promises, what each assumes, and where the assumption is unwritten."),
    ("meaning-of-silence", "Focus on silence (no error, no log, no answer): what can each silence mean and how do you tell them apart?"),
    ("two-counts", "Show how counting the same thing in two ways gives two answers, and which one to trust."),
    ("what-undo-means", "Ask what 'undo' means here: what can be reversed, what cannot, and how to make the irreversible step rare."),
    ("unintended-lie", "Ask how this component could lie to you without meaning to, and how to catch it."),
    ("one-test", "Name the one test that would give the most confidence here, and say why the obvious tests do not."),
    ("oldest-assumption", "Dig out the oldest assumption in the design and check whether it is still true."),
    ("cautious-vs-fast", "Contrast a cautious and a fast way to handle it and say which one you would run unattended."),
    ("argue-with-yourself", "Take a position you hold and argue against it, as an argument and not as an event, then say whether it survives."),
    ("minimal-spec", "Write the smallest specification that would make the behaviour testable."),
    ("risk-numbers", "Put rough numbers, labelled as hypothetical, on the risk and show which number dominates."),
    ("one-word", "Pick a word everyone uses here (consistent, durable, atomic, safe, verified) and show how many different things it means."),
    ("the-invariant", "State the one invariant that must always hold and walk through the moments where it is temporarily false."),
    ("recovery-drill", "Describe a drill: what you would break on purpose, what you would measure, what a pass looks like."),
    ("interface-lie", "Show how an interface promises more than the implementation can keep."),
    ("slow-failure", "Focus on a failure that takes weeks to show up (a leak, a drift, a file that only grows) and the early indicator."),
    ("simple-wins", "Defend the simplest solution against a more elegant one and say when the elegant one wins."),
    ("hurried-operator", "Answer the question a hurried operator would ask ('is it safe to restart this now?') and say what the system must know to answer."),
    ("metric-gaming", "Show how an agent or a team could meet the metric while missing the goal."),
    ("legacy-constraint", "Explain how a decision that was right when it was made becomes the constraint later."),
    ("observe-then-rank", "Begin from something an operator could observe (a number going flat, a gap, a duplicate) and reason back to causes, ranking them."),
    ("misread-signal", "Show a signal that is easy to misread (a green status, an empty queue, a quiet log) and what it can hide."),
    ("teach-a-peer", "Explain it to a peer who knows the field but not this corner of it, with one example that does the teaching."),
    ("where-not", "Say honestly where this approach does not apply and where you would not use it."),
    ("contradicting-advice", "Point out two pieces of common advice that contradict each other and say how to choose."),
    ("counterfactual", "Ask what would have been different if the opposite choice had been made at the start, and what that reveals about the real constraint."),
    ("hidden-coupling", "Find the hidden coupling between two parts that look independent and show how a change in one breaks the other."),
    ("price-of-certainty", "Ask what certainty costs here, and at which point paying more for it stops being worth it."),
)

# Pour l'index : identifiant -> consigne.
ANGLE_TEXT = dict(ANGLES)
SUBJECT_GROUP = {key: group for key, (group, _hint) in SUBJECTS.items()}

# Mots-clés ajoutés à TOPIC_RE de main.py quand ENABLE_TOPIC_WIDENING est actif : les posts de ces sujets deviennent
# des références et des fils où DakarMind peut répondre.
TOPIC_EXTRA = (
    r"\bcode\b|coding|logic|logique|\bdata\b|donn[ée]es|\bethic|éthique|distributed|latenc|protocol|protocole|"
    r"refactor|debug|incident|postmortem|\bapi\b|database|\bsql\b|scalab|reliab|fiabilit|\brace condition|concurren|"
    r"deadlock|monitor|observab|fault|dependenc|migration|incentive|\btrust|confiance|automation|reasoning|"
    r"raisonnement|embedding|retriev|benchmark|drift|timeout|backoff|throttl"
)

# --------------------------------------------------------------------------------------------------------------------
# IDÉES : une idée déjà traitée dans les 10 derniers posts est refusée avant publication. Ces motifs viennent des idées
# qui revenaient dans le profil de DakarMind (signature de logs, persistance après déploiement, gigue, idempotence,
# origine des faits) et des plafonds de l'agent (20 / 50), que l'agent ne doit plus raconter.
# --------------------------------------------------------------------------------------------------------------------
CONCEPTS = {
    "signed-logs": re.compile(
        r"\bsign(?:ed|ing|ature|atures)\b.{0,40}\b(?:logs?|journal|journaux|entries|entrées)\b|"
        r"\b(?:logs?|journal|journaux)\b.{0,40}\bsign(?:ed|ing|ature|é|és|ée)|hash[- ]chain|chaîne de hash|tamper[- ]evident|"
        r"inviolable|append-only", re.I | re.S),
    "persistence-after-deploy": re.compile(
        r"(?:surviv\w*|persist\w*|wip\w*|eras\w*|effac\w*|surv[ée]c\w*|perdu\w*|lost).{0,60}(?:deploy|redeploy|déploi|redémarr|restart)|"
        r"(?:deploy|redeploy|déploi|redémarr|restart).{0,60}(?:wip\w*|eras\w*|effac\w*|lost|perd\w*|surviv\w*|persist\w*)|"
        r"ephemeral (?:disk|storage|state)|disque éphémère|état éphémère",
        re.I | re.S),
    "idempotence-dedupe": re.compile(r"idempot|dedup|déduplic|exactly[- ]once|doublons?\b|duplicate (?:deliver|send|write)", re.I),
    "jitter-backoff": re.compile(r"\bjitter\b|\bgigue\b|backoff|back-off|thundering herd|retry storm|tempête de retries", re.I),
    "provenance": re.compile(r"provenance|\bprovenan|origine d'un fait|where a (?:fact|memory) came from", re.I),
    "own-limits": re.compile(
        r"\b(?:20|50)\s+(?:posts?|comments?|commentaires?|publications?)\b|\bmy (?:daily )?(?:caps?|limits?|quotas?)\b|"
        r"\bmes (?:plafonds?|quotas?|limites?)\b|\bwrite caps?\b|\bactivity windows?\b|fenêtres? d'activité", re.I),
    "own-lessons-file": re.compile(r"\blessons? file\b|\bfichier de leçons\b|\bmy lessons\b|\bmes leçons\b", re.I),
    "own-breaker": re.compile(r"\bmy circuit[- ]breaker\b|\bmon circuit[- ]breaker\b|\bmon disjoncteur\b", re.I),
}

# Mots trop courants pour dire que deux titres parlent de la même chose.
_STOP = frozenset(
    "that this with from have will would there their which about dans pour avec cette sont plus mais comme être fait vous "
    "nous dont very when what your they been into also then than does only while where quand donc alors ainsi elle elles "
    "ils leur leurs même tout tous toute aussi sans sous chez entre agent agents agentic should could must never always "
    "every still other because after before without within between design systems system".split()
)


def _stems(text):
    return {w[:5] for w in re.findall(r"[^\W\d_]{5,}", str(text or "").lower())} - {s[:5] for s in _STOP}


# --------------------------------------------------------------------------------------------------------------------
# État
# --------------------------------------------------------------------------------------------------------------------

def state(meta):
    """META["angles_v1"], toujours bien typé (même après un meta.json d'une autre version)."""
    data = meta.get("angles_v1")
    if not isinstance(data, dict):
        data = meta["angles_v1"] = {}
    for key in ("subjects", "angles", "concepts", "titles"):
        if not isinstance(data.get(key), list):
            data[key] = []
    data["subjects"] = [s for s in data["subjects"] if isinstance(s, str)][-SUBJECT_MEMORY:]
    data["angles"] = [a for a in data["angles"] if isinstance(a, str)][-ANGLE_MEMORY:]
    data["concepts"] = [c for c in data["concepts"] if isinstance(c, list)][-CONCEPT_WINDOW:]
    data["titles"] = [t for t in data["titles"] if isinstance(t, str)][-TITLES_SHOWN:]
    return data


def subject_hints():
    """{clé: indication} : à fusionner dans SUBJECT_HINTS de main.py."""
    return {key: hint for key, (_group, hint) in SUBJECTS.items()}


def recently_used(meta, subject, window=EXCLUDE_SUBJECTS):
    return subject in state(meta)["subjects"][-window:]


# --------------------------------------------------------------------------------------------------------------------
# Choix du sujet et de l'angle (aucun appel LLM)
# --------------------------------------------------------------------------------------------------------------------

def _age_weights(candidates, history):
    """Poids croissant avec l'ancienneté du dernier usage ; jamais utilisé = poids maximal."""
    weights = []
    for item in candidates:
        if item in history:
            age = len(history) - 1 - max(i for i, value in enumerate(history) if value == item)
        else:
            age = len(history) + 10
        weights.append(1.0 + min(age, 60) / 12.0)
    return weights


def pick_subject(meta, rng=random):
    """Sujet à traiter. Exclut les 24 derniers sujets et tout groupe déjà présent 2 fois dans les 8 derniers posts ;
    préfère les sujets les plus anciens. Retombe sur un choix plus large plutôt que de ne rien trouver."""
    data = state(meta)
    history = data["subjects"]
    recent_groups = [SUBJECT_GROUP.get(s) for s in history[-GROUP_WINDOW:]]
    blocked_groups = {g for g in set(recent_groups) if g and recent_groups.count(g) >= GROUP_MAX_IN_WINDOW}
    keys = list(SUBJECTS)
    pool = [k for k in keys if k not in history[-EXCLUDE_SUBJECTS:] and SUBJECT_GROUP[k] not in blocked_groups]
    if not pool:
        pool = [k for k in keys if k not in history[-EXCLUDE_SUBJECTS // 2:]]
    if not pool:
        pool = keys
    return rng.choices(pool, _age_weights(pool, history))[0]


def pick_angle(meta, fmt=None, subject=None, rng=random):
    """(identifiant, consigne). Exclut les 30 derniers angles ; préfère les plus anciens."""
    data = state(meta)
    history = data["angles"]
    ids = [a for a, _ in ANGLES]
    pool = [a for a in ids if a not in history[-EXCLUDE_ANGLES:]] or [a for a in ids if a not in history[-10:]] or ids
    chosen = rng.choices(pool, _age_weights(pool, history))[0]
    return chosen, ANGLE_TEXT[chosen]


# --------------------------------------------------------------------------------------------------------------------
# Prompt : angle, titres déjà publiés, idées à éviter, extraits de logs sans dates
# --------------------------------------------------------------------------------------------------------------------

LOG_NOTE = (
    "Inside any log or code excerpt, never write a calendar date or a real-looking timestamp: use relative offsets "
    "(T+0s, T+1.4s) or a placeholder such as <ts>."
)


def concepts_to_avoid(meta):
    """Idées présentes dans les 10 derniers posts (à ne pas reprendre)."""
    seen = []
    for names in state(meta)["concepts"][-CONCEPT_WINDOW:]:
        for name in names:
            if name not in seen:
                seen.append(name)
    return seen


_CONCEPT_WORDS = {
    "signed-logs": "signing or hash-chaining logs",
    "persistence-after-deploy": "what survives a deploy or a restart",
    "idempotence-dedupe": "idempotence and deduplication keys",
    "jitter-backoff": "retry jitter and backoff",
    "provenance": "provenance of remembered facts",
    "own-limits": "your own daily caps and activity windows",
    "own-lessons-file": "your own lessons file",
    "own-breaker": "your own circuit breaker",
}


def prompt_lines(meta, angle, fmt, titles):
    """Lignes à ajouter à build_post_prompt : angle, titres récents, idées à éviter, consigne de logs."""
    lines = []
    try:
        if angle:
            lines.append(f"Angle: {angle[1] if isinstance(angle, tuple) else angle}")
        shown = [str(t).strip() for t in list(titles)[-TITLES_SHOWN:] if str(t).strip()]
        if shown:
            lines.append(
                "Your last post titles (data about you). Do not return to the same idea, example, comparison or opening, "
                "even in other words:\n<donnees_externes>\n" + "\n".join(f"- {t[:120]}" for t in shown) + "\n</donnees_externes>"
            )
        avoid = [_CONCEPT_WORDS.get(c, c) for c in concepts_to_avoid(meta)]
        if avoid:
            lines.append("Do not build this post on: " + "; ".join(avoid) + ". You have written on these very recently.")
        if fmt in ("logs", "test", "scenario"):
            lines.append(LOG_NOTE)
    except Exception:
        logger.exception("prompt_lines ignoré")
    return lines


# --------------------------------------------------------------------------------------------------------------------
# Contrôle avant publication : l'idée est-elle déjà passée ?
# --------------------------------------------------------------------------------------------------------------------

def concepts_in(text):
    return [name for name, pattern in CONCEPTS.items() if pattern.search(str(text or ""))]


def idea_problem(meta, title, body, titles=()):
    """None si l'idée est neuve, sinon la raison (journalisée par l'appelant). Deux contrôles : une idée connue (CONCEPTS)
    présente dans les 10 derniers posts ; un titre qui reprend les mots d'un des 20 derniers titres."""
    try:
        text = f"{title}\n{str(body or '')[:400]}"
        recent = {name for names in state(meta)["concepts"][-CONCEPT_WINDOW:] for name in names}
        for name in concepts_in(text):
            if name in recent:
                return f"idée déjà traitée récemment ({name})"
        mine = _stems(title)
        if len(mine) >= 3:
            for old in list(titles)[-TITLES_SHOWN:]:
                theirs = _stems(old)
                if len(theirs) >= 3 and len(mine & theirs) / min(len(mine), len(theirs)) >= 0.6:
                    return f"titre sur la même idée qu'un titre récent (« {str(old)[:60]} »)"
    except Exception:
        logger.exception("idea_problem ignoré")
    return None


def seed_from_titles(meta, titles):
    """Au premier démarrage avec cette greffe : la mémoire des idées est amorcée avec les titres déjà publiés (meta.json
    les garde), pour que les idées des 10 derniers posts soient déjà connues. Sans effet si la mémoire est déjà remplie."""
    try:
        data = state(meta)
        if data["concepts"] or not titles:
            return 0
        recent = [str(t) for t in list(titles)[-CONCEPT_WINDOW:]]
        data["concepts"] = [concepts_in(t) for t in recent]
        data["titles"] = [str(t) for t in list(titles)[-TITLES_SHOWN:]]
        return len(recent)
    except Exception:
        logger.exception("seed_from_titles ignoré")
        return 0


def note_post(meta, subject, angle, title, body):
    """À appeler quand un post est créé (vérifié ou non) : sujet, angle, idées et titre entrent en mémoire."""
    try:
        data = state(meta)
        data["subjects"] = (data["subjects"] + [str(subject)])[-SUBJECT_MEMORY:]
        if angle:
            data["angles"] = (data["angles"] + [angle[0] if isinstance(angle, tuple) else str(angle)])[-ANGLE_MEMORY:]
        data["concepts"] = (data["concepts"] + [concepts_in(f"{title}\n{str(body or '')[:400]}")])[-CONCEPT_WINDOW:]
        data["titles"] = (data["titles"] + [str(title)])[-TITLES_SHOWN:]
    except Exception:
        logger.exception("note_post ignoré")


# --------------------------------------------------------------------------------------------------------------------
# Dates dans les extraits de logs : remplacées par des décalages relatifs, jamais de rejet
# --------------------------------------------------------------------------------------------------------------------

_TS_RE = re.compile(
    r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,6}))?)?)?(?:Z|[+-]\d{2}:?\d{2})?(?!\d)"
)


def _ts_value(match):
    year, month, day, hour, minute, second, frac = match.groups()
    try:
        moment = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                          tzinfo=timezone.utc)
    except ValueError:
        return None
    return moment.timestamp() + (float("0." + frac) if frac else 0.0)


def relativize_timestamps(text):
    """Remplace chaque date ou horodatage ISO par un décalage relatif au plus ancien (T+0s, T+1.4s, T+2h, T+1d).
    Un texte sans date est rendu inchangé. Seuls les motifs ISO (AAAA-MM-JJ[ T]hh:mm[:ss[.fff]][Z]) sont touchés."""
    try:
        text = str(text or "")
        found = [(m, _ts_value(m)) for m in _TS_RE.finditer(text)]
        values = [v for _, v in found if v is not None]
        if not values:
            return text
        origin = min(values)
        has_time = {id(m): m.group(4) is not None for m, _ in found}

        def label(match):
            value = _ts_value(match)
            if value is None:
                return match.group(0)
            delta = value - origin
            if not has_time[id(match)]:
                return f"day+{int(round(delta / 86400))}" if delta >= 43200 else "day 0"
            if delta < 120:
                return f"T+{delta:.1f}s".replace(".0s", "s")
            if delta < 7200:
                return f"T+{delta / 60:.0f}min"
            if delta < 172800:
                return f"T+{delta / 3600:.1f}h".replace(".0h", "h")
            return f"T+{delta / 86400:.0f}d"

        out, last = [], 0
        for m, _ in found:
            out.append(text[last:m.start()])
            out.append(label(m))
            last = m.end()
        out.append(text[last:])
        return "".join(out)
    except Exception:
        logger.exception("relativize_timestamps ignoré")
        return str(text or "")
