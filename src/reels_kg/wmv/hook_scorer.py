"""WMV's own hook scorer ("wmv-1"): deterministic, dependency-free, text only.

Five checks, each 0-100, in the shape the Library score box and the Ideas chips already render:
LENGTH, SPECIFICITY, STAKES, FRONTLOAD, ADDRESS. The overall score is a weighted sum; the verdict thresholds
(STRONG >= 70, OK >= 50, else WEAK) are the ones the 56 older third-party scores imply. Calibrated against those
56 in tests/wmv/test_hook_scorer.py.
"""
from __future__ import annotations

import re

SCORER_ID = "wmv-1"
STRONG_AT, OK_AT = 70.0, 50.0
CHECK_ORDER = ("LENGTH", "SPECIFICITY", "STAKES", "FRONTLOAD", "ADDRESS")
WEIGHTS = {"LENGTH": 0.11, "SPECIFICITY": 0.27, "STAKES": 0.39, "FRONTLOAD": 0.05, "ADDRESS": 0.18}
CURVE_BASE, CURVE_POWER = 100.0, 1.65  # a hook has to be good on every check to score high
SPOKEN_WORDS_PER_SECOND = 2.8
LONG_DEALBREAKER_WORDS = 25

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'%$.:/-]*", re.I)
_NUMBER_RE = re.compile(r"^\$?\d[\d,.:/%-]*[a-z%]{0,4}$", re.I)
_NUMBER_WORDS = frozenset("zero one two three four five six seven eight nine ten eleven twelve twenty thirty forty fifty "
                          "hundred thousand million half double triple dozen".split())
_PLACES = frozenset("dubai bangalore bengaluru mumbai delhi goa pune hyderabad chennai kolkata abu dhabi sharjah "
                    "marina jbr downtown difc koramangala indiranagar whitefield instagram tiktok youtube whatsapp "
                    "uber zomato swiggy google spotify netflix".split())
_TIMES = frozenset("monday tuesday wednesday thursday friday saturday sunday weekend weeknight midnight sunrise "
                   "sunset tonight tomorrow yesterday today january february march april may june july august "
                   "september october november december diwali navratri onam halloween christmas oktoberfest "
                   "ramadan eid holi nye brunch breakfast lunch dinner".split())
_UNITS = frozenset("am pm a.m. p.m. min mins minutes hours hour days day weeks week nights night tabs pins tickets "
                   "venues bars clubs stories".split())
_ABSOLUTES = frozenset("nobody everyone everybody always never now first everything exactly one".split())
_VAGUE = frozenset("things thing stuff amazing awesome vibes vibe vibey great best nice good fun lots many various "
                   "everything something somewhere anything incredible epic perfect ultimate".split())
_STAKES_WORDS = frozenset("nobody never stop why not still already didn't don't doesn't won't can't isn't wasn't "
                          "problem gone missed miss missing wrong forgot lost empty without actually before late "
                          "worst first nothing no regret stuck dead die dies free again yet saved".split())
_CONTRAST = re.compile(r"\b(but|vs|versus|instead|or)\b|(?<=\w)\.\s+\w+", re.I)
_SLOW_OPENERS = ("have you ever", "in this video", "did you know", "let me tell you", "welcome to", "here are",
                 "here's", "today i", "today we", "hey guys", "so,", "so ", "ok ", "okay ", "um ", "this is ",
                 "hi ", "hello ", "hey ")
_IMPERATIVES = frozenset("send tag name guess tell stop save watch look find try ask read search book go pick "
                         "spot count share forward remember imagine admit tap open check swipe screenshot "
                         "show take bring grab text".split())
_GROUP = re.compile(r"\b(group chat|your (friends?|group|crew|plans?)|the friend|friends?|everyone|y'all|"
                    r"you guys)\b", re.I)
_YOU = frozenset("you your you're you'd you'll you've yours yourself".split())
_BRAND_FIRST = frozenset("we our wmv us we're we've".split())


def _words(line: str) -> list[str]:
    return [w.strip(".:/-,").lower() for w in _WORD_RE.findall(line) if w.strip(".:/-,")]


# ── the five checks ──

def _length(words: list[str], line: str) -> tuple[float, str]:
    n = len(words)
    if 5 <= n <= 12:
        score = 100.0
    elif n > 12:
        score = max(15.0, 100.0 - 11.0 * (n - 12))
    else:
        score = {0: 0.0, 1: 25.0, 2: 45.0, 3: 65.0, 4: 85.0}[n]
    seconds = n / SPOKEN_WORDS_PER_SECOND
    return score, f"{n} words, {len(line)} chars, ~{seconds:.1f}s spoken (want 5-12 words)"


def _is_concrete(word: str) -> bool:
    return bool(_NUMBER_RE.match(word)) or word in _NUMBER_WORDS or word in _PLACES or word in _TIMES or word in _UNITS


def _concrete_markers(words: list[str]) -> list[str]:
    return [w for w in words if _is_concrete(w)]


def _specificity(words: list[str]) -> tuple[float, str]:
    markers = _concrete_markers(words)
    vague = [w for w in words if w in _VAGUE]
    soft = [w for w in dict.fromkeys(words) if w in _ABSOLUTES]
    score = (55.0 if soft else 15.0) if not markers else 75.0 if len(markers) == 1 else 100.0
    if any(_NUMBER_RE.match(m) for m in markers) and score < 100.0:
        score = 90.0
    if vague:
        score = max(15.0, score - 30.0 * len(vague))
    note = f"{len(markers)} concrete marker(s)" + (f": {', '.join(dict.fromkeys(markers))}" if markers else
                                                   " - no number, no name, nothing checkable")
    return score, note + (f"; vague: {', '.join(dict.fromkeys(vague))}" if vague else "")


