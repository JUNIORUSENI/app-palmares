"""Commande d'administration : analyse les profils existants pour peupler la file d'appariement (IdentityReview)."""
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import connection

from apps.academics.linkage import (
    REVIEW_THRESHOLD, CandidateProfile, GradeSnapshot, evaluate_student_pair,
)
from apps.academics.models import GradeRecord, IdentityReview, Student, StudentAlias


class Command(BaseCommand):
    help = (
        "Analyse les élèves existants en base (similitudes orthographiques, phonétiques et "
        "continuité Primaire → Secondaire) et alimente la file IdentityReview (zone grise)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--min-score',
            type=float,
            default=REVIEW_THRESHOLD,
            help=f"Score minimal d'entrée en révision (défaut : {REVIEW_THRESHOLD}).",
        )
        parser.add_argument(
            '--min-trgm',
            type=float,
            default=0.55,
            help="Seuil de pré-filtrage pg_trgm (défaut : 0.55).",
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=500,
            help="Nombre maximal de nouvelles fiches créées (défaut : 500).",
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help="Affiche les paires détectées sans écrire en base.",
        )

    def handle(self, *args, **options):
        min_score = options['min_score']
        min_trgm = options['min_trgm']
        limit = options['limit']
        dry_run = options['dry_run']

        table = Student._meta.db_table
        candidate_pairs = set()

        # 1. Pré-filtrage SQL rapide : même name_key, même phonetic_key, ou pg_trgm >= min_trgm
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT a.id, b.id
                FROM {table} a
                JOIN {table} b
                  ON a.id < b.id
                 AND a.full_name <> ''
                 AND b.full_name <> ''
                 AND (
                     (a.name_key <> '' AND a.name_key = b.name_key)
                     OR (a.phonetic_key <> '' AND a.phonetic_key = b.phonetic_key)
                     OR (a.full_name %% b.full_name AND similarity(a.full_name, b.full_name) >= %s)
                 )
                LIMIT %s
                """,
                [min_trgm, limit * 10],
            )
            for aid, bid in cursor.fetchall():
                candidate_pairs.add((aid, bid))

        if not candidate_pairs:
            self.stdout.write("Aucune paire candidate détectée.")
            return

        # Exclure les paires déjà traitées (pending, merged ou rejected)
        existing_pairs = set(
            IdentityReview.objects.values_list('student_low_id', 'student_high_id')
        )
        candidate_pairs -= existing_pairs
        if not candidate_pairs:
            self.stdout.write("Toutes les paires candidates sont déjà dans la file d'appariement.")
            return

        # Charger les profils complets des élèves impliqués
        student_ids = {aid for aid, _ in candidate_pairs} | {bid for _, bid in candidate_pairs}
        profiles = {}
        for s in Student.objects.filter(pk__in=student_ids):
            profiles[s.pk] = CandidateProfile(
                student_id=s.pk,
                full_name=s.full_name,
                name_key=s.name_key,
                phonetic_key=s.phonetic_key,
            )

        for sid, akey in StudentAlias.objects.filter(student_id__in=student_ids).values_list('student_id', 'name_key'):
            if sid in profiles:
                profiles[sid].alias_keys.add(akey)

        grades_by_student = defaultdict(list)
        for g in (
            GradeRecord.objects
            .filter(student_id__in=student_ids)
            .select_related('academic_year')
        ):
            grades_by_student[g.student_id].append(GradeSnapshot(
                year_id=g.academic_year_id,
                year_start=g.academic_year.start_year,
                classroom_id=g.classroom_id,
                level=g.canonical_level,
                stream=g.canonical_stream,
                percentage=g.percentage,
            ))
        for sid, glist in grades_by_student.items():
            if sid in profiles:
                profiles[sid].grades = glist

        # Évaluer chaque paire
        scored = []
        vetoed = 0
        for aid, bid in sorted(candidate_pairs):
            pa, pb = profiles.get(aid), profiles.get(bid)
            if not pa or not pb:
                continue
            score, signals, veto = evaluate_student_pair(pa, pb)
            if veto:
                vetoed += 1
                continue
            if score >= min_score:
                scored.append((score, aid, bid, signals))

        scored.sort(key=lambda item: item[0], reverse=True)
        selected = scored[:limit]

        created = 0
        if not dry_run and selected:
            objs = [
                IdentityReview(
                    student_low_id=aid,
                    student_high_id=bid,
                    score=score,
                    signals=signals,
                    status=IdentityReview.STATUS_PENDING,
                )
                for score, aid, bid, signals in selected
            ]
            IdentityReview.objects.bulk_create(objs, ignore_conflicts=True)
            created = len(objs)
        else:
            created = len(selected)
            for score, aid, bid, signals in selected[:20]:
                self.stdout.write(
                    f"  [{round(score * 100):3d}%] {profiles[aid].full_name} ↔ {profiles[bid].full_name} "
                    f"— {signals.get('trajectory_note', '')}"
                )

        prefix = "[SIMULATION] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Analyse terminée : {len(candidate_pairs)} paire(s) examinée(s), "
                f"{vetoed} exclue(s) (homonymes/génération/trajectoire), "
                f"{created} fiche(s) IdentityReview créée(s)."
            )
        )
