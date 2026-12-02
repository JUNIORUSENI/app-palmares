"""Logique métier des résultats : classement, statistiques, recherche, fusions, identités, arbre année → classes."""
from decimal import Decimal

from django.contrib.postgres.search import TrigramSimilarity
from django.db import connection, transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from apps.core.text import name_key, normalize_label
from .levels import parse_classroom_level
from .matricule import looks_like_matricule, normalize_matricule
from .models import (
    AcademicYear, ClassRoom, GradeRecord, IdentityReview,
    MatriculeRedirect, Student, StudentAlias,
)

PASS_MARK = Decimal('50')


def class_grades(year, classroom):
    """Résultats d'une classe, du meilleur au moins bon. Les élèves sans note sont placés
    à la fin (PostgreSQL met sinon les NULL en premier avec un tri décroissant)."""
    return (
        GradeRecord.objects
        .filter(academic_year=year, classroom=classroom)
        .select_related('student', 'verified_by')
        .order_by(F('percentage').desc(nulls_last=True), 'student__full_name')
    )


def filter_ranked_rows(rows, query='', status=''):
    """Filtre une liste [(rang, grade)] en conservant le rang officiel de chaque élève."""
    q_raw = (query or '').strip()
    q_mat = normalize_matricule(q_raw) if q_raw else ''
    q_key = name_key(q_raw) if q_raw else ''
    tokens = q_key.split() if q_key else []
    filtered = []
    for rank, grade in rows:
        if q_raw:
            s_mat = (grade.student.matricule or '').upper()
            mat_hit = bool(q_mat and s_mat and q_mat in s_mat)
            s_key = grade.student.name_key
            name_hit = bool(tokens) and all(t in s_key for t in tokens)
            if not (mat_hit or name_hit):
                continue
        if status == 'passed' and not (grade.percentage is not None and grade.percentage >= PASS_MARK):
            continue
        elif status == 'failed' and not (grade.percentage is not None and grade.percentage < PASS_MARK):
            continue
        elif status == 'ungraded' and grade.percentage is not None:
            continue
        elif status == 'unverified' and grade.is_verified:
            continue
        filtered.append((rank, grade))
    return filtered


def ranked_grades(grades):
    """Retourne [(rang, grade)]. Les ex æquo partagent le même rang (1, 2, 2, 4) ;
    les élèves sans note n'ont pas de rang (None)."""
    rows = []
    rank = None
    previous = None
    for position, grade in enumerate(grades, start=1):
        if grade.percentage is None:
            rows.append((None, grade))
            continue
        if grade.percentage != previous:
            rank = position
            previous = grade.percentage
        rows.append((rank, grade))
    return rows


def grade_summary(grades):
    """Statistiques d'un ensemble de résultats. Le taux de réussite est calculé sur les
    élèves NOTÉS uniquement, de la même façon partout dans l'application."""
    stats = grades.aggregate(
        total=Count('id'),
        graded=Count('percentage'),
        passed=Count('id', filter=Q(percentage__gte=PASS_MARK)),
        unverified=Count('id', filter=Q(is_verified=False)),
    )
    graded = stats['graded']
    stats['ungraded'] = stats['total'] - graded
    stats['failed'] = graded - stats['passed']
    stats['pass_rate'] = round(stats['passed'] / graded * 100, 1) if graded else None
    return stats


def year_class_tree():
    """{id_année: {'label': ..., 'sections': {section: [{'id': ..., 'name': ...}]}}}
    Une seule requête (utilisée par les sélecteurs année → section → classe)."""
    rows = (
        GradeRecord.objects
        .order_by('-academic_year__label', 'classroom__section', 'classroom__name')
        .values_list(
            'academic_year_id', 'academic_year__label',
            'classroom_id', 'classroom__name', 'classroom__section',
        )
        .distinct()
    )
    tree = {}
    for year_id, year_label, class_id, class_name, section in rows:
        year = tree.setdefault(year_id, {'label': year_label, 'sections': {}})
        year['sections'].setdefault(section or 'Sans section', []).append(
            {'id': class_id, 'name': class_name}
        )
    return tree


# ── Résolution de matricule, recherche unifiée & doublons ────────

def resolve_student_by_matricule(raw_code):
    """Résout un matricule (actuel ou ancien absorbé après fusion).

    Retourne `(student | None, was_redirected: bool)`.
    """
    code = normalize_matricule(raw_code)
    if not code:
        return None, False
    student = Student.objects.filter(matricule=code).first()
    if student is not None:
        return student, False
    redir = MatriculeRedirect.objects.select_related('target').filter(old_matricule=code).first()
    if redir is not None:
        return redir.target, True
    return None, False


