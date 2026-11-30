"""Moteur d'appariement d'identité (Record Linkage) multi-critères.

Conçu sans dépendance externe (pur Python + pré-filtrage PostgreSQL pg_trgm / index).
Combine :
- Similarité de nom (clé exacte, alias, Jaro-Winkler, Token Sort / Token Set, clé phonétique FR/RDC)
- Règles dures anti-fusion (homonymes même année, écart générationnel > 16 ans, paires rejetées)
- Cohérence de trajectoire scolaire sur l'échelle canonique 0..12 (passage, redoublement, passerelle Primaire → Secondaire)
- Décision en 3 zones :
  * Zone Verte  : rattachement automatique (haute confiance)
  * Zone Grise  : création d'un profil distinct + fiche `IdentityReview` à valider par un éditeur
  * Zone Rouge  : création d'un nouvel élève avec un nouveau matricule
"""
from dataclasses import dataclass, field
from decimal import Decimal

from apps.core.text import name_key, phonetic_key
from .levels import level_label, stream_label

PASS_MARK = Decimal('50')

# Seuils calibrés sur le corpus réel (153 421 résultats, 1939-2025)
AUTO_LINK_NAME_THRESHOLD = 0.92     # Faute de 1 lettre / équivalence phonétique + trajectoire parfaite
REVIEW_THRESHOLD = 0.72             # Plancher d'entrée en Zone Grise (file de révision humaine)
MAX_YEAR_GAP = 16                   # Au-delà de 16 ans d'écart sans trace intermédiaire : veto générationnel
MAX_CAREER_SPAN = 18                # Amplitude maximale plausible Maternelle -> 6e Secondaire


@dataclass(frozen=True)
class GradeSnapshot:
    """Résumé léger d'un résultat existant pour le calcul de trajectoire."""
    year_id: int
    year_start: int | None
    classroom_id: int
    level: int | None
    stream: str = ''
    percentage: Decimal | None = None


@dataclass
class CandidateProfile:
    """Profil en mémoire d'un élève candidat à l'appariement."""
    student_id: int
    full_name: str
    name_key: str
    phonetic_key: str
    alias_keys: set[str] = field(default_factory=set)
    grades: list[GradeSnapshot] = field(default_factory=list)


@dataclass
class CandidateEvaluation:
    """Résultat détaillé de l'évaluation d'un candidat."""
    candidate: CandidateProfile
    name_score: float
    trajectory_bonus: float
    total_score: float
    exact_match: bool
    via_alias: bool
    same_word_count: bool
    consecutive_perfect: bool
    trajectory_impossible: bool
    is_same_grade_update: bool
    veto_reason: str = ''
    signals: dict = field(default_factory=dict)


@dataclass
class LinkDecision:
    """Décision finale du moteur pour une ligne d'import."""
    action: str                     # 'exact' | 'auto_link' | 'review' | 'new'
    student_id: int | None = None
    score: float = 0.0
    via_alias: bool = False
    reason: str = ''
    review_candidates: list[CandidateEvaluation] = field(default_factory=list)


# ── Similarité de chaînes (pur Python) ───────────────────────────

def jaro_similarity(s1: str, s2: str) -> float:
    """Distance de Jaro dans [0.0, 1.0]."""
    if s1 == s2:
        return 1.0
    len1, len2 = len(s1), len(s2)
    if len1 == 0 or len2 == 0:
        return 0.0

    match_distance = max(len1, len2) // 2 - 1
    if match_distance < 0:
        match_distance = 0

    s1_matches = [False] * len1
    s2_matches = [False] * len2
    matches = 0

    for i in range(len1):
        start = max(0, i - match_distance)
        end = min(i + match_distance + 1, len2)
        for j in range(start, end):
            if s2_matches[j] or s1[i] != s2[j]:
                continue
            s1_matches[i] = True
            s2_matches[j] = True
            matches += 1
            break

    if matches == 0:
        return 0.0

    transpositions = 0
    k = 0
    for i in range(len1):
        if not s1_matches[i]:
            continue
        while not s2_matches[k]:
            k += 1
        if s1[i] != s2[k]:
            transpositions += 1
        k += 1

    return (
        matches / len1
        + matches / len2
        + (matches - transpositions / 2) / matches
    ) / 3.0


