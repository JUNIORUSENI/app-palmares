import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.postgres.search import TrigramSimilarity
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q
from django.http import Http404, HttpResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST, require_http_methods

from apps.accounts.mixins import editor_required
from apps.audit.utils import log_action
from apps.core.pagination import paginate
from apps.core.text import name_key, normalize_label, normalize_year_label, safe_json
from apps.imports.excel import parse_percentage
from .matricule import looks_like_matricule
from .models import AcademicYear, ClassRoom, GradeRecord, IdentityReview, Student, StudentAlias
from .services import (
    PASS_MARK, MergeError, class_grades, count_duplicates_attention,
    count_exact_duplicate_groups, count_pending_identity_reviews,
    exact_duplicate_groups, filter_ranked_rows, grade_summary, merge_students,
    pending_identity_reviews, preview_student_merge, ranked_grades,
    reject_identity_review, resolve_student_by_matricule, search_students,
    similar_student_pairs, update_classroom, update_classroom_for_year,
    year_class_tree,
)

PAGE_SIZE = 30          # liste des élèves
GRADES_PAGE_SIZE = 15   # résultats d'un élève
RESULTS_PAGE_SIZE = 50  # résultats d'une classe
NAME_MAX_LENGTH = Student._meta.get_field('full_name').max_length
CLASSROOM_NAME_MAX_LENGTH = ClassRoom._meta.get_field('name').max_length
CLASSROOM_SECTION_MAX_LENGTH = ClassRoom._meta.get_field('section').max_length


def _hx_toast(response, text, toast_type='success'):
    """Attache un en-tête HX-Toast JSON ASCII-safe (lisible par base.html)."""
    response['HX-Toast'] = json.dumps({'type': toast_type, 'text': text}, ensure_ascii=True)
    return response


def _execute_student_merge(request, source, target, on_error_redirect):
    """Exécute la fusion `source` → `target`, journalise et ajoute les messages Django."""
    source_pk, source_name = source.pk, source.full_name
    source_matricule = source.matricule
    grade_count = source.grades.count()
    try:
        result = merge_students(source, target, user=request.user)
    except MergeError as exc:
        messages.error(request, str(exc))
        return on_error_redirect()

    log_action(request.user, 'merge', 'Student', source_pk,
               old_value={
                   'full_name': source_name,
                   'matricule': source_matricule,
                   'grade_count': grade_count,
               },
               new_value={
                   'merged_into': target.full_name,
                   'target_id': target.pk,
                   **result,
               },
               object_repr=source_name)
    messages.success(request, f"« {source_name} » fusionné avec « {target.full_name} ».")
    if result['conflicts']:
        messages.warning(
            request,
            f"{len(result['conflicts'])} résultat(s) existaient déjà pour la même classe et la même "
            "année : un seul a été conservé (détail dans le journal d'audit)."
        )
    return redirect(target.get_absolute_url())


def _similar_candidates(student, limit=10):
    return (
        Student.objects
        .exclude(pk=student.pk)
        .filter(full_name__trigram_similar=student.full_name)
        .annotate(similarity=TrigramSimilarity('full_name', student.full_name))
        .filter(similarity__gt=0.3)
        .annotate(grade_count=Count('grades'))
        .order_by('-similarity', 'full_name')[:limit]
    )


@login_required
def student_list(request):
    query = request.GET.get('q', '').strip()

    # On pagine d'abord les élèves, puis on charge grade_count uniquement pour les 30 affichés
    # (évite un GROUP BY sur 65 000+ élèves × 155 000 résultats à chaque page).
    students = search_students(Student.objects.all(), query)
    page_obj = paginate(request, students, PAGE_SIZE)

    page_students = list(page_obj.object_list)
    if page_students:
        counts = dict(
            GradeRecord.objects
            .filter(student_id__in=[s.pk for s in page_students])
            .values('student_id')
            .annotate(n=Count('id'))
            .values_list('student_id', 'n')
        )
        for s in page_students:
            s.grade_count = counts.get(s.pk, 0)
        page_obj.object_list = page_students

    ctx = {
        'page_obj': page_obj,
        'query': query,
        'total_count': page_obj.paginator.count,
    }

    if request.htmx:
        return render(request, 'academics/partials/student_rows.html', ctx)

    if request.user.is_editor:
        ctx['duplicate_group_count'] = count_duplicates_attention()
    return render(request, 'academics/student_list.html', ctx)


