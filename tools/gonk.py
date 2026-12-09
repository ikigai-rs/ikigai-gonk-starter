#!/usr/bin/env python3
"""This repository's way to reach gonk: init, seed, file, next, claim, release, report, reject,
close, findings, harness.

Standard library only (Python 3.11 or later, for tomllib). Every request goes through the
`ikigai` command line with an ALIAS mount, `--mount urn:gk:=<target>`, so a socket on this
machine and a QUIC door on another are one code path: only the target differs.

Configuration is files and flags, never environment variables:

  .gonk/gonk.toml     committed: which ledger this repository's work lives in
  .gonk/layout.toml   committed: where specs, artifacts, queries and scripts live
  .gonk/process.toml  committed: how the team works, the process profiles tools/new.py
                      generated it with; `init` and `status` report them
  .gonk/local.toml    per working tree, git-ignored: how this machine reaches gonk, and
                      the holder name this working tree claims under
  .gonk/dispatcher.toml  per working tree, git-ignored: the workers whose hand-backs
                      `findings` files
  .gonk/state/        per working tree, git-ignored: the claim this tree holds, and the
                      harness firing log (tools/harness.py)
  .gonk/harness/      committed: this process's harness graph and its vocabulary

`init` writes the first and third from its flags and reports what is still missing.

Every refusal here that enforces a rule of AGENTS.md is a SENSOR of the harness: it names its
control (`refuse("evidence-required", …)`) and records one line in this working tree's firing
log, best effort (tools/harness.py). A refusal of a malformed value (a lease, a label, a ledger
name) is input checking, not a rule, and records nothing.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys

try:
    import tomllib
except ModuleNotFoundError:  # before any 3.11 feature: macOS's /usr/bin/python3 is Apple's 3.9
    sys.exit(
        "tools/gonk.py needs Python 3.11 or later (found "
        f"{sys.version_info[0]}.{sys.version_info[1]} at {sys.executable}). "
        "On macOS: brew install python, then run it as /opt/homebrew/bin/python3."
    )

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

try:
    import harness  # beside this file: the harness graph and the firing log
except ImportError:  # a tree from before tools/harness.py: nothing recorded, nothing else changes
    harness = None

try:
    import review_findings  # beside this file: a review's findings, shared with tools/worker.py
except ImportError:  # a tree with gonk.py alone (a hook's copy): only `findings` needs it
    review_findings = None

# The alias every request is sent under: `urn:gk:iki:ledger:…` here is `urn:iki:ledger:…`
# on gonk. An alias rather than `--override urn:iki:ledger:=…` so that no name this tool
# sends can resolve against a binding of the LOCAL kernel by accident.
PREFIX = "urn:gk:"

# ikigai-ledger's own rules for a ledger name (src/ledger.rs, `Ledger::parse`), repeated
# here so that `init` refuses a name before anything is filed under it.
LEDGER_RESERVED = frozenset(
    "append claim close comment counter defer doctor graph item items label ledgers "
    "lifecycle link next policy purge reopen selection tombstone".split()
)
LEDGER_MAX = 64
LEDGER_SHAPE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?$")

# A holder is the name a claim is held under. `none` and `any` are the ledger's filter
# keywords, so it refuses them; whitespace would not survive the engine grammar.
HOLDER_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:+-]{0,127}$")
HOLDER_RESERVED = frozenset({"none", "any"})

# `30m`, `2h`, `1d`, `90s`, or an xsd:duration of days, hours, minutes and seconds.
LEASE_SHAPE = re.compile(r"^(?:\d+[smhd]|P(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?(?:\d+S)?)?)$")
DEFAULT_LEASE = "30m"

ARTIFACT_SHAPE = LEDGER_SHAPE
EVIDENCE_SHAPE = re.compile(r"^https?://\S+$")
EVIDENCE_IRI_SHAPE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*:[^\s\x00-\x20\x7f<>"{}|\\^`]+$')
# ikigai-ledger's close reasons (src/vocabulary.rs, CLOSE_REASONS).
CLOSE_REASONS = ("done", "wontfix", "duplicate", "superseded", "audit-no-change")
TIMEOUT_S = 30

# The exit status of a command gonk refused with a `Conflict`: the ledger's answer that the
# item is not in the state the command needs (held by another holder, a lease run out, a
# renewal or a release that lost to a takeover). 1 is any other failure, gonk unreachable
# included, and 2 a refusal of this tool's own (ConfigError). The kind is the error's, not its
# wording: the cli prints every error as `Error: <kind>: <detail>` (ikigai-core's Display).
CONFLICT_EXIT = 3
CONFLICT = re.compile(r"^(?:error:\s*)?conflict:", re.IGNORECASE | re.MULTILINE)


class ConfigError(Exception):
    """A configuration file is malformed, or a flag or value is refused."""


def fire(control: str, kind: str, repo: Path | None, **context) -> None:
    """Record one firing of a harness sensor in `repo`'s firing log. Never raises, never
    prints to standard output: the decision is the caller's, whether or not the line lands."""
    if harness is not None:
        harness.fire(control, kind, repo, **context)


def refuse(control: str, repo: Path | None, message: str, args=None) -> ConfigError:
    """A refusal that enforces a rule: recorded as a firing of `control`, then answered as the
    ConfigError to raise (`raise refuse(…)`), so the refusal reads the same either way."""
    fire(control, "refusal", repo, command=command_line(args))
    return ConfigError(message)


def command_line(args) -> str | None:
    """The command as typed, for the firing's digest (never logged as text)."""
    argv = getattr(args, "argv", None)
    return " ".join(["gonk.py", *argv]) if argv is not None else None


# --------------------------------------------------------------------------- config


def find_repo(start: Path) -> Path:
    """The nearest directory at or above `start` holding `.gonk/layout.toml`."""
    here = start.resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".gonk" / "layout.toml").is_file():
            return candidate
    raise ConfigError(
        f"no .gonk/layout.toml at or above {here}: run this inside a repository made from "
        "ikigai-gonk-starter, or pass --repo"
    )


def read_toml(path: Path) -> dict:
    """The table in `path`, or an empty one when the file does not exist."""
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e


def toml_string(value: str) -> str:
    """A TOML basic string. JSON's escapes are a subset of TOML's for these characters."""
    return json.dumps(value, ensure_ascii=False)


def write_toml(path: Path, header: str, values: dict[str, str]) -> None:
    lines = [header.rstrip("\n"), ""] if header else []
    lines += [f"{k} = {toml_string(v)}" for k, v in values.items() if v is not None]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ledger_problem(name: str) -> str | None:
    """Why `name` cannot be a ledger, or None."""
    if not name:
        return "a ledger name is empty"
    if len(name) > LEDGER_MAX:
        return f"`{name}` is {len(name)} characters; a ledger name is at most {LEDGER_MAX}"
    if not LEDGER_SHAPE.match(name):
        return (
            f"`{name}` is not a ledger name: lowercase letters, digits, `-` and `_`, starting "
            "and ending with a letter or a digit (the name becomes an IRI segment and a "
            "capability token)"
        )
    if name in LEDGER_RESERVED:
        words = ", ".join(sorted(LEDGER_RESERVED))
        return f"`{name}` is reserved by the ledger's short forms: {words}"
    return None


def holder_problem(name: str) -> str | None:
    if name in HOLDER_RESERVED:
        return f"`{name}` is reserved: `holder=none` and `holder=any` are the ledger's filters"
    if not HOLDER_SHAPE.match(name):
        return (
            f"`{name}` is not a holder name: a letter or digit, then up to 127 of letters, "
            "digits and `._@:+-` (no spaces)"
        )
    return None


@dataclass
class Target:
    """How to reach gonk: its owner-only socket, or its QUIC door with a client bundle."""

    socket: str | None = None
    quic: str | None = None
    cert_dir: str | None = None

    def describe(self) -> str:
        if self.socket:
            return f"socket {self.socket}"
        return f"quic {self.quic} (certificates in {self.cert_dir})"

    def mount_args(self, prefix: str = PREFIX) -> list[str]:
        if self.socket:
            return ["--mount", f"{prefix}={self.socket}"]
        return ["--mount", f"{prefix}={self.quic}", "--cert-dir", str(self.cert_dir)]

    def mcp_command(self) -> str:
        """The command an MCP client is configured with: the ledger's own names, over
        `--override`, under the local `agent` grant described in README.md, so every
        `urn:iki:ledger:*` goes to gonk and nowhere else."""
        if self.socket:
            return f"ikigai mcp --grant agent --override urn:iki:ledger:={self.socket}"
        return (
            f"ikigai mcp --grant agent --override urn:iki:ledger:={self.quic}"
            f" --cert-dir {self.cert_dir}"
        )


@dataclass
class Config:
    repo: Path
    ledger: str | None
    target: Target | None
    holder: str | None
    layout: dict
    enrollment: list[str] = field(default_factory=list)

    @property
    def gonk_toml(self) -> Path:
        return self.repo / ".gonk" / "gonk.toml"

    @property
    def local_toml(self) -> Path:
        return self.repo / ".gonk" / "local.toml"

    @property
    def claim_file(self) -> Path:
        return self.repo / ".gonk" / "state" / "claim.toml"

    def resource(self, name: str) -> str:
        """The aliased IRI of one of this ledger's resources."""
        return f"{PREFIX}iki:ledger:{self.ledger}:{name}"


def expand(path: str, base: Path) -> str:
    """`~` and relative paths made absolute: `ikigai` reads a mount target as written."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = base / p
    return str(p.resolve())


# What gonk names a QUIC client, by every host's convention `urn:iki:host:{name}:client:<fp>`
# (ikigai-gonk PR 126, ledger item 1183). The older spelling is a permanent alias: gonk never
# mints it again and never rewrites it where it is stored (item authors, its access log), and
# treats both spellings of one fingerprint as one machine. A claim is compared by its holder
# NAME (free text the ledger matches exactly); the one place this tool compares principals is a
# dispatch's author (`same_principal`, below), and there the two spellings are one machine.
CLIENT_IRI_PREFIX = "urn:iki:host:gonk:client:"
LEGACY_CLIENT_IRI_PREFIX = "urn:iki:gonk:client:"

# Every principal gonk's doors name (ikigai-gonk `admit::PRINCIPAL_PREFIXES`): a signed-in
# passkey, a QUIC client in either spelling, a layer mirror. gonk's HTTP and QUIC doors REFUSE
# a write whose `author` has one of these shapes unless it is the request's own principal, the
# one the door authenticated (ikigai-gonk `admit::author_refusal`, since 2026-10-07); a
# free-text author (`hub`, `brian`) passes any door, so it proves nothing. The owner's socket
# names any author: whoever can open it is the gonk host's own account.
PASSKEY_IRI_PREFIX = "urn:iki:gonk:passkey:"
LAYER_IRI_PREFIX = "urn:iki:gonk:layer:"
PRINCIPAL_PREFIXES = (
    PASSKEY_IRI_PREFIX,
    CLIENT_IRI_PREFIX,
    LEGACY_CLIENT_IRI_PREFIX,
    LAYER_IRI_PREFIX,
)


def principal_form(text: str) -> str | None:
    """`text` as one principal, compared the way gonk's doors compare it: surrounding space
    dropped, the prefix's case ignored, a QUIC client's older spelling read as the newer one.
    None when `text` is not shaped like a principal gonk names, which is exactly the author a
    door does NOT check (free text), so it can never stand for one.

    >>> principal_form(" URN:IKI:GONK:CLIENT:ab12")
    'urn:iki:host:gonk:client:ab12'
    >>> principal_form("urn:iki:gonk:passkey:QlJJQU4")
    'urn:iki:gonk:passkey:QlJJQU4'
    >>> principal_form("hub") is None
    True
    """
    text = text.strip()
    lowered = text.lower()
    for prefix in PRINCIPAL_PREFIXES:
        if lowered.startswith(prefix) and len(text) > len(prefix):
            rest = text[len(prefix) :]
            if not re.fullmatch(r"[A-Za-z0-9._~:+=-]+", rest):
                return None
            if prefix == LEGACY_CLIENT_IRI_PREFIX:
                prefix = CLIENT_IRI_PREFIX
            return prefix + rest
    return None


def same_principal(a: str | None, b: str | None) -> bool:
    """Whether two authors are one principal gonk names (never true of free text)."""
    pa, pb = principal_form(a or ""), principal_form(b or "")
    return pa is not None and pa == pb


# A dispatch: the dispatcher's comment that routes an item to a worker and pins its brief.
#
#     Dispatch: worker:<name> agent:<agent> repo:<repo>
#     brief: sha256:<64 hex digits>
#
# The ledger records no setter for a label (a label is a plain literal on the item) and lets any
# writer replace an item's title and body without attributing the edit; a comment is appended,
# never edited, and its `author` is checked by gonk's doors when it is shaped like a principal.
# So the routing and the brief are both stated in a comment, by an author the worker can check:
# the labels it names are the ones that routed the item, and the digest is of the title and body
# the dispatcher sent. A label or an edit made after the dispatch, by anyone, does not match it.
DISPATCH_PREFIX = "Dispatch:"
DISPATCH_DIGEST = re.compile(r"^brief:\s*sha256:([0-9a-f]{64})\s*$")

# The longest note `dispatch --note` and `reject --note` write (ledger item 4472). A worker
# hands a router's note to its agent whole, so the bound is enforced here, where the note is
# written, and nothing is cut on the way.
MAX_NOTE = 8000


def bounded_note(note: str, flag: str = "--note") -> str:
    """`note`, or a refusal when it is longer than MAX_NOTE, saying the limit and its length."""
    if len(note) > MAX_NOTE:
        raise ConfigError(
            f"{flag} is {len(note):,} characters, over the limit of {MAX_NOTE:,}: a worker "
            "hands a dispatcher's note to its agent whole, never cut, so shorten it or move it "
            "into the item's body"
        )
    return note


def brief_digest(title: str | None, body: str | None) -> str:
    """The SHA-256 of an item's brief as the ledger serves it: its title, a newline, its body,
    in UTF-8 (a title is one line, so the newline cannot be ambiguous), lowercase hex.

    >>> brief_digest("Fix it", "It is broken.")[:16]
    'a7e165a38ffa1705'
    """
    text = (title or "") + "\n" + (body or "")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def dispatch_text(
    labels: list[str], title: str | None, body: str | None, note: str | None = None
) -> str:
    """The dispatch comment for these routing labels and this brief, and the dispatcher's note
    after a blank line when there is one (a worker reads only the first two lines)."""
    text = f"{DISPATCH_PREFIX} {' '.join(labels)}\nbrief: sha256:{brief_digest(title, body)}"
    return text + (f"\n\n{note}" if note else "")


def dispatch_note(text: str) -> str:
    """The dispatcher's note a dispatch comment carries after its blank line, or ""."""
    parts = (text or "").strip().split("\n\n", 1)
    return parts[1].strip() if len(parts) == 2 else ""


def parse_dispatch(text: str) -> tuple[list[str], str | None] | None:
    """(the labels a dispatch names, its brief digest or None), or None when `text` is no
    dispatch at all."""
    lines = (text or "").strip().splitlines()
    if not lines or not lines[0].startswith(DISPATCH_PREFIX):
        return None
    labels = lines[0][len(DISPATCH_PREFIX) :].split()
    digest = next((m.group(1) for m in map(DISPATCH_DIGEST.match, lines[1:]) if m), None)
    return labels, digest


# A worker's standing status item carries what it takes (ledger item 2393): at start, and when
# its configuration changed since it last said, the loop comments one line
#
#     Worker: holder=<holder> loop=<loop> labels=<label>,… pool=<label>,… repos=<name>,…
#
# (`loop=` only for one of several loops on a machine, `pool=` only for a loop that reads one),
# so a dispatcher can check that a worker carries an item's labels and works in its repository
# before dispatching it there.
WORKER_STATUS_PREFIX = "Worker:"
WORKER_STATUS_LISTS = ("labels", "pool", "repos", "repos_from", "except")

# The shared targets (ledger item 2793). `worker:pool` is dispatch's default target and every
# per-agent loop on every machine reads it; `worker:mac` is read by the loops on a Mac. Each
# stands in for a loop's own `worker:<name>` label and keeps the rest of what it selects on, so
# an item for `agent:codex` in the pool reaches only codex loops. Neither names a machine.
POOL_LABEL = "worker:pool"
MAC_LABEL = "worker:mac"
SHARED_WORKER_LABELS = (MAC_LABEL, POOL_LABEL)


def worker_selectors(labels: list[str], pool: list[str] | None = None) -> list[list[str]]:
    """The label sets a loop reads `next` with, in the order it reads them: its own labels, then
    each shared label in place of its `worker:<name>`.

    >>> worker_selectors(["worker:more", "agent:claude"], ["worker:pool"])
    [['worker:more', 'agent:claude'], ['worker:pool', 'agent:claude']]
    """
    rest = [w for w in labels if not w.startswith("worker:")]
    selectors = [list(labels)]
    for label in pool or []:
        selector = [label, *rest]
        if not any(set(selector) == set(s) for s in selectors):
            selectors.append(selector)
    return selectors


def worker_status_text(
    holder: str,
    loop: str | None,
    labels: list[str],
    repos: list[str],
    repos_from: str | None = None,
    excluded: list[str] | None = None,
    pool: list[str] | None = None,
) -> str:
    """The status line for a worker with these labels and repositories."""
    words = [f"holder={holder}", *([f"loop={loop}"] if loop else [])]
    words += [f"labels={','.join(labels)}"]
    words += [f"pool={','.join(pool)}"] if pool else []
    words += [f"repos={','.join(repos)}"]
    if repos_from:
        words += [f"repos_from={repos_from}", f"except={','.join(excluded or [])}"]
    return f"{WORKER_STATUS_PREFIX} {' '.join(words)}"


