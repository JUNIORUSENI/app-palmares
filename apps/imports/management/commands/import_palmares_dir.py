"""Commande d'administration : import chronologique en masse d'un dossier de palmarès Excel."""
import re
import time
import uuid
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.academics.models import AcademicYear, ClassRoom, GradeRecord, IdentityReview, Student
from apps.audit.utils import log_action
from apps.imports.excel import ImportFileError
from apps.imports.models import SourceFile
from apps.imports.services import do_import, dry_run

_YEAR_RE = re.compile(r'(19\d{2}|20\d{2})\s*[-–—]\s*(19\d{2}|20\d{2})')
_EXCEL_SUFFIXES = {'.xlsx', '.xls'}


def _section_priority(path: Path) -> int:
    """Trie Primaire/Gardienne/Maternelle avant Secondaire au sein d'une même année scolaire."""
    name = path.name.lower()
    if any(tok in name for tok in ('gardienne', 'maternelle', 'primaire')) or name.startswith('ep '):
        return 0
    if 'secondaire' in name or name.startswith('es '):
        return 1
    return 2


def _extract_sort_key(path: Path) -> tuple[int, int, str]:
    """Clé de tri chronologique déterministe : (année_début, priorité_section, nom_fichier)."""
    m = _YEAR_RE.search(path.name)
    if m:
        start_year = int(m.group(1))
    else:
        # Repli : tente le nom du dossier parent, sinon fin de liste
        pm = _YEAR_RE.search(str(path.parent))
        start_year = int(pm.group(1)) if pm else 9999
    return (start_year, _section_priority(path), path.name.lower())


def discover_excel_files(directory: Path) -> list[Path]:
    """Recense tous les fichiers Excel (.xlsx/.xls) d'un dossier dans l'ordre chronologique."""
    files = [
        p for p in directory.rglob('*')
        if p.is_file()
        and p.suffix.lower() in _EXCEL_SUFFIXES
        and not p.name.startswith('~$')
    ]
    return sorted(files, key=_extract_sort_key)