def search_students(queryset, query, fuzzy_threshold=0.25):
    """Recherche unifiée par matricule (actuel ou redirigé), nom/alias multi-mots
    insensible à l'ordre, aux accents et à la casse, avec repli trigramme (pg_trgm)."""
    raw = (query or '').strip()
    if not raw:
        return queryset.order_by('full_name')

    # 1. Recherche directe par matricule (complet, sans tirets, ancien fusionné ou préfixe numérique)
    norm_mat = normalize_matricule(raw)
    if looks_like_matricule(raw):
        student, _ = resolve_student_by_matricule(norm_mat)
        if student is not None:
            return queryset.filter(pk=student.pk)
        return queryset.none()

    # Préfixe de matricule (ex. "2024-000" ou "1967-0012")
    if norm_mat and any(ch.isdigit() for ch in norm_mat) and all(ch.isdigit() or ch == '-' for ch in norm_mat):
        redir_ids = list(
            MatriculeRedirect.objects
            .filter(old_matricule__istartswith=norm_mat)
            .values_list('target_id', flat=True)[:50]
        )
        mat_qs = queryset.filter(Q(matricule__istartswith=norm_mat) | Q(pk__in=redir_ids)).order_by('matricule', 'full_name')
        if mat_qs.exists():
            return mat_qs

    key = name_key(raw)
    if not key:
        return queryset.order_by('full_name')

    # 2. Recherche multi-mots sur name_key ET variantes enregistrées (StudentAlias)
    tokens = key.split()
    name_q = Q()
    alias_q = Q()
    for token in tokens:
        name_q &= Q(name_key__contains=token)
        alias_q &= Q(aliases__name_key__contains=token)

    exact = queryset.filter(name_q | alias_q).distinct().order_by('full_name')
    if exact.exists() or len(key) < 3:
        return exact

    # 3. Repli flou pg_trgm pour les fautes de frappe (index GIN activé si seuil >= 0.3)
    fuzzy_qs = queryset
    if fuzzy_threshold >= 0.3:
        fuzzy_qs = fuzzy_qs.filter(full_name__trigram_similar=key)
    return (
        fuzzy_qs
        .annotate(similarity=TrigramSimilarity('full_name', key))
        .filter(similarity__gt=fuzzy_threshold)
        .order_by('-similarity', 'full_name')
    )


def count_pending_identity_reviews():
    """Nombre de paires en zone grise en attente de validation humaine."""
    return IdentityReview.objects.filter(status=IdentityReview.STATUS_PENDING).count()


def pending_identity_reviews(limit=50):
    """Retourne les fiches `IdentityReview` à examiner, enrichies du nombre de résultats par élève."""
    reviews = list(
        IdentityReview.objects
        .filter(status=IdentityReview.STATUS_PENDING)
        .select_related('student_low', 'student_high', 'source_file')
        .order_by('-score', '-created_at')[:limit]
    )
    if not reviews:
        return []
    ids = {r.student_low_id for r in reviews} | {r.student_high_id for r in reviews}
    counts = dict(
        GradeRecord.objects.filter(student_id__in=ids)
        .values('student_id')
        .annotate(n=Count('id'))
        .values_list('student_id', 'n')
    )
    for r in reviews:
        r.student_low.grade_count = counts.get(r.student_low_id, 0)
        r.student_high.grade_count = counts.get(r.student_high_id, 0)
    return reviews


def reject_identity_review(review, user=None):
    """Marque deux profils comme distincts (homonymes) pour ne plus jamais les reproposer."""
    review.status = IdentityReview.STATUS_REJECTED
    review.reviewed_by = user
    review.reviewed_at = timezone.now()
    review.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
    return review


def count_exact_duplicate_groups():
    """Nombre de groupes d'élèves partageant exactement la même clé normalisée (name_key)."""
    return (
        Student.objects
        .exclude(name_key='')
        .values('name_key')
        .annotate(n=Count('id'))
        .filter(n__gt=1)
        .count()
    )


def count_duplicates_attention():
    """Compteur global pour le badge « Doublons » (zone grise en attente + doublons exacts)."""
    return count_pending_identity_reviews() + count_exact_duplicate_groups()


