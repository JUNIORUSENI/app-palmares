from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse

from apps.core.text import name_key, normalize_label, normalize_year_label, phonetic_key
from .levels import level_label, parse_classroom_level, year_start_from_label
from .matricule import allocate_matricule


class AcademicYear(models.Model):
    label = models.CharField(max_length=20, unique=True)  # ex: "2024-2025"

    class Meta:
        verbose_name = 'Année scolaire'
        verbose_name_plural = 'Années scolaires'
        ordering = ['-label']

    def __str__(self):
        return self.label

    @property
    def start_year(self):
        return year_start_from_label(self.label)

    def clean(self):
        # Appelé avant la vérification d'unicité des formulaires : « 2024 - 2025 » devient « 2024-2025 »
        self.label = normalize_year_label(self.label)

    def save(self, *args, **kwargs):
        self.label = normalize_year_label(self.label)
        super().save(*args, **kwargs)


class ClassRoom(models.Model):
    name = models.CharField(max_length=100)       # ex: "7 EB A"
    section = models.CharField(max_length=100)    # ex: "Secondaire"

    class Meta:
        verbose_name = 'Classe'
        verbose_name_plural = 'Classes'
        unique_together = ('name', 'section')
        ordering = ['section', 'name']

    def __str__(self):
        return f"{self.name} ({self.section})"

    def clean(self):
        self.name = normalize_label(self.name)
        self.section = normalize_label(self.section)

    def save(self, *args, **kwargs):
        # Majuscules et espaces nettoyés : « Classe de seconde » et « Classe de Seconde » ne font plus qu'une classe
        self.name = normalize_label(self.name)
        self.section = normalize_label(self.section)
        super().save(*args, **kwargs)


class MatriculeSequence(models.Model):
    """Compteur séquentiel par année de cohorte pour l'allocation atomique des matricules."""
    cohort_year = models.PositiveSmallIntegerField(primary_key=True)
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = 'Séquence de matricule'
        verbose_name_plural = 'Séquences de matricules'
        ordering = ['-cohort_year']

    def __str__(self):
        return f"{self.cohort_year} : {self.last_value}"


class Student(models.Model):
    # Matricule unique et stable (format YYYY-NNNNN-C avec chiffre de contrôle Damm).
    # Nullable en base pour la rétrocompatibilité, mais attribué automatiquement à chaque création.
    matricule = models.CharField(
        max_length=20, unique=True, null=True, blank=True, db_index=True,
    )
    full_name = models.CharField(max_length=200, db_index=True)
    # Clé de comparaison (sans accents, espaces ni casse) : évite les doublons à l'import.
    # Recalculée automatiquement à chaque save().
    # db_default : l'ancienne version du code (sans ce champ) peut toujours insérer des élèves, ce qui
    # permet un retour en arrière sans restaurer la base.
    name_key = models.CharField(max_length=200, blank=True, default='', db_default='', db_index=True, editable=False)
    # Clé phonétique française/RDC triée par tokens (pour le moteur d'appariement d'identité).
    phonetic_key = models.CharField(max_length=200, blank=True, default='', db_default='', db_index=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Élève'
        verbose_name_plural = 'Élèves'
        ordering = ['full_name']
        indexes = [
            # Recherche floue (pg_trgm) et filtres icontains de la barre de recherche
            GinIndex(fields=['full_name'], name='student_fullname_trgm', opclasses=['gin_trgm_ops']),
        ]

    def __str__(self):
        return self.full_name

    def get_absolute_url(self):
        if self.matricule:
            return reverse('academics:student_by_matricule', args=[self.matricule])
        return reverse('academics:student_detail', args=[self.pk])

    def clean(self):
        self.full_name = normalize_label(self.full_name)

    def save(self, *args, **kwargs):
        # Tous les noms sont stockés en MAJUSCULES, espaces nettoyés : une seule graphie par élève
        self.full_name = normalize_label(self.full_name)
        self.name_key = name_key(self.full_name)
        self.phonetic_key = phonetic_key(self.full_name)

        update_fields = kwargs.get('update_fields')
        if not self.matricule and self.pk is None:
            cohort_year = getattr(self, '_cohort_year', None)
            self.matricule = allocate_matricule(cohort_year)
        if update_fields is not None and 'full_name' in update_fields:
            kwargs['update_fields'] = {*update_fields, 'name_key', 'phonetic_key'}
        super().save(*args, **kwargs)


class StudentAlias(models.Model):
    """Variante orthographique validée d'un élève (issue d'une fusion, d'un renommage ou d'un lien auto)."""
    SOURCE_MERGE = 'merge'
    SOURCE_RENAME = 'rename'
    SOURCE_AUTO_LINK = 'auto_link'
    SOURCE_MANUAL = 'manual'

    SOURCE_CHOICES = [
        (SOURCE_MERGE, 'Fusion'),
        (SOURCE_RENAME, 'Renommage'),
        (SOURCE_AUTO_LINK, 'Appariement automatique'),
        (SOURCE_MANUAL, 'Saisie manuelle'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='aliases')
    full_name = models.CharField(max_length=200)
    name_key = models.CharField(max_length=200, db_index=True, editable=False)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_MERGE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Variante de nom d'élève"
        verbose_name_plural = "Variantes de noms d'élèves"
        unique_together = ('student', 'name_key')
        ordering = ['full_name']

    def __str__(self):
        return f"{self.full_name} → {self.student}"

    def save(self, *args, **kwargs):
        self.full_name = normalize_label(self.full_name)
        self.name_key = name_key(self.full_name)
        super().save(*args, **kwargs)


class MatriculeRedirect(models.Model):
    """Ancien matricule absorbé lors d'une fusion : redirige en 1 saut vers le profil conservé."""
    old_matricule = models.CharField(max_length=20, unique=True, db_index=True)
    target = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='absorbed_matricules',
    )
    merged_at = models.DateTimeField(auto_now_add=True)
    merged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='matricule_redirects',
    )

    class Meta:
        verbose_name = 'Redirection de matricule'
        verbose_name_plural = 'Redirections de matricules'
        ordering = ['-merged_at']

    def __str__(self):
        return f"{self.old_matricule} → {self.target.matricule or self.target_id}"


