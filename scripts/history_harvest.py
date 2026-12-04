#!/usr/bin/env python3
"""TrashPanda command harvester — shell history in, recipe candidates out.

The data half of the optional command-distill skill (skills/command-distill).
Reads shell history (zsh, bash, fish, or atuin's sqlite db), REDACTS anything
credential-shaped, folds what is new into a ledger at
<vault>/.commands/ledger.json, and prints the command shapes worth a recipe
in <vault>/commands/. The script supplies DATA; the agent judges and writes.

Why a ledger: history files rotate, get truncated, and get lost. Counts that
live only in ~/.bash_history die with it. The ledger is what lets a command
you run once a month still add up to "you keep running this".

Secrets: redaction happens here, before a line is stored or printed, so the
model never sees the raw history (Doctrine 6). It is heuristic and
over-redacts on purpose. The agent must never read the history file itself.

  history_harvest.py [vault] [--history=PATH ...] [--ignore=REGEX ...]
                     [--top=N] [--min-count=N] [--min-gnarly=N]
                     [--json] [--dry-run]
  history_harvest.py [vault] --filed=ID=commands/file.md   # recipe written
  history_harvest.py [vault] --skip=ID                     # not worth one

Vault root: argv, TRASHPANDA_VAULT, or ~/.hermes/memory-vault. Pure stdlib.
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import time

R = "<REDACTED>"
MAX_LEN = 600  # longer than this is a pasted blob or a heredoc, not a recipe
TAIL = 20
MAX_DAYS = 60

# Commands nobody needs reminding of. A line is dropped only when EVERY
# command in it is one of these, so `cat x | jq <gnarly>` survives.
TRIVIAL = set(
    "ls ll la l cd pwd clear exit history fg bg jobs which whoami date man echo cat less "
    "more vi vim nvim nano code open top htop z pushd popd true false bat tree exa eza "
    "touch mkdir rmdir cp mv rm source export alias unalias type reset".split()
)
WRAPPERS = set("sudo doas time nohup command noglob watch env exec".split())

_SECRET_KEY = (
    r"[\w.\-]*(?:pass(?:word|wd)?|secret|token|api[_\-]?key|auth|credential|"
    r"private[_\-]?key|access[_\-]?key|session[_\-]?key)[\w.\-]*"
)
_VALUE = r"(?:\"[^\"]*\"|'[^']*'|[^\s'\"&|;]+)"
REDACTIONS = [
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*", re.S), R),
    # scheme://user:pass@host
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.\-]*://)[^/\s:@'\"]+:[^/\s@'\"]+@"), r"\1" + R + "@"),
    # Authorization: ..., Cookie: ..., X-Api-Key: ...
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie|"
            r"x-[\w\-]*(?:key|token|auth|secret)[\w\-]*)(\s*:\s*)[^'\"]+"
        ),
        r"\1\2" + R,
    ),
    # FOO_TOKEN=x, --set adminPassword=x, password: x
    (re.compile(r"(?i)(%s\s*[=:]\s*)%s" % (_SECRET_KEY, _VALUE)), r"\1" + R),
    # --password x  (space-separated only after a flag: `gh auth login` is not a secret)
    (re.compile(r"(?i)((?<![\w\-])--?%s\s+)%s" % (_SECRET_KEY, _VALUE)), r"\1" + R),
    (re.compile(r"(--from-literal[=\s]+[^\s=]+=)%s" % _VALUE), r"\1" + R),
    (re.compile(r"((?:\s-u|--user)[=\s]+[^\s:'\"]+:)[^\s'\"]+"), r"\1" + R),
    (re.compile(r"(\b(?:login|sshpass)\b.*?\s-p\s*)%s" % _VALUE), r"\1" + R),
    (re.compile(r"(\b(?:mysql|mariadb|mysqldump|mysqladmin)\b.*?\s-p)[^\s'\"]+"), r"\1" + R),
    # well-known token formats
    (
        re.compile(
            r"\b(?:A[KS]IA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|"
            r"glpat-[\w\-]{20,}|xox[abeprs]-[\w\-]{10,}|sk-[\w\-]{20,}|"
            r"eyJ[\w\-]{8,}\.[\w\-]{8,}\.[\w\-]{8,})"
        ),
        R,
    ),
]
_BLOB = re.compile(r"(?<![\w/+=.\-])[A-Za-z0-9+/=_\-]{32,}(?![\w/+=.\-])")


def _blob(m):
    """Redact long random-looking runs; leave paths and kebab-case names."""
    s = m.group(0)
    body = s.rstrip("=")
    if not (re.search(r"\d", body) and re.search(r"[A-Za-z]", body)):
        return s
    seps = sum(body.count(c) for c in "/_-")
    hexish = re.fullmatch(r"[0-9a-fA-F]+", body)
    mixed = re.search(r"[a-z]", body) and re.search(r"[A-Z]", body)
    if hexish or seps == 0 or (mixed and seps <= len(body) / 12):
        return R
    return s


def redact(cmd):
    for pat, repl in REDACTIONS:
        cmd = pat.sub(repl, cmd)
    return _BLOB.sub(_blob, cmd)


# ---------------------------------------------------------------- parsing

_ZSH = re.compile(r"^: (\d+):\d+;(.*)$", re.S)
_BASH_TS = re.compile(r"^#(\d{9,11})$")
_FISH = re.compile(r"^- cmd: (.*)\n(?:  when: (\d+))?", re.M)


def parse(text):
    """History text -> [(ts or None, command)], oldest first."""
    if text.startswith("- cmd: "):
        return [
            (int(ts) if ts else None, cmd.replace("\\n", " ").replace("\\\\", "\\"))
            for cmd, ts in _FISH.findall(text)
        ]
    out, ts, buf = [], None, None
    for line in text.splitlines():
        if buf is not None:
            buf += "\n" + line  # zsh continues a multi-line entry after a trailing backslash
        else:
            m = _ZSH.match(line)
            if m:
                ts, line = int(m.group(1)), m.group(2)
            elif _BASH_TS.match(line):
                ts = int(line[1:])
                continue
            buf = line
        if buf.endswith("\\"):
            buf = buf[:-1]
            continue
        out.append((ts, buf))
        ts, buf = None, None
    if buf:
        out.append((ts, buf))
    return out


def read_source(path):
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"SQLite format 3"):  # atuin: only commands that succeeded
        try:
            con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
            rows = con.execute(
                "select timestamp, command from history "
                "where exit = 0 and deleted_at is null order by timestamp"
            ).fetchall()
            con.close()
        except sqlite3.Error as e:
            print("skipping %s: %s" % (path, e), file=sys.stderr)
            return []
        return [(int(ts) // 10**9, cmd) for ts, cmd in rows if cmd]
    with open(path, encoding="utf-8", errors="replace") as f:
        return parse(f.read())


def default_sources():
    home = os.path.expanduser("~")
    atuin = os.path.join(home, ".local", "share", "atuin", "history.db")
    if os.path.exists(atuin):
        return [atuin]  # atuin mirrors the shell's own file; reading both counts twice
    found = []
    for p in (
        os.environ.get("HISTFILE"),
        os.path.join(os.environ.get("ZDOTDIR") or home, ".zsh_history"),
        os.path.join(home, ".bash_history"),
        os.path.join(home, ".local", "share", "fish", "fish_history"),
    ):
        if p and os.path.isfile(p) and os.path.realpath(p) not in found:
            found.append(os.path.realpath(p))
    return found


# ----------------------------------------------------------------- shapes

_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_WORD = re.compile(r"^[a-z][a-z0-9\-]*$")


def segments(cmd):
    """Split a line into its simple commands (on | && || ;)."""
    try:
        lex = shlex.shlex(cmd.replace(R, "REDACTED"), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:  # unbalanced quotes
        toks = cmd.split()
    segs = [[]]
    for t in toks:
        if t and set(t) <= set("|&;"):
            segs.append([])
        elif not (t and set(t) <= set("()<>&")):
            segs[-1].append(t)
    return [s for s in segs if s]


def analyse(cmd):
    """-> (tool, shape, complexity, trivial). The shape is the command with its
    values dropped: tool, subcommand words and flag names. Runs that differ
    only in a namespace or a version share a shape."""
    shapes, tools, flags_total = [], [], 0
    for seg in segments(cmd):
        while seg and (seg[0] in WRAPPERS or _ASSIGN.match(seg[0])):
            seg = seg[1:]
        if not seg:
            continue
        tool = os.path.basename(seg[0])
        words, flags, after_flag = [], set(), False
        for t in seg[1:]:
            if t.startswith("-") and len(t) > 1:
                flags.add(t.split("=", 1)[0])
                after_flag = "=" not in t
                continue
            if not after_flag and len(words) < 2 and _WORD.match(t):
                words.append(t)
            after_flag = False
        tools.append(tool)
        flags_total += len(flags)
        shapes.append(" ".join([tool] + words + sorted(flags)))
    if not tools:
        return None, None, 0, True
    complexity = flags_total + (len(tools) - 1) + (1 if len(cmd) > 100 else 0)
    return tools[0], " | ".join(shapes), complexity, all(t in TRIVIAL for t in tools)


def shape_id(shape):
    return hashlib.sha1(shape.encode()).hexdigest()[:8]


# ----------------------------------------------------------------- ledger


def vault_root(arg):
    return os.path.expanduser(
        arg
        or os.environ.get("TRASHPANDA_VAULT")
        or os.path.join("~", ".hermes", "memory-vault")
    )


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            ledger = json.load(f)
    except FileNotFoundError:
        ledger = {}
    for key in ("sources", "commands", "shapes"):
        ledger.setdefault(key, {})
    ledger["version"] = 1
    return ledger


def save(path, ledger):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + "-tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def unseen(src, entries, now):
    """The entries this source has gained since the last run, each with a time.

    Timestamped history resumes after the newest time seen. Plain history has
    no clock, so resume after the last TAIL entries seen (by hash: the ledger
    never holds a raw line); if they are gone (rotated, lost) take everything
    and overcount a little rather than miss it."""
    if any(ts for ts, _ in entries):
        cursor, last, fresh = src.get("ts", -1), 0, []
        for ts, cmd in entries:
            last = ts or last
            if cursor < last <= now + 86400:
                fresh.append((last, cmd))
        src["ts"] = max([cursor] + [ts for ts, _ in fresh])
        return fresh
    hashes = [hashlib.sha1(cmd.encode("utf-8", "replace")).hexdigest()[:12] for _, cmd in entries]
    tail, start = src.get("tail") or [], 0
    if tail:
        for i in range(len(hashes), len(tail) - 1, -1):
            if hashes[i - len(tail) : i] == tail:
                start = i
                break
    src["tail"] = hashes[-TAIL:] or tail
    return [(now, cmd) for _, cmd in entries[start:]]


def ingest(ledger, source, entries, now, ignore=()):
    added = 0
    for ts, raw in unseen(ledger["sources"].setdefault(source, {}), entries, now):
        cmd = " ".join(redact(raw).split())
        if not cmd or len(cmd) > MAX_LEN or any(p.search(cmd) for p in ignore):
            continue
        if analyse(cmd)[3]:
            continue
        rec = ledger["commands"].setdefault(cmd, {"n": 0, "first": ts, "last": ts, "days": []})
        rec["n"] += 1
        rec["first"], rec["last"] = min(rec["first"], ts), max(rec["last"], ts)
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        if day not in rec["days"]:
            rec["days"] = sorted(rec["days"] + [day])[-MAX_DAYS:]
        added += 1
    return added


def candidates(ledger, min_count=5, min_gnarly=2):
    groups = {}
    for cmd, rec in ledger["commands"].items():
        tool, shape, cx, _ = analyse(cmd)
        if not shape:
            continue
        g = groups.setdefault(shape, {"tool": tool, "shape": shape, "complexity": cx, "v": []})
        g["v"].append((rec["last"], rec["n"], cmd, rec["first"], rec["days"]))
    out = []
    for shape, g in groups.items():
        sid = shape_id(shape)
        disp = ledger["shapes"].get(sid, {})
        variants = g.pop("v")
        runs = sum(v[1] for v in variants)
        days = set(d for v in variants for d in v[4])
        if disp.get("skip"):
            continue
        if disp.get("filed"):
            # Already a recipe: resurface only for a spelling it has not seen.
            variants = [v for v in variants if v[3] > disp["at"]]
            if not variants:
                continue
            g["status"], g["filed"] = "UPDATED", disp["filed"]
        elif runs >= min_count or (g["complexity"] >= 3 and runs >= min_gnarly):
            g["status"] = "NEW"
        else:
            continue
        variants.sort(reverse=True)
        g.update(
            id=sid,
            runs=runs,
            days=len(days),
            last=time.strftime("%Y-%m-%d", time.localtime(max(v[0] for v in variants))),
            variants=[{"runs": v[1], "command": v[2]} for v in variants[:3]],
        )
        g["score"] = 3 * g["complexity"] + 2 * min(len(days), 10) + min(runs, 20)
        out.append(g)
    out.sort(key=lambda g: (g["status"] != "UPDATED", -g["score"], g["shape"]))
    return out


# -------------------------------------------------------------------- cli


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("vault", nargs="?")
    ap.add_argument("--history", action="append", default=[], metavar="PATH")
    ap.add_argument("--ignore", action="append", default=[], metavar="REGEX")
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--min-count", type=int, default=5)
    ap.add_argument("--min-gnarly", type=int, default=2)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="report without updating the ledger")
    ap.add_argument("--filed", action="append", default=[], metavar="ID=commands/FILE.md")
    ap.add_argument("--skip", action="append", default=[], metavar="ID")
    args = ap.parse_args(argv)

    root = vault_root(args.vault)
    path = os.path.join(root, ".commands", "ledger.json")
    ledger = load(path)
    now = int(time.time())

    if args.filed or args.skip:
        for item in args.filed:
            sid, _, rel = item.partition("=")
            if not os.path.isfile(os.path.join(root, rel)):
                print("no such recipe: %s" % rel, file=sys.stderr)
                return 1
            ledger["shapes"][sid] = {"filed": rel, "at": now}
        for sid in args.skip:
            ledger["shapes"][sid] = {"skip": True, "at": now}
        save(path, ledger)
        print("recorded: %d filed, %d skipped" % (len(args.filed), len(args.skip)))
        return 0

    sources = [os.path.realpath(os.path.expanduser(p)) for p in args.history] or default_sources()
    if not sources:
        print("no shell history found; pass --history=PATH", file=sys.stderr)
        return 1
    ignore = [re.compile(p) for p in args.ignore]
    added = 0
    for src in sources:
        try:
            added += ingest(ledger, src, read_source(src), now, ignore)
        except OSError as e:
            print("skipping %s: %s" % (src, e), file=sys.stderr)
    if not args.dry_run:
        save(path, ledger)

    found = candidates(ledger, args.min_count, args.min_gnarly)
    shown = found[: args.top]
    if args.json:
        json.dump({"added": added, "candidates": shown}, sys.stdout, indent=1)
        print()
        return 0
    print(
        "sources: %d | new commands this run: %d | ledger: %d distinct | candidates: %d%s"
        % (
            len(sources),
            added,
            len(ledger["commands"]),
            len(found),
            " (showing %d)" % len(shown) if len(shown) < len(found) else "",
        )
    )
    for g in shown:
        where = " -> " + g["filed"] if g.get("filed") else ""
        print(
            "\n[%s] %s%s  runs=%d days=%d last=%s\n  shape: %s"
            % (g["id"], g["status"], where, g["runs"], g["days"], g["last"], g["shape"])
        )
        for v in g["variants"]:
            print("  %3dx  %s" % (v["runs"], v["command"]))
    if shown:
        print(
            "\nNext: write or update the recipe in commands/, then record each one:"
            "\n  --filed=ID=commands/<file>.md   or   --skip=ID"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
