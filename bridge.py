#!/usr/bin/python3
"""Copies the Apple Notes folder "Quiet" into the Quiet app.

  bridge.py [run] [--dry-run]    copy what changed (--dry-run: only say what would happen)
  bridge.py status               the last run

One way only: nothing is ever written to Apple Notes.
"""
import argparse
import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import zipfile
from collections import namedtuple
from html.parser import HTMLParser
from itertools import groupby

HOME = os.path.expanduser("~")
DATA = os.path.join(HOME, "Library/Application Support/quiet-notes-bridge")
LOG = os.path.join(HOME, "Library/Logs/quiet-notes-bridge.log")
NOTES_FOLDER = "Apple Notes"
ASSETS = ".assets/apple-notes"
KEPT = 30 * 86400  # unfinished writes
RETRY_EVERY = 3600  # asking for files can put a permission prompt on the screen
FILES_LIMIT = 300_000_000  # bytes, of one note's files together
SHORTCUT = "Quiet Bridge Files"
FORMAT = 3  # raise it when notes come out differently: each is then rendered once more


class BridgeError(Exception):
    """Its text is a short category, safe to log."""


class NotFound(BridgeError):
    pass


class Stale(BridgeError):
    pass


class Adopted(BridgeError):
    """Nothing was written: this document already has the content ("same"), or
    all but the files at its end: it has "fewer", or some we do not know ("near")."""

    def __init__(self, how, doc, rev):
        super().__init__("quiet-error")
        self.how, self.doc, self.rev = how, doc, rev


def category(error):
    return str(error) if isinstance(error, BridgeError) else "internal"


def describe(error):
    """For the log: also the type of an unexpected error, never its text."""
    return category(error) + ("" if isinstance(error, BridgeError) else " " + type(error).__name__)


# --- Notes HTML to Markdown ---------------------------------------------------

URL = re.compile(r"(?:https?://|\bwww\.)[^\s<>\"]+", re.I)
MONO = re.compile(r"menlo|courier|monaco|mono", re.I)
VOID = {"br", "img", "hr", "meta", "link", "col", "input", "wbr"}
MARKS = {"b": "b", "strong": "b", "i": "i", "em": "i", "s": "s", "strike": "s", "del": "s",
         "tt": "code", "code": "code", "pre": "code"}
HEADING_TAGS = {"h1": 24, "h2": 18}
HEADINGS = {24: "# ", 18: "## "}
LINE_TAGS = {"div", "p", "li", "h1", "h2", "h3"}


def squash(text):
    return " ".join(text.split())


def escape(text):
    """Also breaks up web addresses, or Quiet would link them inside a link's own text."""
    text = re.sub(r"([\\`*_~\[\]<>|$#!&])", r"\\\1", text)
    return re.sub(r"(www)(\.)|(https?)(:)", r"\1\3\\\2\4", text, flags=re.I)


def escape_start(line):
    """Text that would open a list at the start of a line."""
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", re.sub(r"^([-+])", r"\\\1", line))


def link_target(url):
    return urllib.parse.quote(url, safe="%/:?#@!$&'+,;=~-._")


def text_md(text):
    """Escaped text in which bare web addresses are links."""
    out, at = [], 0
    for match in URL.finditer(text):
        url = match.group().rstrip(".,;:!?'")
        if url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        target = "https://" + url if url[:4].lower() == "www." else url
        out += [escape(text[at:match.start()]), "[%s](%s)" % (escape(url), link_target(target))]
        at = match.start() + len(url)
    return "".join(out) + escape(text[at:])


def code_md(text):
    ticks = max(map(len, re.findall("`+", text)), default=0)
    fence, pad = "`" * (ticks + 1), " " if ticks else ""
    return fence + pad + text + pad + fence


def run_md(text, style, in_cell):
    core = text.strip(" \t\xa0")
    if not core:
        return text
    if style.get("code"):
        md = code_md(core.replace("|", "\\|") if in_cell else core)
    else:
        md = escape(core) if style.get("href") else text_md(core)
    for mark, sign in (("i", "*"), ("b", "**"), ("s", "~~")):
        if style.get(mark):
            md = sign + md + sign
    start = text.index(core)
    return text[:start] + md + text[start + len(core):]


def line_md(runs, in_cell=False, heading=False):
    def look(run):
        return {k: v for k, v in run[1].items() if k != "size" and not (heading and k == "b")}

    out = []
    for href, group in groupby(runs, key=lambda run: run[1].get("href")):
        md = "".join(run_md("".join(text for text, _ in same), style, in_cell)
                     for style, same in groupby(group, key=look))
        out.append("[%s](%s)" % (md, link_target(href)) if href and md.strip() else md)
    return escape_start("".join(out).strip(" \t"))


