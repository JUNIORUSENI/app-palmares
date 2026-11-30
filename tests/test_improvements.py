import io
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.http import StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.academics.models import AcademicYear, ClassRoom, GradeRecord, Student
from apps.academics.services import preview_student_merge, search_students
from apps.audit.models import AuditLog
from apps.imports.excel import EXPECTED_COLUMNS, OPTIONAL_COLUMNS
from apps.imports.models import SourceFile
from apps.imports.services import rollback_import

pytestmark = pytest.mark.django_db
ROOT = Path(__file__).resolve().parent.parent


# ── Exports & Politique Zéro-CDN ─────────────────────────────────

def test_export_index_embeds_valid_json_without_escaping(make_grade, as_user, reader):
    make_grade('ALPHA', 80, classroom='7 EB A', section='SECONDAIRE', year='2024-2025')
    page = as_user(reader).get(reverse('exports:export_index')).content.decode()
    assert '&quot;' not in page
    assert 'id="export-data"' in page
    assert '2024-2025' in page


def test_export_index_hides_import_button_from_readers_when_empty(as_user, reader, editor):
    reader_page = as_user(reader).get(reverse('exports:export_index')).content.decode()
    assert reverse('imports:import_upload') not in reader_page
    editor_page = as_user(editor).get(reverse('exports:export_index')).content.decode()
    assert reverse('imports:import_upload') in editor_page


def test_csv_students_uses_streaming_response(make_grade, as_user, reader):
    make_grade('ALPHA', 80)
    response = as_user(reader).get(reverse('exports:csv_students'))
    assert isinstance(response, StreamingHttpResponse)
    content = response.getvalue().decode('utf-8-sig')
    assert 'ALPHA' in content


def test_strict_zero_cdn_across_templates_and_nginx():
    forbidden = (
        'cdn.tailwindcss.com', 'unpkg.com', 'cdn.jsdelivr.net',
        'fonts.googleapis.com', 'fonts.gstatic.com',
    )
    for template in (ROOT / 'templates').rglob('*.html'):
        text = template.read_text(encoding='utf-8')
        for host in forbidden:
            assert host not in text, f'{template.name} charge {host}'

    nginx = (ROOT / 'nginx' / 'nginx.conf').read_text(encoding='utf-8')
    csp = next(line for line in nginx.splitlines() if 'Content-Security-Policy' in line)
    for host in forbidden:
        assert host not in csp
    assert "style-src 'self' 'unsafe-inline';" in csp
    assert "font-src 'self';" in csp


# ── Messages Django & Toasts HTMX ────────────────────────────────

def test_django_messages_are_rendered_in_base_template(make_grade, as_user, editor):
    make_grade('A', 50)
    student = Student.objects.get()
    response = as_user(editor).post(reverse('academics:student_delete', args=[student.pk]), follow=True)
    html = response.content.decode()
    assert 'id="django-messages"' in html
    assert 'supprim' in html


def test_grade_edit_inline_hx_toast_error_and_success(make_grade, as_user, editor):
    grade = make_grade('A', 50, is_verified=True, verified_by=editor)
    client = as_user(editor)

    bad = client.post(reverse('academics:grade_edit_inline', args=[grade.pk]), {'percentage': '999'})
    assert json.loads(bad['HX-Toast'])['type'] == 'error'

    good = client.post(reverse('academics:grade_edit_inline', args=[grade.pk]), {'percentage': '75.5'})
    assert json.loads(good['HX-Toast'])['type'] == 'success'
    body = good.content.decode()
    assert f'id="grade-status-{grade.pk}" hx-swap-oob="true"' in body
    assert f'id="verify-badge-{grade.pk}" hx-swap-oob="true"' in body


# ── Locale fr-fr & OOB HTMX ──────────────────────────────────────

def test_grade_edit_form_uses_dot_decimal_for_html_number_input(make_grade, as_user, editor):
    grade = make_grade('A', Decimal('75.50'))
    html = as_user(editor).get(reverse('academics:grade_edit_inline', args=[grade.pk])).content.decode()
    assert 'value="75.50"' in html
    assert 'value="75,50"' not in html


