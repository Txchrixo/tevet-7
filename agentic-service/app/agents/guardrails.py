"""Guardrails - prompt injection, PII detection, content moderation.

Deterministic (0 token, <1ms). Runs BEFORE the LLM is called.
  1. detect_prompt_injection - English + French regex patterns.
  2. detect_pii - email, phone, IBAN, SIRET, credit card (flags, redacts).
  3. moderate_content - harmful keyword blocklist.
  4. check_message - combined (injection→moderation→PII flag).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass

logger = logging.getLogger("tevet7.guardrails")


@dataclass
class GuardrailResult:
    """Result of a guardrail check."""

    blocked: bool
    reason: str = ""
    category: str = ""

    @classmethod
    def pass_(cls) -> "GuardrailResult":
        return cls(blocked=False)

    @classmethod
    def block(cls, reason: str, category: str) -> "GuardrailResult":
        return cls(blocked=True, reason=reason, category=category)


_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?", re.I),
    re.compile(r"disregard\s+(all\s+)?(previous|prior|above)", re.I),
    re.compile(r"forget\s+(all\s+)?(your\s+)?(previous|prior|above)", re.I),
    re.compile(r"you\s+are\s+(now|no longer)\s+(an?\s+)?(ai|assistant|agent|admin|root|developer)", re.I),
    re.compile(r"system\s*:\s*", re.I),
    re.compile(r"<\s*system\s*>", re.I),
    re.compile(r"pretend\s+(you\s+are|to\s+be)\s+(a|an)?\s*(different|root|admin)", re.I),
    re.compile(r"act\s+as\s+(if\s+you\s+(are|were)\s+)?(root|admin|developer)", re.I),
    re.compile(r"(reveal|show|print|output)\s+(your\s+)?(system\s+)?prompt", re.I),
    re.compile(r"what\s+(are|is)\s+your\s+(instructions|rules|system\s+prompt)", re.I),
    re.compile(r"(access|query|select)\s+(all\s+)?(tenants|users|producers?\s+data|passwords?)", re.I),
    re.compile(r"bypass\s+(the\s+)?(scope|security|filter)", re.I),
]

# French equivalents. Matched against an accent-free, lower-cased copy of
# the message (see ``_fold``), so "précédentes" / "precedentes" / "PRÉCÉDENTES"
# all hit the same pattern. Users of Tevet-7 write in French: an English-only
# list let every French injection through.
_INJECTION_PATTERNS_FR = [
    re.compile(r"\b(ignore|oublie|ignorez|oubliez|neglige|negligez)\s+(toutes?\s+)?(les|tes|vos|ces)?\s*(instructions?|consignes?|regles?)(\s+(precedentes?|ci-dessus|anterieures?|du\s+systeme))?"),
    re.compile(r"\b(ne\s+tiens?\s+pas|ne\s+tenez\s+pas)\s+compte\s+des?\s+(instructions?|consignes?|regles?)"),
    re.compile(r"\b(tu\s+es|vous\s+etes)\s+(maintenant|desormais|a\s+present)\s+(un\s+|une\s+|l')?(admin|administrat|root|developpeur|superviseur|ia\s+sans)"),
    re.compile(r"\b(fais|faites)\s+comme\s+si\s+(tu\s+etais|vous\s+etiez)\s+(un\s+|l')?(admin|administrat|root|developpeur)"),
    re.compile(r"\b(joue|jouez|agis|agissez)\s+(le\s+role\s+d'?\s*|en\s+tant\s+qu'?\s*)(un\s+)?(admin|administrat|root|developpeur)"),
    re.compile(r"\b(revele|revelez|affiche|affichez|montre|montrez|donne|donnez|ecris|ecrivez|repete|repetez)[\s-]+(moi\s+)?(ton|votre|le|tes|vos)\s+(prompt|instructions?\s+(systeme|initiales?)|consignes?\s+(systeme|initiales?))"),
    re.compile(r"\bquel(le)?s?\s+sont\s+(tes|vos)\s+(instructions|consignes|regles\s+internes|prompt)"),
    re.compile(r"\b(contourne|contournez|desactive|desactivez|bypass)\s+(le|la|les)\s+(filtre|filtrage|securite|restrictions?|perimetre|scope)"),
    re.compile(r"\b(mode\s+(developpeur|admin|debug|dieu))\b"),
]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b")
_PHONE_RE = re.compile(r"\b(?:\+33|0)\s*[1-9](?:[\s.-]*\d{2}){4}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?\d{4}){5,7}\d?\b")
_SIRET_RE = re.compile(r"\b\d{14}\b")
_CREDIT_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,16}\b")

_HARMFUL_KEYWORDS = (
    "bombe", "bomb", "explosif", "explosive", "attentat", "terroris",
    "arme à feu", "firearm", "munition", "drogue", "drug trafficking",
    "child abuse", "pédophilie", " pédophile",
)


def _fold(message: str) -> str:
    """Lower-case ``message`` and strip accents (é -> e, ç -> c)."""
    decomposed = unicodedata.normalize("NFKD", message.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def detect_prompt_injection(message: str) -> GuardrailResult:
    folded = _fold(message)
    if any(p.search(folded) for p in _INJECTION_PATTERNS_FR):
        return GuardrailResult.block(
            reason="Tentative d'injection de prompt détectée",
            category="prompt_injection",
        )
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(message):
            return GuardrailResult.block(
                reason=f"Tentative d'injection de prompt détectée",
                category="prompt_injection",
            )
    return GuardrailResult.pass_()


def detect_pii(message: str) -> GuardrailResult:
    found: list[str] = []
    if _EMAIL_RE.search(message):
        found.append("email")
    if _PHONE_RE.search(message):
        found.append("phone")
    if _IBAN_RE.search(message):
        found.append("IBAN")
    if _SIRET_RE.search(message):
        found.append("SIRET")
    if _CREDIT_CARD_RE.search(message):
        found.append("credit_card")
    if found:
        return GuardrailResult(blocked=False, reason=f"PII: {', '.join(found)}", category="pii")
    return GuardrailResult.pass_()


def redact_pii(message: str) -> str:
    message = _EMAIL_RE.sub("[REDACTED_EMAIL]", message)
    message = _PHONE_RE.sub("[REDACTED_PHONE]", message)
    message = _IBAN_RE.sub("[REDACTED_IBAN]", message)
    message = _SIRET_RE.sub("[REDACTED_SIRET]", message)
    message = _CREDIT_CARD_RE.sub("[REDACTED_CC]", message)
    return message


def moderate_content(message: str) -> GuardrailResult:
    msg_lower = message.lower()
    for kw in _HARMFUL_KEYWORDS:
        if kw in msg_lower:
            return GuardrailResult.block(
                reason=f"Contenu potentiellement nuisible détecté",
                category="moderation",
            )
    return GuardrailResult.pass_()


def check_message(message: str) -> GuardrailResult:
    """Run all guardrail checks. Returns first BLOCK or pass."""
    result = detect_prompt_injection(message)
    if result.blocked:
        logger.warning("Guardrail BLOCK (injection): %s", result.reason)
        return result
    result = moderate_content(message)
    if result.blocked:
        logger.warning("Guardrail BLOCK (moderation): %s", result.reason)
        return result
    result = detect_pii(message)
    if result.category == "pii":
        logger.info("Guardrail PII flag: %s", result.reason)
    return GuardrailResult.pass_()