class Converter(HTMLParser):
    """picture(src) saves an inline picture and returns its path, or None if it cannot."""

    def __init__(self, picture):
        super().__init__(convert_charrefs=True)
        self.picture = picture
        self.tables = 0
        self.pictures = 0
        self.blocks = []      # (kind, markdown, plain text)
        self.runs = []        # (text, style) of the line being read
        self.open = []        # (tag, style)
        self.lists = []       # [tag, items so far]
        self.depth = 0        # level of the last item written
        self.marker = False   # an <li> whose first line is still to come
        self.rows = None
        self.cell = None
        self.touched = False  # this <div> already produced something
        self.last_src = None

    def style(self):
        merged = {}
        for _, style in self.open:
            merged.update(style)
        return merged

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        if tag == "br":
            return self.line_break()
        if tag == "img":
            return self.image(attrs.get("src", ""))
        if tag in VOID:
            return
        css = attrs.get("style", "")
        style = {MARKS[tag]: True} if tag in MARKS else {}
        if tag in HEADING_TAGS:
            style["size"] = HEADING_TAGS[tag]
        size = re.search(r"font-size:\s*(\d+)", css)
        if size:
            style["size"] = int(size.group(1))
        if MONO.search(attrs.get("face", "")) or MONO.search("".join(re.findall(r"font-family:([^;]*)", css))):
            style["code"] = True
        if "line-through" in css:
            style["s"] = True
        if tag == "a" and re.match(r"(https?|mailto|tel):", attrs.get("href", "").strip(), re.I):
            style["href"] = attrs["href"].strip()
        if tag in LINE_TAGS or tag in ("ul", "ol", "table", "td", "th"):
            self.flush()
            self.touched = False
        if tag in ("ul", "ol"):
            self.lists.append([tag, 0])
        elif tag == "li" and self.lists:
            self.lists[-1][1] += 1
            self.marker, self.last_src = True, None
        elif tag == "table":
            self.rows = []
            self.tables += 1
        elif tag == "tr" and self.rows is not None:
            self.rows.append([])
        elif tag in ("td", "th") and self.rows:
            self.cell, self.last_src = [], None
        self.open.append((tag, style))

    def handle_endtag(self, tag):
        if tag not in [name for name, _ in self.open]:
            return
        while self.open.pop()[0] != tag:
            pass
        if tag in LINE_TAGS or tag in ("ul", "ol", "table", "td", "th"):
            self.flush()
        if tag in ("ul", "ol") and self.lists:
            self.lists.pop()
            if not self.lists:
                self.depth, self.marker = 0, False
        elif tag in ("td", "th") and self.cell is not None:
            self.rows[-1].append("<br>".join(self.cell))
            self.cell = None
        elif tag == "table" and self.rows is not None:
            self.table()

    def handle_data(self, data):
        self.runs.append((re.sub(r"[\r\n]+", " ", data), self.style()))

    def line_break(self):
        if any(text.strip() for text, _ in self.runs):
            self.flush()
        elif not self.touched and not self.lists and self.cell is None:
            self.runs, self.last_src = [], None
            self.blocks.append(("code", "", "") if self.style().get("code") else ("blank", "", ""))

    def flush(self):
        runs, self.runs = self.runs, []
        shown = [(text, style) for text, style in runs if text.strip()]
        if not shown:
            return
        self.touched, self.last_src = True, None
        plain = "".join(text for text, _ in runs)
        if self.cell is not None:
            self.cell.append(line_md(runs, in_cell=True))
        elif self.lists:
            self.item(line_md(runs))
        elif all(style.get("code") for _, style in shown):
            self.blocks.append(("code", plain.replace("\xa0", " ").rstrip(), plain))
        else:
            prefix = HEADINGS.get(shown[0][1].get("size"), "")
            href = shown[0][1].get("href")
            # A title that links somewhere else must stay: the title alone would lose the link.
            kind = "linked" if href and href.rstrip("/") != plain.strip().rstrip("/") else "text"
            self.blocks.append((kind, prefix + line_md(runs, heading=bool(prefix)), plain))

    def item(self, line):
        if self.marker or not self.depth:
            self.depth, self.marker = min(len(self.lists), self.depth + 1), False
            tag, number = self.lists[-1]
            sign = "%d. " % max(number, 1) if tag == "ol" else "- "
            self.blocks.append(("list", "    " * (self.depth - 1) + sign + line, ""))
        else:
            self.blocks.append(("list", "\n" + "    " * self.depth + line, ""))

    def image(self, src):
        self.flush()
        if src == self.last_src:  # Notes repeats some pictures back to back
            return
        self.pictures += 1
        path = self.picture(src)
        if not path:
            md = "Picture not copied. Open it in Apple Notes."
        elif self.cell is not None:  # Quiet shows no picture inside a table cell
            md = "[Picture](%s)" % path
        else:
            md = "![Picture](%s)" % path
        if self.cell is not None:
            self.cell.append(md)
        elif self.lists:
            if self.marker:
                self.item("Picture")
            self.item(md)
        else:
            self.blocks.append(("image", md, ""))
        self.touched, self.last_src = True, src

    def table(self):
        rows, self.rows = [row for row in self.rows if row], None
        if not rows:
            return
        width = max(map(len, rows))
        lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in rows]
        lines.insert(1, "|" + " --- |" * width)
        self.blocks.append(("table", "\n".join(lines), ""))
        self.touched = True

    def markdown(self, name):
        blocks = self.blocks
        while blocks and blocks[0][0] == "blank":
            blocks.pop(0)
        if blocks and blocks[0][0] in ("text", "code") and squash(blocks[0][2]) == squash(name):
            blocks.pop(0)
        out, before = [], "blank"
        for kind, group in groupby(blocks, key=lambda block: block[0]):
            texts = [md for _, md, _ in group]
            if kind == "blank":
                before = kind
                continue
            if before == "blank" and out:
                out.append("&nbsp;")  # Quiet reads this as one empty line
            if kind == "code":
                code = "\n".join(texts).strip("\n")
                fence = "`" * max(3, 1 + max(map(len, re.findall("`+", code)), default=0))
                out += [fence + "\n" + code + "\n" + fence] if code else []
            else:
                out.append(("\n" if kind == "list" else "\n\n").join(texts))
            before = kind
        return "\n\n".join(out)


