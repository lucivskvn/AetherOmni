# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

import re
import time

from django import template

register = template.Library()


@register.filter
def pct_of_total(value, total):
    """Calculates percentage of value over total safely."""
    try:
        val = int(value or 0)
        tot = int(total or 0)
        if tot <= 0:
            return 100
        return int((val / tot) * 100)
    except ValueError, TypeError:
        return 0


@register.filter
def format_compact_tokens(value):
    """Formats large token counts into human-readable compact numbers (e.g. 1.2M, 45K, -5.0K)."""
    try:
        val = int(value or 0)
        sign = "-" if val < 0 else ""
        abs_val = abs(val)
        if abs_val >= 1000000:
            return f"{sign}{abs_val / 1000000:.1f}M"
        if abs_val >= 1000:
            return f"{sign}{abs_val / 1000:.1f}K"
        return str(val)
    except ValueError, TypeError:
        return "0"


@register.filter
def replace_underscore(value):
    """Replaces underscores with spaces."""
    if not value:
        return ""
    return str(value).replace("_", " ")


_PERSIAN_FARSI = "Persian (Farsi)"

# ── ISO 639-1/2 and common LLM-returned language string → full English name ──
_LANG_MAP: dict[str, str] = {
    # Arabic & Middle-Eastern
    "ar": "Arabic",
    "ara": "Arabic",
    "arabic": "Arabic",
    "he": "Hebrew",
    "heb": "Hebrew",
    "hebrew": "Hebrew",
    "fa": _PERSIAN_FARSI,
    "per": _PERSIAN_FARSI,
    "fas": _PERSIAN_FARSI,
    "farsi": _PERSIAN_FARSI,
    "persian": _PERSIAN_FARSI,
    "ur": "Urdu",
    "urd": "Urdu",
    "urdu": "Urdu",
    "ps": "Pashto",
    "pus": "Pashto",
    "pashto": "Pashto",
    "ku": "Kurdish",
    "kur": "Kurdish",
    "kurdish": "Kurdish",
    # Southeast Asian (important for Indonesia)
    "id": "Indonesian",
    "ind": "Indonesian",
    "indonesian": "Indonesian",
    "bahasa indonesia": "Indonesian",
    "bahasa": "Indonesian",
    "ms": "Malay",
    "msa": "Malay",
    "mal": "Malay",
    "malay": "Malay",
    "th": "Thai",
    "tha": "Thai",
    "thai": "Thai",
    "vi": "Vietnamese",
    "vie": "Vietnamese",
    "vietnamese": "Vietnamese",
    "tl": "Filipino",
    "fil": "Filipino",
    "tagalog": "Filipino",
    "filipino": "Filipino",
    "km": "Khmer",
    "khm": "Khmer",
    "khmer": "Khmer",
    "lo": "Lao",
    "lao": "Lao",
    "my": "Burmese",
    "bur": "Burmese",
    "burmese": "Burmese",
    # East Asian
    "zh": "Chinese",
    "zho": "Chinese",
    "chi": "Chinese",
    "chinese": "Chinese",
    "zh-hans": "Chinese (Simplified)",
    "zh-hant": "Chinese (Traditional)",
    "ja": "Japanese",
    "jpn": "Japanese",
    "japanese": "Japanese",
    "ko": "Korean",
    "kor": "Korean",
    "korean": "Korean",
    # South Asian
    "hi": "Hindi",
    "hin": "Hindi",
    "hindi": "Hindi",
    "bn": "Bengali",
    "ben": "Bengali",
    "bengali": "Bengali",
    "ta": "Tamil",
    "tam": "Tamil",
    "tamil": "Tamil",
    "te": "Telugu",
    "tel": "Telugu",
    "telugu": "Telugu",
    "mr": "Marathi",
    "mar": "Marathi",
    "marathi": "Marathi",
    "gu": "Gujarati",
    "guj": "Gujarati",
    "gujarati": "Gujarati",
    "pa": "Punjabi",
    "pan": "Punjabi",
    "punjabi": "Punjabi",
    "si": "Sinhala",
    "sin": "Sinhala",
    "sinhala": "Sinhala",
    "ne": "Nepali",
    "nep": "Nepali",
    "nepali": "Nepali",
    # European
    "en": "English",
    "eng": "English",
    "english": "English",
    "fr": "French",
    "fra": "French",
    "fre": "French",
    "french": "French",
    "de": "German",
    "deu": "German",
    "ger": "German",
    "german": "German",
    "es": "Spanish",
    "spa": "Spanish",
    "spanish": "Spanish",
    "it": "Italian",
    "ita": "Italian",
    "italian": "Italian",
    "pt": "Portuguese",
    "por": "Portuguese",
    "portuguese": "Portuguese",
    "nl": "Dutch",
    "nld": "Dutch",
    "dut": "Dutch",
    "dutch": "Dutch",
    "ru": "Russian",
    "rus": "Russian",
    "russian": "Russian",
    "pl": "Polish",
    "pol": "Polish",
    "polish": "Polish",
    "cs": "Czech",
    "cze": "Czech",
    "ces": "Czech",
    "czech": "Czech",
    "sv": "Swedish",
    "swe": "Swedish",
    "swedish": "Swedish",
    "da": "Danish",
    "dan": "Danish",
    "danish": "Danish",
    "fi": "Finnish",
    "fin": "Finnish",
    "finnish": "Finnish",
    "nb": "Norwegian",
    "nor": "Norwegian",
    "norwegian": "Norwegian",
    "ro": "Romanian",
    "ron": "Romanian",
    "rum": "Romanian",
    "romanian": "Romanian",
    "hu": "Hungarian",
    "hun": "Hungarian",
    "hungarian": "Hungarian",
    "el": "Greek",
    "gre": "Greek",
    "ell": "Greek",
    "greek": "Greek",
    "tr": "Turkish",
    "tur": "Turkish",
    "turkish": "Turkish",
    "uk": "Ukrainian",
    "ukr": "Ukrainian",
    "ukrainian": "Ukrainian",
    "bg": "Bulgarian",
    "bul": "Bulgarian",
    "bulgarian": "Bulgarian",
    "hr": "Croatian",
    "hrv": "Croatian",
    "croatian": "Croatian",
    "sk": "Slovak",
    "slk": "Slovak",
    "slo": "Slovak",
    "slovak": "Slovak",
    "sr": "Serbian",
    "srp": "Serbian",
    "serbian": "Serbian",
    "lt": "Lithuanian",
    "lit": "Lithuanian",
    "lithuanian": "Lithuanian",
    "lv": "Latvian",
    "lav": "Latvian",
    "latvian": "Latvian",
    "et": "Estonian",
    "est": "Estonian",
    "estonian": "Estonian",
    "ca": "Catalan",
    "cat": "Catalan",
    "catalan": "Catalan",
    # African
    "sw": "Swahili",
    "swa": "Swahili",
    "swahili": "Swahili",
    "am": "Amharic",
    "amh": "Amharic",
    "amharic": "Amharic",
    "so": "Somali",
    "som": "Somali",
    "somali": "Somali",
    "ha": "Hausa",
    "hau": "Hausa",
    "hausa": "Hausa",
    "yo": "Yoruba",
    "yor": "Yoruba",
    "yoruba": "Yoruba",
    # Other
    "hy": "Armenian",
    "arm": "Armenian",
    "armenian": "Armenian",
    "ka": "Georgian",
    "geo": "Georgian",
    "georgian": "Georgian",
    "az": "Azerbaijani",
    "aze": "Azerbaijani",
    "azerbaijani": "Azerbaijani",
    "kk": "Kazakh",
    "kaz": "Kazakh",
    "kazakh": "Kazakh",
    "uz": "Uzbek",
    "uzb": "Uzbek",
    "uzbek": "Uzbek",
    # Unknown / placeholder
    "unknown": "Unknown",
    "": "Unknown",
}