def jaro_winkler(s1: str, s2: str, prefix_weight: float = 0.1) -> float:
    """Similarité de Jaro-Winkler dans [0.0, 1.0]."""
    jaro = jaro_similarity(s1, s2)
    if jaro < 0.7:
        return jaro
    prefix = 0
    for c1, c2 in zip(s1[:4], s2[:4]):
        if c1 == c2:
            prefix += 1
        else:
            break
    return min(1.0, jaro + prefix * prefix_weight * (1.0 - jaro))


def name_similarity(key_a: str, phon_a: str, key_b: str, phon_b: str) -> tuple[float, dict]:
    """Compare deux noms normalisés (name_key + phonetic_key).

    Retourne `(score, details)` où `score` est dans `[0.0, 1.0]`.
    """
    if not key_a or not key_b:
        return 0.0, {}

    if key_a == key_b:
        return 1.0, {'exact_name': True, 'same_word_count': True, 'phonetic_match': True}

    tokens_a = key_a.split()
    tokens_b = key_b.split()
    same_word_count = len(tokens_a) == len(tokens_b)

    sorted_a = ' '.join(sorted(tokens_a))
    sorted_b = ' '.join(sorted(tokens_b))
    if sorted_a == sorted_b:
        # Mêmes mots exacts dans un ordre différent (ex. KABONGO PAUL ↔ PAUL KABONGO)
        return 0.97, {
            'exact_name': False,
            'reordered_exact': True,
            'same_word_count': True,
            'phonetic_match': True,
        }

    jw_sorted = jaro_winkler(sorted_a, sorted_b)
    jw_direct = jaro_winkler(key_a, key_b)
    base_jw = max(jw_sorted, jw_direct)

    # Token Set : gère l'ajout/oubli d'un 3e nom (ex. MUKENDI JEAN ↔ MUKENDI JEAN PIERRE)
    set_a, set_b = set(tokens_a), set(tokens_b)
    common = set_a & set_b
    min_len = min(len(set_a), len(set_b))
    token_subset = False
    subset_score = 0.0
    if min_len >= 2 and len(common) == min_len:
        # Tous les mots du nom le plus court (>= 2 mots) apparaissent dans le plus long
        token_subset = True
        subset_score = 0.88
    elif min_len == 1 and len(common) == 1:
        # Un seul mot commun (ex. nom de famille seul) : prudence, score modéré
        subset_score = 0.55

    # Clé phonétique
    exact_phonetic = bool(phon_a and phon_b and phon_a == phon_b)
    phon_bonus = 0.0
    if exact_phonetic:
        phon_bonus = 0.06 if same_word_count else 0.03
    elif phon_a and phon_b:
        pa_set, pb_set = set(phon_a.split()), set(phon_b.split())
        if min(len(pa_set), len(pb_set)) >= 2 and len(pa_set & pb_set) == min(len(pa_set), len(pb_set)):
            phon_bonus = 0.03

    score = max(base_jw, subset_score)
    # Si le nombre de mots diffère, on plafonne à 0.91 afin d'exiger une validation humaine
    # (évite de fusionner automatiquement deux frères partageant 2 noms sur 3).
    cap = 0.97 if same_word_count else 0.91
    score = min(cap, score + phon_bonus)

    return round(score, 4), {
        'exact_name': False,
        'same_word_count': same_word_count,
        'jaro_winkler': round(base_jw, 3),
        'token_subset': token_subset,
        'phonetic_match': exact_phonetic,
    }


# ── Évaluation de trajectoire scolaire ───────────────────────────

