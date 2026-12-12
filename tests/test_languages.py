import pytest

from telerouter.voice import languages


@pytest.mark.parametrize("ref,code", [("tr", "tr"), ("tr-TR", "tr"), ("TR_tr", "tr"), ("Turkish", "tr"),
                                      ("Türkçe", "tr"), ("  german ", "de"), ("", "")])
def test_normalize(ref, code):
    assert languages.normalize(ref) == code


def test_unknown_language_lists_the_supported_ones():
    with pytest.raises(languages.UnknownLanguage, match="supported: en .*tr \\(turkish\\)"):
        languages.normalize("klingon")


def test_voice_keeps_the_configured_one_when_it_speaks_the_language():
    assert languages.voice_for("", "en_GB-alan-medium") == "en_GB-alan-medium"
    assert languages.voice_for("en", "en_GB-alan-medium") == "en_GB-alan-medium"
    assert languages.voice_for("tr", "en_US-lessac-medium") == "tr_TR-dfki-medium"


def test_every_language_has_a_voice_and_phrases():
    for code, (voice, _) in languages.LANGUAGES.items():
        assert voice.startswith(code + "_")
        assert "{sender}" not in languages.intro(code, "Jarvis")
        assert "Ali" in languages.intro(code, "Jarvis", "Ali")
        assert languages.goodbye(code, True) and languages.goodbye(code, False)


def test_intro_without_language_is_the_old_english_one():
    assert languages.intro("", "Jarvis") == "Hello, this is Jarvis with a message."
    assert languages.intro("", "Jarvis", "Salih") == "Hello, this is Jarvis, with a message from Salih."


@pytest.mark.parametrize("text,want", [("yes", "yes"), ("Yes, call him.", "yes"), ("evet", "yes"),
                                       ("tamam ara", "yes"), ("go ahead", "yes"), ("okay!", "yes"),
                                       ("no", "no"), ("hayır", "no"), ("don't call him", "no"),
                                       ("yes... no wait", "no"), ("what's the weather", ""), ("", "")])
def test_owner_answer(text, want):
    from telerouter.approval import answer
    assert answer(text) == want
