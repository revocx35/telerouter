"""What usage would cost at API rates: LiteLLM's public price table, the owner's own prices, and the sums.

The table is one public file; the request carries nothing about this installation or its usage. Pricing rules
(cache reads and writes, 1-hour cache writes, Fast mode, long-context tiers) follow T3 Code (MIT, THIRD_PARTY.md).
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

import httpx

from .store import write_private

log = logging.getLogger("telerouter.usage")

URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
MAX_BYTES = 32 << 20
MAX_AGE = 24 * 3600
RETRY = 3600
MAKERS = ("anthropic", "openai", "gemini")
TIER_RE = re.compile(r"^input_cost_per_token_above_(\d{1,7})k_tokens(?:_priority|_ultrafast)?$")
# family names say nothing about the generation, so they have no price
NO_PRICE = {"", "<synthetic>", "synthetic", "opus", "sonnet", "haiku", "fable"}

Rates = tuple[float, float, float, float, float]      # input, output, cache read, cache write, 1-hour cache write


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e6 else None


def _rates(e: dict, suffix: str, base: Rates | None = None, output: float | None = None) -> Rates | None:
    inp = _num(e.get("input_cost_per_token" + suffix))
    out = _num(e.get("output_cost_per_token" + suffix))
    out = output if out is None else out
    if inp is None or out is None:
        return None

    def cache(name: str, i: int, fallback: float) -> float:
        v = _num(e.get(name + suffix))
        if v is not None:
            return v
        return base[i] / base[0] * inp if base and base[0] > 0 else fallback
    write = cache("cache_creation_input_token_cost", 3, inp)
    return (inp, out, cache("cache_read_input_token_cost", 2, inp), write,
            cache("cache_creation_input_token_cost_above_1hr", 4, write))


def _speeds(e: dict, base: Rates, suffix: str = "") -> dict[str, Rates | None]:
    extra = e.get("provider_specific_entry")
    fast = _num(extra.get("fast")) if isinstance(extra, dict) else None
    return {"standard": base,
            "fast": tuple(x * fast for x in base) if fast else _rates(e, suffix + "_priority", base),
            "ultrafast": _rates(e, suffix + "_ultrafast", base)}


def model_rate(e: dict) -> dict | None:
    """{"speeds": {...}, "tiers": [(threshold, speeds), ...highest first]}"""
    base = _rates(e, "")
    if base is None:
        return None
    limits = sorted({int(m.group(1)) for k in e if (m := TIER_RE.match(k))}, reverse=True)
    tiers = []
    for k in limits:
        suffix = f"_above_{k}k_tokens"
        std = _rates(e, suffix, base, base[1]) or base
        tiers.append((k * 1000, _speeds(e, std, suffix)))
    return {"speeds": _speeds(e, base), "tiers": tiers}


def compact(document) -> dict[str, dict]:
    """Only the two makers' models and only their price fields (the full table is 5 MB)."""
    if not isinstance(document, dict):
        raise ValueError("not a price table")
    out: dict[str, dict] = {}
    for name in sorted(document, key=lambda n: "/" in str(n)):          # a bare name beats a prefixed one
        e = document[name]
        if not isinstance(e, dict) or e.get("litellm_provider") not in MAKERS:
            continue
        key = str(name).strip().lower().rsplit("/", 1)[-1]
        if key in out or _rates(e, "") is None:
            continue
        out[key] = {k: v for k, v in e.items() if "cost" in k and _num(v) is not None and "batches" not in k}
        if isinstance(e.get("provider_specific_entry"), dict):
            out[key]["provider_specific_entry"] = {"fast": e["provider_specific_entry"].get("fast")}
    if not out:
        raise ValueError("no prices in the table")
    return out