def exact_duplicate_groups(limit=50):
    """Retourne les groupes d'élèves ayant la même `name_key` : [{'name_key': ..., 'students': [...]}]."""
    dup_keys = list(
        Student.objects
        .exclude(name_key='')
        .values('name_key')
        .annotate(n=Count('id'))
        .filter(n__gt=1)
        .order_by('-n', 'name_key')[:limit]
    )
    if not dup_keys:
        return []
    keys = [row['name_key'] for row in dup_keys]
    students = (
        Student.objects
        .filter(name_key__in=keys)
        .annotate(grade_count=Count('grades'))
        .order_by('name_key', '-grade_count', 'full_name')
    )
    grouped = {}
    for student in students:
        grouped.setdefault(student.name_key, []).append(student)
    return [{'name_key': k, 'students': grouped.get(k, [])} for k in keys if len(grouped.get(k, [])) > 1]


# Seuil au-delà duquel un auto-join trigramme O(N²) sur tous les élèves devient trop coûteux :
# on bascule alors sur l'index B-tree `phonetic_key` (~100 ms sur 65 000 élèves au lieu de >60 s).
_TRGM_SELF_JOIN_MAX_STUDENTS = 5_000


def similar_student_pairs(min_similarity=0.55, limit=30):
    """Retourne les paires d'élèves aux noms très proches mais `name_key` différentes,
    en excluant les paires déjà marquées distinctes (IdentityReview rejeté ou en attente)."""
    table = Student._meta.db_table
    review_table = IdentityReview._meta.db_table
    use_phonetic_index = Student.objects.count() > _TRGM_SELF_JOIN_MAX_STUDENTS

    if use_phonetic_index:
        sql = f"""
            SELECT a.id, b.id, similarity(a.full_name, b.full_name) AS sim
            FROM {table} a
            JOIN {table} b
              ON a.phonetic_key = b.phonetic_key
             AND a.phonetic_key <> ''
             AND a.id < b.id
             AND a.name_key <> b.name_key
            LEFT JOIN {review_table} r
              ON r.student_low_id = a.id
             AND r.student_high_id = b.id
            WHERE similarity(a.full_name, b.full_name) >= %s
              AND (r.id IS NULL OR r.status NOT IN (%s, %s))
            ORDER BY sim DESC, a.full_name ASC
            LIMIT %s
        """
        with connection.cursor() as cursor:
            cursor.execute(
                sql,
                [min_similarity, IdentityReview.STATUS_REJECTED, IdentityReview.STATUS_PENDING, limit],
            )
            raw_pairs = cursor.fetchall()
    else:
        sql = f"""
            SELECT a.id, b.id, similarity(a.full_name, b.full_name) AS sim
            FROM {table} a
            JOIN {table} b
              ON a.id < b.id
             AND a.name_key <> b.name_key
             AND a.full_name <> ''
             AND b.full_name <> ''
             AND a.full_name %% b.full_name
            LEFT JOIN {review_table} r
              ON r.student_low_id = a.id
             AND r.student_high_id = b.id
            WHERE similarity(a.full_name, b.full_name) >= %s
              AND (r.id IS NULL OR r.status NOT IN (%s, %s))
            ORDER BY sim DESC, a.full_name ASC
            LIMIT %s
        """
        with transaction.atomic():
            with connection.cursor() as cursor:
                if connection.vendor == 'postgresql':
                    cursor.execute("SET LOCAL pg_trgm.similarity_threshold = %s", [float(min_similarity)])
                cursor.execute(
                    sql,
                    [min_similarity, IdentityReview.STATUS_REJECTED, IdentityReview.STATUS_PENDING, limit],
                )
                raw_pairs = cursor.fetchall()

    if not raw_pairs:
        return []

    ids = {aid for aid, _, _ in raw_pairs} | {bid for _, bid, _ in raw_pairs}
    by_id = {
        s.pk: s
        for s in Student.objects.filter(pk__in=ids).annotate(grade_count=Count('grades'))
    }
    pairs = []
    for aid, bid, sim in raw_pairs:
        sa, sb = by_id.get(aid), by_id.get(bid)
        if sa and sb:
            pairs.append({
                'student_a': sa,
                'student_b': sb,
                'similarity_pct': round(float(sim) * 100),
            })
    return pairs


# ── Fusions ──────────────────────────────────────────────────────

class MergeError(Exception):
    """Fusion impossible (message affichable à l'utilisateur)."""


def _should_take_dropped(kept, dropped):
    """Règle unique de résolution de conflit partagée par l'aperçu et la fusion effective."""
    return dropped.percentage is not None and (
        kept.percentage is None or (dropped.is_verified and not kept.is_verified)
    )


