from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count, Q, Sum
from django.shortcuts import render, get_object_or_404

from apps.academics.models import AcademicYear, ClassRoom, GradeRecord, Student
from apps.academics.services import (
    class_grades, count_exact_duplicate_groups, filter_ranked_rows,
    grade_summary, ranked_grades, search_students,
)
from apps.accounts.mixins import reader_redirect, admin_required
from apps.core.pagination import paginate

YEARS_PAGE_SIZE = 15
CLASSES_PAGE_SIZE = 25
PALMARES_PAGE_SIZE = 50
AUDIT_PAGE_SIZE = 50


@login_required
@reader_redirect
def home(request):
    from apps.imports.models import SourceFile

    years = AcademicYear.objects.annotate(
        student_count=Count('grades__student', distinct=True),
        grade_count=Count('grades'),
    ).order_by('-label')

    stats = {
        'total_students': Student.objects.count(),
        'total_grades': GradeRecord.objects.count(),
        'total_files': SourceFile.objects.count(),
    }

    recent_files = SourceFile.objects.select_related('academic_year').order_by('-imported_at')[:5]

    return render(request, 'dashboard/home.html', {
        'years': paginate(request, years, YEARS_PAGE_SIZE),
        'stats': stats,
        'recent_files': recent_files,
    })


@login_required
def global_search(request):
    query = request.GET.get('q', '').strip()
    results = []
    if len(query) >= 2:
        qs = Student.objects.annotate(grade_count=Count('grades'))
        results = list(search_students(qs, query)[:20])
    return render(request, 'dashboard/partials/search_results.html', {
        'query': query, 'results': results,
    })


@login_required
@reader_redirect
def year_dashboard(request, year_pk):
    year = get_object_or_404(AcademicYear, pk=year_pk)

    year_grades = GradeRecord.objects.filter(academic_year=year)
    stats = grade_summary(year_grades)
    stats['avg_pct'] = year_grades.aggregate(avg=Avg('percentage'))['avg']

    classes = (
        ClassRoom.objects
        .filter(grades__academic_year=year)
        .annotate(
            avg_pct=Avg('grades__percentage'),
            student_count=Count('grades__student', distinct=True),
            verified_count=Count('grades__id', filter=Q(grades__is_verified=True)),
        )
        .order_by('section', 'name')
    )

    return render(request, 'dashboard/year_dashboard.html', {
        'year': year,
        'stats': stats,
        'pass_rate': stats['pass_rate'] or 0,
        'classes': paginate(request, classes, CLASSES_PAGE_SIZE),
    })


@login_required
@reader_redirect
def class_palmares(request, year_pk, class_pk):
    year = get_object_or_404(AcademicYear, pk=year_pk)
    classroom = get_object_or_404(ClassRoom, pk=class_pk)

    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    if status_filter not in ('passed', 'failed', 'ungraded', 'unverified'):
        status_filter = ''

    grades = class_grades(year, classroom)
    ranked = ranked_grades(grades)
    if query or status_filter:
        ranked = filter_ranked_rows(ranked, query=query, status=status_filter)

    return render(request, 'dashboard/class_palmares.html', {
        'year': year,
        'classroom': classroom,
        'rows': paginate(request, ranked, PALMARES_PAGE_SIZE),
        'stats': grade_summary(grades),
        'query': query,
        'status_filter': status_filter,
    })