def test_student_name_edit_updates_breadcrumb_oob_and_detects_duplicate(make_grade, as_user, editor):
    make_grade('DUPONT JEAN', 70)
    make_grade('AUTRE ELEVE', 60)
    other = Student.objects.get(full_name='AUTRE ELEVE')
    dup = Student.objects.get(full_name='DUPONT JEAN')

    response = as_user(editor).post(
        reverse('academics:student_name_edit', args=[other.pk]),
        {'full_name': 'Dupont Jean'},
    )
    html = response.content.decode()
    assert 'id="breadcrumb-student-name" hx-swap-oob="true"' in html
    assert f'?a={other.pk}&b={dup.pk}' in html
    assert json.loads(response['HX-Toast'])['type'] == 'warning'
    assert AuditLog.objects.get(action='update', model_name='Student').object_repr == 'DUPONT JEAN'


# ── Étanchéité RBAC Lecteur & Réponses HTMX ──────────────────────

def test_reader_ui_has_no_editing_controls_on_student_detail(make_grade, as_user, reader):
    grade = make_grade('A', 75)
    html = as_user(reader).get(reverse('academics:student_detail', args=[grade.student.pk])).content.decode()
    assert 'Fusionner doublon' not in html
    assert 'Ajouter un résultat' not in html
    assert 'hx-delete' not in html
    assert reverse('academics:grade_edit_inline', args=[grade.pk]) not in html
    assert reverse('academics:grade_verify', args=[grade.pk]) not in html
    assert reverse('academics:student_name_edit', args=[grade.student.pk]) not in html
    assert reverse('academics:student_delete', args=[grade.student.pk]) not in html
    assert reverse('academics:grade_reassign', args=[grade.pk]) not in html


def test_htmx_forbidden_and_unauthenticated_return_proper_status(make_grade, client, as_user, reader, editor):
    grade = make_grade('A', 50)
    edit_url = reverse('academics:grade_edit_inline', args=[grade.pk])
    stats_url = reverse('dashboard:admin_stats')

    anon = client.get(edit_url, HTTP_HX_REQUEST='true')
    assert anon.status_code == 401
    assert 'HX-Redirect' in anon and 'login' in anon['HX-Redirect']

    forbidden_reader = as_user(reader).post(edit_url, {'percentage': '90'}, HTTP_HX_REQUEST='true')
    assert forbidden_reader.status_code == 403
    assert json.loads(forbidden_reader['HX-Toast'])['type'] == 'error'

    forbidden_editor = as_user(editor).get(stats_url, HTTP_HX_REQUEST='true')
    assert forbidden_editor.status_code == 403
    assert json.loads(forbidden_editor['HX-Toast'])['type'] == 'error'


# ── Recherche unifiée & Omnibox sans N+1 ─────────────────────────

def test_unified_search_handles_inverted_words_accents_and_typos(make_grade):
    make_grade('DUPONT JEAN-CLAUDE', 70)
    make_grade('KABASELE MARIE', 80)

    # Mots inversés + casse + accents
    found_inverted = list(search_students(Student.objects.all(), 'jean dupont'))
    assert [s.full_name for s in found_inverted] == ['DUPONT JEAN-CLAUDE']

    # Faute de frappe (repli pg_trgm)
    found_typo = list(search_students(Student.objects.all(), 'kabasele maria'))
    assert [s.full_name for s in found_typo] == ['KABASELE MARIE']


def test_global_search_has_no_n_plus_one(make_grade, as_user, reader, django_assert_max_num_queries):
    for i in range(15):
        make_grade(f'MUKENDI ELEVE {i:02d}', 65)
    client = as_user(reader)
    with django_assert_max_num_queries(5):
        response = client.get(reverse('dashboard:search') + '?q=MUKENDI')
    assert response.status_code == 200
    assert len(response.context['results']) == 15


# ── Fusion libre à deux élèves & Doublons ────────────────────────

def test_preview_student_merge_reports_moves_and_conflict_rules(make_grade, editor):
    make_grade('DUPONT JEAN', 60, classroom='7 EB A', year='2024-2025')
    make_grade('DUPONT J.', 80, classroom='7 EB A', year='2024-2025', is_verified=True, verified_by=editor)
    make_grade('DUPONT J.', 75, classroom='8 EB A', year='2023-2024')
    target = Student.objects.get(full_name='DUPONT JEAN')
    source = Student.objects.get(full_name='DUPONT J.')

    preview = preview_student_merge(source=source, target=target)
    assert len(preview['to_move']) == 1
    assert len(preview['conflicts']) == 1
    assert preview['conflicts'][0]['winner'] == 'source'  # car source est vérifié