class IdentityReview(models.Model):
    """Cas ambigu (zone grise) détecté par le moteur d'appariement d'identité."""
    STATUS_PENDING = 'pending'
    STATUS_MERGED = 'merged'
    STATUS_REJECTED = 'rejected'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'À vérifier'),
        (STATUS_MERGED, 'Fusionnés'),
        (STATUS_REJECTED, 'Distincts (homonymes)'),
    ]

    student_low = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='identity_reviews_low',
    )
    student_high = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='identity_reviews_high',
    )
    score = models.FloatField(default=0.0)
    signals = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True,
    )
    source_file = models.ForeignKey(
        'imports.SourceFile',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='identity_reviews',
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='reviewed_identities',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Appariement d'identité"
        verbose_name_plural = "Appariements d'identité"
        unique_together = ('student_low', 'student_high')
        ordering = ['-score', '-created_at']

    def __str__(self):
        return f"{self.student_low} ↔ {self.student_high} ({round(self.score * 100)} % — {self.get_status_display()})"

    @staticmethod
    def canonical_ids(id_a: int, id_b: int) -> tuple[int, int]:
        return (id_a, id_b) if id_a < id_b else (id_b, id_a)

    @property
    def score_pct(self) -> int:
        return round(self.score * 100)


class GradeRecord(models.Model):
    student = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name='grades'
    )
    classroom = models.ForeignKey(
        ClassRoom, on_delete=models.CASCADE, related_name='grades'
    )
    academic_year = models.ForeignKey(
        AcademicYear, on_delete=models.CASCADE, related_name='grades'
    )
    percentage = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('100'))],
    )

    # Échelle canonique (0 = Maternelle, 1..6 = Primaire, 7..12 = Secondaire/Humanités) + filière.
    # Calculée automatiquement depuis (classe, section, année) : socle pour le Record Linkage et les cohortes.
    canonical_level = models.PositiveSmallIntegerField(null=True, blank=True, db_index=True)
    canonical_stream = models.CharField(max_length=30, blank=True, default='', db_default='', db_index=True)

    # Vérification croisée
    is_verified = models.BooleanField(default=False)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='verified_grades',
    )
    verified_at = models.DateTimeField(null=True, blank=True)

    # Fichier qui a CRÉÉ cette note (les mises à jour d'un import ultérieur
    # sont tracées dans imports.ImportChange)
    source_file = models.ForeignKey(
        'imports.SourceFile',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='grade_records',
    )

    class Meta:
        verbose_name = 'Résultat'
        verbose_name_plural = 'Résultats'
        unique_together = ('student', 'classroom', 'academic_year')
        ordering = ['-academic_year__label', 'classroom', '-percentage']
        indexes = [
            # Palmarès d'une classe pour une année : requête la plus fréquente
            models.Index(fields=['academic_year', 'classroom'], name='grade_year_class_idx'),
        ]

    def __str__(self):
        return f"{self.student} — {self.classroom} — {self.academic_year}: {self.percentage}%"

    @property
    def canonical_level_label(self):
        return level_label(self.canonical_level)

    def _compute_canonical(self):
        if self.classroom_id and self.academic_year_id:
            parsed = parse_classroom_level(
                self.classroom.name,
                self.classroom.section,
                self.academic_year.start_year,
            )
            self.canonical_level = parsed.level
            self.canonical_stream = parsed.stream

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        should_recompute = (
            update_fields is None
            or 'classroom' in update_fields
            or 'classroom_id' in update_fields
            or 'academic_year' in update_fields
            or 'academic_year_id' in update_fields
        )
        if should_recompute and self.classroom_id and self.academic_year_id:
            self._compute_canonical()
            if update_fields is not None:
                kwargs['update_fields'] = {*update_fields, 'canonical_level', 'canonical_stream'}
        super().save(*args, **kwargs)