# --- the outside world: Notes and Quiet ----------------------------------------

def execute(args, missing, failed, timeout, stdin=None):
    try:
        return subprocess.run(args, input=stdin, timeout=timeout, encoding="utf-8", errors="replace",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError:
        raise BridgeError(missing)
    except (OSError, subprocess.TimeoutExpired):
        raise BridgeError(failed)


class Notes:
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "notes.js")

    def call(self, *args):
        done = execute(["/usr/bin/osascript", "-l", "JavaScript", self.script, *args],
                       "notes-error", "notes-error", 300)
        if done.returncode:
            raise BridgeError("notes-permission" if "-1743" in done.stderr else "notes-error")
        try:
            return json.loads(done.stdout)
        except ValueError:
            raise BridgeError("notes-error")

    def list(self):
        """(notes, how many could not be read, titles in other folders named Quiet
        or None when those could not be read)"""
        found = self.call("list")
        if not found.get("folder"):
            raise BridgeError("notes-folder-missing")
        return found["notes"], found.get("failed", 0), found.get("others")

    def export(self, note_id, out_dir):
        return self.call("export", note_id, out_dir)


class Shortcut:
    """Shortcuts sees the files Notes hides from scripts, such as PDFs."""

    program = "/usr/bin/shortcuts"

    def files(self, title):
        """[(name, bytes)] of the notes with this title. Any failure is an exception."""
        with tempfile.TemporaryDirectory(prefix="quiet-notes-bridge-") as folder:
            question, answer = os.path.join(folder, "title.txt"), os.path.join(folder, "files.zip")
            with open(question, "w", encoding="utf-8") as file:
                file.write(title)
            # A permission prompt nobody answers ends here: stopping the command closes it.
            subprocess.run([self.program, "run", SHORTCUT, "--input-path", question, "--output-path", answer],
                           check=True, timeout=120, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return unzip(answer)  # no such file when no note matched

    def missing(self):
        """Whether it is certain that the shortcut is not there."""
        try:
            names = subprocess.run([self.program, "list"], check=True, timeout=20, encoding="utf-8",
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return SHORTCUT not in names.split("\n")


def unzip(path):
    """The plain files in a zip as [(base name, bytes)]; nothing is unpacked to disk."""
    files = []
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > 1000 or sum(entry.file_size for entry in entries) > FILES_LIMIT:
            raise ValueError("too large")
        for entry in entries:
            name = entry.filename
            if not entry.flag_bits & 0x800:  # macOS writes UTF-8 without saying so
                try:
                    name = name.encode("cp437").decode("utf-8")
                except UnicodeError:
                    pass
            base = name.replace("\\", "/").split("/")[-1]
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if base and not name.startswith("__MACOSX/") and kind in (0, stat.S_IFREG):
                files.append((base, archive.read(entry)))
    return files


# Creates a document, unless one with the same content is already there: a run
# may have stopped before it was recorded, or this is a new Mac. The new one is
# staged first, because only Quiet can say how it writes our Markdown back. A
# script that throws writes nothing. Quiet's Markdown leaves out colours, icons
# and comments, so a document with any of those counts as edited by the user.
CREATE = r"""
const {top, name, title, md, base, own, known, keep, loose, certain} = INPUT;
const folder = top ? top + "/" + name : name;
let there = true;
try { lib.info(folder + "/"); } catch (e) {
  if (e.code !== "not_found") throw e;
  there = false;
  lib.mkdir(name, top ? {folder: top} : {});
}
const fresh = lib.create(title, {folder, md});
const adopt = (how, found) => { throw new Error("ADOPT " + how + " " + found.id + " " + found.rev); };
// Takes the links and lines about files off the end of a text.
const FILE = /\n\n(?:(\[(?:\\.|[^\\\]])*\]\(\.assets\/apple-notes\/[^)\s]*\))|(?:Attachment not copied: [^\n]*|1 file in this note was not copied\.|\d+ files in this note were not copied\.) Open it in Apple Notes\.|The files above may be out of date\. Check them in Apple Notes\.)$/;
const split = text => {
  const links = [];
  let body = "\n\n" + text.trim(), found;
  while ((found = body.match(FILE))) {
    body = body.slice(0, found.index);
    if (found[1]) links.push(found[1]);
  }
  return {body, links};
};
{
  const same = e => e.kind === "doc" && !known.includes(e.id) && !known.includes(e.path) &&
    (e.title === fresh.title || e.title === base || e.title.startsWith(base + " (Apple Notes, "));
  const ids = there && !keep ? lib.ls(folder).filter(same).map(e => e.id) : [];
  const wanted = fresh.markdown(), ours = split(wanted), near = [], fewer = [];
  for (const id of own ? [own, ...ids] : ids) {
    const doc = lib.doc(id), text = doc.markdown(), theirs = split(text);
    if (text !== wanted && !(loose && theirs.body === ours.body)) continue;
    const xml = lib.call("read", {doc: id, as: "xml"}).text;
    if (/<(title|p|h\d)\s|<(comments|span)\b|<li (?!seq="\d+">)|<[^>]*-color=/.test(xml)) continue;
    const found = {id, rev: doc.rev, text};
    if (text === wanted) adopt("same", found);
    // A link we do not have may be another note's, perhaps a deleted one, or have the user's own label.
    if (theirs.links.every(link => ours.links.includes(link))) fewer.push(found);
    else if (!certain) near.push(found);
  }
  for (const [how, all] of [["fewer", fewer], ["near", near]])
    if (all.length && all.every(other => other.text === all[0].text)) adopt(how, all[0]);
}
if (keep) adopt("same", {id: own, rev: keep});
"""

REPLACE = """
const doc = lib.doc(INPUT.doc, {rev: INPUT.rev});
for (const block of doc.blocks().filter(b => !b.depth)) doc.remove(block.id);
if (INPUT.md) doc.append(INPUT.md);
"""

RENAME = """
const doc = lib.doc(INPUT.doc, {rev: INPUT.rev});
const xml = lib.call("read", {doc: INPUT.doc, as: "xml"}).text;
doc.rename(INPUT.title);
return {xml};
"""

READ = """
const doc = lib.doc(INPUT.doc);
return {title: doc.title, rev: doc.rev, xml: lib.call("read", {doc: INPUT.doc, as: "xml"}).text};
"""


class Quiet:
    """Titles and text only ever go in through stdin: any program can read the
    arguments of another. library: a folder to use on its own, for tests."""

    def __init__(self, folder=None, library=None):
        self.folder, self.library = folder, library
        self.program = next((path for path in (
            HOME + "/.local/bin/quiet",
            HOME + "/Applications/Quiet.app/Contents/MacOS/quiet",
            "/Applications/Quiet.app/Contents/MacOS/quiet") if os.access(path, os.X_OK)), None)

    def call(self, *args, stdin=""):
        """The JSON values the command printed, one a line."""
        if not self.program:
            raise BridgeError("quiet-missing")
        args = [self.program, *args, "--json"] + (["--library", self.library] if self.library else [])
        done = execute(args, "quiet-missing", "quiet-error", 90, stdin)
        if done.returncode == 0:
            try:
                return [json.loads(line) for line in done.stdout.split("\n") if line.strip()]
            except ValueError:
                raise BridgeError("quiet-error")
        error = {}
        for line in done.stderr.split("\n"):
            try:
                error = json.loads(line)["error"]
            except (ValueError, KeyError, TypeError):
                pass  # a plain note before the error
        code = error.get("code")
        if done.returncode == 3 and code == "not_found":
            raise NotFound("quiet-error")
        if done.returncode == 4 and code == "stale_rev":
            raise Stale("quiet-error")
        found = re.match(r"ADOPT (\S+) (\S+) (\S+)", error.get("message") or "")
        if code == "script_error" and found:
            raise Adopted(*found.groups())
        raise BridgeError("quiet-error")

    def script(self, code, **values):
        """Runs a script, one transaction; returns what it printed."""
        return self.call("run", "-", stdin="const INPUT = %s;\n%s" % (json.dumps(values), code))

    @staticmethod
    def change(printed, action):
        for change in printed[-1].get("changes", []) if printed else []:
            if change.get("action") == action and change.get("rev"):
                return change
        raise BridgeError("quiet-error")

    def tops(self):
        if self.library:
            return [{"arg": "", "dir": self.library, "default": True,
                     "available": os.path.isdir(os.path.join(self.library, ".quiet"))}]
        return self.call("ls")[0]

    @staticmethod
    def usable(top):
        return bool(top.get("available") and top.get("dir") and os.path.isdir(top["dir"]))

    def top(self):
        """The top folder to write into: (name for paths, directory)."""
        for top in self.tops():
            if self.folder in (top.get("arg"), top.get("key")) if self.folder else top.get("default"):
                if self.usable(top):
                    return top["arg"], top["dir"]
        raise BridgeError("quiet-unavailable")

    def require(self, directory):
        """A document can only count as trashed while every library folder can be read."""
        tops = self.tops()
        if not all(map(self.usable, tops)) or directory not in [top["dir"] for top in tops]:
            raise BridgeError("quiet-unavailable")

    def info(self, item):
        return self.script("return lib.info(INPUT.item);", item=item)[0]

    def write(self, name, title, md, base=None, own=None, known=(), keep=None, loose=False, certain=False):
        """Creates a document in the folder `name` of the top folder. A document
        of the same title and content that is not in `known` is taken instead,
        and so is `own`. With `keep`, a rev, nothing is created: when `own`
        has other content it is returned with that rev. With `loose`, a document
        that only differs in the files at its end will do; when ours are `certain`,
        it may only lack some. Returns (id or path, rev, "created" or how it matches)."""
        title = re.sub(r"[\x00-\x1f\x7f]+", " ", title)
        try:
            printed = self.script(CREATE, top=self.top()[0], name=name, title=title, md=md,
                                  base=base or title, own=own, known=list(known), keep=keep, loose=loose, certain=certain)
        except Adopted as same:
            return same.doc, same.rev, same.how
        # Not the path the script saw: with the title taken, only `changes` has the real one.
        created = self.change(printed, "created")
        return created["path"], created["rev"], "created"

    def update(self, doc, rev, md):
        """Replaces the body; returns the new rev."""
        return self.change(self.script(REPLACE, doc=doc, rev=rev, md=md), "saved")["rev"]

    def rename(self, doc, rev, title):
        """Returns the new rev, or the old one when someone edited the document
        meanwhile. Quiet does not say what a rename makes of the rev, so a later
        one is only ours if the text is exactly what it was before the rename."""
        def body(xml):
            return xml.partition("</title>")[2]

        before = self.script(RENAME, doc=doc, rev=rev, title=title)[0]["xml"]
        after = self.script(READ, doc=doc)[0]
        plain = after["xml"].startswith("<title>")  # an icon or cover would be an edit
        ours = plain and after["title"] == title and body(after["xml"]) == body(before)
        return after["rev"] if ours else rev


# --- state and settings -------------------------------------------------------

def write_json(path, value):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path))  # made with mode 600
    try:
        with os.fdopen(handle, "w") as file:
            json.dump(value, file, indent=1)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def read_json(path):
    """{} when there is no such file. A damaged one is an error: starting from
    an empty state would copy every note a second time."""
    try:
        with open(path) as file:
            return json.load(file)
    except FileNotFoundError:
        return {}


