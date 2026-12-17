#!/usr/bin/env python3
"""The scroll lab's data half: the synthetic corpus, the scenario plans, and the reading of traces.

Driven by Tools/scroll-lab.sh, whose head has the workflow. Five commands:

    scroll-lab.py seed <dir>                      a corpus: repositories, worktrees, bloom.sqlite
    scroll-lab.py plan <corpus.json> <out> WxH    the steps one run performs, in order
    scroll-lab.py analyse <trace.ndjson>          one run, judged: metrics and broken invariants
    scroll-lab.py report <runs dir>               every run, as a table, compared across builds
    scroll-lab.py stream-report <runs dir>        StreamProbe's reports from `scroll-lab.sh stream`

Every string in the corpus is generated here. Nothing is read from a real session, and nothing a
run writes leaves the lab's own temporary directory.

The database is written at schema version zero, which is the first migration's tables and nothing
else. Every revision under comparison has those tables unchanged and migrates forward from there
on open, exactly as an old install would, so one corpus serves a revision from before the
transcript was a table and one from this morning.
"""
import json
import os
import random
import re
import sqlite3
import statistics
import struct
import subprocess
import sys
import uuid
import zlib
from pathlib import Path

COMPACT = dict(separators=(",", ":"))
WORDS = (
    "anchor buffer column cursor delta frame glyph height index layout margin offset "
    "pane query render row scroll table token viewport window wrap budget cache entry "
    "history marker origin reader session spacing thread trace value width"
).split()
SCHEMA_V0 = """
CREATE TABLE repos (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
  default_branch TEXT NOT NULL DEFAULT 'main', accent TEXT NOT NULL DEFAULT '4C8DF6',
  sort_order INTEGER NOT NULL DEFAULT 0, collapsed INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE workspaces (id TEXT PRIMARY KEY, repo_id TEXT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
  name TEXT NOT NULL, branch TEXT NOT NULL, path TEXT NOT NULL, base_branch TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active', setup_state TEXT NOT NULL DEFAULT 'pending',
  setup_log TEXT NOT NULL DEFAULT '', sort_order INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
  last_activity_at REAL NOT NULL, archived_at REAL, additions INTEGER NOT NULL DEFAULT 0,
  deletions INTEGER NOT NULL DEFAULT 0, changed_files INTEGER NOT NULL DEFAULT 0,
  unread INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0);
CREATE INDEX workspaces_repo ON workspaces(repo_id, state);
CREATE TABLE sessions (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  title TEXT NOT NULL, agent_session_id TEXT, model TEXT NOT NULL DEFAULT 'opus',
  effort TEXT NOT NULL DEFAULT 'high', permission_mode TEXT NOT NULL DEFAULT 'acceptEdits',
  state TEXT NOT NULL DEFAULT 'idle', sort_order INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
  updated_at REAL NOT NULL, archived_at REAL, last_read_seq INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0, context_tokens INTEGER NOT NULL DEFAULT 0);
CREATE INDEX sessions_workspace ON sessions(workspace_id);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, seq INTEGER NOT NULL,
  kind TEXT NOT NULL, payload BLOB NOT NULL, created_at REAL NOT NULL, duration_ms INTEGER, ref_id TEXT);
CREATE INDEX messages_session ON messages(session_id, seq);
CREATE INDEX messages_ref ON messages(session_id, ref_id);
"""
FIRST_MARK, LAST_MARK = "LABFIRST", "LABLAST"


# MARK: - Corpus

