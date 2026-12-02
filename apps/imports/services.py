"""ETL des palmarès : analyse à blanc (dry-run), import avec Record Linkage et annulation."""
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.contrib.postgres.search import TrigramSimilarity
from django.db import connection, transaction
from django.db.models import Q

from apps.academics.levels import parse_classroom_level, year_start_from_label
from apps.academics.linkage import (
    CandidateProfile, GradeSnapshot, decide_link,
)
from apps.academics.models import (
    AcademicYear, ClassRoom, GradeRecord, IdentityReview,
    MatriculeRedirect, Student, StudentAlias,
)
from apps.core.text import name_key, normalize_label, phonetic_key

from .excel import ImportFileError, read_workbook, validate_row
from .models import ImportChange

logger = logging.getLogger(__name__)

MAX_REPORTED_ERRORS = 100
MAX_REPORTED_DETAILS = 20
# Verrou PostgreSQL : un seul import à la fois (deux imports simultanés pourraient créer
# le même élève en double ou violer l'unicité d'un résultat).
IMPORT_LOCK_ID = 734_001


@dataclass
class Prepared:
    """Contenu d'un fichier après lecture et validation, sans accès à la base."""
    rows: list = field(default_factory=list)       # [(emplacement, valeurs nettoyées)]
    total: int = 0
    invalid: int = 0
    duplicates: int = 0
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def prepare(file_path):
    """Lit le fichier et valide chaque ligne. Lève ImportFileError si le fichier est inutilisable."""
    sheets, ignored = read_workbook(file_path)
    prepared = Prepared()
    for name, missing in ignored:
        prepared.warnings.append(f"Feuille « {name} » ignorée : colonnes manquantes ({', '.join(missing)}).")

    multiple = len(sheets) > 1
    seen = {}
    for sheet in sheets:
        if sheet.fraction_scaled:
            prepared.warnings.append(
                f"Feuille « {sheet.name} » : tous les pourcentages sont compris entre 0 et 1, "
                "ils ont été interprétés comme des fractions (0,75 = 75 %)."
            )
        for number, cells in sheet.rows:
            prepared.total += 1
            location = f"Feuille « {sheet.name} », ligne {number}" if multiple else f"Ligne {number}"
            cleaned, errors = validate_row(cells, sheet.fraction_scaled)
            if errors:
                prepared.invalid += 1
                prepared.errors.extend(f"{location} : {error}" for error in errors)
                continue
            identity_token = cleaned['matricule'] or name_key(cleaned['full_name'])
            key = (identity_token, cleaned['classroom_name'],
                   cleaned['section'], cleaned['year_label'])
            if key in seen:
                prepared.duplicates += 1
                prepared.errors.append(
                    f"{location} : doublon de {seen[key].lower()} (même élève, même classe, même année)"
                )
                continue
            seen[key] = location
            prepared.rows.append((location, cleaned))
    return prepared


