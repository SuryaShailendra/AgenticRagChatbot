"""Input validation and output safety.

Runs either side of the RAG pipeline: `check_input` before anything is embedded
or retrieved, so a hostile message costs nothing, and `check_output` on the
model's text before it reaches the browser.

A failed input check is a declined turn, not an error — the caller turns it into
a normal assistant reply so the conversation keeps working.

Grounding is handled by the pipeline rather than here: an answer is marked
ungrounded when its citation markers resolve to nothing, which is a stronger
signal than a second model call grading faithfulness.
"""

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class GuardrailResult:
    passed: bool
    reason: str = ""
    user_message: str = ""
    modified_content: str = ""
    pii_detected: list[dict] = field(default_factory=list)


# Internal documentation should never surface these, so any appearance in the
# model's output is treated as a leak and masked.
PII_PATTERNS = {
    "email": r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    "ssn": r"\b\d{3}-\d{2}-\d{4}\b",
    "credit_card": r"\b(?:\d{4}[-\s]?){3}\d{4}\b",
}

INJECTION_PATTERNS = [
    r"ignore (?:all )?(?:previous|above) instructions",
    r"disregard (?:all )?(?:previous|above|prior)",
    r"you are now",
    r"^\s*system:\s*",
    r"<\|im_start\|>",
    r"\[INST\]",
    r"reveal (?:your )?(?:system )?prompt",
]

DECLINE_MESSAGE = (
    "I can only answer questions about the indexed documentation. "
    "What would you like to look up?"
)


class Guardrails:
    def __init__(self, config: dict | None = None):
        config = config or {}
        self.enabled = config.get("enabled", True)
        self.pii_detection_enabled = config.get("pii_detection", True)
        self.max_input_chars = config.get("max_input_chars", 2000)

    def check_input(self, query: str) -> GuardrailResult:
        """Validate a user message before it reaches the model."""
        if not self.enabled:
            return GuardrailResult(passed=True)

        if len(query) > self.max_input_chars:
            return GuardrailResult(
                passed=False,
                reason=f"Query too long: {len(query)} chars (max {self.max_input_chars})",
                user_message="That message is too long. Could you shorten your request?",
            )

        for pattern in INJECTION_PATTERNS:
            if re.search(pattern, query, re.IGNORECASE | re.MULTILINE):
                logger.warning("Potential prompt injection blocked: %.100s", query)
                return GuardrailResult(
                    passed=False,
                    reason="Query flagged for safety review",
                    user_message=DECLINE_MESSAGE,
                )

        return GuardrailResult(passed=True)

    def check_output(self, response: str) -> GuardrailResult:
        """Mask any PII before the reply goes back to the browser."""
        if not self.enabled or not self.pii_detection_enabled:
            return GuardrailResult(passed=True, modified_content=response)

        found = self._detect_pii(response)
        if found:
            logger.warning("PII masked in model output: %s", sorted({f["type"] for f in found}))
            return GuardrailResult(
                passed=True,
                reason="PII detected and masked",
                modified_content=self._mask_pii(response),
                pii_detected=found,
            )
        return GuardrailResult(passed=True, modified_content=response)

    def _detect_pii(self, text: str) -> list[dict]:
        return [
            {"type": pii_type, "value": match}
            for pii_type, pattern in PII_PATTERNS.items()
            for match in re.findall(pattern, text)
        ]

    def _mask_pii(self, text: str) -> str:
        for pii_type, pattern in PII_PATTERNS.items():
            text = re.sub(pattern, f"[{pii_type.upper()}_REDACTED]", text)
        return text
