"""Languages for calls an agent places to other people (phone_message / start_voice_call with `language`).

A friend may not speak the language the owner set for telerouter. Each language here maps to a Piper voice
(downloaded by wyoming-piper on first use) and to Whisper's language code, plus the few fixed sentences
telerouter says itself in such a call (the intro and the goodbye). The message itself is written by the agent.
"""
from __future__ import annotations

# code -> (Piper voice, names people use for it)
LANGUAGES: dict[str, tuple[str, tuple[str, ...]]] = {
    "en": ("en_US-lessac-medium", ("english", "ingilizce")),
    "tr": ("tr_TR-dfki-medium", ("turkish", "türkçe", "turkce")),
    "de": ("de_DE-thorsten-medium", ("german", "deutsch", "almanca")),
    "fr": ("fr_FR-siwis-medium", ("french", "français", "francais", "fransızca")),
    "es": ("es_ES-davefx-medium", ("spanish", "español", "espanol", "ispanyolca")),
    "it": ("it_IT-paola-medium", ("italian", "italiano", "italyanca")),
    "pt": ("pt_BR-faber-medium", ("portuguese", "português", "portugues", "portekizce")),
    "nl": ("nl_NL-mls-medium", ("dutch", "nederlands", "flemish", "hollandaca")),
    "ru": ("ru_RU-irina-medium", ("russian", "русский", "rusça", "rusca")),
    "ar": ("ar_JO-kareem-medium", ("arabic", "العربية", "arapça", "arapca")),
}

# intro without / with a sender, goodbye after a reply / without one
_PHRASES: dict[str, tuple[str, str, str, str]] = {
    "en": ("Hello, this is {agent} with a message.",
           "Hello, this is {agent}, with a message from {sender}.",
           "Thank you. Goodbye.", "Goodbye."),
    "tr": ("Merhaba, ben {agent}. Size bir mesaj iletiyorum.",
           "Merhaba, ben {agent}. Size {sender} adına bir mesaj iletiyorum.",
           "Teşekkürler. Hoşça kalın.", "Hoşça kalın."),
    "de": ("Hallo, hier ist {agent} mit einer Nachricht.",
           "Hallo, hier ist {agent} mit einer Nachricht von {sender}.",
           "Danke. Auf Wiederhören.", "Auf Wiederhören."),
    "fr": ("Bonjour, ici {agent} avec un message.",
           "Bonjour, ici {agent} avec un message de la part de {sender}.",
           "Merci. Au revoir.", "Au revoir."),
    "es": ("Hola, soy {agent} con un mensaje.",
           "Hola, soy {agent} con un mensaje de parte de {sender}.",
           "Gracias. Adiós.", "Adiós."),
    "it": ("Ciao, sono {agent} con un messaggio.",
           "Ciao, sono {agent} con un messaggio da parte di {sender}.",
           "Grazie. Arrivederci.", "Arrivederci."),
    "pt": ("Olá, aqui é {agent} com uma mensagem.",
           "Olá, aqui é {agent} com uma mensagem de {sender}.",
           "Obrigado. Tchau.", "Tchau."),
    "nl": ("Hallo, met {agent}, met een bericht.",
           "Hallo, met {agent}, met een bericht van {sender}.",
           "Dank je. Tot ziens.", "Tot ziens."),
    "ru": ("Здравствуйте, это {agent}, у меня для вас сообщение.",
           "Здравствуйте, это {agent}, у меня для вас сообщение от {sender}.",
           "Спасибо. До свидания.", "До свидания."),
    "ar": ("مرحبا، معك {agent} برسالة.",
           "مرحبا، معك {agent} برسالة من {sender}.",
           "شكرا. مع السلامة.", "مع السلامة."),
}


class UnknownLanguage(ValueError):
    pass


def supported() -> str:
    return ", ".join(f"{c} ({names[0]})" for c, (_, names) in LANGUAGES.items())


def normalize(lang: str) -> str:
    """'tr', 'tr-TR', 'tr_TR', 'Turkish', 'Türkçe' -> 'tr'; '' -> ''. Raises UnknownLanguage."""
    v = " ".join((lang or "").strip().lower().split())
    if not v:
        return ""
    code = v.replace("_", "-").split("-")[0]
    if code in LANGUAGES:
        return code
    for c, (_, names) in LANGUAGES.items():
        if v in names:
            return c
    raise UnknownLanguage(f"unsupported language '{lang}'; supported: {supported()}")


def voice_for(code: str, default_voice: str) -> str:
    """The Piper voice for a language; the configured voice when it already speaks it (or no language given)."""
    if not code or default_voice.lower().startswith(code + "_"):
        return default_voice
    return LANGUAGES[code][0]


def intro(code: str, agent: str, sender: str = "") -> str:
    p = _PHRASES.get(code or "en", _PHRASES["en"])
    sender = " ".join(sender.split())[:60]
    return (p[1] if sender else p[0]).format(agent=agent, sender=sender)


def goodbye(code: str, replied: bool) -> str:
    p = _PHRASES.get(code or "en", _PHRASES["en"])
    return p[2] if replied else p[3]
