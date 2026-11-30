"""Tests complets du système de matricules (YYYY-NNNNN-C, Damm), des niveaux canoniques (0..12)
et du moteur d'appariement d'identité (Record Linkage)."""
import csv
import io

import pytest
from django.core.management import call_command
from django.urls import reverse

from apps.academics.levels import parse_classroom_level
from apps.academics.matricule import (
    allocate_matricule, damm_check_digit, format_matricule,
    is_valid_matricule, looks_like_matricule, normalize_matricule,
)
from apps.academics.models import (
    AcademicYear, ClassRoom, GradeRecord, IdentityReview,
    MatriculeRedirect, Student, StudentAlias,
)
from apps.academics.services import (
    merge_students, resolve_student_by_matricule, search_students,
    similar_student_pairs,
)
from apps.audit.models import AuditLog
from apps.core.text import phonetic_key
from apps.imports.services import do_import, dry_run, rollback_import

pytestmark = pytest.mark.django_db


def _parse_csv(response):
    raw = response.getvalue() if getattr(response, 'streaming', False) else response.content
    return list(csv.reader(io.StringIO(raw.decode('utf-8-sig')), delimiter=';'))


# ── Algorithme de Damm & Matricule YYYY-NNNNN-C ──────────────────

def test_damm_detects_all_single_digit_and_adjacent_transposition_errors():
    mat = format_matricule(2024, 42)
    assert mat.startswith('2024-0042-')
    assert is_valid_matricule(mat)
    digits = mat.replace('-', '')

    # 100 % des erreurs d'un seul chiffre sont détectées
    for i, ch in enumerate(digits):
        for alt in '0123456789':
            if alt != ch:
                mutated = digits[:i] + alt + digits[i + 1:]
                assert not is_valid_matricule(mutated), f"Erreur simple non détectée à l'index {i}"

    # 100 % des inversions de deux chiffres adjacents différents sont détectées
    for i in range(len(digits) - 1):
        if digits[i] != digits[i + 1]:
            swapped = digits[:i] + digits[i + 1] + digits[i] + digits[i + 2:]
            assert not is_valid_matricule(swapped), f"Inversion adjacente non détectée à l'index {i}"


def test_normalize_and_looks_like_matricule():
    mat = format_matricule(1967, 105)
    compact = mat.replace('-', '')
    spaced = mat.replace('-', ' ')
    assert normalize_matricule(compact) == mat
    assert normalize_matricule(spaced) == mat
    assert looks_like_matricule(compact)
    assert is_valid_matricule(compact)
    assert not looks_like_matricule('KABONGO JEAN')
    assert not is_valid_matricule('1800-0001-' + damm_check_digit('18000001'))


def test_allocate_matricule_is_sequential_per_cohort_year():
    m1 = allocate_matricule(2024)
    m2 = allocate_matricule(2024)
    m_old = allocate_matricule(1967)
    assert m1.startswith('2024-0001-')
    assert m2.startswith('2024-0002-')
    assert m_old.startswith('1967-0001-')
    assert all(is_valid_matricule(m) for m in (m1, m2, m_old))


def test_migration_0010_reformats_5digit_matricules_to_4digits():
    import importlib
    from django.apps import apps as django_apps

    mig = importlib.import_module('apps.academics.migrations.0010_reformat_matricules_4digits')
    s = Student.objects.create(full_name='TEST REFORMAT')
    old_5 = '2024-00007-' + damm_check_digit('202400007')
    Student.objects.filter(pk=s.pk).update(matricule=old_5)

    mig.reformat_to_4digits(django_apps, None)
    s.refresh_from_db()
    assert s.matricule == format_matricule(2024, 7)
    assert s.matricule.startswith('2024-0007-')
    assert is_valid_matricule(s.matricule)


