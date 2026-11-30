"""Normalisation des libellés (noms d'élèves, classes, années) et utilitaires d'affichage sûrs."""
import json
import re
import unicodedata

from django.utils.safestring import mark_safe

_WHITESPACE = re.compile(r'\s+')
# Caractères de contrôle (NUL fait échouer PostgreSQL), tabulations et sauts de ligne exclus
_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_YEAR_LABEL = re.compile(r'^(\d{4})\s*[-\u2010-\u2015/]\s*(\d{4})$')
_APOSTROPHES = re.compile(r"['\u2019\u2018`\u00b4]")
_HYPHENS = re.compile(r'[-\u2010-\u2015]')
_NON_ALNUM_SPACE = re.compile(r'[^A-Z0-9\s]')
_DOUBLE_LETTER = re.compile(r'([A-Z])\1+')

# Un tableur peut interpréter ces débuts de cellule comme une formule (injection CSV)
_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def collapse_spaces(value):
    """Supprime les caractères de contrôle et réduit les espaces multiples à un seul."""
    text = unicodedata.normalize('NFC', str(value if value is not None else ''))
    text = _CONTROL_CHARS.sub('', text)
    return _WHITESPACE.sub(' ', text).strip()


def normalize_label(value):
    """Libellé stocké : espaces nettoyés, majuscules (utilisé pour classes et sections)."""
    return collapse_spaces(value).upper()


def normalize_year_label(value):
    """'2024 - 2025' et '2024/2025' deviennent '2024-2025'."""
    text = normalize_label(value)
    match = _YEAR_LABEL.match(text)
    if match:
        return f'{match.group(1)}-{match.group(2)}'
    return text


def name_key(value):
    """Clé de comparaison d'un nom : insensible à la casse, aux accents, aux espaces,
    aux apostrophes et aux tirets. Deux graphies du même nom donnent la même clé."""
    text = unicodedata.normalize('NFKD', collapse_spaces(value))
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = _APOSTROPHES.sub('', text)
    text = _HYPHENS.sub(' ', text)
    return _WHITESPACE.sub(' ', text).strip().upper()


def _phonetic_token(token):
    """Réduit un mot à sa signature phonétique (adaptée aux noms francophones et congolais)."""
    t = _NON_ALNUM_SPACE.sub('', token)
    if not t:
        return ''
    # Digrammes et trigrammes fréquents (français + langues bantoues / RDC)
    for src, dst in (
        ('TCH', 'X'),
        ('TSH', 'X'),
        ('SCH', 'X'),
        ('CH', 'X'),
        ('SH', 'X'),
        ('PH', 'F'),
        ('QU', 'K'),
        ('CK', 'K'),
        ('DJ', 'J'),
        ('EAU', 'O'),
        ('AU', 'O'),
        ('AI', 'E'),
        ('EI', 'E'),
        ('OU', 'U'),
        ('OE', 'E'),
        ('Y', 'I'),
        ('W', 'U'),
    ):
        t = t.replace(src, dst)
    # C doux / dur, G doux / dur, Z/S intervocalique simplifié
    t = re.sub(r'C([EI])', r'S\1', t)
    t = t.replace('C', 'K').replace('Q', 'K')
    t = re.sub(r'G([EI])', r'J\1', t)
    # H muet (les digrammes CH/SH/PH/TSH/TCH ont déjà été convertis)
    t = t.replace('H', '')
    # Réduction des lettres doublées (KABASSELE -> KABASELE, PHILLIPE -> FILIPE)
    t = _DOUBLE_LETTER.sub(r'\1', t)
    return t


def phonetic_key(value):
    """Clé phonétique triée par tokens (insensible à l'ordre des noms/prénoms)."""
    base = name_key(value)
    if not base:
        return ''
    tokens = sorted(filter(None, (_phonetic_token(tok) for tok in base.split())))
    return ' '.join(tokens)


def csv_safe(value):
    """Neutralise l'injection de formule dans un export CSV ouvert avec Excel."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def safe_json(data):
    """json.dumps avec échappement des caractères HTML dangereux (<, >, &).
    Retourne une SafeString prête à être injectée dans une balise <script>."""
    return mark_safe(
        json.dumps(data)
        .replace('<', r'\u003c')
        .replace('>', r'\u003e')
        .replace('&', r'\u0026')
    )
