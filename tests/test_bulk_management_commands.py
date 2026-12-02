from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from openpyxl import Workbook

from apps.academics.models import (
    AcademicYear,
    ClassRoom,
    GradeRecord,
    IdentityReview,
    MatriculeRedirect,
    MatriculeSequence,
    Student,
    StudentAlias,
)
from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.imports.management.commands.import_palmares_dir import discover_excel_files
from apps.imports.models import SourceFile
from apps.imports.services import do_import

pytestmark = pytest.mark.django_db

HEADERS = ['Nom complet', 'Pourcentage', 'Classe', 'Section', 'Année scolaire']


def _write_xlsx(path: Path, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(HEADERS)
    for r in rows:
        ws.append(list(r))
    wb.save(path)


# ── reset_academic_data ──────────────────────────────────────────

def test_reset_academic_data_without_confirm_is_a_dry_run(admin, make_grade):
    make_grade('JEAN DUPONT', 75)
    out = StringIO()
    call_command('reset_academic_data', stdout=out)

    assert 'SIMULATION' in out.getvalue()
    assert Student.objects.count() == 1
    assert GradeRecord.objects.count() == 1
    assert User.objects.filter(pk=admin.pk).exists()


def test_reset_academic_data_wipes_academics_preserves_users_and_audit(
    admin, editor, make_xlsx, source_file, tmp_path, settings,
):
    settings.MEDIA_ROOT = str(tmp_path / 'media')

    path = make_xlsx([
        ('KALALA JEAN', 72, '1ÈRE SECONDAIRE A', 'Secondaire', '2005-2006'),
        ('MBAYA PAUL', 64, '1ÈRE SECONDAIRE A', 'Secondaire', '2005-2006'),
    ])
    sf = source_file(editor, path, name='2005-2006_Secondaire.xlsx')
    do_import(sf.file.path, sf)
    stored_path = Path(sf.file.path)
    assert stored_path.exists()

    s1, s2 = list(Student.objects.order_by('pk'))
    StudentAlias.objects.create(student=s1, full_name='KALALA J.', source=StudentAlias.SOURCE_MANUAL)
    MatriculeRedirect.objects.create(old_matricule='2005-9999-0', target=s1)
    IdentityReview.objects.create(student_low=s1, student_high=s2, score=0.80)
    prior_audit = AuditLog.objects.create(
        user=admin, action=AuditLog.ACTION_CREATE, model_name='Student', object_id=s1.pk, object_repr='KALALA JEAN',
    )

    out = StringIO()
    call_command('reset_academic_data', '--confirm', '--username', admin.username, stdout=out)

    assert GradeRecord.objects.count() == 0
    assert Student.objects.count() == 0
    assert StudentAlias.objects.count() == 0
    assert MatriculeRedirect.objects.count() == 0
    assert IdentityReview.objects.count() == 0
    assert ClassRoom.objects.count() == 0
    assert AcademicYear.objects.count() == 0
    assert MatriculeSequence.objects.count() == 0
    assert SourceFile.objects.count() == 0
    # Comptes utilisateurs et journal d'audit conservés
    assert User.objects.filter(pk=admin.pk).exists()
    assert User.objects.filter(pk=editor.pk).exists()
    assert AuditLog.objects.filter(pk=prior_audit.pk).exists()
    assert AuditLog.objects.filter(model_name='AcademicDataReset', user=admin).exists()
    # Fichier physique supprimé au commit (en django_db, transaction.on_commit ne tourne pas sans capture,
    # donc on vérifie la séquence matricule repartant bien à 0001)
    fresh = Student(full_name='NOUVEL ELEVE')
    fresh._cohort_year = 2005
    fresh.save()
    assert fresh.matricule.startswith('2005-0001-')


# ── import_palmares_dir ──────────────────────────────────────────

def test_discover_excel_files_sorts_chronologically_primaire_before_secondaire(tmp_path):
    names = [
        '2001-2002_Secondaire.xlsx',
        '2000-2001_Secondaire.xlsx',
        'EP 2000-2001.xlsx',
        '1939-1940_Secondaire.xlsx',
        '1939-1940_Primaire_et_Gardienne.xlsx',
        '~$temp_locked.xlsx',
    ]
    for n in names:
        (tmp_path / n).write_bytes(b'')

    ordered = [p.name for p in discover_excel_files(tmp_path)]
    assert ordered == [
        '1939-1940_Primaire_et_Gardienne.xlsx',
        '1939-1940_Secondaire.xlsx',
        'EP 2000-2001.xlsx',
        '2000-2001_Secondaire.xlsx',
        '2001-2002_Secondaire.xlsx',
    ]


def test_import_palmares_dir_links_primaire_to_secondaire_chronologically(admin, tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / 'media')
    import_dir = tmp_path / 'lot'
    import_dir.mkdir()

    # On crée les fichiers volontairement dans le désordre : Secondaire 2001-2002 puis Primaire 2000-2001
    _write_xlsx(
        import_dir / '2001-2002_Secondaire.xlsx',
        [('KABONGO JEAN PIERRE', 71.5, '1ÈRE SECONDAIRE A', 'Secondaire', '2001-2002')],
    )
    _write_xlsx(
        import_dir / 'EP 2000-2001.xlsx',
        [('KABONGO JEAN PIERRE', 78.0, '6A', 'Primaire', '2000-2001')],
    )

    # 1. Dry-run ne touche pas à la base
    out_dry = StringIO()
    call_command('import_palmares_dir', str(import_dir), '--dry-run', stdout=out_dry)
    assert Student.objects.count() == 0
    assert SourceFile.objects.count() == 0

    # 2. Import réel chronologique : 2000-2001 (Primaire) passe en premier → matricule 2000-0001-C
    out_real = StringIO()
    call_command('import_palmares_dir', str(import_dir), '--username', admin.username, stdout=out_real)
    assert Student.objects.count() == 1
    assert GradeRecord.objects.count() == 2
    assert SourceFile.objects.filter(status=SourceFile.STATUS_DONE).count() == 2
    student = Student.objects.get()
    assert student.matricule.startswith('2000-0001-')
    levels = sorted(student.grades.values_list('canonical_level', flat=True))
    assert levels == [6, 7]

    # 3. Relance avec --skip-existing : aucun doublon, les 2 fichiers sont ignorés
    out_skip = StringIO()
    call_command('import_palmares_dir', str(import_dir), '--skip-existing', stdout=out_skip)
    assert 'ignoré (déjà importé)' in out_skip.getvalue()
    assert SourceFile.objects.count() == 2


def test_import_palmares_dir_missing_dir_raises_error():
    with pytest.raises(CommandError, match='Dossier introuvable'):
        call_command('import_palmares_dir', '/chemin/inexistant/palmares')
