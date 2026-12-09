"""Script guardrails: port of Kashify lib/viral/guardrails/{similarity,impersonation,claims,index}.ts
plus the WMV brand checks (words, brand names, typed numbers, line/word limits, end card).

All checks are pure functions; `run_script_guardrails` returns a report and the feedback text
the writer feeds back into the next attempt.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import brand, config

# ── Similarity (similarity.ts) ──

STOPWORDS = {"the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "for", "with", "is", "it", "this", "that",
             "you", "your", "i", "my", "we", "our", "so", "if", "at", "by", "as", "be", "are", "was"}


def normalize_for_shingles(text: str) -> list[str]:
    text = re.sub(r"[’']", "", (text or "").lower())
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return [w for w in text.split() if w]


def word_shingles(words: list[str], n: int = 4) -> list[str]:
    """Ordered, de-duplicated n-grams (a JS Set keeps insertion order); all-stopword grams skipped."""
    out: dict[str, None] = {}
    for i in range(len(words) - n + 1):
        gram = words[i:i + n]
        if all(w in STOPWORDS for w in gram):
            continue
        out[" ".join(gram)] = None
    return list(out)


def containment(candidate: Iterable[str], source: set[str]) -> float:
    cand = list(candidate)
    if not cand:
        return 0.0
    return sum(1 for s in cand if s in source) / len(cand)


def longest_common_word_run(a: list[str], b: list[str]) -> tuple[int, str]:
    if not a or not b:
        return 0, ""
    positions: dict[str, list[int]] = {}
    for j, word in enumerate(b):
        positions.setdefault(word, []).append(j)
    best, best_end = 0, 0
    prev: dict[int, int] = {}
    for i, word in enumerate(a):
        current: dict[int, int] = {}
        for j in positions.get(word, []):
            run = prev.get(j - 1, 0) + 1
            current[j] = run
            if run > best:
                best, best_end = run, i
        prev = current
    return best, " ".join(a[best_end - best + 1:best_end + 1]) if best else ""


def check_similarity(script_texts: list[str], source_texts: list[str], max_containment: float,
                     max_longest_run: int, shingle_size: int = 4) -> dict:
    script_words = normalize_for_shingles(" \n ".join(script_texts))
    source_words = normalize_for_shingles(" \n ".join(source_texts))
    script_sh = word_shingles(script_words, shingle_size)
    source_sh = set(word_shingles(source_words, shingle_size))
    score = containment(script_sh, source_sh)
    run_len, run_phrase = longest_common_word_run(script_words, source_words)
    offending = [s for s in script_sh if s in source_sh][:8]
    if run_len >= max_longest_run and run_phrase and run_phrase not in offending:
        offending.insert(0, run_phrase)
    passed = not source_sh or (score < max_containment and run_len < max_longest_run)
    return {"containment": round(score, 3), "longestRun": run_len, "passed": passed, "offendingPhrases": offending[:8]}


def banned_phrases_from_source(hook: str | None, transcript: str | None, caption: str | None,
                               max_items: int = 12) -> list[str]:
    """script-prompt.ts bannedPhrasesFromSource: the source hook + evenly spaced 5-grams."""
    phrases: list[str] = []
    if hook and hook.strip():
        phrases.append(hook.strip())
    shingles = word_shingles(normalize_for_shingles(" ".join([transcript or "", caption or ""])), 5)
    step = max(1, len(shingles) // max_items)
    i = 0
    while i < len(shingles) and len(phrases) < max_items + 1:
        phrases.append(shingles[i])
        i += step
    return list(dict.fromkeys(phrases))[:max_items + 1]


# ── Impersonation (impersonation.ts) ──

GENERIC_NAME_TOKENS = {"the", "official", "real", "its", "im", "coach"}


def _name_tokens(full_name: str | None) -> list[str]:
    if not full_name:
        return []
    cleaned = re.sub(r"[^a-z0-9\s]", " ", full_name.lower())
    return [t for t in cleaned.split() if len(t) >= 3 and t not in GENERIC_NAME_TOKENS]


def check_impersonation(script_text: str, source_username: str | None, source_full_name: str | None = None,
                        creator_name: str | None = "Where's My Vibe") -> dict:
    text = script_text.lower()
    hits: list[str] = []
    handle = (source_username or "").lower().lstrip("@")
    if len(handle) >= 3 and re.search(rf"(^|[^a-z0-9_])@?{re.escape(handle)}([^a-z0-9_]|$)", text, re.I):
        hits.append(f"@{handle}")
    creator_tokens = set(_name_tokens(creator_name))
    tokens = [t for t in _name_tokens(source_full_name) if t not in creator_tokens]
    full = " ".join(tokens)
    if len(tokens) >= 2 and full in text:
        hits.append(source_full_name or full)
    for token in tokens:
        if len(token) >= 5 and re.search(rf"\b(i am|im|i'm|this is|my name is|as)\s+{re.escape(token)}\b", text, re.I):
            hits.append(token)
    return {"passed": not hits, "hits": list(dict.fromkeys(hits))}


# ── Claims (claims.ts) ──

CLAIM_PATTERNS: dict[str, list[re.Pattern]] = {
    "income": [
        re.compile(r"\$\s?\d[\d,.]*\s?(k|m)?\s*(/|per|a|each|every)\s*(day|week|month|year|mo|yr)", re.I),
        re.compile(r"\b(make|earn|made|earned|earning|generate|pull in|bring in)\b[^.\n]{0,40}\$\s?\d[\d,.]*\s?(k|m)?", re.I),
        re.compile(r"\b(six|seven|6|7)[- ]figures?\b", re.I),
        re.compile(r"\bpassive income\b", re.I),
        re.compile(r"\b(quit|replace) (your|my) (9[- ]?(to|-)?5|job|day job) in \d+", re.I),
        re.compile(r"\b(retire(d)? (my|your) (husband|wife|partner|parents))\b", re.I),
    ],
    "medical": [
        re.compile(r"\b(cure|cures|cured|heal|heals|healed|reverse|reverses|reversed)\b[^.\n]{0,30}\b(anxiety|depression|diabetes|cancer|pcos|adhd|acne|insomnia|disease|illness|pain)\b", re.I),
        re.compile(r"\blose \d+\s?(lbs|pounds|kg|kilos)\b", re.I),
        re.compile(r"\b(clinically|medically|doctor)[- ](proven|approved)\b", re.I),
        re.compile(r"\bno (side effects|diet needed)\b", re.I),
    ],
    "guaranteed_results": [
        re.compile(r"\bguarantee(d|s)?\b", re.I),
        re.compile(r"\b(100|one hundred)\s?%\s?(works|success|results|effective|proven)", re.I),
        re.compile(r"\b(fool[- ]?proof|fail[- ]?proof|never fails?|can't fail|cannot fail)\b", re.I),
        re.compile(r"\b(will|you'll) (definitely|certainly|absolutely) (make|earn|get|see|lose)\b", re.I),
    ],
    "testimonial": [
        re.compile(r"\b(my|our) (student|client|customer)s? (made|earned|lost|went from)\b[^.\n]{0,40}\d", re.I),
        re.compile(r"\bresults like (sarah|john|maria|jessica|mike)\b", re.I),
    ],
    "before_after": [
        re.compile(r"\bbefore (and|&) after\b", re.I),
        re.compile(r"\bwent from \d[^.\n]{0,20} to \d", re.I),
        re.compile(r"\btransformation (photo|pic|picture)s?\b", re.I),
    ],
}
# WMV's fixed claim rules (Kashify reads these toggles from persona section 6).
WMV_BLOCKED_CLAIMS = {"income", "medical", "guaranteed_results", "testimonial"}


def check_claims(text: str, blocked_categories: set[str] | None = None, banned_words: list[str] | None = None) -> dict:
    blocked_set = WMV_BLOCKED_CLAIMS if blocked_categories is None else blocked_categories
    blocked, warnings, seen = [], [], set()
    for category, patterns in CLAIM_PATTERNS.items():
        for pattern in patterns:
            match = pattern.search(text)
            if not match:
                continue
            phrase = match.group(0).strip()[:80]
            key = f"{category}:{phrase.lower()}"
            if key in seen:
                continue
            seen.add(key)
            (blocked if category in blocked_set else warnings).append({"phrase": phrase, "category": category})
    for word in banned_words or []:
        word = word.strip()
        if not word:
            continue
        match = re.search(rf"\b{re.escape(word)}\b", text, re.I)
        if match:
            blocked.append({"phrase": match.group(0), "category": "guaranteed_results"})
    return {"blocked": blocked, "warnings": warnings, "passed": not blocked}


# ── WMV brand checks ──

TOKEN_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
NUMBER_RE = re.compile(r"\d(?:[\d,.:/]*\d)?")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF]")
WORD_RULES = (
    ("ai", re.compile(r"\bA\.?I\b", re.I), 'Never say "AI" (the engine, not the car).'),
    ("download", re.compile(r"\bdownload\w*", re.I), 'Never say "download": WMV is a free website, no app.'),
    ("exhibit", re.compile(r"\bexhibit\w*", re.I), 'Never use the word "exhibit".'),
    # Features WMV doesn't have: community/chat isn't live, there is no crowd data, and it doesn't sell or book.
    ("feature_claim", re.compile(r"\bcommunit(?:y|ies)\b(?!\s+(?:events?|gigs?|meetups?|nights?))|\b(?:real[- ]time|live)\s+crowd|\bcrowd\s+(?:vibe|level|meter|size|data)"
                                 r"|\bbook\s+(?:a\s+|your\s+)?(?:table|tickets?)\b|\bbuy\s+(?:your\s+)?tickets?\b", re.I),
     "Don't claim features WMV doesn't have."),
)
MIN_LINES, MAX_LINES, MAX_WORDS = 5, 7, 100
MATCH_MIN_LINES, MATCH_MAX_LINES = 3, 12


def _brand_pattern(name: str, case_sensitive: bool) -> re.Pattern:
    return re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])", 0 if case_sensitive else re.I)


_BRAND_PATTERNS = [(name, _brand_pattern(name, cs)) for name, cs in brand.BRAND_NAMES.items()]


def spoken_words(text: str) -> int:
    """Word count with each {{token}} counted as one word."""
    return len(re.findall(r"\{\{[^}]+\}\}|[A-Za-z0-9’']+", text or ""))


def script_fields(content: dict) -> list[tuple[str, str]]:
    """(location, text) for everything the viewer hears or reads."""
    out: list[tuple[str, str]] = []
    for key, hook in (content.get("hooks") or {}).items():
        for f in ("say", "on_screen"):
            if (hook or {}).get(f):
                out.append((f"hooks.{key}.{f}", hook[f]))
    for i, line in enumerate(content.get("lines") or []):
        for f in ("say", "on_screen"):
            if line.get(f):
                out.append((f"lines[{i}].{f}", line[f]))
    if content.get("caption"):
        out.append(("caption", content["caption"]))
    end_card = content.get("end_card") or {}
    if end_card.get("payoff"):
        out.append(("end_card.payoff", end_card["payoff"]))
    for i, tag in enumerate(content.get("hashtags") or []):
        out.append((f"hashtags[{i}]", tag))
    return out


def check_wmv_rules(content: dict, allowed_tokens: list[str] | None = None) -> dict:
    allowed = set(allowed_tokens or brand.tokens())
    violations: list[dict] = []

    def add(rule: str, detail: str, where: str = "") -> None:
        violations.append({"rule": rule, "detail": detail, "where": where})

    for where, text in script_fields(content):
        for rule, pattern, _msg in WORD_RULES:
            for m in pattern.finditer(text):
                add(rule, m.group(0), where)
        for name, pattern in _BRAND_PATTERNS:
            if pattern.search(text):
                add("brand_name", name, where)
        stripped = TOKEN_RE.sub(" ", text)
        for m in NUMBER_RE.finditer(stripped):
            if sum(c.isdigit() for c in m.group(0)) >= 2:
                add("typed_number", m.group(0), where)
        if EMOJI_RE.search(text):
            add("emoji", EMOJI_RE.search(text).group(0), where)  # type: ignore[union-attr]
        for token in TOKEN_RE.findall(text):
            if token not in allowed:
                add("unknown_token", f"{{{{{token}}}}}", where)

    lines = content.get("lines") or []
    matched = bool(content.get("match_reference"))  # keeps its reference reel's shape: one line per beat, maybe silent
    low, high = (MATCH_MIN_LINES, MATCH_MAX_LINES) if matched else (MIN_LINES, MAX_LINES)
    if not low <= len(lines) <= high:
        add("line_count", f"{len(lines)} lines (need {low}–{high})", "lines")
    words = sum(spoken_words(line.get("say", "")) for line in lines)
    if words >= MAX_WORDS:
        add("word_count", f"{words} spoken words (need under {MAX_WORDS})", "lines")

    end_card = content.get("end_card") or {}
    last_say = (lines[-1].get("say", "") if lines else "").strip()
    if (end_card.get("line") != brand.END_CARD_LINE or (end_card.get("url") or "").lower() != brand.SITE
            or not (end_card.get("payoff") or "").strip() or not last_say.endswith(brand.END_CARD_LINE)):
        add("end_card", f'end card must be payoff → "{brand.END_CARD_LINE}" → {brand.SITE}, and the last line must '
                        f'end with "{brand.END_CARD_LINE}"', "end_card")

    hooks = content.get("hooks") or {}
    missing = [k for k in ("a", "b", "c")
               if not ((hooks.get(k) or {}).get("say") or (matched and (hooks.get(k) or {}).get("on_screen")) or "").strip()]
    if missing:
        add("hooks", f"missing hook(s) {', '.join(missing)}", "hooks")
    return {"passed": not violations, "violations": violations}


_FEEDBACK = {
    "ai": 'Remove the word "AI" everywhere (say what WMV does instead).',
    "download": 'Remove "download": WMV is a free website, there is nothing to install.',
    "exhibit": 'Never use the word "exhibit".',
    "feature_claim": "Remove claims about features WMV doesn't have (no community or chat, no crowd data, no booking or ticket sales). "
                     "WMV reads venues' Instagram stories and posts plus ticket platforms and social sites, and puts tonight on one map sorted by vibe: {items}.",
    "brand_name": 'Only Instagram may be named. Replace these with "ticket platforms", "social sites" or "your maps app": {items}.',
    "typed_number": "No typed numbers of two or more digits. Use a {{{{token}}}} for real counts or write small joke numbers as words: {items}.",
    "emoji": "No emojis.",
    "unknown_token": "Only use these tokens: {tokens}. Unknown: {items}.",
    "line_count": "Fix the number of lines ({items}).",
    "word_count": "Cut to under 100 spoken words ({items}).",
    "end_card": 'End with the payoff line, then "Tonight is allowed." as the last words of the last line; end_card = {{payoff, line: "Tonight is allowed.", url: "wheresmyvibe.com"}}.',
    "hooks": "Write all three hooks: a = question, b = behaviour/enemy, c = in-medias-res/UI ({items}).",
}


def wmv_feedback(violations: list[dict], tokens: list[str] | None = None) -> list[str]:
    by_rule: dict[str, list[str]] = {}
    for v in violations:
        by_rule.setdefault(v["rule"], []).append(f'"{v["detail"]}" ({v["where"]})' if v["where"] else v["detail"])
    tok = ", ".join(f"{{{{{t}}}}}" for t in (tokens or brand.tokens()))
    return [_FEEDBACK[rule].format(items="; ".join(dict.fromkeys(items)), tokens=tok) for rule, items in by_rule.items()]


@dataclass
class GuardrailOutcome:
    report: dict
    passed: bool
    feedback: str | None
    warnings: list[str] = field(default_factory=list)


def run_script_guardrails(content: dict, source_texts: list[str], source_username: str | None = None,
                          source_full_name: str | None = None, attempt: int = 1,
                          max_containment: float | None = None, max_longest_run: int | None = None,
                          allowed_tokens: list[str] | None = None) -> GuardrailOutcome:
    texts = [t for _w, t in script_fields(content) if t.strip()]
    similarity = check_similarity(
        texts, [t for t in source_texts if t],
        config.VIRAL_SIMILARITY_MAX_CONTAINMENT if max_containment is None else max_containment,
        config.VIRAL_SIMILARITY_MAX_LONGEST_RUN if max_longest_run is None else max_longest_run)
    impersonation = check_impersonation("\n".join(texts), source_username, source_full_name)
    claims = check_claims("\n".join(texts))
    wmv = check_wmv_rules(content, allowed_tokens)

    feedback: list[str] = []
    if not similarity["passed"]:
        phrases = ", ".join(f'"{p}"' for p in similarity["offendingPhrases"])
        feedback.append(f"Too close to the source wording (containment {similarity['containment'] * 100:.0f}%, longest "
                        f"verbatim run {similarity['longestRun']} words). Rewrite every line in fresh words; do not "
                        f"reuse these phrases: {phrases}.")
    if not impersonation["passed"]:
        feedback.append(f"Do not mention or speak as the source creator ({', '.join(impersonation['hits'])}). "
                        "The speaker is the WMV brand voice only.")
    if not claims["passed"]:
        items = ", ".join(f'"{c["phrase"]}" ({c["category"]})' for c in claims["blocked"])
        feedback.append(f"Remove these disallowed claims/words: {items}. Reframe as possibilities, process or "
                        "personal experience without numbers or guarantees.")
    feedback += wmv_feedback(wmv["violations"], allowed_tokens)

    report: dict[str, Any] = {
        "similarity": {**similarity, "attempts": attempt},
        "impersonation": impersonation,
        "claims": {"blocked": claims["blocked"], "warnings": claims["warnings"]},
        "wmv": wmv,
        "passed": not feedback,
        "attempt": attempt,
    }
    return GuardrailOutcome(report=report, passed=not feedback, feedback=" ".join(feedback) if feedback else None)