class Command(BaseCommand):
    help = (
        "Importe un dossier complet de palmarès Excel (.xlsx/.xls) dans l'ordre chronologique "
        "strict (Primaire/Gardienne puis Secondaire pour chaque année) via le moteur Record Linkage."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            'directory',
            type=str,
            help="Chemin du dossier contenant les fichiers Excel à importer (parcours récursif).",
        )
        parser.add_argument(
            '--username',
            type=str,
            default='',
            help="Nom d'utilisateur attribué aux SourceFile et au journal d'audit (défaut : premier super-utilisateur).",
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help="Analyse tous les fichiers dans l'ordre sans rien écrire en base.",
        )
        parser.add_argument(
            '--skip-existing',
            action='store_true',
            help="Ignore les fichiers déjà importés avec le même nom de fichier (statut Terminé).",
        )
        parser.add_argument(
            '--continue-on-error',
            action='store_true',
            help="Poursuit l'import des fichiers suivants en cas d'échec sur un fichier.",
        )

    def _resolve_user(self, username: str):
        User = get_user_model()
        if username:
            user = User.objects.filter(username=username).first()
            if user is None:
                raise CommandError(f"Utilisateur introuvable : {username!r}")
            return user
        return User.objects.filter(is_superuser=True, is_active=True).order_by('pk').first()

    def handle(self, *args, **options):
        directory = Path(options['directory'])
        if not directory.is_dir():
            raise CommandError(f"Dossier introuvable : {directory}")

        files = discover_excel_files(directory)
        if not files:
            raise CommandError(f"Aucun fichier Excel (.xlsx/.xls) trouvé dans : {directory}")

        is_dry_run = options['dry_run']
        skip_existing = options['skip_existing']
        continue_on_error = options['continue_on_error']
        user = self._resolve_user(options['username'])

        mode_label = "SIMULATION (dry-run)" if is_dry_run else "IMPORT CHRONOLOGIQUE"
        self.stdout.write(
            f"=== {mode_label} : {len(files)} fichier(s) détecté(s) dans {directory} ==="
        )
        if user:
            self.stdout.write(f"Utilisateur d'audit : {user.username}")

        done_names = set()
        if skip_existing:
            done_names = set(
                SourceFile.objects.filter(status=SourceFile.STATUS_DONE)
                .values_list('original_filename', flat=True)
            )

        batch_id = uuid.uuid4()
        t_start = time.monotonic()
        totals = {
            'processed': 0,
            'skipped_files': 0,
            'failed_files': 0,
            'rows_total': 0,
            'created': 0,
            'updated': 0,
            'unchanged': 0,
            'blocked': 0,
            'skipped_rows': 0,
            'matched_exact': 0,
            'matched_auto': 0,
            'new_students': 0,
            'pending_reviews': 0,
        }
        failed_list = []

        for idx, path in enumerate(files, start=1):
            year_num, _, _ = _extract_sort_key(path)
            year_tag = f"{year_num}-{year_num + 1}" if year_num != 9999 else "????-????"

            if skip_existing and path.name in done_names:
                totals['skipped_files'] += 1
                self.stdout.write(f"[{idx:3d}/{len(files)}] {year_tag} | {path.name} → ignoré (déjà importé)")
                continue

            t0 = time.monotonic()

            if is_dry_run:
                report = dry_run(str(path))
                dt = time.monotonic() - t0
                if report.get('status') == 'error':
                    totals['failed_files'] += 1
                    failed_list.append((path.name, report.get('message', 'Erreur inconnue')))
                    self.stderr.write(
                        self.style.ERROR(
                            f"[{idx:3d}/{len(files)}] {year_tag} | {path.name} → ERREUR : {report.get('message')} ({dt:.1f}s)"
                        )
                    )
                    if not continue_on_error:
                        raise CommandError(f"Arrêt suite à l'échec sur {path.name}")
                    continue

                totals['processed'] += 1
                totals['rows_total'] += report.get('total_rows', 0)
                totals['created'] += report.get('to_create', 0)
                totals['updated'] += report.get('to_update', 0)
                totals['unchanged'] += report.get('unchanged', 0)
                totals['blocked'] += report.get('blocked', 0)
                totals['skipped_rows'] += report.get('error_rows', 0)
                self.stdout.write(
                    f"[{idx:3d}/{len(files)}] {year_tag} | {path.name} → "
                    f"lignes={report.get('total_rows', 0)}, valides={report.get('valid_rows', 0)}, "
                    f"erreurs={report.get('error_rows', 0)} ({dt:.1f}s)"
                )
                continue

            # Mode import réel : crée un SourceFile identique à un import Web
            sf = SourceFile(
                original_filename=path.name,
                imported_by=user,
                status=SourceFile.STATUS_PROCESSING,
                batch_id=batch_id,
            )
            with path.open('rb') as handle:
                sf.file.save(path.name, File(handle), save=True)

            try:
                result = do_import(sf.file.path, sf)
            except (ImportFileError, Exception) as exc:
                dt = time.monotonic() - t0
                totals['failed_files'] += 1
                failed_list.append((path.name, str(exc)))
                sf.mark(SourceFile.STATUS_ERROR, import_report={'error': str(exc)})
                self.stderr.write(
                    self.style.ERROR(
                        f"[{idx:3d}/{len(files)}] {year_tag} | {path.name} → ERREUR : {exc} ({dt:.1f}s)"
                    )
                )
                if not continue_on_error:
                    raise CommandError(f"Arrêt suite à l'échec sur {path.name} : {exc}") from exc
                continue

            dt = time.monotonic() - t0
            sf.mark(
                SourceFile.STATUS_DONE,
                total_rows=result['total'],
                imported_rows=result['imported'],
                error_rows=result['skipped'],
                import_report=result,
            )
            log_action(
                user,
                'import',
                'SourceFile',
                sf.pk,
                new_value={
                    key: result[key]
                    for key in ('total', 'created', 'updated', 'unchanged', 'blocked', 'skipped')
                },
                object_repr=sf.original_filename,
            )

            totals['processed'] += 1
            totals['rows_total'] += result['total']
            totals['created'] += result['created']
            totals['updated'] += result['updated']
            totals['unchanged'] += result['unchanged']
            totals['blocked'] += result['blocked']
            totals['skipped_rows'] += result['skipped']
            totals['matched_exact'] += result.get('matched_exact', 0)
            totals['matched_auto'] += result.get('matched_auto', 0)
            totals['new_students'] += result.get('new_students', 0)
            totals['pending_reviews'] += result.get('pending_reviews', 0)

            self.stdout.write(
                f"[{idx:3d}/{len(files)}] {year_tag} | {path.name} → "
                f"créés={result['created']}, maj={result['updated']}, ignorés={result['skipped']}, "
                f"liés(exact={result.get('matched_exact', 0)}, auto={result.get('matched_auto', 0)}), "
                f"nouv.élèves={result.get('new_students', 0)}, revues={result.get('pending_reviews', 0)} ({dt:.1f}s)"
            )
            # Garde les statistiques PostgreSQL fraîches pour que l'index GIN pg_trgm reste privilégié
            if connection.vendor == 'postgresql' and idx % 10 == 0:
                with connection.cursor() as cursor:
                    cursor.execute("ANALYZE academics_student")

        elapsed = time.monotonic() - t_start
        self.stdout.write("\n=== RÉSUMÉ FINAL ===")
        self.stdout.write(
            f"  - Fichiers traités : {totals['processed']} / {len(files)} "
            f"(ignorés : {totals['skipped_files']}, erreurs : {totals['failed_files']})\n"
            f"  - Lignes lues      : {totals['rows_total']}\n"
            f"  - Créés / MàJ      : {totals['created']} créés, {totals['updated']} mis à jour, "
            f"{totals['unchanged']} inchangés, {totals['blocked']} bloqués, {totals['skipped_rows']} lignes ignorées\n"
            f"  - Durée totale     : {elapsed:.1f} s"
        )
        if not is_dry_run:
            self.stdout.write(
                f"  - Base actuelle    : {Student.objects.count()} élèves, "
                f"{GradeRecord.objects.count()} résultats, "
                f"{ClassRoom.objects.count()} classes, "
                f"{AcademicYear.objects.count()} années scolaires, "
                f"{IdentityReview.objects.filter(status=IdentityReview.STATUS_PENDING).count()} appariement(s) à vérifier"
            )

        if failed_list:
            self.stderr.write(self.style.ERROR("\nFichiers en échec :"))
            for fname, msg in failed_list:
                self.stderr.write(f"  - {fname} : {msg}")
            raise CommandError(f"{len(failed_list)} fichier(s) en échec.")

        self.stdout.write(self.style.SUCCESS(f"\n{mode_label} terminé sans erreur."))