def evaluate_trajectory(
    grades: list[GradeSnapshot],
    year_start: int | None,
    level: int | None,
    stream: str = '',
) -> tuple[float, bool, bool, str]:
    """Évalue la compatibilité d'un nouveau résultat `(year_start, level, stream)` avec l'historique.

    Retourne `(bonus, consecutive_perfect, impossible, explanation_fr)`.
    """
    if year_start is None or not grades:
        return 0.0, False, False, "Aucun historique comparable"

    dated = [g for g in grades if g.year_start is not None]
    if not dated:
        return 0.0, False, False, "Historique sans année datée"

    # Chercher le résultat le plus proche avant et le plus proche après
    before = [g for g in dated if g.year_start < year_start]
    after = [g for g in dated if g.year_start > year_start]

    neighbors = []
    if before:
        neighbors.append(max(before, key=lambda g: g.year_start))
    if after:
        neighbors.append(min(after, key=lambda g: g.year_start))

    if not neighbors:
        return 0.0, False, False, "Même année"

    if level is None:
        return 0.0, False, False, "Niveau de classe non déterminé"

    best_bonus = 0.0
    consecutive_perfect = False
    explanations = []

    for ref in neighbors:
        if ref.level is None:
            continue
        dy = year_start - ref.year_start
        dl = level - ref.level
        # Normaliser dans le sens chronologique : step_y > 0, step_l = progression de niveau
        if dy > 0:
            step_y, step_l = dy, dl
            y_old, l_old, pct_old = ref.year_start, ref.level, ref.percentage
            y_new, l_new = year_start, level
        else:
            step_y, step_l = -dy, -dl
            y_old, l_old, pct_old = year_start, level, None
            y_new, l_new = ref.year_start, ref.level

        lbl_old = level_label(l_old) or f"Niv. {l_old}"
        lbl_new = level_label(l_new) or f"Niv. {l_new}"

        # Régression de niveau (impossible scolairement) ou saut trop grand (plus de 1 classe sautée)
        if step_l < 0 or step_l > step_y + 1:
            msg = f"Trajectoire incohérente : {lbl_old} ({y_old}) → {lbl_new} ({y_new})"
            return -0.35, False, True, msg

        if step_y == 1:
            if step_l == 1:
                bonus = 0.12
                if pct_old is not None and pct_old >= PASS_MARK:
                    bonus += 0.03
                if stream and ref.stream and stream == ref.stream:
                    bonus += 0.02
                consecutive_perfect = True
                best_bonus = max(best_bonus, bonus)
                explanations.append(f"Passage cohérent : {lbl_old} ({y_old}) → {lbl_new} ({y_new})")
            elif step_l == 0:
                bonus = 0.08
                if pct_old is not None and pct_old < PASS_MARK:
                    bonus += 0.04
                consecutive_perfect = True
                best_bonus = max(best_bonus, bonus)
                explanations.append(f"Redoublement cohérent : {lbl_old} ({y_old} → {y_new})")
            else:
                # step_l == 2 sur 1 an : saut de classe rare
                best_bonus = max(best_bonus, 0.02)
                explanations.append(f"Saut de classe possible : {lbl_old} ({y_old}) → {lbl_new} ({y_new})")
        else:
            # Écart multi-années cohérent (0 <= step_l <= step_y)
            if 0 <= step_l <= step_y:
                bonus = 0.08 if step_l == step_y else 0.05
                if stream and ref.stream and stream == ref.stream:
                    bonus += 0.02
                best_bonus = max(best_bonus, bonus)
                explanations.append(f"Progression compatible : {lbl_old} ({y_old}) → {lbl_new} ({y_new})")
            else:
                best_bonus = max(best_bonus, 0.01)
                explanations.append(f"Écart plausible : {lbl_old} ({y_old}) → {lbl_new} ({y_new})")

    summary = " ; ".join(explanations) if explanations else "Trajectoire neutre"
    if stream and any(g.stream == stream for g in neighbors if g.stream):
        sl = stream_label(stream)
        if sl:
            summary = f"{summary} ({sl})"
    return round(best_bonus, 4), consecutive_perfect, False, summary


# ── Évaluation complète d'un candidat ────────────────────────────