def _render_student_detail(request, student):
    """Rend la fiche complète d'un élève (partagée entre /students/<matricule>/ et /students/<pk>/)."""
    grades = (
        student.grades
        .select_related('classroom', 'academic_year', 'verified_by')
        .order_by('-academic_year__label')
    )
    summary = student.grades.aggregate(
        total=Count('id'),
        graded=Count('percentage'),
        passed=Count('id', filter=Q(percentage__gte=PASS_MARK)),
        verified=Count('id', filter=Q(is_verified=True)),
        avg_pct=Avg('percentage'),
    )
    return render(request, 'academics/student_detail.html', {
        'student': student,
        'grades': paginate(request, grades, GRADES_PAGE_SIZE),
        'summary': summary,
        'aliases': student.aliases.all(),
        'absorbed_matricules': student.absorbed_matricules.all(),
    })


@login_required
def student_by_matricule(request, matricule):
    """URL canonique d'un élève par matricule (/students/2024-00042-7/).
    Suit automatiquement les redirections d'anciens matricules fusionnés."""
    student, was_redirected = resolve_student_by_matricule(matricule)
    if student is None:
        raise Http404("Aucun élève trouvé pour ce matricule.")
    if was_redirected:
        messages.info(
            request,
            f"Le matricule {matricule} a été fusionné vers {student.matricule or student.full_name}.",
        )
        return redirect(student.get_absolute_url())
    return _render_student_detail(request, student)


@login_required
def student_detail(request, pk):
    # PostgreSQL INT4 max = 2_147_483_647 : un matricule compact (ex. 2024000017) dépasse INT4
    student = Student.objects.filter(pk=pk).first() if pk <= 2_147_483_647 else None
    if student is None:
        # Tolère aussi un matricule saisi sans tirets (/students/2024000427/)
        raw = str(pk)
        if looks_like_matricule(raw):
            resolved, was_redirected = resolve_student_by_matricule(raw)
            if resolved is not None:
                if was_redirected:
                    messages.info(
                        request,
                        f"Ce matricule a été fusionné vers {resolved.matricule or resolved.full_name}.",
                    )
                return redirect(resolved.get_absolute_url())
        raise Http404("Élève introuvable.")
    return _render_student_detail(request, student)


