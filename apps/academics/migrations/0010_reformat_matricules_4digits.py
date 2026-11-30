import re

from django.db import migrations

from apps.academics.matricule import format_matricule

_PADDED_5_RE = re.compile(r'^(\d{4})-0(\d{4})-(\d)$')


def _to_4digits(code):
    if not code:
        return None
    match = _PADDED_5_RE.match(code)
    if not match:
        return None
    year_part, seq_part, _ = match.groups()
    seq = int(seq_part)
    if seq < 1:
        return None
    return format_matricule(int(year_part), seq)


def reformat_to_4digits(apps, schema_editor):
    Student = apps.get_model('academics', 'Student')
    MatriculeRedirect = apps.get_model('academics', 'MatriculeRedirect')

    existing_student_mats = set(
        Student.objects.exclude(matricule__isnull=True).values_list('matricule', flat=True)
    )
    students_batch = []
    for student in Student.objects.exclude(matricule__isnull=True).iterator(chunk_size=1000):
        new_code = _to_4digits(student.matricule)
        if new_code and new_code != student.matricule and new_code not in existing_student_mats:
            existing_student_mats.add(new_code)
            student.matricule = new_code
            students_batch.append(student)
            if len(students_batch) >= 1000:
                Student.objects.bulk_update(students_batch, ['matricule'])
                students_batch.clear()
    if students_batch:
        Student.objects.bulk_update(students_batch, ['matricule'])

    existing_redirs = set(MatriculeRedirect.objects.values_list('old_matricule', flat=True))
    redirs_batch = []
    for redir in MatriculeRedirect.objects.iterator(chunk_size=1000):
        new_code = _to_4digits(redir.old_matricule)
        if new_code and new_code != redir.old_matricule and new_code not in existing_redirs:
            existing_redirs.add(new_code)
            redir.old_matricule = new_code
            redirs_batch.append(redir)
            if len(redirs_batch) >= 1000:
                MatriculeRedirect.objects.bulk_update(redirs_batch, ['old_matricule'])
                redirs_batch.clear()
    if redirs_batch:
        MatriculeRedirect.objects.bulk_update(redirs_batch, ['old_matricule'])


class Migration(migrations.Migration):

    dependencies = [
        ('academics', '0009_backfill_matricules_and_levels'),
    ]

    operations = [
        migrations.RunPython(reformat_to_4digits, migrations.RunPython.noop),
    ]