def evaluate_candidate(
    candidate: CandidateProfile,
    row_name_key: str,
    row_phonetic_key: str,
    year_id: int | None,
    year_start: int | None,
    classroom_id: int | None,
    level: int | None,
    stream: str = '',
) -> CandidateEvaluation:
    """Évalue un candidat unique face à une ligne d'import (vetos + nom + trajectoire)."""
    # Vérifier si la ligne correspond à une mise à jour exacte du même résultat (même classe, même année)
    same_grade = any(
        year_id is not None and classroom_id is not None
        and g.year_id == year_id and g.classroom_id == classroom_id
        for g in candidate.grades
    )
    same_year_other_class = any(
        year_id is not None and g.year_id == year_id and g.classroom_id != classroom_id
        for g in candidate.grades
    )

    # 1. Similarité de nom (profil principal + meilleur alias connu)
    best_name_score, name_details = name_similarity(
        row_name_key, row_phonetic_key, candidate.name_key, candidate.phonetic_key,
    )
    exact_match = (row_name_key == candidate.name_key)
    via_alias = False

    if not exact_match and row_name_key in candidate.alias_keys:
        best_name_score = 1.0
        exact_match = True
        via_alias = True
        name_details = {'exact_name': False, 'via_alias': True, 'same_word_count': True, 'phonetic_match': True}
    elif not exact_match and candidate.alias_keys:
        for alias_k in candidate.alias_keys:
            a_score, a_det = name_similarity(row_name_key, row_phonetic_key, alias_k, phonetic_key(alias_k))
            if a_score > best_name_score:
                best_name_score = a_score
                name_details = {**a_det, 'via_alias': True}
                via_alias = True

    same_word_count = name_details.get('same_word_count', False)

    # 2. Veto dur #1 : conflit intra-annuel (déjà un résultat la même année dans une autre classe)
    if same_year_other_class:
        return CandidateEvaluation(
            candidate=candidate,
            name_score=best_name_score,
            trajectory_bonus=0.0,
            total_score=0.0,
            exact_match=exact_match,
            via_alias=via_alias,
            same_word_count=same_word_count,
            consecutive_perfect=False,
            trajectory_impossible=True,
            is_same_grade_update=False,
            veto_reason="Conflit même année scolaire (homonyme probable)",
            signals={'veto': 'same_year_conflict', **name_details},
        )

    # 3. Veto dur #2 : écart générationnel impossible
    if year_start is not None and candidate.grades:
        known_years = [g.year_start for g in candidate.grades if g.year_start is not None]
        if known_years:
            min_gap = min(abs(year_start - y) for y in known_years)
            span = max(max(known_years), year_start) - min(min(known_years), year_start)
            if min_gap > MAX_YEAR_GAP or span > MAX_CAREER_SPAN:
                return CandidateEvaluation(
                    candidate=candidate,
                    name_score=best_name_score,
                    trajectory_bonus=0.0,
                    total_score=0.0,
                    exact_match=exact_match,
                    via_alias=via_alias,
                    same_word_count=same_word_count,
                    consecutive_perfect=False,
                    trajectory_impossible=True,
                    is_same_grade_update=False,
                    veto_reason=f"Écart générationnel incompatible ({min_gap} ans d'écart)",
                    signals={'veto': 'generational_gap', 'year_gap': min_gap, **name_details},
                )

    # Mise à jour directe d'une note déjà présente (même élève exact, même classe, même année)
    if same_grade and exact_match:
        return CandidateEvaluation(
            candidate=candidate,
            name_score=1.0,
            trajectory_bonus=0.0,
            total_score=1.0,
            exact_match=True,
            via_alias=via_alias,
            same_word_count=True,
            consecutive_perfect=True,
            trajectory_impossible=False,
            is_same_grade_update=True,
            signals={'same_grade_update': True, **name_details},
        )

    # 4. Score de trajectoire
    traj_bonus, consecutive_perfect, traj_impossible, traj_msg = evaluate_trajectory(
        candidate.grades, year_start, level, stream,
    )
    total = max(0.0, min(1.0, round(best_name_score + traj_bonus, 4)))

    signals = {
        **name_details,
        'name_score_pct': round(best_name_score * 100),
        'trajectory_bonus': traj_bonus,
        'trajectory_note': traj_msg,
        'total_score_pct': round(total * 100),
    }

    return CandidateEvaluation(
        candidate=candidate,
        name_score=best_name_score,
        trajectory_bonus=traj_bonus,
        total_score=total,
        exact_match=exact_match,
        via_alias=via_alias,
        same_word_count=same_word_count,
        consecutive_perfect=consecutive_perfect,
        trajectory_impossible=traj_impossible,
        is_same_grade_update=same_grade,
        signals=signals,
    )


# ── Arbitrage 3 zones ────────────────────────────────────────────