def preview_student_merge(source, target):
    """Simule la fusion de `source` dans `target` sans modifier la base.

    Retourne :
    - `to_move`: résultats de `source` qui seront transférés directement vers `target`
    - `conflicts`: conflits sur (classe, année) avec détail de la note retenue et la raison
    - `target_only`: résultats propres à `target` qui restent inchangés
    """
    source_grades = list(
        source.grades.select_related('classroom', 'academic_year', 'verified_by')
        .order_by('-academic_year__label', 'classroom__name')
    )
    target_grades = list(
        target.grades.select_related('classroom', 'academic_year', 'verified_by')
        .order_by('-academic_year__label', 'classroom__name')
    )
    target_by_key = {(g.classroom_id, g.academic_year_id): g for g in target_grades}

    to_move = []
    conflicts = []
    matched_keys = set()

    for s_grade in source_grades:
        key = (s_grade.classroom_id, s_grade.academic_year_id)
        t_grade = target_by_key.get(key)
        if t_grade is None:
            to_move.append(s_grade)
            continue
        matched_keys.add(key)
        take_source = _should_take_dropped(t_grade, s_grade)
        if t_grade.percentage is None and s_grade.percentage is not None:
            reason = "Note absente sur le profil conservé : celle du profil fusionné sera reprise."
        elif s_grade.is_verified and not t_grade.is_verified and s_grade.percentage is not None:
            reason = "La note du profil fusionné est vérifiée : elle sera privilégiée."
        elif t_grade.percentage == s_grade.percentage:
            reason = "Les deux notes sont identiques."
        else:
            reason = "La note du profil conservé est maintenue."

        conflicts.append({
            'academic_year': t_grade.academic_year,
            'classroom': t_grade.classroom,
            'source_grade': s_grade,
            'target_grade': t_grade,
            'kept_grade': s_grade if take_source else t_grade,
            'dropped_grade': t_grade if take_source else s_grade,
            'winner': 'source' if take_source else 'target',
            'reason': reason,
        })

    target_only = [
        g for g in target_grades if (g.classroom_id, g.academic_year_id) not in matched_keys
    ]
    return {
        'source_grades': source_grades,
        'target_grades': target_grades,
        'to_move': to_move,
        'conflicts': conflicts,
        'target_only': target_only,
    }


def _absorb(kept, dropped):
    """Deux résultats occupent la même place (même élève, classe et année) : on n'en garde qu'un.

    On garde celui de la cible (`kept`), sauf s'il n'a pas de note, ou si seul l'autre est vérifié :
    dans ce cas on lui prend sa note. `dropped` est supprimé. Retourne un résumé pour le journal.
    """
    take_dropped = _should_take_dropped(kept, dropped)
    summary = {
        'student': str(dropped.student),
        'classroom': str(dropped.classroom),
        'academic_year': str(dropped.academic_year),
        'kept': str(dropped.percentage if take_dropped else kept.percentage),
        'dropped': str(kept.percentage if take_dropped else dropped.percentage),
    }
    if take_dropped:
        kept.percentage = dropped.percentage
        kept.is_verified = dropped.is_verified
        kept.verified_by = dropped.verified_by
        kept.verified_at = dropped.verified_at
        kept.save(update_fields=['percentage', 'is_verified', 'verified_by', 'verified_at'])
    dropped.delete()
    return summary


def _merge_grades(source_grades, target_grades, key, field, target):
    """Transfère les résultats de `source_grades` vers `target` (en modifiant `field`).
    `target_grades` : résultats déjà présents chez la cible, indexés par `key(grade)`."""
    moved = 0
    conflicts = []
    for grade in source_grades:
        existing = target_grades.get(key(grade))
        if existing is None:
            setattr(grade, field, target)
            grade.save(update_fields=[field])
            moved += 1
        else:
            conflicts.append(_absorb(existing, grade))
    return {'moved': moved, 'conflicts': conflicts}


def _lock_pair(model, source, target):
    """Verrouille les deux lignes (ordre stable : pas de blocage entre deux fusions croisées)."""
    if source.pk == target.pk:
        raise MergeError("Impossible de fusionner un élément avec lui-même.")
    locked = model.objects.select_for_update().filter(pk__in=[source.pk, target.pk]).order_by('pk')
    if len(list(locked)) != 2:
        raise MergeError("L'un des deux éléments n'existe plus.")


def _grades(**filters):
    return (
        GradeRecord.objects
        .select_for_update(of=('self',))
        .select_related('student', 'classroom', 'academic_year', 'verified_by')
        .filter(**filters)
    )


