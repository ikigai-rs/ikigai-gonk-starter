"""Support for the worker's tests: an in-memory ledger that answers the commands the worker
sends (as gonk's ledger does, for the parts the worker uses), a scratch git origin, the stub gh
and the fake agent, and a worker wired to all of them.

The in-memory ledger is checked against the real one by tests/test_worker_gonk.py, which runs
the same loop against a scratch gonk where `ikigai-gonk` and `ikigai` are installed.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from support import ROOT, gonk, scratch_repo

sys.path.insert(0, str(ROOT / "tools"))
import worker  # noqa: E402

FAKES = ROOT / "tests" / "fakes"

# The principal every test worker trusts to route work (`routers` in Rig.configure), and the one
# FakeLedger.file dispatches as unless told otherwise. Not a real credential id.
DISPATCHER = "urn:iki:gonk:passkey:dispatcher-test"

ABSOLUTE_IRI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|\\^`]+$")


def iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FakeLedger:
    """One ledger, in memory, answering `ikigai -c` command strings the way gonk does for
    next, items, item:N, claim (sink and delete), comment (with its `author`), label (sink
    and delete) and close. Thread-safe: the heartbeat calls it from its own thread.

    It models a ledger 0.8.0 or later: `comment handback=true` sets the item's `awaiting` to
    `dispatcher`, `rejects=true` clears it, and the JSON item carries the field — the state,
    not just the `Evidence:` prefix in the newest comment. `older_comment` makes it a ledger
    from before 0.8.0: it does not know either argument, writes the comment and touches no
    state, and serves no `awaiting` field (which is exactly what the worker's fallback reads).
    """

    def __init__(
        self, name: str = "acme", older_comment: bool = False, epochs: bool = False
    ) -> None:
        """`epochs` makes it a ledger with the claim's fencing epoch (ledger #3205): each grant
        of a claim raises the item's epoch, the claim answer says `at epoch N`, the JSON claim
        carries `epoch`, and a write presenting a stale `epoch=` is a Conflict that writes
        nothing. Without it, a ledger before the epoch: none is said, served or checked."""
        self.name = name
        self.epochs = epochs
        self.granted: dict[int, int] = {}  # the epoch each item's last grant reached
        self.items: dict[int, dict] = {}
        self.calls: list[tuple[str, str | None]] = []
        self.closes: list[int] = []
        self.lock = threading.Lock()
        self.refuse_renewals = False
        self.refuse_appends = False
        self.refuse_links = False
        self.refuse_comments = 0  # refuse this many comments, then answer them again
        self.older_comment = older_comment  # a comment resource without handback/rejects
        self.handbacks_by: str | None = None  # the QUIC client a hand-back is verified as
        self.tick = 0
        self.aliases: dict[str, str] = {}
        self.refuse_aliases = False
        self.refuse_sessions: str | None = None  # the error a sessions sink answers, if any
        self.sessions: dict[int, list[dict]] = {}
        # Questions (ikigai-ledger main, docs/design/question.md): `comment asks=true` and
        # `note answers=`. `no_asks` is a host older than that, whose Meta names neither.
        # `asks_in_prose` is a host whose Meta has the words in a summary and not as arguments
        # (the `note` action at 0.28.1 says "answers" in its prose).
        self.no_asks = False
        self.asks_in_prose = False
        self.refuse_asks = False
        # Dispatch notes (ikigai-ledger, docs/dispatch-notes.md): `no_notes` is a host older
        # than them, whose renewal says no count and which serves no `item:{id}:notes`.
        self.no_notes = False

    # -- the test's own hands on it
    def file(
        self,
        title: str,
        labels: list[str],
        body: str = "",
        dispatched_by: str | None = DISPATCHER,
        kind: str | None = None,
        revision: str | None = None,
    ) -> int:
        """File an item and, unless `dispatched_by` is None, dispatch it as that principal: the
        dispatch comment `gonk.py dispatch` writes, naming every label it was filed with."""
        number = len(self.items) + 1
        self.items[number] = {
            "number": number,
            "display": f"{self.name}#{number}",
            "iri": f"urn:iki:ledger:{self.name}:item:{number}",
            "kind": kind,
            "revision": revision,
            "title": title,
            "body": body,
            "status": "open",
            "deferred": False,
            "labels": sorted(labels),
            "claim": None,
            "comments": [],
            "awaiting": None,
            "links": [],
        }
        if dispatched_by is not None:
            self.dispatch(number, dispatched_by)
        return number

    def dispatch(self, number: int, author: str = DISPATCHER, labels: list[str] | None = None):
        item = self.items[number]
        text = gonk.dispatch_text(labels or item["labels"], item["title"], item["body"])
        self.add_comment(number, text, author=author)

    def block(self, blocker: int, blocked: int) -> None:
        """`blocker` blocks `blocked`: the outbound link on the blocker, as the ledger keeps it."""
        target = self.items[blocked]
        self.items[blocker]["links"].append(
            {"type": "blocks", "target": {"number": blocked, "iri": target["iri"]}}
        )

    def open_blockers(self, number: int) -> list[int]:
        return [
            n
            for n, it in sorted(self.items.items())
            if it["status"] == "open"
            and any(
                link["type"] == "blocks" and link["target"]["number"] == number
                for link in it["links"]
            )
        ]

    def human_comments(self, number: int) -> list[dict]:
        """The item's comments less its dispatches: what the worker and others wrote."""
        return [c for c in self.items[number]["comments"] if gonk.parse_dispatch(c["text"]) is None]

    def force_claim(self, number: int, holder: str, expires: datetime | None = None) -> None:
        """What a takeover, or a dispatcher's release and re-claim, leaves behind."""
        with self.lock:
            exp = expires or datetime.now(UTC) + timedelta(minutes=30)
            claim = {"holder": holder, "kind": "machine", "expires": iso(exp)}
            if self.epochs:
                claim["epoch"] = self.grant(number)
            self.items[number]["claim"] = claim

    def grant(self, number: int) -> int:
        self.granted[number] = self.granted.get(number, 0) + 1
        return self.granted[number]

    def stale(self, item: dict, args: dict[str, str]) -> gonk.Answer | None:
        """The Conflict for a write presenting an epoch the claim is no longer at."""
        if not self.epochs or "epoch" not in args:
            return None
        current = (item["claim"] or {}).get("epoch")
        if current is not None and str(current) == args["epoch"]:
            return None
        return gonk.Answer(
            1,
            "",
            f"conflict: {item['display']}: epoch {args['epoch']} is stale; the claim is at "
            f"epoch {current if current is not None else self.granted.get(item['number'], 0)}",
        )

    def add_comment(
        self,
        number: int,
        text: str,
        author: str = "fake",
        status: str | None = None,
        rejects: list[str] | None = None,
    ) -> str:
        """The comment's IRI, which the ledger serves as its `id`. `status` is the ledger's
        `attribution.author_status` (0.15.0): `verified` when the author is the principal the door
        stamped, `claimed` otherwise. None omits `attribution`, as a ledger older than that does.
        `rejects` is the hand-backs this comment rejected (ikigai-ledger PR 87); None omits the
        key, as the ledger does on every other comment and as a ledger older than that always
        does."""
        self.tick += 1
        stamp = iso(datetime.now(UTC) + timedelta(microseconds=self.tick * 1000))
        iri = f"urn:iki:ledger:{self.name}:comment:{self.tick}"
        comment = {"id": iri, "author": author, "time": stamp, "text": text}
        if status:
            comment["attribution"] = {"author": author, "author_status": status}
        if rejects is not None:
            comment["rejects"] = rejects
        self.items[number]["comments"].append(comment)
        return iri

    def send_note(
        self, number: int, text: str, author: str = DISPATCHER, grant: str | None = None
    ) -> str:
        """`note item= epoch=` as ikigai-ledger writes it (docs/dispatch-notes.md): a comment of
        kind `note`, addressed by the ledger to the current claim's holder at its epoch, under
        the grant that admitted it. Its IRI."""
        with self.lock:
            item = self.items[number]
            claim = item["claim"] or {}
            iri = self.add_comment(number, text, author=author, status="verified")
            item["comments"][-1].update(
                {
                    "kind": "note",
                    "to": {"holder": claim.get("holder")},
                    "epoch": claim.get("epoch"),
                    "grant": grant or f"urn:cap:ledger:close:{self.name}",
                }
            )
            return iri

    def unacknowledged(self, number: int) -> list[dict]:
        """The notes to the item's current claim that no comment acknowledges."""
        item = self.items[number]
        epoch = (item["claim"] or {}).get("epoch")
        acked = {a for c in item["comments"] for a in c.get("acks", [])}
        return [
            c
            for c in item["comments"]
            if c.get("kind") == "note" and c.get("epoch") == epoch and c["id"] not in acked
        ]

    def questions(self, number: int) -> list[dict]:
        return [c for c in self.items[number]["comments"] if c.get("kind") == "question"]

    def answer_question(self, number: int, text: str, author: str = DISPATCHER) -> None:
        """`note answers=<question>`: the first waiting question's answer, as ledger main
        writes it: a note entry naming what it answers, and the question's `answer` and
        `state`. The item stops awaiting a person once no question waits."""
        with self.lock:
            item = self.items[number]
            q = next(q for q in self.questions(number) if q["state"] == "waiting")
            note = self.add_comment(number, text, author=author)
            item["comments"][-1].update({"kind": "note", "answers": q["id"]})
            q["state"] = "answered"
            q["answer"] = {
                "note": note,
                "by": author,
                "at": item["comments"][-1]["time"],
                "grant": "close:acme",
            }
            if not any(x["state"] == "waiting" for x in self.questions(number)):
                item["awaiting"] = None

    def end_question(self, number: int, state: str = "withdrawn") -> None:
        """A release withdraws the waiting question; a host at 0.28.1 or older leaves `ended`."""
        with self.lock:
            for q in self.questions(number):
                if q["state"] == "waiting":
                    q["state"] = state
            self.items[number]["awaiting"] = None

    def item_json(self, number: int) -> dict:
        """The item as the ledger serves it: without `awaiting` on a pre-0.8.0 ledger."""
        item = self.items[number]
        if not self.older_comment:
            return dict(item)
        return {k: v for k, v in item.items() if k != "awaiting"}

    # -- the factory gonk.Ikigai is replaced by
    def __call__(self, target):
        return self

    def locate(self):
        return "/fake/bin/ikigai", "ikigai 0.0.0"

    def run(self, command: str, stdin: str | None = None) -> gonk.Answer:
        with self.lock:
            self.calls.append((command, stdin))
            return self.answer(command, stdin or "")

    def answer(self, command: str, stdin: str) -> gonk.Answer:
        verb, resource, *words = shlex.split(command)
        args = dict(w.split("=", 1) for w in words)
        prefix = f"urn:gk:iki:ledger:{self.name}:"
        if verb == "describe":
            # Turtle, as a host's `describe` answers: an argument is `ik:inputName "<name>"`.
            action = resource[len(prefix) :]
            names = {"comment": ["item", "epoch", "handback", "rejects"], "note": ["item", "epoch"]}
            if not self.no_asks and not self.asks_in_prose:
                names["comment"].append("asks")
                names["note"].append("answers")
            prose = "A note; it answers nobody's question and asks nothing."
            lines = ["@prefix ik: <https://ikigai-rs.dev/ns/ikigai#> .", f"<{resource}>"]
            lines.append(f'    ik:summary "{prose}" ;')
            lines += [f'    ik:input [ ik:inputName "{n}" ] ;' for n in names.get(action, [])]
            return gonk.Answer(0, "\n".join(lines) + "\n    .\n", "")
        if resource == "urn:gk:iki:alias:scheme:gh" and verb == "sink":
            if self.refuse_aliases:
                return gonk.Answer(1, "", "alias grant denied")
            return gonk.Answer(0, "scheme gh owned by worker", "")
        if resource.startswith("urn:gk:iki:alias:scheme:gh:value:"):
            if self.refuse_aliases:
                return gonk.Answer(1, "", "alias grant denied")
            if verb != "sink":
                return gonk.Answer(1, "", "unsupported alias verb")
            prior = self.aliases.get(resource)
            if prior is not None and prior != stdin:
                return gonk.Answer(3, "", f"alias already names {prior}")
            self.aliases[resource] = stdin
            return gonk.Answer(0, f"alias names {stdin}", "")
        if not resource.startswith(prefix):
            return gonk.Answer(1, "", f"no endpoint resolved for {resource}")
        name = resource[len(prefix) :]
        now = datetime.now(UTC)

        def has(item, labels, without):
            want = [w for w in labels.split(",") if w]
            avoid = [w for w in without.split(",") if w]
            return all(w in item["labels"] for w in want) and not any(
                w in item["labels"] for w in avoid
            )

        def served(item: dict) -> dict:
            """The item as the ledger serves it: a pre-0.8.0 ledger has no `awaiting` field."""
            if not self.older_comment:
                return item
            return {k: v for k, v in item.items() if k != "awaiting"}

        if verb == "source" and name == "next":
            ready, excluded = [], []
            for n in sorted(self.items):
                item = self.items[n]
                if item["status"] != "open" or not has(
                    item, args.get("labels", ""), args.get("without", "")
                ):
                    continue
                if item["claim"]:
                    excluded.append(
                        {"why": "claimed", "holder": item["claim"]["holder"], "item": served(item)}
                    )
                elif not self.older_comment and item["awaiting"] == "dispatcher":
                    # A ledger 0.8.0 excludes a handed-back item: it waits for its dispatcher.
                    excluded.append(
                        {
                            "why": "awaiting-dispatcher",
                            "reason": "handed back, awaiting the dispatcher",
                            "item": served(item),
                        }
                    )
                elif self.open_blockers(n):
                    # Blocked is a fact about the whole ledger, whatever the filter (0.2.1).
                    by = self.open_blockers(n)
                    excluded.append(
                        {
                            "why": "blocked",
                            "reason": "blocked by " + ", ".join(f"#{b}" for b in by),
                            "blocked_by": by,
                            "item": served(item),
                        }
                    )
                else:
                    ready.append(item)
            limit = int(args.get("limit", 3))
            ranking = [
                {"rank": i + 1, "item": served(it)}
                for i, it in enumerate(ready if limit == 0 else ready[:limit])
            ]
            doc = {"schema": 1, "ledger": self.name, "ready": len(ready), "ranking": ranking}
            return gonk.Answer(0, json.dumps({**doc, "excluded": excluded}), "")
        if verb == "source" and name == "items":
            rows = [
                served(it)
                for _, it in sorted(self.items.items())
                if it["status"] == "open" and has(it, args.get("labels", ""), "")
            ]
            return gonk.Answer(0, json.dumps({"schema": 1, "items": rows, "total": len(rows)}), "")
        if verb == "source" and name.startswith("item:") and name.endswith(":notes"):
            if self.no_notes:
                return gonk.Answer(1, "", f"no endpoint resolved for {resource}")
            item = self.items.get(int(name[5 : -len(":notes")]))
            if item is None:
                return gonk.Answer(1, "", "no such item")
            epoch = (item["claim"] or {}).get("epoch")
            notes = [
                c for c in item["comments"] if c.get("kind") == "note" and c.get("epoch") == epoch
            ]
            if "after" in args:
                ids = [c["id"] for c in notes]
                notes = notes[ids.index(args["after"]) + 1 :] if args["after"] in ids else notes
            return gonk.Answer(0, json.dumps({"schema": 1, "notes": notes}), "")
        if verb == "source" and name.startswith("item:"):
            reference = name[5:]
            if reference.startswith("gh:"):
                alias = "urn:gk:iki:alias:scheme:gh:value:" + reference[3:]
                target = self.aliases.get(alias, "")
                if not target.startswith(f"{self.name}#"):
                    return gonk.Answer(1, "", f"unknown alias {reference}")
                reference = target.split("#", 1)[1]
            item = self.items.get(int(reference))
            if item is None:
                return gonk.Answer(1, "", f"no item {name[5:]}")
            return gonk.Answer(0, json.dumps({"schema": 1, "item": served(item)}), "")

        if verb == "sink" and name.startswith("item:") and name.endswith(":sessions"):
            return self.record_session(int(name[5 : -len(":sessions")]), stdin)
        if verb == "sink" and name.startswith("item:"):
            item = self.items.get(int(name[5:]))
            if item is None:
                return gonk.Answer(1, "", "no such item")
            item["priority"] = int(args["priority"])
            return gonk.Answer(0, "updated priority\n", "")

        if verb == "sink" and name == "append":
            return self.append(stdin, args)

        item = self.items.get(int(args.get("item", 0)))
        if item is None:
            return gonk.Answer(1, "", "no such item")
        display = item["display"]
        if verb == "sink" and name == "link":
            target = self.items.get(int(stdin.strip() or 0))
            if target is None or self.refuse_links:
                return gonk.Answer(1, "", f"denied: cannot link {display}")
            link = {
                "type": args.get("type", "related"),
                "target": {"number": target["number"], "iri": target["iri"]},
            }
            if link not in item["links"]:
                item["links"].append(link)
            return gonk.Answer(0, f"linked {display}\n", "")
        if verb == "sink" and name == "claim":
            holder = stdin.strip()
            held = item["claim"]
            if held and held["holder"] != holder:
                if gonk.parse_instant(held["expires"]) <= now:
                    return gonk.Answer(
                        1, "", f"{display}: lease ran out; takeover=true from={held['holder']}"
                    )
                return gonk.Answer(
                    1, "", f"conflict: {display} is already claimed by {held['holder']}"
                )
            if self.refuse_renewals and held:
                return gonk.Answer(1, "", f"conflict: {display} is already claimed by someone")
            renew = args.get("renew") == "true"
            if renew and held is None:
                # `renew=true` never takes (ikigai-ledger 0.7.0): a free item is a Conflict.
                return gonk.Answer(
                    1, "", f"conflict: {display} is no longer held by {holder}: it was released"
                )
            if renew and (refused := self.stale(item, args)):
                return refused
            lease = worker.seconds(args.get("lease", "30m"), "lease")
            expires = iso(now + timedelta(seconds=lease))
            claim = {"holder": holder, "kind": "machine", "expires": expires}
            at = ""
            if self.epochs:
                epoch = held["epoch"] if renew or held else self.grant(item["number"])
                claim["epoch"] = epoch
                at = f" at epoch {epoch}"
            item["claim"] = claim
            verb_done = "renewed" if renew else "claimed"
            unread = len(self.unacknowledged(item["number"])) if renew and not self.no_notes else 0
            tail = f", {unread} unread note{'s' if unread != 1 else ''}" if unread else ""
            return gonk.Answer(
                0, f"{display} {verb_done} by {holder}{at} until {expires}{tail}\n", ""
            )
        if verb == "delete" and name == "claim":
            # No note, whatever is piped: the cli gives a batch's stdin only to a content-less
            # SINK, never to a DELETE, so gonk's ledger never sees one (ledger item 1229). An
            # earlier fake recorded it as a comment, and hid exactly that defect.
            held = item["claim"]
            if refused := self.stale(item, args):
                return refused
            if "from" in args:
                if held is None:
                    return gonk.Answer(1, "", f"conflict: {display} is not claimed")
                if held["holder"] != args["from"]:
                    return gonk.Answer(
                        1,
                        "",
                        f"conflict: {display} is held by {held['holder']}, not {args['from']}",
                    )
            item["claim"] = None
            return gonk.Answer(0, f"{display} released\n", "")
        if verb == "sink" and name == "comment":
            if args.get("handback") and args.get("rejects"):
                return gonk.Answer(
                    1, "", "invalid argument `rejects`: `handback=true` and `rejects=true` together"
                )
            if refused := self.stale(item, args):
                return refused
            if self.refuse_comments:
                self.refuse_comments -= 1
                return gonk.Answer(1, "", f"error: the store refused the comment on {display}")
            if args.get("asks") == "true":
                if self.refuse_asks or self.no_asks:
                    return gonk.Answer(1, "", f"error: {display}: too many questions")
                claim = item.get("claim") or {}
                iri = self.add_comment(item["number"], stdin.strip(), author=claim.get("holder"))
                item["comments"][-1].update(
                    {
                        "kind": "question",
                        "epoch": claim.get("epoch"),
                        "holder": claim.get("holder"),
                        "state": "waiting",
                    }
                )
                item["awaiting"] = "urn:iki:ledger:awaiting:person"
                return gonk.Answer(
                    0, f"asked a question on {display} ({iri}) awaiting-person\n", ""
                )
            if args.get("handback") and self.handbacks_by:
                self.add_comment(
                    item["number"], stdin.strip(), author=self.handbacks_by, status="verified"
                )
            else:
                self.add_comment(item["number"], stdin.strip(), author=args.get("author", "fake"))
            if "acks" in args and not self.no_notes:
                # `acks=` names only a note to this claim, and needs the epoch.
                notes = [c["id"] for c in self.unacknowledged(item["number"])]
                if "epoch" not in args or args["acks"] not in notes:
                    item["comments"].pop()
                    return gonk.Answer(1, "", "invalid argument `acks`")
                item["comments"][-1]["acks"] = [args["acks"]]
            # The hand-back is the item's state (ledger 0.8.0, ledger item 1199), set or
            # cleared in the same write as the comment. A ledger older than 0.8.0 does not
            # know the argument: it writes the comment and touches no state (the `served`
            # view then has no `awaiting` field at all, and the prefix is the hand-back).
            if not self.older_comment:
                if args.get("handback"):
                    item["awaiting"] = "dispatcher"
                elif args.get("rejects"):
                    item["awaiting"] = None
            return gonk.Answer(0, f"commented on {display}\n", "")
        if verb == "sink" and name == "label":
            label = stdin.strip()
            if label not in item["labels"]:
                item["labels"] = sorted([*item["labels"], label])
            return gonk.Answer(0, f"labeled {display} {label}\n", "")
        if verb == "delete" and name == "label":
            # As the ledger's label Delete: the label is `content`, never piped (the cli gives
            # stdin only to a SINK) and never `label=`; NotFound when the item has no such label.
            label = args.get("content", "")
            if "label" in args or not label:
                return gonk.Answer(1, "", "invalid argument `label`: pipe it or send content")
            if label not in item["labels"]:
                return gonk.Answer(1, "", f"not found: {display} has no label {label}")
            item["labels"] = [w for w in item["labels"] if w != label]
            return gonk.Answer(0, f"unlabeled {display} {label}\n", "")
        if verb == "sink" and name == "close":
            self.closes.append(item["number"])
            item["status"] = "closed"
            return gonk.Answer(0, f"closed {display}\n", "")
        return gonk.Answer(1, "", f"the fake ledger does not answer {command!r}")

    # The keys of `ledger:SessionSummaryShape` a worker sends (ikigai-ledger #3022): required,
    # then optional. The shape is closed, so any other key is refused.
    SESSION_REQUIRED = ("session", "machineName", "harness", "model", "exitStatus", "wallClockMs")
    SESSION_OPTIONAL = (
        "turns",
        "toolCalls",
        "inputTokens",
        "cachedInputTokens",
        "cacheCreationTokens",
        "outputTokens",
    )

    def record_session(self, number: int, content: str) -> gonk.Answer:
        """As the ledger's `item:{id}:sessions` Sink does: one JSON object, checked against the
        closed shape, recorded on the item's newest hand-back, of which there must be one."""
        item = self.items.get(number)
        if item is None:
            return gonk.Answer(1, "", "no such item")
        if self.refuse_sessions:
            return gonk.Answer(1, "", self.refuse_sessions)
        try:
            summary = json.loads(content)
        except ValueError as e:
            return gonk.Answer(1, "", f"invalid argument `content`: not JSON: {e}")
        allowed = self.SESSION_REQUIRED + self.SESSION_OPTIONAL
        for key in summary:
            if key not in allowed:
                return gonk.Answer(1, "", f"invalid argument `content`: ledger:{key} is refused")
        for key in self.SESSION_REQUIRED:
            if key not in summary:
                return gonk.Answer(1, "", f"invalid argument `content`: needs ledger:{key}")
        if summary["harness"] not in ("claude", "codex"):
            return gonk.Answer(1, "", "invalid argument `content`: harness")
        handbacks = [c for c in item["comments"] if c["text"].startswith("Evidence:")]
        if not handbacks:
            return gonk.Answer(1, "", f"conflict: {item['display']} has no hand-back")
        self.sessions.setdefault(number, []).append(summary)
        return gonk.Answer(0, f"{item['display']} session {summary['session']} recorded\n", "")

    def append(self, stdin: str, args: dict[str, str]) -> gonk.Answer:
        """As the ledger's `append` does: the first line is the title, an `about` must be
        absolute IRIs, a key already held files nothing and says `existing`, and an argument it
        does not declare (`parent`, for one) is ignored. Only `link` makes a parent."""
        if self.refuse_appends:
            return gonk.Answer(1, "", "denied: this capability holds neither file nor write")
        title, _, body = stdin.strip().partition("\n")
        about = args.get("about", "").split()
        for target in about:
            if not ABSOLUTE_IRI.match(target):
                return gonk.Answer(1, "", f"invalid argument `about`: `{target}` is not an IRI")
        key = args.get("key")
        held = [n for n, it in self.items.items() if key and it.get("key") == key]
        if held:
            outcome, number = "existing", held[0]
        else:
            outcome = "filed"
            number = self.file(
                title,
                [w for w in args.get("labels", "").split(",") if w],
                body.strip(),
                dispatched_by=None,
                kind=args.get("kind"),
                revision=args.get("revision"),
            )
            self.items[number].update(key=key, about=about)
        ref = {k: self.items[number][k] for k in ("number", "display", "iri")}
        doc = {"schema": 1, "ledger": self.name, "outcome": outcome, "item": ref, "status": "open"}
        return gonk.Answer(0, json.dumps(doc), "")


def git(*argv: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def scratch_origin(tmp: Path) -> Path:
    """A bare repository with one commit on main: the remote a worker clones."""
    origin = tmp / "origin.git"
    git("init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp / "seed"
    git("init", "-q", "-b", "main", str(seed))
    (seed / "README.md").write_text("a library\n")
    git("add", "README.md", cwd=seed)
    git("commit", "-q", "-m", "first", cwd=seed)
    git("push", "-q", str(origin), "main", cwd=seed)
    return origin


class Rig:
    """A worker's checkout, its home, a scratch origin, the stub gh and the fake agent."""

    def __init__(self, test, ledger_name: str = "acme", target: str | None = None) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gonk-worker-")).resolve()
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.origin = scratch_origin(self.tmp)
        self.checkout = scratch_repo(test)
        self.record = self.tmp / "record"
        self.gh_state = self.tmp / "gh.json"
        self.gh_state.write_text(json.dumps({"slug": "acme/lib"}))
        (self.checkout / ".gonk" / "gonk.toml").write_text(f'ledger = "{ledger_name}"\n')
        sock = target or str(self.tmp / "g.sock")
        (self.checkout / ".gonk" / "local.toml").write_text(
            f'transport = "socket"\nsocket = "{sock}"\nholder = "w1"\n'
        )
        self.agent_flags: list[str] = []
        self.harness: str | None = None  # `[agent] harness`, for the fake agent's JSON output
        self.agent_program: list[str] | None = None  # the agent's program, if not fake_agent.py

    @property
    def gh_argv(self) -> list[str]:
        return [sys.executable, str(FAKES / "gh.py"), "--state", str(self.gh_state)]

    def configure(self, file: str = "worker.toml", disk: str = "floor_gb = 0", **overrides) -> Path:
        """Write `.gonk/<file>`: worker.toml, or one loop's worker-<agent>.toml. Its [disk]
        table is `disk`: the floor is off by default, so no test depends on this machine's free
        disk (tests/test_worker_disk.py sets it, with a fake reader)."""
        settings = {
            "labels": '["worker:w1"]',
            "work_root": '"~/work"',
            "lease": '"30m"',
            "renew_every": '"1s"',
            "poll": '"1s"',
            "budget": '"60s"',
            "ci_wait": '"0s"',
            "grace": '"2s"',
            "routers": json.dumps([DISPATCHER]),
        }
        settings.update({k: v for k, v in overrides.items() if v is not None})
        command = [
            *(self.agent_program or [sys.executable, str(FAKES / "fake_agent.py")]),
            "--record",
            str(self.record),
            "--gh",
            shlex.join(self.gh_argv),
            "--branch",
            "{branch}",
            "--item",
            "{item}",
            "--report-file",
            "{report_file}",
            *self.agent_flags,
            "--",
            "{prompt}",
        ]
        lines = [f"{k} = {v}" for k, v in settings.items()]
        lines.append(f"gh = {json.dumps(self.gh_argv)}")
        lines += ["", "[agent]", f"command = {json.dumps(command)}"]
        if self.harness:
            lines.append(f"harness = {json.dumps(self.harness)}")
        lines += ["", "[repos.lib]", f'remote = "{self.origin}"', 'github = "acme/lib"']
        lines += ["", "[repos.other]", f'remote = "{self.origin}"', 'github = "acme/other"']
        lines += ["", "[disk]", disk]
        path = self.checkout / ".gonk" / file
        path.write_text("\n".join(lines) + "\n")
        return path

    def worker(self, ikigai, config: Path | None = None) -> worker.Worker:
        cfg = gonk.load(self.checkout)
        wc = worker.load_worker(cfg, config)
        return worker.Worker(cfg, wc, ikigai, home=self.home)

    def gh(self) -> dict:
        return json.loads(self.gh_state.read_text())

    def prompt(self, number: int) -> str:
        return (self.record / f"prompt-{number}.md").read_text()

    def branches(self) -> list[str]:
        out = git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.origin)
        return out.split()