def decide_link(
    candidates: list[CandidateProfile],
    full_name: str,
    year_id: int | None,
    year_start: int | None,
    classroom_id: int | None,
    level: int | None,
    stream: str = '',
) -> LinkDecision:
    """Arbitre entre rattachement auto (Zone Verte), révision humaine (Zone Grise) et nouvel élève (Zone Rouge)."""
    r_key = name_key(full_name)
    r_phon = phonetic_key(full_name)

    if not candidates:
        return LinkDecision(action='new', reason="Aucun candidat correspondant")

    evals = [
        evaluate_candidate(c, r_key, r_phon, year_id, year_start, classroom_id, level, stream)
        for c in candidates
    ]

    # 1. Mise à jour exacte de la même note (ré-import du même fichier) : priorité absolue
    same_updates = [e for e in evals if e.is_same_grade_update and e.exact_match]
    if len(same_updates) == 1:
        ev = same_updates[0]
        return LinkDecision(
            action='exact',
            student_id=ev.candidate.student_id,
            score=1.0,
            via_alias=ev.via_alias,
            reason="Résultat existant (même classe, même année)",
        )

    # Écarter les candidats sous veto dur (même année autre classe, génération > 16 ans)
    eligible = [e for e in evals if not e.veto_reason]
    if not eligible:
        return LinkDecision(action='new', reason="Tous les candidats sont exclus (conflit d'année ou génération)")

    eligible.sort(key=lambda e: (e.exact_match, e.total_score, e.name_score), reverse=True)

    # 2. Candidats à nom exact (ou alias exact) sans trajectoire impossible
    exact_ok = [e for e in eligible if e.exact_match and not e.trajectory_impossible]
    if len(exact_ok) == 1:
        ev = exact_ok[0]
        return LinkDecision(
            action='exact',
            student_id=ev.candidate.student_id,
            score=ev.total_score,
            via_alias=ev.via_alias,
            reason="Nom exact" if not ev.via_alias else "Alias orthographique validé",
        )
    if len(exact_ok) > 1:
        # Plusieurs homonymes exacts éligibles : départager seulement si UN seul a une trajectoire parfaite
        perfect_exact = [e for e in exact_ok if e.consecutive_perfect]
        if len(perfect_exact) == 1:
            ev = perfect_exact[0]
            return LinkDecision(
                action='exact',
                student_id=ev.candidate.student_id,
                score=ev.total_score,
                via_alias=ev.via_alias,
                reason="Homonyme départagé par continuité de parcours",
            )
        # Ambiguïté réelle entre homonymes → Zone Grise
        return LinkDecision(
            action='review',
            score=exact_ok[0].total_score,
            reason="Plusieurs homonymes possibles — validation humaine requise",
            review_candidates=exact_ok[:3],
        )

    # Nom exact MAIS trajectoire impossible (ex. 6e Sec -> 1re Primaire l'année suivante) → Zone Rouge ou Grise
    exact_impossible = [e for e in eligible if e.exact_match and e.trajectory_impossible]
    if exact_impossible:
        # On ne fusionne PAS automatiquement ; on crée un nouveau profil (homonyme probable)
        return LinkDecision(
            action='new',
            score=exact_impossible[0].total_score,
            reason="Homonyme probable (trajectoire scolaire incompatible)",
        )

    # 3. Appariement flou haute confiance (Zone Verte) :
    # Même nombre de mots + similarité >= 0.92 + trajectoire consécutive parfaite + candidat unique non ambigu
    auto_ok = [
        e for e in eligible
        if not e.trajectory_impossible
        and e.same_word_count
        and e.name_score >= AUTO_LINK_NAME_THRESHOLD
        and e.consecutive_perfect
    ]
    if len(auto_ok) == 1:
        ev = auto_ok[0]
        # Vérifier qu'il n'y a pas un second candidat très proche qui crée une ambiguïté
        runner_up = [e for e in eligible if e.candidate.student_id != ev.candidate.student_id and e.total_score >= REVIEW_THRESHOLD]
        if not runner_up or (ev.total_score - runner_up[0].total_score) >= 0.08:
            return LinkDecision(
                action='auto_link',
                student_id=ev.candidate.student_id,
                score=ev.total_score,
                via_alias=True,
                reason=f"Appariement automatique ({round(ev.name_score * 100)} % + continuité)",
            )

    # 4. Zone Grise : candidats crédibles à soumettre à validation humaine
    grey = [
        e for e in eligible
        if not e.trajectory_impossible and e.total_score >= REVIEW_THRESHOLD
    ]
    if grey:
        return LinkDecision(
            action='review',
            score=grey[0].total_score,
            reason="Correspondance probable (zone grise) — à vérifier dans Doublons",
            review_candidates=grey[:3],
        )

    # 5. Zone Rouge : nouvel élève
    return LinkDecision(action='new', reason="Nouvel élève")


