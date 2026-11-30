"""Commande d'administration : attribue les matricules manquants et recalcule clés phonétiques & niveaux canoniques."""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Min
from django.utils import timezone

from apps.academics.levels import parse_classroom_level, year_start_from_label
from apps.academics.matricule import MAX_COHORT_YEAR, MIN_COHORT_YEAR, format_matricule
from apps.academics.models import GradeRecord, MatriculeSequence, Student
from apps.core.text import phonetic_key


class Command(BaseCommand):
    help = (
        "Attribue les matricules (YYYY-NNNNN-C) aux élèves qui n'en ont pas encore, "
        "et recalcule les clés phonétiques et niveaux canoniques (0..12)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help="Simule l'opération sans rien écrire en base.",
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']

        grades_changed = 0
        students_matricule = 0
        students_phonetic = 0

        first_year_by_student = dict(
            GradeRecord.objects.values('student_id')
            .annotate(min_year=Min('academic_year__label'))
            .values_list('student_id', 'min_year')
        )
        current_year = timezone.now().year

        with transaction.atomic():
            seq_counters = dict(
                MatriculeSequence.objects.select_for_update().values_list('cohort_year', 'last_value')
            )

            grades_batch = []
            for grade in GradeRecord.objects.select_related('classroom', 'academic_year').iterator(chunk_size=1000):
                parsed = parse_classroom_level(
                    grade.classroom.name,
                    grade.classroom.section,
                    year_start_from_label(grade.academic_year.label),
                )
                if grade.canonical_level != parsed.level or grade.canonical_stream != parsed.stream:
                    grade.canonical_level = parsed.level
                    grade.canonical_stream = parsed.stream
                    grades_changed += 1
                    if not dry_run:
                        grades_batch.append(grade)
                        if len(grades_batch) >= 1000:
                            GradeRecord.objects.bulk_update(grades_batch, ['canonical_level', 'canonical_stream'])
                            grades_batch.clear()
            if grades_batch and not dry_run:
                GradeRecord.objects.bulk_update(grades_batch, ['canonical_level', 'canonical_stream'])

            students_batch = []
            for student in Student.objects.order_by('pk').iterator(chunk_size=1000):
                changed = False
                new_phon = phonetic_key(student.full_name)
                if student.phonetic_key != new_phon:
                    student.phonetic_key = new_phon
                    students_phonetic += 1
                    changed = True
                if not student.matricule:
                    yr = year_start_from_label(first_year_by_student.get(student.pk))
                    if yr is None or not (MIN_COHORT_YEAR <= yr <= MAX_COHORT_YEAR):
                        yr = current_year
                    seq_counters[yr] = seq_counters.get(yr, 0) + 1
                    student.matricule = format_matricule(yr, seq_counters[yr])
                    students_matricule += 1
                    changed = True
                if changed and not dry_run:
                    students_batch.append(student)
                    if len(students_batch) >= 1000:
                        Student.objects.bulk_update(students_batch, ['phonetic_key', 'matricule'])
                        students_batch.clear()
            if students_batch and not dry_run:
                Student.objects.bulk_update(students_batch, ['phonetic_key', 'matricule'])

            if not dry_run:
                for yr, val in seq_counters.items():
                    MatriculeSequence.objects.update_or_create(cohort_year=yr, defaults={'last_value': val})

        prefix = "[SIMULATION] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Terminé : {students_matricule} matricule(s) attribué(s), "
                f"{students_phonetic} clé(s) phonétique(s) mise(s) à jour, "
                f"{grades_changed} niveau(x) canonique(s) calculé(s)."
            )
        )