def _transfer_identity_metadata(source, target, user=None):
    """Préserve les anciens matricules (redirections en 1 saut), variantes de nom et fiches IdentityReview."""
    # 1. Aplatir toutes les redirections de matricule qui pointaient vers `source`
    MatriculeRedirect.objects.filter(target=source).update(target=target)
    if source.matricule and source.matricule != target.matricule:
        MatriculeRedirect.objects.update_or_create(
            old_matricule=source.matricule,
            defaults={'target': target, 'merged_by': user},
        )

    # 2. Enregistrer l'ancien nom de `source` comme variante (StudentAlias) et transférer ses alias
    existing_keys = set(target.aliases.values_list('name_key', flat=True))
    existing_keys.add(target.name_key)

    if source.name_key and source.name_key not in existing_keys:
        StudentAlias.objects.create(
            student=target,
            full_name=source.full_name,
            source=StudentAlias.SOURCE_MERGE,
        )
        existing_keys.add(source.name_key)

    for alias in list(source.aliases.all()):
        if alias.name_key not in existing_keys:
            alias.student = target
            alias.save(update_fields=['student'])
            existing_keys.add(alias.name_key)
        else:
            alias.delete()

    # 3. Transférer les IdentityReview reliant `source` à d'autres élèves vers `target`
    #    (les paires directes source↔target seront supprimées avec `source`)
    other_reviews = list(
        IdentityReview.objects.filter(Q(student_low=source) | Q(student_high=source))
    )
    for review in other_reviews:
        other_id = review.student_high_id if review.student_low_id == source.pk else review.student_low_id
        if other_id == target.pk:
            review.delete()
            continue
        low_id, high_id = IdentityReview.canonical_ids(target.pk, other_id)
        if IdentityReview.objects.filter(student_low_id=low_id, student_high_id=high_id).exists():
            review.delete()
        else:
            review.student_low_id = low_id
            review.student_high_id = high_id
            review.save(update_fields=['student_low', 'student_high'])


@transaction.atomic
def merge_students(source, target, user=None):
    """Transfère les résultats, alias et redirections de matricule de `source` vers `target`, puis supprime `source`."""
    if source.pk == target.pk:
        raise MergeError("Impossible de fusionner un élève avec lui-même.")
    _lock_pair(Student, source, target)
    source_matricule = source.matricule
    result = _merge_grades(
        _grades(student=source),
        {(g.classroom_id, g.academic_year_id): g for g in _grades(student=target)},
        key=lambda g: (g.classroom_id, g.academic_year_id), field='student', target=target,
    )
    _transfer_identity_metadata(source, target, user=user)
    source.delete()
    result['absorbed_matricule'] = source_matricule
    result['target_matricule'] = target.matricule
    return result


def recompute_classroom_canonical_levels(classroom):
    """Recalcule `canonical_level` et `canonical_stream` sur tous les résultats d'une classe."""
    to_update = []
    for grade in (
        GradeRecord.objects
        .filter(classroom=classroom)
        .select_related('academic_year')
        .iterator(chunk_size=1000)
    ):
        parsed = parse_classroom_level(classroom.name, classroom.section, grade.academic_year.start_year)
        if grade.canonical_level != parsed.level or grade.canonical_stream != parsed.stream:
            grade.canonical_level = parsed.level
            grade.canonical_stream = parsed.stream
            to_update.append(grade)
            if len(to_update) >= 1000:
                GradeRecord.objects.bulk_update(to_update, ['canonical_level', 'canonical_stream'])
                to_update.clear()
    if to_update:
        GradeRecord.objects.bulk_update(to_update, ['canonical_level', 'canonical_stream'])
    return len(to_update)


@transaction.atomic
def merge_classrooms(source, target):
    """Réunit deux classes en double : les résultats de `source` passent dans `target`."""
    _lock_pair(ClassRoom, source, target)
    result = _merge_grades(
        _grades(classroom=source),
        {(g.student_id, g.academic_year_id): g for g in _grades(classroom=target)},
        key=lambda g: (g.student_id, g.academic_year_id), field='classroom', target=target,
    )
    source.delete()
    recompute_classroom_canonical_levels(target)
    return result