class _IdentityLookup:
    """Résout années, classes et élèves via matricules, alias et moteur Record Linkage.

    En mode `create=False` (dry-run), utilise des identifiants virtuels négatifs pour prédire
    fidèlement la création de nouveaux profils et la séparation d'homonymes dans le même fichier.
    """

    def __init__(self, prepared_rows, create, source_file=None):
        self.create = create
        self.source_file = source_file
        self._virtual_seq = 0

        self.years = {}
        self._virtual_year_ids = {}
        for year in AcademicYear.objects.order_by('pk'):
            self.years.setdefault(year.label, year)

        self.classrooms = {}
        self._virtual_class_ids = {}
        for classroom in ClassRoom.objects.order_by('pk'):
            self.classrooms.setdefault((normalize_label(classroom.name), normalize_label(classroom.section)), classroom)

        self.students_by_id = {}         # student_id (int > 0) -> Student
        self.profiles = {}               # student_id (int, <0 si virtuel) -> CandidateProfile
        self.by_matricule = {}           # matricule -> student_id (int > 0)
        self.by_name_key = defaultdict(list)      # name_key -> [student_id]
        self.by_phonetic_key = defaultdict(list)  # phonetic_key -> [student_id]
        self.by_alias_key = defaultdict(list)     # alias name_key -> [student_id]
        self._trgm_cache = {}            # name_key -> [student_id]

        self._preload_candidates(prepared_rows)

    def _preload_candidates(self, prepared_rows):
        """Charge en bloc uniquement les élèves pertinents pour le fichier (matricule, nom, alias, phonétique)."""
        if not prepared_rows:
            return

        file_matricules = {c['matricule'] for _, c in prepared_rows if c.get('matricule')}
        file_name_keys = {name_key(c['full_name']) for _, c in prepared_rows if c.get('full_name')}
        file_phon_keys = {phonetic_key(c['full_name']) for _, c in prepared_rows if c.get('full_name')}
        file_name_keys.discard('')
        file_phon_keys.discard('')

        candidate_ids = set()

        # 1. Matricules explicites (actuels et redirigés)
        if file_matricules:
            for sid, mat in Student.objects.filter(matricule__in=file_matricules).values_list('pk', 'matricule'):
                self.by_matricule[mat] = sid
                candidate_ids.add(sid)
            for old_mat, target_id in (
                MatriculeRedirect.objects
                .filter(old_matricule__in=file_matricules)
                .values_list('old_matricule', 'target_id')
            ):
                self.by_matricule.setdefault(old_mat, target_id)
                candidate_ids.add(target_id)

        # 2. Noms exacts et clés phonétiques
        if file_name_keys or file_phon_keys:
            q = Q()
            if file_name_keys:
                q |= Q(name_key__in=file_name_keys)
            if file_phon_keys:
                q |= Q(phonetic_key__in=file_phon_keys)
            candidate_ids.update(Student.objects.filter(q).values_list('pk', flat=True))

        # 3. Alias orthographiques déjà enregistrés
        if file_name_keys:
            candidate_ids.update(
                StudentAlias.objects.filter(name_key__in=file_name_keys).values_list('student_id', flat=True)
            )

        if candidate_ids:
            self._load_student_profiles(candidate_ids)

    def _load_student_profiles(self, student_ids):
        missing = [sid for sid in student_ids if sid not in self.profiles]
        if not missing:
            return

        for student in Student.objects.filter(pk__in=missing).order_by('pk'):
            self.students_by_id[student.pk] = student
            profile = CandidateProfile(
                student_id=student.pk,
                full_name=student.full_name,
                name_key=student.name_key,
                phonetic_key=student.phonetic_key,
            )
            self.profiles[student.pk] = profile
            if student.matricule:
                self.by_matricule.setdefault(student.matricule, student.pk)
            if student.name_key:
                self.by_name_key[student.name_key].append(student.pk)
            if student.phonetic_key:
                self.by_phonetic_key[student.phonetic_key].append(student.pk)

        for sid, akey in StudentAlias.objects.filter(student_id__in=missing).values_list('student_id', 'name_key'):
            if sid in self.profiles and akey:
                self.profiles[sid].alias_keys.add(akey)
                self.by_alias_key[akey].append(sid)

        for g in (
            GradeRecord.objects
            .filter(student_id__in=missing)
            .select_related('academic_year')
        ):
            profile = self.profiles.get(g.student_id)
            if profile is not None:
                profile.grades.append(GradeSnapshot(
                    year_id=g.academic_year_id,
                    year_start=g.academic_year.start_year,
                    classroom_id=g.classroom_id,
                    level=g.canonical_level,
                    stream=g.canonical_stream,
                    percentage=g.percentage,
                ))

    def _trgm_candidates(self, r_key):
        if r_key in self._trgm_cache:
            return self._trgm_cache[r_key]
        if len(r_key) < 4:
            self._trgm_cache[r_key] = []
            return []
        ids = list(
            Student.objects
            .filter(full_name__trigram_similar=r_key)
            .annotate(sim=TrigramSimilarity('full_name', r_key))
            .filter(sim__gte=0.55)
            .order_by('-sim', 'pk')
            .values_list('pk', flat=True)[:6]
        )
        if ids:
            self._load_student_profiles(ids)
        self._trgm_cache[r_key] = ids
        return ids

    def year(self, label):
        year = self.years.get(label)
        if year is None and self.create:
            year = self.years[label] = AcademicYear.objects.create(label=label)
        return year

    def year_key_id(self, label, year):
        if year is not None:
            return year.pk
        if label not in self._virtual_year_ids:
            self._virtual_seq -= 1
            self._virtual_year_ids[label] = self._virtual_seq
        return self._virtual_year_ids[label]

    def classroom(self, name, section):
        classroom = self.classrooms.get((name, section))
        if classroom is None and self.create:
            classroom = self.classrooms[(name, section)] = ClassRoom.objects.create(name=name, section=section)
        return classroom

    def classroom_key_id(self, name, section, classroom):
        if classroom is not None:
            return classroom.pk
        k = (name, section)
        if k not in self._virtual_class_ids:
            self._virtual_seq -= 1
            self._virtual_class_ids[k] = self._virtual_seq
        return self._virtual_class_ids[k]

    def _register_new_profile(self, student_id, full_name, r_key, r_phon, student_obj=None):
        profile = CandidateProfile(
            student_id=student_id,
            full_name=full_name,
            name_key=r_key,
            phonetic_key=r_phon,
        )
        self.profiles[student_id] = profile
        if student_obj is not None:
            self.students_by_id[student_id] = student_obj
            if student_obj.matricule:
                self.by_matricule[student_obj.matricule] = student_id
        if r_key:
            self.by_name_key[r_key].append(student_id)
        if r_phon:
            self.by_phonetic_key[r_phon].append(student_id)
        return profile

    def record_grade_in_memory(self, profile_id, year_id, year_start, classroom_id, level, stream, percentage):
        profile = self.profiles.get(profile_id)
        if profile is None:
            return
        for idx, snap in enumerate(profile.grades):
            if snap.year_id == year_id and snap.classroom_id == classroom_id:
                profile.grades[idx] = GradeSnapshot(
                    year_id=year_id, year_start=year_start, classroom_id=classroom_id,
                    level=level, stream=stream, percentage=percentage,
                )
                return
        profile.grades.append(GradeSnapshot(
            year_id=year_id, year_start=year_start, classroom_id=classroom_id,
            level=level, stream=stream, percentage=percentage,
        ))

    def resolve_student(self, cleaned, year_id, year_start, classroom_id, level, stream):
        """Retourne `(student_obj | None, profile_id | None, link_kind, review_candidates, error_msg)`.

        `link_kind` ∈ {'matricule', 'exact', 'auto_link', 'review', 'new', 'error'}.
        """
        mat = cleaned.get('matricule') or ''
        full_name = cleaned['full_name']
        r_key = name_key(full_name)
        r_phon = phonetic_key(full_name)

        # 1. Matricule explicitement fourni dans le fichier
        if mat:
            sid = self.by_matricule.get(mat)
            if sid is None:
                return None, None, 'error', [], f"Matricule inconnu en base ({mat})"
            return self.students_by_id[sid], sid, 'matricule', [], None

        # 2. Rassembler les candidats : nom exact, alias, phonétique, et repli pg_trgm si besoin
        cand_ids = set(self.by_name_key.get(r_key, ()))
        cand_ids.update(self.by_alias_key.get(r_key, ()))
        if r_phon:
            cand_ids.update(self.by_phonetic_key.get(r_phon, ()))
        if not cand_ids:
            cand_ids.update(self._trgm_candidates(r_key))

        candidates = [self.profiles[sid] for sid in cand_ids if sid in self.profiles]
        decision = decide_link(
            candidates, full_name, year_id, year_start, classroom_id, level, stream,
        )

        if decision.action in ('exact', 'auto_link'):
            sid = decision.student_id
            student = self.students_by_id.get(sid) if sid > 0 else None
            if decision.action == 'auto_link' and self.create and student is not None:
                if r_key and r_key != student.name_key and r_key not in self.profiles[sid].alias_keys:
                    StudentAlias.objects.get_or_create(
                        student=student,
                        name_key=r_key,
                        defaults={'full_name': full_name, 'source': StudentAlias.SOURCE_AUTO_LINK},
                    )
                    self.profiles[sid].alias_keys.add(r_key)
                    self.by_alias_key[r_key].append(sid)
            return student, sid, decision.action, [], None

        # 'new' ou 'review' : création d'un nouveau profil (réel si create=True, virtuel sinon)
        if self.create:
            student = Student(full_name=full_name)
            student._cohort_year = year_start
            student.save()
            sid = student.pk
            self._register_new_profile(sid, student.full_name, student.name_key, student.phonetic_key, student_obj=student)

            if decision.action == 'review' and decision.review_candidates:
                for ev in decision.review_candidates:
                    if ev.candidate.student_id > 0:
                        low_id, high_id = IdentityReview.canonical_ids(sid, ev.candidate.student_id)
                        IdentityReview.objects.get_or_create(
                            student_low_id=low_id,
                            student_high_id=high_id,
                            defaults={
                                'score': ev.total_score,
                                'signals': ev.signals,
                                'status': IdentityReview.STATUS_PENDING,
                                'source_file': self.source_file,
                            },
                        )
            return student, sid, decision.action, decision.review_candidates, None

        # Mode dry-run : profil virtuel négatif pour simuler fidèlement les homonymes intra-fichier
        self._virtual_seq -= 1
        vid = self._virtual_seq
        self._register_new_profile(vid, full_name, r_key, r_phon, student_obj=None)
        return None, vid, decision.action, decision.review_candidates, None