def test_merge_workbench_allows_choosing_either_direction(make_grade, as_user, editor):
    make_grade('PROFIL A', 70, year='2023-2024')
    make_grade('PROFIL B', 80, year='2024-2025')
    a = Student.objects.get(full_name='PROFIL A')
    b = Student.objects.get(full_name='PROFIL B')
    client = as_user(editor)

    # Aperçu côte à côte
    page = client.get(reverse('academics:student_merge_workbench') + f'?a={a.pk}&b={b.pk}')
    assert page.status_code == 200
    assert page.context['preview_keep_a'] is not None
    assert page.context['preview_keep_b'] is not None

    # Choisir de conserver B (absorbe A)
    res = client.post(reverse('academics:student_merge_workbench'), {
        'student_a_id': a.pk,
        'student_b_id': b.pk,
        'keep': 'b',
    })
    assert res.status_code == 302
    assert not Student.objects.filter(pk=a.pk).exists()
    assert Student.objects.get(pk=b.pk).grades.count() == 2


def test_merge_search_and_duplicates_page(make_grade, as_user, editor):
    s1 = Student.objects.create(full_name='KABASELE MARIE')
    s2 = Student.objects.create(full_name='KABASELE MARIE')
    s3 = Student.objects.create(full_name='KABASELE MARIA')
    client = as_user(editor)

    picker = client.get(reverse('academics:student_merge_search') + f'?slot=b&other={s1.pk}&q=KABASELE')
    assert picker.status_code == 200
    returned_ids = [s.pk for s in picker.context['results']]
    assert s1.pk not in returned_ids and s2.pk in returned_ids

    dups = client.get(reverse('academics:student_duplicates'))
    assert dups.status_code == 200
    assert len(dups.context['exact_groups']) == 1
    assert any(
        {p['student_a'].pk, p['student_b'].pk} & {s3.pk}
        for p in dups.context['similar_pairs']
    )


# ── Saisie manuelle & Réattribution ──────────────────────────────

def test_student_create_warns_on_duplicate_and_logs_create(as_user, editor):
    client = as_user(editor)
    res1 = client.post(reverse('academics:student_create'), {'full_name': 'Ndayé Mukendi'})
    assert res1.status_code == 302
    student = Student.objects.get()
    assert student.full_name == 'NDAYÉ MUKENDI'
    assert AuditLog.objects.get(action='create', model_name='Student').object_repr == 'NDAYÉ MUKENDI'

    # Tentative de doublon sans confirmation
    res2 = client.post(reverse('academics:student_create'), {'full_name': 'NDAYE MUKENDI'})
    assert res2.status_code == 200
    assert res2.context['existing_duplicate'] == student
    assert Student.objects.count() == 1

    # Avec confirmation explicite
    res3 = client.post(reverse('academics:student_create'), {
        'full_name': 'NDAYE MUKENDI', 'confirm_duplicate': '1',
    })
    assert res3.status_code == 302
    assert Student.objects.count() == 2


def test_grade_create_and_uniqueness_check(as_user, editor):
    student = Student.objects.create(full_name='KABILA JOSEPH')
    client = as_user(editor)

    res = client.post(reverse('academics:grade_create', args=[student.pk]), {
        'new_year_label': '2025 - 2026',
        'new_classroom_name': '8 EB B',
        'new_classroom_section': 'Secondaire',
        'percentage': '72,5',
    })
    assert res.status_code == 302
    grade = GradeRecord.objects.get()
    assert grade.percentage == Decimal('72.50')
    assert grade.academic_year.label == '2025-2026'
    assert AuditLog.objects.get(action='create', model_name='GradeRecord').object_repr == str(grade)

    # Doublon refusé proprement (pas de 500)
    dup = client.post(reverse('academics:grade_create', args=[student.pk]), {
        'academic_year': grade.academic_year_id,
        'classroom': grade.classroom_id,
        'percentage': '80',
    })
    assert dup.status_code == 200
    assert 'déjà un résultat' in dup.content.decode()
    assert GradeRecord.objects.count() == 1


def test_grade_reassign_transfers_and_blocks_conflicts(make_grade, as_user, editor):
    g1 = make_grade('ELEVE A', 75, classroom='7 EB A', year='2024-2025')
    s_b = Student.objects.create(full_name='ELEVE B')
    client = as_user(editor)

    res = client.post(reverse('academics:grade_reassign', args=[g1.pk]), {'target_student_id': s_b.pk})
    assert res.status_code == 302
    g1.refresh_from_db()
    assert g1.student_id == s_b.pk
    log = AuditLog.objects.get(action='reassign', model_name='GradeRecord')
    assert log.old_value['student'] == 'ELEVE A' and log.new_value['student'] == 'ELEVE B'
    assert log.object_repr

    # Conflit : ELEVE C a déjà une note en 7 EB A / 2024-2025
    g_c = make_grade('ELEVE C', 60, classroom='7 EB A', year='2024-2025')
    conflict = client.post(reverse('academics:grade_reassign', args=[g1.pk]), {'target_student_id': g_c.student_id})
    assert conflict.status_code == 302
    g1.refresh_from_db()
    assert g1.student_id == s_b.pk  # inchangé