# --- the copy -----------------------------------------------------------------

IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".tiff", ".tif", ".bmp"}


def is_image(name):
    return os.path.splitext(name)[1].lower() in IMAGES


def short_hash(data):
    return hashlib.sha256(data).hexdigest()[:12]


def keep_asset(library, name, data):
    """Copies a file into the library; returns its path relative to it."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(name)).lstrip(".")[-80:] or "file"
    relative = "%s/%s-%s" % (ASSETS, short_hash(data), safe)
    target = os.path.join(library, relative)
    if not os.path.exists(target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".")
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(data)
            os.chmod(temporary, 0o644)
            os.replace(temporary, target)
        except BaseException:
            os.unlink(temporary)
            raise
    return relative


def same_name(name):
    return unicodedata.normalize("NFC", squash(name)).casefold()


# files: [[name, path]] linked because of more_files, given: those the shortcut gave now
# (None: it was not asked), certain: they are all there is, outdated: the document says so.
Rendered = namedtuple("Rendered", "md missing hidden files given certain outdated")


def render(note, out_dir, library, more_files=lambda hidden: (None, []), changed=False):
    """A note as Markdown, its files copied. Only when Notes hides some of them,
    more_files(how many) is asked: (the shortcut's [(name, bytes)] or None, the
    [[name, path]] linked before). changed: the note is not the one those came from."""
    shown, slots = set(), []  # slots: (name, place of its "not copied" line or None) of listed files

    def link(name, content):
        """Shows a file, or links it when it is not a picture: (path, Markdown)."""
        name = squash(name)
        path = content if isinstance(content, str) else keep_asset(library, name, content)
        return path, "%s[%s](%s)" % ("!" if is_image(name) else "", escape(name), path)

    def picture(src):
        match = re.match(r"data:image/([a-z]+)[^,]*;base64,", src[:100], re.I)
        try:
            data = base64.b64decode(src[match.end():]) if match else b""
        except binascii.Error:
            data = b""
        if not data:
            return None
        shown.add(short_hash(data))
        return keep_asset(library, "picture." + match.group(1).lower(), data)

    converter = Converter(picture)
    converter.feed(note["body"])
    converter.close()
    converter.flush()
    parts, missing = [converter.markdown(note["name"])], 0
    in_body = set(shown)
    # Notes gives a table no name; any other nameless attachment is one it cannot hand over.
    nameless = sum(attachment["name"] is None for attachment in note["attachments"])
    attachments = [attachment for attachment in note["attachments"] if attachment["name"] is not None]
    attachments += [{"name": "unnamed"}] * (nameless - converter.tables)
    listed_pictures = 0
    for attachment in attachments:
        name = squash(attachment["name"])
        listed_pictures += is_image(name)
        path = os.path.join(out_dir, os.path.basename(attachment.get("file") or ""))
        if not attachment.get("file") or os.path.islink(path) or not os.path.isfile(path):
            missing += 1
            slots.append((same_name(name), len(parts)))
            parts.append("Attachment not copied: %s. Open it in Apple Notes." % escape(name))
            continue
        with open(path, "rb") as file:
            data = file.read()
        slots.append((same_name(name), None))
        listed_pictures += short_hash(data) in in_body and not is_image(name)
        # A picture Notes converted for the body appears twice: better than losing one.
        if short_hash(data) not in shown:
            shown.add(short_hash(data))
            parts.append(link(attachment["name"], data)[1])
    # What is in the note but neither in its body nor listed, such as a PDF. The
    # pictures in the body and the listed ones are the same, so the larger count holds.
    others = len(attachments) - listed_pictures
    hidden = note.get("objects", 0) - converter.tables - max(converter.pictures, listed_pictures) - others
    left = hidden = max(hidden, 0)
    linked, filled, given, certain, outdated = [], set(), None, not hidden, False

    def sort(found):
        """Tells files that were listed, by place, from hidden ones. The zip numbers equal names."""
        free, places, rest = list(slots), [], found
        for numbered in (False, True):
            waiting, rest = rest, []
            for name, content in waiting:
                key = same_name(re.sub(r"-\d+(\.[^.]*)?$", r"\1", name) if numbered else name)
                slot = next((slot for slot in free if slot[0] == key), None)
                if slot:
                    free.remove(slot)
                    places += [(slot[1], name, content)] if slot[1] is not None else []
                else:
                    rest.append((name, content))
        # The name of a kept asset starts with its hash.
        return places, [(name, content) for name, content in rest if (
            os.path.basename(content)[:12] if isinstance(content, str) else short_hash(content)) not in shown]

    def use(places, rest):
        nonlocal missing, left
        for place, name, content in places + [(None, *file) for file in rest]:
            if place in filled:
                continue
            path, md = link(name, content)
            linked.append([name, path])
            shown.add(os.path.basename(path)[:12])
            if place is None:
                parts.append(md)
                left -= 1
            else:
                parts[place] = md
                filled.add(place)
                missing -= 1

    if hidden:
        answer, before = more_files(hidden)
        if answer is not None:
            places, rest = sort(answer)
            if len(rest) <= hidden:  # with more, some may belong to another note
                use(places, rest)
                certain = len(rest) == hidden
            given = list(linked)
        if not certain:
            use(*sort(before))
            outdated = changed and len(linked) > len(given or [])
    if outdated:
        parts.append("The files above may be out of date. Check them in Apple Notes.")
    if left > 0:
        missing += left
        parts.append("%s not copied. Open it in Apple Notes." % (
            "1 file in this note was" if left == 1 else "%d files in this note were" % left))
    return Rendered("\n\n".join(filter(None, parts)), missing, hidden, linked, given, certain, outdated)


class Bridge:
    def __init__(self, data, notes, quiet, log=print, shortcut=None):
        self.path = os.path.join(data, "state.json")
        self.notes, self.quiet, self.log = notes, quiet, log
        self.shortcut = shortcut
        self.titles = []  # (note id, title) of every note the shortcut could find
        self.all_titles = False  # whether that list is complete
        self.stopped = False  # the shortcut went unanswered in this run
        self.state = {"notes": {}, "pending": {}, "asked": {}, "paused": 0, "last": {}, **read_json(self.path)}
        self.errors = []
        self.locked = 0
        self.listed = None  # the ids of all notes, when every one could be read
        self.missing = 0  # attachments that could not be copied in this run

    def save(self):
        write_json(self.path, self.state)

    def fail(self, error, what):
        self.errors.append(category(error))
        self.log("%s: %s" % (what, describe(error)))

    def intend(self, key):
        """Notes down a write before it happens, for a run that stops halfway."""
        self.state["pending"][key] = {"at": int(time.time())}
        self.save()

    def settle(self, key):
        """Saves the state that now includes the write."""
        self.state["pending"].pop(key, None)
        self.save()

    def known(self, but=None):
        """Documents that belong to another note. A note no longer listed does not
        count: iCloud can give every note a new id."""
        return [entry["doc"] for key, entry in self.state["notes"].items()
                if key != but and (self.listed is None or key in self.listed)]

    # Apple Notes

    def copy_notes(self):
        last = self.state["last"]
        try:
            listed, failed, others = self.notes.list()
            self.quiet.top()  # with no library, fail once and not once per note
        except Exception as error:
            return self.fail(error, "notes")
        if failed:
            self.fail(BridgeError("notes-error"), "%d notes could not be read" % failed)
        else:
            self.listed = {note["id"] for note in listed}
        self.locked = sum(note["locked"] for note in listed)
        self.titles = [(note["id"], squash(note["name"]).casefold()) for note in listed]
        self.titles += [(None, squash(title).casefold()) for title in others or []]
        self.all_titles = not failed and others is not None
        # The note asked longest ago first, so one unanswered prompt cannot hold up the rest for ever.
        for note in sorted(listed, key=lambda note: self.state["notes"].get(note["id"], {}).get("tried", 0)):
            if note["locked"]:
                continue
            try:
                self.copy_note(note)
            except Exception as error:
                self.fail(error, note["id"])
        last["notes"], last["locked"] = len(listed) - self.locked, self.locked
        # Only on the run that copied the note: the document itself keeps saying so,
        # and a lasting error would hide a real one.
        if self.missing:
            self.errors.append("attachment")

    def due(self, entry):
        """Whether to try again for files that could not be copied."""
        now = time.time()
        return bool(entry.get("uncopied") and not entry.get("trashed") and
                    now - entry.get("tried", 0) >= RETRY_EVERY and now - self.state["paused"] >= RETRY_EVERY)

    def hidden_files(self, note, title, hidden, entry, library):
        """The files of a note that Notes hides: (what the shortcut gives, None when
        it cannot be asked or fails, what an earlier run linked)."""
        wanted, now = squash(title).casefold(), int(time.time())
        # It finds notes by title, so a shared title could bring another note's files.
        shared = any(key != note["id"] and other == wanted for key, other in self.titles)
        asked = self.state["asked"].get(note["id"], {})
        recent = asked.get("modified") == note["modified"] and now - asked["at"] < RETRY_EVERY

        def kept(files):
            return [file for file in files if os.path.isfile(os.path.join(library, file[1]))]

        before = kept(entry.get("files", [])) if entry else []
        if recent and asked.get("hidden") == hidden:  # it answered, but the write failed
            return kept(asked["files"]), before
        if self.shortcut and self.all_titles and wanted and not (recent or shared or self.stopped):
            self.state["asked"][note["id"]] = {"modified": note["modified"], "at": now}
            try:
                return self.shortcut.files(title), before
            except Exception as error:
                if isinstance(error, subprocess.TimeoutExpired):
                    self.stopped, self.state["paused"] = True, now
                self.log("%s: no files from the shortcut (%s)" % (note["id"], type(error).__name__))
        return None, before

    def copy_note(self, note):
        entry = self.state["notes"].get(note["id"])
        same = bool(entry) and entry["modified"] == note["modified"]
        if same and entry.get("format") == FORMAT and not self.due(entry):
            return
        # A note not asked because of another's prompt is tried again before the others.
        checked = {"format": FORMAT, "tried": 0 if self.stopped else int(time.time())}
        info = self.find(note, entry) if entry and not (same and entry.get("trashed")) else None
        if entry and not info:
            if same:
                entry.update(checked)
                return self.save()
            if entry.get("trashed"):
                return
            entry = None
        if same and info["rev"] != entry["rev"] and note["id"] not in self.state["pending"]:
            entry.update(checked)  # edited in Quiet, and the note itself has not changed
            return self.save()
        with tempfile.TemporaryDirectory(prefix="quiet-notes-bridge-") as out_dir:
            exported = self.notes.export(note["id"], out_dir)
            if exported.get("moved"):
                return
            if exported["locked"]:  # locked since it was listed
                self.locked += 1
                return
            # Links to files are relative: they must be in the library that holds the document.
            ours = entry and not entry.get("provisional") and info["rev"] == entry["rev"]
            library = entry["library"] if ours else self.quiet.top()[1]
            confirmed = entry.get("confirmed", entry["modified"]) if entry else note["modified"]
            done = render(exported, out_dir, library, lambda hidden: self.hidden_files(
                note, exported["name"], hidden, entry, library), changed=confirmed != note["modified"])
        md = done.md
        if done.given is not None:
            self.state["asked"][note["id"]].update(files=done.given, hidden=done.hidden)
        # After the question, or the next try would come just before a refusal runs out.
        checked["tried"] = checked["tried"] and int(time.time())
        if entry and entry.get("provisional"):
            if same and not done.given and not done.certain:
                entry.update(checked)
                return self.save()
            # Match again with what is known now. That document is only written to once it
            # is certain to be this note's; if not, or if the note has changed, it stays.
            entry, same = None, False
        checked.update(uncopied=done.missing or int(not done.certain), files=done.files,
                       confirmed=confirmed if done.outdated else note["modified"])
        title = squash(exported["name"]) or "Untitled"
        digest = hashlib.sha256((title + "\0" + md).encode("utf-8", "replace")).hexdigest()
        # With a write still pending the document may hold something newer than the hash.
        if entry and entry["hash"] == digest and note["id"] not in self.state["pending"]:
            entry.update(checked, modified=note["modified"])
            return self.save()
        self.missing += done.missing
        fresh = dict(checked, modified=note["modified"], hash=digest, title=title)
        self.intend(note["id"])
        if entry and info["rev"] == entry["rev"]:
            try:
                entry["rev"] = self.quiet.update(entry["doc"], entry["rev"], md)
                self.save()
                if title != entry["title"]:
                    entry["rev"] = self.quiet.rename(entry["doc"], entry["rev"], title)
                entry.update(fresh)
                self.settle(note["id"])
                return self.log("%s: updated" % note["id"])
            except Stale:  # edited between the check and the write
                if library != self.quiet.top()[1]:
                    return  # the next run makes the copy, with its files in the other library
        name = title
        if entry:
            name = "%s (Apple Notes, %s)" % (title, time.strftime("%Y-%m-%d %H:%M"))
        # shortcut: a note edited again after an interrupted write finds other text here
        # and leaves an extra document, keep the written Markdown if that ever matters.
        doc, rev, how = self.quiet.write(NOTES_FOLDER, name, md, base=title,
                                         own=entry and entry["doc"], known=self.known(but=note["id"]),
                                         keep=entry["rev"] if same else None,
                                         loose=not entry and done.hidden > 0, certain=done.certain)
        if same and rev == entry["rev"]:  # edited in Quiet meanwhile
            entry.update(format=FORMAT, tried=checked["tried"])
            return self.settle(note["id"])
        if how != "created":
            found = self.quiet.info(doc)
            if how == "fewer":  # the next run puts the files in, unless it is edited first
                fresh.update(hash="", format=0, uncopied=max(done.missing, 1))
            elif how == "near":
                fresh["provisional"] = True
            if entry and doc == info["id"] and found["title"] != title:
                if found["title"] == entry["title"]:  # stopped between the body and the title
                    rev = self.quiet.rename(doc, rev, title)
                else:  # renamed by the user: with the old rev it still counts as edited
                    rev = entry["rev"]
            for key, other in list(self.state["notes"].items()):
                if other["doc"] in (doc, found["path"]):  # the same note under its old id
                    del self.state["notes"][key]
        self.state["notes"][note["id"]] = new = dict(fresh, doc=doc, rev=rev, library=library)
        self.settle(note["id"])
        self.log("%s: %s" % (note["id"], "matched a document already in Quiet" if how != "created"
                             else "edited in Quiet, new copy" if entry else "created"))
        if how == "created":  # until this works the path stands in for the id
            info = self.quiet.info(doc)
            if info["rev"] == rev:
                new["doc"] = info["id"]
                self.save()

    def find(self, note, entry):
        """The document of a note, None if it is gone."""
        for attempt in (1, 2):
            try:
                info = self.quiet.info(entry["doc"])
                entry.pop("trashed", None)
                if info["rev"] == entry["rev"]:
                    entry["doc"] = info["id"]
                return info
            except NotFound:
                if attempt == 1:  # look again once the library is known to be there
                    self.quiet.require(entry["library"])
        if "/" in entry["doc"]:  # only a path was known, and it may have been renamed
            return None
        entry.update(trashed=True, modified=note["modified"], format=FORMAT)
        self.save()
        self.log("%s: trashed in Quiet, left alone" % note["id"])
        return None

    def run(self):
        self.copy_notes()
        last = self.state["last"]
        last["at"] = int(time.time())
        self.state["pending"] = {key: write for key, write in self.state["pending"].items()
                                 if last["at"] - write["at"] < KEPT}
        self.state["asked"] = {key: asked for key, asked in self.state["asked"].items()
                               if last["at"] - asked["at"] < RETRY_EVERY}
        last["error"] = self.errors[0] if self.errors else None
        self.save()
        return not self.errors

    def dry_run(self):
        """Says what a run would do; writes nothing."""
        self.quiet.top()
        listed, failed, others = self.notes.list()
        if failed:
            print("%d notes could not be read" % failed)
        for note in listed:
            entry = self.state["notes"].get(note["id"])
            if note["locked"]:
                plan = "locked, skip"
            elif not entry:
                plan = "create, or match the same document already in Quiet"
            elif entry["modified"] == note["modified"] and not self.due(entry) and (
                    entry.get("format") == FORMAT or entry.get("trashed")):
                plan = "unchanged"
            else:
                try:
                    same = self.quiet.info(entry["doc"])["rev"] == entry["rev"]
                    plan = ("update if its text changed" if same else "edited in Quiet, leave alone"
                            if entry["modified"] == note["modified"] else "edited in Quiet: new copy if its text changed")
                except NotFound:
                    self.quiet.require(entry["library"])
                    plan = "trashed in Quiet, leave alone"
            print("%s: %s" % (note["id"], plan))


def show_status(data):
    state = read_json(os.path.join(data, "state.json"))
    last = state.get("last", {})
    if not last.get("at"):
        return print("No run yet.")
    print("Last run:   %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last["at"])))
    print("Notes:      %d in the folder, %d locked and skipped" % (last.get("notes", 0), last.get("locked", 0)))
    print("Trashed:    %d (in Quiet, left alone)" % sum(bool(n.get("trashed")) for n in state["notes"].values()))
    without = sum(bool(entry.get("uncopied")) and not entry.get("trashed") for entry in state["notes"].values())
    print("Not copied: files of %d notes%s" % (
        without, "; the shortcut \"%s\" is missing, run install.sh" % SHORTCUT if Shortcut().missing() else ""))
    print("Last error: %s" % (last.get("error") or "none"))


def log(line):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + line, flush=True)


def main():
    parser = argparse.ArgumentParser(description="Copy the Apple Notes folder \"Quiet\" into Quiet.")
    parser.add_argument("command", nargs="?", default="run", choices=["run", "status"])
    parser.add_argument("--dry-run", action="store_true", help="say what a run would do, write nothing")
    options = parser.parse_args()
    if options.command == "status":
        return show_status(DATA)

    # launchd stops the job with SIGTERM: leave normally, so temporary files are removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    config = read_json(os.path.join(DATA, "config.json"))
    bridge = Bridge(DATA, Notes(), Quiet(config.get("folder")), log, Shortcut())
    if options.dry_run:
        return bridge.dry_run()
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    with open(os.path.join(DATA, "lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return log("another run is still going")
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.truncate(LOG, 0)  # shortcut: drops the old log, rotate if it is ever needed
        # Read again under the lock: another run may have just finished.
        bridge = Bridge(DATA, bridge.notes, bridge.quiet, log, bridge.shortcut)
        return 0 if bridge.run() else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as problem:  # a traceback could show note contents
        log("stopped: " + describe(problem))
        sys.exit(1)
