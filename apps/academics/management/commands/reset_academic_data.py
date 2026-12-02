"""Commande d'administration : remet à zéro les données académiques et les imports.

Conserve strictement les comptes utilisateurs (accounts.User), les permissions,
les sessions et le journal d'audit (audit.AuditLog).
"""
import logging
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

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
from apps.audit.models import AuditLog
from apps.audit.utils import log_action
from apps.imports.models import ImportChange, SourceFile

logger = logging.getLogger(__name__)


def _cleanup_media_files(storage, stored_names):
    """Supprime les fichiers Excel physiques des SourceFile supprimés et nettoie les dossiers vides."""
    removed = 0
    for name in stored_names:
        if not name:
            continue
        try:
            if storage.exists(name):
                storage.delete(name)
                removed += 1
        except Exception:
            logger.warning("Impossible de supprimer le fichier média %s", name, exc_info=True)

    # Nettoie les sous-dossiers vides sous MEDIA_ROOT/imports
    media_root = getattr(settings, 'MEDIA_ROOT', None)
    if media_root:
        imports_root = Path(media_root) / 'imports'
        if imports_root.is_dir():
            for subdir in sorted(imports_root.rglob('*'), reverse=True):
                if subdir.is_dir():
                    try:
                        subdir.rmdir()
                    except OSError:
                        pass
    return removed


class Command(BaseCommand):
    help = (
        "Supprime toutes les données académiques (élèves, résultats, classes, années, "
        "matricules, appariements, fichiers d'import) tout en conservant les comptes "
        "utilisateurs et le journal d'audit."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--confirm',
            action='store_true',
            help="Confirme la suppression effective (sans cette option, simple aperçu sans écriture).",
        )
        parser.add_argument(
            '--username',
            type=str,
            default='',
            help="Nom d'utilisateur auquel attribuer l'entrée dans le journal d'audit.",
        )
        parser.add_argument(
            '--keep-media',
            action='store_true',
            help="Conserve les fichiers Excel physiques déjà présents dans media/imports/.",
        )

    def _resolve_user(self, username):
        User = get_user_model()
        if username:
            user = User.objects.filter(username=username).first()
            if user is None:
                raise CommandError(f"Utilisateur introuvable : {username!r}")
            return user
        return User.objects.filter(is_superuser=True, is_active=True).order_by('pk').first()

    def handle(self, *args, **options):
        confirm = options['confirm']
        keep_media = options['keep_media']
        user = self._resolve_user(options['username'])

        counts = {
            'grade_records': GradeRecord.objects.count(),
            'students': Student.objects.count(),
            'student_aliases': StudentAlias.objects.count(),
            'matricule_redirects': MatriculeRedirect.objects.count(),
            'identity_reviews': IdentityReview.objects.count(),
            'classrooms': ClassRoom.objects.count(),
            'academic_years': AcademicYear.objects.count(),
            'matricule_sequences': MatriculeSequence.objects.count(),
            'source_files': SourceFile.objects.count(),
            'import_changes': ImportChange.objects.count(),
        }
        users_count = get_user_model().objects.count()
        audit_count = AuditLog.objects.count()

        self.stdout.write("État actuel de la base :")
        self.stdout.write(
            f"  - Résultats (GradeRecord)          : {counts['grade_records']}\n"
            f"  - Élèves (Student)                 : {counts['students']}\n"
            f"  - Variantes de noms (StudentAlias) : {counts['student_aliases']}\n"
            f"  - Redirections matricules          : {counts['matricule_redirects']}\n"
            f"  - Appariements (IdentityReview)    : {counts['identity_reviews']}\n"
            f"  - Classes (ClassRoom)              : {counts['classrooms']}\n"
            f"  - Années scolaires (AcademicYear)  : {counts['academic_years']}\n"
            f"  - Séquences matricules             : {counts['matricule_sequences']}\n"
            f"  - Fichiers d'import (SourceFile)   : {counts['source_files']}\n"
            f"  - Modifications d'import           : {counts['import_changes']}\n"
            f"  [CONSERVÉS] Utilisateurs           : {users_count}\n"
            f"  [CONSERVÉS] Journal d'audit        : {audit_count}"
        )

        if not confirm:
            self.stdout.write(
                self.style.WARNING(
                    "\n[SIMULATION] Aucune donnée supprimée. Ajoutez --confirm pour exécuter la réinitialisation."
                )
            )
            return

        stored_names = list(
            SourceFile.objects.exclude(file='').values_list('file', flat=True)
        )
        storage = SourceFile._meta.get_field('file').storage

        with transaction.atomic():
            ImportChange.objects.all().delete()
            IdentityReview.objects.all().delete()
            MatriculeRedirect.objects.all().delete()
            StudentAlias.objects.all().delete()
            GradeRecord.objects.all().delete()
            SourceFile.objects.all().delete()
            Student.objects.all().delete()
            ClassRoom.objects.all().delete()
            AcademicYear.objects.all().delete()
            MatriculeSequence.objects.all().delete()

            log_action(
                user,
                AuditLog.ACTION_DELETE,
                'AcademicDataReset',
                0,
                old_value=counts,
                new_value={'status': 'reset_completed'},
                object_repr="Réinitialisation complète des données académiques",
            )

            if not keep_media and stored_names:
                transaction.on_commit(lambda: _cleanup_media_files(storage, stored_names))

        self.stdout.write(
            self.style.SUCCESS(
                "\nRéinitialisation terminée : toutes les tables académiques et d'import sont vides "
                f"({users_count} utilisateur(s) et le journal d'audit conservés)."
            )
        )