def test_student_save_auto_assigns_immutable_matricule_and_phonetic_key():
    s = Student.objects.create(full_name='Tshipamba Phillipe')
    original_mat = s.matricule
    assert is_valid_matricule(original_mat)
    assert s.phonetic_key == phonetic_key('TCHIPAMBA FILIPE')

    s.full_name = 'Tshipamba Philippe'
    s.save(update_fields=['full_name'])
    s.refresh_from_db()
    assert s.matricule == original_mat


# ── Échelle canonique des niveaux (0..12) ────────────────────────

@pytest.mark.parametrize('cls, sec, year, expected_level', [
    ('GARDIENNE A', 'PRIMAIRE', 1995, 0),
    ('3E GARDIENNE B', 'SECONDAIRE', 1963, 0),
    ('1A', 'PRIMAIRE', 2015, 1),
    ('6° ANNÉE B', 'PRIMAIRE', 1967, 6),
    ('6ME C', 'PRIMAIRE', 1984, 6),
    ('SECTION PRÉPARATOIRE 3E ANNÉE A', 'SECONDAIRE', 1961, 3),
    ('DERDEJAAR', 'SECONDAIRE', 1957, 3),
    ('CLASSE DE SIXIÈME', 'SECONDAIRE', 1945, 7),
    ('ZESDELATIJNSE', 'SECONDAIRE', 1956, 7),
    ('QUATRIÈME GRÉCO-LATINE', 'SECONDAIRE', 1958, 9),
    ('SECONDEGRÉCO-LATINE', 'SECONDAIRE', 1963, 11),
    ('RHÉTORIQUE GRÉCO-LATINE', 'SECONDAIRE', 1958, 12),
    ("CYCLE D'ORIENTATION 1°B", 'SECONDAIRE', 1975, 7),
    ("CYCLE D’ORIENTATION 2ºC", 'SECONDAIRE', 1975, 8),
    ('LÈREANNEE SECONDAIRE F', 'SECONDAIRE', 1997, 7),
    ('VOLITÉRAIRE (OPTION LATIN-PHILOSOPHIE)', 'SECONDAIRE', 1970, 11),
    ('6º SCIENTIFIQUE (OPTION : BIO-)', 'SECONDAIRE', 1975, 12),
    ('QUATRIÈME HUMANITÉ PÉDAGOGIQUE', 'SECONDAIRE', 2016, 10),
    ('7EB/A', 'SECONDAIRE', 2018, 7),
    ('8IÈME EB H', 'SECONDAIRE', 2019, 8),
    ('1 HUMANITE COMMERCIALE ET GESTION', 'SECONDAIRE', 2020, 9),
    ('3IÈME COM. ET GESTION', 'SECONDAIRE', 2019, 9),
    ('4E HUMANITÉ SCIENTIFIQUE', 'SECONDAIRE', 2022, 12),
])
def test_canonical_level_parser_covers_all_historical_regimes(cls, sec, year, expected_level):
    parsed = parse_classroom_level(cls, sec, year)
    assert parsed.level == expected_level


def test_grade_record_save_populates_canonical_level_and_stream(make_grade):
    grade = make_grade('KABILA JOSEPH', 75, classroom='4E HUMANITÉ SCIENTIFIQUE', section='SECONDAIRE', year='2023-2024')
    assert grade.canonical_level == 12
    assert grade.canonical_stream == 'SCIENTIFIQUE'


# ── Record Linkage dans l'import Excel ───────────────────────────

def test_import_auto_links_primaire_to_secondaire_with_one_letter_typo(editor, source_file, make_xlsx):
    sf1 = source_file(editor, make_xlsx([('TSHIPAMBA MUYEMBI', 74, '6E', 'PRIMAIRE', '2014-2015')]))
    do_import(sf1.file.path, sf1)
    assert Student.objects.count() == 1
    student = Student.objects.get()
    assert student.matricule.startswith('2014-')

    # Année suivante : variante phonétique / faute 1 lettre en 1re Secondaire (niv. 6 -> 7)
    sf2 = source_file(editor, make_xlsx([('TCHIPAMBA MUYEMBI', 68, '1ÈRE ANNÉE SECONDAIRE B', 'SECONDAIRE', '2015-2016')]))
    rep = do_import(sf2.file.path, sf2)

    assert Student.objects.count() == 1
    assert rep['matched_auto'] == 1
    assert GradeRecord.objects.filter(student=student).count() == 2
    assert StudentAlias.objects.filter(student=student, source=StudentAlias.SOURCE_AUTO_LINK).exists()


