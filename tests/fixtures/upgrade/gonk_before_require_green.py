"""A frozen cut of `tools/gonk.py` as it was before `close --require-green` existed.

Taken from ikigai-gonk-starter commit a88a3c27 (`tools/gonk.py`, the parent of the first
commit of ledger item 4829), and FROZEN: never update it to match the tool. It stands for an
older `tools/gonk.py` that does not know the `close_require_green` key, so that
`tests/test_close_evidence.py` can show what such a tool does with a newer `.gonk/gonk.toml`
without reading this repository's git history (CI checks out one commit).

Kept as they were in that commit: `read_toml` (the only place `gonk.toml` is parsed),
`target_from`, the keys `load` reads from `gonk.toml` and `local.toml`, `socket_author`,
`show`, `cmd_close`, and the command `close_item` writes. Cut, because they do not touch the
configuration or the close's write: the ledger and holder name checks, `layout.toml`, the
report-only branch of `evidence_note` and its harness firing, this tree's claim and its epoch,
and the `gh:` aliases a close registers. `main` keeps only the `close` subcommand, with the
flags it had then. What matters is unchanged: `load` reads named keys with `.get` and never
looks at any other key, so a key this tool does not know is ignored, not refused.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

PREFIX = "urn:iki:ledger:"
EVIDENCE_IRI_SHAPE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*:[^\s\x00-\x20\x7f<>"{}|\\^`]+$')
CLOSE_REASONS = ("done", "wontfix", "duplicate", "superseded", "audit-no-change")


class ConfigError(Exception):
    """A configuration file is malformed, or a flag or value is refused."""


def read_toml(path: Path) -> dict:
    """The table in `path`, or an empty one when the file does not exist."""
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e


@dataclass
class Target:
    socket: str | None = None
    quic: str | None = None
    cert_dir: str | None = None


@dataclass
class Config:
    repo: Path
    ledger: str | None
    target: Target | None
    holder: str | None

    def resource(self, name: str) -> str:
        return f"{PREFIX}iki:ledger:{self.ledger}:{name}"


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
    return Config(
        repo=repo,
        ledger=gonk.get("ledger"),
        target=target_from(local, str(repo / ".gonk" / "local.toml")),
        holder=local.get("holder"),
    )


def evidence_note(args, cfg: Config) -> str:
    evidence = args.evidence
    if not evidence or any(not v or not EVIDENCE_IRI_SHAPE.fullmatch(v) for v in evidence):
        raise ConfigError("--evidence is an absolute IRI")
    return "\n".join(f"Evidence: {value}" for value in evidence) + (
        f"\n\n{args.note.strip()}" if args.note else ""
    )


def socket_author(cfg: Config) -> str:
    if cfg.holder and cfg.target and cfg.target.socket:
        return f" author={cfg.holder}"
    return ""


def show(answer) -> int:
    sys.stdout.write(answer.out)
    sys.stderr.write(answer.err)
    if answer.ok:
        return 0
    return 3 if answer.conflict else 1


def cmd_close(args, cfg: Config, make_ikigai) -> int:
    note = evidence_note(args, cfg)
    return close_item(cfg, make_ikigai(cfg.target), args.item, args.reason, args.evidence, note)


def close_item(cfg: Config, ikigai, number: int, reason: str, evidence: list[str], note: str):
    command = f"sink {cfg.resource('close')} item={number} reason={reason}" + socket_author(cfg)
    command += "".join(f" evidence={json.dumps(iri, ensure_ascii=False)}" for iri in evidence)
    return show(ikigai.run(command, stdin=note))


def main(argv: list[str], make_ikigai) -> int:
    parser = argparse.ArgumentParser(prog="gonk.py")
    parser.add_argument("--repo", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("close")
    s.add_argument("item", type=int)
    s.add_argument("--evidence", action="append", default=[])
    s.add_argument("--reason", default="done", choices=CLOSE_REASONS)
    s.add_argument("--note")
    args = parser.parse_args(argv)
    try:
        return cmd_close(args, load(args.repo), make_ikigai)
    except ConfigError as e:
        print(f"gonk.py: {e}", file=sys.stderr)
        return 2