@editor_required
@require_http_methods(['GET', 'POST'])
def student_create(request):
    """Création manuelle d'un élève avec détection de doublon exact (name_key)."""
    error = None
    existing_duplicate = None
    full_name_input = ''

    if request.method == 'POST':
        full_name_input = normalize_label(request.POST.get('full_name', ''))
        confirm_duplicate = request.POST.get('confirm_duplicate') == '1'

        if not full_name_input:
            error = "Le nom complet de l'élève est obligatoire."
        elif len(full_name_input) > NAME_MAX_LENGTH:
            error = f"Le nom est trop long (maximum {NAME_MAX_LENGTH} caractères)."
        else:
            key = name_key(full_name_input)
            existing_duplicate = Student.objects.filter(name_key=key).first()
            if existing_duplicate and not confirm_duplicate:
                error = (
                    f"Un élève portant un nom similaire existe déjà : « {existing_duplicate.full_name} ». "
                    "Cochez la confirmation ci-dessous si vous souhaitez tout de même créer un homonyme."
                )
            else:
                student = Student.objects.create(full_name=full_name_input)
                log_action(
                    request.user, 'create', 'Student', student.pk,
                    new_value={'full_name': student.full_name},
                    object_repr=student.full_name,
                )
                messages.success(request, f"L'élève « {student.full_name} » ({student.matricule}) a été créé.")
                return redirect(student.get_absolute_url())

    return render(request, 'academics/student_create.html', {
        'full_name': full_name_input,
        'error': error,
        'existing_duplicate': existing_duplicate,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def grade_create(request, pk):
    """Ajout manuel d'un résultat pour un élève existant."""
    student = get_object_or_404(Student, pk=pk)
    years = AcademicYear.objects.all()
    classrooms = ClassRoom.objects.all()
    error = None
    form_data = {}

    if request.method == 'POST':
        year_id = request.POST.get('academic_year', '').strip()
        new_year_label = normalize_year_label(request.POST.get('new_year_label', ''))
        class_id = request.POST.get('classroom', '').strip()
        new_class_name = normalize_label(request.POST.get('new_classroom_name', ''))
        new_class_section = normalize_label(request.POST.get('new_classroom_section', ''))
        pct_raw = request.POST.get('percentage', '').strip()

        form_data = {
            'academic_year': year_id,
            'new_year_label': new_year_label,
            'classroom': class_id,
            'new_classroom_name': new_class_name,
            'new_classroom_section': new_class_section,
            'percentage': pct_raw,
        }

        # Résolution de l'année scolaire
        year = None
        if new_year_label:
            year, _ = AcademicYear.objects.get_or_create(label=new_year_label)
        elif year_id.isdigit():
            year = AcademicYear.objects.filter(pk=int(year_id)).first()

        # Résolution de la classe
        classroom = None
        if new_class_name:
            classroom, _ = ClassRoom.objects.get_or_create(
                name=new_class_name,
                section=new_class_section,
            )
        elif class_id.isdigit():
            classroom = ClassRoom.objects.filter(pk=int(class_id)).first()

        value, pct_error = parse_percentage(pct_raw)

        if not year:
            error = "Sélectionnez une année scolaire ou saisissez-en une nouvelle."
        elif not classroom:
            error = "Sélectionnez une classe ou saisissez-en une nouvelle."
        elif pct_error:
            error = pct_error
        elif GradeRecord.objects.filter(student=student, classroom=classroom, academic_year=year).exists():
            error = (
                f"Cet élève possède déjà un résultat en {classroom} pour l'année {year}. "
                "Modifiez la note existante depuis sa fiche."
            )
        else:
            try:
                grade = GradeRecord.objects.create(
                    student=student,
                    classroom=classroom,
                    academic_year=year,
                    percentage=value,
                )
            except IntegrityError:
                error = "Ce résultat existe déjà pour cet élève, cette classe et cette année."
            else:
                log_action(
                    request.user, 'create', 'GradeRecord', grade.pk,
                    new_value={
                        'student': student.full_name,
                        'classroom': str(classroom),
                        'academic_year': str(year),
                        'percentage': float(value) if value is not None else None,
                    },
                    object_repr=str(grade),
                )
                messages.success(
                    request,
                    f"Résultat ajouté pour « {student.full_name} » ({classroom}, {year})."
                )
                return redirect(student.get_absolute_url())

    return render(request, 'academics/grade_create.html', {
        'student': student,
        'years': years,
        'classrooms': classrooms,
        'error': error,
        'form_data': form_data,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def grade_reassign(request, pk):
    """Réattribue un résultat d'un élève vers un autre élève."""
    grade = get_object_or_404(
        GradeRecord.objects.select_related('student', 'classroom', 'academic_year'),
        pk=pk,
    )

    if request.method == 'POST':
        target_id = request.POST.get('target_student_id', '').strip()
        try:
            target = Student.objects.get(pk=int(target_id))
        except (ValueError, Student.DoesNotExist):
            messages.error(request, "Élève cible introuvable.")
            return redirect('academics:grade_reassign', pk=pk)

        if target.pk == grade.student_id:
            messages.warning(request, "Ce résultat appartient déjà à cet élève.")
            return redirect(target.get_absolute_url())

        with transaction.atomic():
            locked = (
                GradeRecord.objects
                .select_for_update(of=('self',))
                .select_related('student', 'classroom', 'academic_year')
                .get(pk=grade.pk)
            )
            if GradeRecord.objects.filter(
                student=target,
                classroom=locked.classroom,
                academic_year=locked.academic_year,
            ).exists():
                messages.error(
                    request,
                    f"Impossible : « {target.full_name} » possède déjà un résultat en "
                    f"{locked.classroom} pour l'année {locked.academic_year}."
                )
                return redirect('academics:grade_reassign', pk=pk)

            old_student_id = locked.student_id
            old_student_name = locked.student.full_name
            locked.student = target
            locked.save(update_fields=['student'])

            log_action(
                request.user, 'reassign', 'GradeRecord', locked.pk,
                old_value={
                    'student': old_student_name,
                    'student_id': old_student_id,
                    'classroom': str(locked.classroom),
                    'academic_year': str(locked.academic_year),
                },
                new_value={
                    'student': target.full_name,
                    'student_id': target.pk,
                    'classroom': str(locked.classroom),
                    'academic_year': str(locked.academic_year),
                },
                object_repr=str(locked),
            )

        messages.success(
            request,
            f"Résultat ({grade.classroom}, {grade.academic_year}) réattribué de "
            f"« {old_student_name} » vers « {target.full_name} »."
        )
        return redirect(target.get_absolute_url())

    return render(request, 'academics/grade_reassign.html', {
        'grade': grade,
    })


@editor_required
def grade_reassign_search(request, pk):
    """Endpoint HTMX : recherche d'un élève cible pour la réattribution."""
    grade = get_object_or_404(GradeRecord, pk=pk)
    query = request.GET.get('q', '').strip()
    results = []
    if len(query) >= 2:
        qs = Student.objects.exclude(pk=grade.student_id).annotate(grade_count=Count('grades'))
        results = list(search_students(qs, query)[:15])
    return render(request, 'academics/partials/reassign_picker_results.html', {
        'grade': grade,
        'query': query,
        'results': results,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def grade_change_classroom(request, pk):
    """Change la classe d'un résultat individuel (restreint aux classes de son année scolaire)."""
    grade = get_object_or_404(
        GradeRecord.objects.select_related('student', 'classroom', 'academic_year'),
        pk=pk,
    )
    classrooms = (
        ClassRoom.objects
        .filter(grades__academic_year=grade.academic_year)
        .distinct()
        .order_by('section', 'name')
    )
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url and not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ''

    error = None
    form_data = {'classroom': str(grade.classroom_id)}

    if request.method == 'POST':
        class_id = request.POST.get('classroom', '').strip()
        new_class_name = normalize_label(request.POST.get('new_classroom_name', ''))
        new_class_section = normalize_label(request.POST.get('new_classroom_section', ''))
        form_data = {
            'classroom': class_id,
            'new_classroom_name': new_class_name,
            'new_classroom_section': new_class_section,
        }

        if new_class_name and len(new_class_name) > CLASSROOM_NAME_MAX_LENGTH:
            error = f"Le nom de la classe est trop long (maximum {CLASSROOM_NAME_MAX_LENGTH} caractères)."
        elif len(new_class_section) > CLASSROOM_SECTION_MAX_LENGTH:
            error = f"La section est trop longue (maximum {CLASSROOM_SECTION_MAX_LENGTH} caractères)."
        else:
            target_classroom = None
            if new_class_name:
                target_classroom, _ = ClassRoom.objects.get_or_create(
                    name=new_class_name,
                    section=new_class_section,
                )
            elif class_id.isdigit():
                target_classroom = classrooms.filter(pk=int(class_id)).first()

            if target_classroom is None:
                error = (
                    f"Sélectionnez une classe de l'année {grade.academic_year} "
                    "ou saisissez-en une nouvelle."
                )
            elif target_classroom.pk == grade.classroom_id:
                messages.info(request, "Ce résultat appartient déjà à cette classe.")
                return redirect(next_url or grade.student.get_absolute_url())
            else:
                with transaction.atomic():
                    locked = (
                        GradeRecord.objects
                        .select_for_update(of=('self',))
                        .select_related('student', 'classroom', 'academic_year')
                        .get(pk=grade.pk)
                    )
                    if GradeRecord.objects.filter(
                        student_id=locked.student_id,
                        classroom=target_classroom,
                        academic_year_id=locked.academic_year_id,
                    ).exists():
                        error = (
                            f"Impossible : « {locked.student.full_name} » possède déjà un résultat en "
                            f"{target_classroom} pour l'année {locked.academic_year}."
                        )
                    else:
                        old_classroom_str = str(locked.classroom)
                        locked.classroom = target_classroom
                        locked.save(update_fields=['classroom'])
                        log_action(
                            request.user, 'update', 'GradeRecord', locked.pk,
                            old_value={
                                'classroom': old_classroom_str,
                                'student': locked.student.full_name,
                                'academic_year': str(locked.academic_year),
                            },
                            new_value={
                                'classroom': str(target_classroom),
                                'student': locked.student.full_name,
                                'academic_year': str(locked.academic_year),
                            },
                            object_repr=str(locked),
                        )
                        messages.success(
                            request,
                            f"Classe mise à jour pour « {locked.student.full_name} » ({locked.academic_year}) : "
                            f"{old_classroom_str} → {target_classroom}."
                        )
                        return redirect(next_url or locked.student.get_absolute_url())

    return render(request, 'academics/grade_change_classroom.html', {
        'grade': grade,
        'classrooms': classrooms,
        'error': error,
        'form_data': form_data,
        'next_url': next_url,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def classroom_edit(request, pk):
    """Modifie le nom et/ou la section d'une classe entière (avec fusion optionnelle si doublon)."""
    classroom = get_object_or_404(ClassRoom, pk=pk)
    year_param = (request.POST.get('year') or request.GET.get('year') or '').strip()
    context_year = AcademicYear.objects.filter(pk=int(year_param)).first() if year_param.isdigit() else None
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url and not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ''

    impact = classroom.grades.aggregate(
        total_grades=Count('id'),
        total_years=Count('academic_year', distinct=True),
    )
    if context_year:
        impact['year_grades'] = classroom.grades.filter(academic_year=context_year).count()
        impact['other_years'] = classroom.grades.exclude(academic_year=context_year).values('academic_year').distinct().count()

    error = None
    collision_target = None
    name_input = classroom.name
    section_input = classroom.section

    if request.method == 'POST':
        name_input = normalize_label(request.POST.get('name', ''))
        section_input = normalize_label(request.POST.get('section', ''))
        confirm_merge = request.POST.get('confirm_merge') == '1'

        if not name_input:
            error = "Le nom de la classe est obligatoire."
        elif len(name_input) > CLASSROOM_NAME_MAX_LENGTH:
            error = f"Le nom est trop long (maximum {CLASSROOM_NAME_MAX_LENGTH} caractères)."
        elif len(section_input) > CLASSROOM_SECTION_MAX_LENGTH:
            error = f"La section est trop longue (maximum {CLASSROOM_SECTION_MAX_LENGTH} caractères)."
        else:
            old_pk = classroom.pk
            old_name, old_section = classroom.name, classroom.section
            old_repr = str(classroom)
            try:
                if context_year:
                    outcome = update_classroom_for_year(
                        classroom, context_year, name_input, section_input, merge_if_exists=confirm_merge,
                    )
                else:
                    outcome = update_classroom(
                        classroom, name_input, section_input, merge_if_exists=confirm_merge,
                    )
            except MergeError as exc:
                error = str(exc)
            else:
                status = outcome['status']
                target = outcome['target']

                if status == 'collision':
                    collision_target = target
                    scope_msg = f" pour l'année {context_year}" if context_year else ""
                    error = (
                        f"La classe « {target} » existe déjà{scope_msg}. Cochez la confirmation ci-dessous "
                        f"pour y fusionner les résultats{scope_msg}."
                    )
                elif status == 'unchanged':
                    messages.info(request, "Aucune modification effectuée sur la classe.")
                    if context_year:
                        return redirect(next_url or reverse('dashboard:class_palmares', args=[context_year.pk, target.pk]))
                    return redirect(next_url or reverse('academics:results_index'))
                elif status == 'merged':
                    log_action(
                        request.user, 'merge', 'ClassRoom', old_pk,
                        old_value={
                            'name': old_name,
                            'section': old_section,
                            'academic_year': str(context_year) if context_year else None,
                            'grade_count': impact.get('year_grades', impact['total_grades']),
                        },
                        new_value={
                            'merged_into': str(target),
                            'target_id': target.pk,
                            'moved': outcome['moved'],
                            'conflicts': outcome['conflicts'],
                        },
                        object_repr=old_repr,
                    )
                    scope_label = f" ({context_year})" if context_year else ""
                    messages.success(
                        request,
                        f"Classe « {old_repr} »{scope_label} fusionnée dans « {target} » ({outcome['moved']} résultat(s) transféré(s))."
                    )
                    if outcome['conflicts']:
                        messages.warning(
                            request,
                            f"{len(outcome['conflicts'])} conflit(s) de note résolu(s) (détail dans le journal d'audit)."
                        )
                    if context_year:
                        return redirect(next_url or reverse('dashboard:class_palmares', args=[context_year.pk, target.pk]))
                    return redirect(next_url or reverse('academics:results_index'))
                else:
                    log_action(
                        request.user, 'update', 'ClassRoom', target.pk,
                        old_value={
                            'name': old_name,
                            'section': old_section,
                            'academic_year': str(context_year) if context_year else None,
                        },
                        new_value={'name': target.name, 'section': target.section},
                        object_repr=str(target),
                    )
                    scope_label = f" pour {context_year}" if context_year else ""
                    messages.success(request, f"Classe modifiée{scope_label} : « {old_repr} » → « {target} ».")
                    if context_year:
                        return redirect(next_url or reverse('dashboard:class_palmares', args=[context_year.pk, target.pk]))
                    return redirect(next_url or reverse('academics:results_index'))

    return render(request, 'academics/classroom_edit.html', {
        'classroom': classroom,
        'context_year': context_year,
        'next_url': next_url,
        'impact': impact,
        'name_input': name_input,
        'section_input': section_input,
        'error': error,
        'collision_target': collision_target,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def student_merge(request, pk):
    """Raccourci de fusion depuis une fiche élève : pré-remplit Élève 1 et affiche les suggestions."""
    student = get_object_or_404(
        Student.objects.annotate(grade_count=Count('grades')),
        pk=pk,
    )

    if request.method == 'POST':
        try:
            target = Student.objects.get(pk=int(request.POST.get('target_id', '')))
        except (ValueError, Student.DoesNotExist):
            messages.error(request, "Élève cible introuvable.")
            return redirect('academics:student_merge', pk=pk)

        return _execute_student_merge(
            request, student, target,
            on_error_redirect=lambda: redirect('academics:student_merge', pk=pk),
        )

    candidates = _similar_candidates(student)
    return render(request, 'academics/student_merge_workbench.html', {
        'student': student,
        'student_a': student,
        'student_b': None,
        'candidates': candidates,
        'from_student_page': True,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def student_merge_workbench(request):
    """Atelier libre de fusion de deux élèves au choix avec comparaison côte à côte et conflits."""
    if request.method == 'POST':
        keep = request.POST.get('keep', '').strip()
        a_id = request.POST.get('student_a_id', '').strip()
        b_id = request.POST.get('student_b_id', '').strip()

        try:
            student_a = Student.objects.get(pk=int(a_id))
            student_b = Student.objects.get(pk=int(b_id))
        except (ValueError, Student.DoesNotExist):
            messages.error(request, "Sélectionnez deux élèves valides avant de fusionner.")
            return redirect('academics:student_merge_workbench')

        if keep == 'a':
            source, target = student_b, student_a
        elif keep == 'b':
            source, target = student_a, student_b
        else:
            messages.error(request, "Choisissez le profil à conserver.")
            return redirect(f"{reverse('academics:student_merge_workbench')}?a={student_a.pk}&b={student_b.pk}")

        return _execute_student_merge(
            request, source, target,
            on_error_redirect=lambda: redirect(
                f"{reverse('academics:student_merge_workbench')}?a={student_a.pk}&b={student_b.pk}"
            ),
        )

    a_param = request.GET.get('a', '').strip()
    b_param = request.GET.get('b', '').strip()

    student_a = (
        Student.objects.annotate(grade_count=Count('grades')).filter(pk=int(a_param)).first()
        if a_param.isdigit() else None
    )
    student_b = (
        Student.objects.annotate(grade_count=Count('grades')).filter(pk=int(b_param)).first()
        if b_param.isdigit() else None
    )

    same_student_warning = False
    if student_a and student_b and student_a.pk == student_b.pk:
        student_b = None
        same_student_warning = True

    preview_keep_a = None
    preview_keep_b = None
    candidates = []

    if student_a and student_b:
        preview_keep_a = preview_student_merge(source=student_b, target=student_a)
        preview_keep_b = preview_student_merge(source=student_a, target=student_b)
    elif student_a:
        candidates = _similar_candidates(student_a)
    elif student_b:
        candidates = _similar_candidates(student_b)

    return render(request, 'academics/student_merge_workbench.html', {
        'student_a': student_a,
        'student_b': student_b,
        'preview_keep_a': preview_keep_a,
        'preview_keep_b': preview_keep_b,
        'candidates': candidates,
        'same_student_warning': same_student_warning,
        'from_student_page': False,
    })


@editor_required
def student_merge_search(request):
    """Endpoint HTMX : recherche d'un élève pour le slot A ou B de la fusion."""
    slot = request.GET.get('slot', 'a')
    if slot not in ('a', 'b'):
        slot = 'a'
    other_id = request.GET.get('other', '').strip()
    query = request.GET.get('q', '').strip()

    results = []
    if len(query) >= 2:
        qs = Student.objects.annotate(grade_count=Count('grades'))
        if other_id.isdigit():
            qs = qs.exclude(pk=int(other_id))
        results = list(search_students(qs, query)[:15])

    return render(request, 'academics/partials/merge_picker_results.html', {
        'slot': slot,
        'other_id': other_id if other_id.isdigit() else '',
        'query': query,
        'results': results,
    })


@editor_required
def student_duplicates(request):
    """File d'appariement (zone grise), doublons exacts (même name_key) et paires similaires."""
    pending_reviews = pending_identity_reviews(limit=50)
    pending_reviews_total = count_pending_identity_reviews()
    exact_groups = exact_duplicate_groups(limit=50)
    exact_groups_total = count_exact_duplicate_groups()
    similar_pairs = similar_student_pairs(min_similarity=0.55, limit=30)
    return render(request, 'academics/student_duplicates.html', {
        'pending_reviews': pending_reviews,
        'pending_reviews_total': pending_reviews_total,
        'exact_groups': exact_groups,
        'exact_groups_total': exact_groups_total,
        'similar_pairs': similar_pairs,
    })


@editor_required
@require_POST
def identity_review_reject(request, pk):
    """Marque deux élèves comme distincts (homonymes) pour ne plus les reproposer à la fusion."""
    review = get_object_or_404(
        IdentityReview.objects.select_related('student_low', 'student_high'),
        pk=pk,
    )
    reject_identity_review(review, user=request.user)
    log_action(
        request.user, 'update', 'IdentityReview', review.pk,
        old_value={'status': IdentityReview.STATUS_PENDING},
        new_value={
            'status': IdentityReview.STATUS_REJECTED,
            'student_low': review.student_low.full_name,
            'student_high': review.student_high.full_name,
        },
        object_repr=f"{review.student_low.full_name} ≠ {review.student_high.full_name}",
    )
    if request.htmx:
        response = HttpResponse('')
        return _hx_toast(response, "Profils marqués comme distincts (homonymes mémorisés).", 'info')
    messages.info(
        request,
        f"« {review.student_low.full_name} » et « {review.student_high.full_name} » ont été marqués comme distincts.",
    )
    return redirect('academics:student_duplicates')


@editor_required
@require_http_methods(['POST'])
def grade_verify(request, pk):
    grade = get_object_or_404(
        GradeRecord.objects.select_related('student', 'classroom', 'academic_year'),
        pk=pk,
    )
    grade.is_verified = not grade.is_verified
    grade.verified_by = request.user if grade.is_verified else None
    grade.verified_at = timezone.now() if grade.is_verified else None
    grade.save(update_fields=['is_verified', 'verified_by', 'verified_at'])

    log_action(request.user, 'verify', 'GradeRecord', grade.pk,
               new_value={'is_verified': grade.is_verified},
               object_repr=str(grade))

    response = render(request, 'academics/partials/verify_badge.html', {'grade': grade})
    toast = "Résultat marqué comme vérifié" if grade.is_verified else "Vérification retirée"
    return _hx_toast(response, toast, 'success' if grade.is_verified else 'info')


@editor_required
@require_http_methods(['GET', 'POST'])
def grade_edit_inline(request, pk):
    grade = get_object_or_404(
        GradeRecord.objects.select_related('student', 'classroom', 'academic_year'),
        pk=pk,
    )

    if request.method == 'POST':
        value, error = parse_percentage(request.POST.get('percentage', '').strip())
        if error:
            response = render(request, 'academics/partials/grade_cell.html', {
                'grade': grade, 'error': 'Valeur invalide (0–100)'
            })
            return _hx_toast(response, "Valeur invalide (0–100)", 'error')

        old_value = float(grade.percentage) if grade.percentage is not None else None
        grade.percentage = value
        grade.is_verified = False
        grade.verified_by = None
        grade.verified_at = None
        grade.save(update_fields=['percentage', 'is_verified', 'verified_by', 'verified_at'])

        log_action(request.user, 'update', 'GradeRecord', grade.pk,
                   old_value={'percentage': old_value},
                   new_value={'percentage': float(value) if value is not None else None},
                   object_repr=str(grade))

        response = render(request, 'academics/partials/grade_cell.html', {
            'grade': grade, 'oob_sync': True,
        })
        return _hx_toast(response, "Note mise à jour (à revérifier)")

    # GET → retourner le formulaire d'édition inline
    return render(request, 'academics/partials/grade_edit_form.html', {'grade': grade})


@editor_required
def grade_cell(request, pk):
    """Retourne la cellule en mode lecture (pour annuler une édition inline)."""
    grade = get_object_or_404(GradeRecord, pk=pk)
    return render(request, 'academics/partials/grade_cell.html', {'grade': grade})


@editor_required
@require_http_methods(['DELETE'])
def grade_delete(request, pk):
    grade = get_object_or_404(
        GradeRecord.objects.select_related('student', 'classroom', 'academic_year'),
        pk=pk,
    )
    old_value = {
        'student': grade.student.full_name,
        'classroom': str(grade.classroom),
        'academic_year': str(grade.academic_year),
        'percentage': float(grade.percentage) if grade.percentage is not None else None,
    }
    log_action(request.user, 'delete', 'GradeRecord', grade.pk,
               old_value=old_value, object_repr=str(grade))
    grade.delete()
    response = render(request, 'academics/partials/grade_deleted_row.html')
    return _hx_toast(response, "Résultat supprimé")


@editor_required
@require_http_methods(['GET', 'POST'])
def student_delete(request, pk):
    student = get_object_or_404(Student, pk=pk)
    grade_count = student.grades.count()

    if request.method == 'POST':
        old_value = {
            'full_name': student.full_name,
            'grade_count': grade_count,
        }
        log_action(request.user, 'delete', 'Student', student.pk,
                   old_value=old_value, object_repr=student.full_name)
        student.delete()  # CASCADE supprime aussi les GradeRecords
        messages.success(request, f"L'élève « {student.full_name} » et ses {grade_count} résultat(s) ont été supprimés.")
        return redirect('academics:student_list')

    return render(request, 'academics/student_delete_confirm.html', {
        'student': student,
        'grade_count': grade_count,
    })


@editor_required
@require_http_methods(['GET', 'POST'])
def student_name_edit(request, pk):
    student = get_object_or_404(Student, pk=pk)

    if request.method == 'POST':
        # Même normalisation que Student.save() : majuscules, espaces nettoyés
        new_name = normalize_label(request.POST.get('full_name', ''))
        if not new_name or len(new_name) > NAME_MAX_LENGTH:
            err = (
                'Le nom ne peut pas être vide.' if not new_name
                else f'Le nom est trop long (max {NAME_MAX_LENGTH} caractères).'
            )
            response = render(request, 'academics/partials/student_name_display.html', {
                'student': student,
                'error': err,
            })
            return _hx_toast(response, err, 'error')

        old_name = student.full_name
        old_key = student.name_key
        student.full_name = new_name
        student.save(update_fields=['full_name'])
        if old_key and old_key != student.name_key:
            StudentAlias.objects.get_or_create(
                student=student,
                name_key=old_key,
                defaults={'full_name': old_name, 'source': StudentAlias.SOURCE_RENAME},
            )

        log_action(request.user, 'update', 'Student', student.pk,
                   old_value={'full_name': old_name},
                   new_value={'full_name': new_name},
                   object_repr=new_name)

        duplicate = (
            Student.objects
            .filter(name_key=student.name_key)
            .exclude(pk=student.pk)
            .first()
        )
        response = render(request, 'academics/partials/student_name_display.html', {
            'student': student,
            'oob_breadcrumb': True,
            'duplicate_student': duplicate,
        })
        if duplicate:
            return _hx_toast(response, "Nom mis à jour — doublon potentiel détecté !", 'warning')
        return _hx_toast(response, "Nom mis à jour")

    return render(request, 'academics/partials/student_name_edit_form.html', {'student': student})


@editor_required
def student_name_display(request, pk):
    """Retourne le nom en mode lecture (pour annuler l'édition)."""
    student = get_object_or_404(Student, pk=pk)
    return render(request, 'academics/partials/student_name_display.html', {'student': student})


@editor_required
def results_index(request):
    """Page Résultats : sélecteur année → section → classe."""
    tree = year_class_tree()
    years_list = [{'id': pk, 'label': v['label']} for pk, v in tree.items()]
    return render(request, 'academics/results_index.html', {
        'years_list_json': safe_json(years_list),
        'data_json': safe_json(tree),
    })


@editor_required
def results_table(request, year_pk, class_pk):
    """Partial HTMX : tableau des résultats d'une classe pour une année (avec filtres rapides)."""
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

    return render(request, 'academics/partials/results_table.html', {
        'year': year,
        'classroom': classroom,
        'rows': paginate(request, ranked, RESULTS_PAGE_SIZE),
        'stats': grade_summary(grades),
        'query': query,
        'status_filter': status_filter,
    })


@editor_required
@require_POST
def results_verify_all(request, year_pk, class_pk):
    """Marque comme vérifiés tous les résultats non encore vérifiés d'une classe."""
    year = get_object_or_404(AcademicYear, pk=year_pk)
    classroom = get_object_or_404(ClassRoom, pk=class_pk)

    now = timezone.now()
    updated = GradeRecord.objects.filter(
        academic_year=year,
        classroom=classroom,
        is_verified=False,
    ).update(is_verified=True, verified_by=request.user, verified_at=now)

    if updated:
        log_action(
            request.user, 'verify', 'ClassRoom', classroom.pk,
            new_value={
                'verified_count': updated,
                'classroom': str(classroom),
                'academic_year': year.label,
            },
            object_repr=f"{classroom} — {year}",
        )

    if request.htmx:
        grades = class_grades(year, classroom)
        response = render(request, 'academics/partials/results_table.html', {
            'year': year,
            'classroom': classroom,
            'rows': paginate(request, ranked_grades(grades), RESULTS_PAGE_SIZE),
            'stats': grade_summary(grades),
            'query': '',
            'status_filter': '',
        })
        msg = (
            f"{updated} résultat(s) marqué(s) comme vérifié(s)."
            if updated else "Tous les résultats sont déjà vérifiés."
        )
        return _hx_toast(response, msg, 'success' if updated else 'info')

    if updated:
        messages.success(request, f"{updated} résultat(s) marqué(s) comme vérifié(s).")
    else:
        messages.info(request, "Tous les résultats de cette classe sont déjà vérifiés.")

    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect('dashboard:class_palmares', year_pk=year.pk, class_pk=classroom.pk)
