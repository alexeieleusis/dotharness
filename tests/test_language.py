import logging

import pytest

from dotharness.language import (
    DEFAULT_LANGUAGE,
    LOCALIZED_HEADINGS,
    SUPPORTED_LANGUAGES,
    TEMPLATE_SECTION_TITLES,
    expected_heading,
    language_directive,
    resolve_target_language,
    with_language_directive,
)

WARNING_TEXT = "Invalid target_language '{}': must be one of 'en' or 'es'; falling back to 'en'"


def test_table_holds_exactly_en_and_es() -> None:
    assert set(SUPPORTED_LANGUAGES) == {"en", "es"}
    assert DEFAULT_LANGUAGE == "en"


@pytest.mark.parametrize(
    ("value", "expected"), [("es", "es"), ("ES", "es"), (" es ", "es"), ("en", "en"), (" EN\n", "en")]
)
def test_resolve_valid(value: str, expected: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert resolve_target_language(value, "target_language") == expected
    assert caplog.records == []


def test_resolve_none_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert resolve_target_language(None, "target_language") == "en"
    assert caplog.records == []


@pytest.mark.parametrize("value", ["", "  ", 5, "fr", "español", True, ["es"], b"es"])
def test_resolve_invalid_falls_back_with_one_warning(value: object, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert resolve_target_language(value, "target_language") == "en"
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert caplog.records[0].getMessage() == WARNING_TEXT.format(value)


def test_warning_names_the_key(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        resolve_target_language("fr", "DOTHARNESS_TARGET_LANGUAGE")
    assert caplog.records[0].getMessage().startswith("Invalid DOTHARNESS_TARGET_LANGUAGE 'fr'")


def test_directive_en_is_empty() -> None:
    assert language_directive("en") == ""


def test_directive_es_is_one_short_paragraph_naming_protected_tokens() -> None:
    text = language_directive("es")
    assert 0 < len(text) < 600
    assert "\n" not in text
    assert "Spanish" in text
    for word in (
        "code",
        "identifiers",
        "file paths",
        "shell commands",
        "CLI flags",
        "JSON keys",
        "heading markers",
        "URLs",
        "quoted source text",
        "commit messages",
        "PR titles",
    ):
        assert word in text


def test_directive_unsupported_code_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported target language"):
        language_directive("fr")


def test_with_language_directive_en_is_identity() -> None:
    assert with_language_directive("do it\n", "en") == "do it\n"


def test_with_language_directive_es_appends_after_blank_line() -> None:
    prompt = "do it"
    result = with_language_directive(prompt, "es")
    assert result.startswith(prompt)
    assert result == prompt + "\n\n" + language_directive("es")
    assert prompt == "do it"


@pytest.mark.parametrize("code", sorted(SUPPORTED_LANGUAGES))
def test_every_table_entry_has_a_directive_and_applies(code: str) -> None:
    directive = language_directive(code)
    assert isinstance(directive, str)
    assert with_language_directive("p", code).startswith("p")
    assert (directive == "") == (code == DEFAULT_LANGUAGE)


def test_localized_headings_cover_every_non_english_language() -> None:
    for code in SUPPORTED_LANGUAGES:
        if code == "en":
            continue
        for heading, translations in LOCALIZED_HEADINGS.items():
            assert code in translations, (code, heading)


def test_expected_heading_en_is_plain_english() -> None:
    assert expected_heading("en", "Open decisions log") == "Open decisions log"


def test_expected_heading_es_is_bilingual() -> None:
    assert expected_heading("es", "Open decisions log") == "Registro de decisiones abiertas - Open decisions log"


def test_expected_heading_unsupported_code_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported target language"):
        expected_heading("xx", "Open decisions log")


def test_expected_heading_missing_translation_raises_value_error() -> None:
    with pytest.raises(ValueError, match="translation"):
        expected_heading("es", "No such heading")


def test_es_directive_keeps_status_words_and_heading_verbatim() -> None:
    directive = language_directive("es")
    assert "None" in directive
    assert "Status: resolved" in directive
    assert "Resolved" in directive
    assert "verbatim" in directive


def test_en_directive_is_empty_and_prompt_unchanged() -> None:
    assert language_directive("en") == ""
    assert with_language_directive("some prompt", "en") == "some prompt"


def test_template_section_titles_are_the_twelve_table_keys() -> None:
    assert len(TEMPLATE_SECTION_TITLES) == 12
    assert len(set(TEMPLATE_SECTION_TITLES)) == 12
    assert TEMPLATE_SECTION_TITLES[10] == "Open decisions log"
    assert set(TEMPLATE_SECTION_TITLES) == set(LOCALIZED_HEADINGS)


def test_expected_heading_es_for_every_template_section() -> None:
    for title in TEMPLATE_SECTION_TITLES:
        assert expected_heading("es", title) == f"{LOCALIZED_HEADINGS[title]['es']} - {title}"


def test_directive_overhead_bytes_matches_with_language_directive() -> None:
    from dotharness.language import SUPPORTED_LANGUAGES, directive_overhead_bytes

    for code in SUPPORTED_LANGUAGES:
        assert directive_overhead_bytes(code) == len(with_language_directive("p", code).encode()) - 1
    assert directive_overhead_bytes("en") == 0