def _decide(existing, new_percentage):
    """'create' | 'update' | 'unchanged' | 'blocked'.

    - une note déjà vérifiée par un humain n'est jamais écrasée ;
    - une cellule vide n'efface pas une note existante.
    """
    if existing is None:
        return 'create'
    if new_percentage is None or existing.percentage == new_percentage:
        return 'unchanged'
    if existing.is_verified:
        return 'blocked'
    return 'update'


def _blocked_message(location, cleaned, existing):
    return (
        f"{location} : {cleaned['full_name']} ({cleaned['classroom_name']}, {cleaned['year_label']}) "
        f"est déjà vérifié à {existing.percentage} %, la valeur du fichier ({cleaned['percentage']} %) est ignorée."
    )


def _error_report(message, missing=()):
    return {
        'status': 'error', 'message': message,
        'total_rows': 0, 'valid_rows': 0, 'error_rows': 0,
        'errors': [f"Colonne manquante : {column}" for column in missing],
        'missing_columns': list(missing), 'warnings': [],
    }


def dry_run(file_path):
    """Analyse le fichier et retourne un rapport sans rien écrire en base."""
    try:
        prepared = prepare(file_path)
    except ImportFileError as exc:
        return _error_report(str(exc), exc.missing_columns)
    except Exception:
        logger.exception("Échec de l'analyse du fichier %s", file_path)
        return _error_report(
            "Impossible de lire le fichier. Vérifiez qu'il s'agit bien d'un fichier Excel (.xlsx ou .xls) valide."
        )

    lookup = _IdentityLookup(prepared.rows, create=False)
    counts = Counter()
    link_counts = Counter()
    blocked = []
    extra_errors = []
    unparsed_levels = 0

    for location, cleaned in prepared.rows:
        year = lookup.year(cleaned['year_label'])
        classroom = lookup.classroom(cleaned['classroom_name'], cleaned['section'])
        year_start = year_start_from_label(cleaned['year_label'])
        parsed_lvl = parse_classroom_level(cleaned['classroom_name'], cleaned['section'], year_start)
        if parsed_lvl.level is None:
            unparsed_levels += 1

        year_id = lookup.year_key_id(cleaned['year_label'], year)
        class_id = lookup.classroom_key_id(cleaned['classroom_name'], cleaned['section'], classroom)

        student, profile_id, link_kind, _, err = lookup.resolve_student(
            cleaned, year_id, year_start, class_id, parsed_lvl.level, parsed_lvl.stream,
        )
        if err:
            extra_errors.append(f"{location} : {err}")
            continue

        link_counts[link_kind] += 1
        existing = None
        if year and classroom and student:
            existing = GradeRecord.objects.filter(
                student=student, classroom=classroom, academic_year=year,
            ).first()

        action = _decide(existing, cleaned['percentage'])
        counts[action] += 1
        if action == 'blocked' and len(blocked) < MAX_REPORTED_DETAILS:
            blocked.append(_blocked_message(location, cleaned, existing))

        if profile_id is not None:
            lookup.record_grade_in_memory(
                profile_id, year_id, year_start, class_id,
                parsed_lvl.level, parsed_lvl.stream, cleaned['percentage'],
            )

    all_errors = prepared.errors + extra_errors
    error_rows = prepared.invalid + prepared.duplicates + len(extra_errors)
    valid_rows = len(prepared.rows) - len(extra_errors)
    warnings = list(prepared.warnings)
    if link_counts['review']:
        warnings.append(
            f"{link_counts['review']} correspondance(s) incertaine(s) seront envoyées dans "
            "« Doublons & Appariements » pour vérification humaine."
        )

    return {
        'status': 'warning' if (all_errors or warnings or counts['blocked']) else 'ok',
        'total_rows': prepared.total,
        'valid_rows': valid_rows,
        'error_rows': error_rows,
        'errors': all_errors[:MAX_REPORTED_ERRORS],
        'warnings': warnings,
        'missing_columns': [],
        'to_create': counts['create'],
        'to_update': counts['update'],
        'unchanged': counts['unchanged'],
        'blocked': counts['blocked'],
        'blocked_details': blocked,
        'matched_by_matricule': link_counts['matricule'],
        'matched_exact': link_counts['exact'],
        'matched_auto': link_counts['auto_link'],
        'new_students': link_counts['new'] + link_counts['review'],
        'pending_reviews': link_counts['review'],
        'unparsed_levels': unparsed_levels,
    }