def evaluate_student_pair(profile_a: CandidateProfile, profile_b: CandidateProfile) -> tuple[float, dict, str]:
    """Compare deux profils complets existants (utilisé par `scan_identity_links`).

    Retourne `(score, signals, veto_reason)`.
    """
    # Veto #1 : année scolaire en commun (dans des classes différentes ou identiques : déjà deux profils distincts)
    years_a = {g.year_id for g in profile_a.grades}
    years_b = {g.year_id for g in profile_b.grades}
    if years_a and years_b and (years_a & years_b):
        # Exception : si même année ET même classe exacte, ce sont probablement de vrais doublons d'import
        pairs_a = {(g.year_id, g.classroom_id) for g in profile_a.grades}
        pairs_b = {(g.year_id, g.classroom_id) for g in profile_b.grades}
        if not (pairs_a & pairs_b):
            return 0.0, {}, "Conflit même année scolaire"

    # Veto #2 : écart générationnel
    starts_a = [g.year_start for g in profile_a.grades if g.year_start is not None]
    starts_b = [g.year_start for g in profile_b.grades if g.year_start is not None]
    if starts_a and starts_b:
        min_gap = min(abs(ya - yb) for ya in starts_a for yb in starts_b)
        span = max(max(starts_a), max(starts_b)) - min(min(starts_a), min(starts_b))
        if min_gap > MAX_YEAR_GAP or span > MAX_CAREER_SPAN:
            return 0.0, {}, f"Écart générationnel ({min_gap} ans)"

    # Similarité de nom (incluant les alias)
    best_name, details = name_similarity(
        profile_a.name_key, profile_a.phonetic_key, profile_b.name_key, profile_b.phonetic_key,
    )
    if profile_a.name_key in profile_b.alias_keys or profile_b.name_key in profile_a.alias_keys:
        best_name = 1.0
        details = {'exact_name': False, 'via_alias': True, 'same_word_count': True, 'phonetic_match': True}

    # Cohérence de trajectoire combinée
    if not profile_a.grades or not profile_b.grades:
        traj_bonus, impossible, traj_note = 0.0, False, "Historique incomplet"
    else:
        # Vérifier la cohérence chronologique de la fusion de toutes leurs notes
        combined = sorted(
            [g for g in (*profile_a.grades, *profile_b.grades) if g.year_start is not None and g.level is not None],
            key=lambda g: g.year_start,
        )
        impossible = False
        best_bonus = 0.0
        traj_note = "Parcours compatibles"
        for i in range(len(combined) - 1):
            g1, g2 = combined[i], combined[i + 1]
            dy = g2.year_start - g1.year_start
            if dy == 0:
                continue
            dl = g2.level - g1.level
            if dl < 0 or dl > dy + 1:
                impossible = True
                traj_note = (
                    f"Trajectoire incohérente : {level_label(g1.level)} ({g1.year_start}) "
                    f"→ {level_label(g2.level)} ({g2.year_start})"
                )
                break
            # Privilégier les transitions inter-profils (un résultat de A vers un résultat de B)
            in_a1 = g1 in profile_a.grades
            in_a2 = g2 in profile_a.grades
            if in_a1 != in_a2:
                if dy == 1 and dl in (0, 1):
                    best_bonus = max(best_bonus, 0.14 if dl == 1 else 0.10)
                    traj_note = (
                        f"Continuité directe : {level_label(g1.level)} ({g1.year_start}) "
                        f"→ {level_label(g2.level)} ({g2.year_start})"
                    )
                elif 0 <= dl <= dy:
                    best_bonus = max(best_bonus, 0.08)
                    traj_note = (
                        f"Progression compatible : {level_label(g1.level)} ({g1.year_start}) "
                        f"→ {level_label(g2.level)} ({g2.year_start})"
                    )
        traj_bonus = -0.35 if impossible else best_bonus

    if impossible:
        return 0.0, {}, traj_note

    total = max(0.0, min(1.0, round(best_name + traj_bonus, 4)))
    signals = {
        **details,
        'name_score_pct': round(best_name * 100),
        'trajectory_bonus': traj_bonus,
        'trajectory_note': traj_note,
        'total_score_pct': round(total * 100),
    }
    return total, signals, ''
