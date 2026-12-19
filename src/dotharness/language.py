"""Target language for the prose a model writes: one table, one resolver, one prompt helper.

``resolve_target_language`` turns any config value into a supported code and never raises (unlike
``parse_backend``). ``with_language_directive`` is the single function that adds the language text to a
prompt; ``ai_backend.launch`` and ``spec_prism_flow.handoff.run_handoff`` both call it. Nothing here
depends on a backend name. To add a language, add one ``SUPPORTED_LANGUAGES`` entry, a ``LOCALIZED_HEADINGS`` translation per key, and its tests.
"""

import logging

logger = logging.getLogger(__name__)

DEFAULT_LANGUAGE = "en"

# English heading of the open decisions section; the single definition the prompt builders and parsers share.
OPEN_DECISIONS_ENGLISH = "Open decisions log"

_PROTECTED_TOKENS = (
    "code, identifiers, file paths, shell commands, CLI flags, JSON keys, schema or heading markers the harness "
    "parses, URLs, quoted source text, commit messages and PR titles"
)

# Language code -> directive appended to prompts ("" means the prompts are left as they are).
SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "",
    "es": (
        "Write all human-readable prose in Spanish (comments, replies, explanations, summaries and document text). "
        f"Leave these unchanged and untranslated: {_PROTECTED_TOKENS}. "
        "Where the prompt gives a heading verbatim, copy it exactly, character for character. "
        "Keep `None`, `Status: resolved` and `Resolved` as untranslated English."
    ),
}

# English template heading -> {language code: translation}; ``en`` has no entries. Single source for prompt and validation.
LOCALIZED_HEADINGS: dict[str, dict[str, str]] = {
    "Purpose / origin": {"es": "Propósito / origen"},
    "Problem statement": {"es": "Planteamiento del problema"},
    "Goals": {"es": "Objetivos"},
    "Non-goals": {"es": "No objetivos"},
    "Glossary": {"es": "Glosario"},
    "Feature/component breakdown": {"es": "Desglose de funcionalidades/componentes"},
    "Detailed functional requirements, section by section": {
        "es": "Requisitos funcionales detallados, sección por sección"
    },
    "Non-functional requirements": {"es": "Requisitos no funcionales"},
    "Out-of-scope / explicit exclusions": {"es": "Fuera de alcance / exclusiones explícitas"},
    "System/tool shape": {"es": "Forma del sistema/herramienta"},
    OPEN_DECISIONS_ENGLISH: {"es": "Registro de decisiones abiertas"},
    "Next step": {"es": "Siguiente paso"},
}

# The 12 English section titles of the requirements template, in template order (a test compares them with the
# template's "Required structure" list). Keys of ``LOCALIZED_HEADINGS``.
TEMPLATE_SECTION_TITLES: tuple[str, ...] = tuple(LOCALIZED_HEADINGS)


def _supported_text() -> str:
    return " or ".join(f"'{code}'" for code in SUPPORTED_LANGUAGES)


def resolve_target_language(value: object, key_name: str) -> str:
    """Return a supported language code for ``value``; fall back to ``en`` (one WARNING unless ``None``). Never raises."""
    if value is None:
        return DEFAULT_LANGUAGE
    if isinstance(value, str):
        code = value.strip().lower()
        if code in SUPPORTED_LANGUAGES:
            return code
    logger.warning(
        "Invalid %s '%s': must be one of %s; falling back to '%s'",
        key_name,
        value,
        _supported_text(),
        DEFAULT_LANGUAGE,
    )
    return DEFAULT_LANGUAGE


def language_directive(code: str) -> str:
    """Return the directive paragraph for ``code`` (``""`` for ``en``). Raises ``ValueError`` for an unsupported code."""
    try:
        return SUPPORTED_LANGUAGES[code]
    except KeyError:
        raise ValueError(f"Unsupported target language: {code!r}") from None  # noqa: TRY003


def expected_heading(code: str, english_heading: str) -> str:
    """Return the heading a brief must use for ``code``: ``english_heading`` for ``en``, else ``<translation> - <English>``."""
    if code == DEFAULT_LANGUAGE:
        return english_heading
    if code not in SUPPORTED_LANGUAGES:
        raise ValueError(f"Unsupported target language: {code!r}") from None  # noqa: TRY003
    try:
        translated = LOCALIZED_HEADINGS[english_heading][code]
    except KeyError:
        raise ValueError(f"No {code!r} translation for heading {english_heading!r}") from None  # noqa: TRY003
    return f"{translated} - {english_heading}"


def with_language_directive(prompt: str, code: str) -> str:
    """Return ``prompt`` followed by a blank line and the directive; unchanged when the directive is empty (``en``)."""
    directive = language_directive(code)
    if not directive:
        return prompt
    return f"{prompt}\n\n{directive}"


def directive_overhead_bytes(code: str) -> int:
    """Return the UTF-8 bytes ``with_language_directive`` adds to any prompt for ``code`` (0 for ``en``).

    Measured through ``with_language_directive`` itself so callers sizing a prompt share its format."""
    return len(with_language_directive("", code).encode())