def do_import(file_path, source_file, task=None):
    """Importe le fichier dans une transaction atomique (tout ou rien) avec Record Linkage.

    - nouvelle note   : créée et rattachée au fichier (source_file) ;
    - note existante  : mise à jour et tracée (ImportChange) pour pouvoir être restaurée ;
    - note vérifiée   : jamais écrasée (comptée dans « blocked ») ;
    - identité élève  : résolue par matricule, nom exact/alias ou moteur d'appariement 3 zones.
    """
    prepared = prepare(file_path)
    counts = Counter()
    link_counts = Counter()
    blocked = []
    changes = []
    extra_errors = []
    year_usage = Counter()

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [IMPORT_LOCK_ID])
            if connection.vendor == 'postgresql':
                cursor.execute("SET LOCAL pg_trgm.similarity_threshold = 0.55")

        lookup = _IdentityLookup(prepared.rows, create=True, source_file=source_file)
        for index, (location, cleaned) in enumerate(prepared.rows, start=1):
            year = lookup.year(cleaned['year_label'])
            classroom = lookup.classroom(cleaned['classroom_name'], cleaned['section'])
            year_start = year.start_year
            parsed_lvl = parse_classroom_level(classroom.name, classroom.section, year_start)

            student, profile_id, link_kind, _, err = lookup.resolve_student(
                cleaned, year.pk, year_start, classroom.pk, parsed_lvl.level, parsed_lvl.stream,
            )
            if err:
                extra_errors.append(f"{location} : {err}")
                continue

            link_counts[link_kind] += 1
            existing = GradeRecord.objects.filter(
                student=student, classroom=classroom, academic_year=year,
            ).first()

            new_percentage = cleaned['percentage']
            action = _decide(existing, new_percentage)
            counts[action] += 1
            year_usage[year.pk] += 1

            if action == 'create':
                GradeRecord.objects.create(
                    student=student, classroom=classroom, academic_year=year,
                    percentage=new_percentage, source_file=source_file,
                    canonical_level=parsed_lvl.level,
                    canonical_stream=parsed_lvl.stream,
                )
            elif action == 'update':
                changes.append(ImportChange(
                    source_file=source_file, grade=existing,
                    old_percentage=existing.percentage, new_percentage=new_percentage,
                ))
                existing.percentage = new_percentage
                existing.save(update_fields=['percentage'])
            elif action == 'blocked' and len(blocked) < MAX_REPORTED_DETAILS:
                blocked.append(_blocked_message(location, cleaned, existing))

            lookup.record_grade_in_memory(
                profile_id, year.pk, year_start, classroom.pk,
                parsed_lvl.level, parsed_lvl.stream, new_percentage,
            )

            if task and index % 50 == 0:
                task.update_state(state='PROGRESS', meta={'current': index, 'total': len(prepared.rows)})

        ImportChange.objects.bulk_create(changes, batch_size=1000)

        # Année principale du fichier (la plus fréquente)
        if year_usage and not source_file.academic_year_id:
            source_file.academic_year_id = year_usage.most_common(1)[0][0]
            source_file.save(update_fields=['academic_year'])

    warnings = list(prepared.warnings)
    if link_counts['review']:
        warnings.append(
            f"{link_counts['review']} correspondance(s) incertaine(s) ont été ajoutées dans "
            "« Doublons & Appariements »."
        )

    return {
        'total': prepared.total,
        'imported': counts['create'] + counts['update'],
        'created': counts['create'],
        'updated': counts['update'],
        'unchanged': counts['unchanged'],
        'blocked': counts['blocked'],
        'blocked_details': blocked,
        'skipped': prepared.invalid + prepared.duplicates + len(extra_errors),
        'errors': extra_errors[:MAX_REPORTED_ERRORS],
        'warnings': warnings,
        'matched_by_matricule': link_counts['matricule'],
        'matched_exact': link_counts['exact'],
        'matched_auto': link_counts['auto_link'],
        'new_students': link_counts['new'] + link_counts['review'],
        'pending_reviews': link_counts['review'],
    }


