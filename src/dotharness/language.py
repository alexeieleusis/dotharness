"""Target language for the prose a model writes: one table, one resolver, one prompt helper.

``resolve_target_language`` turns any config value into a supported code and never raises (unlike
``parse_backend``). ``with_language_directive`` is the single function that adds the language text to a
prompt; ``ai_backend.launch`` and ``spec_prism_flow.handoff.run_handoff`` both call it. Nothing here
depends on a backend name. To add a language, add one ``SUPPORTED_LANGUAGES`` entry and its tests.
"""

import logging

logger = logging.getLogger(__name__)

DEFAULT_LANGUAGE = "en"

_PROTECTED_TOKENS = (
    "code, identifiers, file paths, shell commands, CLI flags, JSON keys, schema or heading markers the harness "
    "parses, URLs, quoted source text, commit messages and PR titles"
)

# Language code -> directive appended to prompts ("" means the prompts are left as they are).
SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "",
    "es": (
        "Write all human-readable prose in Spanish (comments, replies, explanations, summaries and document text). "
        f"Leave these unchanged and untranslated: {_PROTECTED_TOKENS}."
    ),
}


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


def with_language_directive(prompt: str, code: str) -> str:
    """Return ``prompt`` followed by a blank line and the directive; unchanged when the directive is empty (``en``)."""
    directive = language_directive(code)
    if not directive:
        return prompt
    return f"{prompt}\n\n{directive}"