def _stakes_markers(words: list[str], line: str) -> list[str]:
    return [w for w in dict.fromkeys(words) if w in _STAKES_WORDS or w.endswith("n't")]


def _stakes(words: list[str], line: str) -> tuple[float, str]:
    markers = _stakes_markers(words, line)
    score = 20.0 if not markers else 70.0 if len(markers) == 1 else 100.0
    if "?" in line or _CONTRAST.search(line):  # a question or a contrast adds a little tension
        score = min(100.0, score + (10.0 if markers else 5.0))
    note = (f"{len(markers)} tension marker(s): {', '.join(markers)}" if markers
            else "0 tension marker(s) - nothing is at stake in this line")
    return score, note


def _payload_position(words: list[str]) -> int | None:
    """1-based index of the first concrete or tension word, else None."""
    for i, word in enumerate(words, start=1):
        if _is_concrete(word) or word in _STAKES_WORDS:
            return i
    return None


def _slow_opener(line: str) -> str | None:
    text = line.strip().lower().lstrip("\"'“”‘’")
    return next((o.strip() for o in _SLOW_OPENERS if text.startswith(o)), None)


def _frontload(words: list[str], line: str) -> tuple[float, str]:
    pos = _payload_position(words)
    if pos is None:
        score, note = 30.0, "no payload word anywhere in the line"
    else:
        score = 100.0 if pos <= 4 else 70.0 if pos <= 7 else 40.0 if pos <= 10 else 20.0
        note = f"payload at word {pos}" + ("" if pos <= 4 else ", could move forward" if pos <= 7 else ", too late")
    opener = _slow_opener(line)
    if opener:
        score = max(0.0, score - 30.0)
        note += f"; weak opener \"{opener}\""
    return score, note


def _address(words: list[str]) -> tuple[float, str]:
    text = " ".join(words)
    if words and words[0] in _BRAND_FIRST:
        return 10.0, "brand-first or self-first: talks about us, not you"
    if any(w in _YOU for w in words):
        return 100.0, "speaks to the viewer"
    if words and words[0] in _IMPERATIVES:
        return 90.0, f"imperative opener (\"{words[0]}\")"
    if _GROUP.search(text):
        return 75.0, "names a group the viewer belongs to"
    if any(w in _BRAND_FIRST for w in words):
        return 25.0, "talks about us, not you"
    return 35.0, "third person, nobody in the room"


# ── overall ──

def _verdict(score: float) -> str:
    return "STRONG" if score >= STRONG_AT else "OK" if score >= OK_AT else "WEAK"


def _flags(words: list[str], line: str, checks: dict[str, dict]) -> list[str]:
    flags: list[str] = []
    if words and words[0] in _BRAND_FIRST:
        flags.append("dealbreaker: opens on the brand or on us, not on the viewer")
    if len(words) > LONG_DEALBREAKER_WORDS:
        flags.append(f"dealbreaker: {len(words)} words is too long to say as a hook")
    if len(words) == 1:
        flags.append("one word is not a hook")
    if _slow_opener(line) in ("have you ever", "in this video", "did you know", "let me tell you", "welcome to"):
        flags.append("slow opener: the hook starts after a throat-clearing phrase")
    vague = [w for w in dict.fromkeys(words) if w in _VAGUE]
    if vague:
        flags.append(f"vague word: {', '.join(vague)}")
    return flags


_FIXES = {
    "LENGTH": ("Too long to say in two seconds: cut it to 12 words or fewer and keep the sharpest part.",
               "Too short to land: add the missing detail so it runs 5 to 12 words."),
    "SPECIFICITY": ("No number, place or time: add a real count, a day or a named place instead of a general claim.",),
    "STAKES": ("Nothing is at stake: add what the viewer loses or misses, or turn it into a question.",),
    "FRONTLOAD": ("The strong word arrives late: open on the number, the place or the sting within the first four words.",),
    "ADDRESS": ("It talks to nobody: put you or your in the line and aim it at the viewer.",),
}


def _fix(weakest: str, score: float, words: list[str], checks: dict[str, dict]) -> str:
    if score >= STRONG_AT and checks[weakest]["score"] >= 85:
        return "Already strong; keep it as it is."
    if weakest == "LENGTH":
        return _FIXES["LENGTH"][0 if len(words) > 12 else 1]
    return _FIXES[weakest][0]


def score_hook(line: str) -> dict | None:
    """The score entry for one hook line, or None when the line is empty."""
    text = (line or "").strip()
    words = _words(text)
    if not words:
        return None
    parts = {"LENGTH": _length(words, text), "SPECIFICITY": _specificity(words), "STAKES": _stakes(words, text),
             "FRONTLOAD": _frontload(words, text), "ADDRESS": _address(words)}
    checks = {k: {"score": parts[k][0], "detail": parts[k][1]} for k in CHECK_ORDER}
    total = CURVE_BASE * (sum(WEIGHTS[k] * checks[k]["score"] for k in CHECK_ORDER) / CURVE_BASE) ** CURVE_POWER
    flags = _flags(words, text, checks)
    if any(f.startswith("dealbreaker") for f in flags):
        total = min(total, OK_AT - 1.0)
    total = round(max(0.0, min(100.0, total)), 1)
    weakest = min(CHECK_ORDER, key=lambda k: (checks[k]["score"], CHECK_ORDER.index(k)))
    return {"score": total, "verdict": _verdict(total), "weakest": weakest, "checks": checks, "flags": flags,
            "fix": _fix(weakest, total, words, checks), "options": [], "scorer": SCORER_ID}