@login_required
@admin_required
def admin_stats(request):
    from apps.academics.services import PASS_MARK
    from apps.imports.models import SourceFile
    from apps.audit.models import AuditLog

    # ── Qualité & Vérification ────────────────────────────────────
    grade_totals = GradeRecord.objects.aggregate(
        total=Count('id'),
        verified=Count('id', filter=Q(is_verified=True)),
        ungraded=Count('id', filter=Q(percentage__isnull=True)),
    )
    total_grades = grade_totals['total']
    verified_grades = grade_totals['verified']
    quality = {
        'total_grades': total_grades,
        'verified_grades': verified_grades,
        'verified_pct': round(verified_grades / total_grades * 100, 1) if total_grades else 0,
        'ungraded_grades': grade_totals['ungraded'],
        'students_without_grades': Student.objects.annotate(gc=Count('grades')).filter(gc=0).count(),
        'exact_duplicate_groups': count_exact_duplicate_groups(),
    }

    # ── Synthèse par année scolaire ───────────────────────────────
    raw_years = (
        AcademicYear.objects
        .annotate(
            student_count=Count('grades__student', distinct=True),
            grade_count=Count('grades'),
            graded_count=Count('grades__percentage'),
            passed_count=Count('grades__id', filter=Q(grades__percentage__gte=PASS_MARK)),
            verified_count=Count('grades__id', filter=Q(grades__is_verified=True)),
            avg_pct=Avg('grades__percentage'),
        )
        .order_by('-label')
    )
    year_summary = []
    for y in raw_years:
        pass_rate = round(y.passed_count / y.graded_count * 100, 1) if y.graded_count else None
        verified_pct = round(y.verified_count / y.grade_count * 100, 1) if y.grade_count else 0
        year_summary.append({
            'year': y,
            'student_count': y.student_count,
            'grade_count': y.grade_count,
            'avg_pct': y.avg_pct,
            'pass_rate': pass_rate,
            'verified_pct': verified_pct,
        })

    # ── Activité des utilisateurs (AuditLog) ─────────────────────
    role_map = {'admin': 'Administrateur', 'editor': 'Éditeur', 'reader': 'Lecteur'}
    user_activity = list(
        AuditLog.objects
        .filter(user__isnull=False)
        .values('user__id', 'user__username', 'user__role')
        .annotate(total=Count('id'))
        .order_by('-total')[:8]
    )
    max_activity = max((u['total'] for u in user_activity), default=1)
    for ua in user_activity:
        ua['role_display'] = role_map.get(ua.get('user__role') or '', '—')
        ua['pct'] = round(ua['total'] / max_activity * 100)

    # ── Statistiques d'imports ────────────────────────────────────
    import_stats = {
        'total': SourceFile.objects.count(),
        'done': SourceFile.objects.filter(status=SourceFile.STATUS_DONE).count(),
        'error': SourceFile.objects.filter(status=SourceFile.STATUS_ERROR).count(),
        'pending': SourceFile.objects.filter(
            status__in=[SourceFile.STATUS_PENDING, SourceFile.STATUS_PROCESSING]
        ).count(),
        'total_rows': SourceFile.objects.aggregate(s=Sum('imported_rows'))['s'] or 0,
    }
    recent_imports = (
        SourceFile.objects
        .select_related('academic_year', 'imported_by')
        .order_by('-imported_at')[:6]
    )

    return render(request, 'dashboard/admin_stats.html', {
        'quality': quality,
        'year_summary': year_summary,
        'user_activity': user_activity,
        'import_stats': import_stats,
        'recent_imports': recent_imports,
    })


MODEL_LABELS = {
    'Student': 'Élève',
    'GradeRecord': 'Résultat',
    'SourceFile': 'Import Excel',
    'ClassRoom': 'Classe',
    'AcademicYear': 'Année scolaire',
    'IdentityReview': 'Appariement',
}

AUDIT_FIELD_LABELS = {
    'full_name': 'Nom complet',
    'name': 'Nom de la classe',
    'section': 'Section',
    'matricule': 'Matricule',
    'absorbed_matricule': 'Matricule absorbé',
    'target_matricule': 'Matricule conservé',
    'percentage': 'Pourcentage',
    'is_verified': 'Vérifié',
    'classroom': 'Classe',
    'academic_year': 'Année scolaire',
    'student': 'Élève',
    'student_low': 'Élève 1',
    'student_high': 'Élève 2',
    'status': 'Statut',
    'from_student': 'Ancien élève',
    'to_student': 'Nouvel élève',
    'merged_into': 'Fusionné vers',
    'target_id': 'ID cible',
    'moved': 'Résultats transférés',
    'conflicts': 'Conflits résolus',
    'grade_count': 'Nombre de résultats',
    'restore_count': 'Modifications à restaurer',
    'original_filename': 'Fichier',
    'imported_rows': 'Lignes importées',
    'created': 'Créés',
    'updated': 'Mis à jour',
    'unchanged': 'Inchangés',
    'blocked': 'Protégés (vérifiés)',
    'skipped': 'Ignorés',
    'deleted': 'Supprimés',
    'restored': 'Restaurés',
    'kept': 'Conservés',
    'verified_count': 'Résultats vérifiés',
    'matched_by_matricule': 'Rattachés par matricule',
    'matched_exact': 'Rattachés par nom exact',
    'matched_auto': 'Appariés automatiquement',
    'new_students': 'Nouveaux matricules',
    'pending_reviews': 'Cas à vérifier',
}


def _fmt_pct(val):
    if val is None:
        return 'Non noté'
    try:
        return f"{float(val):.2f} %".replace('.', ',')
    except (TypeError, ValueError):
        return str(val)


def _fmt_value(key, val):
    if val is None:
        return '—'
    if isinstance(val, bool):
        return 'Oui' if val else 'Non'
    if key == 'percentage':
        return _fmt_pct(val)
    if key == 'conflicts' and isinstance(val, list):
        if not val:
            return 'Aucun'
        return ', '.join(
            f"{c.get('classroom', '')} ({c.get('academic_year', '')}) : conservé {c.get('kept')} / écarté {c.get('dropped')}"
            for c in val
        )
    if isinstance(val, list):
        return ', '.join(str(x) for x in val) if val else 'Aucun'
    return str(val)


