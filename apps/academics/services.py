"""Logique métier des résultats : classement, statistiques, recherche, fusions, arbre année → classes."""
from decimal import Decimal

from django.contrib.postgres.search import TrigramSimilarity
from django.db import connection, transaction
from django.db.models import Count, F, Q

from apps.core.text import name_key
from .models import AcademicYear, ClassRoom, GradeRecord, Student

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
    q_key = name_key(query) if query else ''
    tokens = q_key.split() if q_key else []
    filtered = []
    for rank, grade in rows:
        if tokens:
            s_key = grade.student.name_key
            if not all(t in s_key for t in tokens):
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


# ── Recherche unifiée & détection de doublons ────────────────────

def search_students(queryset, query, fuzzy_threshold=0.25):
    """Recherche multi-mots insensible à l'ordre, aux accents et à la casse,
    avec repli automatique sur la similarité trigramme (pg_trgm) pour les fautes de frappe."""
    key = name_key(query)
    if not key:
        return queryset.order_by('full_name')

    tokens = key.split()
    exact_q = Q()
    for token in tokens:
        exact_q &= Q(name_key__contains=token)

    exact = queryset.filter(exact_q).order_by('full_name')
    if exact.exists() or len(key) < 3:
        return exact

    return (
        queryset
        .annotate(similarity=TrigramSimilarity('full_name', key))
        .filter(similarity__gt=fuzzy_threshold)
        .order_by('-similarity', 'full_name')
    )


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


def similar_student_pairs(min_similarity=0.55, limit=30):
    """Retourne les paires d'élèves aux noms très proches (pg_trgm) mais `name_key` différentes."""
    table = Student._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT a.id, b.id, similarity(a.full_name, b.full_name) AS sim
            FROM {table} a
            JOIN {table} b
              ON a.id < b.id
             AND a.name_key <> b.name_key
             AND a.full_name <> ''
             AND b.full_name <> ''
             AND a.full_name %% b.full_name
            WHERE similarity(a.full_name, b.full_name) >= %s
            ORDER BY sim DESC, a.full_name ASC
            LIMIT %s
            """,
            [min_similarity, limit],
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


@transaction.atomic
def merge_students(source, target):
    """Transfère les résultats de `source` vers `target` puis supprime `source`."""
    if source.pk == target.pk:
        raise MergeError("Impossible de fusionner un élève avec lui-même.")
    _lock_pair(Student, source, target)
    result = _merge_grades(
        _grades(student=source),
        {(g.classroom_id, g.academic_year_id): g for g in _grades(student=target)},
        key=lambda g: (g.classroom_id, g.academic_year_id), field='student', target=target,
    )
    source.delete()
    return result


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
    return result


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