def _delete_stored_file(storage, name):
    """Supprime le fichier physique après validation de la transaction (sans faire échouer le rollback)."""
    if not storage or not name:
        return
    try:
        if storage.exists(name):
            storage.delete(name)
    except Exception:
        logger.warning("Impossible de supprimer le fichier physique %s après rollback", name, exc_info=True)


def rollback_import(source_file):
    """Annule un import : supprime les notes CRÉÉES par ce fichier, nettoie les fiches
    d'appariement en attente qu'il avait générées, et restaure les valeurs modifiées.

    Une note modifiée n'est restaurée que si elle n'a pas été retouchée depuis (même valeur
    que celle de l'import, non vérifiée) : on ne perd jamais le travail d'un éditeur.
    Retourne {'deleted': n, 'restored': n, 'kept': n}.
    """
    storage = source_file.file.storage if source_file.file else None
    file_name = source_file.file.name if source_file.file else ''

    with transaction.atomic():
        restored = kept = 0
        for change in source_file.changes.select_related('grade'):
            grade = change.grade
            if grade.percentage == change.new_percentage and not grade.is_verified:
                grade.percentage = change.old_percentage
                grade.save(update_fields=['percentage'])
                restored += 1
            else:
                kept += 1
        created = source_file.grade_records.all()
        deleted = created.count()
        created.delete()
        source_file.identity_reviews.filter(status=IdentityReview.STATUS_PENDING).delete()
        source_file.delete()
        transaction.on_commit(lambda: _delete_stored_file(storage, file_name))
    return {'deleted': deleted, 'restored': restored, 'kept': kept}