@transaction.atomic
def update_classroom_for_year(classroom, year, new_name, new_section, merge_if_exists=False):
    """Modifie le nom/section d'une classe UNIQUEMENT pour une année scolaire donnée.

    - Ne touche jamais aux résultats des autres années.
    - Si une classe cible `(new_name, new_section)` a déjà des résultats cette année-là,
      demande confirmation (`status='collision'`) avant de fusionner les résultats de cette année.
    - Supprime l'ancienne `ClassRoom` uniquement si elle ne possède plus aucun résultat sur aucune année.
    """
    clean_name = normalize_label(new_name)
    clean_section = normalize_label(new_section)

    if clean_name == classroom.name and clean_section == classroom.section:
        return {'status': 'unchanged', 'target': classroom}

    has_other_years = classroom.grades.exclude(academic_year=year).exists()
    existing = (
        ClassRoom.objects
        .filter(name=clean_name, section=clean_section)
        .exclude(pk=classroom.pk)
        .first()
    )

    # Cas simple : classe utilisée uniquement cette année et aucun doublon → renommage direct
    if not has_other_years and existing is None:
        classroom.name = clean_name
        classroom.section = clean_section
        classroom.save(update_fields=['name', 'section'])
        recomputed = recompute_classroom_canonical_levels(classroom)
        return {'status': 'updated', 'target': classroom, 'recomputed': recomputed}

    # Si une classe cible existe déjà et contient déjà des résultats pour cette année → collision
    if existing is not None and existing.grades.filter(academic_year=year).exists():
        if not merge_if_exists:
            return {'status': 'collision', 'target': existing}
        _lock_pair(ClassRoom, classroom, existing)
        result = _merge_grades(
            _grades(classroom=classroom, academic_year=year),
            {(g.student_id, g.academic_year_id): g for g in _grades(classroom=existing, academic_year=year)},
            key=lambda g: (g.student_id, g.academic_year_id),
            field='classroom',
            target=existing,
        )
        recompute_classroom_canonical_levels(existing)
        if not classroom.grades.exists():
            classroom.delete()
        return {'status': 'merged', 'target': existing, **result}

    # Sinon : créer ou réutiliser la classe cible (vide pour cette année) et y déplacer
    # uniquement les résultats de `year` sans toucher aux autres années.
    target = existing or ClassRoom.objects.create(name=clean_name, section=clean_section)
    _lock_pair(ClassRoom, classroom, target)
    result = _merge_grades(
        _grades(classroom=classroom, academic_year=year),
        {},
        key=lambda g: (g.student_id, g.academic_year_id),
        field='classroom',
        target=target,
    )
    recompute_classroom_canonical_levels(target)
    if not classroom.grades.exists():
        classroom.delete()
    return {'status': 'updated', 'target': target, 'moved': result['moved'], 'conflicts': result['conflicts']}


@transaction.atomic
def update_classroom(classroom, new_name, new_section, merge_if_exists=False):
    """Modifie le nom et/ou la section d'une classe, avec fusion optionnelle en cas de doublon.

    Retourne :
    - {'status': 'unchanged', 'target': classroom}
    - {'status': 'collision', 'target': existing} si une autre classe possède déjà (new_name, new_section)
    - {'status': 'merged', 'target': existing, 'moved': ..., 'conflicts': [...]}
    - {'status': 'updated', 'target': classroom, 'recomputed': ...}
    """
    clean_name = normalize_label(new_name)
    clean_section = normalize_label(new_section)

    if clean_name == classroom.name and clean_section == classroom.section:
        return {'status': 'unchanged', 'target': classroom}

    existing = (
        ClassRoom.objects
        .filter(name=clean_name, section=clean_section)
        .exclude(pk=classroom.pk)
        .first()
    )
    if existing is not None:
        if not merge_if_exists:
            return {'status': 'collision', 'target': existing}
        result = merge_classrooms(classroom, existing)
        return {'status': 'merged', 'target': existing, **result}

    classroom.name = clean_name
    classroom.section = clean_section
    classroom.save(update_fields=['name', 'section'])
    recomputed = recompute_classroom_canonical_levels(classroom)
    return {'status': 'updated', 'target': classroom, 'recomputed': recomputed}


@transaction.atomic
def merge_years(source, target):
    """Réunit deux années en double : résultats et fichiers importés passent dans `target`."""
    from apps.imports.models import SourceFile

    _lock_pair(AcademicYear, source, target)
    result = _merge_grades(
        _grades(academic_year=source),
        {(g.student_id, g.classroom_id): g for g in _grades(academic_year=target)},
        key=lambda g: (g.student_id, g.classroom_id), field='academic_year', target=target,
    )
    SourceFile.objects.filter(academic_year=source).update(academic_year=target)
    source.delete()
    return result