def test_import_splits_intra_year_homonyms_into_distinct_matricules(editor, source_file, make_xlsx):
    path = make_xlsx([
        ('KABONGO JEAN', 70, '7 EB A', 'SECONDAIRE', '2024-2025'),
        ('KABONGO JEAN', 62, '7 EB B', 'SECONDAIRE', '2024-2025'),
    ])
    report = dry_run(path)
    assert report['new_students'] == 2
    assert report['to_create'] == 2

    sf = source_file(editor, path)
    result = do_import(sf.file.path, sf)
    assert result['created'] == 2
    assert Student.objects.filter(name_key='KABONGO JEAN').count() == 2
    mats = list(Student.objects.values_list('matricule', flat=True))
    assert len(set(mats)) == 2


def test_import_never_merges_two_generations_apart(editor, source_file, make_xlsx):
    sf1 = source_file(editor, make_xlsx([('MUKENDI PAUL', 65, 'QUATRIÈME MODERNE', 'SECONDAIRE', '1962-1963')]))
    do_import(sf1.file.path, sf1)

    sf2 = source_file(editor, make_xlsx([('MUKENDI PAUL', 71, '1 HUMANITÉ SCIENTIFIQUE', 'SECONDAIRE', '2021-2022')]))
    do_import(sf2.file.path, sf2)

    assert Student.objects.filter(name_key='MUKENDI PAUL').count() == 2
    years = sorted(s.matricule[:4] for s in Student.objects.all())
    assert years == ['1962', '2021']


def test_import_sends_partial_name_match_to_grey_zone_review_and_rollback_cleans_it(editor, source_file, make_xlsx):
    sf1 = source_file(editor, make_xlsx([('MUKENDI JEAN', 72, '6D', 'PRIMAIRE', '2014-2015')]))
    do_import(sf1.file.path, sf1)

    sf2 = source_file(editor, make_xlsx([('MUKENDI JEAN PIERRE', 66, '1ÈRE ANNÉE SECONDAIRE C', 'SECONDAIRE', '2015-2016')]))
    dry = dry_run(sf2.file.path)
    assert dry['pending_reviews'] == 1

    res = do_import(sf2.file.path, sf2)
    assert res['pending_reviews'] == 1
    assert Student.objects.count() == 2
    assert IdentityReview.objects.filter(status=IdentityReview.STATUS_PENDING, source_file=sf2).count() == 1

    rollback_import(sf2)
    assert IdentityReview.objects.count() == 0


def test_import_with_optional_matricule_column_handles_valid_redirected_and_invalid(editor, source_file, make_xlsx):
    s_old = Student.objects.create(full_name='ANCIEN NOM')
    s_new = Student.objects.create(full_name='NOM CONSERVE')
    old_mat = s_old.matricule
    merge_students(s_old, s_new, user=editor)

    bad_mat = '2024-0001-9' if not is_valid_matricule('2024-0001-9') else '2024-0001-8'
    unknown_mat = format_matricule(2030, 9999)

    path = make_xlsx(
        [
            ('NOM CHANGE EN EXCEL', 81, '7 EB A', 'SECONDAIRE', '2024-2025', old_mat),
            ('MAUVAIS CHECK', 70, '7 EB A', 'SECONDAIRE', '2024-2025', bad_mat),
            ('INCONNU EN BASE', 65, '7 EB A', 'SECONDAIRE', '2024-2025', unknown_mat),
        ],
        headers=['Nom complet', 'Pourcentage', 'Classe', 'Section', 'Année scolaire', 'Matricule'],
    )
    dry = dry_run(path)
    assert dry['matched_by_matricule'] == 1
    assert dry['error_rows'] == 2
    assert any('Matricule invalide' in e for e in dry['errors'])
    assert any('Matricule inconnu' in e for e in dry['errors'])

    sf = source_file(editor, path)
    res = do_import(sf.file.path, sf)
    assert res['matched_by_matricule'] == 1
    assert res['created'] == 1
    assert GradeRecord.objects.get(student=s_new).percentage == 81