class Conversation:
    """One session's rows, in order, as the stream-json payloads Claude Code writes."""

    def __init__(self, name, seed):
        self.name = name
        self.rows = []
        self.random = random.Random(seed)
        self.tool_count = 0
        self.unread_from = None
        self.edited = []
        # (start seq, result seq, paths edited) for every turn that gets a checkpoint.
        self.turns = []

    def words(self, count):
        return " ".join(self.random.choice(WORDS) for _ in range(count))

    def sentence(self, count=14):
        text = self.words(count)
        return text[0].upper() + text[1:] + "."

    def paragraph(self, sentences=5):
        return " ".join(self.sentence(self.random.randint(9, 20)) for _ in range(sentences))

    def add(self, kind, payload, ref=None):
        self.rows.append((kind, payload, ref))

    def user(self, text):
        self.add("user", {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})

    def assistant(self, text, parent=None):
        self.add("assistantText", {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": text}]}, **self.nesting(parent)})

    def thinking(self, parent=None):
        self.add("thinking", {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": self.paragraph(2), "signature": "lab"}]}, **self.nesting(parent)})

    def tool(self, name="Bash", parent=None, output_lines=6, finished=True):
        self.tool_count += 1
        ref = f"toolu_lab{self.name}{self.tool_count:06d}"
        inputs = {
            "Bash": {"command": f"swift build --target {self.random.choice(WORDS)}", "description": self.sentence(5)},
            "Read": {"file_path": f"/tmp/lab/{self.random.choice(WORDS)}.swift"},
            "Grep": {"pattern": self.random.choice(WORDS), "path": "Sources"},
            "Edit": {"file_path": f"/tmp/lab/{self.random.choice(WORDS)}.swift",
                     "old_string": self.words(8), "new_string": self.words(9)},
        }.get(name, {"query": self.words(4)})
        if name == "Edit":
            self.edited.append(inputs["file_path"])
        self.add("toolUse", {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": ref, "name": name, "input": inputs}]}, **self.nesting(parent)}, ref)
        if finished:
            self.tool_result(ref, parent, output_lines)
        return ref

    def tool_result(self, ref, parent=None, output_lines=3):
        output = "\n".join(self.words(10) for _ in range(output_lines))
        self.add("toolResult", {"type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": ref, "type": "tool_result", "content": output, "is_error": False}]},
            **self.nesting(parent)}, ref)

    def result(self):
        self.add("result", {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 42000,
                            "duration_api_ms": 1, "num_turns": 1, "result": "Done.", "session_id": "lab",
                            "total_cost_usd": 0.0, "usage": {"input_tokens": 1, "output_tokens": 1}})

    @staticmethod
    def nesting(parent):
        if not parent:
            return {"parent_tool_use_id": None}
        return {"parent_tool_use_id": parent, "agent_id": f"a{parent[-8:]}",
                "subagent_type": "general-purpose", "task_description": "Lab task"}

    def open(self):
        self.add("system", {"type": "system", "subtype": "init", "cwd": "/tmp/lab", "session_id": "lab",
                            "tools": ["Bash"], "model": "claude-opus-5-5", "permissionMode": "acceptEdits"})
        self.user(f"{FIRST_MARK} {self.name}. " + self.sentence())

    def close(self):
        self.assistant(self.paragraph(2) + f"\n\n{LAST_MARK} {self.name}.")
        self.result()


def markdown_answer(conversation):
    c = conversation
    table = ["| " + " | ".join(c.words(1) for _ in range(5)) + " |", "|" + "---|" * 5]
    table += ["| " + " | ".join(c.words(2) for _ in range(5)) + " |" for _ in range(8)]
    wide = "\n".join("let " + "_".join(c.words(3).split()) + " = " + " + ".join(c.words(28).split())
                     for _ in range(10))
    return "\n\n".join([
        f"## {c.sentence(4)[:-1]}", c.paragraph(3),
        "\n".join(f"- **{c.words(2)}**: {c.sentence(10)}" for _ in range(5)),
        "\n".join(table), "```swift\n" + wide + "\n```",
        "> " + c.sentence(18), f"Use `{c.words(1)}()` and `{c.words(1)}` together. " + c.paragraph(2),
        "1. " + c.sentence(8) + "\n2. " + c.sentence(9) + "\n3. " + c.sentence(7),
    ])


def corpus_court(c):
    c.open()
    c.assistant(c.paragraph(2))
    c.result()
    c.user(c.sentence())
    c.close()


def corpus_texte(c, turns=40):
    c.open()
    for turn in range(turns):
        if turn:
            c.user(" ".join(c.sentence() for _ in range(c.random.randint(1, 3))))
        c.assistant("\n\n".join(c.paragraph(c.random.randint(3, 6)) for _ in range(c.random.randint(3, 7))))
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_markdown(c, turns=25):
    c.open()
    for turn in range(turns):
        if turn:
            c.user(c.sentence())
        c.assistant(markdown_answer(c))
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_sousagents(c, agents=6, nested=120, tail=450):
    """Top level turns that each hand their work to a subagent, whose rows the main transcript draws
    as almost nothing. The live end is one long subagent run, the shape that made the end shorter
    than a pane in yesterday's fix."""
    c.open()
    for _ in range(agents):
        c.assistant(c.paragraph(2))
        agent = c.tool("Agent", finished=False)
        for _ in range(nested):
            c.thinking(parent=agent)
            c.tool("Bash", parent=agent, output_lines=2)
        c.tool_result(agent)
        c.assistant(c.paragraph(3))
        c.result()
        c.user(c.sentence())
    agent = c.tool("Agent", finished=False)
    for step in range(tail):
        c.thinking(parent=agent)
        c.tool("Bash", parent=agent, output_lines=1)
        c.add("system", {"type": "system", "subtype": "task_progress", "task_id": "t", "tool_use_id": agent,
                         "description": "Lab progress", "usage": {"total_tokens": step, "tool_uses": step,
                                                                  "duration_ms": step}})
    c.tool_result(agent)
    c.close()


def corpus_geante(c):
    c.open()
    c.assistant(c.paragraph(3))
    c.result()
    c.user(c.sentence())
    c.assistant("\n\n".join(markdown_answer(c) for _ in range(30)))
    c.result()
    c.user(c.sentence())
    c.close()


def corpus_outils(c, turns=40):
    c.open()
    for turn in range(turns):
        if turn:
            c.user(c.sentence())
        for _ in range(c.random.randint(12, 24)):
            c.tool(c.random.choice(["Bash", "Read", "Grep", "Edit"]), output_lines=c.random.randint(2, 30))
        c.assistant(c.paragraph(2))
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_longue(c, turns=155):
    """The size of a real working day with an agent, about four thousand rows of tool runs and
    answers, so the cost of a pass over every row shows while an agent writes."""
    c.open()
    for turn in range(turns):
        if turn:
            c.user(c.sentence())
        if turn % 3:
            for _ in range(c.random.randint(12, 24)):
                c.tool(c.random.choice(["Bash", "Read", "Grep", "Edit"]), output_lines=c.random.randint(2, 30))
            c.assistant(c.paragraph(2))
        else:
            c.assistant("\n\n".join(c.paragraph(c.random.randint(3, 6)) for _ in range(c.random.randint(2, 5))))
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_pieces(c, worktree, turns=16):
    c.open()
    for turn in range(turns):
        names = []
        for index in range(1 + turn % 3):
            relative = f".bloom/attachments/LAB{turn:03d}/shot-{index}.png"
            write_png(Path(worktree, relative), 900 + 37 * index, 560 + 23 * turn, turn + index)
            names.append(relative)
        c.user(c.sentence() + "\n\nAttached files:\n" + "\n".join(f"- {name}" for name in names))
        c.assistant("\n\n".join(c.paragraph(4) for _ in range(3)))
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_fleuve(c, turns=450):
    """Past the live end's window of 1,200 rows in rows that all draw, so history is windowed,
    trimmed and grown with real heights rather than with subagent rows that draw nothing."""
    c.open()
    for turn in range(turns):
        if turn:
            c.user(c.sentence(c.random.randint(6, 18)))
        c.assistant(c.paragraph(c.random.randint(1, 3)))
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_fichiers(c, turns=30):
    """Short turns that each edit a few files, with the snapshots Bloom reads a footer's files
    from, so several footers on the first screen list them once git has answered."""
    c.open()
    for turn in range(turns):
        if turn:
            c.user(c.sentence())
        start, edited = len(c.rows), len(c.edited)
        for _ in range(c.random.randint(1, 4)):
            c.tool("Edit", output_lines=1)
        c.assistant(c.paragraph(1))
        c.result()
        c.turns.append((start, len(c.rows), c.edited[edited:]))
    c.user(c.sentence())
    c.close()


def corpus_collee(c):
    """What a reader pastes into a prompt: an API response on one line and an image as base64,
    neither with a space or a block boundary to cut at, so the bubble is one row built whole."""
    c.open()
    c.assistant(c.paragraph(3))
    c.result()
    records = ",".join(f'{{"id":{index},"name":"{c.words(2)}","note":"{c.sentence(10)}"}}' for index in range(900))
    c.user("Voici la réponse de l'API :\n\n" + '{"data":[' + records + "]}")
    c.assistant(c.paragraph(2))
    c.result()
    log = "\n".join(f"2026-11-12 08:{index // 60 % 60:02d}:{index % 60:02d} INFO {c.sentence(8)}" for index in range(5_000))
    c.user("Le build échoue, voici le log :\n\n" + log)
    c.assistant(c.paragraph(2))
    c.result()
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    blob = "".join(c.random.choice(alphabet) for _ in range(240_000))
    c.user("curl -X POST https://api.example.test/upload -d 'image=data:image/png;base64," + blob + "'")
    c.assistant(c.paragraph(2))
    c.result()
    c.user(c.sentence())
    c.close()


def long_table(c):
    """Cells of one word beside cells of a sentence, so every row is as tall as its longest cell."""
    rows = ["| " + " | ".join([c.words(1), c.words(2), c.sentence(14), c.words(1)]) + " |" for _ in range(8)]
    return "\n".join(["| " + " | ".join(c.words(1) for _ in range(4)) + " |", "|" + "---|" * 4] + rows)


def wide_fence(c, lines=12):
    return "```swift\n" + "\n".join(f"let {c.words(1)}{index} = " + " + ".join(c.words(28).split())
                                    for index in range(lines)) + "\n```"


def nested_list(c):
    return "\n".join(f"- **{c.words(2)}**: {c.sentence(22)}\n  - {c.sentence(8)}\n  - {c.sentence(16)}" for _ in range(5))


def quoted_letter(c):
    """A draft quoted whole: short paragraphs and a list, whose rule takes any height it is offered."""
    paragraphs = [f"**{c.words(2)}** {c.sentence(24)}" for _ in range(7)]
    questions = "\n".join(f"{number}. {c.sentence(14)}" for number in (1, 2))
    return "\n>\n".join("> " + part.replace("\n", "\n> ") for part in [*paragraphs, questions, c.sentence(3)])


BLOCKS = {"tableaux": long_table, "clotures": wide_fence, "listes": nested_list, "citations": quoted_letter}


def block_answer(c, block, repeats=1):
    """An answer whose block stands between paragraphs, and ends it, where a gap under it shows."""
    return "\n\n".join(part for _ in range(repeats) for part in (c.paragraph(2), block(c), c.paragraph(2), block(c)))


def corpus_blocs(c, block, turns=14):
    """One kind of Markdown block, in answers of one row and, every third turn, cut into parts."""
    c.open()
    for turn in range(turns):
        if turn:
            c.user(c.sentence())
        c.assistant(block_answer(c, block, repeats=4 if turn % 3 == 2 else 1))
        c.tool("Bash")
        c.result()
    c.user(c.sentence())
    c.close()


def corpus_neuve(c):
    """A conversation just started: the prompt and nothing else yet."""
    c.add("system", {"type": "system", "subtype": "init", "cwd": "/tmp/lab", "session_id": "lab",
                     "tools": ["Bash"], "model": "claude-opus-5-5", "permissionMode": "acceptEdits"})
    c.user(f"{FIRST_MARK} {c.name}. " + c.sentence())


def corpus_nonlu(c):
    corpus_texte(c, turns=40)
    c.unread_from = len(c.rows) // 2


CORPORA = {
    "court": corpus_court,
    "texte": corpus_texte,
    "markdown": corpus_markdown,
    "sousagents": corpus_sousagents,
    "geante": corpus_geante,
    "outils": corpus_outils,
    "pieces": corpus_pieces,
    "nonlu": corpus_nonlu,
    "direct": lambda c: corpus_texte(c, turns=20),
    "fleuve": corpus_fleuve,
    "longue": corpus_longue,
    "enorme": lambda c: corpus_longue(c, turns=385),
    "fichiers": corpus_fichiers,
    "neuve": corpus_neuve,
    "collee": corpus_collee,
    # After the others: a corpus is seeded by its position, and a new one before them would change
    # the text every archived run was measured on.
    **{name: (lambda c, block=block: corpus_blocs(c, block)) for name, block in BLOCKS.items()},
    # Past `TranscriptLongAnswer.threshold` in one block, which is measured by its own cell only.
    "cloturelongue": lambda c: corpus_blocs(c, lambda c: wide_fence(c, lines=130), turns=4),
}


def write_png(path, width, height, seed):
    """A striped image, so a thumbnail has edges to draw, with no imaging library involved."""
    path.parent.mkdir(parents=True, exist_ok=True)
    colours = [(70 + seed * 13 % 150, 90, 160), (220, 180 - seed * 7 % 120, 90)]
    rows = b"".join(b"\x00" + bytes(colours[(y // 40) % 2]) * width for y in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 6))
                     + chunk(b"IEND", b""))


def git(*arguments, cwd, text=None):
    done = subprocess.run(["git", *arguments], cwd=cwd, check=True, capture_output=True, input=text, text=True)
    return done.stdout.strip()


def checkpoints(conversation, worktree, session_id):
    """Each turn's snapshots as Bloom keeps them, a commit under `refs/bloom/checkpoints/<id>/worktree`
    for before and after, and the records the footer matches to its result row by `endSeq`."""
    blobs, records = {}, []

    def snapshot():
        listing = "".join(f"100644 blob {blob}\t{name}\n" for name, blob in sorted(blobs.items()))
        tree = git("mktree", cwd=worktree, text=listing)
        commit = git("-c", "user.name=Scroll Lab", "-c", "user.email=lab@example.test",
                     "commit-tree", tree, "-m", "Lab snapshot", cwd=worktree)
        identifier = str(uuid.UUID(int=conversation.random.getrandbits(128), version=4))
        git("update-ref", f"refs/bloom/checkpoints/{identifier}/worktree", commit, cwd=worktree)
        return {"id": identifier, "sessionID": session_id, "createdAt": 814000000.0, "indexWasPresent": True}

    for start, end, paths in conversation.turns:
        before = snapshot()
        for path in paths:
            name = Path(path).name
            blobs[name] = git("hash-object", "-w", "--stdin", cwd=worktree, text=conversation.paragraph(2) + "\n")
        records.append({"id": before["id"], "sessionID": session_id, "startSeq": start, "endSeq": end,
                        "before": before, "after": snapshot()})
    return json.dumps(records, **COMPACT)


def seed(directory):
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    repo = root / "repo"
    repo.mkdir()
    git("init", "-b", "main", cwd=repo)
    (repo / "README.md").write_text("Scroll lab fixture.\n")
    git("add", ".", cwd=repo)
    git("-c", "commit.gpgsign=false", "-c", "user.name=Scroll Lab", "-c", "user.email=lab@example.test",
        "commit", "-m", "Fixture", cwd=repo)
    database = sqlite3.connect(root / "bloom.sqlite")
    database.executescript(SCHEMA_V0)
    database.execute("PRAGMA user_version = 0")
    now = 1792600000.0
    repo_id = "LAB-REPO-0000"
    database.execute("insert into repos (id, name, path, created_at) values (?,?,?,?)",
                     (repo_id, "Scroll Lab", str(repo), now))
    manifest = {"root": str(root), "corpora": {}}
    for order, (name, build) in enumerate(CORPORA.items()):
        worktree = root / "worktrees" / name
        git("worktree", "add", "-b", f"lab-{name}", str(worktree), cwd=repo)
        workspace_id, session_id = f"LAB-WS-{name.upper()}", f"LAB-SESSION-{name.upper()}"
        conversation = Conversation(name, seed=order)
        if build is corpus_pieces:
            build(conversation, worktree)
        else:
            build(conversation)
        database.execute(
            "insert into workspaces (id, repo_id, name, branch, path, base_branch, state, setup_state, sort_order,"
            " created_at, last_activity_at) values (?,?,?,?,?,?,?,?,?,?,?)",
            (workspace_id, repo_id, name, f"lab-{name}", str(worktree), "main", "active", "done", order, now, now))
        for seq, (kind, payload, ref) in enumerate(conversation.rows, start=1):
            database.execute(
                "insert into messages (session_id, seq, kind, payload, created_at, ref_id) values (?,?,?,?,?,?)",
                (session_id, seq, kind, json.dumps(payload, **COMPACT).encode(), now + seq, ref))
        last_seq = len(conversation.rows)
        if conversation.turns:
            database.execute("create table if not exists settings (key text primary key, value text not null)")
            database.execute("insert into settings (key, value) values (?,?)",
                             (f"turn.checkpoints.{session_id}", checkpoints(conversation, worktree, session_id)))
        read_seq = conversation.unread_from or last_seq
        database.execute(
            "insert into sessions (id, workspace_id, title, agent_session_id, state, created_at, updated_at,"
            " last_read_seq) values (?,?,?,?,?,?,?,?)",
            (session_id, workspace_id, f"Lab {name}", f"lab-agent-{name}", "idle", now, now, read_seq))
        manifest["corpora"][name] = {"workspace": workspace_id, "session": session_id, "rows": last_seq,
                                     "lastReadSeq": read_seq}
        if name in TABBED:
            side = Conversation(f"{name}side", seed=1000 + order)
            corpus_court(side)
            side_id = f"LAB-SIDE-{name.upper()}"
            for seq, (kind, payload, ref) in enumerate(side.rows, start=1):
                database.execute(
                    "insert into messages (session_id, seq, kind, payload, created_at, ref_id) values (?,?,?,?,?,?)",
                    (side_id, seq, kind, json.dumps(payload, **COMPACT).encode(), now + seq, ref))
            database.execute(
                "insert into sessions (id, workspace_id, title, agent_session_id, state, sort_order, created_at,"
                " updated_at, last_read_seq) values (?,?,?,?,?,?,?,?,?)",
                (side_id, workspace_id, f"Lab {name} side", f"lab-agent-{name}-side", "idle", 1, now, now,
                 len(side.rows)))
            manifest["corpora"][name]["side"] = side_id
    database.commit()
    database.close()
    (root / "corpus.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps({name: info["rows"] for name, info in manifest["corpora"].items()}))


# MARK: - Plans

LONG = ["texte", "markdown", "sousagents", "geante", "outils", "pieces", "collee"]
GESTURES = {
    "molette": {"kind": "wheel", "lines": 2, "burst": 1, "intervalMs": 60},
    "trackpad": {"kind": "trackpad", "flickPoints": 40, "flickFrames": 6, "momentumMs": 700, "pauseMs": 90},
    "frenetique": {"kind": "wheel", "lines": 9, "burst": 3, "intervalMs": 25},
}
CLIMBS = {"molette": ["texte", "sousagents"], "trackpad": LONG, "frenetique": ["markdown", "outils"]}
ALL_SCENARIOS = ["arrivee", "bascule", "molette", "trackpad", "frenetique", "saut", "redimension", "direct", "fleuve",
                 "direct-longue", "retour", "derive", "onglet", "neuve", "largeur", "vivant", "repli", "flux",
                 "flux-lecture", "clavier", "suivi", "sans-hauteur", "clic", "blocs"]
# A window this short leaves the transcript no height once the composer and the tab strip are laid
# out, which is what a pane picked before it has a height looks like.
NO_TRANSCRIPT_HEIGHT = 180
# Corpora whose workspace gets a second chat, so the pane can leave a conversation for another tab.
TABBED = ["outils", "longue", "markdown", "neuve"]


def plan(manifest_path, output, size, scenarios):
    corpora = json.loads(Path(manifest_path).read_text())["corpora"]
    width, height = (float(part) for part in size.split("x"))
    steps = []

    def step(kind, label, **fields):
        steps.append({"kind": kind, "label": label, **fields})

    def visit(name, label):
        step("select", label, workspace=corpora[name]["workspace"], session=corpora[name]["session"])

    def place(label, fraction):
        step("wheel", label, direction="up", lines=12, burst=1, intervalMs=16, fraction=fraction,
             until="fraction", timeoutMs=30000)

    if "arrivee" in scenarios:
        for name in corpora:
            visit(name, f"arrivee/{name}/select")
            step("rest", f"arrivee/{name}/rest", ms=2000)
            step("capture", f"arrivee/{name}/capture", ocr=[LAST_MARK])
    if "bascule" in scenarios:
        names = list(corpora)
        for where, fraction in (("fin", None), ("milieu", 0.5), ("haut", 0.0)):
            for name in ["texte", "markdown", "outils", "sousagents"]:
                other = names[(names.index(name) + 1) % len(names)]
                prefix = f"bascule-{where}/{name}"
                visit(name, f"{prefix}/select")
                if fraction is not None:
                    place(f"{prefix}/place", fraction)
                step("rest", f"{prefix}/rest-before", ms=1200)
                step("capture", f"{prefix}/leave")
                visit(other, f"{prefix}/away")
                visit(name, f"{prefix}/back")
                step("rest", f"{prefix}/rest-back", ms=1200)
                step("capture", f"{prefix}/return", compareTo=f"{prefix}/leave")
    for how in ("molette", "trackpad", "frenetique"):
        if how not in scenarios:
            continue
        kind, gesture = GESTURES[how]["kind"], {key: value for key, value in GESTURES[how].items() if key != "kind"}
        for name in CLIMBS[how]:
            visit(name, f"{how}/{name}/select")
            step("wheel", f"{how}/{name}/to-end", direction="down", lines=40, burst=1, intervalMs=16,
                 timeoutMs=20000, holdMs=600)
            step(kind, f"{how}/{name}/up", direction="up", **gesture, timeoutMs=240000)
            step("rest", f"{how}/{name}/rest-top", ms=1500)
            step("capture", f"{how}/{name}/top", ocr=[FIRST_MARK])
            step(kind, f"{how}/{name}/down", direction="down", **gesture, timeoutMs=240000)
            step("rest", f"{how}/{name}/rest-end", ms=1500)
            step("capture", f"{how}/{name}/end", ocr=[LAST_MARK])
    if "saut" in scenarios:
        for name in ["texte", "outils", "sousagents"]:
            visit(name, f"saut/{name}/select")
            step("wheel", f"saut/{name}/read-above", direction="up", lines=6, burst=1, intervalMs=30, until="count",
                 count=40, timeoutMs=10000)
            step("rest", f"saut/{name}/rest-above", ms=1000)
            step("jump", f"saut/{name}/jump")
            step("rest", f"saut/{name}/rest-end", ms=1500)
            step("capture", f"saut/{name}/end", ocr=[LAST_MARK])
    if "clavier" in scenarios:
        # A reader who clicked into an answer pages up with the keyboard, and has to stay there.
        for name in ["texte", "markdown"]:
            prefix = f"clavier/{name}"
            visit(name, f"{prefix}/select")
            step("jump", f"{prefix}/to-end")
            step("rest", f"{prefix}/rest-end", ms=1000)
            step("key", f"{prefix}/page-up", key="pageUp", count=3, intervalMs=300)
            step("rest", f"{prefix}/rest-up", ms=1500)
            step("key", f"{prefix}/page-down", key="pageDown", count=1, intervalMs=300)
            step("rest", f"{prefix}/rest-down", ms=1500)
            step("jump", f"{prefix}/back-to-end")
    if "redimension" in scenarios:
        for name in ["texte", "markdown"]:
            visit(name, f"redimension/{name}/select")
            place(f"redimension/{name}/place", 0.5)
            step("rest", f"redimension/{name}/rest-before", ms=1000)
            step("resize", f"redimension/{name}/narrow", width=width - 260, height=height)
            step("rest", f"redimension/{name}/rest-narrow", ms=1500)
            step("resize", f"redimension/{name}/wide", width=width, height=height)
            step("rest", f"redimension/{name}/rest-wide", ms=1500)
    if "fleuve" in scenarios:
        prefix = "fleuve/fleuve"
        visit("fleuve", f"{prefix}/select")
        step("rest", f"{prefix}/rest", ms=2000)
        step("capture", f"{prefix}/arrive", ocr=[LAST_MARK])
        for how in ("trackpad", "frenetique"):
            kind, gesture = GESTURES[how]["kind"], {key: value for key, value in GESTURES[how].items() if key != "kind"}
            step(kind, f"{how}/fleuve/up", direction="up", **gesture, timeoutMs=180000)
            step("rest", f"{how}/fleuve/rest-top", ms=1500)
            step("capture", f"{how}/fleuve/top", ocr=[FIRST_MARK])
            step(kind, f"{how}/fleuve/down", direction="down", **gesture, timeoutMs=180000)
            step("rest", f"{how}/fleuve/rest-end", ms=1500)
            step("capture", f"{how}/fleuve/end", ocr=[LAST_MARK])
        place("bascule-milieu/fleuve/place", 0.5)
        step("rest", "bascule-milieu/fleuve/rest-before", ms=1200)
        step("capture", "bascule-milieu/fleuve/leave")
        visit("texte", "bascule-milieu/fleuve/away")
        visit("fleuve", "bascule-milieu/fleuve/back")
        step("rest", "bascule-milieu/fleuve/rest-back", ms=1200)
        step("capture", "bascule-milieu/fleuve/return", compareTo="bascule-milieu/fleuve/leave")
    if "direct" in scenarios:
        live = corpora["direct"]
        visit("direct", "direct/direct/select")
        step("append", "direct/direct/start", session=live["session"], startSeq=live["rows"], intervalMs=350)
        step("rest", "direct/direct/follow", ms=4000)
        step("wheel", "direct/direct/read-above", direction="up", lines=6, burst=1, intervalMs=40, until="count",
             count=12, timeoutMs=10000)
        step("rest", "direct/direct/reading", ms=4000)
        step("appendStop", "direct/direct/stop")
        step("rest", "direct/direct/after", ms=1500)
    if "derive" in scenarios:
        for name in ["texte", "markdown", "outils", "fleuve", "sousagents"]:
            visit(name, f"derive/{name}/select")
            step("rest", f"derive/{name}/rest-before", ms=1500)
            step("drift", f"derive/{name}/drift", points=8, frames=240)
            step("rest", f"derive/{name}/rest-after", ms=1500)
            if name == "markdown":
                for points in (1, 16):
                    step("drift", f"derive/{name}/drift-{points}", points=points, frames=240)
                    step("rest", f"derive/{name}/rest-{points}", ms=1000)
    if "retour" in scenarios:
        # From the end, and from the middle, which is a place only the remembered row can restore.
        for name, fraction in [("longue", None), ("enorme", None), ("geante", None),
                               ("longue", 0.5), ("markdown", 0.5), ("geante", 0.5)]:
            prefix = f"retour/{name}" if fraction is None else f"retour-milieu/{name}"
            visit(name, f"{prefix}/select")
            if fraction is not None:
                place(f"{prefix}/place", fraction)
            step("rest", f"{prefix}/rest-before", ms=6000)
            step("capture", f"{prefix}/leave")
            # Two other workspaces, so this one's column is no longer kept and is built again.
            away, again = [other for other in ("texte", "markdown", "outils") if other != name][:2]
            visit(away, f"{prefix}/away")
            visit(again, f"{prefix}/away-again")
            visit(name, f"{prefix}/back")
            step("rest", f"{prefix}/rest-back", ms=1500)
            step("capture", f"{prefix}/return", compareTo=f"{prefix}/leave")
    if "onglet" in scenarios:
        # A chat left for another tab of the same workspace and picked again: the pane is rebuilt.
        for name, fraction in [(name, fraction) for name in TABBED for fraction in (0.5, 0.2)]:
            prefix = f"onglet-{int(fraction * 100)}/{name}"
            visit(name, f"{prefix}/select")
            place(f"{prefix}/place", fraction)
            step("rest", f"{prefix}/rest-before", ms=1200)
            step("capture", f"{prefix}/leave")
            step("select", f"{prefix}/away", workspace=corpora[name]["workspace"], session=corpora[name]["side"])
            visit(name, f"{prefix}/back")
            step("rest", f"{prefix}/rest-back", ms=1200)
            step("capture", f"{prefix}/return", compareTo=f"{prefix}/leave")
    if "neuve" in scenarios:
        # A new chat read once, left for the other tab while the agent writes, and picked again.
        live = corpora["neuve"]
        visit("neuve", "neuve/neuve/select")
        step("rest", "neuve/neuve/read", ms=1500)
        step("select", "neuve/neuve/away", workspace=live["workspace"], session=live["side"])
        step("append", "neuve/neuve/agent", session=live["session"], startSeq=live["rows"], intervalMs=150)
        step("rest", "neuve/neuve/working", ms=6000)
        step("appendStop", "neuve/neuve/stop")
        visit("neuve", "neuve/neuve/back")
        step("rest", "neuve/neuve/rest-back", ms=1500)
        step("capture", "neuve/neuve/return")
    if "vivant" in scenarios:
        # Back to a chat while its agent is still writing, from another workspace and another tab.
        for name, away in [("longue", "texte"), ("neuve", None)]:
            live = corpora[name]
            prefix = f"vivant-{'onglet' if away is None else 'espace'}/{name}"
            visit(name, f"{prefix}/select")
            # An earlier scenario may have left this chat away from its end, where it reopens.
            step("jump", f"{prefix}/to-end")
            step("rest", f"{prefix}/read", ms=1200)
            if away is None:
                step("select", f"{prefix}/away", workspace=live["workspace"], session=live["side"])
            else:
                visit(away, f"{prefix}/away")
            step("append", f"{prefix}/agent", session=live["session"], startSeq=live["rows"] + 100000,
                 intervalMs=120)
            step("rest", f"{prefix}/working", ms=2500)
            visit(name, f"{prefix}/back")
            step("rest", f"{prefix}/rest-back", ms=1500)
            step("capture", f"{prefix}/return")
            step("appendStop", f"{prefix}/stop")
            step("rest", f"{prefix}/after", ms=1000)
    if "largeur" in scenarios:
        # Back to a chat held at another width: the inspector differs from when it was last shown.
        for name, other in [("longue", "texte"), ("outils", "markdown")]:
            for first, then in [(False, True), (True, False)]:
                prefix = f"largeur-{'ouvert' if then else 'ferme'}/{name}"
                step("select", f"{prefix}/select", workspace=corpora[name]["workspace"],
                     session=corpora[name]["session"], inspector=first)
                step("rest", f"{prefix}/rest", ms=1500)
                step("select", f"{prefix}/away", workspace=corpora[other]["workspace"],
                     session=corpora[other]["session"], inspector=then)
                step("rest", f"{prefix}/rest-away", ms=800)
                step("select", f"{prefix}/back", workspace=corpora[name]["workspace"],
                     session=corpora[name]["session"], inspector=then)
                step("rest", f"{prefix}/rest-back", ms=1500)
                step("capture", f"{prefix}/return")
    if "direct-longue" in scenarios:
        gesture = {key: value for key, value in GESTURES["trackpad"].items() if key != "kind"}
        for name in ["longue", "enorme"]:
            live = corpora[name]
            visit(name, f"direct-longue/{name}/select")
            step("jump", f"direct-longue/{name}/to-end")
            step("rest", f"direct-longue/{name}/prepare", ms=8000)
            step("append", f"direct-longue/{name}/start", session=live["session"], startSeq=live["rows"], intervalMs=350)
            step("rest", f"direct-longue/{name}/follow", ms=8000)
            step("appendStop", f"direct-longue/{name}/stop")
            step("rest", f"direct-longue/{name}/after", ms=1500)
            step("trackpad", f"trackpad/{name}/up", direction="up", **gesture, timeoutMs=240000)
            step("rest", f"trackpad/{name}/rest-top", ms=1500)
            step("capture", f"trackpad/{name}/top", ocr=[FIRST_MARK])
    if "repli" in scenarios:
        # Last, because it appends to its chats. The inspector closed and opened again with a reader
        # at the end, animated, which ends a live resize down every transcript of the window, the
        # hidden one included: the end has to stay put and stay held, here and in the workspace
        # left behind. A chat's inspector starts open, and is left open.
        for name, other in [("longue", "texte"), ("markdown", "outils")]:
            prefix = f"repli/{name}"
            visit(other, f"{prefix}/away")
            step("jump", f"{prefix}/away-to-end")
            visit(name, f"{prefix}/select")
            step("jump", f"{prefix}/to-end")
            step("rest", f"{prefix}/rest-select", ms=1500)
            for open_ in (False, True):
                phase = f"inspector-{'open' if open_ else 'close'}"
                step("pane", f"{prefix}/{phase}", open=open_)
                step("rest", f"{prefix}/rest-{phase}", ms=1000)
            step("capture", f"{prefix}/end", ocr=[LAST_MARK])
            step("append", f"{prefix}/start", session=corpora[name]["session"], startSeq=corpora[name]["rows"] + 200000,
                 intervalMs=350)
            step("rest", f"{prefix}/follow", ms=3000)
            step("appendStop", f"{prefix}/stop")
            step("rest", f"{prefix}/after", ms=1000)
            visit(other, f"{prefix}/back")
    if "sans-hauteur" in scenarios:
        # A chat opened in a pane with no height, the condition of the jumps logged on 17 and 18
        # November: the window is too short for the transcript while the chat is picked again,
        # and given back its height once it is shown. It has to be where it was left.
        for name, other, fraction in [("longue", "texte", None), ("markdown", "outils", 0.5),
                                      ("geante", "texte", 0.5)]:
            prefix = f"sans-hauteur-{'fin' if fraction is None else 'milieu'}/{name}"
            visit(name, f"{prefix}/select")
            if fraction is None:
                step("jump", f"{prefix}/to-end")
            else:
                place(f"{prefix}/place", fraction)
            step("rest", f"{prefix}/rest-before", ms=1200)
            step("capture", f"{prefix}/leave")
            visit(other, f"{prefix}/away")
            step("resize", f"{prefix}/squash", width=width, height=NO_TRANSCRIPT_HEIGHT)
            visit(name, f"{prefix}/back")
            step("rest", f"{prefix}/rest-squashed", ms=800)
            step("resize", f"{prefix}/unsquash", width=width, height=height)
            step("rest", f"{prefix}/rest-back", ms=1500)
            step("capture", f"{prefix}/return", compareTo=f"{prefix}/leave")
    if "clic" in scenarios:
        # A fold's line clicked open and shut: it has to stay under the pointer while its rows come
        # and go below it, at the end, in the history, and while the agent writes. Its rows are
        # numbered under those of `suivi`, which writes to the same chat after it: a chat reads only
        # what comes after its last row.
        live = corpora["outils"]
        for where, fraction in (("fin", None), ("milieu", 0.5), ("direct", None)):
            prefix = f"clic-{where}/outils"
            visit("outils", f"{prefix}/select")
            if fraction is None:
                step("jump", f"{prefix}/to-end")
            else:
                place(f"{prefix}/place", fraction)
            step("rest", f"{prefix}/rest-before", ms=1200)
            if where == "direct":
                # Found while nothing arrives, as rows landing change the document like a click does.
                step("click", f"{prefix}/find")
                step("click", f"{prefix}/find-close", again=True)
                step("append", f"{prefix}/start", session=live["session"], startSeq=live["rows"] + 350000,
                     intervalMs=350)
            step("click", f"{prefix}/open", again=where == "direct")
            step("rest", f"{prefix}/rest-open", ms=1200)
            step("click", f"{prefix}/close", again=True)
            step("rest", f"{prefix}/rest-close", ms=1200)
            if where == "direct":
                step("appendStop", f"{prefix}/stop")
    if "blocs" in scenarios:
        # The gap a reader reports under a table, a fence or a list: cold, scrolled to, come back
        # to, streamed, and once the streamed answer has become a saved row.
        for index, name in enumerate([*BLOCKS, "cloturelongue"]):
            live = corpora[name]
            prefix = f"blocs/{name}"
            visit(name, f"{prefix}/select")
            step("capture", f"{prefix}/cold-first")
            step("rest", f"{prefix}/rest-cold", ms=1500)
            step("capture", f"{prefix}/cold")
            for fraction in (0.7, 0.4):
                place(f"{prefix}/place-{int(fraction * 100)}", fraction)
                step("rest", f"{prefix}/rest-{int(fraction * 100)}", ms=1200)
                step("capture", f"{prefix}/read-{int(fraction * 100)}")
            visit("texte", f"{prefix}/away")
            visit("outils", f"{prefix}/away-again")
            visit(name, f"{prefix}/back")
            step("rest", f"{prefix}/rest-back", ms=1200)
            step("capture", f"{prefix}/come-back")
            if name not in BLOCKS:
                continue
            for shape, repeats in (("court", 1), ("long", 4)):
                writer = Conversation(name, seed=2000 + index * 10 + repeats)
                text = block_answer(writer, BLOCKS[name], repeats)
                writer.assistant(text)
                writer.result()
                seq = live["rows"] + 700000 + repeats * 1000
                turn = f"blocs-{shape}/{name}"
                visit(name, f"{turn}/select")
                step("jump", f"{turn}/to-end")
                step("stream", f"{turn}/start", session=live["session"], startSeq=seq, intervalMs=20, chunk=48, text=text)
                step("rest", f"{turn}/follow", ms=1500)
                step("capture", f"{turn}/streaming")
                step("streamEnd", f"{turn}/finish", session=live["session"], startSeq=seq + 1, text=text,
                     payload=json.dumps(writer.rows[-2][1], **COMPACT),
                     resultPayload=json.dumps(writer.rows[-1][1], **COMPACT))
                step("rest", f"{turn}/rest-saved", ms=1500)
                step("capture", f"{turn}/saved")
                visit("texte", f"{turn}/away")
                visit("outils", f"{turn}/away-again")
                visit(name, f"{turn}/back")
                step("rest", f"{turn}/rest-back", ms=1200)
                step("capture", f"{turn}/come-back")
    if "suivi" in scenarios:
        # Rows landing faster than a travel settles, so the follower is always mid travel: a reader
        # who scrolls up then must keep their page, and the jump pill must start the following again.
        for name in ["texte", "outils"]:
            live = corpora[name]
            prefix = f"suivi/{name}"
            visit(name, f"{prefix}/select")
            step("jump", f"{prefix}/to-end")
            step("rest", f"{prefix}/rest-end", ms=1000)
            step("append", f"{prefix}/start", session=live["session"], startSeq=live["rows"] + 400000,
                 intervalMs=120)
            step("rest", f"{prefix}/follow", ms=3000)
            step("wheel", f"{prefix}/read-above", direction="up", lines=3, burst=1, intervalMs=40, until="count",
                 count=4, timeoutMs=10000)
            step("rest", f"{prefix}/reading", ms=2500)
            step("jump", f"{prefix}/back")
            step("rest", f"{prefix}/follow-again", ms=2500)
            step("appendStop", f"{prefix}/stop")
            step("rest", f"{prefix}/after", ms=1500)
    # After every scenario that appends, because the streamed text stays in its chat's tail.
    if "flux" in scenarios:
        # An answer streaming in under a reader at the end: the end has to be kept, delta by delta.
        for name in ["longue", "markdown"]:
            prefix = f"flux/{name}"
            visit(name, f"{prefix}/select")
            step("jump", f"{prefix}/to-end")
            step("rest", f"{prefix}/rest-before", ms=1000)
            step("stream", f"{prefix}/start", session=corpora[name]["session"],
                 startSeq=corpora[name]["rows"] + 300000, intervalMs=40, chunk=14)
            step("rest", f"{prefix}/follow", ms=6000)
            step("streamStop", f"{prefix}/stop")
            step("rest", f"{prefix}/after", ms=1000)
    if "flux-lecture" in scenarios:
        # The same answer under a reader who went up to read: the page must not move.
        for name in ["texte"]:
            prefix = f"flux-lecture/{name}"
            visit(name, f"{prefix}/select")
            step("jump", f"{prefix}/to-end")
            place(f"{prefix}/place", 0.8)
            step("rest", f"{prefix}/rest-before", ms=1000)
            step("stream", f"{prefix}/start", session=corpora[name]["session"],
                 startSeq=corpora[name]["rows"] + 300000, intervalMs=40, chunk=14)
            step("rest", f"{prefix}/reading", ms=6000)
            step("streamStop", f"{prefix}/stop")
            step("rest", f"{prefix}/after", ms=1000)
    if "colonnes" in scenarios:
        # What a cached workspace column costs while an agent streams, in front and behind.
        # Compared across SCROLL_LAB_APP_ARGS="-workspace.columnCache 1" and the default.
        # SCROLL_LAB_PARAGRAPH_EVERY=25 ends a paragraph every 25 deltas (about 375 characters), as
        # real answers do; the default streams one open line.
        streamed = corpora["texte"]
        paragraph_every = int(os.environ.get("SCROLL_LAB_PARAGRAPH_EVERY", "0"))
        def stream(label, offset):
            step("stream", label, session=streamed["session"], startSeq=streamed["rows"] + offset,
                 intervalMs=40, chunk=14, paragraphEvery=paragraph_every)
        visit("texte", "colonnes/texte/select")
        step("jump", "colonnes/texte/to-end")
        step("rest", "colonnes/texte/settle", ms=2000)
        stream("colonnes/texte/start-front", 400000)
        step("rest", "colonnes/texte/front-alone", ms=6000)
        visit("court", "colonnes/court/select")
        step("rest", "colonnes/court/settle-streaming", ms=2000)
        # Stored rows as well as deltas, as a real agent writes both.
        step("append", "colonnes/texte/rows-behind", session=streamed["session"],
             startSeq=streamed["rows"] + 600000, intervalMs=350)
        step("rest", "colonnes/court/behind", ms=6000)
        visit("texte", "colonnes/texte/return-streaming")
        step("rest", "colonnes/texte/front-after-return", ms=3000)
        step("appendStop", "colonnes/texte/rows-stop")
        step("streamStop", "colonnes/texte/stop-behind")
        visit("court", "colonnes/court/reselect")
        step("rest", "colonnes/court/idle", ms=6000)
        for name in ["markdown", "outils", "geante", "fleuve"]:
            visit(name, f"colonnes/{name}/select")
            step("rest", f"colonnes/{name}/settle", ms=2000)
        visit("texte", "colonnes/texte/return")
        step("jump", "colonnes/texte/to-end-again")
        step("rest", "colonnes/texte/settle-again", ms=2000)
        stream("colonnes/texte/start-many", 500000)
        step("rest", "colonnes/texte/front-many", ms=6000)
        step("streamStop", "colonnes/texte/stop-many")
        # A reader who went up to read leaves mid-stream and comes back: the page must not move.
        place("colonnes/texte/read-above", 0.8)
        step("rest", "colonnes/texte/reading", ms=1500)
        stream("colonnes/texte/start-reading", 700000)
        visit("court", "colonnes/court/leave-reading")
        step("rest", "colonnes/court/behind-reading", ms=5000)
        visit("texte", "colonnes/texte/return-reading")
        step("rest", "colonnes/texte/after-return-reading", ms=1500)
        step("streamStop", "colonnes/texte/stop-reading")
    # SCROLL_LAB_CORPORA=collee,texte keeps those corpora's steps only, for a question about one of them.
    wanted = [name for name in os.environ.get("SCROLL_LAB_CORPORA", "").split(",") if name]
    if wanted:
        steps = [step for step in steps if step["label"].split("/")[1:2] and step["label"].split("/")[1] in wanted]
    Path(output).write_text(json.dumps({"width": width, "height": height, "steps": steps}, indent=1))
    print(f"{len(steps)} steps")


# MARK: - Analysis

STILL = 0.01          # mean brightness difference per band under which two captures are the same page
RASTER = 0.1          # residue, at the same place and with no slide, left by text drawn a device pixel apart
CLEAN_SLIDE = 0.03    # residue under which a non zero shift is the same page, slid
EDGE = 2.0            # points from an edge where rubber banding makes a gesture's distance meaningless
MISSING = -1e8
MOVED = 0.01          # points of origin change that make a frame part of a traversal
ZONES = ("fin", "milieu", "debut")


def percentile(values, share):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * (len(ordered) - 1) + 0.5))]


def frame_gaps(frames, zone=None, moving=False):
    """Frame gaps in milliseconds. With a zone, every gap of the whole sequence whose closing frame
    is in that zone, so leaving a zone and coming back is never read as one long frame. Moving keeps
    the gaps that moved the view: waiting at an edge drew 8.3 ms frames that diluted a traversal."""
    return [(b[0] - a[0]) * 1000 for a, b in zip(frames, frames[1:])
            if (zone is None or zone_of(b) == zone) and (not moving or moved(a, b))]


def moved(before, after):
    return before[2] > 0 and after[2] > 0 and abs(after[1] - before[1]) > MOVED


def frame_stats(frames, zone=None):
    return gap_stats(frame_gaps(frames, zone))


def gap_stats(gaps):
    return {"frames": len(gaps), "p50": percentile(gaps, 0.5), "p95": percentile(gaps, 0.95),
            "p99": percentile(gaps, 0.99), "over16": sum(gap > 16.7 for gap in gaps),
            "over33": sum(gap > 33.4 for gap in gaps), "longest": max(gaps, default=0.0)}


def zone_of(frame):
    _, origin, document, viewport, _ = frame
    reach = document - viewport
    if origin < 0 or reach <= 1:
        return None
    share = origin / reach
    return "debut" if share < 1 / 3 else ("milieu" if share < 2 / 3 else "fin")


def document_moves(frames):
    """How often and how far the document's height changed: what the scroll bar's knob shows."""
    present = [frame for frame in frames if frame[2] >= 0]
    moved = [abs(b[2] - a[2]) for a, b in zip(present, present[1:]) if a[4] == b[4] and abs(b[2] - a[2]) > 0.5]
    return {"count": len(moved), "largest": max(moved, default=0.0), "total": sum(moved)}


def origin_drift(frames):
    present = [frame for frame in frames if frame[2] > 0]
    return max((abs(frame[1] - present[0][1]) for frame in present), default=0.0)


def visible_change(pixels):
    """What two captures of the same place say a reader saw: nothing, a slide, or a change."""
    if not pixels or pixels.get("stillResidue", -1) < 0:
        return None
    if pixels["stillResidue"] <= STILL:
        return None
    if pixels["shift"] and 0 <= pixels["residue"] <= CLEAN_SLIDE:
        return f"glisse de {pixels['shift']} pt"
    return f"change (résidu {pixels['stillResidue']:.2f})"


def slides(shifts, tolerance=2):
    """Clean slides between consecutive captures while a view settled: the content moving on screen
    by more than the two points the protocol allows an anchor once a conversation is shown."""
    return [shift for _, shift, residue, still in shifts
            if still > STILL and abs(shift) > tolerance and 0 <= residue <= CLEAN_SLIDE]


def gesture_checks(events, viewport, catch_up=4):
    """For precise deltas: the row under the middle of the viewport has to move on screen by what the
    events asked for. AppKit sometimes applies one event together with the next, 0 then 80 points
    for two asks of 40, which is a late frame rather than a jump; so an error only counts when the
    next few events do not take it back."""
    errors, reflows = [], 0
    for current, following in zip(events, events[1:]):
        _, requested, precise, before, _, _, document, _, _ = current[:9]
        drift = following[5]
        reach = document - viewport
        near_edge = min(before, following[3]) <= EDGE or reach - max(before, following[3]) <= EDGE
        if drift <= MISSING or not precise or near_edge:
            errors.append(None)
            continue
        if abs(drift) > 2:
            reflows += 1
        errors.append(drift - (following[3] - before) - requested)
    misses, worst, owed, late = 0, 0.0, 0.0, 0
    for error in errors:
        if error is None:
            continue
        owed += error
        late = late + 1 if abs(owed) > 2 else 0
        if late > catch_up:
            misses += 1
            worst = max(worst, abs(owed))
            owed, late = 0.0, 0
    return {"events": len(events), "screenMisses": misses, "worstMiss": worst, "reflowsAbove": reflows,
            "lateEvents": sum(1 for error in errors if error is not None and abs(error) > 2)}


def analyse(path, follow=False):
    records = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    boot = next((record for record in records if record.get("kind") == "boot"), {})
    finished = any(record.get("kind") == "end" for record in records)
    places, left = {}, {}
    # Keyed by chat, not workspace: another tab of the same workspace has a place of its own.
    conversation = None
    results = []
    for record in (record for record in records if record.get("kind") == "step"):
        step = record["step"]
        if step["kind"] == "select":
            conversation = (step.get("workspace"), step.get("session"))
            reopened = left.get(conversation)
        entry = judge(record, places, follow)
        if step["kind"] == "select" and reopened:
            travelling = follow and following_live_end(entry["scenario"], entry["phase"])
            entry["failures"].extend(reopening_failures(
                reopened, entry["place"], FOLLOW_THRESHOLD if travelling else END_SLACK))
        if step["kind"] == "resize":
            left.clear()
        places[entry["label"]] = entry["place"]
        if conversation and entry["place"].get("found"):
            left[conversation] = entry["place"]
        results.append(entry)
    return {"trace": str(path), "boot": boot, "finished": finished, "steps": results}


def judge(record, places, follow=False):
    step, result, frames = record["step"], record.get("result", {}), record.get("frames", [])
    label = step.get("label", "")
    scenario, corpus, phase = (label.split("/") + ["", ""])[:3]
    place = record.get("place", {})
    entry = {"label": label, "scenario": scenario, "corpus": corpus, "phase": phase, "kind": step["kind"],
             "seconds": record["t1"] - record["t0"], "frames": frame_stats(frames),
             "document": document_moves(frames), "place": place, "failures": [],
             "calls": {name: calls for name, calls in record.get("calls", {}).items() if name in CALLS + PLACE_EVENTS}}
    failures = entry["failures"]
    if result.get("error"):
        failures.append(f"étape impossible : {result['error']}")
    kind = step["kind"]
    if kind in ("wheel", "trackpad"):
        judge_gesture(entry, step, result, frames)
    elif kind == "key":
        judge_key(entry, step, result, place)
    elif kind in ("select", "jump"):
        # The first frame counts too: a conversation built whole holds the thread before it draws.
        first = (frames[0][0] - record["t0"]) * 1000 if frames else 0.0
        entry["arrival"] = {
            "seconds": (result.get("settledAt") or 0) - (result.get("requestedAt") or record["t0"]),
            "slides": slides(result.get("shifts", [])), "documentMoves": entry["document"]["count"],
            "longestMs": max(first, entry["frames"]["longest"]), "stable": result.get("stable", True)}
        if following_live_end(scenario, phase):
            failures.extend(live_end_failures(place, FOLLOW_THRESHOLD if follow else END_SLACK))
        elif not result.get("stable", True) and not scenario.startswith("sans-hauteur"):
            # A chat picked in a pane with no height has nothing to come to rest in.
            failures.append("jamais au repos")
        # In `suivi` the agent goes on writing through the jump, so the end moves under it and the
        # rows it lands shift the text: what is judged there is reaching the following, not a rest.
        writing = scenario == "suivi"
        # With the follower running, a chat whose agent writes moves as it is shown, and its rows
        # all look alike: the capture comparison matched one row against the next and read a
        # travel as a jump of a row's height, in every build. The frames say where the view went.
        if follow and following_live_end(scenario, phase):
            jumps = unexplained_rises(frames)
            if jumps:
                failures.append(f"saut vers le haut x{len(jumps)} (pire {max(jumps):.0f} pt)")
        elif entry["arrival"]["slides"] and not writing:
            failures.append(f"recalage visible x{len(entry['arrival']['slides'])}")
        if kind == "jump" and not result.get("atEnd") and not writing:
            failures.append("saut : pas arrivé en bas")
    elif kind in ("rest", "resize"):
        judge_rest(entry, scenario, phase, result, frames, place, follow)
    elif kind == "pane":
        judge_pane(entry, result, place)
    elif kind == "capture":
        judge_capture(entry, scenario, phase, result, place, places, follow)
    elif kind == "click":
        judge_click(entry, result, place)
    elif kind == "streamEnd":
        if result.get("deltas", 0) <= 0 or result.get("tailCharacters", 0) > 0:
            failures.append(f"mesure invalide : {result.get('deltas', 0)} deltas, traîne de {result.get('tailCharacters')}")
    elif kind == "streamStop":
        entry["stream"] = result
        if result.get("tailCharacters", 0) <= 0:
            failures.append(f"mesure invalide : {result.get('deltas', 0)} deltas, traîne vide")
    failures.extend(blank_failures(place, entry.get("blank")))
    return entry


def gesture_moved_nothing(step, events, frames, viewport):
    """A gesture that never took the view off where it started, though it had somewhere to go.
    Synthetic wheel deltas were all nought one evening, and every gesture was judged green. Judged
    over the events and the frames, because a delta lands on the clip view after its event."""
    if not events:
        return False
    up = step.get("direction", "up") == "up"
    _, _, _, start, _, _, document, *_ = events[0]
    reach = document - viewport
    fraction = step.get("fraction")
    if fraction is not None and reach > 1 and (start / reach <= fraction if up else start / reach >= fraction):
        return False
    if (start <= EDGE) if up else (reach - start <= EDGE):
        return False
    origins = [event[3] for event in events] + [event[4] for event in events]
    origins += [frame[1] for frame in frames if frame[2] > 0]
    return all(abs(origin - start) <= 0.5 for origin in origins)


def judge_gesture(entry, step, result, frames):
    viewport = entry["place"].get("viewport", 0)
    events = result.get("events", [])
    if gesture_moved_nothing(step, events, frames, viewport):
        entry["failures"].append(f"mesure invalide : {len(events)} événements, vue immobile")
    entry["gesture"] = gesture_checks(events, viewport)
    entry["traversal"] = {zone: frame_gaps(frames, zone, moving=True) for zone in ZONES}
    entry["traversal"]["tout"] = frame_gaps(frames, moving=True)
    if step.get("until", "edge") == "edge" and result.get("reachedAt") is None:
        up = step.get("direction") == "up"
        left = entry["place"].get("origin" if up else "fromEnd", 0)
        seconds = step.get("timeoutMs", 0) / 1000
        entry["failures"].append(f"{'haut' if up else 'bas'} non atteint en {seconds:.0f} s (reste {left:.0f} pt)")
    if entry["gesture"]["screenMisses"]:
        entry["failures"].append(f"déplacement à l'écran faux x{entry['gesture']['screenMisses']}"
                                 f" (pire {entry['gesture']['worstMiss']:.0f} pt)")


def judge_pane(entry, result, place):
    entry["fold"] = {"longestMs": entry["frames"]["longest"], "widthsBetween": result.get("widthsBetween", 0)}
    if result.get("error"):
        return
    if result.get("widthBefore") == result.get("widthAfter"):
        entry["failures"].append("panneau immobile")
    elif not result.get("widthsBetween"):
        entry["failures"].append("panneau sans animation")
    entry["failures"].extend(end_failures(place))


def end_failures(place):
    if place.get("fromEnd", 0) > 4:
        return [f"lâche la fin ({place['fromEnd']:.0f} pt du bas)"]
    return []


# A key that moved the view less than this moved nothing: a clip view's rounding, not a page.
KEY_MOVED_PT = 1


# How far a clicked line may stand from where it was clicked: a layout's rounding.
CLICK_SLACK = 2


def judge_click(entry, result, place):
    """The clicked line stays under the pointer. Not where the document got too short to keep it
    there, which is a fold shut at the end: the view then stands at its end."""
    if result.get("row", -1) < 0:
        entry["failures"].append("mesure invalide : aucun pli n'a répondu au clic")
        return
    start = result["topBefore"]
    worst = max((abs(top - start) for _, top in result["tops"]), default=0.0)
    entry["click"] = {"worst": worst, "final": abs(result["topAfter"] - start), "rowsAdded": result["rowsAdded"],
                      "grew": result["documentGrew"], "attempts": result["attempts"]}
    clamped = result["documentGrew"] < 0 and place.get("fromEnd", 99) <= END_SLACK
    if worst > CLICK_SLACK and not clamped:
        entry["failures"].append(f"la ligne cliquée bouge de {worst:.0f} pt")


def judge_key(entry, step, result, place):
    """A page up has to move the view and leave it there. Put straight back, it is a key the
    transcript did not know was the reader's."""
    furthest, moved = result.get("furthest", 0), result.get("moved", 0)
    entry["key"] = {"furthest": furthest, "moved": moved}
    if furthest < KEY_MOVED_PT:
        entry["failures"].append("mesure invalide : la touche n'a rien bougé")
    elif abs(moved) < KEY_MOVED_PT or (step.get("key") == "pageUp" and place.get("fromEnd", 0) <= 4):
        entry["failures"].append(f"page reprise ({furthest:.0f} pt parcourus, {moved:.0f} pt gardés)")


def judge_rest(entry, scenario, phase, result, frames, place, follow=False):
    pixels = result.get("pixels")
    entry["rest"] = {"pixels": pixels, "anchorDrift": result.get("anchorDrift"), "blank": result.get("blank"),
                     "originDrift": origin_drift(frames)}
    entry["blank"] = result.get("blank")
    if entry["kind"] == "resize":
        moved = slides(result.get("shifts", []))
        if moved:
            entry["failures"].append(f"recalage visible au redimensionnement x{len(moved)}")
        return
    if follow and following_live_end(scenario, phase):
        entry["failures"].extend(follow_failures(entry, frames, place))
        return
    if follow and phase == "after" and scenario in SETTLES_AT_END:
        entry["failures"].extend(end_failures(place))
        return
    if following_live_end(scenario, phase):
        entry["failures"].extend(live_end_failures(place))
        if scenario == "flux":
            entry["hold"] = end_hold(frames)
            if entry["hold"]["longestMs"] > LET_GO_MS:
                entry["failures"].append(f"décroche pendant le stream ({entry['hold']['longestMs']:.0f} ms)")
        return
    # The answer is still being written, or fading from its live drawing to its saved one.
    if scenario in ("blocs-court", "blocs-long") and phase in ("follow", "rest-saved"):
        writing = follow and phase == "follow"
        entry["failures"].extend(follow_failures(entry, frames, place) if writing else end_failures(place))
        return
    # Rows land under the clicked line while the agent writes: the line stays if the view does.
    if scenario == "clic-direct":
        if abs(entry["rest"]["originDrift"] or 0) > CLICK_SLACK:
            entry["failures"].append(f"bouge de {entry['rest']['originDrift']:.0f} pt sous la ligne cliquée")
        return
    # A fold rewraps every row, so what is judged is the end, not the pixels.
    if scenario == "repli":
        entry["failures"].extend(end_failures(place))
        return
    live = scenario.startswith(("direct", "vivant-", "suivi"))
    # Rows an agent wrote can still land just after it stops, and a reader at the end follows them.
    if live and phase == "after" and place.get("fromEnd", 0) <= 4:
        return
    seen = visible_change(pixels)
    if seen:
        entry["failures"].append(f"bouge au repos : {seen}")


# A cap on a view that never comes back to the end, not a measurement: the table's own catching up
# is a frame or two per line, and the number to read is `end_hold` in the report.
LET_GO_MS = 1000


def end_hold(frames, slack=4):
    """How the view kept the end while an answer grew: the share of frames more than `slack` points
    above it, and the longest stretch spent there in milliseconds."""
    present = [frame for frame in frames if frame[2] > 0]
    longest, since, off = 0.0, None, 0
    for t, origin, document, viewport, _ in present:
        if document - viewport - origin > slack:
            off += 1
            since = t if since is None else since
            longest = max(longest, (t - since) * 1000)
        else:
            since = None
    return {"offShare": off / max(1, len(present)), "longestMs": longest}


def following_live_end(scenario, phase):
    """The shown chat's agent is still writing and the reader is at its end, so the view has to
    move with it: what is judged is staying at the end, not standing still."""
    if scenario == "flux":
        return phase in ("follow", "after")
    if scenario.startswith("direct") or scenario == "repli":
        return phase == "follow"
    if scenario == "suivi":
        return phase in ("back", "follow", "follow-again")
    return scenario.startswith("vivant-") and phase in ("back", "rest-back")


# How far above the end a view still holds it, without the follower: a clip view's rounding.
END_SLACK = 4


def live_end_failures(place, limit=END_SLACK):
    if place.get("fromEnd", 0) > limit:
        return [f"décroche du direct ({place['fromEnd']:.0f} pt du bas)"]
    return []


# `TranscriptFollow`'s own figures. The follower trails the end by up to its take-back on purpose,
# and a gap past `ScrollEnd.threshold` is a reader somewhere else, so a following view stays under it.
FOLLOW_TAKE_BACK = 72
FOLLOW_THRESHOLD = 96
FOLLOW_ARRIVED = 0.5
# A travel is this many frames closing a gap: one frame short of the end is a late frame, not an
# animation, and counting it would let a build with no follower pass the witness.
TRAVEL_FRAMES = 3
# Scenarios whose reader is at the end when the agent stops, so the following ends there.
SETTLES_AT_END = ("flux", "direct-longue", "repli", "suivi")


def unexplained_rises(frames):
    """Frames where the view went up by more than a clip view's rounding without the document
    having shrunk by as much: a row at the end replaced by a shorter one takes the view with it,
    and that is the end being kept, not a jump."""
    present = [frame for frame in frames if frame[2] > 0]
    rises = []
    for before, frame in zip(present, present[1:]):
        if frame[4] != before[4]:
            continue
        rose = before[1] - frame[1]
        shrank = max(0.0, before[2] - frame[2])
        if rose - shrank > END_SLACK:
            rises.append(rose - shrank)
    return rises


def follow_track(frames):
    """What the follower did over a step. `travels`: runs of `TRAVEL_FRAMES` frames closing a gap
    under the threshold, the witness that it ran at all. `widest`: the widest gap seen. `backwards`:
    frames where the view went up with nothing shrinking, a travel taken back. `stuckMs`: the
    longest stretch short of the end with nothing arriving and the view not moving."""
    present = [frame for frame in frames if frame[2] > 0]
    travels, closing, widest, backwards, stuck, since = 0, 0, 0.0, 0, 0.0, None
    for before, frame in zip(present, present[1:]):
        if frame[4] != before[4]:
            closing, since = 0, None
            continue
        was = before[2] - before[3] - before[1]
        gap = frame[2] - frame[3] - frame[1]
        widest = max(widest, gap)
        closing = closing + 1 if FOLLOW_ARRIVED < was <= FOLLOW_THRESHOLD and gap < was else 0
        if closing == TRAVEL_FRAMES - 1:
            travels += 1
        if frame[1] < before[1] - FOLLOW_ARRIVED and frame[2] >= before[2]:
            backwards += 1
        idle = gap > END_SLACK and frame[2] == before[2] and abs(frame[1] - before[1]) < FOLLOW_ARRIVED
        if idle:
            since = before[0] if since is None else since
            stuck = max(stuck, (frame[0] - since) * 1000)
        else:
            since = None
    return {"travels": travels, "widest": widest, "backwards": backwards, "stuckMs": stuck}


def follow_failures(entry, frames, place):
    # A display that sleeps stops every display link, the lab's and the follower's: a step with no
    # frame at all measured nothing, and its place is wherever the last frame left it.
    if not any(frame[2] > 0 for frame in frames):
        return ["mesure invalide : aucune image, écran éteint ?"]
    track = entry["follow"] = follow_track(frames)
    entry["followHold"] = end_hold(frames, slack=FOLLOW_THRESHOLD)
    failures = live_end_failures(place, FOLLOW_THRESHOLD)
    if entry["followHold"]["longestMs"] > LET_GO_MS:
        failures.append(f"décroche pendant le suivi ({entry['followHold']['longestMs']:.0f} ms)")
    if track["stuckMs"] > LET_GO_MS:
        failures.append(f"s'arrête avant la fin ({track['stuckMs']:.0f} ms)")
    if track["backwards"]:
        failures.append(f"recule pendant le suivi x{track['backwards']}")
    return failures


def same_place(left, right):
    """The same rows on screen. Origin and document move when rows above are measured while the
    reader is away, and the page is still the page: the pixels judge the rest."""
    table_keys = ("firstVisible", "visibleCount", "rows")
    return bool(left) and all(
        (left.get("table") or {}).get(k) == (right.get("table") or {}).get(k) for k in table_keys)


def judge_capture(entry, scenario, phase, result, place, places, follow=False):
    entry["blank"] = result.get("blank")
    entry["ocr"] = result.get("ocr") or {}
    entry["rows"] = result.get("rows") or []
    if scenario.startswith("blocs"):
        entry["failures"].extend(gap_failures(entry))
    if phase in ("top", "end"):
        for token, seen in entry["ocr"].items():
            if not seen:
                entry["failures"].append("première ligne invisible en haut" if token == FIRST_MARK
                                         else "dernière ligne invisible en bas")
    # A chat whose agent is still writing may be a travel short of its end when it is captured.
    reopened_limit = FOLLOW_THRESHOLD if follow and scenario.startswith("vivant-") else END_SLACK
    if scenario in ("neuve", "largeur-ouvert", "largeur-ferme", "vivant-onglet", "vivant-espace") \
            and phase == "return" and place.get("fromEnd", 0) > reopened_limit:
        entry["failures"].append(f"rouverte ailleurs qu'en bas ({place['fromEnd']:.0f} pt du bas)")
    pixels = result.get("pixels")
    if pixels and phase == "return":
        entry["return"] = pixels
        left = places.get(entry["label"].replace("/return", "/leave"), {})
        seen = visible_change(pixels)
        if seen and same_place(left, place) and pixels["shift"] == 0 and pixels["stillResidue"] <= RASTER:
            # A cell laid out at another scroll offset can round a text view to the next device
            # pixel: the page is where it was, drawn half a point apart.
            entry["return_raster"] = pixels["stillResidue"]
        elif seen:
            entry["failures"].append(f"retour ailleurs : {seen}")
        if scenario == "bascule-fin" and left.get("fromEnd", 99) <= 4 and place.get("fromEnd", 0) > 4:
            entry["failures"].append(f"retour pas en bas ({place['fromEnd']:.0f} pt du bas)")


# The most a block leaves empty on purpose: a paragraph's air, a turn's gap and a fence's margins
# stay under it.
GAP_LIMIT = 48


def widest_gap(entry):
    """The longest stretch with nothing drawn in a row on screen, and its row. The last row is the
    room kept for the composer, empty on purpose."""
    last = (entry["place"].get("table") or {}).get("rows", 0) - 1
    rows = [row for row in entry.get("rows", []) if row["row"] != last]
    return max(rows, key=lambda row: row["stretch"], default=None)


def gap_failures(entry):
    widest = widest_gap(entry)
    if not widest or widest["stretch"] <= GAP_LIMIT:
        return []
    return [f"vide de {widest['stretch']:.0f} pt dans une rangée de {widest['height']:.0f} pt"]


def reopening_failures(before, after, limit=END_SLACK):
    """A conversation left at its end has to open at its end. Anywhere else, the distance from the
    end is no measure: a table reopened on a window of history holds the same row with fewer rows
    under it, measured, so the pixel comparison of the A to B to A return is what judges those."""
    was, now = before.get("fromEnd"), after.get("fromEnd")
    if was is None or now is None or was > END_SLACK or now <= limit:
        return []
    return [f"rouverte ailleurs ({now:.0f} pt du bas au lieu du bas)"]


def blank_failures(place, blank):
    """A visible stretch with no row in it, or a document that runs on past its last row."""
    failures = []
    document, viewport = place.get("document", 0), place.get("viewport", 0)
    if blank and document > viewport + 1 and blank.get("content") and blank["longest"] > max(220, 0.3 * viewport):
        failures.append(f"zone vide {blank['longest']} pt")
    table = place.get("table")
    if table and document > viewport + 1:
        tail = document - table["lastRowMaxY"]
        if abs(tail) > 1:
            failures.append(f"document ≠ dernière ligne ({tail:+.0f} pt)")
        if table["uncovered"] > 2:
            failures.append(f"{table['uncovered']:.0f} pt sans cellule")
    return failures


# MARK: - Report

def report(directory):
    runs = []
    root = Path(directory)
    # Metadata records every attempted run, including a launch that failed before opening a trace.
    # Keep old trace-only runs readable as well.
    directories = {path.parent for pattern in ("*/run.ndjson", "*/run.meta.json") for path in root.glob(pattern)}
    for run_directory in sorted(directories):
        trace = run_directory / "run.ndjson"
        meta_path = trace.with_suffix(".meta.json")
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        analysed = analyse(trace, meta.get("follow", False)) if trace.exists() else {
            "trace": str(trace), "boot": {}, "finished": False, "steps": []}
        analysed["meta"] = meta
        if analysed["meta"].get("exitStatus", 0) != 0:
            analysed["finished"] = False
        trace.with_suffix(".analysis.json").write_text(json.dumps(analysed, indent=1))
        runs.append(analysed)
    if not runs:
        raise SystemExit(f"no traces under {directory}")
    builds = list(dict.fromkeys(run["meta"].get("build", "?") for run in runs))
    sizes = sorted({run["meta"].get("size", "?") for run in runs})
    unfinished = [run["trace"] for run in runs if not run["finished"]]
    lines = ["# Labo de scroll", "",
             f"Builds : {', '.join(builds)}. Tailles : {', '.join(sizes)}. Runs : {len(runs)}"
             f" ({len(unfinished)} interrompus). Charge avant chaque run : "
             + ", ".join(f"{run['meta'].get('loadBefore', 0):.1f}" for run in runs) + ".", ""]
    broken = invariant_table(runs, builds, lines)
    broken += follow_table(runs, builds, lines)
    fluidity_table(runs, builds, lines)
    arrival_table(runs, builds, lines)
    switch_table(runs, builds, lines)
    stream_table(runs, builds, lines)
    hold_table(runs, builds, lines)
    fold_table(runs, builds, lines)
    click_table(runs, builds, lines)
    gap_table(runs, builds, lines)
    calls_table(runs, builds, lines)
    place_table(runs, builds, lines)
    document_table(runs, builds, lines)
    text = "\n".join(lines)
    Path(directory, "report.md").write_text(text)
    print(text)
    return 1 if broken or unfinished else 0


def by_build(runs, build):
    return [run for run in runs if run["meta"].get("build") == build]


def invariant_table(runs, builds, lines):
    """Scenario by corpus, one cell per build: every distinct failure and how many runs had it."""
    lines += ["## Invariants (scénario × corpus)", "", "Nombre entre parenthèses : runs touchés sur le total.", "",
              "| scénario | corpus | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = sorted({(entry["scenario"], entry["corpus"]) for run in runs for entry in run["steps"]})
    broken = 0
    for scenario, corpus in keys:
        cells = []
        for build in builds:
            mine = by_build(runs, build)
            seen = {}
            for run in mine:
                names = {re.sub(r" x\d+$", "", failure.split(" (")[0].split(" :")[0])
                         for entry in run["steps"] if (entry["scenario"], entry["corpus"]) == (scenario, corpus)
                         for failure in entry["failures"]}
                for name in names:
                    seen[name] = seen.get(name, 0) + 1
            if seen:
                broken += 1
                cells.append("✗ " + "; ".join(f"{name} ({count}/{len(mine)})" for name, count in sorted(seen.items())))
            else:
                cells.append("✓")
        lines.append(f"| {scenario} | {corpus} | " + " | ".join(cells) + " |")
    lines.append("")
    return broken


def median(values):
    values = [value for value in values if value is not None]
    return statistics.median(values) if values else None


def gesture_runs(runs, build, scenario, zone):
    """Per run, the moving frames of every up and down leg of one gesture, merged before the
    percentiles are taken: the largest of each leg's percentiles was no percentile of anything."""
    per_run = []
    for run in by_build(runs, build):
        gaps = [gap for entry in run["steps"] if entry["scenario"] == scenario and entry["phase"] in ("up", "down")
                for gap in (entry.get("traversal") or {}).get(zone, [])]
        if gaps:
            per_run.append(gap_stats(gaps))
    return per_run


def frames_cell(per_run):
    """Median over runs of each run's frame stats, or n/a when no run had frames there."""
    if not per_run:
        return "n/a"
    pick = lambda key: median([run[key] for run in per_run])
    share = lambda key: 100 * median([run[key] / max(1, run["frames"]) for run in per_run])
    return (f"{pick('p50'):.1f} / {pick('p95'):.1f} / {pick('p99'):.1f}, "
            f"{share('over16'):.0f} % / {share('over33'):.0f} %, {pick('longest'):.0f}")


def fluidity_table(runs, builds, lines):
    lines += ["## Fluidité pendant les gestes (médiane des runs)", "",
              "Images où la vue bouge, montée et descente fusionnées : p50 / p95 / p99 ms, part des frames "
              "> 16,7 ms et > 33 ms, plus long blocage du thread principal ms.", "",
              "| geste | zone | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    for scenario in ("molette", "trackpad", "frenetique"):
        for zone in ZONES + ("tout",):
            cells = [frames_cell(gesture_runs(runs, build, scenario, zone)) for build in builds]
            if any(cell != "n/a" for cell in cells):
                lines.append(f"| {scenario} | {zone} | " + " | ".join(cells) + " |")
    lines.append("")


def arrival_table(runs, builds, lines):
    lines += ["## Arrivées à froid (médiane des runs)", "",
              "secondes jusqu'au repos, recalages visibles, changements de hauteur du document, "
              "plus long blocage du thread principal", "",
              "| corpus | " + " | ".join(builds) + " |", "|---|" + "---|" * len(builds)]
    corpora = list(dict.fromkeys(entry["corpus"] for run in runs for entry in run["steps"]
                                 if entry["scenario"] == "arrivee"))
    for corpus in corpora:
        cells = []
        for build in builds:
            arrivals = [entry["arrival"] for run in by_build(runs, build) for entry in run["steps"]
                        if entry["label"] == f"arrivee/{corpus}/select"]
            if not arrivals:
                cells.append("n/a")
                continue
            cells.append(f"{median([a['seconds'] for a in arrivals]):.2f} s, "
                         f"{median([len(a['slides']) for a in arrivals]):.0f}, "
                         f"{median([a['documentMoves'] for a in arrivals]):.0f}, "
                         f"{median([a.get('longestMs', 0.0) for a in arrivals]):.0f} ms")
        lines.append(f"| {corpus} | " + " | ".join(cells) + " |")
    lines.append("")


def scenario_cells(runs, builds, scenario, corpus, pick):
    """One cell per build from `pick(entry)` over the matching steps of every run, or None per run."""
    cells = []
    for build in builds:
        values = [pick(entry) for run in by_build(runs, build) for entry in run["steps"]
                  if (entry["scenario"], entry["corpus"]) == (scenario, corpus)]
        cells.append([value for value in values if value is not None])
    return cells


def switch_table(runs, builds, lines):
    """Coming back to a conversation from another workspace or tab: where 300 to 460 ms stalls were
    seen in real use, through `putEnd` on the way in."""
    lines += ["## Changements de workspace (retour, médiane des runs)", "",
              "secondes jusqu'au repos, plus long blocage du thread principal (pire des runs)", "",
              "| scénario | corpus | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = list(dict.fromkeys((entry["scenario"], entry["corpus"]) for run in runs for entry in run["steps"]
                              if entry["kind"] == "select" and entry["phase"] == "back"))
    back = lambda entry: entry.get("arrival") if entry["kind"] == "select" and entry["phase"] == "back" else None
    if not keys:
        lines[-4:] = ["Aucun retour dans ces runs."]
    for scenario, corpus in keys:
        cells = []
        for arrivals in scenario_cells(runs, builds, scenario, corpus, back):
            if not arrivals:
                cells.append("n/a")
                continue
            stalls = [arrival["longestMs"] for arrival in arrivals]
            # A chat whose agent still writes never rests, so its time is the step's timeout.
            settled = median([arrival["seconds"] for arrival in arrivals if arrival.get("stable", True)])
            rest = "jamais au repos" if settled is None else f"{settled:.2f} s"
            cells.append(f"{rest}, {median(stalls):.0f} ms ({max(stalls):.0f})")
        lines.append(f"| {scenario} | {corpus} | " + " | ".join(cells) + " |")
    lines.append("")


def streaming_rest(scenario, phase):
    """A rest taken while an agent writes: the shown chat's own in `direct`, another tab's or
    workspace's in `vivant` and `neuve`."""
    if scenario.startswith("direct") or scenario == "flux":
        return phase == "follow"
    if scenario == "suivi":
        return phase in ("follow", "follow-again")
    if scenario == "flux-lecture":
        return phase == "reading"
    return scenario.startswith(("vivant-", "neuve")) and phase == "working"


def stream_table(runs, builds, lines):
    lines += ["## Pendant le stream (médiane des runs)", "",
              "p50 / p95 / p99 ms, part des frames > 16,7 ms et > 33 ms, plus long blocage du thread principal ms.", "",
              "| scénario | corpus | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = list(dict.fromkeys((entry["scenario"], entry["corpus"]) for run in runs for entry in run["steps"]
                              if entry["kind"] == "rest" and streaming_rest(entry["scenario"], entry["phase"])))
    streamed = lambda entry: entry["frames"] if entry["kind"] == "rest" and streaming_rest(
        entry["scenario"], entry["phase"]) and entry["frames"]["frames"] else None
    if not keys:
        lines[-4:] = ["Aucune étape pendant un stream dans ces runs."]
    for scenario, corpus in keys:
        cells = [frames_cell(per_run) for per_run in scenario_cells(runs, builds, scenario, corpus, streamed)]
        lines.append(f"| {scenario} | {corpus} | " + " | ".join(cells) + " |")
    lines.append("")


def hold_table(runs, builds, lines):
    """A reader at the end while an answer streams in: how long the view spent above it."""
    lines += ["## Fin tenue pendant le stream (médiane des runs)", "",
              "part des frames à plus de 4 pt du bas, plus longue absence ms (pire des runs)", "",
              "| scénario | corpus | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    held = lambda entry: entry["hold"] if "hold" in entry and entry["phase"] == "follow" else None
    keys = list(dict.fromkeys((entry["scenario"], entry["corpus"]) for run in runs for entry in run["steps"]
                              if held(entry)))
    if not keys:
        lines[-4:] = ["Aucun stream suivi à la fin dans ces runs."]
    for scenario, corpus in keys:
        cells = []
        for holds in scenario_cells(runs, builds, scenario, corpus, held):
            if not holds:
                cells.append("n/a")
                continue
            cells.append(f"{100 * median([hold['offShare'] for hold in holds]):.0f} %, "
                         f"{median([hold['longestMs'] for hold in holds]):.0f} ms "
                         f"({max(hold['longestMs'] for hold in holds):.0f})")
        lines.append(f"| {scenario} | {corpus} | " + " | ".join(cells) + " |")
    lines.append("")


def follow_table(runs, builds, lines):
    """The follower, in runs made with `--follow`: whether it ran, and how it travelled. A build
    with no travel at all failed the witness, and every other figure of it measures nothing."""
    followed = [run for run in runs if run["meta"].get("follow")]
    if not followed:
        return 0
    lines += ["## Suivi animé (follower actif)", "",
              "trajets vus par run (médiane des runs), écart le plus large pt (pire), images qui reculent "
              "(total), plus long arrêt avant la fin ms (pire)", "",
              "| scénario | corpus | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    tracked = lambda entry: entry.get("follow")
    keys = list(dict.fromkeys((entry["scenario"], entry["corpus"]) for run in followed for entry in run["steps"]
                              if tracked(entry)))
    for scenario, corpus in keys:
        cells = []
        for build, tracks in zip(builds, scenario_cells(followed, builds, scenario, corpus, tracked)):
            if not tracks:
                cells.append("n/a")
                continue
            per_run = [sum(entry["follow"]["travels"] for entry in run["steps"]
                           if (entry["scenario"], entry["corpus"]) == (scenario, corpus) and entry.get("follow"))
                       for run in by_build(followed, build)]
            cells.append(f"{median(per_run):.0f}, "
                         f"{max(track['widest'] for track in tracks):.0f} pt, "
                         f"{sum(track['backwards'] for track in tracks)}, "
                         f"{max(track['stuckMs'] for track in tracks):.0f} ms")
        lines.append(f"| {scenario} | {corpus} | " + " | ".join(cells) + " |")
    # A plan with nothing written while a reader is at the end has nothing to travel to.
    if not keys:
        lines[-6:] = ["## Suivi animé (follower actif)", "", "Aucune phase de suivi dans ces runs.", ""]
        return 0
    silent = [build for build in builds if by_build(followed, build) and not any(
        entry.get("follow", {}).get("travels") for run in by_build(followed, build) for entry in run["steps"])]
    lines += ["", f"Témoin : aucun trajet pour {', '.join(silent)}, le follower n'a pas tourné."
              if silent else "Témoin : le follower a tourné dans chaque build.", ""]
    return len(silent)


def fold_table(runs, builds, lines):
    lines += ["## Repli des panneaux (médiane des runs)", "",
              "plus long blocage du thread principal pendant le repli ms (pire des runs)", "",
              "| corpus | étape | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = list(dict.fromkeys((entry["corpus"], entry["phase"]) for run in runs for entry in run["steps"]
                              if entry["kind"] == "pane"))
    if not keys:
        lines[-4:] = ["Aucun repli dans ces runs."]
    for corpus, phase in keys:
        cells = []
        for build in builds:
            stalls = [entry["fold"]["longestMs"] for run in by_build(runs, build) for entry in run["steps"]
                      if entry["kind"] == "pane" and (entry["corpus"], entry["phase"]) == (corpus, phase)]
            cells.append(f"{median(stalls):.0f} ms ({max(stalls):.0f})" if stalls else "n/a")
        lines.append(f"| {corpus} | {phase} | " + " | ".join(cells) + " |")
    lines.append("")


CALLS = ("transcript.reconcile", "transcript.putEnd", "transcript.keepPlace", "transcript.measureExactly",
         "transcript.rewidth", "row.measure")


def gap_table(runs, builds, lines):
    """The emptiest row of each `blocs` capture, which is the gap under a block a reader reports."""
    lines += ["## Vide dans les rangées (scénario `blocs`)", "",
              "la plus longue bande sans rien de dessiné dans une rangée à l'écran, pt, pire des runs "
              "(hauteur de la rangée)", "",
              "| scénario | corpus | moment | " + " | ".join(builds) + " |", "|---|---|---|" + "---|" * len(builds)]
    keys = list(dict.fromkeys((entry["scenario"], entry["corpus"], entry["phase"]) for run in runs
                              for entry in run["steps"] if entry["scenario"].startswith("blocs") and entry.get("rows")))
    if not keys:
        lines[-4:] = ["Aucune capture de blocs dans ces runs."]
    for key in keys:
        cells = []
        for build in builds:
            gaps = [widest_gap(entry) for run in by_build(runs, build) for entry in run["steps"]
                    if (entry["scenario"], entry["corpus"], entry["phase"]) == key and entry.get("rows")]
            worst = max((gap for gap in gaps if gap), key=lambda gap: gap["stretch"], default=None)
            cells.append(f"{worst['stretch']:.0f} ({worst['height']:.0f})" if worst else "n/a")
        lines.append("| " + " | ".join(key) + " | " + " | ".join(cells) + " |")
    lines.append("")


def click_table(runs, builds, lines):
    lines += ["## Clics sur un pli", "",
              "écart de la ligne cliquée à sa place, pire moment puis à l'arrivée, pt, pire des runs (rangées ajoutées)",
              "", "| scénario | étape | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = list(dict.fromkeys((entry["scenario"], entry["phase"]) for run in runs for entry in run["steps"]
                              if entry.get("click")))
    if not keys:
        lines[-4:] = ["Aucun clic dans ces runs."]
    for key in keys:
        cells = []
        for build in builds:
            clicks = [entry["click"] for run in by_build(runs, build) for entry in run["steps"]
                      if entry.get("click") and (entry["scenario"], entry["phase"]) == key]
            worst = max(clicks, key=lambda click: click["worst"], default=None)
            cells.append(f"{worst['worst']:.1f}, {worst['final']:.1f} ({worst['rowsAdded']:+d})" if worst else "n/a")
        lines.append("| " + " | ".join(key) + " | " + " | ".join(cells) + " |")
    lines.append("")


def calls_table(runs, builds, lines):
    """How often the transcript put its end, kept a place and measured rows in each scenario, so a
    step of the redesign can say which of those calls it removed."""
    lines += ["## Appels par scénario (médiane des runs)", "",
              "appels, temps total ms (plus long appel, pire des runs). Les temps s'emboîtent : "
              "`reconcile` (depuis l'étape 2.2 de la refonte, `keepPlace` avant) contient ses `putEnd`, "
              "qui contiennent leurs `measureExactly`, qui contiennent leurs `row.measure`.", "",
              "| scénario | appel | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = sorted({(entry["scenario"], name) for run in runs for entry in run["steps"] for name in entry["calls"]
                   if name in CALLS}, key=lambda key: (key[0], CALLS.index(key[1])))
    if not keys:
        lines[-4:] = ["Aucun compte d'appels dans ces runs : builds antérieurs au comptage."]
    for scenario, name in keys:
        cells = []
        for build in builds:
            per_run = [[entry["calls"][name] for entry in run["steps"]
                        if entry["scenario"] == scenario and name in entry["calls"]] for run in by_build(runs, build)]
            per_run = [calls for calls in per_run if calls]
            if not per_run:
                cells.append("n/a")
                continue
            count = median([sum(call["passes"] for call in calls) for calls in per_run])
            total = median([sum(call["totalMs"] for call in calls) for calls in per_run])
            longest = max(call.get("maxMs", 0.0) for calls in per_run for call in calls)
            cells.append(f"{count:.0f}, {total:.0f} ms ({longest:.0f})")
        lines.append(f"| {scenario} | {name} | " + " | ".join(cells) + " |")
    lines.append("")


PLACE_EVENTS = ("transcript.place.divergence", "transcript.place.missedReader", "transcript.move.readerInResize",
                "transcript.move.unclaimed")


def place_table(runs, builds, lines):
    """The reader's place held as state beside the clip view: how often each scenario showed the screen
    at rest somewhere else than the state, the hand missed by the reader rule, a move under the hand
    during a resize, and a move nobody claimed."""
    lines += ["## Place du lecteur (état fantôme)", "",
              "événements par scénario, médiane des runs. `divergence` : au repos, l'écran est à plus de 8 pt "
              "de la place tenue. `missedReader` : sous la main, la place avait manqué un pas du lecteur. "
              "`readerInResize` : un mouvement sous la main pendant un redimensionnement. `unclaimed` : un "
              "mouvement que personne ne réclame. n/a : aucun événement dans tout le run.", "",
              "| scénario | événement | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    counted = {build: any(name in PLACE_EVENTS for run in by_build(runs, build) for entry in run["steps"]
                          for name in entry["calls"]) for build in builds}
    keys = sorted({(entry["scenario"], name) for run in runs for entry in run["steps"] for name in entry["calls"]
                   if name in PLACE_EVENTS}, key=lambda key: (key[0], PLACE_EVENTS.index(key[1])))
    if not keys:
        lines[-4:] = ["Aucun événement de place dans ces runs : zéro partout, ou builds antérieurs à l'état fantôme."]
    for scenario, name in keys:
        cells = []
        for build in builds:
            if not counted[build]:
                cells.append("n/a")
                continue
            per_run = [sum(entry["calls"].get(name, {}).get("passes", 0) for entry in run["steps"]
                           if entry["scenario"] == scenario) for run in by_build(runs, build)]
            cells.append(f"{median(per_run):g}")
        lines.append(f"| {scenario} | {name} | " + " | ".join(cells) + " |")
    lines.append("")


def document_table(runs, builds, lines):
    """The scroll bar resizing: how often the document's height changed during a gesture and in the
    rest after it, and the largest single change."""
    lines += ["## Hauteur du document (la barre de défilement)", "",
              "pendant le geste : changements, plus grand ; au repos qui suit : changements, dérive de l'origine",
              "", "| geste | corpus | " + " | ".join(builds) + " |", "|---|---|" + "---|" * len(builds)]
    keys = list(dict.fromkeys((entry["scenario"], entry["corpus"]) for run in runs for entry in run["steps"]
                              if entry["scenario"] in GESTURES))
    for scenario, corpus in keys:
        cells = []
        for build in builds:
            moving, resting = [], []
            for run in by_build(runs, build):
                steps = [entry for entry in run["steps"] if (entry["scenario"], entry["corpus"]) == (scenario, corpus)]
                moving.append(sum(entry["document"]["count"] for entry in steps if entry["phase"] in ("up", "down")))
                resting.append(sum(entry["document"]["count"] for entry in steps if entry["phase"].startswith("rest")))
                largest = max((entry["document"]["largest"] for entry in steps if entry["phase"] in ("up", "down")),
                              default=0)
                drift = max((entry["rest"]["originDrift"] for entry in steps if "rest" in entry), default=0)
                moving[-1] = (moving[-1], largest)
                resting[-1] = (resting[-1], drift)
            if not moving:
                cells.append("n/a")
                continue
            cells.append(f"{median([m[0] for m in moving]):.0f}, {median([m[1] for m in moving]):.0f} pt ; "
                         f"{median([r[0] for r in resting]):.0f}, {median([r[1] for r in resting]):.0f} pt")
        lines.append(f"| {scenario} | {corpus} | " + " | ".join(cells) + " |")
    lines.append("")


def stream_report(directory):
    """Median over passes of what each delta and each keystroke cost the main thread."""
    runs = []
    for meta_path in sorted(Path(directory).glob("*/stream.meta.json")):
        result_path = meta_path.with_name("stream.json")
        runs.append((json.loads(meta_path.read_text()),
                     json.loads(result_path.read_text()) if result_path.exists() else None))
    if not runs:
        raise SystemExit(f"no stream runs under {directory}")
    builds = list(dict.fromkeys(meta["build"] for meta, _ in runs))
    corpora = list(dict.fromkeys(meta["corpus"] for meta, _ in runs))
    missing = sum(result is None for _, result in runs)
    lines = ["# Stream en release (StreamProbe)", "",
             f"Builds : {', '.join(builds)}. Runs : {len(runs)} ({missing} sans rapport). Charge avant chaque run : "
             + ", ".join(f"{meta.get('loadBefore', 0):.1f}" for meta, _ in runs) + ".", "",
             "Médiane des passes : CPU du thread principal ms par delta et par frappe, p95 des frames pendant "
             "le stream ms, part des frames perdues, rangées de la conversation.", "",
             "| corpus | " + " | ".join(builds) + " |", "|---|" + "---|" * len(builds)]
    for corpus in corpora:
        cells = []
        for build in builds:
            results = [result for meta, result in runs
                       if result and (meta["build"], meta["corpus"]) == (build, corpus)]
            if not results:
                cells.append("n/a")
                continue
            streaming = [result["streaming"] for result in results]
            pick = lambda key: median([part[key] for part in streaming])
            configurations = {result.get("configuration") for result in results}
            cells.append(f"{pick('mainThreadCpuMsPerDelta'):.1f} ms/delta, "
                         f"{median([r['typing']['mainThreadCpuMsPerKeystroke'] for r in results]):.1f} ms/frappe, "
                         f"p95 {pick('p95Ms'):.0f} ms, {100 * pick('droppedShare'):.0f} % perdues, "
                         f"{median([r['sessionRows'] for r in results]):.0f} rangées"
                         + ("" if configurations == {"release"} else f" ({', '.join(map(str, configurations))})"))
        lines.append(f"| {corpus} | " + " | ".join(cells) + " |")
    text = "\n".join(lines) + "\n"
    Path(directory, "stream.md").write_text(text)
    print(text)
    return 1 if missing else 0


def main():
    command, *arguments = sys.argv[1:] or ["help"]
    if command == "seed":
        seed(arguments[0])
    elif command == "plan":
        manifest, output, size, *scenarios = arguments
        plan(manifest, output, size, scenarios or ALL_SCENARIOS)
    elif command == "analyse":
        print(json.dumps(analyse(arguments[0]), indent=1))
    elif command == "report":
        sys.exit(report(arguments[0]))
    elif command == "stream-report":
        sys.exit(stream_report(arguments[0]))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