def test_results_verify_all_marks_remaining_grades(make_grade, as_user, editor):
    make_grade('A', 70)
    make_grade('B', 80)
    year, room = AcademicYear.objects.get(), ClassRoom.objects.get()
    res = as_user(editor).post(reverse('academics:results_verify_all', args=[year.pk, room.pk]))
    assert res.status_code == 302
    assert GradeRecord.objects.filter(is_verified=True).count() == 2
    assert AuditLog.objects.get(action='verify', model_name='ClassRoom').new_value['verified_count'] == 2


# ── Imports : modèle, AJAX, batch_confirm, polling, rollback ─────

def test_download_excel_template_is_valid_workbook(as_user, editor):
    res = as_user(editor).get(reverse('imports:download_template'))
    assert res.status_code == 200
    assert 'modele_palmares.xlsx' in res['Content-Disposition']
    wb = load_workbook(io.BytesIO(res.content))
    ws = wb.active
    headers = [cell.value for cell in ws[1]]
    assert headers == [*EXPECTED_COLUMNS, *OPTIONAL_COLUMNS]
    assert ws.max_row >= 3


def test_ajax_upload_returns_json_errors_and_redirect(as_user, editor, make_xlsx, upload):
    client = as_user(editor)
    bad = client.post(
        reverse('imports:import_upload'),
        {'file': [upload(make_xlsx([('A', 50, '7 EB A', 'SEC', '2024-2025')]), name='bad.pdf')]},
        HTTP_X_REQUESTED_WITH='XMLHttpRequest',
    )
    assert bad.status_code == 400
    data = bad.json()
    assert data['ok'] is False and len(data['errors']) == 1

    good = client.post(
        reverse('imports:import_upload'),
        {'file': [upload(make_xlsx([('A', 50, '7 EB A', 'SEC', '2024-2025')]), name='ok.xlsx')]},
        HTTP_X_REQUESTED_WITH='XMLHttpRequest',
    )
    assert good.status_code == 200
    assert good.json()['ok'] is True and '/dry-run/' in good.json()['redirect_url']


def test_batch_confirm_imports_all_ready_files_in_batch(as_user, editor, make_xlsx, upload):
    client = as_user(editor)
    f1 = make_xlsx([('A', 70, '7 EB A', 'SEC', '2024-2025')])
    f2 = make_xlsx([('B', 80, '7 EB A', 'SEC', '2024-2025')])
    client.post(reverse('imports:import_upload'), {'file': [upload(f1, 'f1.xlsx'), upload(f2, 'f2.xlsx')]})
    batch_id = SourceFile.objects.first().batch_id

    res = client.post(reverse('imports:batch_confirm', args=[batch_id]))
    assert res.status_code == 302
    assert SourceFile.objects.filter(batch_id=batch_id, status=SourceFile.STATUS_DONE).count() == 2
    assert GradeRecord.objects.count() == 2


def test_import_progress_has_single_polling_element_and_stops_on_terminal_states(as_user, editor, source_file, make_xlsx):
    client = as_user(editor)
    sf = source_file(editor, make_xlsx([('A', 70, '7 EB A', 'SEC', '2024-2025')]), status=SourceFile.STATUS_PENDING)

    # Pending : 1 seul #import-status et polling actif
    pending_html = client.get(reverse('imports:import_progress', args=[sf.pk])).content.decode()
    assert pending_html.count('id="import-status"') == 1
    assert 'hx-trigger="every 2s"' in pending_html

    # Processing : polling actif
    SourceFile.objects.filter(pk=sf.pk).update(status=SourceFile.STATUS_PROCESSING)
    proc_html = client.get(reverse('imports:import_progress', args=[sf.pk])).content.decode()
    assert proc_html.count('id="import-status"') == 1
    assert 'hx-trigger="every 2s"' in proc_html

    # Done : polling arrêté
    SourceFile.objects.filter(pk=sf.pk).update(status=SourceFile.STATUS_DONE)
    done_html = client.get(reverse('imports:import_progress', args=[sf.pk])).content.decode()
    assert 'hx-trigger="every 2s"' not in done_html

    # Error : polling arrêté
    SourceFile.objects.filter(pk=sf.pk).update(status=SourceFile.STATUS_ERROR)
    err_html = client.get(reverse('imports:import_progress', args=[sf.pk])).content.decode()
    assert 'hx-trigger="every 2s"' not in err_html

    # Stale : polling arrêté
    SourceFile.objects.filter(pk=sf.pk).update(
        status=SourceFile.STATUS_PROCESSING,
        updated_at=timezone.now() - timedelta(minutes=15),
    )
    stale_html = client.get(reverse('imports:import_progress', args=[sf.pk])).content.decode()
    assert 'hx-trigger="every 2s"' not in stale_html