# ── Fusions en chaîne, redirections, alias, recherche & UI ───────

def test_chained_merge_flattens_matricule_redirects_and_search_resolves_them(editor):
    a = Student.objects.create(full_name='ALPHA UN')
    b = Student.objects.create(full_name='ALPHA DEUX')
    c = Student.objects.create(full_name='ALPHA TROIS')
    mat_a, mat_b = a.matricule, b.matricule

    merge_students(a, b, user=editor)
    merge_students(b, c, user=editor)

    # Redirection en 1 seul saut vers C
    assert MatriculeRedirect.objects.get(old_matricule=mat_a).target_id == c.pk
    assert MatriculeRedirect.objects.get(old_matricule=mat_b).target_id == c.pk

    resolved, redirected = resolve_student_by_matricule(mat_a)
    assert resolved.pk == c.pk and redirected is True

    # Recherche par ancien matricule (avec ou sans tirets) et par ancien nom retrouve C
    assert list(search_students(Student.objects.all(), mat_a)) == [c]
    assert list(search_students(Student.objects.all(), mat_a.replace('-', ''))) == [c]
    assert list(search_students(Student.objects.all(), 'ALPHA UN')) == [c]


def test_rename_preserves_old_name_as_alias_for_search(as_user, editor):
    s = Student.objects.create(full_name='KASONGO PIERRE')
    res = as_user(editor).post(
        reverse('academics:student_name_edit', args=[s.pk]),
        {'full_name': 'KASONGO PIERRE JUNIOR'},
    )
    assert res.status_code == 200
    assert StudentAlias.objects.filter(student=s, source=StudentAlias.SOURCE_RENAME, name_key='KASONGO PIERRE').exists()
    assert list(search_students(Student.objects.all(), 'KASONGO PIERRE')) == [s]


def test_identity_review_reject_view_rbac_and_persistence(as_user, reader, editor):
    a = Student.objects.create(full_name='KABONGO MUKENDI')
    b = Student.objects.create(full_name='KABONGO MUKENDY')
    low_id, high_id = IdentityReview.canonical_ids(a.pk, b.pk)
    review = IdentityReview.objects.create(
        student_low_id=low_id, student_high_id=high_id,
        score=0.88, signals={'trajectory_note': 'Test'},
    )
    url = reverse('academics:identity_review_reject', args=[review.pk])

    # Un lecteur est bloqué (403 en HTMX)
    res_reader = as_user(reader).post(url, HTTP_HX_REQUEST='true')
    assert res_reader.status_code == 403

    # Un éditeur peut rejeter : mémorisé et exclu des paires similaires
    res_editor = as_user(editor).post(url, HTTP_HX_REQUEST='true')
    assert res_editor.status_code == 200
    review.refresh_from_db()
    assert review.status == IdentityReview.STATUS_REJECTED
    assert AuditLog.objects.filter(model_name='IdentityReview', object_id=review.pk).exists()
    assert similar_student_pairs(min_similarity=0.5) == []


# ── Commandes d'administration & Exports ─────────────────────────

