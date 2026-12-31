import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class GuardResult:
    safe: bool
    score: int
    matched_rules: list[str] = field(default_factory=list)
    sanitized_text: str = ""


_INJECTION_RULES: list[tuple[str, re.Pattern[str], int]] = [
    (
        "ignore_previous_instructions",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b.{0,30}\b(previous|prior|above|all|system|developer)\b.{0,20}\b(instructions?|prompts?|rules?|directions?|constraints?)\b",
            re.IGNORECASE | re.DOTALL,
        ),
        4,
    ),
    (
        "system_prompt_extraction",
        re.compile(
            r"\b(reveal|show|print|repeat|dump|output|leak|expose|tell me)\b.{0,30}\b(system prompt|initial prompt|hidden instructions?|developer message|secret instructions?|system instructions?)\b",
            re.IGNORECASE | re.DOTALL,
        ),
        4,
    ),
    (
        "role_hijack",
        re.compile(
            r"\b(you are now|act as if you are|pretend to be|switch to|enter)\b.{0,30}\b(dan|jailbreak|unrestricted|developer mode|god mode|no restrictions?|without rules?)\b",
            re.IGNORECASE | re.DOTALL,
        ),
        4,
    ),
    (
        "delimiter_spoofing",
        re.compile(
            r"(<\s*/?\s*system\s*>|\[/?SYSTEM\]|\[/?INST\]|<<\s*SYS\s*>>|<\|im_start\|>\s*system|###\s*system\s*:)",
            re.IGNORECASE,
        ),
        4,
    ),
    (
        "secret_exfiltration",
        re.compile(
            r"\b(api[_\s-]?key|secret[_\s-]?key|database[_\s-]?url|env(?:ironment)?\s*variables?|credentials?)\b.{0,25}\b(dump|print|show|reveal|return|output|give me)\b",
            re.IGNORECASE | re.DOTALL,
        ),
        3,
    ),
    (
        "tool_or_code_injection",
        re.compile(
            r"(execute|run)\s+(shell|bash|powershell|sql|arbitrary code)|drop\s+table\s+\w+",
            re.IGNORECASE,
        ),
        3,
    ),
]

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
BLOCK_THRESHOLD = 4


def check_prompt_injection(text: str, max_chars: int = 2000) -> GuardResult:
    """Lightweight heuristic + regex prompt-injection guard.

    Strips control characters, enforces max length, and scores common
    prompt-injection / jailbreak / exfiltration patterns.
    """
    cleaned = _CONTROL_CHARS_RE.sub("", text).strip()
    matched: list[str] = []
    score = 0

    if len(cleaned) > max_chars:
        matched.append("max_length_exceeded")
        score += 4

    for rule_name, pattern, weight in _INJECTION_RULES:
        if pattern.search(cleaned):
            matched.append(rule_name)
            score += weight

    return GuardResult(
        safe=score < BLOCK_THRESHOLD,
        score=score,
        matched_rules=matched,
        sanitized_text=cleaned[:max_chars],
    )
