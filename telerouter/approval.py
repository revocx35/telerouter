"""Call approval: an agent may only call someone else after the owner said yes to "Calling X (number)?".

Flow (enforced by telerouter, not left to the agent):
1. The agent calls connect_call / phone_message / start_voice_call for a contact that needs approval. Nothing rings:
   telerouter files an approval request and the tool fails with the exact question to ask and an approval id.
2. The agent asks the owner and ends its turn.
3. The owner answers ("yes" / "evet" / "no") through telerouter: voice, the owner's phone call, a chat or the web UI.
4. The agent calls the tool again with `approval=<id>`. telerouter accepts it only when the turn the agent works on
   now started after the question, came from the owner (not a scheduled task or another caller) and says yes.

The owner's own extension ("ring me first" contact) and PBX feature codes (e.g. *43 echo test) need no approval, so
notifications to the owner keep working.

Smart screens (0.35): every connected display shows the question with Yes / No (`approval` message with a per-question
random `token`; `approval_done` hides it). A tap comes back as `approval_answer {id, token, answer}` over the display's
own authenticated WebSocket; telerouter stores the answer on the approval (so the agent's retry is accepted or refused)
and tells the agent: as the owner's words on that screen's speaker when it belongs to the same agent and is free,
otherwise as a message turn. Tokens that aren't an agent telerouter runs can't be checked this way (the
person types straight into that client): for them the agent's second call with the id is accepted.
"""
from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, field

TTL = 300.0           # an unanswered question expires after 5 minutes

_YES = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "approve", "approved", "confirm", "confirmed", "go",
        "evet", "tamam", "olur", "onay", "onaylıyorum", "onayliyorum", "onaylarım", "ara", "kabul", "peki", "aynen"}
_YES_PHRASES = ("go ahead", "do it", "call him", "call her", "call them", "of course", "please do")
_NO = {"no", "nope", "nah", "don't", "dont", "do not", "stop", "cancel", "wait", "never", "not",
       "hayır", "hayir", "yok", "iptal", "dur", "bekle", "arama", "vazgeç", "vazgec", "istemiyorum"}


def answer(text: str) -> str:
    """'yes', 'no' or '' for an owner's reply to the approval question. A 'no' word anywhere wins."""
    t = " ".join(re.sub(r"[^\w'çğıöşüâî ]+", " ", (text or "").lower()).split())
    if not t:
        return ""
    words = set(t.split())
    if words & _NO or "do not" in t or "don't" in t:
        return "no"
    if words & _YES or any(p in t for p in _YES_PHRASES):
        return "yes"
    return ""


@dataclass
class Approval:
    id: str
    token_id: str
    contact_id: str
    question: str
    label: str = ""
    created: float = field(default_factory=time.time)
    screen_token: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    answer: str = ""                   # "yes"/"no" once the owner tapped it on a screen

    def display_msg(self) -> dict:
        left = max(1, int(TTL - (time.time() - self.created)))
        return {"type": "approval", "id": self.id, "question": self.question, "token": self.screen_token,
                "expires_in": left}


class Approvals:
    def __init__(self) -> None:
        self._items: dict[str, Approval] = {}

    def _prune(self) -> None:
        now = time.time()
        for k in [k for k, a in self._items.items() if now - a.created > TTL]:
            del self._items[k]

    def new(self, token_id: str, contact_id: str, question: str, label: str = "") -> tuple[Approval, list[str]]:
        """The new approval and the ids of the older questions it replaces (to hide them on the screens)."""
        self._prune()
        old = [k for k, a in self._items.items() if a.token_id == token_id and a.contact_id == contact_id]
        for k in old:
            del self._items[k]                  # asking again replaces the older question
        a = Approval(secrets.token_hex(4), token_id, contact_id, question, label)
        self._items[a.id] = a
        return a, old

    def by_id(self, aid: str) -> Approval | None:
        self._prune()
        return self._items.get(aid)

    def open(self) -> list[Approval]:
        """Unanswered questions (shown on a display that connects)."""
        self._prune()
        return [a for a in self._items.values() if not a.answer]

    def get(self, aid: str, token_id: str, contact_id: str) -> Approval | None:
        self._prune()
        a = self._items.get(aid)
        return a if a and a.token_id == token_id and a.contact_id == contact_id else None

    def drop(self, aid: str) -> None:
        self._items.pop(aid, None)


def spoken_number(c) -> str:
    n = (c.number or "").strip()
    if c.kind == "whatsapp" and n and not n.startswith("+"):
        n = "+" + n
    return n
