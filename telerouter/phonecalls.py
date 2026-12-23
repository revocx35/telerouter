"""Calls the owner's phone makes itself, from its own SIM (0.42, Android app 0.6).

The phone keeps its own list of contacts, picked one by one in the app ("This phone" -> "Phone calls"). It is separate
from telerouter's connections (PBX, wa2sip, ...): telerouter never stores it. The app sends it on each connection
(`phone_contacts`: id, name and number type, **never the number**) and it is gone when the phone disconnects.

    agent: call_from_phone("dad") -> owner's yes -> {"type": "place_call", "id", "contact"} -> phone looks the number up
    in its own list and dials -> {"type": "call_result", "id", "ok", "error"} -> the phone closes the conversation

So only the phone that asked can be made to call, only while its assistant is open, and only people the owner picked there.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_CONTACTS = 100
RESULT_TIMEOUT_S = 12.0
FEATURE = "phone_calls"           # in config.features: the app sends its contacts only to a telerouter that knows them
_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


@dataclass(frozen=True)
class PhoneContact:
    """Looks like models.Contact where names are matched and calls are approved."""
    id: str
    label: str                    # the name the owner gave it in the app
    number_type: str = ""         # "mobile", "home", ...
    kind: str = "phone"
    alias: str = ""
    number: str = ""              # stays on the phone

    @property
    def name(self) -> str:
        return f"{self.label} {self.number_type}".strip()


def _clean(v, limit: int) -> str:
    if not isinstance(v, str):
        return ""
    return " ".join("".join(c if c.isprintable() and c not in "<>" else " " for c in v).split())[:limit]


def parse(raw) -> list[PhoneContact]:
    """The contacts in a `phone_contacts` message; malformed entries and repeated ids are dropped."""
    out: dict[str, PhoneContact] = {}
    for c in raw[:MAX_CONTACTS] if isinstance(raw, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or not _ID.match(c["id"]):
            continue
        name = _clean(c.get("name"), 60)
        if name:
            out.setdefault(c["id"], PhoneContact(c["id"], name, _clean(c.get("number_type"), 20)))
    return list(out.values())