def test_rollback_deletes_physical_file_on_disk(editor, source_file, make_xlsx, django_capture_on_commit_callbacks):
    sf = source_file(editor, make_xlsx([('A', 70, '7 EB A', 'SEC', '2024-2025')]))
    path = Path(sf.file.path)
    assert path.exists()

    with django_capture_on_commit_callbacks(execute=True):
        rollback_import(sf)

    assert not path.exists()


# ── Audit, Dashboard, Stats & Mot de passe ───────────────────────

def test_audit_log_search_and_french_labels(admin, as_user):
    AuditLog.objects.create(
        user=admin, action='verify', model_name='GradeRecord', object_id=1,
        object_repr='DUPONT JEAN — 7 EB A', new_value={'is_verified': True},
    )
    html = as_user(admin).get(reverse('dashboard:audit_log') + '?q=DUPONT').content.decode()
    assert 'Résultat' in html
    assert 'Marqué comme vérifié' in html
    assert 'Réinitialiser' in html


def test_year_dashboard_handles_ungraded_only_year(make_grade, as_user, editor):
    make_grade('SANS NOTE', None)
    year = AcademicYear.objects.get()
    html = as_user(editor).get(reverse('dashboard:year_dashboard', args=[year.pk])).content.decode()
    assert 'width: %' not in html
    assert 'width: 0%' in html


def test_admin_stats_includes_quality_and_year_summary(make_grade, as_user, admin):
    make_grade('A', 80, is_verified=True, verified_by=admin)
    make_grade('B', None)
    res = as_user(admin).get(reverse('dashboard:admin_stats'))
    assert res.status_code == 200
    assert res.context['quality']['verified_grades'] == 1
    assert res.context['quality']['ungraded_grades'] == 1
    assert len(res.context['year_summary']) == 1


def test_password_change_page_renders_for_authenticated_user(as_user, reader):
    res = as_user(reader).get(reverse('password_change'))
    assert res.status_code == 200
    assert 'Changer le mot de passe' in res.content.decode()


# ── Modification de classe (classe entière & résultat individuel) ─

def test_classroom_edit_renames_and_recomputes_canonical_levels(make_grade, as_user, editor, reader):
    grade = make_grade('KABILA JOSEPH', 75, classroom='CLASSE INCONNUE', section='SECONDAIRE', year='2024-2025')
    assert grade.canonical_level is None
    room = grade.classroom
    url = reverse('academics:classroom_edit', args=[room.pk])

    # Lecteur refusé
    assert as_user(reader).get(url).status_code == 302

    # Éditeur renomme vers 7 EB A -> niveau canonique recalculé à 7
    res = as_user(editor).post(url, {
        'name': '7 EB A',
        'section': 'SECONDAIRE',
        'year': str(grade.academic_year_id),
    })
    assert res.status_code == 302
    room.refresh_from_db()
    grade.refresh_from_db()
    assert room.name == '7 EB A' and room.section == 'SECONDAIRE'
    assert grade.canonical_level == 7
    assert AuditLog.objects.filter(action='update', model_name='ClassRoom', object_id=room.pk).exists()