@register.filter
def normalize_language(value: str) -> str:
    """
    Converts ISO 639-1/2 language codes and raw LLM-returned strings into
    properly capitalised full English names.

    Examples:
      'ar'      → 'Arabic'
      'id'      → 'Indonesian'
      'bahasa'  → 'Indonesian'
      'english' → 'English'
      'Unknown' → 'Unknown'
      'xyz'     → 'Xyz'  (graceful title-case fallback)
    """
    if not value:
        return "Unknown"
    key = str(value).strip().lower()
    return _LANG_MAP.get(key, str(value).strip().title())


_CACHE_BUST_VAL: str | None = None


def get_cache_bust_version() -> str:
    """Returns the current cache busting string, prioritizing resolve_release_version(), then server startup timestamp.

    Despite the ``get`` prefix this memoizes into ``_CACHE_BUST_VAL`` on first
    call; the value is stable for the process lifetime by design.
    """
    global _CACHE_BUST_VAL
    if _CACHE_BUST_VAL is None:
        try:
            from extractor.context_processors import resolve_release_version

            ver = resolve_release_version()
            _CACHE_BUST_VAL = ver if ver != "0.0.0" else str(int(time.time()))
        except Exception:
            _CACHE_BUST_VAL = str(int(time.time()))
    return _CACHE_BUST_VAL


@register.filter
def cache_bust(static_url: str) -> str:
    """Appends a dynamic cache busting version query parameter (?v=...) based on current release or startup timestamp."""
    if not static_url:
        return ""

    bust_val = get_cache_bust_version()
    # Keep any URL fragment last: a v= parameter appended after "#" would be
    # swallowed into the fragment and never reach the server.
    base, hash_sep, fragment = static_url.partition("#")
    # Strip any existing v= parameter if present to avoid duplication
    cleaned_url = re.sub(r"([?&])v=[^&#]*", r"\1", base)
    cleaned_url = cleaned_url.replace("??", "?").replace("?&", "?").rstrip("?&")
    separator = "&" if "?" in cleaned_url else "?"
    result = f"{cleaned_url}{separator}v={bust_val}"
    return f"{result}{hash_sep}{fragment}" if hash_sep else result
