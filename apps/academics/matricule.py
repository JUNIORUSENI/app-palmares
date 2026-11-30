"""Génération, formatage et validation des matricules uniques (format YYYY-NNNNN-C, algorithme de Damm)."""
import re

from django.db import IntegrityError, transaction
from django.utils import timezone

# Table quasigroupe anti-symétrique de H. Michael Damm (2004).
# Détecte 100 % des erreurs sur un chiffre et 100 % des inversions de chiffres adjacents.
_DAMM_TABLE = (
    (0, 3, 1, 7, 5, 9, 8, 6, 4, 2),
    (7, 0, 9, 2, 1, 5, 4, 8, 6, 3),
    (4, 2, 0, 6, 8, 7, 1, 3, 5, 9),
    (1, 7, 5, 0, 9, 8, 3, 4, 2, 6),
    (6, 1, 2, 3, 0, 4, 5, 9, 7, 8),
    (3, 6, 7, 4, 2, 0, 9, 5, 8, 1),
    (5, 8, 6, 9, 7, 2, 0, 1, 3, 4),
    (8, 9, 4, 5, 3, 6, 2, 0, 1, 7),
    (9, 4, 3, 8, 6, 1, 7, 2, 0, 5),
    (2, 5, 8, 1, 4, 3, 6, 7, 9, 0),
)

_MATRICULE_RE = re.compile(r'^(\d{4})-(\d{5,})-(\d)$')
_DIGITS_ONLY_RE = re.compile(r'^\d{10,}$')
_SEPARATORS_RE = re.compile(r'[\s\-_/]+')

MIN_COHORT_YEAR = 1900
MAX_COHORT_YEAR = 2199


def damm_check_digit(digits: str) -> str:
    """Calcule le chiffre de contrôle de Damm ('0'..'9') pour une chaîne numérique."""
    if not digits or not digits.isdigit():
        raise ValueError(f"Chaîne numérique attendue pour Damm, reçu : {digits!r}")
    interim = 0
    for ch in digits:
        interim = _DAMM_TABLE[interim][ord(ch) - 48]
    return str(interim)


def damm_validate(digits_with_check: str) -> bool:
    """Vrai si la chaîne numérique (incluant son chiffre de contrôle final) satisfait Damm."""
    if not digits_with_check or len(digits_with_check) < 2 or not digits_with_check.isdigit():
        return False
    interim = 0
    for ch in digits_with_check:
        interim = _DAMM_TABLE[interim][ord(ch) - 48]
    return interim == 0


def format_matricule(cohort_year: int, sequence_number: int) -> str:
    """Formate un matricule complet YYYY-NNNNN-C avec son chiffre de contrôle Damm."""
    if not (MIN_COHORT_YEAR <= int(cohort_year) <= MAX_COHORT_YEAR):
        raise ValueError(f"Année de cohorte hors limites : {cohort_year!r}")
    if int(sequence_number) < 1:
        raise ValueError(f"Numéro de séquence invalide : {sequence_number!r}")
    year_part = f"{int(cohort_year):04d}"
    seq_part = f"{int(sequence_number):05d}"
    check = damm_check_digit(year_part + seq_part)
    return f"{year_part}-{seq_part}-{check}"


def normalize_matricule(raw) -> str:
    """Nettoie une saisie de matricule et la reformate en YYYY-NNNNN-C si reconnaissable.

    Accepte « 2024-00042-7 », « 2024 00042 7 » ou « 2024000427 ».
    Retourne une chaîne vide si l'entrée est vide ; retourne la chaîne nettoyée si non reconnue.
    """
    if raw is None:
        return ''
    text = str(raw).strip().upper()
    if not text:
        return ''
    compact = _SEPARATORS_RE.sub('', text)
    if _DIGITS_ONLY_RE.match(compact):
        return f"{compact[:4]}-{compact[4:-1]}-{compact[-1]}"
    cleaned = _SEPARATORS_RE.sub('-', text).strip('-')
    return cleaned


def looks_like_matricule(raw) -> bool:
    """Indique si la saisie ressemble à un matricule (utile pour la barre de recherche)."""
    normalized = normalize_matricule(raw)
    return bool(_MATRICULE_RE.match(normalized))


def is_valid_matricule(raw) -> bool:
    """Vérifie à la fois le format YYYY-NNNNN-C et le chiffre de contrôle de Damm."""
    normalized = normalize_matricule(raw)
    match = _MATRICULE_RE.match(normalized)
    if not match:
        return False
    year_part, seq_part, check = match.groups()
    if not (MIN_COHORT_YEAR <= int(year_part) <= MAX_COHORT_YEAR):
        return False
    return damm_validate(year_part + seq_part + check)


def allocate_matricule(cohort_year: int | None = None) -> str:
    """Alloue atomiquement le prochain matricule disponible pour `cohort_year`.

    Utilise un verrou `SELECT FOR UPDATE` sur `MatriculeSequence` pour garantir l'unicité
    même sous plusieurs workers Celery simultanés.
    """
    from .models import MatriculeSequence

    year = int(cohort_year) if cohort_year is not None else timezone.now().year
    if not (MIN_COHORT_YEAR <= year <= MAX_COHORT_YEAR):
        year = timezone.now().year

    with transaction.atomic():
        seq_row = MatriculeSequence.objects.select_for_update().filter(cohort_year=year).first()
        if seq_row is None:
            try:
                with transaction.atomic():
                    seq_row = MatriculeSequence.objects.create(cohort_year=year, last_value=0)
            except IntegrityError:
                pass
            seq_row = MatriculeSequence.objects.select_for_update().get(cohort_year=year)
        seq_row.last_value += 1
        seq_row.save(update_fields=['last_value'])
        return format_matricule(year, seq_row.last_value)
