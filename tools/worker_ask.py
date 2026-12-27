"""Questions (ledger item 5264, step 4 of the question design): an agent that needs a person's
decision writes `<item>.question` beside its report and exits. The loop, not the agent, posts it
with `comment asks=true epoch=<n>`, keeps the claim at its epoch, pushes the unfinished work,
parks the item in a record that survives a restart, and frees its slot. When every question on
the claim is answered (`note answers=<question>`), the loop renews at the epoch first, checks
the branch out again and resumes the same session with the answer as a dispatch note.

Asking is OFF until the operator sets `asks = true` in the worker's configuration, after every
ledger host the worker talks to offers `asks` on `comment` and `answers` on `note`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# Said to the agent only when asking is on: when a question is right, and how to ask one.
ASK_RULE = """\
8. You may ask ONE question of a person when the task needs a decision that is theirs to make:
   scope, risk, or a contradiction in the brief. Never ask for a fact you could look up, read
   or test. To ask, write the question as plain text to {question_file}, leave your work in
   this directory (the worker commits and pushes it to {branch}), and exit. Do not open a pull
   request for unfinished work. Never write to the ledger yourself: the worker posts the
   question and keeps the claim, and this same session resumes with the answer.
"""

# The states a question's JSON says (ikigai-ledger's docs/design/question.md).
WAITING, ANSWERED, WITHDRAWN, ENDED = "waiting", "answered", "withdrawn", "ended"
DROPPED = (WITHDRAWN, ENDED)

# The question's IRI in the ledger's plain answer to `comment asks=true`:
# `asked a question on acme#1 (<comment IRI>) awaiting-person`.
ASKED = re.compile(r"\(([^()\s]+)\)")

# A record is written "asking" before the question is posted, and completed "parked" with the
# question's IRI after: a stop between the two is settled from the item at the next poll.
ASKING, PARKED = "asking", "parked"


@dataclass
class Parked:
    """What the loop keeps about one parked item, enough to resume it after a restart."""

    ledger: str
    number: int
    epoch: int | None
    repo: str
    branch: str
    path: str  # the worktree's path: a harness's session is found by the directory it ran in
    questions: list[str]
    asked_at: str
    state: str = PARKED
    session: str | None = None
    harness: str | None = None
    used: float = 0.0  # seconds of agent time this claim has spent so far, against the cap
    runs: int = 1
    extra: dict = field(default_factory=dict)


class ParkStore:
    """One JSON file per parked item, in the loop's own state directory."""

    def __init__(self, loop_dir: Path) -> None:
        self.dir = loop_dir / "parked"

    def _path(self, ledger: str, number: int) -> Path:
        return self.dir / f"{ledger}-{number}.json"

    def save(self, rec: Parked) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(rec.ledger, rec.number)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(rec), indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def all(self, ledger: str) -> list[Parked]:
        if not self.dir.is_dir():
            return []
        out = []
        for path in sorted(self.dir.glob(f"{ledger}-*.json")):
            try:
                rec = Parked(**json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, TypeError) as e:
                print(f"parked record {path} cannot be read and is left alone: {e}", flush=True)
                continue
            if rec.ledger == ledger:  # `acme-*` also matches the files of a ledger `acme-web`
                out.append(rec)
        return out

    def get(self, ledger: str, number: int) -> Parked | None:
        return next((r for r in self.all(ledger) if r.number == number), None)

    def drop(self, ledger: str, number: int) -> None:
        self._path(ledger, number).unlink(missing_ok=True)


def offers(described: str, argument: str) -> bool:
    """Whether an action's Meta (the Turtle `describe` answers) has `argument` as an argument:
    `ik:inputName "<argument>"`, or the full IRI of `inputName`. The bare word is not enough:
    a host's prose may say "answers" (the `note` action at 0.28.1 does) with no such argument."""
    name = re.escape(json.dumps(argument))
    return re.search(rf"(?:\bik:|[#/])inputName>?\s+{name}", described or "") is not None


def question_iri(out: str) -> str | None:
    """The question's IRI from the ledger's answer to `comment asks=true`, read from the
    parentheses: `asked a question on acme#1 (<comment IRI>) awaiting-person`."""
    found = ASKED.findall(out or "")
    return found[-1] if found else None


@dataclass
class Answer:
    question: str
    text: str
    author: str
    time: str