class Prices:
    def __init__(self, path: Path, transport: httpx.AsyncBaseTransport | None = None):
        self.path, self.transport = path, transport
        self.fetched_at = self.tried_at = 0.0
        self.error = ""
        self.missing: set[str] = set()       # models the last table did not have either
        self.table: dict[str, dict] = {}
        try:
            d = json.loads(path.read_text())
            self._use(d["models"])
            self.fetched_at = float(d["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def _use(self, models: dict) -> None:
        self.table = {k: r for k, e in models.items() if (r := model_rate(e))}

    def lookup(self, model: str) -> dict | None:
        key = model.strip().lower().split("[", 1)[0].rsplit("/", 1)[-1]
        # Antigravity appends an effort setting to the API model name.
        # Prefer an exact price and never guess across model generations.
        if key not in self.table and key.startswith(("gemini-", "claude-")):
            key = re.sub(r"-(?:tiered-)?(?:low|medium|high)$", "", key)
        return None if key in NO_PRICE else self.table.get(key)

    def unlisted(self, model: str) -> bool:
        return model.strip().lower().split("[", 1)[0] not in NO_PRICE and self.lookup(model) is None

    async def refresh(self, models: list[str]) -> bool:
        """Fetch the table when it is a day old, or an hour old and a new model in use is not in it."""
        now = time.time()
        missing = {m for m in models if self.unlisted(m)}
        if now - self.tried_at < RETRY or now - self.fetched_at < (RETRY if missing - self.missing else MAX_AGE):
            return False
        self.tried_at = now
        try:
            async with httpx.AsyncClient(verify=True, follow_redirects=False, transport=self.transport,
                                         timeout=httpx.Timeout(20, read=60)) as c:
                async with c.stream("GET", URL) as r:
                    if r.status_code != 200:
                        raise ValueError(f"HTTP {r.status_code}")
                    data = bytearray()
                    async for chunk in r.aiter_bytes():
                        data += chunk
                        if len(data) > MAX_BYTES:
                            raise ValueError("too large")
            table = compact(json.loads(data))
            self._use(table)
            write_private(self.path, json.dumps({"fetched_at": now, "models": table}))
        except (httpx.HTTPError, ValueError, OSError) as e:
            self.error = "Could not update model prices."
            log.warning("model prices: %s", e or e.__class__.__name__)
            return False
        self.fetched_at, self.error = now, ""
        self.missing = {m for m in models if self.unlisted(m)}
        return True


def own_rate(p) -> dict:
    """The owner's price (USD per million tokens); empty cache prices use the input price."""
    m = 1e-6
    write = (p.input if p.cache_write is None else p.cache_write) * m
    r: Rates = (p.input * m, p.output * m, (p.input if p.cache_read is None else p.cache_read) * m, write, write)
    return {"speeds": {"standard": r, "fast": None, "ultrafast": None}, "tiers": []}


def _at(rate: dict, speed: str, prompt: int) -> Rates:
    tier = next((s for limit, s in rate["tiers"] if prompt > limit), None)
    base = rate["speeds"]
    if speed == "standard":
        return (tier or base)["standard"]
    return ((tier or {}).get(speed) or base.get(speed) or (tier or base)["standard"])


def _split(tokens: tuple, r: Rates) -> list[float]:
    inp, read, write, hour, out = tokens
    hour = min(hour, write)
    return [inp * r[0], read * r[2], (write - hour) * r[3] + hour * r[4], out * r[1]]


def price(rate: dict | None, tokens: tuple, speed: str = "standard", reported: float | None = None):
    """tokens = (input, cache read, cache write, of that 1-hour, output).
    -> (cost, [input, read, write, output] or None, speed premium, cache savings) or None when unpriced."""
    if rate is None:
        return None if reported is None else (reported, None, 0.0, 0.0)
    prompt = tokens[0] + tokens[1] + tokens[2]
    r = _at(rate, speed, prompt)
    parts = _split(tokens, r)
    cost = sum(parts)
    savings = tokens[1] * (r[0] - r[2])
    if reported is not None and cost <= 0:
        return reported, None, 0.0, savings
    premium = 0.0 if speed == "standard" else cost - sum(_split(tokens, _at(rate, "standard", prompt)))
    scale = 1.0 if reported is None else reported / cost
    return cost * scale, [x * scale for x in parts], premium * scale, savings