def _format_audit_dict(data):
    if not isinstance(data, dict):
        return []
    items = []
    for k, v in data.items():
        if k in ('blocked_details', 'warnings', 'target_id') and not v:
            continue
        items.append((AUDIT_FIELD_LABELS.get(k, k), _fmt_value(k, v)))
    return items


def _audit_summary(log):
    old = log.old_value if isinstance(log.old_value, dict) else {}
    new = log.new_value if isinstance(log.new_value, dict) else {}

    if log.action == 'verify' and 'is_verified' in new:
        return 'Marqué comme vérifié' if new['is_verified'] else 'Vérification retirée'
    if log.action == 'verify' and 'verified_count' in new:
        return f"{new['verified_count']} résultat(s) vérifié(s)"
    if log.model_name == 'IdentityReview' and new.get('status') == 'rejected':
        return "Marqués comme distincts (homonymes)"
    if log.action == 'update' and 'percentage' in new:
        return f"Pourcentage : {_fmt_pct(old.get('percentage'))} → {_fmt_pct(new.get('percentage'))}"
    if log.action == 'update' and 'full_name' in new:
        return f"Nom : {old.get('full_name', '—')} → {new.get('full_name', '—')}"
    if log.action == 'update' and log.model_name == 'ClassRoom' and 'name' in new:
        return f"{old.get('name', '—')} ({old.get('section', '')}) → {new.get('name', '—')} ({new.get('section', '')})"
    if log.action == 'update' and log.model_name == 'GradeRecord' and 'classroom' in new:
        return f"Classe : {old.get('classroom', '—')} → {new.get('classroom', '—')}"
    if log.action == 'merge' and 'merged_into' in new:
        moved = new.get('moved', 0)
        conflicts = len(new.get('conflicts') or [])
        suffix = f" ({moved} déplacé(s), {conflicts} conflit(s))" if (moved or conflicts) else ''
        return f"Fusionné vers : {new['merged_into']}{suffix}"
    if log.action == 'reassign':
        return f"{old.get('student', '—')} → {new.get('student', '—')}"
    if log.action == 'import' and ('created' in new or 'updated' in new):
        parts = []
        if new.get('created'):
            parts.append(f"Créés : {new['created']}")
        if new.get('updated'):
            parts.append(f"Mis à jour : {new['updated']}")
        if new.get('blocked'):
            parts.append(f"Protégés : {new['blocked']}")
        return ' · '.join(parts) or 'Aucune modification'
    if log.action == 'delete' and log.model_name == 'SourceFile' and 'deleted' in new:
        return f"Supprimés : {new.get('deleted', 0)} · Restaurés : {new.get('restored', 0)}"
    if log.action == 'create':
        if 'percentage' in new:
            return f"{new.get('classroom', '')} ({new.get('academic_year', '')}) : {_fmt_pct(new.get('percentage'))}"
        if 'full_name' in new:
            return f"Élève créé : {new['full_name']}"
    return ''


@login_required
@admin_required
def audit_log(request):
    from apps.audit.models import AuditLog
    from apps.accounts.models import User

    qs = AuditLog.objects.select_related('user').all()

    # Filtres
    query = request.GET.get('q', '').strip()
    action = request.GET.get('action', '')
    user_id = request.GET.get('user', '')
    model = request.GET.get('model', '')

    if query:
        qs = qs.filter(Q(object_repr__icontains=query) | Q(user__username__icontains=query))
    if action:
        qs = qs.filter(action=action)
    if user_id.isdigit():  # un identifiant non numérique provoquerait une erreur 500
        qs = qs.filter(user_id=int(user_id))
    if model:
        qs = qs.filter(model_name=model)

    page = paginate(request, qs, AUDIT_PAGE_SIZE)
    for entry in page:
        entry.model_label = MODEL_LABELS.get(entry.model_name, entry.model_name)
        entry.summary = _audit_summary(entry)
        entry.old_items = _format_audit_dict(entry.old_value)
        entry.new_items = _format_audit_dict(entry.new_value)

    users = User.objects.filter(audit_logs__isnull=False).distinct().order_by('username')
    actions = AuditLog.ACTION_CHOICES
    raw_models = (
        AuditLog.objects.values_list('model_name', flat=True)
        .distinct()
        .order_by('model_name')
    )
    models_list = [(m, MODEL_LABELS.get(m, m)) for m in raw_models]

    return render(request, 'dashboard/audit_log.html', {
        'page': page,
        'users': users,
        'actions': actions,
        'models_list': models_list,
        'current_query': query,
        'current_action': action,
        'current_user': user_id,
        'current_model': model,
    })