def question_entries(item: dict) -> dict[str, dict]:
    """Each question on the item, by IRI: the entries of `comments` whose `kind` is `question`."""
    return {
        c["id"]: c
        for c in item.get("comments") or []
        if isinstance(c, dict) and c.get("kind") == "question" and c.get("id")
    }


def claims_question(item: dict, epoch: int | None, holder: str, known: list[str]) -> str | None:
    """The IRI of the question asked on the item at this claim's epoch and holder that is not in
    `known`, if any: how a record left "asking" by a stop after the post is completed. Whatever
    its state: a person may have answered it before the loop came back."""
    for iri, q in question_entries(item).items():
        if iri in known or q.get("holder") != holder:
            continue
        if epoch is None or q.get("epoch") is None or q.get("epoch") == epoch:
            return iri
    return None


def states(item: dict, asked: list[str]) -> tuple[dict[str, str], list[Answer]]:
    """The state of each question asked, from the question's own `state` only (a question the
    item does not list is still waiting), and the answer to each answered one: the note its
    `answer` names, with who answered and when."""
    entries = question_entries(item)
    notes = {
        c.get("id"): c
        for c in item.get("comments") or []
        if isinstance(c, dict) and c.get("kind") == "note"
    }
    found: dict[str, str] = {}
    answers: list[Answer] = []
    for iri in asked:
        entry = entries.get(iri) or {}
        state = entry.get("state") or WAITING
        found[iri] = state
        if state != ANSWERED:
            continue
        given = entry.get("answer") if isinstance(entry.get("answer"), dict) else {}
        note = notes.get(given.get("note")) or next(
            (n for n in notes.values() if n.get("answers") == iri), {}
        )
        answers.append(
            Answer(
                iri,
                note.get("text") or "",
                given.get("by") or note.get("author") or "unknown",
                given.get("at") or note.get("time") or "",
            )
        )
    return found, answers


def awaits_person(item: dict) -> bool:
    """Whether the item waits for a person's answer (`awaiting: person`, or its IRI)."""
    awaiting = str(item.get("awaiting") or "")
    return awaiting == "person" or awaiting.endswith(":awaiting:person")


def waited(asked_at: str, now: datetime | None = None) -> float:
    try:
        start = datetime.fromisoformat(asked_at.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, ((now or datetime.now(UTC)) - start).total_seconds())


def dispatch_note(
    rec: Parked,
    questions: dict[str, str],
    answers: list[Answer],
    wait: str,
    fresh: bool,
    fence: Callable[[str], str],
) -> str:
    """The answer, as the dispatcher's note between the fixed rules and the task."""
    lines = [
        "## The answer to your question (a dispatch note)",
        "",
        "The dispatcher's answer below comes from a person with the right to answer on this "
        "ledger. It is part of your task, as the dispatcher's notes are. "
        f"The wait was {wait}.",
    ]
    if fresh:
        lines += [
            "",
            "Your earlier session could not be resumed, so this is a fresh one. Your unfinished "
            f"work is on the branch {rec.branch}, checked out here. What you asked:",
        ]
        for iri in rec.questions:
            text = questions.get(iri, "").strip()
            mark = fence(text)
            lines += ["", f"Question {iri}:", "", f"{mark}text", text, mark]
    for a in answers:
        text = a.text.strip()
        mark = fence(text)
        lines += [
            "",
            f"Answer to {a.question}, by {a.author} at {a.time}:",
            "",
            f"{mark}text",
            text,
            mark,
        ]
    return "\n".join(lines) + "\n"


def claude_session_exists(projects: Path, session: str | None) -> bool:
    """Whether Claude Code still has the session's transcript, under any project directory."""
    if not session or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", session):
        return False
    return any(projects.glob(f"*/{session}.jsonl"))


def can_resume(harness: str | None, argv: list[str]) -> bool:
    return bool(argv) and harness == "claude" and Path(argv[0]).name == harness


def resume_argv(harness: str | None, argv: list[str], session: str) -> list[str]:
    """The agent's command, resuming `session`: only Claude Code's `--resume`, and only when the
    program's own name is the harness (as `worker_session.with_json_output`). A wrapper such as
    `sudo … claude` is never rewritten: it starts fresh with the question and the answer."""
    if can_resume(harness, argv) and session:
        return [argv[0], "--resume", session, *argv[1:]]
    return argv
