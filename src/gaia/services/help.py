"""Help (D-282): finding the written help that fits a question, and a chat that answers from it and nothing else.

The model gets the question, the page the person is on and a few passages of the written help. It never gets a table,
a column or a value from Gaia. Its answer is shown only when it rests on those passages; otherwise, and when AI is
off or the month's budget is nearly used, the written help answers by itself."""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from gaia.domain.sensitivity import SENSITIVE_VALUE_PATTERNS
from gaia.services.help_content import GENERAL, PAGES, WORDS, Step

log = logging.getLogger(__name__)

PURPOSE = "help_answer"
MAX_QUESTION = 400
MAX_ANSWER_TOKENS = 1500  # a model that thinks first spends most of these on thinking
SENT = 6  # passages the model reads
LONGEST = 900  # characters in one passage of the guide
KNOWN = 0.5  # share of what was asked that the written help has to cover before it answers by itself

SAME_WORDS = {  # what people call it -> what Gaia calls it
    "colleague": "user role person",
    "coworker": "user role person",
    "invite": "add person",
    "mobile": "phone",
    "iphone": "phone",
    "android": "phone",
    "tablet": "phone",
    "price": "cost",
    "pricing": "cost",
    "bill": "cost",
    "access": "role users",
    "permission": "role",
    "money": "cost budget tokens",
    "spending": "cost budget tokens",
    "spend": "cost budget tokens",
    "expensive": "cost bill",
    "back": "undo reopen",
    "mistake": "undo reopen",
    "wrong": "undo reopen reject",
    "remove": "retire delete",
    "hide": "mask",
    "hidden": "mask",
    "metric": "kpi",
    "measure": "kpi",
    "duplicate": "match same",
    "merge": "match combine",
    "salesforce": "connect system",
    "import": "connect load",
    "cost": "budget spend",
    "email": "mask personal",
    "emails": "mask personal",
    "customer": "personal",
    "customers": "personal",
    "sensitive": "mask personal",
    "private": "mask personal",
    "pii": "mask personal",
    "row": "record",
    "error": "failed fails",
    "broken": "failed fails",
}
SMALL_WORDS = frozenset(
    re.findall(
        r"\w+",
        """
        a about after am an and another anything are be before can cant could did didn do does doesn don for
        from gaia get give got had has have here how i if in into is isn it its ll m many may me mean means
        much my need now of on one ones or other people out page please re s say screen see should show so someone
        something stop t take tell than that the then there these they this to us use ve want was way we
        went what when where which who why will with wont work would you your
        """,
    )
)
NO_PAGE = re.compile(
    r"\b(?:can.?t|cannot|don.?t|do not|can) (?:i |we )?(?:not )?(?:see|find|open)\b|\bwhere(?: is|.?s| did)\b"
)
NO_PAGE_ANSWER = "Why is a page missing from my menu?"
PHRASES = (  # what people say -> what to look for as well
    (re.compile(r"\b(?:take|took|taken|taking)\b.{0,30}\bback\b|\brevert"), "undo"),
    (re.compile(r"\bnothing\b.{0,20}\bhappen"), "job failed"),
    (re.compile(r"\b(?:log|sign)(?:ging|ing)? ?(?:out|off)\b|\blogout\b"), "sign out databricks"),
    (
        re.compile(r"\bwrong (?:button|one|thing)\b|\bby (?:mistake|accident)\b|\baccidentally\b"),
        "undo approval mistake",
    ),
)
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_NUMBER = re.compile(r"\d[\d.,]*")
_LISTED = re.compile(r"(?:^|(?<=\s))\d[.)]\s")  # the number of a step, not a number that was said
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+|www\.\S+|<[^>]*>", re.I)
# The chat only explains: an answer that says it did something is wrong, whatever it says it did
_DONE = (
    r"(?:approved|rejected|changed|deleted|started|stopped|run|ran|set|updated|published|released|removed|added|turned|"
    r"switched|created|made|fixed|saved|applied|masked|unmasked|granted|given|taken|undone|done|finished|completed|"
    r"cancell?ed|submitted|sent|moved)"
)
_ALSO = r"(?:(?:now|just|already|also|successfully|(?:went|gone) ahead and)\s+)*"
_DID = re.compile(
    rf"\bI(?:['’]ve|['’]ll| have| will| can)?\s+{_ALSO}"
    r"(?:approved?|rejected?|chang|delet|start(?:ed)?|r[au]n|set|updat|publish|remov|add|turn|creat|fix)"
    rf"|\b(?:I|we)(?:['’]ve| have)?\s+{_ALSO}{_DONE}\b"
    r"|(?:^|[.!?]\s+)\W*(?:(?:it['’]?s |it is |all |consider it )?(?:done|finished|all set|taken care of))\s*(?:[.!,:]|$)",
    re.I,
)
# said of a thing: right after "when" or "if" it explains, else it reports what nobody did
_WAS_DONE = re.compile(
    rf"\bgaia (?:has|just|already)\s+{_ALSO}{_DONE}\b"
    rf"|\b(?:your|the|this|that|it|they|all|both|everything)\b[^.!?,;:]{{0,60}}?"
    rf"(?:\b(?:was|were|has been|have been)\s+{_ALSO}{_DONE}\b"
    rf"|(?:\b(?:is|are)|['’]s|['’]re)\s+(?:now|already)\s+(?:{_DONE}|off|on|gone|live|in place)\b)",
    re.I,
)
_EXPLAINS = re.compile(
    r"\b(?:when|once|after|as soon as|if|until|before|whether|unless|while|which|what|who|where|how|why|says?|shows?)\b",
    re.I,
)
# who sees data, and what needs no approval: only in the words of the help
_LOOSE = re.compile(
    r"\b(?:no|without(?: an| any)?|(?:n['’]t|not) need(?: an| any)?) approvals?\b"
    r"|\b(?:anyone|anybody|everyone|everybody) (?:else )?(?:can|will|may)?\s*(?:now )?sees?\b",
    re.I,
)
# Dates and codes, such as a birth date or a member number: no question about Gaia needs them
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|(?-i:May)|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DATES_AND_CODES = re.compile(
    r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b|\b\d{1,2}[-/.]\d{1,2}[-/.](?:\d{4}|\d{2})\b"
    rf"|\b{_MONTH}\s\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?\s\d{{4}}\b)?"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?[\s-](?:of\s)?{_MONTH}(?:(?:,?\s|-)\d{{2,4}})?\b"
    r"|\b(?=(?:[\w-]*\d){3})(?=[\w-]*[a-z])[\w-]{5,}|\b(?-i:(?=(?:[A-Z-]*\d){2})(?=[\d-]*[A-Z])[A-Z\d-]{5,})\b"
    r"|\b\d(?:[ -]?\d){5,}\b",
    re.I,
)