def test_classroom_edit_collision_warns_then_merges_on_confirmation(make_grade, as_user, editor):
    g1 = make_grade('ALPHA', 70, classroom='7EB/A', section='SECONDAIRE', year='2024-2025')
    g2 = make_grade('BETA', 80, classroom='7 EB A', section='SECONDAIRE', year='2024-2025')
    source_room, target_room = g1.classroom, g2.classroom
    url = reverse('academics:classroom_edit', args=[source_room.pk])

    # Sans confirmation : avertissement, aucune fusion
    res_warn = as_user(editor).post(url, {'name': '7 EB A', 'section': 'SECONDAIRE'})
    assert res_warn.status_code == 200
    assert ClassRoom.objects.filter(pk=source_room.pk).exists()
    assert 'existe déjà' in res_warn.content.decode()

    # Avec confirmation : fusion dans target_room
    res_merge = as_user(editor).post(url, {
        'name': '7 EB A', 'section': 'SECONDAIRE', 'confirm_merge': '1',
        'year': str(g1.academic_year_id),
    })
    assert res_merge.status_code == 302
    assert not ClassRoom.objects.filter(pk=source_room.pk).exists()
    assert GradeRecord.objects.filter(classroom=target_room).count() == 2
    assert AuditLog.objects.filter(action='merge', model_name='ClassRoom', object_id=source_room.pk).exists()


def test_classroom_edit_scoped_to_current_year_leaves_other_years_untouched(make_grade, as_user, editor):
    g_old = make_grade('ANCIEN ELEVE', 68, classroom='7 EB A', section='SECONDAIRE', year='2023-2024')
    g_cur = make_grade('NOUVEL ELEVE', 76, classroom='7 EB A', section='SECONDAIRE', year='2024-2025')
    old_room = g_cur.classroom
    url = reverse('academics:classroom_edit', args=[old_room.pk])

    res = as_user(editor).post(url, {
        'name': '7 EB A BIS',
        'section': 'SECONDAIRE',
        'year': str(g_cur.academic_year_id),
    })
    assert res.status_code == 302
    g_old.refresh_from_db()
    g_cur.refresh_from_db()
    # L'année précédente 2023-2024 est restée intacte
    assert g_old.classroom.name == '7 EB A'
    # Seule l'année courante 2024-2025 a été modifiée
    assert g_cur.classroom.name == '7 EB A BIS'
    assert g_cur.canonical_level == 7


def test_grade_change_classroom_restricts_to_same_year_and_blocks_duplicate(make_grade, as_user, editor, reader):
    g1 = make_grade('KABONGO JEAN', 72, classroom='7 EB A', section='SECONDAIRE', year='2024-2025')
    # Classe de la MÊME année 2024-2025
    g_peer = make_grade('AUTRE ELEVE', 65, classroom='8 EB B', section='SECONDAIRE', year='2024-2025')
    room_same_year = g_peer.classroom
    # Classe d'une AUTRE année (1999-2000) -> ne doit pas être proposée ni acceptée
    g_other_yr = make_grade('ELEVE 1999', 60, classroom='3ÈME SCIENTIFIQUE A', section='SECONDAIRE', year='1999-2000')
    room_other_year = g_other_yr.classroom

    url = reverse('academics:grade_change_classroom', args=[g1.pk])

    # Lecteur refusé
    assert as_user(reader).get(url).status_code == 302

    # La liste déroulante n'affiche QUE les classes de 2024-2025
    html = as_user(editor).get(url).content.decode()
    assert '8 EB B' in html
    assert '3ÈME SCIENTIFIQUE A' not in html

    # Tenter de soumettre l'ID d'une classe d'une autre année est rejeté
    res_other = as_user(editor).post(url, {'classroom': str(room_other_year.pk)})
    assert res_other.status_code == 200
    assert '2024-2025' in res_other.content.decode()

    # Déplacement vers une classe de la même année (recalcul canonical_level 7 -> 8)
    res = as_user(editor).post(url, {'classroom': str(room_same_year.pk)})
    assert res.status_code == 302
    g1.refresh_from_db()
    assert g1.classroom_id == room_same_year.pk
    assert g1.canonical_level == 8
    assert AuditLog.objects.filter(action='update', model_name='GradeRecord', object_id=g1.pk).exists()

    # Déplacement avec création d'une nouvelle classe
    res2 = as_user(editor).post(url, {
        'new_classroom_name': '1 HUMANITÉ SCIENTIFIQUE',
        'new_classroom_section': 'SECONDAIRE',
    })
    assert res2.status_code == 302
    g1.refresh_from_db()
    assert g1.classroom.name == '1 HUMANITÉ SCIENTIFIQUE'
    assert g1.canonical_level == 9

    # Blocage si l'élève a déjà un résultat dans la classe cible la même année
    GradeRecord.objects.create(
        student=g1.student, classroom=room_same_year, academic_year=g1.academic_year, percentage=60,
    )
    res_dup = as_user(editor).post(url, {'classroom': str(room_same_year.pk)})
    assert res_dup.status_code == 200
    assert 'possède déjà un résultat' in res_dup.content.decode()