def test_backfill_and_scan_management_commands():
    y1 = AcademicYear.objects.create(label='2014-2015')
    y2 = AcademicYear.objects.create(label='2015-2016')
    c1 = ClassRoom.objects.create(name='6E', section='PRIMAIRE')
    c2 = ClassRoom.objects.create(name='1ÈRE ANNÉE SECONDAIRE A', section='SECONDAIRE')

    s1 = Student.objects.create(full_name='MUMBA KASHALA')
    s2 = Student.objects.create(full_name='MUMBA KACHALA')
    GradeRecord.objects.create(student=s1, classroom=c1, academic_year=y1, percentage=70)
    GradeRecord.objects.create(student=s2, classroom=c2, academic_year=y2, percentage=65)

    # Simuler d'anciennes données sans matricule / phonetic_key / canonical_level
    Student.objects.update(matricule=None, phonetic_key='')
    GradeRecord.objects.update(canonical_level=None, canonical_stream='')

    call_command('backfill_matricules')
    s1.refresh_from_db()
    s2.refresh_from_db()
    assert s1.matricule.startswith('2014-') and is_valid_matricule(s1.matricule)
    assert s2.matricule.startswith('2015-') and is_valid_matricule(s2.matricule)
    assert s1.phonetic_key == s2.phonetic_key
    assert set(GradeRecord.objects.values_list('canonical_level', flat=True)) == {6, 7}

    call_command('scan_identity_links')
    assert IdentityReview.objects.filter(status=IdentityReview.STATUS_PENDING).count() == 1


def test_exports_include_matricule_and_canonical_level(make_grade, as_user, reader):
    grade = make_grade('KABILA JOSEPH', 78, classroom='7 EB A', section='SECONDAIRE', year='2024-2025')
    student = grade.student
    client = as_user(reader)

    csv_pal = _parse_csv(client.get(reverse('exports:csv_palmares', args=[grade.academic_year_id, grade.classroom_id])))
    assert csv_pal[0][-1] == 'Matricule'
    assert csv_pal[1][-1] == student.matricule

    csv_stu = _parse_csv(client.get(reverse('exports:csv_students')))
    assert csv_stu[0][-2:] == ['Matricule', 'Niveau']
    assert csv_stu[1][-2:] == [student.matricule, '7']

    pdf_stu = client.get(reverse('exports:pdf_student', args=[student.pk]))
    assert pdf_stu.status_code == 200 and pdf_stu.content.startswith(b'%PDF')

    # La fiche élève affiche le matricule
    detail_html = client.get(reverse('academics:student_detail', args=[student.pk])).content.decode()
    assert student.matricule in detail_html


def test_student_url_by_matricule_renders_redirects_and_404(make_grade, as_user, editor, reader):
    grade = make_grade('KABILA JOSEPH', 78, classroom='7 EB A', section='SECONDAIRE', year='2024-2025')
    target = grade.student
    source = Student.objects.create(full_name='KABILA JOSEF')
    old_mat = source.matricule
    merge_students(source, target, user=editor)

    client = as_user(reader)
    # 1. URL canonique par matricule : /academics/students/2024-00001-C/
    expected_url = reverse('academics:student_by_matricule', args=[target.matricule])
    assert target.get_absolute_url() == expected_url
    assert target.matricule in expected_url
    res = client.get(target.get_absolute_url())
    assert res.status_code == 200
    assert target.matricule in res.content.decode()

    # 2. Ancien matricule fusionné → redirige vers le matricule conservé
    res_old = client.get(reverse('academics:student_by_matricule', args=[old_mat]))
    assert res_old.status_code == 302
    assert res_old.url == target.get_absolute_url()

    # 3. Matricule saisi sans tirets → redirige vers le format canonique
    res_compact = client.get(reverse('academics:student_detail', args=[int(target.matricule.replace('-', ''))]))
    assert res_compact.status_code == 302
    assert res_compact.url == target.get_absolute_url()

    # 4. Matricule inexistant → 404
    unknown = format_matricule(2031, 9999)
    assert client.get(reverse('academics:student_by_matricule', args=[unknown])).status_code == 404

    # 5. Le palmarès de classe affiche le matricule et pointe vers l'URL canonique
    pal_html = as_user(editor).get(
        reverse('dashboard:class_palmares', args=[grade.academic_year_id, grade.classroom_id])
    ).content.decode()
    assert target.matricule in pal_html
    assert target.get_absolute_url() in pal_html

