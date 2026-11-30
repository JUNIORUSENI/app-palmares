from django.db import migrations
from django.db.models import Min
from django.utils import timezone

from apps.academics.levels import parse_classroom_level, year_start_from_label
from apps.academics.matricule import MAX_COHORT_YEAR, MIN_COHORT_YEAR, format_matricule
from apps.core.text import phonetic_key


def backfill_forward(apps, schema_editor):
    Student = apps.get_model('academics', 'Student')
    GradeRecord = apps.get_model('academics', 'GradeRecord')
    MatriculeSequence = apps.get_model('academics', 'MatriculeSequence')

    # 1. Niveaux canoniques et filières sur tous les GradeRecord existants
    grades_to_update = []
    for grade in GradeRecord.objects.select_related('classroom', 'academic_year').iterator(chunk_size=1000):
        parsed = parse_classroom_level(
            grade.classroom.name,
            grade.classroom.section,
            year_start_from_label(grade.academic_year.label),
        )
        if grade.canonical_level != parsed.level or grade.canonical_stream != parsed.stream:
            grade.canonical_level = parsed.level
            grade.canonical_stream = parsed.stream
            grades_to_update.append(grade)
            if len(grades_to_update) >= 1000:
                GradeRecord.objects.bulk_update(grades_to_update, ['canonical_level', 'canonical_stream'])
                grades_to_update.clear()
    if grades_to_update:
        GradeRecord.objects.bulk_update(grades_to_update, ['canonical_level', 'canonical_stream'])

    # 2. Clé phonétique + matricules (basés sur l'année de première apparition)
    first_year_by_student = dict(
        GradeRecord.objects.values('student_id')
        .annotate(min_year=Min('academic_year__label'))
        .values_list('student_id', 'min_year')
    )
    seq_counters = dict(MatriculeSequence.objects.values_list('cohort_year', 'last_value'))
    current_year = timezone.now().year

    students_to_update = []
    for student in Student.objects.order_by('pk').iterator(chunk_size=1000):
        changed = False
        new_phon = phonetic_key(student.full_name)
        if student.phonetic_key != new_phon:
            student.phonetic_key = new_phon
            changed = True
        if not student.matricule:
            yr = year_start_from_label(first_year_by_student.get(student.pk))
            if yr is None or not (MIN_COHORT_YEAR <= yr <= MAX_COHORT_YEAR):
                yr = current_year
            seq_counters[yr] = seq_counters.get(yr, 0) + 1
            student.matricule = format_matricule(yr, seq_counters[yr])
            changed = True
        if changed:
            students_to_update.append(student)
            if len(students_to_update) >= 1000:
                Student.objects.bulk_update(students_to_update, ['phonetic_key', 'matricule'])
                students_to_update.clear()
    if students_to_update:
        Student.objects.bulk_update(students_to_update, ['phonetic_key', 'matricule'])

    for yr, val in seq_counters.items():
        MatriculeSequence.objects.update_or_create(cohort_year=yr, defaults={'last_value': val})


class Migration(migrations.Migration):

    dependencies = [
        ('academics', '0008_matricules_and_identity_linkage'),
    ]

    operations = [
        migrations.RunPython(backfill_forward, migrations.RunPython.noop),
    ]