def repository_admission_problem(
    name: str, explicit: list[str], org: str | None, excluded: list[str]
) -> str | None:
    """The worker's config fence, also used to explain dispatch coverage."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name) or name in (".", ".."):
        return f"repo:{name} is not a safe repository name in the allowed GitHub organization"
    if name in explicit:
        return None
    if not org:
        return f"repo:{name} is not one of this worker's repositories"
    if name.casefold() in {n.casefold() for n in excluded}:
        return f"repo:{name} is excluded by [repos_from] except for GitHub organization {org}"
    return None


def worker_status_labels(labels: list[str]) -> list[str]:
    return [
        "worker-status:" + label[len("worker:") :]
        for label in labels
        if label.startswith("worker:")
    ]


def discover_worker_status_items(
    cfg: Config, ikigai: Ikigai, labels: list[str]
) -> tuple[list[int], list[str]]:
    numbers, errors = set(), []
    for label in worker_status_labels(labels):
        answer = ikigai.run(
            f"source {cfg.resource('items')} labels={label} limit=0 as=application/json"
        )
        if not answer.ok:
            errors.append(f"could not discover {label}: {answer.text()}")
            continue
        try:
            numbers.update(int(item["number"]) for item in json.loads(answer.out)["items"])
        except (ValueError, KeyError, TypeError):
            errors.append(f"could not discover {label}: invalid items JSON")
    return sorted(numbers), errors


def parse_worker_status(text: str) -> dict | None:
    """The holder, loop, labels and repos a status line states, or None when `text` is none.

    >>> parse_worker_status("Worker: holder=w1 labels=worker:w1 repos=lib,engine")
    {'holder': 'w1', 'labels': ['worker:w1'], 'repos': ['lib', 'engine']}
    """
    lines = (text or "").strip().splitlines()
    if not lines or not lines[0].startswith(WORKER_STATUS_PREFIX + " "):
        return None
    status: dict = {}
    for word in lines[0][len(WORKER_STATUS_PREFIX) :].split():
        key, eq, value = word.partition("=")
        if not eq:
            continue
        status[key] = [v for v in value.split(",") if v] if key in WORKER_STATUS_LISTS else value
    return status if "holder" in status else None


def worker_statuses(comments: list[dict]) -> list[dict]:
    """The newest status line of each worker loop (holder and loop) among these comments."""
    newest: dict[tuple, dict] = {}
    for c in sorted(comments, key=lambda c: c.get("time") or ""):
        status = parse_worker_status(c.get("text") or "")
        if status:
            newest[(status["holder"], status.get("loop"))] = status
    return list(newest.values())


def awaiting_dispatcher(item: dict) -> bool:
    """The item waits for its dispatcher to check the evidence and close it.

    The ledger's own state first: an item the worker handed back with `handback=true` carries
    `awaiting: dispatcher` in its JSON (ledger 0.8.0, ledger item 1199), which no later
    comment of the worker's clears and only the dispatcher can. A ledger older than 0.8.0 has
    no such field — the key is absent, not null — so the prefix in the newest comment is the
    fallback: an `Evidence:` hand-back, and any later comment (the dispatcher saying why the
    evidence did not hold) makes the item ready again. `awaiting` is `null` on a 0.8.0 ledger
    whose state was cleared, which the prefix must NOT override: the dispatcher has spoken.
    """
    if "awaiting" in item:
        return item.get("awaiting") == "dispatcher"
    comments = sorted(item.get("comments") or [], key=lambda c: c.get("time") or "")
    return bool(comments) and (comments[-1].get("text") or "").startswith("Evidence:")


PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----\s*(.+?)\s*-----END CERTIFICATE-----", re.DOTALL)


def cert_fingerprint(pem: str) -> str:
    """The SHA-256 of a PEM's first certificate (its DER bytes), lowercase hex: the
    fingerprint gonk enrolls and names a QUIC client by (ikigai-quic `fingerprint_of_pem`)."""
    m = PEM_CERT.search(pem)
    if not m:
        raise ConfigError("not a PEM certificate: no BEGIN CERTIFICATE block")
    try:
        der = base64.b64decode("".join(m.group(1).split()), validate=True)
    except ValueError as e:
        raise ConfigError(f"the certificate's base64 does not decode: {e}") from e
    return hashlib.sha256(der).hexdigest()


def client_iri(fingerprint: str) -> str:
    """The name gonk gives the QUIC client with this certificate fingerprint."""
    return CLIENT_IRI_PREFIX + fingerprint


def legacy_client_iri(fingerprint: str) -> str:
    """The same client's older spelling, which records written before the change still carry."""
    return LEGACY_CLIENT_IRI_PREFIX + fingerprint


def worker_tokens(ledger: str) -> list[str]:
    """`ikigai-gonk client add <name> --worker <ledger>`: the per-verb worker grant of one
    ledger, EXACTLY as gonk computes it — `src/grants.rs`, `grants_for(ledger, Authority::Worker)`,
    whose doctest is the contract. In gonk's order: read, the ledger graph's store read, claim,
    comment, the ledger graph's store WRITE. Renew and release ride on the claim token, so they
    are not capabilities of their own; the store write is there because every ledger write goes
    to the store under the caller's capability, and without it a hand-enrolled worker could
    neither claim nor comment."""
    graph = f"urn:iki:ledger:graph:{ledger}"
    return [
        f"urn:cap:ledger:read:{ledger}",
        f"urn:cap:store:read:graph:{graph}",
        f"urn:cap:ledger:claim:{ledger}",
        f"urn:cap:ledger:comment:{ledger}",
        f"urn:cap:store:write:graph:{graph}",
    ]


def enrollment_lines(fingerprint: str, grant: str, ledger: str) -> list[str]:
    """What the gonk operator adds for this machine, by command or by hand. The `--worker` form
    is what an unattended machine is enrolled with; `--ledger <ledger>=write` stays the option
    for a person's machine. Workers receive no alias grants."""
    tokens = worker_tokens(ledger)
    worker = json.dumps({grant: tokens}, indent=2).splitlines()
    return [
        "on the gonk machine, with this machine's client.crt copied there:",
        f"  ikigai-gonk client add {grant} --cert client.crt --worker {ledger}",
        "  (an unattended machine: the worker grant reads, claims, renews, comments and",
        "  releases, and cannot close, relabel or file)",
        f"  ikigai-gonk client add {grant} --cert client.crt --ledger {ledger}=write",
        "  (a person's machine: the writer grant also files, closes and relabels)",
        "or by hand, in the config home's gonk/ directory:",
        f'  clients.json  {{"clients": {{"{fingerprint}": {{"grant": "{grant}"}}}}}}',
        "  grants.json   " + worker[0],
        *("                " + line for line in worker[1:]),
        "then restart gonk: it reads the certificates it trusts at startup. Copy the server.crt",
        "from the bundle `client add` wrote over the one in this machine's certificate directory:",
        "the one `ikigai cert generate` wrote is a server identity of its own, not gonk's.",
    ]


def ledger_write_tokens(ledger: str) -> list[str]:
    """`ikigai-gonk grants <ledger> write`: the four-token writer of one ledger."""
    graph = f"urn:iki:ledger:graph:{ledger}"
    return [
        f"urn:cap:ledger:read:{ledger}",
        f"urn:cap:store:read:graph:{graph}",
        f"urn:cap:ledger:write:{ledger}",
        f"urn:cap:store:write:graph:{graph}",
    ]


def target_from(table: dict, where: str) -> Target | None:
    transport = table.get("transport")
    if transport is None:
        return None
    if transport == "socket":
        sock = table.get("socket")
        if not sock:
            raise ConfigError(f'{where}: transport = "socket" needs `socket = "<path>"`')
        return Target(socket=sock)
    if transport == "quic":
        url, certs = table.get("quic"), table.get("cert_dir")
        if not url or not certs:
            raise ConfigError(
                f'{where}: transport = "quic" needs `quic = "quic://host:port"` and '
                '`cert_dir = "<the client bundle>"`'
            )
        if not url.startswith("quic://"):
            raise ConfigError(f"{where}: quic = {url!r} is not a quic://host:port URL")
        return Target(quic=url, cert_dir=certs)
    raise ConfigError(f'{where}: transport = {transport!r}; it is "socket" or "quic"')


def load(repo: Path) -> Config:
    gonk = read_toml(repo / ".gonk" / "gonk.toml")
    local = read_toml(repo / ".gonk" / "local.toml")
    layout = read_toml(repo / ".gonk" / "layout.toml")
    ledger = gonk.get("ledger")
    if ledger is not None:
        problem = ledger_problem(ledger)
        if problem:
            raise ConfigError(f"{repo / '.gonk' / 'gonk.toml'}: {problem}")
    holder = local.get("holder")
    if holder is not None:
        problem = holder_problem(holder)
        if problem:
            raise ConfigError(f"{repo / '.gonk' / 'local.toml'}: {problem}")
    return Config(
        repo=repo,
        ledger=ledger,
        target=target_from(local, str(repo / ".gonk" / "local.toml")),
        holder=holder,
        layout=layout,
    )


PROCESS_TOML = Path(".gonk") / "process.toml"


def read_process(repo: Path) -> dict | None:
    """`.gonk/process.toml`, the process profiles this repository was generated with, or None
    when it has none (generated before profiles existed). Read, never guessed: what a
    repository's process is, this file says and nothing else does."""
    path = repo / PROCESS_TOML
    if not path.is_file():
        return None
    process = read_toml(path)
    if process.get("version") != 1:
        raise ConfigError(f"{path}: `version = 1` is the only process file this tool reads")
    names = process.get("process")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ConfigError(f"{path}: `process` is a list of profile names")
    return process


def review_root(repo: Path, process: dict) -> str:
    """The `gonk.browse.root` name gonk serves this repository under: `[review] root`, or
    this working tree's directory name."""
    return process.get("review", {}).get("root") or repo.name


def layout_problems(repo: Path, layout: dict) -> tuple[list[str], list[str]]:
    """(what the layout declares, what is wrong with it)."""
    ok, bad = [], []
    if layout.get("version") != 1:
        bad.append(".gonk/layout.toml: `version = 1` is the only layout this tool reads")
        return ok, bad
    for spec in layout.get("spec", []):
        fmt, root = spec.get("format"), spec.get("root")
        if not fmt or not root:
            bad.append(".gonk/layout.toml: each [[spec]] names a `format` and a `root`")
            continue
        if not (repo / root).is_dir():
            bad.append(f"[[spec]] {fmt}: {root}/ does not exist")
            continue
        missing = [d for d in spec.get("dirs", []) if not (repo / root / d).is_dir()]
        if missing:
            bad.append(f"[[spec]] {fmt}: {root}/ has no {', '.join(missing)}/")
            continue
        ok.append(f"{fmt} at {root}/")
    if not layout.get("spec"):
        bad.append(".gonk/layout.toml declares no [[spec]]")
    for section in ("artifacts", "queries", "scripts"):
        root = layout.get(section, {}).get("root")
        if not root:
            bad.append(f".gonk/layout.toml: [{section}] names no `root`")
        elif not (repo / root).is_dir():
            bad.append(f"[{section}] {root}/ does not exist")
        else:
            ok.append(f"{section} at {root}/")
    return ok, bad


def named_artifacts(repo: Path, layout: dict) -> list[tuple[str, str]]:
    """Every (file, artifact name) a spec or change names on its marker line."""
    marker = layout.get("artifacts", {}).get("marker", "Artifacts:")
    found = []
    for spec in layout.get("spec", []):
        root = repo / spec.get("root", "")
        if not root.is_dir():
            continue
        for md in sorted(root.rglob("*.md")):
            if md.name == "README.md":
                continue
            for line in md.read_text(encoding="utf-8").splitlines():
                text = line.strip().lstrip("-* ").strip()
                if text.startswith(marker):
                    for name in re.findall(r"`([^`]+)`", text[len(marker) :]):
                        found.append((str(md.relative_to(repo)), name))
    return found


def artifact_problems(repo: Path, layout: dict) -> list[str]:
    root = layout.get("artifacts", {}).get("root", "artifacts")
    bad = []
    for where, name in named_artifacts(repo, layout):
        if not ARTIFACT_SHAPE.match(name):
            bad.append(f"{where} names artifact `{name}`, which is not a directory name here")
        elif not (repo / root / name).is_dir():
            bad.append(f"{where} names artifact `{name}`, and {root}/{name}/ does not exist")
    return bad


# --------------------------------------------------------------------------- openspec

# The IRIs below are the ones the gonk Book's OpenSpec mapping mints
# (`urn:markdown:mapping:openspec`), so an item seeded here and a node in the lifted spec
# graph are one name:
#   urn:openspec:change:<id>:task:<number>
#   urn:openspec:spec:<capability>:requirement:<slug>
TASK_LINE = re.compile(r"^\s*[-*] \[( |x|X)\] (\d+(?:\.\d+)*) +(.+?)\s*$")
CITES = re.compile(r"^(.*?) *\(([^()]+)\)$")
DELTA_SECTION = re.compile(r"^## (ADDED|MODIFIED|REMOVED|RENAMED) Requirements\s*$")
REQUIREMENT = re.compile(r"^### Requirement: (.+?)\s*$")