@dataclass(frozen=True)
class Passage:
    id: str
    title: str
    text: str
    page: str = ""  # the page it is about; empty for Gaia as a whole
    part: str = ""  # the part of the user guide it comes from
    question: bool = False


@dataclass(frozen=True)
class Reply:
    """What the chat shows. ``how``: ``written`` (the help's own words), ``ai``, or ``none`` (it isn't covered)."""

    text: str
    how: str
    title: str = ""
    more: tuple[Passage, ...] = ()
    why_written: str = ""  # said when AI could have answered and didn't: off, budget, failed


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower().replace("’", "'")) if w not in SMALL_WORDS]


def _stem(w: str) -> str:
    for end in ("ing", "ies", "ed", "es", "s"):
        if w.endswith(end) and len(w) - len(end) >= 3:
            return w[: -len(end)] + ("y" if end == "ies" else "")
    return w.rstrip("e") if len(w) > 4 else w


def _stems(text: str) -> list[str]:
    return [_stem(w) for w in _words(text)]


def _step_text(s: Step) -> str:
    return " ".join(s.do) + (" An engineer or admin does this step." if s.staff else "")


def _lines(block: str) -> str:
    """A paragraph of the guide on one line, a list with a line for each point, and a table as a list: the chat draws
    no tables."""
    rows = [x.strip() for x in block.strip().split("\n")]
    if len(rows) > 2 and rows[0].startswith("|") and re.fullmatch(r"[|:\-\s]+", rows[1]):
        cells = [
            [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", r.strip("|"))] for r in rows[2:]
        ]
        return "\n".join(f"- {c[0]}: {'; '.join(x for x in c[1:] if x)}" for c in cells)
    return "\n".join(" ".join(x.split()) for x in re.split(r"\n(?=\s*(?:[-*]|\d+[.)])\s)", block.strip()))


def _guide_parts(guide: str) -> list[tuple[str, str, str]]:
    """The guide in pieces a model can read a few of: (part, title, text)."""
    out: list[tuple[str, str, str]] = []
    for part in re.split(r"^## ", guide, flags=re.M)[1:]:
        head, _, rest = part.partition("\n")
        for i, sub in enumerate(re.split(r"^### ", rest, flags=re.M)):
            title, _, body = sub.partition("\n") if i else (head, "", sub)
            piece = ""
            for block in re.split(r"\n\s*\n", body):
                block = _lines(block)
                if piece and len(piece) + len(block) > LONGEST:
                    out.append((head.strip(), title.strip(), piece))
                    piece = ""
                piece = f"{piece}\n{block}".strip()
            if piece:
                out.append((head.strip(), title.strip(), piece))
    return out


@lru_cache(maxsize=2)
def passages(guide: str = "") -> tuple[Passage, ...]:
    """All the written help: questions, pages, steps and words first, then the guide."""
    out: list[tuple[str, str, str, str, bool]] = [(q, a, "", "", True) for q, a in GENERAL]
    for name, p in PAGES.items():
        out.append((p.title, " ".join([p.what, *p.do]), name, p.guide, False))
        out += [(f"{p.title}: {s.title}", _step_text(s), name, p.guide, False) for s in p.steps.values()]
        out += [(q, a, name, p.guide, True) for q, a in p.asked]
    out += [(f"What is: {w}", text, "", "", False) for w, text in WORDS.items()]
    out += [(title, text, "", part, False) for part, title, text in _guide_parts(guide)]
    return tuple(Passage(f"h{i}", *x) for i, x in enumerate(out, start=1))


@lru_cache(maxsize=2)
def _index(guide: str) -> tuple[list[tuple[Passage, Counter[str], frozenset[str]]], dict[str, float]]:
    rows = [(p, Counter(_stems(f"{p.title} {p.text}")), frozenset(_stems(p.title))) for p in passages(guide)]
    seen: Counter[str] = Counter(w for _, words, _ in rows for w in words)
    return rows, {w: math.log(1 + len(rows) / n) for w, n in seen.items()}


def find(question: str, page: str = "", guide: str = "", limit: int = SENT) -> list[tuple[float, Passage]]:
    """The passages that fit the question best, with the share of the question each one covers."""
    rows, rare = _index(guide)
    low = question.lower()
    lost = NO_PAGE.search(low) and any(re.search(rf"\b{x.title.lower()}\b", low) for x in PAGES.values())
    defines = bool(re.match(r"\W*(what (is|are|does)|what'?s|meaning of|define)\b", low))
    question = " ".join([question, *(more for said, more in PHRASES if said.search(low))])
    asked = {_stem(w): {_stem(x) for x in SAME_WORDS.get(w, "").split()} for w in _words(question)}
    if not asked:
        return []
    most = max(rare.values())
    whole = sum(rare.get(w, most) for w in asked)
    scored: list[tuple[float, float, int, Passage]] = []
    for i, (p, words, title) in enumerate(rows):
        covers = score = 0.0
        for w, same in asked.items():
            weight = rare.get(w, most)
            if w in words:
                covers += weight
                score += weight * (1 + 0.8 * (w in title) + 0.1 * min(words[w], 4))
            elif hit := [x for x in same if x in words]:
                covers += 0.7 * weight
                score += weight * (0.6 + 0.5 * any(x in title for x in hit))
        if score or (lost and p.title == NO_PAGE_ANSWER):
            score /= 0.75 + min(sum(words.values()), 160) / 160  # a long passage mentions a lot by chance
            score *= 1.5 if defines and p.title.startswith("What is: ") else 1.0
            # the page someone is on, and an answer written for the question, before a page of the guide
            score *= (1.35 if page and p.page == page else 1.0) * (1.25 if p.question else 1.0)
            # "Can I undo it?" on another page is about something else than what this person means
            score *= 0.7 if p.question and page in PAGES and p.page and p.page != page else 1.0
            if lost and p.title == NO_PAGE_ANSWER:
                score, covers = math.inf, whole
            scored.append((score, covers / whole, i, p))
    scored.sort(key=lambda x: (-x[0], x[2]))
    return [(share, p) for _, share, _, p in scored[:limit]]


def same(a: str, b: str) -> bool:
    return re.sub(r"\W+", " ", a.lower()).strip() == re.sub(r"\W+", " ", b.lower()).strip()


def written(question: str, page: str = "", guide: str = "", why: str = "") -> Reply:
    """The answer from the written help alone, in its own words."""
    if not _words(question) and (p := PAGES.get(page)):  # "what is this?" is about the page
        return Reply(" ".join([p.what, *p.do]), "written", title=p.title, why_written=why)
    found = find(question, page, guide)
    more = tuple(p for _, p in found[1:3])
    if not found or found[0][0] < KNOWN:
        return Reply("", "none", more=tuple(p for _, p in found[:3]), why_written=why)
    top = found[0][1]
    return Reply(top.text, "written", title=top.title, more=more, why_written=why)


_WHEN = (
    r"(?:yesterday|today|last|this) ?(?:week|month|quarter|year)?|in (?:q[1-4]|20\d\d|january|february|march|april|may|"
    r"june|july|august|september|october|november|december)"
)
_OF_DATA = re.compile(
    rf"^\W*(?:what (?:was|were|is|are)|what'?s|show me|give me|how (?:many|much)|who (?:are|is|were)|which)\b"
    rf".*(?:\b(?:our|my|we)\b.*\b(?:{_WHEN})\b|\b(?:top|best|biggest|largest) (?:\d+ )?(?:selling )?\w+s\b)"
    rf"|^\W*how many (?:\w+ ){{1,3}}(?:do|did|have) we (?:have|sell|sold|get|got|make|made|lose|lost)\b",
    re.I,
)
_OF_GAIA = re.compile(
    r"\b(?:gaia|ai|budget|tokens?|tables?|columns?|drafts?|rules?|mappings?|jobs?|pipelines?|roles?|approv\w*|"
    r"decisions?|meanings?|modules?)\b",
    re.I,
)


def of_their_data(question: str) -> bool:
    """A question for the data, such as last month's sales. The chat can't see data, and says so."""
    return bool(_OF_DATA.search(question)) and not _OF_GAIA.search(question)


def exact(question: str, guide: str = "") -> Reply | None:
    """The answer to a question the help already has, word for word: no model is asked."""
    p = next((p for p in passages(guide) if p.question and same(p.title, question)), None)
    return Reply(p.text, "written", title=p.title) if p else None


def without_values(text: str) -> str:
    """The question as the model gets it: what looks like personal data or a secret is taken out first."""
    text = " ".join(text.split())
    for pattern in (*SENSITIVE_VALUE_PATTERNS.values(), _DATES_AND_CODES):
        text = pattern.sub("(hidden)", text)
    return text[:MAX_QUESTION]  # cut last: half an email address isn't recognised as one


def context(
    question: str, page: str, step: str, role: str, earlier: list[tuple[str, str]], guide: str
) -> dict[str, Any]:
    p = PAGES.get(page)
    s = p.steps.get(step) if p else None
    # what was asked just before says what "it" is
    look_for = f"{earlier[-1][0]} {question}" if earlier and len(_words(question)) < 4 else question
    read = {x.id: x for _, x in find(look_for, page, guide)}
    about = next((x for x in passages(guide) if x.title == GENERAL_ABOUT), None)
    if about:
        read.setdefault(about.id, about)
    here = f"{p.title}: {s.title}" if p and s else p.title if p else ""
    for x in passages(guide):
        if here and x.title == here and not x.question and x.page == page:
            read.setdefault(x.id, x)
    return {
        "question": without_values(question),
        "earlier_in_this_chat": [{"question": without_values(q), "answer": a[:600]} for q, a in earlier[-2:]],
        "person_is_on": here or "the Help page",
        "person_is": role,
        "passages": [{"id": x.id, "title": x.title, "text": x.text} for x in read.values()],
    }


GENERAL_ABOUT = "Can this chat answer questions about my data?"


def says_done(answer: str) -> bool:
    """Whether an answer reports that something was done. The chat can't do or see anything."""
    if _DID.search(answer):
        return True
    for part in re.split(r"(?<=[.!?;:])\s+|\n", answer):
        if (hit := _WAS_DONE.search(part)) and not _EXPLAINS.search(part[: hit.end()]):
            return True
    return False


def problem(answer: str, used: list[str], ctx: dict[str, Any], guide: str) -> str:
    """Why the model's answer can't be shown; empty when it rests on the passages it was given."""
    given = {p["id"]: f"{p['title']} {p['text']}" for p in ctx["passages"]}
    if not answer.strip():
        return "empty"
    if not used or any(u not in given for u in used):
        return "names no passage it was given"
    if says_done(answer):
        return "says it did something"
    read = " ".join(given.values()).lower()
    if any(m.group().lower() not in read for m in _LOOSE.finditer(answer)):
        return "says who sees data or what needs no approval in words of its own"
    names = _names(guide)
    for name in _BOLD.findall(answer):
        plain = name.lower().strip(" .:,")
        if plain not in read and plain not in names:
            return "names a button or page that isn't in the help"
    numbers = set(_NUMBER.findall(_LISTED.sub("", answer)))
    if any(n.strip(".,") not in read for n in numbers):
        return "has a number that isn't in the help"
    said = set(_stems(answer))
    if said and len(said & set(_stems(read))) / len(said) < 0.5:
        return "is mostly about something else"
    return ""


@lru_cache(maxsize=2)
def _names(guide: str) -> frozenset[str]:
    """Every name of something on a screen that the written help uses."""
    return frozenset(
        n.lower().strip(" .:,") for p in passages(guide) for n in [*_BOLD.findall(p.text), p.title]
    )


def plain(answer: str) -> str:
    """The model's words without links, addresses or tags: the page draws bold and lists, and nothing else."""
    said = _URL.sub("", _LINK.sub(r"\1", answer)).strip()
    if re.match(r"1[.)]\s", said) and "\n" not in said:  # steps written on one line
        said = re.sub(r"\s+(?=[2-9][.)]\s)", "\n", said)
    return said


@dataclass
class Asked:
    """One question in the chat, and its answer."""

    question: str
    reply: Reply
    page: str = ""


def ask(
    g: Any,
    question: str,
    *,
    page: str = "",
    step: str = "",
    role: str = "",
    earlier: list[tuple[str, str]] | None = None,
    guide: str = "",
) -> Reply:
    """Answer one question. Never raises: without a usable answer from the model the written help answers."""
    if (known := exact(question, guide)) is not None:
        return known
    if not _words(question) and page in PAGES and not earlier:  # "what is this?": the page says it best
        return written(question, page, guide)
    if of_their_data(question) and (known := exact(GENERAL_ABOUT, guide)) is not None:
        return known
    if len(_words(question)) > 1 and not find(question, page, guide):  # not about Gaia: no model is asked
        return Reply("", "none")
    cfg = g.cfg.llm
    if not (cfg.help_chat and cfg.models_approved):
        return written(question, page, guide, "off")
    from gaia.domain.contracts import HelpAnswerResponse
    from gaia.domain.scrub import scrub_error
    from gaia.llm.gateway import AIFailed, BudgetExceeded
    from gaia.llm.templates import render

    ctx = context(question, page, step, role, earlier or [], guide)
    try:
        gateway = g.gateway(run_id=None, module="core")
        if not gateway.room_for_extras():  # what is left goes to drafting (D-187)
            return written(question, page, guide, "budget")
        got = gateway.complete_json(
            PURPOSE, render(PURPOSE, ctx), HelpAnswerResponse, max_tokens=MAX_ANSWER_TOKENS
        )
    except BudgetExceeded:
        return written(question, page, guide, "budget")
    except AIFailed as e:
        log.info("no answer to a help question: %s", scrub_error(e, 200))
        return written(question, page, guide, "failed")
    except Exception as e:  # help never fails the page
        log.warning("couldn't answer a help question: %s", scrub_error(e, 200))
        return written(question, page, guide, "failed")
    by_id = {p.id: p for p in passages(guide)}
    if not got.found:
        near = tuple(p for _, p in find(question, page, guide)[:3])
        return Reply("", "none", more=near)
    text = plain(got.answer)
    if why := problem(text, got.used, ctx, guide):
        log.info("a help answer wasn't shown: it %s", why)
        return written(question, page, guide, "failed")
    return Reply(text, "ai", more=tuple(by_id[u] for u in dict.fromkeys(got.used) if u in by_id)[:3])