def slug(name: str) -> str:
    """The mapping's slug: lowercase, every run of other characters one `-`, none at the ends."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def requirement_iri(capability: str, name: str) -> str:
    return f"urn:openspec:spec:{capability}:requirement:{slug(name)}"


@dataclass
class Task:
    change: str
    number: str
    title: str
    done: bool
    cites: str | None  # the requirement named in the task's trailing parentheses
    requirement: str | None  # its IRI, when the change's delta adds or modifies that name

    @property
    def iri(self) -> str:
        return f"urn:openspec:change:{self.change}:task:{self.number}"


@dataclass
class Change:
    id: str
    title: str
    artifacts: list[str]
    tasks: list[Task]


def openspec_root(repo: Path, layout: dict) -> Path | None:
    for spec in layout.get("spec", []):
        if spec.get("format") == "openspec" and spec.get("root"):
            return repo / spec["root"]
    return None


def open_changes(repo: Path, layout: dict) -> list[Change]:
    """Every change in flight (`changes/<id>/`, not `changes/archive/`), with its tasks."""
    root = openspec_root(repo, layout)
    if root is None or not (root / "changes").is_dir():
        return []
    marker = layout.get("artifacts", {}).get("marker", "Artifacts:")
    changes = []
    for folder in sorted(p for p in (root / "changes").iterdir() if p.is_dir()):
        if folder.name == "archive":
            continue
        if not ARTIFACT_SHAPE.match(folder.name):
            raise ConfigError(
                f"{folder.relative_to(repo)}: a change id is lowercase letters, digits, `-` and "
                "`_` (it becomes a ledger label and an IRI segment)"
            )
        title, artifacts = folder.name, []
        proposal = folder / "proposal.md"
        if proposal.is_file():
            for line in proposal.read_text(encoding="utf-8").splitlines():
                if line.startswith("# ") and title == folder.name:
                    title = line[2:].strip()
                text = line.strip().lstrip("-* ").strip()
                if text.startswith(marker):
                    artifacts += re.findall(r"`([^`]+)`", text[len(marker) :])
        # The requirements this change's delta adds or modifies, by name: what a task's
        # parenthesis may cite. A typo cites nothing, rather than the wrong requirement.
        named: dict[str, str] = {}
        for delta in sorted((folder / "specs").glob("*/spec.md")):
            capability, section = delta.parent.name, None
            for line in delta.read_text(encoding="utf-8").splitlines():
                m = DELTA_SECTION.match(line)
                if m:
                    section = m.group(1)
                    continue
                m = REQUIREMENT.match(line)
                if m and section in ("ADDED", "MODIFIED"):
                    named[m.group(1)] = requirement_iri(capability, m.group(1))
        tasks = []
        tasks_md = folder / "tasks.md"
        if tasks_md.is_file():
            for line in tasks_md.read_text(encoding="utf-8").splitlines():
                m = TASK_LINE.match(line)
                if not m:
                    continue
                text, cites = m.group(3), None
                c = CITES.match(text)
                if c:
                    text, cites = c.group(1), c.group(2)
                tasks.append(
                    Task(
                        change=folder.name,
                        number=m.group(2),
                        title=text,
                        done=m.group(1) != " ",
                        cites=cites,
                        requirement=named.get(cites) if cites else None,
                    )
                )
        changes.append(Change(folder.name, title, artifacts, tasks))
    return changes


# What `append` answers: `acme#3 <iri>` when it filed, `acme#3 <iri> existing <status>` when
# an item already carries the key (ikigai-ledger's keyed append).
APPENDED = re.compile(r"^(\S+#\d+) (\S+)(?: (existing) (\S+))?\s*$", re.MULTILINE)


def seed_request(change: Change, task: Task) -> tuple[str, str, str]:
    """(the append's arguments, its content, a one-line description) for one open task."""
    labels = ",".join([f"change:{change.id}", *(f"artifact:{a}" for a in change.artifacts)])
    about = " ".join([task.iri, *([task.requirement] if task.requirement else [])])
    words = [f"labels={labels}", f"key={task.iri}", f'about="{about}"']
    body = [
        f"Task {task.number} of the change `{change.id}` ({change.title}), "
        f"openspec/changes/{change.id}/tasks.md.",
    ]
    if task.requirement:
        body.append(f"It implements the requirement {task.cites!r} ({task.requirement}).")
    elif task.cites:
        body.append(
            f"It cites {task.cites!r}, which the change's delta neither adds nor modifies, so "
            "it is about the task alone."
        )
    if change.artifacts:
        body.append("Artifacts: " + ", ".join(f"`{a}`" for a in change.artifacts))
    content = f"{change.id} {task.number}: {task.title}\n\n" + "\n".join(body)
    return " ".join(words), content, f"{change.id} {task.number}: {task.title}"


@dataclass
class Seeded:
    """One open task's item, as `append` answered for it."""

    task: Task
    display: str  # `library#3`
    iri: str
    new: bool  # filed by this run, rather than already carrying the task's key

    @property
    def number(self) -> int:
        return int(self.display.rsplit("#", 1)[1])


def blocks(item: dict, iri: str) -> bool:
    """Does this item (its JSON face) already carry a `blocks` link to `iri`?"""
    return any(
        link.get("type") == "blocks" and (link.get("target") or {}).get("iri") == iri
        for link in item.get("links") or []
    )


def order_pairs(change: Change, seeded: dict[str, Seeded]) -> list[tuple[Task, Task]]:
    """Each open task of a change and the open task after it, in the order of tasks.md.

    A checked-off task is skipped, so the tasks either side of it are linked to each other:
    the order still holds across it. A task with no item (its append failed) breaks the chain
    there, and the next seed, which files it, links it in."""
    open_tasks = [t for t in change.tasks if not t.done]
    return [
        (a, b)
        for a, b in zip(open_tasks, open_tasks[1:], strict=False)
        if a.iri in seeded and b.iri in seeded
    ]


def cmd_seed(args, cfg: Config, make_ikigai) -> int:
    """File one ledger item per open task of every change in flight, keyed by the task's IRI,
    then link each task's item to the next one's with `blocks`.

    The order of an OpenSpec tasks.md IS a dependency (1.2 is written assuming 1.1 is done),
    and without it the ledger's `next` ranks unprioritized items newest first, so freshly
    seeded tasks would come out last-first. With the links, only the first open task of each
    change is ready; closing it makes the next one ready.

    Idempotent through the ledger itself: an append whose key an item already carries files
    nothing and answers `existing`, in the same store update that would have filed it, so two
    seeds at once cannot both file a task. A link is added only when it is missing (a link
    from an item filed by this run always is), so a rerun changes nothing. Reordering a
    tasks.md after seeding leaves the old links in place; `next` names any cycle that makes,
    with the `delete` that removes a link."""
    changes = open_changes(cfg.repo, cfg.layout)
    todo = [(c, t) for c in changes for t in c.tasks if not t.done]
    checked = sum(1 for c in changes for t in c.tasks if t.done)
    if not args.dry_run:
        need(cfg, "ledger", "target")
    if not todo:
        print(f"seed: no open tasks in {len(changes)} change(s) in flight; nothing to file")
        return 0
    if args.dry_run:
        for change, task in todo:
            _, _, what = seed_request(change, task)
            print(f"would file  {what}\n            key={task.iri}")
        planned = {t.iri: None for _, t in todo}
        pairs = [p for c in changes for p in order_pairs(c, planned)]
        for a, b in pairs:
            print(f"would link  {a.change} {a.number} blocks {b.number}")
        print(
            f"\nseed --dry-run: {len(todo)} open task(s) would be filed, in "
            f"{len(pairs)} order link(s); {checked} checked off"
        )
        return 0
    ikigai = make_ikigai(cfg.target)
    filed = existing = failed = 0
    seeded: dict[str, Seeded] = {}
    for change, task in todo:
        words, content, what = seed_request(change, task)
        answer = ikigai.run(f"sink {cfg.resource('append')} {words}", stdin=content)
        m = APPENDED.search(answer.out) if answer.ok else None
        if m is None:
            failed += 1
            print(f"failed      {what}: {answer.text() or f'exit {answer.code}'}", file=sys.stderr)
            continue
        seeded[task.iri] = Seeded(task, m.group(1), m.group(2), new=not m.group(3))
        if m.group(3):
            existing += 1
            print(f"existing    {m.group(1)} {what} ({m.group(4)})")
        else:
            filed += 1
            print(f"filed       {m.group(1)} {what}")
    linked = 0
    for change in changes:
        for a, b in order_pairs(change, seeded):
            first, then = seeded[a.iri], seeded[b.iri]
            what = (
                f"{first.display} blocks {then.display} ({a.change} {a.number} before {b.number})"
            )
            if not (first.new or then.new):
                # Both were there before this run: the link is too, unless an earlier seed
                # stopped between filing and linking. Ask rather than write, so a rerun
                # leaves every item's modified time alone.
                item, err = item_json(cfg, ikigai, first.number)
                if item is None:
                    failed += 1
                    print(
                        f"failed      {what}: could not read {first.display}: {err}",
                        file=sys.stderr,
                    )
                    continue
                if blocks(item, then.iri):
                    continue
            # The object goes in by pipe, where `link` takes it (`content`); an IRI rather than
            # `library#3`, since `#` starts a comment in the engine grammar.
            command = f"sink {cfg.resource('link')} item={first.iri} type=blocks"
            answer = ikigai.run(command, stdin=then.iri)
            if answer.ok:
                linked += 1
                print(f"ordered     {what}")
            else:
                failed += 1
                print(
                    f"failed      {what}: {answer.text() or f'exit {answer.code}'}", file=sys.stderr
                )
    print(
        f"\nseed: {filed} filed, {existing} already filed, {checked} checked off (not filed), "
        f"{linked} order link(s) added" + (f", {failed} FAILED" if failed else "")
    )
    return 1 if failed else 0


# --------------------------------------------------------------------------- saved scripts

# A saved query or script names its own ledger as `LEDGER` (`urn:iki:ledger:graph:LEDGER`,
# `urn:iki:ledger:LEDGER:next`): a valid IRI segment as written, and never a ledger name
# (those are lowercase), so the committed file is valid SPARQL or Turtle and `init` can
# publish it for whichever ledger .gonk/gonk.toml names.
LEDGER_TOKEN = "LEDGER"
SCRIPT_LANGUAGES = {".rq": "sparql", ".plan.ttl": "plan", ".scm": "lisp", ".lisp": "lisp"}


@dataclass
class Saved:
    path: Path
    stem: str
    language: str

    def published_name(self, ledger: str) -> str:
        """`urn:script:{ledger}-{stem}`: one gonk holds many repositories' scripts."""
        return f"{ledger}-{self.stem}"

    def text_for(self, ledger: str) -> str:
        return self.path.read_text(encoding="utf-8").replace(LEDGER_TOKEN, ledger)


def saved_scripts(repo: Path, layout: dict) -> tuple[list[Saved], list[str]]:
    """(every saved query and script, what is wrong with any file that is neither)."""
    found, bad = [], []
    for section in ("queries", "scripts"):
        root = layout.get(section, {}).get("root")
        if not root or not (repo / root).is_dir():
            continue
        for p in sorted((repo / root).iterdir()):
            if not p.is_file() or p.name == "README.md" or p.name.startswith("."):
                continue
            ext = next((e for e in SCRIPT_LANGUAGES if p.name.endswith(e)), None)
            if ext is None:
                bad.append(
                    f"{p.relative_to(repo)}: not a script this tool knows "
                    f"({', '.join(SCRIPT_LANGUAGES)})"
                )
                continue
            stem = p.name[: -len(ext)]
            if not ARTIFACT_SHAPE.match(stem):
                bad.append(f"{p.relative_to(repo)}: a script name is lowercase, digits, `-`, `_`")
                continue
            found.append(Saved(p, stem, SCRIPT_LANGUAGES[ext]))
    return found, bad


def publish_rows(cfg: Config, ikigai: Ikigai, saved: list[Saved], row) -> None:
    """Publish each saved query and script to gonk's `urn:script:` (ikigai-script)."""
    if not cfg.ledger:
        row(
            "missing",
            "scripts",
            "name the ledger first: the saved scripts are published per ledger",
        )
        return
    published, failed = [], []
    for s in saved:
        name = s.published_name(cfg.ledger)
        command = f"sink {PREFIX}script:{name} language={s.language}"
        answer = ikigai.run(command, stdin=s.text_for(cfg.ledger))
        if not answer.ok and "urn:cap:script:write" in answer.text():
            # A worker grant has no script write: publishing is the dispatcher's, and the
            # same refusal would come back for every file, so say it once and stop.
            row(
                "note",
                "scripts",
                f"this identity's grant has no script write, so the {len(saved)} saved here are "
                "not published by it: the dispatcher publishes these",
            )
            return
        (published if answer.ok else failed).append((name, answer))
    if published:
        names = ", ".join(f"urn:script:{n}" for n, _ in published)
        row("ok", "scripts", f"published {len(published)}: {names}")
    for name, answer in failed:
        row("failed", "scripts", f"urn:script:{name} was refused: {answer.text()}")


# --------------------------------------------------------------------------- ikigai


@dataclass
class Answer:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def text(self) -> str:
        return (self.out + self.err).strip()

    @property
    def conflict(self) -> bool:
        """Did gonk refuse this with a `Conflict` (see CONFLICT_EXIT)?"""
        return not self.ok and CONFLICT.search(self.err) is not None


class Ikigai:
    """Runs `ikigai` with this repository's mount. A test passes its own `run`."""

    @staticmethod
    def locate() -> tuple[str | None, str]:
        """Where `ikigai` is on PATH, and what it says its version is."""
        binary = shutil.which("ikigai")
        if not binary:
            return None, ""
        done = subprocess.run([binary, "--version"], capture_output=True, text=True)
        return binary, done.stdout.strip() or "ikigai"

    def __init__(self, target: Target, binary: str = "ikigai") -> None:
        self.target = target
        self.binary = binary

    def run(self, command: str, stdin: str | None = None) -> Answer:
        argv = [self.binary, *self.target.mount_args(), "-c", command]
        try:
            done = subprocess.run(
                argv,
                input=stdin if stdin is not None else "",
                capture_output=True,
                text=True,
                timeout=TIMEOUT_S,
            )
        except FileNotFoundError:
            return Answer(127, "", f"`{self.binary}` is not on PATH")
        except subprocess.TimeoutExpired:
            return Answer(124, "", f"no answer within {TIMEOUT_S}s from {self.target.describe()}")
        return Answer(done.returncode, done.stdout, without_cache_trailer(done.stderr))


# What `ikigai -c` writes to stderr after every answer: how the kernel's cache treated it
# (`[uncacheable]`, `[cached]`, `[2 cached · 1 computed]`). It is for a person at the REPL,
# and echoed here it read as part of what gonk said.
CACHE_TRAILER = re.compile(
    r"^\[(?:\d+ )?(?:cached|computed|uncacheable)(?: · \d+ (?:cached|computed|uncacheable))*\]$"
)


def without_cache_trailer(err: str) -> str:
    return "".join(
        ln for ln in err.splitlines(keepends=True) if not CACHE_TRAILER.match(ln.strip())
    )


LEDGERS_ROW = re.compile(r"^\s*(\S+)\s+(\d+) open\s+(\d+) total\b")


def parse_ledgers(text: str) -> dict[str, tuple[int, int]]:
    """`source urn:iki:ledger:ledgers` → {name: (open, total)}."""
    rows = {}
    for line in text.splitlines():
        m = LEDGERS_ROW.match(line)
        if m:
            rows[m.group(1)] = (int(m.group(2)), int(m.group(3)))
    return rows


def offered(answer: Answer) -> bool | None:
    """Whether a `describe` found an endpoint: True, False, or None when gonk did not answer.

    `describe` of a name the peer does not bind exits 0 with a placeholder whose title is
    `contract unavailable` and a note naming `no endpoint resolved`. A gonk without a model
    mount (cli 0.1.56) instead exits 1 with `no endpoint resolved` on stderr — that is still
    an answer: the name is absent. Only a real failure (connect refused, timeout, etc.)
    returns None."""
    text = answer.text()
    if "no endpoint resolved" in text or "contract unavailable" in text:
        return False
    if not answer.ok:
        return None
    return True


# --------------------------------------------------------------------------- claims


def iso_now() -> datetime:
    return datetime.now(UTC)


def parse_instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


CLAIMED = re.compile(
    r"(?:claimed by|renewed by|taken over from \S+ by) (\S+)(?: at epoch (\d+))?(?: until (\S+))?"
)


def parse_claimed(text: str) -> dict | None:
    """The holder, the claim's epoch and its lease's end, from the ledger's claim answer.

    Both shapes parse: `#1 claimed by w1 until <time>` (a ledger before the claim's fencing
    epoch, ledger #3205) and `#1 claimed by w1 at epoch 3 until <time>`. The epoch is None on
    the old shape, and the until is None for a claim with no lease."""
    m = CLAIMED.search(text)
    if not m:
        return None
    return {
        "holder": m.group(1),
        "epoch": int(m.group(2)) if m.group(2) else None,
        "until": m.group(3),
    }


def claim_epoch(item: dict | None) -> int | None:
    """`claim.epoch` of an item's JSON face, or None (no claim, or a ledger with no epoch)."""
    epoch = ((item or {}).get("claim") or {}).get("epoch")
    return epoch if type(epoch) is int else None


def epoch_word(held: dict | None, number: int) -> str:
    """` epoch=N` when this tree holds item `number` at a known epoch, else nothing.

    The epoch is the claim's fencing token: every grant of a claim (a take or a takeover, not a
    renewal) raises it, and a write that presents an older one is refused as a Conflict and
    writes nothing. A ledger with no epoch never gave one, so nothing is presented to it."""
    if held and held.get("item") == number and isinstance(held.get("epoch"), int):
        return f" epoch={held['epoch']}"
    return ""


def read_claim(cfg: Config) -> dict | None:
    table = read_toml(cfg.claim_file)
    return table or None


GH_REFERENCE = re.compile(r"gh:[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+#[1-9][0-9]*\Z")


def item_reference(value: str) -> int | str:
    """Keep numeric arguments numeric; admit only a single, safe PR alias word."""
    try:
        return int(value)
    except ValueError:
        if GH_REFERENCE.fullmatch(value):
            return value
        raise argparse.ArgumentTypeError(
            "expected an item number or gh:owner/repo#number"
        ) from None


def gh_alias_resource(value: str) -> str:
    return f"{PREFIX}iki:alias:scheme:gh:value:{quote(value, safe='')}"


def resolve_item(cfg: Config, ikigai: Ikigai, reference: int | str) -> int:
    if isinstance(reference, int):
        return reference
    # Read through this ledger's item endpoint: a foreign or unreadable alias must fail,
    # rather than resolving globally and accidentally addressing the same number here.
    encoded = "gh:" + quote(reference[3:], safe="")
    item, err = item_json(cfg, ikigai, encoded)
    number = (item or {}).get("number")
    if err or type(number) is not int or number <= 0:
        raise ConfigError(f"could not resolve {reference}: {err or 'item has no valid number'}")
    return number


def item_json(cfg: Config, ikigai: Ikigai, number: int | str) -> tuple[dict | None, str | None]:
    answer = ikigai.run(f"source {cfg.resource(f'item:{number}')} as=application/json")
    if not answer.ok:
        return None, answer.text() or f"exit {answer.code}"
    try:
        return json.loads(answer.out)["item"], None
    except (ValueError, KeyError) as e:
        return None, f"the item's JSON face did not parse: {e}"


def check_claim(cfg: Config, ikigai: Ikigai, now: datetime | None = None) -> tuple[bool, str]:
    """Does this working tree hold a live claim, according to gonk? (allowed, why)."""
    claim = read_claim(cfg)
    if claim is None:
        return False, (
            "this working tree holds no claim. Claim the item first: "
            "`python3 tools/gonk.py claim <number>` (or `just claim <number>`)"
        )
    if claim.get("ledger") != cfg.ledger:
        return False, (
            f"the claim in .gonk/state/claim.toml is on ledger `{claim.get('ledger')}`, and "
            f"this repository's ledger is `{cfg.ledger}`: release it and claim again"
        )
    number = claim.get("item")
    if not isinstance(number, int):
        return False, f"{cfg.claim_file} names no item number: release and claim again"
    item, err = item_json(cfg, ikigai, number)
    if item is None:
        return False, f"could not read item {number} from gonk to check the claim: {err}"
    held = (item.get("claim") or {}).get("holder")
    if held != claim.get("holder"):
        who = f"by `{held}`" if held else "by nobody"
        return False, (
            f"item {item.get('display', number)} is held {who}, not `{claim.get('holder')}`: "
            "the claim was released or taken over. Stop writing; claim another item"
        )
    epoch = claim_epoch(item)
    mine = claim.get("epoch")
    if epoch is not None and isinstance(mine, int) and epoch != mine:
        return False, (
            f"item {item.get('display', number)} is at epoch {epoch}, and this tree's claim was "
            f"granted at epoch {mine}: the claim was taken again since. Stop writing; claim "
            "another item"
        )
    if item.get("status") != "open":
        return False, f"item {item.get('display', number)} is {item.get('status')}"
    expires = (item.get("claim") or {}).get("expires")
    if expires and parse_instant(expires) <= (now or iso_now()):
        return False, (
            f"the lease on item {item.get('display', number)} ran out at {expires}. It is not "
            "free (nobody else may take it without a takeover), but renew before writing: "
            f"`python3 tools/gonk.py claim {number}`"
        )
    until = f" until {expires}" if expires else " (no lease)"
    at = f" at epoch {epoch}" if epoch is not None else ""
    return True, f"item {item.get('display', number)} is held by `{held}`{at}{until}"


# --------------------------------------------------------------------------- commands


def need(cfg: Config, *what: str) -> None:
    missing = []
    if "ledger" in what and not cfg.ledger:
        missing.append(
            "no ledger is named in .gonk/gonk.toml: `python3 tools/gonk.py init --ledger <name>`"
        )
    if "target" in what and cfg.target is None:
        missing.append(
            "this working tree does not say how to reach gonk (.gonk/local.toml): "
            "`python3 tools/gonk.py init --socket <path>` or "
            "`init --quic quic://host:port --cert-dir <bundle>`"
        )
    if "holder" in what and not cfg.holder:
        missing.append(
            "this working tree has no holder name (.gonk/local.toml): "
            "`python3 tools/gonk.py init --holder <name>`"
        )
    if missing:
        raise ConfigError("\n".join(missing))


# The ikigai-gonk revision that first serves a deployment's own pages (`gonk.face`,
# ikigai-gonk PR 295, ledger item 3199). faces/README.md says what a face may do.
FACES_GONK_REVISION = "e08ac9f"


def face_line(repo: Path, name: str) -> str:
    """The `gonk.face` line for gonk's config.toml serving faces/<name> of this repository."""
    root = repo / "faces"
    known = (
        sorted(d.name for d in root.iterdir() if (d / "index.html").is_file())
        if root.is_dir()
        else []
    )
    if name not in known:
        raise ConfigError(
            f"no face {name!r} in {root}: this repository has {', '.join(known) or 'none'}"
        )
    return f'gonk.face = "{name} {(root / name).resolve()}"'


def cmd_init(args, cfg: Config, make_ikigai) -> int:
    repo = cfg.repo
    if getattr(args, "face", None):
        print(
            f"add to gonk's config.toml (ikigai-gonk {FACES_GONK_REVISION} or later), "
            "then restart gonk:"
        )
        print(f"  {face_line(repo, args.face)}")
    # 1. Write what the flags say, before anything is checked, so a re-run converges.
    if args.ledger is not None:
        problem = ledger_problem(args.ledger)
        if problem:
            raise ConfigError(problem)
        set_key(cfg.gonk_toml, GONK_TOML_HEADER, "ledger", args.ledger)
        cfg.ledger = args.ledger
    local = read_toml(cfg.local_toml)
    if args.socket and args.quic:
        raise ConfigError("--socket and --quic name two ways to reach one gonk: pick one")
    if args.cert_dir and not args.quic:
        raise ConfigError("--cert-dir is the QUIC client bundle, and means nothing without --quic")
    if args.socket:
        local = {"transport": "socket", "socket": expand(args.socket, Path.cwd())}
        local |= {"holder": cfg.holder} if cfg.holder else {}
    if args.quic:
        if not args.cert_dir:
            raise ConfigError(
                "--quic needs --cert-dir: the directory holding this machine's client "
                "certificate (`ikigai cert generate --dir <dir>`)"
            )
        if not args.quic.startswith("quic://"):
            raise ConfigError(f"--quic {args.quic!r} is not a quic://host:port URL")
        local = {
            "transport": "quic",
            "quic": args.quic,
            "cert_dir": expand(args.cert_dir, Path.cwd()),
        }
        local |= {"holder": cfg.holder} if cfg.holder else {}
    if args.holder is not None:
        problem = holder_problem(args.holder)
        if problem:
            raise ConfigError(problem)
        local["holder"] = args.holder
    if args.socket or args.quic or args.holder is not None:
        write_toml(cfg.local_toml, LOCAL_TOML_HEADER, local)
        cfg = load(repo)

    rows: list[tuple[str, str, str]] = []  # (status, what, detail)

    def row(status: str, what: str, detail: str) -> None:
        rows.append((status, what, detail))

    ok, bad = layout_problems(repo, cfg.layout)
    for line in bad:
        row("missing", "layout", line)
    if ok and not bad:
        row("ok", "layout", "; ".join(ok))
    for line in artifact_problems(repo, cfg.layout):
        row("missing", "artifacts", line)
    saved, unknown = saved_scripts(repo, cfg.layout)
    for line in unknown:
        row("missing", "scripts", line)
    # The harness questions are asked by `gonk.py harness` through the store, never published:
    # gonk runs every script under a ceiling of ledger reads (its README, "The ceiling"), and
    # they read `urn:iki:harness:graph:<ledger>`, so a published one could only be refused, and
    # offering a tool that can only refuse is what the manifold must not do.
    questions = [s for s in saved if s.stem.startswith(HARNESS_PREFIX)]
    saved = [s for s in saved if not s.stem.startswith(HARNESS_PREFIX)]
    if questions:
        row(
            "note",
            "harness",
            f"{len(questions)} harness question(s) in .gonk/queries/ are asked by "
            "`python3 tools/gonk.py harness` through gonk's store, not published: gonk runs a "
            "script under a ceiling of ledger reads, and they read the harness graph",
        )
    tasks = [t for c in open_changes(repo, cfg.layout) for t in c.tasks if not t.done]
    if tasks:
        changes = len({t.change for t in tasks})
        row(
            "note",
            "openspec",
            f"{len(tasks)} open task(s) in {changes} change(s) in flight: "
            "`python3 tools/gonk.py seed` files them as ledger items (again is a no-op)",
        )

    process = read_process(repo)
    process_rows(cfg, process, row)

    binary, version = make_ikigai.locate()
    if binary:
        row("ok", "ikigai", f"{version} at {binary}")
    else:
        row(
            "missing",
            "ikigai",
            "`ikigai` is not on PATH: `cargo install --locked ikigai-cli --features quic`",
        )

    if cfg.ledger:
        row("ok", "ledger", f"`{cfg.ledger}` (.gonk/gonk.toml)")
    else:
        row(
            "missing",
            "ledger",
            "name the ledger this repository's work lives in: `init --ledger <name>`",
        )

    if cfg.holder:
        row("ok", "holder", f"`{cfg.holder}` (.gonk/local.toml, this working tree only)")
    else:
        row(
            "missing",
            "holder",
            "name the holder this working tree claims under, one per agent: `init --holder <name>`",
        )

    if cfg.target is None:
        row(
            "missing",
            "gonk",
            "say how this machine reaches gonk: `init --socket ~/.ikigai/gonk.sock` (gonk's "
            "default on this machine) or `init --quic quic://<host>:1062 --cert-dir <bundle>`",
        )
    else:
        identity_rows(cfg, row)
    if cfg.target is not None and binary:
        if cfg.target.socket and not Path(cfg.target.socket).exists():
            row("missing", "gonk", f"no socket at {cfg.target.socket}: is gonk running there?")
        else:
            ikigai = make_ikigai(cfg.target)
            answer = ikigai.run(f"source {PREFIX}iki:ledger:ledgers")
            if not answer.ok:
                row("missing", "gonk", f"{cfg.target.describe()} did not answer: {answer.text()}")
            else:
                ledgers = parse_ledgers(answer.out)
                row("ok", "gonk", f"{cfg.target.describe()} answers")
                if cfg.ledger in ledgers:
                    open_, total = ledgers[cfg.ledger]
                    if cfg.enrollment:
                        cfg.enrollment = []
                        row("ok", "enrolled", "gonk reads this identity: nothing to enroll")
                    row("ok", "items", f"`{cfg.ledger}` holds {total} item(s), {open_} open")
                elif cfg.ledger:
                    row(
                        "note",
                        "items",
                        f"`{cfg.ledger}` holds nothing yet, or this identity may not read it. A "
                        "ledger has no create: it exists once something is filed in it "
                        '(`python3 tools/gonk.py file "<title>"`)',
                    )
                for what, name, about, meanwhile in OPTIONAL_FAMILIES:
                    found = offered(ikigai.run(f"describe {PREFIX}{name[4:]}"))
                    if found:
                        row("ok", what, f"gonk offers `{name}`: {about}")
                        if what == "scripts" and saved:
                            publish_rows(cfg, ikigai, saved, row)
                    elif found is False:
                        ready = (
                            f"; {len(saved)} saved here are ready but unpublished"
                            if what == "scripts" and saved
                            else ""
                        )
                        row(
                            "absent",
                            what,
                            f"gonk does not offer `{name}` yet, so {meanwhile}{ready}; "
                            "nothing to do until it does",
                        )
                    else:
                        row("unknown", what, f"could not ask gonk about `{name}`")
                if process and "review" in process.get("checks", []):
                    review_rows(cfg, process, ikigai, row)

    width = max(len(w) for _, w, _ in rows)
    print(f"gonk init: {repo}")
    for status, what, detail in rows:
        print(f"  {status:<8} {what:<{width}}  {detail}")
    if cfg.enrollment:
        print("\nthis machine's QUIC identity, for the gonk operator to enroll (once):")
        for line in cfg.enrollment:
            print(f"  {line}")
    if cfg.target is not None:
        print("\nagents over MCP (configure the agent with this command):")
        print(f"  {cfg.target.mcp_command()}")
    missing = sum(1 for status, _, _ in rows if status == "missing")
    print(f"\n{missing} thing(s) missing." if missing else "\nready.")
    return 1 if missing else 0


def identity_rows(cfg: Config, row) -> None:
    """Who gonk will say is asking, and what the operator must do for a QUIC identity."""
    target = cfg.target
    if target.socket:
        row(
            "ok",
            "identity",
            "the socket's owner: every request over it is `owner`, so the log cannot tell "
            "this tree from any other process of yours. A machine that must be named uses QUIC",
        )
        return
    certs = Path(target.cert_dir)
    crt, server = certs / "client.crt", certs / "server.crt"
    if not crt.is_file():
        row(
            "missing",
            "identity",
            f"no client.crt in {certs}: make this machine's own identity there with "
            f"`ikigai cert generate --dir {certs}` (its private key never leaves this machine), "
            "then run init again for the lines the gonk operator needs",
        )
        return
    fingerprint = cert_fingerprint(crt.read_text(encoding="utf-8"))
    row("ok", "identity", f"{client_iri(fingerprint)} (from {crt})")
    row(
        "ok",
        "alias",
        f"older records name it {legacy_client_iri(fingerprint)}: gonk reads that spelling as "
        "this machine too, and never mints it again",
    )
    cfg.enrollment = enrollment_lines(fingerprint, cfg.holder or "<name>", cfg.ledger or "<ledger>")
    if not server.is_file():
        row(
            "missing",
            "server",
            f"no server.crt in {certs}: copy the one from the bundle `ikigai-gonk client add` "
            "wrote on the gonk machine, so this machine can pin the server",
        )


def git_out(repo: Path, *argv: str) -> str | None:
    """A git command's output in `repo`, or None when it fails (not a working tree, no git)."""
    try:
        done = subprocess.run(["git", *argv], cwd=repo, capture_output=True, text=True)
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def hook_settings_on(repo: Path) -> bool:
    """Is the Claude Code claim hook merged into this working tree's settings?"""
    settings = [repo / ".claude" / n for n in ("settings.json", "settings.local.json")]
    return any(s.is_file() and "require-claim.py" in s.read_text("utf-8") for s in settings)


def post_commit_installed(repo: Path) -> bool:
    """Does this working tree's git point `core.hooksPath` at hooks/git?"""
    return git_out(repo, "config", "--get", "core.hooksPath") == "hooks/git"


def worker_configured(repo: Path) -> bool:
    """Is this machine configured to run a worker: its one loop (.gonk/worker.toml), or a loop
    per agent (.gonk/worker-<agent>.toml, from `tools/worker.py init-agents`)?"""
    gonk_dir = repo / ".gonk"
    return (gonk_dir / "worker.toml").is_file() or any(
        p.is_file() for p in gonk_dir.glob("worker-*.toml")
    )


def process_rows(cfg: Config, process: dict | None, row) -> None:
    """The process this repository works by, and what its profiles need that `init` can see
    without asking gonk."""
    repo = cfg.repo
    if process is None:
        row(
            "note",
            "process",
            "no .gonk/process.toml, so this repository names no process; one generated by "
            "ikigai-gonk-starter's `tools/new.py --process <names>` has one",
        )
        return
    names = process.get("process", [])
    row("ok", "process", f"{', '.join(names) or '(none)'} (.gonk/process.toml)")
    for name in names:
        about = process.get("profile", {}).get(name, {})
        row("note", name, about.get("summary", "a profile this tool has no summary of"))
        for role in about.get("roles", []):
            row("note", "role", role)
    hooks = process.get("hooks", [])
    if "claude:require-claim" in hooks:
        on = hook_settings_on(repo)
        row(
            "ok" if on else "note",
            "hook",
            "the Claude Code claim hook is on (.claude/settings*.json)"
            if on
            else "the Claude Code claim hook is optional and off: merge "
            "hooks/claude/settings.sample.json into .claude/settings.json to turn it on",
        )
    if "git:post-commit" in hooks:
        hook = repo / "hooks" / "git" / "post-commit"
        if not hook.is_file():
            row("missing", "hook", "hooks/git/post-commit is not in this repository")
        elif git_out(repo, "rev-parse", "--git-dir") is None:
            row("missing", "hook", "not a git working tree yet: `git init`, then `just hooks`")
        elif not post_commit_installed(repo):
            row(
                "missing",
                "hook",
                "the post-commit review hook is not installed: "
                "`git config core.hooksPath hooks/git` (or `just hooks`)",
            )
        else:
            row("ok", "hook", "post-commit asks gonk to review each commit (core.hooksPath)")
    if "git:commit-msg" in hooks:
        if not (repo / "hooks" / "git" / "commit-msg").is_file():
            row("missing", "hook", "hooks/git/commit-msg is not in this repository")
        elif git_out(repo, "rev-parse", "--git-dir") is None or not post_commit_installed(repo):
            row(
                "note",
                "hook",
                "the commit-msg hook that refuses a bare #N is off: "
                "`git config core.hooksPath hooks/git` turns it on",
            )
        else:
            row("ok", "hook", "commit-msg refuses a bare #N (core.hooksPath)")
    checks = process.get("checks", [])
    if "worker-config" in checks:
        if worker_configured(repo):
            row(
                "ok",
                "worker",
                ".gonk/worker.toml (or a worker-<agent>.toml per agent) configures this "
                "machine's worker loop",
            )
        else:
            row(
                "note",
                "worker",
                "no .gonk/worker.toml, so this machine runs no worker: a worker machine copies "
                "worker/worker.sample.toml there (`python3 tools/worker.py plan` checks it)",
            )
    if "review" in checks:
        if cfg.target is not None and cfg.target.quic:
            row(
                "absent",
                "review",
                "this tree reaches gonk over QUIC, and a review request is dropped into a queue "
                "on gonk's own machine, which no network door reaches: commits here queue "
                "nothing (the hook says so and the commit goes ahead)",
            )
        elif shutil.which("ikigai-gonk") is None:
            row(
                "missing",
                "review",
                "`ikigai-gonk` is not on PATH: the post-commit hook drops each request with it",
            )


def review_rows(cfg: Config, process: dict, ikigai: Ikigai, row) -> None:
    """What review on every commit needs from gonk, asked of gonk: this repository as a browse
    root, a model behind it, and a review queue that is armed."""
    root = review_root(cfg.repo, process)
    served = offered(ikigai.run(f"describe {PREFIX}repo:{root}:tree"))
    if not served:
        row(
            "missing",
            "review",
            f"gonk serves no browse root named `{root}`: its operator adds "
            f'`gonk.browse.root = "{root}=<path to this repository on gonk\'s machine>"`, or '
            "name gonk's root for it in .gonk/process.toml's `[review] root`",
        )
        return
    row("ok", "review", f"gonk serves this repository as the browse root `{root}`")
    if offered(ikigai.run(f"describe {PREFIX}repo:{root}:review:AGENTS.md")):
        row("ok", "model", f"gonk binds review for `{root}`, so a model is mounted")
    else:
        row(
            "missing",
            "model",
            "gonk binds no review pass: it reviews through a model peer, mounted with `gonk.mount`",
        )
    depth = ikigai.run(f"source {PREFIX}iki:gonk:review:depth as=application/json")
    try:
        state = json.loads(depth.out) if depth.ok else None
    except ValueError:
        state = None
    if not isinstance(state, dict):
        row("unknown", "queue", f"could not read gonk's review queue: {depth.text()}")
    elif not state.get("configured"):
        row("missing", "queue", 'gonk has no review queue: `gonk.review.space = "reviews"`')
    elif not state.get("armed"):
        row(
            "missing",
            "queue",
            "gonk's review queue is not armed, so a request waits for a person to run it: "
            "`gonk.review.grant` and `gonk.review.arm = true`",
        )
    else:
        row("ok", "queue", state.get("sentence") or "gonk's review queue is armed")


# (row, the family's resource, what it offers, what holds until gonk offers it). The last is
# a clause of its own per family, since one template over both read "drafting a query from a
# sentence stay files".
OPTIONAL_FAMILIES = [
    (
        "scripts",
        "urn:script:catalog",
        "saved queries and workflow scripts (ikigai-script)",
        "saved queries and workflow scripts (ikigai-script) stay files in this repository",
    ),
    (
        "nl",
        "urn:nl:sparql",
        "drafting a query from a sentence (ikigai-nl)",
        "a query is written by hand rather than drafted from a sentence (ikigai-nl)",
    ),
]

GONK_TOML_HEADER = """\
# Which ledger this repository's work lives in. Committed: every clone files and claims
# in the same ledger. How a machine reaches gonk is NOT here; see .gonk/local.toml.
# Written by `python3 tools/gonk.py init --ledger <name>`."""

LOCAL_TOML_HEADER = """\
# How THIS working tree reaches gonk, and the holder name it claims under. Git-ignored:
# a socket path and a certificate directory are this machine's, and a holder is one agent's.
# Written by `python3 tools/gonk.py init`; re-run it to change any of it."""


def set_key(path: Path, header: str, key: str, value: str) -> None:
    """Set one `key = "value"` line in a small TOML file, keeping its comments."""
    text = path.read_text(encoding="utf-8") if path.exists() else header + "\n"
    line = f"{key} = {toml_string(value)}"
    pattern = re.compile(rf"^#?\s*{re.escape(key)}\s*=.*$", re.MULTILINE)
    text = (
        pattern.sub(line, text, count=1)
        if pattern.search(text)
        else text.rstrip("\n") + f"\n{line}\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def show(answer: Answer) -> int:
    sys.stdout.write(answer.out)
    sys.stderr.write(answer.err)
    if answer.ok:
        return 0
    return CONFLICT_EXIT if answer.conflict else 1


def comment_key(cfg: Config, number: int, what: str, note: str) -> str:
    """The key of a comment this tool posts, so that a retry posts it once: the ledger writes
    nothing for a key it already holds and answers `existing` (`comment key=`, ikigai-ledger
    0.7.0, ledger item 1178). The same hand-back of the same item is the same key; another
    note is another. A key is letters, digits and `-._~:`, so it is the digest form the
    ledger's README gives for anything else (`{prefix}sha256:{hex}`)."""
    text = "\n".join([cfg.ledger or "", str(number), cfg.holder or "", what, note])
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"gonk-starter:{what}:sha256:{digest}"


def release_claim(ikigai: Ikigai, cfg: Config, number: int, held: dict | None) -> Answer:
    """Release item `number`, as a compare-and-set on this tree's holder when this tree holds
    it: `from=` releases only while that holder still holds the claim, and otherwise is a
    `Conflict` that releases nothing (ikigai-ledger 0.7.0, ledger item 1178). Without it, a
    release after a takeover drops the new holder's claim. An item this tree does not hold is
    released without `from=`, which for someone else's claim is the dispatcher's override."""
    command = f"delete {cfg.resource('claim')} item={number}"
    if held and held.get("item") == number and held.get("holder"):
        command += f" from={held['holder']}" + epoch_word(held, number)
    return ikigai.run(command, stdin="")


def claim_gone(cfg: Config, number: int) -> None:
    """gonk said this tree's claim on `number` changed hands: the record of it is wrong, so it
    goes, and the rule says what to do (AGENTS.md, "If your claim is gone, stop")."""
    held = read_claim(cfg)
    if held and held.get("item") == number:
        cfg.claim_file.unlink(missing_ok=True)
    print(
        f"gonk.py: this working tree no longer holds item {number}: stop writing, put what you "
        "have on a branch, say where in a comment, and claim something else",
        file=sys.stderr,
    )


DELIVERABLES_HEADING = re.compile(r"^\s{0,3}##\s+Deliverables\b", re.IGNORECASE | re.MULTILINE)
DELIVERABLES_HINT = (
    "gonk.py: hint: the body has no `## Deliverables` heading. A numbered list under one "
    "(each step, deliverable and test) is what a worker answers row by row in its pull "
    "request's Deliverables table; filed as it is."
)


def cmd_file(args, cfg: Config, make_ikigai) -> int:
    need(cfg, "ledger", "target")
    words = []
    if args.priority is not None:
        words.append(f"priority={int(args.priority)}")
    if args.labels:
        if not re.fullmatch(r"[A-Za-z0-9._,:-]+", args.labels):
            raise ConfigError("--labels is a comma-separated list of label words, no spaces")
        words.append(f"labels={args.labels}")
    if args.key:
        if not re.fullmatch(r"\S+", args.key) or "#" in args.key:
            raise ConfigError("--key is one word, with no `#` (the grammar's comment)")
        words.append(f"key={args.key}")
    body = args.title.strip() + (f"\n\n{args.body.strip()}" if args.body else "")
    if not DELIVERABLES_HEADING.search(args.body or ""):
        print(DELIVERABLES_HINT, file=sys.stderr)
    command = " ".join(["sink", cfg.resource("append"), *words])
    return show(make_ikigai(cfg.target).run(command, stdin=body))


def cmd_next(args, cfg: Config, make_ikigai) -> int:
    need(cfg, "ledger", "target")
    return show(make_ikigai(cfg.target).run(f"source {cfg.resource('next')}"))


def cmd_claim(args, cfg: Config, make_ikigai) -> int:
    need(cfg, "ledger", "target", "holder")
    if not LEASE_SHAPE.match(args.lease):
        raise ConfigError(
            f"--lease {args.lease!r}: `30m`, `2h`, `1d` or an xsd:duration like `PT30M`"
        )
    held = read_claim(cfg)
    if held and held.get("item") != args.item:
        raise refuse(
            "one-claim-per-tree",
            cfg.repo,
            f"this working tree already holds item {held.get('item')} on `{held.get('ledger')}`: "
            "one item per working tree. Release or close it first",
            args,
        )
    if args.renew and args.takeover_from:
        raise ConfigError("--renew renews this tree's own claim; it cannot take one over")
    # Claiming the item this tree holds is a renewal, and `renew=true` makes it one that never
    # takes: a plain claim by the same holder takes a FREE item, so a renewal after a release
    # (or a takeover and a release) would silently take the item back (ikigai-ledger 0.7.0).
    renew = args.renew or (
        not args.takeover_from
        and held is not None
        and held.get("item") == args.item
        and held.get("holder") == cfg.holder
    )
    words = ["sink", cfg.resource("claim"), f"item={args.item}", f"lease={args.lease}"]
    if renew:
        words.append("renew=true")
        # A renewal presents the epoch its claim was granted at, so one after a takeover is
        # refused even when the new holder has this tree's name.
        words += epoch_word(held, args.item).split()
    if args.takeover_from:
        problem = holder_problem(args.takeover_from)
        if problem:
            raise ConfigError(problem)
        words += ["takeover=true", f"from={args.takeover_from}"]
    answer = make_ikigai(cfg.target).run(" ".join(words), stdin=cfg.holder)
    code = show(answer)
    if not answer.ok:
        fire_claim_refusal(cfg, answer.text(), bool(args.takeover_from), args)
        if renew and answer.conflict:
            claim_gone(cfg, args.item)
    if answer.ok:
        claimed = parse_claimed(answer.out) or {}
        state = {"ledger": cfg.ledger, "item": args.item, "holder": cfg.holder}
        epoch = claimed.get("epoch")
        if epoch is None and renew and held and isinstance(held.get("epoch"), int):
            epoch = held["epoch"]  # a renewal keeps the epoch its claim was granted at
        if epoch is not None:
            state["epoch"] = epoch
            print(f"gonk.py: item {args.item} is held at epoch {epoch}")
        if claimed.get("until"):
            state["expires"] = claimed["until"]
        cfg.claim_file.parent.mkdir(parents=True, exist_ok=True)
        cfg.claim_file.write_text(
            "\n".join(
                [
                    "# The claim this working tree holds. Written by `tools/gonk.py claim`;",
                    "# gonk is the truth, and `status` and the optional hook ask it.",
                    *(
                        f"{k} = {v if isinstance(v, int) else toml_string(v)}"
                        for k, v in state.items()
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    return code


def fire_claim_refusal(cfg: Config, text: str, takeover: bool, args) -> None:
    """Record the ledger's refusal of a claim, which gonk.py relays, as the sensor it is. The
    ledger enforces these rules and says which by its wording (ikigai-ledger, `claim`), so the
    wording is matched here; tests/test_integration.py holds it to a real gonk's."""
    if takeover:
        refused = (
            "only an expired lease can be taken over",
            "which never expires",
            "a takeover is a compare-and-set",
            "nothing to take over",
        )
        control = sensor("takeover-refused") if any(w in text for w in refused) else None
    elif "already claimed by" in text:
        control = sensor("claim-held-by-another")
    elif "an expired lease is never silently free" in text or "takeover=true from=" in text:
        control = sensor("claim-lease-expired")
    else:
        control = None  # gonk did not answer, or refused for another reason: no rule here
    if control:
        fire(control, "refusal", cfg.repo, command=command_line(args))


def sensor(control: str) -> str:
    """Names the sensor whose firing is recorded a few lines later; answers the id unchanged
    (`harness.sensor`), so `tools/harness.py check` can read the literal."""
    return control


def cmd_release(args, cfg: Config, make_ikigai) -> int:
    need(cfg, "ledger", "target")
    held = read_claim(cfg)
    number = args.item if args.item is not None else (held or {}).get("item")
    if number is None:
        raise ConfigError("this working tree holds no claim; name the item to release")
    ikigai = make_ikigai(cfg.target)
    if args.note and args.note.strip():
        # The note is a comment of its own, posted first, as `report` posts its evidence: the
        # cli gives a batch's stdin only to a content-less SINK, never to a DELETE, so a note
        # piped to the release never reached the item (ledger item 1229).
        key = comment_key(cfg, number, "release", args.note)
        epoch = epoch_word(held, number)
        posted = ikigai.run(
            f"sink {cfg.resource('comment')} item={number} key={key}{epoch}", stdin=args.note
        )
        if posted.conflict and epoch:
            claim_gone(cfg, number)
        if not posted.ok:
            return show(posted)
    answer = release_claim(ikigai, cfg, number, held)
    code = show(answer)
    if answer.ok and held and held.get("item") == number:
        cfg.claim_file.unlink(missing_ok=True)
    elif answer.conflict and held and held.get("item") == number:
        claim_gone(cfg, number)
    return code


def evidence_note(args, cfg: Config) -> str:
    # Reports propose one URL; closes accept the ledger's repeatable absolute IRIs.
    closing = isinstance(args.evidence, list)
    evidence = args.evidence if closing else [args.evidence]
    shape = EVIDENCE_IRI_SHAPE if closing else EVIDENCE_SHAPE
    if not evidence or any(not value or not shape.fullmatch(value) for value in evidence):
        requirement = "--evidence is an absolute IRI" if closing else "--evidence is a URL"
        raise refuse(
            "evidence-required",
            cfg.repo,
            requirement + " (the pull request, or the reproduction that shows it is not a "
            "defect): evidence must be something a reader can check",
            args,
        )
    return "\n".join(f"Evidence: {value}" for value in evidence) + (
        f"\n\n{args.note.strip()}" if args.note else ""
    )


def socket_author(cfg: Config) -> str:
    """` author=<holder>` when this tree reaches gonk over the owner's socket, else nothing.

    Over the socket the door names nobody, so a report or close is stored unattributed and a
    reader cannot tell one working tree's hand-back from another's. The holder fills that gap
    as a free-text author: a label for readers, not an identity, since anyone who can open
    the socket can write any free text. Over QUIC the door stamps the machine's principal,
    which is the identity, and a free-text author would only replace it with a weaker one,
    so nothing is added there.
    """
    if cfg.holder and cfg.target and cfg.target.socket:
        return f" author={cfg.holder}"
    return ""


def comment_flag(
    ikigai: Ikigai,
    cfg: Config,
    number: int,
    note: str,
    flag: str,
    author: str = "",
    key=None,
    epoch: str = "",
) -> Answer:
    """Post `note` with `flag=true` (and `author`, as `socket_author` gives it, and `key`, as
    `comment_key` gives it).

    The flag is a hand-back's state (`handback`, `rejects`: ikigai-ledger 0.8.0, ledger item
    1199). A ledger older than that does not know the argument and ignores it — the comment is
    written either way — so the `Evidence:` prefix stays in the note for the ledgers (and the
    readers) that have no such state.
    """
    keyed = f" key={key}" if key else ""
    return ikigai.run(
        f"sink {cfg.resource('comment')} item={number} {flag}=true{author}{keyed}{epoch}",
        stdin=note,
    )


def cmd_report(args, cfg: Config, make_ikigai) -> int:
    """The worker's end of an item: the evidence as a comment, then the claim handed back.

    The comment is marked `handback=true`, so the ledger knows the item waits for its
    dispatcher and `next` stops offering it to the next worker (ikigai-ledger 0.8.0, ledger
    item 1199). Closing is the dispatcher's, after checking that evidence.

    The comment is keyed (`comment_key`), so a report run again after an answer that never
    came (the 30-second timeout) posts its evidence once. The release is a compare-and-set
    on this tree's holder (`release_claim`), so it never drops a claim someone took over.
    """
    need(cfg, "ledger", "target")
    note = evidence_note(args, cfg)
    ikigai = make_ikigai(cfg.target)
    key = comment_key(cfg, args.item, "report", note)
    held = read_claim(cfg)
    epoch = epoch_word(held, args.item)
    if epoch:
        print(f"gonk.py: reporting item {args.item} at epoch {held['epoch']}")
    answer = comment_flag(ikigai, cfg, args.item, note, "handback", socket_author(cfg), key, epoch)
    code = show(answer)
    if not answer.ok:
        if answer.conflict and epoch:
            claim_gone(cfg, args.item)
        return code
    if held and held.get("item") == args.item:
        released = release_claim(ikigai, cfg, args.item, held)
        code = show(released)
        if code == 0:
            cfg.claim_file.unlink(missing_ok=True)
        elif released.conflict:
            claim_gone(cfg, args.item)
    return code


# The dispatch note `reject --redispatch` writes when it is given no `--dispatch-note`.
REDISPATCH_NOTE = (
    "Sent back: do the fixes the reject note above asks for, on the same pull request's "
    "branch, then hand back."
)


def cmd_reject(args, cfg: Config, make_ikigai) -> int:
    """The dispatcher's rejection of a hand-back: the evidence did not hold, so the item is
    ready again. `rejects=true` clears the ledger's awaiting state (0.8.0, ledger item 1199),
    which a worker's ordinary comment cannot; the note says why.

    A reject also says where the item goes next (ledger item 4484). A worker skips an item it
    handed back until a router dispatches it again (tools/worker.py, `redispatched_since`), and
    a reject is no dispatch, so a reject alone left the item looking queued while no worker
    took it. `--redispatch` dispatches it again by `dispatch`'s own path, everything checked
    before the reject is written; `--park` takes its `worker:` labels off, for an item that
    waits on a person. A bare reject is refused."""
    need(cfg, "ledger", "target")
    note = (args.note or "").strip()
    if not note:
        raise refuse(
            "reject-needs-reason",
            cfg.repo,
            "--note is why the evidence did not hold: a rejection with no reason leaves the "
            "next worker with nothing",
            args,
        )
    bounded_note(note)
    if not args.redispatch and not args.park:
        raise refuse(
            "reject-says-where-next",
            cfg.repo,
            "reject needs --redispatch or --park: a reject alone leaves the item skipped by "
            "the worker that handed it back, which takes it again only after a new dispatch, "
            "while `next` still lists it as ready. --redispatch sends it back to its workers; "
            "--park takes its worker: labels off, for an item that waits on a person",
            args,
        )
    if args.park:
        stray = [
            flag
            for flag, given in [
                ("--dispatch-note", args.dispatch_note is not None),
                ("--labels", args.labels is not None),
                ("--as", args.as_principal is not None),
                ("--allow-blocked", args.allow_blocked),
                ("--keep-unprioritized", args.keep_unprioritized),
                ("--priority", args.priority is not None),
                ("--status-item", bool(args.status_item)),
            ]
            if given
        ]
        if stray:
            raise ConfigError(
                f"{', '.join(stray)} {'is' if len(stray) == 1 else 'are'} for --redispatch: "
                "--park dispatches nothing"
            )
        return reject_and_park(args, cfg, make_ikigai(cfg.target), note)
    return reject_and_redispatch(args, cfg, make_ikigai(cfg.target), note)


def reject_and_park(args, cfg: Config, ikigai: Ikigai, note: str) -> int:
    """The reject, then each `worker:` label taken off, so no worker is offered the item. The
    `agent:` label and every other label stay."""
    item, err = item_json(cfg, ikigai, args.item)
    if item is None:
        raise ConfigError(f"could not read item {args.item}: {err}")
    display = item.get("display") or f"{cfg.ledger}#{args.item}"
    routing = [w for w in item.get("labels") or [] if w.startswith("worker:")]
    code = show(comment_flag(ikigai, cfg, args.item, note, "rejects"))
    if code:
        return code
    for label in routing:
        answer = ikigai.run(f"delete {cfg.resource('label')} item={args.item} content={label}")
        if not answer.ok:
            show(answer)
            left = ", ".join(routing[routing.index(label) :])
            print(
                f"gonk.py: {display} is rejected but NOT parked: it still carries {left}, so a "
                "worker may still be offered it. Take those labels off, or dispatch it again "
                "with `gonk.py dispatch`",
                file=sys.stderr,
            )
            return 1
    taken = ", ".join(routing) if routing else "none were on it"
    print(
        f"{display}: rejected and parked (worker: labels taken off: {taken}); no worker is "
        "offered it until it is dispatched again"
    )
    return 0


def reject_and_redispatch(args, cfg: Config, ikigai: Ikigai, note: str) -> int:
    """Everything `dispatch` checks, first; then the reject; then the dispatch, by `dispatch`'s
    own writes, with the routing labels the item carries (or `--labels`, which replace them).
    A dispatch that fails after the reject landed says so and prints the command that
    finishes it."""
    if args.priority is None:
        args.priority = 3
    item, err = item_json(cfg, ikigai, args.item)
    if item is None:
        raise ConfigError(f"could not read item {args.item}: {err}")
    display = item.get("display") or f"{cfg.ledger}#{args.item}"
    current = [w for w in item.get("labels") or [] if w.startswith(("worker:", "agent:"))]
    if args.labels is None and not current:
        raise ConfigError(
            f"{display} carries no worker: or agent: label, so there is nothing to dispatch it "
            "again to: pass --labels agent:<kind> (with worker:<name> to pin it), or --park it; "
            "nothing was written, not even the reject"
        )
    try:
        labels = routing_labels(args.labels if args.labels is not None else ",".join(current))
    except ConfigError as e:
        raise ConfigError(f"nothing was written, not even the reject: {e}") from e
    if args.allow_blocked and not (args.dispatch_note or "").strip():
        raise ConfigError(
            "--allow-blocked needs --dispatch-note: why this item is dispatched again although "
            "the ledger says it is blocked, recorded in the dispatch for whoever reads it next; "
            "nothing was written, not even the reject"
        )
    dispatch_note = (args.dispatch_note or "").strip() or REDISPATCH_NOTE
    try:
        plan = plan_dispatch(args, cfg, ikigai, labels, dispatch_note, rejecting=True)
    except ConfigError as e:
        raise ConfigError(f"nothing was written, not even the reject: {e}") from e
    code = show(comment_flag(ikigai, cfg, args.item, note, "rejects"))
    if code:
        return code
    code, dispatched = write_dispatch(args, cfg, ikigai, plan)
    if not dispatched:
        print(
            f"gonk.py: {display} is rejected and NOT dispatched: no worker that handed it back "
            "takes it until it is. Finish it with:\n  " + finishing_dispatch(args, labels, plan),
            file=sys.stderr,
        )
        return code or 1
    stale = [w for w in current if w not in labels]
    for label in stale:
        answer = ikigai.run(f"delete {cfg.resource('label')} item={args.item} content={label}")
        if not answer.ok:
            show(answer)
            print(
                f"gonk.py: {display} is rejected and dispatched to {','.join(labels)}, but still "
                f"carries {label}, which the dispatch replaced: take it off",
                file=sys.stderr,
            )
            return 1
    print(f"{display}: rejected and dispatched again to {','.join(labels)}")
    return 0


def finishing_dispatch(args, labels: list[str], plan: dict) -> str:
    """The `gonk.py dispatch` command that does what a failed `reject --redispatch` did not."""
    words = ["python3", "tools/gonk.py", "dispatch", str(args.item), "--labels", ",".join(labels)]
    if args.as_principal:
        words += ["--as", args.as_principal]
    if args.allow_blocked:
        words.append("--allow-blocked")
    if args.keep_unprioritized:
        words.append("--keep-unprioritized")
    elif args.priority != 3:
        words += ["--priority", str(args.priority)]
    for n in args.status_item or []:
        words += ["--status-item", str(n)]
    words += ["--note", plan["note"]]
    return " ".join(shlex.quote(w) for w in words)


def routing_labels(text: str | None) -> list[str]:
    """What `--labels` routes to. With no `worker:` label the target is the pool (ledger item
    2793). A shared target needs an `agent:` label: every loop that reads one selects on its
    agent, so without it no loop would ever take the item."""
    labels = [w for w in (text or "").split(",") if w]
    if not all(re.fullmatch(r"[A-Za-z0-9._:-]+", w) for w in labels):
        raise ConfigError(
            "--labels is the routing labels, comma-separated: agent:<kind>, with worker:<name> "
            "to pin the item to one machine"
        )
    if not any(w.startswith("worker:") for w in labels):
        labels.insert(0, POOL_LABEL)
    agents = sorted({w for w in labels if w.startswith("agent:")})
    if len(agents) > 1:
        raise ConfigError(
            f"--labels names conflicting agents: {', '.join(agents)}; dispatch to one agent:<kind>"
        )
    shared = [w for w in labels if w in SHARED_WORKER_LABELS]
    if shared and not any(w.startswith("agent:") for w in labels):
        raise ConfigError(
            f"--labels needs agent:<kind>: {shared[0]} reaches a loop only through the agent it "
            "runs, so no loop would take this item. Pass --labels agent:<kind> for the pool"
        )
    return labels


def cmd_dispatch(args, cfg: Config, make_ikigai) -> int:
    """The dispatcher routes an item to a worker: its routing labels, then a dispatch comment
    (`dispatch_text`) that names them with the item's `repo:` label and pins the brief's digest.
    With no `worker:` label the target is the pool, which any free loop running that agent reads;
    `worker:<host>` pins it to one machine and `worker:mac` to the Macs (`routing_labels`).
    A worker takes an item only when its newest dispatch is by a principal in the worker's
    `routers` and still matches (tools/worker.py, `dispatch_problem`), so the comment's AUTHOR is
    what counts: over QUIC gonk names this machine's client; over the owner's socket nothing
    names anyone, so `--as` says which principal the dispatch is from."""
    need(cfg, "ledger", "target")
    ikigai = make_ikigai(cfg.target)
    plan = plan_dispatch(
        args, cfg, ikigai, routing_labels(args.labels), (args.note or "").strip(), rejecting=False
    )
    code, _ = write_dispatch(args, cfg, ikigai, plan)
    return code


def dispatch_author(args, cfg: Config) -> str | None:
    """The `author=` a dispatch is written with: `--as`, as a principal gonk names, or None over
    QUIC, where the door names the client. Over the socket nothing names anyone, so `--as` is
    required there."""
    if args.as_principal:
        author = principal_form(args.as_principal)
        if author is None:
            raise ConfigError(
                f"--as {args.as_principal!r} is not a principal gonk names "
                f"({', '.join(p + '…' for p in PRINCIPAL_PREFIXES)}): a free-text author is "
                "one anybody can write, so no worker takes a dispatch from it"
            )
        return author
    if cfg.target.socket:
        raise ConfigError(
            "over the socket gonk names no author, so a dispatch from here would be from nobody "
            "and no worker would take it: pass --as <your principal> (your passkey's or your "
            "machine's IRI, as the workers' `routers` list it)"
        )
    return None


def plan_dispatch(
    args, cfg: Config, ikigai: Ikigai, labels: list[str], note: str, rejecting: bool
) -> dict:
    """Everything a dispatch checks, before it writes anything: who it is from, the note's bound,
    the item open, not awaiting its dispatcher (unless `rejecting`, whose reject clears that),
    one `repo:` label, and not blocked unless `--allow-blocked` with a note. Answers what
    `write_dispatch` writes; raises ConfigError, having written nothing, when it cannot."""
    author = dispatch_author(args, cfg)
    note = bounded_note(note, "--dispatch-note" if rejecting else "--note")
    if args.allow_blocked and not note:
        raise ConfigError(
            "--allow-blocked needs --note: why this item is dispatched although the ledger says "
            "it is blocked, recorded in the dispatch for whoever reads it next"
        )
    item, err = item_json(cfg, ikigai, args.item)
    if item is None:
        raise ConfigError(f"could not read item {args.item}: {err}")
    display = item.get("display") or f"{cfg.ledger}#{args.item}"
    if item.get("status", "open") != "open":
        raise ConfigError(f"{display} is {item.get('status')}: only an open item is dispatched")
    if awaiting_dispatcher(item) and not rejecting:
        raise ConfigError(
            f"{display} is awaiting its dispatcher (handed back with evidence): that is a "
            "review, not a dispatch. Check the evidence, then close it, or `reject` it with a "
            "--note and --redispatch"
        )
    repos = [w for w in item.get("labels") or [] if w.startswith("repo:")]
    if len(repos) != 1:
        raise ConfigError(
            f"item {args.item} has {len(repos)} `repo:` labels; a worker works in exactly one "
            "repository, so label it with one first"
        )
    if awaiting_dispatcher(item):
        # `next` names an item's blockers only when it excludes the item for them, and it
        # excludes a hand-back as awaiting first: read the blocking links themselves.
        blockers, err = blocking_items(cfg, ikigai, item)
    else:
        blockers, err = open_blockers(cfg, ikigai, args.item, repos[0])
    if err:
        raise ConfigError(
            f"could not ask `next` whether {display} is blocked ({err}); a blocked item is "
            "never offered to a worker, so this does not dispatch without knowing"
        )
    named = [f"{cfg.ledger}#{n}" for n in blockers]
    if awaiting_dispatcher(item):
        named += mirrored_blockers(item)
    named_blockers = ", ".join(named)
    if named and not args.allow_blocked:
        raise ConfigError(
            f"{display} is blocked by {named_blockers}: `next` never offers a blocked item, so "
            "no worker would take it. Close the blocker first, or dispatch it anyway with "
            '--allow-blocked --note "<why>"'
        )
    blockers = named
    written = f"Dispatched while blocked by {named_blockers}: {note}" if blockers else note
    for line in worker_coverage(cfg, ikigai, args, labels, repos[0]):
        print(line, file=sys.stderr)
    return {
        "item": item,
        "display": display,
        "labels": labels,
        "repo": repos[0],
        "author": author,
        "note": note,
        "written": written,
    }


def write_dispatch(args, cfg: Config, ikigai: Ikigai, plan: dict) -> tuple[int, bool]:
    """Write what `plan_dispatch` checked: the routing labels the item lacks, its priority when
    it has none, then the dispatch comment. Answers (exit code, whether the dispatch comment was
    written); a failed write stops it there, said by `show`."""
    item, labels = plan["item"], plan["labels"]
    for label in labels:
        if label in (item.get("labels") or []):
            continue
        answer = ikigai.run(f"sink {cfg.resource('label')} item={args.item}", stdin=label)
        if not answer.ok:
            return show(answer), False
    if item.get("priority") is None:
        if args.keep_unprioritized:
            print(
                f"warning: {plan['display']} remains unprioritized; prioritized work ranks "
                "ahead of it",
                file=sys.stderr,
            )
        else:
            answer = ikigai.run(
                f"sink {cfg.resource(f'item:{args.item}')} priority={args.priority}"
            )
            if not answer.ok:
                return show(answer), False
            print(f"{plan['display']}: set priority {args.priority} (was unprioritized)")
    named = [w for w in labels if not w.startswith("repo:")] + [plan["repo"]]
    text = dispatch_text(named, item.get("title"), item.get("body"), plan["written"] or None)
    words = [f"sink {cfg.resource('comment')} item={args.item}"]
    if plan["author"]:
        words.append(f"author={plan['author']}")
    answer = ikigai.run(" ".join(words), stdin=text)
    code = show(answer)
    if answer.ok:
        print_dispatch_rank(cfg, ikigai, args.item, labels)
    return code, answer.ok


def mirrored_blockers(item: dict) -> list[str]:
    """The IRIs of the open items of OTHER ledgers that block this one, as its mirror holds them
    (`mirrored`, ikigai-ledger 0.17.0); none on a ledger older than that."""
    return [
        e.get("iri") or "?"
        for e in item.get("mirrored") or []
        if e.get("type") == "blocks" and e.get("status") == "open"
    ]


def blocking_items(cfg: Config, ikigai: Ikigai, item: dict) -> tuple[list[int], str | None]:
    """The open items of this ledger whose `blocks` link points at `item`, read from the links
    themselves (every open item, paged), and an error when they cannot be read. For an item
    `next` excludes for another reason first, so `open_blockers` cannot see its blockers.
    `mirrored_blockers` names the open blockers in other ledgers."""
    number, found, offset, page = item.get("number"), [], 0, 200
    while True:
        answer = ikigai.run(
            f"source {cfg.resource('items')} status=open limit={page} offset={offset} "
            "as=application/json"
        )
        if not answer.ok:
            return [], answer.text() or f"exit {answer.code}"
        try:
            doc = json.loads(answer.out)
            rows = doc.get("items") or []
            total = int(doc.get("total", len(rows)))
        except (ValueError, AttributeError, TypeError) as e:
            return [], f"its JSON face did not parse: {e}"
        for row in rows:
            if row.get("status", "open") != "open":
                continue
            for link in row.get("links") or []:
                target = link.get("target") or {}
                if link.get("type") == "blocks" and target.get("number") == number:
                    found.append(int(row["number"]))
        offset += len(rows)
        if not rows or offset >= total:
            break
    return sorted(set(found)), None


def print_dispatch_rank(cfg: Config, ikigai: Ikigai, number: int, labels: list[str]) -> None:
    filtered = ",".join(labels)
    answer = ikigai.run(
        f"source {cfg.resource('next')} labels={filtered} limit=0 as=application/json"
    )
    prefix = f"{cfg.ledger}#{number}: next ({filtered})"
    if not answer.ok:
        print(f"warning: {prefix}: could not read rank: {answer.text()}", file=sys.stderr)
        return
    try:
        doc = json.loads(answer.out)
        for rank, entry in enumerate(doc.get("ranking", []), 1):
            if entry["item"]["number"] == number:
                total = doc.get("ready", len(doc["ranking"]))
                print(f"{prefix}: rank {entry.get('rank', rank)} of {total}")
                return
        for entry in doc.get("excluded", []):
            if entry["item"]["number"] == number:
                print(
                    f"{prefix}: excluded: {entry.get('why', 'unknown')} ({entry.get('reason', '')})"
                )
                return
        print(f"warning: {prefix}: item not returned; rank unavailable", file=sys.stderr)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"warning: {prefix}: could not parse rank: {error}", file=sys.stderr)


def open_blockers(
    cfg: Config, ikigai: Ikigai, number: int, repo: str
) -> tuple[list[int], str | None]:
    """The numbers of the open items that block this one, as `next` says when it excludes it
    (`why: blocked`, `blocked_by`). The ledger computes blocked over the whole ledger before a
    filter narrows it (ikigai-ledger 0.2.1), so asking about the item's repository alone still
    sees a blocker of another repository; and an item `next` excludes for another reason
    first (claimed, deferred) shows no blockers here."""
    answer = ikigai.run(f"source {cfg.resource('next')} labels={repo} limit=1 as=application/json")
    if not answer.ok:
        return [], answer.text() or f"exit {answer.code}"
    try:
        excluded = json.loads(answer.out).get("excluded") or []
    except (ValueError, AttributeError) as e:
        return [], f"its JSON face did not parse: {e}"
    for entry in excluded:
        if (entry.get("item") or {}).get("number") == number and entry.get("why") == "blocked":
            return [int(n) for n in entry.get("blocked_by") or []], None
    return [], None


def worker_coverage(cfg: Config, ikigai: Ikigai, args, labels: list[str], repo: str) -> list[str]:
    """Warnings, never refusals: whether a worker that takes these labels lists the item's
    repository on its status item (`Worker:` lines, ledger item 2393). A worker takes only items
    carrying every label it names, so a worker matches when its labels, or those labels with one
    of its `pool=` labels for its machine's, are among the item's labels once dispatched. A loop
    labels its status item for its pool too, so `worker-status:pool` finds them all. Discover
    status items by worker-status:<name>, also accepting
    legacy --status-item and status_items configuration. Admission includes explicit repos,
    the configured organization and exclusions; unavailable coverage is said too."""
    name = repo[len("repo:") :]
    items = args.status_item or read_toml(cfg.gonk_toml).get("status_items") or []
    if not isinstance(items, list) or not all(
        isinstance(n, int) and not isinstance(n, bool) for n in items
    ):
        raise ConfigError(f"{cfg.gonk_toml}: `status_items` is a list of item numbers")
    discovered, errors = discover_worker_status_items(cfg, ikigai, labels)
    items = sorted(set(items) | set(discovered))
    lines = [f"warning: {error}" for error in errors]
    if not items:
        return lines + [
            f"warning: could not check that a worker lists repository `{name}`: no status item "
            "found with worker-status:<name> (or --status-item N for legacy workers)"
        ]
    comments = []
    for n in items:
        status_item, err = item_json(cfg, ikigai, n)
        if status_item is None:
            lines.append(f"warning: could not read status item {cfg.ledger}#{n}: {err}")
            continue
        comments += status_item.get("comments") or []
    statuses = worker_statuses(comments)
    carried = set(labels) | {repo}
    matching = [
        s
        for s in statuses
        if any(
            set(selector) <= carried
            for selector in worker_selectors(s.get("labels") or [], s.get("pool"))
        )
    ]
    where = ", ".join(f"{cfg.ledger}#{n}" for n in items)
    if not matching:
        return lines + [
            f"warning: could not check that a worker lists repository `{name}`: no `Worker:` "
            f"line for a worker with labels {','.join(labels)} on {where}"
        ]

    def problem(status):
        orgs = status.get("repos_from") or []
        return repository_admission_problem(
            name,
            status.get("repos") or [],
            orgs[0] if orgs else None,
            status.get("except") or [],
        )

    if any(problem(s) is None for s in matching):
        return lines
    listed = "; ".join(
        f"{s['holder']}{'/' + s['loop'] if s.get('loop') else ''} lists "
        f"{', '.join(sorted(s.get('repos') or [])) or 'none'}; {problem(s)}"
        for s in matching
    )
    return lines + [
        f"warning: no worker with labels {','.join(labels)} lists repository `{name}` on "
        f"{where} ({listed}): it will skip the item until one does. Add a [repos.{name}] "
        "block to that worker's .gonk/worker.toml"
    ]


# Match only canonical GitHub PR URLs, not commits, lookalike hosts or arbitrary evidence.
GITHUB_PR_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?\Z"
)


def close_pr_aliases(cfg: Config, ikigai: Ikigai, number: int, evidence: list[str]) -> None:
    """Best-effort final PR names, written by the dispatcher's authenticated principal."""
    values = list(
        dict.fromkeys(
            f"{match[1]}#{match[2]}" for iri in evidence if (match := GITHUB_PR_URL.fullmatch(iri))
        )
    )
    if not values:
        return
    registered = ikigai.run(f"sink {PREFIX}iki:alias:scheme:gh", stdin="")
    for value in values:
        answer = registered
        if registered.ok:
            answer = ikigai.run(f"sink {gh_alias_resource(value)}", stdin=f"{cfg.ledger}#{number}")
        if answer.ok:
            print(f"Alias: gh:{value}")
        else:
            detail = answer.text() or f"exit {answer.code}"
            print(f"Alias gh:{value} was refused: {detail}", file=sys.stderr)


GITHUB_RUN_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)"
    r"/actions/runs/([1-9][0-9]*)(/attempts/[1-9][0-9]*)?/?\Z"
)
GITHUB_SHA = re.compile(r"[a-fA-F0-9]{40}")


class EvidenceCheckError(Exception):
    """A plain-language reason a piece of evidence could not pass."""


def plain_text(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in value)


def github_evidence(iri: str) -> tuple[str, str] | None:
    # Query strings and fragments do not select a different PR or workflow run.
    url = re.split(r"[?#]", iri, maxsplit=1)[0]
    pr = GITHUB_PR_URL.fullmatch(
        re.sub(r"/(?:files|checks|commits(?:/[a-fA-F0-9]{40})?)/?$", "", url)
    )
    run = GITHUB_RUN_URL.fullmatch(re.sub(r"/job/[1-9][0-9]*/?$", "", url))
    if pr and pr[1].split("/")[1] not in (".", ".."):
        return "pull", f"repos/{pr[1]}/pulls/{pr[2]}"
    if run and run[1].split("/")[1] not in (".", ".."):
        return "run", f"repos/{run[1]}/actions/runs/{run[2]}{run[3] or ''}"
    return None


def read_github(gh: str, endpoint: str, *, pages: bool = False):
    argv = [gh, "api", "--hostname", "github.com", "--method", "GET", endpoint]
    if pages:
        argv += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise EvidenceCheckError("the GitHub read timed out") from None
    except OSError:
        raise EvidenceCheckError("gh could not be run") from None
    if result.returncode:
        # Never echo gh's output on failure: debug output may include credentials.
        status = re.search(rb"\(HTTP ([0-9]{3})\)", result.stderr)
        detail = f"HTTP {status[1].decode()}" if status else f"gh exit {result.returncode}"
        if pages and b"unknown flag" in result.stderr and b"slurp" in result.stderr:
            raise EvidenceCheckError("gh needs version 2.48.0 or newer for --paginate --slurp")
        raise EvidenceCheckError(f"GitHub could not be read ({detail})")
    try:
        value = json.loads(result.stdout)
        if not pages and isinstance(value, dict):
            return value
        if pages and isinstance(value, list) and value and all(isinstance(p, dict) for p in value):
            return value
    except ValueError:
        pass
    raise EvidenceCheckError("GitHub returned unexpected JSON")


def github_result(value) -> str:
    if isinstance(value, str) and re.fullmatch(r"[a-z_]+", value):
        return value.replace("_", " ")
    return "not reported"


def check_commit(gh: str, endpoint: str, label: str) -> bool:
    pages = read_github(gh, f"{endpoint}/check-runs?per_page=100", pages=True)
    checks = []
    for page in pages:
        runs = page.get("check_runs")
        if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
            raise EvidenceCheckError("GitHub did not return a check run list")
        checks.extend(runs)
    failures = []
    for check in checks:
        status, conclusion = check.get("status"), check.get("conclusion")
        if status != "completed" or conclusion not in ("success", "skipped"):
            name = check.get("name")
            name = plain_text(name) if isinstance(name, str) and name else "unnamed"
            result = conclusion if status == "completed" else status
            failures.append(f"check {name!r} reported {github_result(result)}")
    # A legacy commit status can fail even when every Checks API run passed.
    combined = read_github(gh, f"{endpoint}/status")
    count, state = combined.get("total_count"), combined.get("state")
    if type(count) is not int or count < 0 or state not in ("success", "pending", "failure"):
        raise EvidenceCheckError("GitHub did not return a combined commit status")
    if count and state != "success":
        failures.append(f"combined commit status was {state}")
    if failures:
        raise EvidenceCheckError(f"the {label} commit was not green (" + ", ".join(failures) + ")")
    return bool(checks or count)


def verify_github_evidence(gh: str, kind: str, endpoint: str) -> str:
    doc = read_github(gh, endpoint)
    if kind == "run":
        if doc.get("conclusion") != "success":
            result = doc.get("conclusion") or doc.get("status")
            raise EvidenceCheckError(f"the workflow run reported {github_result(result)}")
        return "the workflow run concluded success"
    if doc.get("merged") is not True:
        state = github_result(doc.get("state"))
        raise EvidenceCheckError(f"the pull request is not merged (state {state})")
    head = doc.get("head")
    candidates = [
        ("head", head.get("sha") if isinstance(head, dict) else None),
        ("merge", doc.get("merge_commit_sha")),
    ]
    seen = set()
    for label, sha in candidates:
        if sha is None:
            if label == "head":
                raise EvidenceCheckError("GitHub did not report a head commit SHA")
            continue
        if not isinstance(sha, str) or not GITHUB_SHA.fullmatch(sha):
            raise EvidenceCheckError(f"GitHub did not return a valid {label} commit SHA")
        if sha not in seen:
            seen.add(sha)
            repo = endpoint.rsplit("/pulls/", 1)[0]
            if check_commit(gh, f"{repo}/commits/{sha}", label):
                return (
                    f"the pull request is merged and its {label} commit checks "
                    f"passed or were skipped (commit {sha})"
                )
    detail = "its commits had no checks" if seen else "GitHub did not report a commit SHA"
    raise EvidenceCheckError(f"the pull request is merged but {detail}")


def check_github_evidence(evidence: list[str]) -> bool:
    targets = [(iri, github_evidence(iri)) for iri in evidence]
    gh = shutil.which("gh") if any(target for _, target in targets) else None
    problem = None
    if gh is None:
        problem = "gh is missing, so install GitHub CLI from https://cli.github.com/"
    else:
        try:
            auth = subprocess.run(
                [gh, "auth", "status", "--hostname", "github.com"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=60,
            )
            if auth.returncode:
                problem = "gh is not signed in to github.com, so run gh auth login"
        except (OSError, subprocess.TimeoutExpired):
            problem = "gh could not confirm sign-in to github.com"
    passed = True
    for iri, target in targets:
        iri = plain_text(iri)
        noncanonical = re.match(r"(?i)^https?://(?:www\.)?github\.com(?=[:/?#]|$)", iri)
        if noncanonical and not iri.startswith("https://github.com/"):
            print(
                f"Close refused for evidence {iri} because GitHub URLs must use the canonical "
                "form https://github.com/<owner>/<repo>/....",
                file=sys.stderr,
            )
            passed = False
            continue
        if target is None:
            print(f"Evidence {iri} was not checked by the GitHub gate.")
            continue
        try:
            if problem:
                raise EvidenceCheckError(problem)
            result = verify_github_evidence(gh, *target)
            print(f"Checked evidence {iri} and found that {result}.")
        except EvidenceCheckError as exc:
            print(f"Close refused for evidence {iri} because {exc}.", file=sys.stderr)
            passed = False
    return passed


def check_operator_evidence(commands: list[str], item: int, evidence: list[str]) -> bool:
    passed = True
    for index, command in enumerate(commands, 1):
        output = ""
        try:
            argv = shlex.split(command)
            if not argv:
                raise ValueError
            result = subprocess.run(
                [*argv, str(item), *evidence],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            if not result.returncode:
                continue
            problem = f"operator check {index} exited with status {result.returncode}"
            output = result.stdout
        except ValueError:
            problem = f"operator check {index} is not a valid command"
        except OSError as exc:
            problem = f"operator check {index} could not run ({exc.strerror})"
        passed = False
        for iri in evidence:
            print(
                f"Close refused for evidence {plain_text(iri)} because {problem}.", file=sys.stderr
            )
        for line in output.splitlines():
            print(plain_text(line), file=sys.stderr)
    return passed


def cmd_close(args, cfg: Config, make_ikigai) -> int:
    need(cfg, "ledger", "target")
    note = evidence_note(args, cfg)
    default = read_toml(cfg.gonk_toml).get("close_require_green", False)
    if not isinstance(default, bool):
        raise ConfigError(f"{cfg.gonk_toml} requires close_require_green to be a boolean.")
    # The hub also calls cmd_close, but its parser has no verification flags of its own.
    explicit = getattr(args, "require_green", None)
    if default and explicit is False and not (args.note or "").strip():
        raise ConfigError("Close refused because --no-require-green needs --note saying why.")
    green = default if explicit is None else explicit
    github_ok = not green or check_github_evidence(args.evidence)
    operator_ok = check_operator_evidence(
        getattr(args, "require_check", []), args.item, args.evidence
    )
    if not (github_ok and operator_ok):
        return 2
    return close_item(cfg, make_ikigai(cfg.target), args.item, args.reason, args.evidence, note)


def close_item(
    cfg: Config, ikigai: Ikigai, number: int, reason: str, evidence: list[str], note: str
) -> int:
    command = f"sink {cfg.resource('close')} item={number} reason={reason}" + socket_author(cfg)
    command += "".join(f" evidence={json.dumps(iri, ensure_ascii=False)}" for iri in evidence)
    held = read_claim(cfg)
    # This tree's own claim on the item fences its close; the dispatcher's close of an item it
    # does not hold presents no epoch (it is the override, as a release without `from=` is).
    epoch = epoch_word(held, number)
    if epoch:
        command += epoch
        print(f"gonk.py: closing item {number} at epoch {held['epoch']}")
    answer = ikigai.run(command, stdin=note)
    code = show(answer)
    if answer.ok:
        close_pr_aliases(cfg, ikigai, number, evidence)
    if answer.ok and held and held.get("item") == number:
        # Until ikigai-ledger 0.7.0 a close did not end a claim, and a machine's claim left on
        # an item no longer in flight is what the ledger's doctor reports as orphaned. Since
        # then the close releases it, so this tree's `from=` release finds nothing to release:
        # a Conflict, and the claim is gone either way.
        released = release_claim(ikigai, cfg, number, held)
        if released.ok:
            code = show(released)
        elif not released.conflict:
            return show(released)
        cfg.claim_file.unlink(missing_ok=True)
    return code


DISPATCHER_TOML = Path(".gonk") / "dispatcher.toml"


def trusted_workers(cfg: Config) -> list[str]:
    """The `workers` of `.gonk/dispatcher.toml`: the principals whose hand-backs `findings` files.
    The dispatcher's own list, because no door of gonk lists its enrolled clients or their
    authority: `ikigai-gonk client list` reads files on gonk's own machine. Not `.gonk/local.toml`,
    which `init` rewrites, and not committed, so a pull request cannot widen it."""
    where = cfg.repo / DISPATCHER_TOML
    entries = read_toml(where).get("workers", [])
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise ConfigError(f"{where}: workers is a list of principal IRIs")
    workers = []
    for entry in entries:
        form = principal_form(entry)
        if form is None:
            raise ConfigError(
                f"{where}: workers has {entry!r}, which is not a principal gonk names "
                f"({', '.join(p + '…' for p in PRINCIPAL_PREFIXES)})"
            )
        workers.append(form)
    return list(dict.fromkeys(workers))


def verified_author(comment: dict) -> str | None:
    """The comment's author as a principal, when the ledger says it is the principal the door
    stamped (`attribution.author_status`, ikigai-ledger 0.15.0), or None. The shape alone proves
    nothing: over the socket `author=` is free text, which may spell any client's IRI, and a
    delegate's or an importer's author is a claim."""
    attribution = comment.get("attribution")
    if not isinstance(attribution, dict) or attribution.get("author_status") != "verified":
        return None
    return principal_form(comment.get("author") or "")


def why_untrusted(comment: dict, workers: list[str]) -> str:
    """Who posted a hand-back that is not filed, why, and how to trust it if it should be. The
    author of an unverified comment is anyone's text, so it is quoted onto one line; a verified
    one is a principal, whose shape holds nothing that could break the line printed to copy."""
    author = verified_author(comment)
    if author is not None:
        line = "workers = " + json.dumps([*workers, author])
        return (
            f"was posted by {author}, which this dispatcher does not trust as a worker; if it is "
            f"one, make this the `workers` line of {DISPATCHER_TOML.as_posix()}: {line}"
        )
    named = comment.get("author")
    who = json.dumps(named) if named else "an author the ledger did not record"
    return (
        f"was posted by {who}, and gonk did not verify that author, so it is never trusted; if "
        "it is a worker, have it hand back over QUIC with its own enrolled client, which gonk "
        f"then names, and list that client in {DISPATCHER_TOML.as_posix()}"
    )


def cmd_findings(args, cfg: Config, make_ikigai) -> int:
    """The dispatcher's end of a review job: file what the latest hand-back by a trusted worker
    found, and with `--close` close the job on them. The worker cannot file (its grant reads,
    claims and comments), so it carries the findings on its hand-back. Anyone who can comment can
    write that comment, and this files under the dispatcher's authority, so a hand-back counts only
    when gonk verified its author and that author is in `trusted_workers`; the block is then
    validated again by the same rules. A newer hand-back by anyone else is passed over and named,
    so a comment can neither file findings nor stop a worker's being filed. A reject can stop it,
    and anyone's counts (`review_findings.rejections`): a hand-back a comment's `rejects` names is
    never filed, and since an older block is never fallen back on, a rejected latest trusted
    hand-back files nothing until the worker hands back again. That holds after a dispatcher's
    ordinary comment on an awaiting job too, which the ledger records as a reject. Safe to repeat:
    the items are keyed."""
    need(cfg, "ledger", "target")
    if review_findings is None:
        raise ConfigError("`findings` needs tools/review_findings.py beside tools/gonk.py")
    ikigai = make_ikigai(cfg.target)
    job, err = item_json(cfg, ikigai, args.item)
    if job is None:
        raise ConfigError(f"could not read item {args.item}: {err}")
    name = job.get("display") or args.item

    def nothing(why: str) -> ConfigError:
        return ConfigError(f"{name}: filed nothing: {why}")

    if not review_findings.is_review_job(job):
        raise nothing(f"it is not a review job (its kind is {job.get('kind')})")
    is_open = job.get("status", "open") == "open"
    not_awaiting = nothing(
        "it is not awaiting its dispatcher: no worker has handed it back, or the last "
        "hand-back was answered, so there is no hand-back to file from"
    )
    answered = is_open and not awaiting_dispatcher(job)
    rejected = review_findings.rejections(job)
    if answered and not rejected:
        raise not_awaiting
    workers = trusted_workers(cfg)
    found = review_findings.hand_backs(job)
    trusted = [at for at, c in enumerate(found) if verified_author(c) in workers]
    rejecter = rejected.get(found[trusted[-1]].get("id")) if trusted else None
    if rejecter:
        raise nothing(
            f"its latest trusted hand-back was rejected by the comment {rejecter.get('id')}, by "
            f"{json.dumps(rejecter.get('author'))} at {rejecter.get('time')}; have the worker "
            "hand back again"
        )
    if answered:
        raise not_awaiting
    if not found:
        raise nothing("it has no hand-back")
    if not trusted:
        raise nothing("its latest hand-back " + why_untrusted(found[-1], workers))
    comment = found[trusted[-1]]
    cannot_tell = (
        ""
        if rejected
        else "; a ledger older than ikigai-ledger PR 87 cannot tell rejected hand-backs apart "
        "until it is upgraded, so check that you did not reject the one filed"
    )
    for newer in found[trusted[-1] + 1 :]:
        why = why_untrusted(newer, workers)
        print(
            f"warning: {name}: passed over a newer hand-back, which {why}{cannot_tell}",
            file=sys.stderr,
        )
    review, problems = review_findings.parse_hand_back(comment.get("text"), job.get("revision"))
    if review is None:
        raise nothing(
            "its latest trusted hand-back is malformed: " + review_findings.said(problems)
        )
    print(f"{name}: the hand-back by {comment.get('author')} at {comment.get('time')}")
    filed, failure = review_findings.file_findings(ikigai, cfg, job, review)
    for found in filed:
        print(f"{found.number} {found.iri} ({found.outcome})")
    if failure:
        print(
            f"gonk.py: {name}: stopped filing: {failure}. A rerun finds what was filed, and "
            "the job was not closed.",
            file=sys.stderr,
        )
        return 1
    if not filed:
        print(f"{name}: the review of {review.base}..{review.head} found nothing")
    if not args.close:
        return 0
    if not is_open:
        print(f"{name}: already closed")
        return 0
    evidence = [found.iri for found in filed]
    note = (
        "\n".join(f"Evidence: {iri}" for iri in evidence)
        or f"Evidence: the review of {review.base}..{review.head} found nothing."
    )
    return close_item(cfg, ikigai, args.item, "done", evidence, note)


def cmd_status(args, cfg: Config, make_ikigai) -> int:
    process = read_process(cfg.repo)
    names = ", ".join(process.get("process", [])) if process else None
    print(f"process: {names}" if names else "process: none named (no .gonk/process.toml)")
    need(cfg, "ledger", "target")
    allowed, why = check_claim(cfg, make_ikigai(cfg.target))
    print(("holds a live claim: " if allowed else "no live claim: ") + why)
    return 0 if allowed else 1


# --------------------------------------------------------------------------- the harness

HARNESS_PREFIX = "harness-"
TSV_TERM = re.compile(r'^"(.*)"(?:\^\^<([^>]*)>|@([A-Za-z-]+))?$|^<(.*)>$')
XSD_DATETIME = "http://www.w3.org/2001/XMLSchema#dateTime"


def fixed_datetime(text: str) -> str:
    """An `xsd:dateTime` at fixed width: `YYYY-MM-DDTHH:MM:SS.mmmZ`, UTC, as ikigai-log's own
    column is (`tools/harness.py`'s `stamp`).

    A store may write the same instant with or without the trailing zeros of its fraction
    (`…05:15:00.34Z` and `…05:15:00.340Z`), which changed the width of the coverage table's
    first and last columns between runs, so a checked transcript had to elide the row (ledger
    item 1480). A value that is not a date this module can read is left exactly as it came, and
    so is one with no `T` in it: that is not an xsd:dateTime whatever `fromisoformat` makes of
    it. A bare local time (no offset) is read as UTC, so the table is the same on every machine.
    """
    if "T" not in text:
        return text
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return text
    when = (when.replace(tzinfo=UTC) if when.tzinfo is None else when).astimezone(UTC)
    return when.strftime("%Y-%m-%dT%H:%M:%S") + f".{when.microsecond // 1000:03d}Z"


def query_header(text: str) -> dict[str, str]:
    """The `# QUESTION:` and `# EMPTY:` lines of a saved query's leading comment block."""
    found = {}
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        m = re.match(r"^#\s*([A-Z]+):\s*(.+)$", line)
        if m:
            found[m.group(1)] = m.group(2).strip()
    return found


def graph_select(ikigai: Ikigai, query: str, ledger: str, graph: str) -> Answer:
    """Run a saved query over one named graph through gonk's store, as a published script's
    `:result` would: `LEDGER` replaced by the ledger, the comment lines dropped."""
    lines = [ln for ln in query.splitlines() if not ln.lstrip().startswith("#")]
    text = "\n".join(lines).replace(LEDGER_TOKEN, ledger)
    quoted = text.replace("\\", "\\\\").replace('"', '\\"')
    command = (
        f"source {PREFIX}iki:store:graph-select graph={graph} "
        f'as=text/tab-separated-values query="{quoted}"'
    )
    return ikigai.run(command)


def sensor_wiring(cfg: Config, graph, process: dict | None) -> dict[str, bool]:
    """Which of the graph's sensors are turned on in THIS working tree, by control id.

    A sensor whose fragment says `harness:wiredBy <part>` is on only where that part of the
    process is carried: the Claude Code hook where its settings are merged, the review hook
    where `core.hooksPath` points at it, the worker's sensors where this machine is configured
    to run a worker. Decided by the same checks `init` reports (ledger item 1480), so the graph
    can tell a sensor that is not wired from one that is wired and quiet.

    Only controls carrying `harness:wiredBy` are answered: a sensor without it is on wherever
    its code is, and needs no statement."""
    repo = cfg.repo
    parts = {
        "claude:require-claim": (process or {}).get("hooks", []),
        "git:post-commit": (process or {}).get("hooks", []),
        "git:commit-msg": (process or {}).get("hooks", []),
        "worker-config": (process or {}).get("checks", []),
    }
    decides = {
        "claude:require-claim": hook_settings_on,
        "git:post-commit": post_commit_installed,
        "git:commit-msg": post_commit_installed,
        "worker-config": worker_configured,
    }
    out: dict[str, bool] = {}
    for control in graph.of_type(harness.H + "Control"):
        for name in graph.values(control, harness.H + "wiredBy"):
            cid = control.value[len(harness.CONTROL_NS) :]
            # The part is carried only if the process names it, and it is on only if this
            # working tree shows it: a repository whose process does not carry the part is not
            # wired to it however its files look.
            decide = decides.get(name)
            out[cid] = bool(decide and name in parts[name] and decide(repo))
    return out


def wiring_triples(wiring: dict[str, bool]) -> list[tuple]:
    """The wiring this machine decided, as `harness:wired` statements about the controls."""
    return [
        (
            harness.I(harness.CONTROL_NS + cid),
            harness.I(harness.H + "wired"),
            harness.L("true" if on else "false", harness.XSD + "boolean"),
        )
        for cid, on in sorted(wiring.items())
    ]


def tsv_rows(text: str) -> tuple[list[str], list[list[str]]]:
    """(columns, rows) of a tab-separated answer, each term shortened for a person to read.

    An `xsd:dateTime` is written at fixed precision (`fixed_datetime`), so a column of times is
    the same width whatever the store spelled."""
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("[")]
    if not lines:
        return [], []

    def short(term: str) -> str:
        m = TSV_TERM.match(term)
        if not m:
            return term
        value = m.group(1) if m.group(1) is not None else m.group(4)
        if m.group(2) == XSD_DATETIME:
            return fixed_datetime(value)
        value = value.replace('\\"', '"')
        for ns, alias in [
            (harness.CONTROL_NS, "ctl:"),
            (harness.GUIDE_NS, "guide:"),
            (harness.TEST_NS, "test:"),
        ]:
            if value.startswith(ns):
                return alias + value[len(ns) :]
        return value

    columns = [c.lstrip("?") for c in lines[0].split("\t")]
    return columns, [[short(t) for t in ln.split("\t")] for ln in lines[1:]]


def cmd_harness(args, cfg: Config, make_ikigai) -> int:
    """Load this repository's harness graph, and this working tree's firings, into gonk's named
    graph `urn:iki:harness:graph:{ledger}`, then ask the coverage questions
    (`.gonk/queries/harness-*.rq`) of it and print the answers.

    The load is ONE SPARQL UPDATE through `urn:iki:store:graph-update`: it replaces the graph's
    description of the controls and adds this tree's firings beside every firing another tree
    loaded (a firing's IRI is its log and sequence, so a second load adds nothing). Writing that
    graph needs `urn:cap:store:write:graph:<graph>` (and its read grant, for the update's
    WHERE), which gonk's owner-only socket holds and no ledger grant does: over QUIC a worker or
    a writer is refused and told so, and the questions are asked of what is already there.

    Beside the description it loads `harness:wired` for each sensor whose fragment names
    `harness:wiredBy`, decided here from this working tree's own files (`sensor_wiring`). That
    is the loading tree's wiring, like the description is the loading tree's graph: the load is
    the dispatcher's, from gonk's machine, and a sensor that is not wired there reads as *not
    wired* rather than as a rule that has landed (ledger item 1480)."""
    if harness is None:
        raise ConfigError("tools/harness.py is not beside tools/gonk.py")
    need(cfg, "ledger", "target")
    path = cfg.repo / harness.GRAPH_FILE
    if not path.is_file():
        raise ConfigError(
            f"no {harness.GRAPH_FILE}: a repository generated by ikigai-gonk-starter's "
            "tools/new.py carries its process's harness graph"
        )
    try:
        graph = harness.read_graph(path)
    except harness.TurtleError as e:
        raise ConfigError(str(e)) from e
    try:
        segment = harness.read_firings(cfg.repo)
    except harness.CorruptSegment as e:
        print(f"harness: the firing log is not loaded: {e}", file=sys.stderr)
        segment = None
    guides = len(graph.of_type(harness.H + "Guide"))
    controls = graph.of_type(harness.H + "Control")
    sensors = sum(
        1 for c in controls if harness.H + "feedback" in graph.values(c, harness.H + "direction")
    )
    firings = segment.firings if segment else []
    target = harness.graph_iri(cfg.ledger)
    other = len(controls) - sensors
    process = read_process(cfg.repo)
    # Which of these sensors are turned on in THIS working tree: the same checks `init`
    # reports, loaded with the graph so a coverage answer can tell a sensor that is not wired
    # from one that is wired and quiet (ledger item 1480).
    wiring = sensor_wiring(cfg, graph, process)
    print(
        f"harness: {guides} rule(s), {sensors} sensor(s) and {other} other control(s) in "
        f"{harness.GRAPH_FILE}; {len(firings)} firing(s) in this tree"
    )
    for cid, on in sorted(wiring.items()):
        print(f"  {'wired' if on else 'not wired'}: ctl:{cid}")
    ikigai = make_ikigai(cfg.target)
    failed = 0
    if not args.no_load:
        update = harness.load_update(
            target,
            graph.triples,
            [*wiring_triples(wiring), *(harness.firing_triples(segment) if segment else [])],
        )
        answer = ikigai.run(f"sink {PREFIX}iki:store:graph-update graph={target}", stdin=update)
        if answer.ok:
            print(f"loaded:  {answer.text()}")
        else:
            failed += 1
            print(f"not loaded into {target}: {answer.text()}", file=sys.stderr)
            print(
                f"  loading needs urn:cap:store:write:graph:{target} and its read grant, which "
                "gonk's owner-only socket holds and a ledger grant does not: load from gonk's "
                "machine, or ask gonk's operator to grant both",
                file=sys.stderr,
            )
    root = cfg.repo / cfg.layout.get("queries", {}).get("root", ".gonk/queries")
    for query in sorted(root.glob(f"{HARNESS_PREFIX}*.rq")):
        text = query.read_text(encoding="utf-8")
        about = query_header(text)
        print(f"\n{query.stem}: {about.get('QUESTION', '')}")
        answer = graph_select(ikigai, text, cfg.ledger, target)
        if not answer.ok:
            failed += 1
            print(f"  could not ask it: {answer.text()}")
            continue
        columns, rows = tsv_rows(answer.out)
        if not rows:
            print(f"  none. {about.get('EMPTY', '')}".rstrip())
            continue
        widths = [max(len(c), *(len(r[i]) for r in rows)) for i, c in enumerate(columns)]
        print("  " + "  ".join(c.ljust(w) for c, w in zip(columns, widths, strict=True)).rstrip())
        for row in rows:
            print("  " + "  ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)).rstrip())
    return 1 if failed else 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gonk.py", description=__doc__.splitlines()[0])
    p.add_argument("--repo", help="the repository (default: found from the working directory)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="write what the flags say, then report what is missing")
    s.add_argument("--ledger", help="the ledger this repository's work lives in")
    s.add_argument("--socket", help="gonk's owner-only socket on this machine")
    s.add_argument("--quic", help="a remote gonk's QUIC door, quic://host:port")
    s.add_argument("--cert-dir", help="this machine's client certificate and gonk's server.crt")
    s.add_argument("--holder", help="the name this working tree claims under")
    s.add_argument("--face", help="print the gonk.face line serving faces/<name> (faces/README.md)")
    s.set_defaults(run=cmd_init)

    s = sub.add_parser("file", help="file a ledger item")
    s.add_argument("title")
    s.add_argument("--body")
    s.add_argument("--priority", type=int)
    s.add_argument("--labels")
    s.add_argument("--key", help="your own name for it: a second file with the key files nothing")
    s.set_defaults(run=cmd_file)

    s = sub.add_parser(
        "seed", help="file each open task of the changes in flight as a ledger item (idempotent)"
    )
    s.add_argument(
        "--dry-run", action="store_true", help="list what would be filed; ask gonk nothing"
    )
    s.set_defaults(run=cmd_seed)

    s = sub.add_parser("next", help="the ready set, ranked")
    s.set_defaults(run=cmd_next)

    s = sub.add_parser("claim", help="take an item, or renew this tree's lease on it")
    s.add_argument("item", type=item_reference)
    s.add_argument("--lease", default=DEFAULT_LEASE)
    s.add_argument(
        "--renew",
        action="store_true",
        help="renew only, never take (the default when this tree holds the item); "
        f"refused with exit {CONFLICT_EXIT} when the claim changed hands",
    )
    s.add_argument("--takeover-from", help="take over an EXPIRED lease from this holder")
    s.set_defaults(run=cmd_claim)

    s = sub.add_parser("release", help="hand an item back")
    s.add_argument("item", type=item_reference, nargs="?")
    s.add_argument("--note", help="why, recorded as a comment")
    s.set_defaults(run=cmd_release)

    s = sub.add_parser("report", help="post the evidence and hand the item back (a worker's end)")
    s.add_argument("item", type=item_reference)
    s.add_argument("--evidence", help="the URL that shows the work (required)")
    s.add_argument("--note")
    s.set_defaults(run=cmd_report)

    s = sub.add_parser(
        "reject",
        help="the evidence did not hold: send the item back with --redispatch, or --park it "
        "(a dispatcher's act)",
    )
    s.add_argument("item", type=item_reference)
    s.add_argument("--note", help="why the evidence did not hold (required)")
    where = s.add_mutually_exclusive_group()
    where.add_argument(
        "--redispatch",
        action="store_true",
        help="dispatch it again, to the worker: and agent: labels it carries (or --labels)",
    )
    where.add_argument(
        "--park",
        action="store_true",
        help="take its worker: labels off, so no worker is offered it (it waits on a person)",
    )
    s.add_argument(
        "--dispatch-note",
        help="the note of the new dispatch (default: do the fixes the reject note asks for, on "
        "the same pull request's branch, then hand back)",
    )
    s.add_argument("--labels", help="with --redispatch: the routing labels, as dispatch --labels")
    s.add_argument(
        "--as",
        dest="as_principal",
        help="with --redispatch: the principal the dispatch is from, as dispatch --as",
    )
    s.add_argument(
        "--allow-blocked",
        action="store_true",
        help="with --redispatch: dispatch although an open item blocks it (needs --dispatch-note)",
    )
    priorities = s.add_mutually_exclusive_group()
    priorities.add_argument(
        "--priority", type=int, help="with --redispatch: priority assigned only if absent (3)"
    )
    priorities.add_argument(
        "--keep-unprioritized",
        action="store_true",
        help="with --redispatch: leave missing priority unchanged, with a warning",
    )
    s.add_argument(
        "--status-item",
        type=item_reference,
        action="append",
        help="with --redispatch: a worker status item to check the repository against",
    )
    s.set_defaults(run=cmd_reject)

    s = sub.add_parser(
        "dispatch",
        help="route an item to the pool or a worker: labels and a dispatch it checks "
        "(a dispatcher's act)",
    )
    s.add_argument("item", type=item_reference)
    s.add_argument(
        "--labels",
        help="the routing labels: agent:<kind> sends it to the pool (worker:pool, any free loop "
        "running that agent); add worker:<name> to pin it, or worker:mac for macOS-only work",
    )
    s.add_argument(
        "--as",
        dest="as_principal",
        help="the principal the dispatch is from; required over the socket, which names nobody",
    )
    s.add_argument(
        "--allow-blocked",
        action="store_true",
        help="dispatch although an open item blocks it (needs --note)",
    )
    priorities = s.add_mutually_exclusive_group()
    priorities.add_argument(
        "--priority", type=int, default=3, help="priority assigned only if absent (default: 3)"
    )
    priorities.add_argument(
        "--keep-unprioritized",
        action="store_true",
        help="leave missing priority unchanged, with a warning",
    )
    s.add_argument("--note", help="why, recorded in the dispatch comment")
    s.add_argument(
        "--status-item",
        type=item_reference,
        action="append",
        help="a worker status item to check the repository against (repeatable; default: "
        "discovered through worker-status:<name>; also accepts `status_items` in .gonk/gonk.toml)",
    )
    s.set_defaults(run=cmd_dispatch)

    s = sub.add_parser("close", help="close an item, with evidence (the dispatcher's act)")
    s.add_argument("item", type=item_reference)
    s.add_argument(
        "--evidence",
        action="append",
        default=[],
        help="an IRI that shows it is done (required; repeatable)",
    )
    s.add_argument("--reason", default="done", choices=CLOSE_REASONS)
    s.add_argument("--note")
    s.add_argument(
        "--require-green",
        action=argparse.BooleanOptionalAction,
        help="require merged GitHub PRs with green checks and successful Actions runs",
    )
    s.add_argument(
        "--require-check",
        action="append",
        default=[],
        help="run a command with the item number and all evidence IRIs (repeatable, no shell)",
    )
    s.set_defaults(run=cmd_close)

    s = sub.add_parser(
        "findings",
        help="file the findings of a review job's latest hand-back (a dispatcher's act)",
    )
    s.add_argument("item", type=item_reference)
    s.add_argument(
        "--close",
        action="store_true",
        help="then close the job, with each finding's IRI as the evidence",
    )
    s.set_defaults(run=cmd_findings)

    s = sub.add_parser("status", help="does this working tree hold a live claim?")
    s.set_defaults(run=cmd_status)

    s = sub.add_parser(
        "harness",
        help="load this repository's harness and this tree's firings into gonk; ask its coverage",
    )
    s.add_argument(
        "--no-load", action="store_true", help="ask the questions of what gonk already holds"
    )
    s.set_defaults(run=cmd_harness)
    return p


def main(argv: list[str] | None = None, make_ikigai=Ikigai) -> int:
    args = parser().parse_args(argv)
    args.argv = list(sys.argv[1:] if argv is None else argv)
    try:
        repo = Path(args.repo).resolve() if args.repo else find_repo(Path.cwd())
        if not (repo / ".gonk" / "layout.toml").is_file():
            raise ConfigError(f"{repo} has no .gonk/layout.toml")
        cfg = load(repo)
        references = [getattr(args, "item", None), *(getattr(args, "status_item", None) or [])]
        if any(isinstance(ref, str) for ref in references):
            need(cfg, "ledger", "target")
            ikigai = make_ikigai(cfg.target)
            if getattr(args, "item", None) is not None:
                args.item = resolve_item(cfg, ikigai, args.item)
            if getattr(args, "status_item", None):
                args.status_item = [resolve_item(cfg, ikigai, ref) for ref in args.status_item]
        return args.run(args, cfg, make_ikigai)
    except ConfigError as e:
        print(f"gonk.py: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
