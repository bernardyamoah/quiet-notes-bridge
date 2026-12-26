"""python3 -m unittest test_bridge   (no real Notes or Quiet)

With NOTES_BRIDGE_LIVE=DIR it also runs the real quiet CLI against a new
throwaway library inside DIR."""
import base64
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

import bridge
from bridge import BridgeError, NotFound, Stale

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
IMG = '<img src="data:image/png;base64,%s">' % base64.b64encode(PNG).decode()


def md(html, name="Title", picture=lambda src: "p.png"):
    converter = bridge.Converter(picture)
    converter.feed(html)
    converter.close()
    converter.flush()
    return converter.markdown(name)


def links(md):
    """The files, not pictures, that a document links: [(label, path)]."""
    return re.findall(r"(?<!!)\[((?:\\.|[^\\\]])*)\]\((\.assets/apple-notes/[^)]*)\)", md)


class FakeNotes:
    """notes: id -> dict(name, body, modified, locked, files, broken)."""

    def __init__(self):
        self.notes, self.exports, self.error, self.failed, self.moved = {}, [], None, 0, False
        self.others = []

    def put(self, note_id, name, body="", modified="1", locked=False, files=(), broken=(), objects=None):
        self.notes[note_id] = dict(name=name, body=body, modified=modified, locked=locked, files=files, broken=broken,
                                   objects=objects)

    def list(self):
        if self.error:
            raise BridgeError(self.error)
        return [dict(id=i, name=n["name"], modified=n["modified"], locked=n["locked"])
                for i, n in self.notes.items()], self.failed, self.others

    def export(self, note_id, out_dir):
        self.exports.append(note_id)
        if self.moved:
            return {"moved": True}
        note = self.notes[note_id]
        if note["body"] is None:
            raise BridgeError("notes-error")
        attachments = []
        for number, (name, data) in enumerate(note["files"]):
            with open(os.path.join(out_dir, "%d-x" % number), "wb") as file:
                file.write(data)
            attachments.append({"name": name, "file": "%d-x" % number})
        attachments += [{"name": name, "error": "secret detail"} for name in note["broken"]]
        count = {} if note["objects"] is None else {"objects": note["objects"]}
        return dict(locked=note["locked"], name=note["name"], body=note["body"], attachments=attachments, **count)


class FakeShortcut:
    """answers: title -> files, or an exception to raise."""

    def __init__(self, **answers):
        self.answers, self.asked = answers, []

    def files(self, title):
        self.asked.append(title)
        answer = self.answers.get(title, FileNotFoundError())
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeQuiet:
    def __init__(self, directory):
        self.directory, self.docs, self.down, self.race = directory, {}, False, False

    def check(self):
        if self.down:
            raise BridgeError("quiet-error")

    def top(self):
        self.check()
        return "Top", self.directory

    def require(self, directory):
        self.check()

    def info(self, item):
        self.check()
        for doc in self.docs.values():
            if item in (doc["id"], doc["path"]):
                return doc
        raise NotFound("quiet-error")

    def write(self, name, title, md, base=None, own=None, known=(), keep=None, loose=False, certain=False):
        self.check()
        for doc in self.docs.values():
            same = doc["title"] in (title, base or title) and not {doc["id"], doc["path"]} & set(known)
            if (same and not keep or own in (doc["id"], doc["path"])) and doc["md"] == md:
                return doc["id"], doc["rev"], "same"
        if keep:
            return own, keep, "same"
        for how in ("fewer", "near") if loose else ():
            found = [doc for doc in self.docs.values() if doc["title"] in (title, base or title)
                     and not {doc["id"], doc["path"]} & set(known) and self.body(doc["md"]) == self.body(md)
                     and (set(links(doc["md"])) <= set(links(md))) == (how == "fewer")]
            if found and all(doc["md"] == found[0]["md"] for doc in found) and not (certain and how == "near"):
                return found[0]["id"], found[0]["rev"], how
        number = len(self.docs) + 1
        self.docs[number] = dict(id="id%d" % number, path="Top/%s/%d.xml" % (name, number), rev="r1", title=title, md=md)
        return self.docs[number]["path"], "r1", "created"

    @staticmethod
    def body(md):
        parts = md.split("\n\n")
        while parts and re.match(r"\[.*\]\(\.assets/|.* not copied.*Apple Notes\.$|The files above", parts[-1]):
            parts.pop()
        return parts

    def expect(self, doc, rev):
        info = self.info(doc)
        if self.race or info["rev"] != rev:
            raise Stale("quiet-error")
        return info

    def update(self, doc, rev, md):
        self.expect(doc, rev).update(md=md, rev=rev + "+")
        return rev + "+"

    def rename(self, doc, rev, title):
        self.expect(doc, rev).update(title=title, rev=rev + "t")
        return rev + "t"

    def edit(self, doc):
        info = self.info(doc)
        info.update(md=info["md"] + " mine", rev=info["rev"] + "u")

    def replace(self, old, new):
        for doc in self.docs.values():
            if old in doc["md"]:
                doc.update(md=doc["md"].replace(old, new), rev=doc["rev"] + "u")

    def retitle(self, doc, title):
        info = self.info(doc)
        info.update(title=title, rev=info["rev"] + "u")

    def texts(self):
        return [doc["md"] for doc in self.docs.values()]


class Killed(BaseException):
    """Not an Exception, so nothing in the bridge can catch it, like a real kill."""


class Interrupted:
    """Things that must hold for the fake and for the real quiet alike.
    A subclass provides self.quiet, self.notes and self.bridge()."""

    shortcut = None

    def later(self, hours):
        """The same bridge, run hours from now."""
        real = bridge.time.time()
        with mock.patch("bridge.time.time", return_value=real + hours * 3600):
            self.bridge().run()

    def text_of(self, note_id):
        doc = self.bridge().state["notes"][note_id]["doc"]
        return [text for text in self.quiet.texts() if note_id + "x" in text], doc

    def test_a_hidden_pdf_is_stored_and_linked(self):
        self.shortcut = FakeShortcut(Doc=[("photo.png", PNG), ("a (1).pdf", b"pdf")])
        self.notes.put("n1", "Doc", "n1x" + IMG, files=[("photo.png", PNG)], objects=2)
        self.bridge().run()
        [text], _ = self.text_of("n1")
        self.assertRegex(text, r"\[a \(1\)\.pdf\]\(\.assets/apple-notes/[0-9a-f]{12}-a_1_\.pdf\)")
        self.assertNotIn("not copied", text)
        self.assertEqual(text.count("!["), 1)
        with open(os.path.join(self.library, bridge.ASSETS, "%s-a_1_.pdf" % bridge.short_hash(b"pdf")), "rb") as file:
            self.assertEqual(file.read(), b"pdf")
        self.assertEqual(self.bridge().state["notes"]["n1"]["uncopied"], 0)
        self.later(2)
        self.assertEqual(self.shortcut.asked, ["Doc"])

    def test_new_mac_before_the_shortcut_is_added(self):
        works = {"Doc": [("a [1].pdf", b"one"), ("b.pdf", b"two")], "Edited": [("c.pdf", b"three")]}
        self.shortcut = FakeShortcut(**works)
        self.notes.put("n1", "Doc", "n1x <b>b</b>", objects=2)
        self.notes.put("n2", "Edited", "n2x", objects=1)
        self.bridge().run()
        [before], doc = self.text_of("n1")
        os.unlink(self.bridge().path)
        self.notes.notes = {"new-" + key: note for key, note in self.notes.notes.items()}
        self.shortcut.answers = {}
        self.bridge().run()
        entries = self.bridge().state["notes"]
        self.assertEqual((len(self.quiet.texts()), entries["new-n1"]["doc"]), (2, doc))
        self.assertGreater(entries["new-n1"]["uncopied"], 0)
        self.assertIn(before, self.quiet.texts())  # taken as it is
        self.quiet.edit(entries["new-n2"]["doc"])
        self.later(1.1)  # still no shortcut: the links stay
        self.assertIn(before, self.quiet.texts())
        self.shortcut.answers = works
        self.later(2.2)
        self.assertEqual(len(self.quiet.texts()), 2)
        entry = self.bridge().state["notes"]["new-n1"]
        self.assertEqual((entry["doc"], entry["uncopied"]), (doc, 0))
        [text] = [text for text in self.quiet.texts() if "n1x" in text]
        self.assertRegex(text.strip(), r"b\.pdf\]\(\.assets/apple-notes/\w{12}-b\.pdf\)$")
        [edited] = [text for text in self.quiet.texts() if "n2x" in text]
        self.assertTrue(edited.strip().endswith("mine"), edited)

    def test_new_mac_where_the_shortcut_works_at_once(self):
        self.shortcut = FakeShortcut()
        for name in ("n1", "n2"):
            self.notes.put(name, "Doc " + name, name + "x", objects=1)
        self.bridge().run()
        docs = [self.text_of(name)[1] for name in ("n1", "n2")]
        os.unlink(self.bridge().path)
        self.notes.notes = {"new-" + key: note for key, note in self.notes.notes.items()}
        self.shortcut = FakeShortcut(**{"Doc n1": [("a.pdf", b"one")], "Doc n2": [("b.pdf", b"two")]})
        self.bridge().run()
        self.quiet.edit(docs[1])
        for _ in range(2):  # the second run adds the link, the third finds nothing to do
            self.bridge().run()
            texts = sorted(text.strip() for text in self.quiet.texts())
            self.assertEqual(len(texts), 2)
            self.assertRegex(texts[0], r"^n1x\n\n\[a\.pdf\]\(\.assets/apple-notes/\w{12}-a\.pdf\)$")
            self.assertRegex(texts[1], r"(?s)^n2x.*not copied.*mine$")
            entries = self.bridge().state["notes"]
            self.assertEqual([entries["new-" + name]["doc"] for name in ("n1", "n2")], docs)
            self.assertEqual([entries["new-" + name]["uncopied"] for name in ("n1", "n2")], [0, 1])
            exports = len(self.notes.exports)
        self.assertEqual(exports, 2 + 2 + 1)
        self.assertEqual(sorted(self.shortcut.asked), ["Doc n1", "Doc n2"])

    def new_mac(self, *notes):
        os.unlink(self.bridge().path)
        self.notes.notes = {}
        for note in notes:
            self.notes.put(*note, objects=1)

    def all_links(self):
        return sorted(label for text in self.quiet.texts() for label, _ in links(text))

    def test_a_link_with_the_users_label_stays(self):
        for works in (True, False):
            with self.subTest(works=works):
                title, mine = "Doc %s" % works, "Contract, signed by Ama %s" % works
                answers = {title: [("a (1).pdf", b"one")]}
                self.shortcut = FakeShortcut(**answers)
                self.notes.put(title, title, "text", objects=1)
                self.bridge().run()
                self.quiet.replace("[a (1).pdf]", "[%s]" % mine)
                self.assertIn(mine, self.all_links())
                self.new_mac(("new " + title, title, "text"))
                self.shortcut.answers = answers if works else {}
                self.bridge().run()
                self.shortcut.answers = answers
                self.later(1.1)
                self.later(2.2)
                self.assertIn(mine, self.all_links())
                self.assertEqual(len(self.quiet.texts()), 2 if works else 4)
                self.notes.notes = {}

    def test_links_that_may_be_stale_are_said_to_be(self):
        line = "The files above may be out of date. Check them in Apple Notes."
        self.shortcut = FakeShortcut(Doc=[("a.pdf", b"a")])
        self.notes.put("n1", "Doc", "n1x", objects=1)
        self.bridge().run()
        [before], doc = self.text_of("n1")
        self.notes.put("n2", "Doc", "other")  # now the shortcut cannot tell them apart
        self.shortcut.answers = {"Doc": [("c.pdf", b"c")]}
        self.later(1.1)
        self.assertEqual(self.text_of("n1")[0], [before])  # unchanged, untouched
        self.notes.put("n1", "Doc", "n1x changed", objects=1, modified="2")
        for hours in (0, 1.1, 2.2):  # a retry leaves the line there
            self.later(hours)
            [text], _ = self.text_of("n1")
            self.assertRegex(text.strip(), r"a\.pdf\]\([^)]*\)\n\n%s$" % re.escape(line))
        del self.notes.notes["n2"]
        self.later(3.3)
        [text], now = self.text_of("n1")
        self.assertRegex(text.strip(), r"changed\n\n\[c\.pdf\]\([^)]*\)$")
        self.assertEqual(now, doc)

    def test_a_partial_answer_drops_nothing(self):
        both = [("a.pdf", b"a"), ("b.pdf", b"b")]
        self.shortcut = FakeShortcut(Doc=both)
        self.notes.put("n1", "Doc", "n1x", objects=2)
        self.bridge().run()
        self.shortcut.answers = {"Doc": [("c.pdf", b"c")]}
        self.notes.put("n1", "Doc", "n1x more", objects=3, modified="2")
        self.bridge().run()
        self.assertEqual(self.all_links(), ["a.pdf", "b.pdf", "c.pdf"])
        self.shortcut.answers = {"Doc": both}
        self.notes.put("n1", "Doc", "n1x", objects=2, modified="3")
        self.bridge().run()
        self.assertEqual(self.all_links(), ["a.pdf", "b.pdf"])
        self.new_mac()
        self.notes.put("new", "Doc", "n1x", objects=2)
        self.shortcut.answers = {"Doc": both[:1]}  # not certain, so no reason to refuse the document
        self.bridge().run()
        self.assertEqual((len(self.quiet.texts()), self.all_links()), (1, ["a.pdf", "b.pdf"]))
        self.shortcut.answers = {"Doc": both}
        self.later(1.1)
        self.later(1.2)
        self.assertEqual((len(self.quiet.texts()), self.all_links()), (1, ["a.pdf", "b.pdf"]))
        self.assertEqual(self.bridge().state["notes"]["new"]["uncopied"], 0)

    def test_changed_text_is_not_written_into_a_provisional_match(self):
        self.shortcut = FakeShortcut(Doc=[("a.pdf", b"a")])
        self.notes.put("n1", "Doc", "old", objects=1)
        self.bridge().run()
        [before] = self.quiet.texts()
        for number, answers in enumerate(({}, {"Doc": [("b.pdf", b"b")]})):  # still unknown, or known at last
            with self.subTest(answers=answers):
                self.new_mac(("id%d" % number, "Doc", "old"))
                self.shortcut.answers = {}
                self.bridge().run()
                self.assertEqual(len(self.quiet.texts()), 1 + number)
                self.notes.put("id%d" % number, "Doc", "changed %d" % number, objects=1, modified="2")
                self.shortcut.answers = answers
                self.bridge().run()
                self.assertEqual(len(self.quiet.texts()), 2 + number)
                self.assertIn(before, self.quiet.texts())

    def test_document_of_a_deleted_note_with_another_pdf_stays(self):
        for works in (True, False):  # the shortcut, when the second note is first copied
            with self.subTest(works=works):
                title = "Invoice %s" % works
                self.shortcut = FakeShortcut(**{title: [("may.pdf", b"may")]})
                self.notes.notes = {}
                self.notes.put("may %s" % works, title, "same text", objects=1)
                self.bridge().run()
                self.notes.notes = {}
                self.notes.put("june %s" % works, title, "same text", objects=1)
                june = {title: [("june.pdf", b"june")]}
                self.shortcut.answers = june if works else {}
                self.bridge().run()
                if not works:  # a change of the note meanwhile must not cost the link either
                    self.notes.put("june False", title, "same text", objects=2, modified="2")
                    self.bridge().run()
                    self.notes.put("june False", title, "same text", objects=1, modified="3")
                self.shortcut.answers = june
                self.later(1.1)
                self.later(2.2)
        names = sorted(name for text in self.quiet.texts() for name, _ in links(text))
        self.assertEqual(names, ["june.pdf"] * 2 + ["may.pdf"] * 2)

    def test_two_different_near_matches_adopt_none(self):
        self.shortcut = FakeShortcut(Doc=[("a.pdf", b"one")])
        self.notes.put("n1", "Doc", "n1x", objects=1)
        self.bridge().run()
        for data, expected in ((b"two", 2), (None, 3)):  # another PDF; then a new note that could be either
            os.unlink(self.bridge().path)
            self.shortcut.answers = {"Doc": [("a.pdf", data)]} if data else {}
            self.bridge().run()
            self.assertEqual(len(self.quiet.texts()), expected)
        os.unlink(self.bridge().path)

    def test_a_copied_pdf_stays_when_the_shortcut_fails_later(self):
        self.shortcut = FakeShortcut(Doc=[("a.pdf", b"one")])
        self.notes.put("n1", "Doc", "n1x", objects=1)
        self.bridge().run()
        self.shortcut.answers = {}
        for modified in "23":
            self.notes.put("n1", "Doc", "n1x changed " + modified, modified=modified, objects=1)
            self.bridge().run()
            [text], _ = self.text_of("n1")
            self.assertIn("changed " + modified, text)
            self.assertIn("a.pdf](.assets/", text)
            self.assertNotIn("not copied", text)
            self.assertGreater(self.bridge().state["notes"]["n1"]["uncopied"], 0)
        self.notes.put("n1", "Doc", "n1x again", modified="4", objects=3)
        self.bridge().run()
        [text], _ = self.text_of("n1")
        self.assertIn("2 files in this note were not copied", text)
        self.assertIn("a.pdf](", text)

    def test_killed_while_writing_a_note_with_a_pdf(self):
        self.shortcut = FakeShortcut()

        def prepare(number):
            title = "Pdf%d" % number
            self.shortcut.answers[title] = [("a.pdf", b"one")]
            self.notes.put("p%d" % number, title, "old %dx" % number, objects=1)
            if number % 2:
                self.bridge().run()
                self.notes.put("p%d" % number, title, "new %dx" % number, objects=1, modified="2")

        def expect(number):
            self.assertEqual([text.count("a.pdf](") for text in self.mine(number)], [1])

        self.kill_at_every_save(prepare, expect)

    def test_a_retry_updates_in_place_but_never_an_edited_document(self):
        self.shortcut = FakeShortcut()
        for name in ("n1", "n2", "n3"):
            self.notes.put(name, name, name + "x", objects=1)
        self.bridge().run()
        docs = {name: self.text_of(name)[1] for name in ("n1", "n2", "n3")}
        self.quiet.edit(docs["n2"])
        job = self.bridge()
        job.state["notes"]["n3"]["trashed"] = True
        job.save()
        self.shortcut.answers = {name: [(name + ".pdf", b"pdf")] for name in ("n1", "n2", "n3")}
        self.shortcut.asked.clear()
        self.later(0.9)
        self.assertEqual(self.shortcut.asked, [])
        self.later(1.1)
        self.assertEqual(self.shortcut.asked, ["n1"])
        self.assertEqual(len(self.quiet.texts()), 3)
        self.assertIn("n1.pdf", self.text_of("n1")[0][0])
        self.assertNotIn("not copied", self.text_of("n1")[0][0])
        self.assertIn("mine", self.text_of("n2")[0][0])
        self.assertNotIn(".pdf", self.text_of("n2")[0][0] + self.text_of("n3")[0][0])
        self.assertEqual({name: self.text_of(name)[1] for name in docs}, docs)

    def kill_at_every_save(self, prepare, expect):
        """Stops a run before its 1st, 2nd... save, then runs again."""
        for number in range(1, 20):
            prepare(number)
            job, saves = self.bridge(), []

            def save():
                saves.append(1)
                if len(saves) == number:
                    raise Killed
                bridge.Bridge.save(job)

            job.save = save
            try:
                job.run()
            except Killed:
                self.bridge().run()
                expect(number)
            else:
                expect(number)
                return self.assertGreater(number, 2)
        self.fail("never finished")

    def mine(self, number):
        return [text for text in self.quiet.texts() if "%dx" % number in text]

    def test_killed_during_a_create(self):
        def prepare(number):
            self.notes.put("c%d" % number, "Note", "body %dx" % number)

        self.kill_at_every_save(prepare, lambda number: self.assertEqual(len(self.mine(number)), 1))

    def test_killed_during_an_update(self):
        def prepare(number):
            self.notes.put("u%d" % number, "Old", "old %dx" % number)
            self.bridge().run()
            self.notes.put("u%d" % number, "New %d" % number, "new %dx" % number, modified="2")

        def expect(number):
            self.assertEqual([text.strip() for text in self.mine(number)], ["new %dx" % number])
            doc = self.bridge().state["notes"]["u%d" % number]["doc"]
            self.assertEqual(self.quiet.info(doc)["title"], "New %d" % number)
            self.assertEqual(self.quiet.info(doc)["rev"], self.bridge().state["notes"]["u%d" % number]["rev"])

        self.kill_at_every_save(prepare, expect)

    def test_new_mac_matches_what_is_there(self):
        self.notes.put("n1", "Note", "one <b>b</b>")
        self.notes.put("n2", "Note", "one <b>b</b>")
        self.notes.put("n3", "Note", "three")
        self.bridge().run()
        before = len(self.quiet.texts())
        os.unlink(self.bridge().path)
        self.notes.notes = {"other-" + key: note for key, note in self.notes.notes.items()}
        job = self.bridge()
        job.run()
        self.assertEqual((before, len(self.quiet.texts())), (3, 3))
        self.assertEqual(len({entry["doc"] for entry in job.state["notes"].values()}), 3)

    def test_new_note_ids_with_the_state_kept(self):
        for number in "123":
            self.notes.put("n" + number, "Note", "text " + number)
        self.bridge().run()
        old, self.notes.notes = self.notes.notes, {}
        for key, note in old.items():
            self.notes.notes["new-" + key] = note
        job = self.bridge()
        job.run()
        self.assertEqual(len(self.quiet.texts()), 3)
        self.assertEqual(sorted(job.state["notes"]), ["new-n1", "new-n2", "new-n3"])
        self.assertEqual(len({entry["doc"] for entry in job.state["notes"].values()}), 3)

    def test_old_ids_still_count_when_a_note_could_not_be_read(self):
        self.notes.put("n1", "Note", "text")
        self.bridge().run()
        self.notes.notes = {"n2": self.notes.notes["n1"]}  # n1 may be the unreadable one
        self.notes.failed = 1
        job = self.bridge()
        job.run()
        self.assertEqual((len(self.quiet.texts()), sorted(job.state["notes"])), (2, ["n1", "n2"]))

    def test_title_given_in_quiet_is_never_replaced(self):
        self.notes.put("n1", "One", "text")
        self.bridge().run()
        doc = self.bridge().state["notes"]["n1"]["doc"]
        self.quiet.retitle(doc, "Mine")
        for modified, title in (("2", "Two"), ("3", "Three")):
            self.notes.put("n1", title, "text", modified=modified)
            self.bridge().run()
            self.assertEqual(self.quiet.info(doc)["title"], "Mine")
        self.notes.put("n1", "Three", "changed", modified="4")
        self.bridge().run()
        self.assertEqual(self.quiet.info(doc)["title"], "Mine")
        self.assertEqual(sorted(text.strip() for text in self.quiet.texts()), ["changed", "text"])

    def before_the_upgrade(self):
        """Three notes with a file the first version did not mention: one untouched
        in Quiet, one edited there, one trashed there. Returns their documents."""
        for name in ("plain", "edited", "trashed"):
            self.notes.put(name, name, "text " + name)
        self.bridge().run()
        job = self.bridge()
        docs = {name: entry["doc"] for name, entry in job.state["notes"].items()}
        self.quiet.edit(docs["edited"])
        for name, entry in job.state["notes"].items():
            del entry["format"]
            self.notes.notes[name]["objects"] = 1
        job.state["notes"]["trashed"]["trashed"] = True
        job.save()
        self.notes.exports.clear()
        return docs

    def test_upgrade_renders_each_note_once_more(self):
        docs = self.before_the_upgrade()
        self.bridge().run()
        after = sorted(text.strip() for text in self.quiet.texts())
        self.assertEqual(len(after), 3)
        self.assertIn("text plain\n\n1 file in this note was not copied. Open it in Apple Notes.", after)
        self.assertEqual(sum("mine" in text and "not copied" not in text for text in after), 1)
        self.assertIn("text trashed", after)
        self.assertEqual(self.notes.exports, ["plain"])
        self.bridge().run()
        self.assertEqual(self.notes.exports, ["plain"])  # nothing the second time
        self.assertEqual({name: entry["doc"] for name, entry in self.bridge().state["notes"].items()}, docs)
        self.notes.put("edited", "edited", "changed", modified="2")
        self.bridge().run()
        self.assertEqual(len(self.quiet.texts()), 4)  # a real change still makes the copy

    def test_edited_during_the_upgrade_makes_no_copy(self):
        docs, real = self.before_the_upgrade(), self.quiet.update

        def edit_first(doc, rev, md):
            self.quiet.edit(doc)
            return real(doc, rev, md)

        with mock.patch.object(self.quiet, "update", edit_first):
            self.bridge().run()
        self.assertEqual(len(self.quiet.texts()), 3)
        self.assertEqual(self.bridge().state["notes"]["plain"]["doc"], docs["plain"])

    def test_killed_during_the_upgrade(self):
        def prepare(number):
            self.notes.put("k%d" % number, "Note", "body %dx" % number)
            self.bridge().run()
            job = self.bridge()
            del job.state["notes"]["k%d" % number]["format"]
            job.save()
            self.notes.notes["k%d" % number]["objects"] = 2

        def expect(number):
            self.assertEqual([text.count("2 files in this note were") for text in self.mine(number)], [1])
            entry = self.bridge().state["notes"]["k%d" % number]
            self.assertEqual(self.quiet.info(entry["doc"])["rev"], entry["rev"])

        self.kill_at_every_save(prepare, expect)

    def test_edit_right_after_an_update_survives(self):
        for step in ("update", "rename"):
            with self.subTest(step=step):
                self.notes.put(step, "Old", "old " + step)
                self.bridge().run()
                doc = self.bridge().state["notes"][step]["doc"]
                self.notes.put(step, "New " + step, "new " + step, modified="2")
                real = getattr(self.quiet, step)

                def then_edit(*args):
                    rev = real(*args)
                    self.quiet.edit(doc)
                    return rev

                with mock.patch.object(self.quiet, step, then_edit):
                    self.bridge().run()
                self.notes.put(step, "New " + step, "newer " + step, modified="3")
                self.bridge().run()
                self.assertEqual(len([t for t in self.quiet.texts() if "mine" in t and "new " + step in t]), 1)
                self.assertEqual(len([t for t in self.quiet.texts() if "newer " + step in t]), 1)


class Conversion(unittest.TestCase):
    def test_title_headings_and_blank_lines(self):
        self.assertEqual(md(
            '<div><b><font face=".AppleSystemUIFontBold"><span style="font-size: 24px">Title</span></font></b></div>\n'
            '<div><br></div>\n<div>one<br></div>\n<div><br></div>\n<div><br></div>\n'
            '<div><b><span style="font-size: 24px">Big</span></b></div>\n'
            '<div><b><span style="font-size: 18px">Small</span></b><br></div>\n<div>two</div>\n<div><br></div>'),
            "one\n\n&nbsp;\n\n# Big\n\n## Small\n\ntwo")

    def test_title_kept_when_different_or_a_link_elsewhere(self):
        self.assertEqual(md("<div>Other</div>"), "Other")
        self.assertEqual(md('<div><a href="https://a.b">Title</a></div>'), "[Title](https://a.b)")

    def test_inline_styles(self):
        self.assertEqual(md("<div>a <b>b </b><i>i</i><b><i>x</i></b> <strike>s</strike> <tt>c`d</tt></div>"),
                         "a **b** *i****x*** ~~s~~ `` c`d ``")

    def test_links(self):
        self.assertEqual(md('<div><u><a href="https://a.b/c (d)">li]nk</a></u></div>'), "[li\\]nk](https://a.b/c%20%28d%29)")
        self.assertEqual(md('<div><a href="mailto:a@b.c">m</a> <a href="tel:+1">t</a></div>'), "[m](mailto:a@b.c) [t](tel:+1)")
        self.assertEqual(md('<div><a href="javascript:alert(1)">x</a> <a href="file:///etc">y</a></div>'), "x y")
        self.assertEqual(md("<div>see https://x.y/a_b.</div>"), "see [https\\://x.y/a\\_b](https://x.y/a_b).")

        self.assertEqual(md('<div>www.x.y<a href="https://a.b">@</a></div>'), "[www\\.x.y](https://www.x.y)[@](https://a.b)")

    def test_nested_lists(self):
        self.assertEqual(md("<ul><li>a<ol><li>b</li><li>c</li></ol></li><li>d</li></ul>"),
                         "- a\n    1. b\n    2. c\n- d")
        self.assertEqual(md("<ul>\n<li>a</li>\n<ul>\n<li>b</li>\n</ul>\n</ul>\n<div>z</div>"), "- a\n    - b\n\nz")
        self.assertEqual(md("<ul><ul><li>deep only</li></ul></ul>"), "- deep only")

    def test_table(self):
        self.assertEqual(md(
            "<div><object><table><tbody><tr><td><div>a|b</div></td><td><div><b>h</b></div></td></tr>"
            "<tr><td><div>1</div><div>2</div></td><td><div><br></div></td></tr></tbody></table></object><br></div><div>end</div>"),
            "| a\\|b | **h** |\n| --- | --- |\n| 1<br>2 |  |\n\nend")

    def test_code(self):
        self.assertEqual(md(
            '<div><font face="Menlo-Regular">if x:</font></div><div><tt><br></tt></div>'
            '<div><font face="Courier">\xa0 [[y]] ```</font></div>'), "````\nif x:\n\n  [[y]] ```\n````")

    def test_pictures_repeated_back_to_back(self):
        self.assertEqual(md("<div>%s%s<br></div><div>t</div><div>%s</div>" % (IMG, IMG, IMG)),
                         "![Picture](p.png)\n\nt\n\n![Picture](p.png)")
        self.assertEqual(md('<div><img src="file:///etc/passwd"></div>', picture=lambda src: None),
                         "Picture not copied. Open it in Apple Notes.")

    def test_escaping(self):
        self.assertEqual(md("<div># a *b* _c_ [[d]] `e` &lt;b&gt; &amp x &amp;nbsp; $m$</div>"),
                         r"\# a \*b\* \_c\_ \[\[d\]\] \`e\` \<b\> \& x \&nbsp; \$m\$")
        self.assertEqual(md("<div>- a</div><div>1. b</div><div>+ c</div>"), "\\- a\n\n1\\. b\n\n\\+ c")


class Runs(Interrupted, unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data, self.library = os.path.join(folder.name, "data"), os.path.join(folder.name, "library")
        os.mkdir(self.library)
        self.notes, self.quiet, self.lines = FakeNotes(), FakeQuiet(self.library), []

    def bridge(self):
        return bridge.Bridge(self.data, self.notes, self.quiet, self.lines.append, self.shortcut)

    def run_once(self):
        self.bridge().run()
        with open(os.path.join(self.data, "state.json")) as file:
            return json.load(file)

    def test_state_of_the_first_version_keeps_working(self):
        self.quiet.docs[1] = dict(id="id1", path="Top/Apple Notes/1.xml", rev="r1", title="T", md="x")
        bridge.write_json(os.path.join(self.data, "state.json"), {
            "notes": {"n1": {"modified": "1", "hash": "h", "title": "T", "missing": 0, "doc": "id1", "rev": "r1",
                             "library": self.library}},
            "last": {"at": 1, "error": None}})
        self.notes.put("n1", "T", "y", modified="2")
        self.run_once()
        self.assertEqual((len(self.quiet.docs), self.quiet.docs[1]["md"]), (1, "y"))

    def test_not_found_once_is_not_trashed(self):
        self.notes.put("n1", "T", "x")
        self.run_once()
        self.notes.put("n1", "T", "y", modified="2")
        info, misses = self.quiet.info, [NotFound("quiet-error")]

        def miss_once(item):
            if misses:
                raise misses.pop()
            return info(item)

        with mock.patch.object(self.quiet, "info", miss_once):
            self.run_once()
        self.assertEqual(self.quiet.docs[1]["md"], "y")

    def test_unreadable_and_moved_notes(self):
        self.notes.put("n1", "T", "x")
        self.notes.failed = 1
        state = self.run_once()
        self.assertEqual((len(self.quiet.docs), state["last"]["error"]), (1, "notes-error"))
        self.notes.moved = True
        self.notes.put("n2", "T2", "x")
        self.assertNotIn("n2", self.run_once()["notes"])

    def test_nameless_attachments_beyond_the_tables(self):
        self.notes.put("n1", "T", "<table><tr><td>a</td></tr></table>", broken=[None])
        self.notes.put("n2", "T2", "<table><tr><td>a</td></tr></table>", broken=[None, None])
        self.run_once()
        self.assertEqual([text.count("Attachment not copied: unnamed.") for text in self.quiet.texts()], [0, 1])

    def test_files_that_notes_does_not_mention(self):
        def rendered(**export):
            return bridge.render(dict({"name": "T", "attachments": []}, **export), self.data, self.library)[:2]

        os.mkdir(self.data)
        for name, data in (("a.png", PNG), ("b.png", b"other"), ("c", PNG), ("d.pdf", b"pdf")):
            with open(os.path.join(self.data, name), "wb") as file:
                file.write(data)
        table = "<table><tr><td>a</td></tr></table>"
        second = '<img src="data:image/png;base64,%s">' % base64.b64encode(b"other").decode()
        both = [{"name": "a.png", "file": "a.png"}, {"name": "b.png", "file": "b.png"}]
        text, missing = rendered(body="<div>T</div><div><br><br></div>", objects=1)
        self.assertEqual((text, missing), ("1 file in this note was not copied. Open it in Apple Notes.", 1))
        text, missing = rendered(body=table + IMG + second, attachments=[{"name": None}] + both, objects=6)
        self.assertTrue(text.endswith("\n\n3 files in this note were not copied. Open it in Apple Notes."))
        self.assertEqual((missing, text.count("![")), (3, 2))
        for body, attachments, objects, expected in (
                (table + IMG + second, [{"name": None}] + both, 3, 0),
                (IMG + IMG, both[:1], 2, 1),                              # one picture that Notes repeats, one PDF
                (IMG, [{"name": "c", "file": "c"}], 2, 1),                # a picture without an extension, one PDF
                ("x", both + [{"name": "d.pdf", "file": "d.pdf"}], 3, 0),  # listed, not in the body
                (table, [{"name": None}, {"name": None}], 2, 1),          # said once, as unnamed
                (table + IMG, [], None, 0)):
            export = {} if objects is None else {"objects": objects}
            text, missing = rendered(body=body, attachments=attachments, **export)
            self.assertEqual(missing, expected, text)
            self.assertEqual(text.count("not copied"), expected, text)

    def test_hidden_files_are_taken_only_when_they_can_be_ours(self):
        line = "%s not copied. Open it in Apple Notes."
        one, two = line % "1 file in this note was", line % "2 files in this note were"
        for files, objects, links, ending in (
                ([("a.pdf", b"a"), ("b.pdf", b"b")], 3, 2, one),  # the rest stays mentioned
                ([("a.pdf", b"a"), ("b.pdf", b"b")], 1, 0, one),  # too many: another note's?
                ([("a.pdf", b"a"), ("a-2.pdf", b"a")], 2, 2, None),
                ([], 2, 0, two)):
            text, missing = bridge.render({"name": "T", "body": "x", "attachments": [], "objects": objects},
                                          self.library, self.library, lambda hidden: (files, []))[:2]
            self.assertEqual(text.count("](.assets/"), links)
            self.assertEqual((text.endswith(ending or ""), "not copied" in text), (True, bool(ending)))
            self.assertEqual(missing, objects - links)

    def test_shortcut_asked_only_for_hidden_files_of_a_note_with_its_own_title(self):
        self.shortcut = FakeShortcut()
        self.notes.put("n1", "Nothing hidden", IMG, objects=1)
        self.notes.put("n2", "Same", "x", objects=1)
        self.notes.put("n3", " same", "y", locked=True)
        self.notes.put("n4", "", "z", objects=1)
        state = self.run_once()
        self.assertEqual(self.shortcut.asked, [])
        self.assertEqual([state["notes"][key]["uncopied"] for key in ("n1", "n2", "n4")], [0, 1, 1])

    def test_every_shortcut_failure_still_writes_the_document(self):
        self.shortcut = FakeShortcut(b=subprocess.CalledProcessError(1, "x"), c=zipfile.BadZipFile("Private"))
        for name in "abc":
            self.notes.put(name, name, "x", objects=1)
        self.run_once()
        self.assertEqual(self.shortcut.asked, ["a", "b", "c"])
        self.assertEqual([text.count("1 file in this note was") for text in self.quiet.texts()], [1, 1, 1])
        self.assertNotIn("Private", "".join(self.lines))

    def test_a_slow_refusal_does_not_double_the_wait(self):
        clock = [1_000_000]
        self.shortcut, self.notes.notes = FakeShortcut(), {}
        self.notes.put("a", "a", "x", objects=1)
        export = self.notes.export

        def slow_export(*args):
            clock[0] += 30
            return export(*args)

        with mock.patch("bridge.time.time", lambda: clock[0]), mock.patch.object(self.notes, "export", slow_export):
            self.run_once()
            while len(self.shortcut.asked) < 2:
                clock[0] += 1
                self.bridge().copy_notes()
        self.assertLess(clock[0] - 1_000_000, 3600 + 120)

    def test_one_timeout_stops_asking_for_an_hour(self):
        timeout = subprocess.TimeoutExpired("x", 120)
        self.shortcut = FakeShortcut(a=timeout, b=timeout, c=[("c.pdf", b"c")])
        for name in "abc":
            self.notes.put(name, name, "x", objects=1)
        self.run_once()
        self.later(0.5)
        self.assertEqual((self.shortcut.asked, len(self.quiet.docs)), (["a"], 3))
        self.later(1.1)  # the ones that were not asked come first
        self.assertEqual(self.shortcut.asked, ["a", "b"])
        self.later(2.2)
        self.assertEqual(self.shortcut.asked, ["a", "b", "c", "a"])
        self.notes.put("b", "b", "changed", objects=1, modified="2")  # a change does not wait
        self.later(2.3)
        self.assertEqual(self.shortcut.asked[4:], ["b"])

    def test_a_listed_attachment_does_not_use_up_a_hidden_file(self):
        note = {"name": "T", "body": "x", "attachments": [{"name": "Scan.pdf", "error": "no"}], "objects": 2}
        text, missing = bridge.render(note, self.library, self.library, lambda hidden: ([("Scan.pdf", b"s")], []))[:2]
        self.assertRegex(text, r"^x\n\n\[Scan\.pdf\]\(\.assets/[^)]*\)\n\n1 file in this note was not copied\.")
        self.assertEqual((missing, text.count("Attachment not copied")), (1, 0))
        text, missing = bridge.render(note, self.library, self.library,
                                      lambda hidden: ([("Scan.pdf", b"s"), ("a.pdf", b"a")], []))[:2]
        self.assertEqual((missing, text.count("](.assets/"), text.count("not copied")), (0, 2, 0))

    def test_a_copied_listed_attachment_does_not_use_up_a_hidden_file(self):
        with open(os.path.join(self.library, "x"), "wb") as file:
            file.write(b"as exported")
        listed = [{"name": "pic.png", "file": "x"}, {"name": "pic.png", "file": "x"}]
        note = {"name": "T", "body": "x", "attachments": listed, "objects": 3}
        zipped = [("PIC.png", b"as zipped"), ("pic-2.png", b"as zipped 2")]
        done = bridge.render(note, self.library, self.library, lambda hidden: (zipped, []))
        self.assertEqual((done[0].count("as_zipped"), done[0].count("!["), done[1]), (0, 1, 1))
        self.assertIn("1 file in this note was not copied.", done[0])
        done = bridge.render(note, self.library, self.library, lambda hidden: (zipped + [("doc-2.pdf", b"d")], []))
        self.assertEqual((done[0].count("doc-2.pdf]("), done[0].count("!["), done[1]), (1, 1, 0))

    def test_not_asked_when_the_shortcut_could_find_another_note(self):
        self.shortcut = FakeShortcut(Doc=[("a.pdf", b"a")])
        for number, (others, failed) in enumerate(((["doc "], 0), (None, 0), ([], 1))):
            self.notes.others, self.notes.failed = others, failed
            self.notes.put("n1", "Doc", "x", objects=1, modified=str(number))
            self.run_once()
            self.assertEqual(self.shortcut.asked, [])
        self.notes.others, self.notes.failed = ["Else"], 0
        self.notes.put("n1", "Doc", "x", objects=1, modified="9")
        self.run_once()
        self.assertEqual(self.shortcut.asked, ["Doc"])

    def test_an_answer_is_kept_while_the_write_fails(self):
        self.shortcut = FakeShortcut(a=[("a.pdf", b"a")])
        self.notes.put("a", "a", "x", objects=1)
        with mock.patch.object(self.quiet, "write", side_effect=BridgeError("quiet-error")):
            for _ in range(3):
                self.run_once()
        self.run_once()
        self.assertEqual((self.shortcut.asked, len(self.quiet.docs)), (["a"], 1))
        self.assertIn("a.pdf](", self.quiet.docs[1]["md"])

    def test_failed_write_does_not_ask_again_every_minute(self):
        self.shortcut = FakeShortcut(a=subprocess.TimeoutExpired("x", 120))
        self.notes.put("a", "a", "x", objects=1)
        with mock.patch.object(self.quiet, "write", side_effect=BridgeError("quiet-error")):
            self.run_once()
            self.run_once()
        self.run_once()
        self.assertEqual((self.shortcut.asked, len(self.quiet.docs)), (["a"], 1))

    def test_unexpected_error_is_only_internal(self):
        self.notes.put("n1", "T", "x")
        with mock.patch.object(self.quiet, "write", side_effect=ValueError("Private")):
            self.assertEqual(self.run_once()["last"]["error"], "internal")
        self.assertEqual(self.lines, ["n1: internal ValueError"])

    def test_new_then_unchanged(self):
        self.notes.put("n1", "Title", "<div>Title</div><div>body</div>")
        state = self.run_once()
        self.assertEqual(self.quiet.docs[1]["md"], "body")
        self.assertEqual((state["notes"]["n1"]["doc"], state["last"]["error"]), ("id1", None))
        self.run_once()
        self.assertEqual((self.notes.exports, len(self.quiet.docs)), (["n1"], 1))

    def test_touched_but_same_text_changes_only_the_state(self):
        self.notes.put("n1", "T", "x")
        self.run_once()
        self.quiet.docs[1]["rev"] = "edited"
        self.notes.put("n1", "T", "x", modified="2")
        self.assertEqual(self.run_once()["notes"]["n1"]["modified"], "2")
        self.assertEqual(len(self.quiet.docs), 1)

    def test_update_in_place(self):
        self.notes.put("n1", "T", "x")
        self.run_once()
        self.notes.put("n1", "New", "y", modified="2")
        state = self.run_once()
        self.assertEqual((len(self.quiet.docs), self.quiet.docs[1]["md"], self.quiet.docs[1]["title"]), (1, "y", "New"))
        self.assertEqual(state["notes"]["n1"]["rev"], self.quiet.docs[1]["rev"])

    def test_edited_in_quiet_gets_a_new_copy(self):
        for race in (False, True):  # seen beforehand, and only noticed by the write
            with self.subTest(race=race):
                self.setUp()
                self.notes.put("n1", "T", "x")
                self.run_once()
                if race:
                    self.quiet.race = True
                else:
                    self.quiet.docs[1]["rev"] = "edited"
                self.notes.put("n1", "T", "y", modified="2")
                state = self.run_once()
                self.assertEqual(self.quiet.docs[1]["md"], "x")
                self.assertRegex(self.quiet.docs[2]["title"], r"^T \(Apple Notes, \d{4}-\d\d-\d\d \d\d:\d\d\)$")
                self.assertEqual(state["notes"]["n1"]["doc"], "id2")

    def test_trashed_is_respected(self):
        self.notes.put("n1", "T", "x")
        self.run_once()
        self.quiet.docs.clear()
        for modified in "23":
            self.notes.put("n1", "T", "y", modified=modified)
            self.assertTrue(self.run_once()["notes"]["n1"]["trashed"])
        self.assertEqual(self.quiet.docs, {})

    def test_quiet_error_is_not_trashed(self):
        self.notes.put("n1", "T", "x")
        self.run_once()
        self.notes.put("n1", "T", "y", modified="2")
        self.quiet.down = True
        state = self.run_once()
        self.assertNotIn("trashed", state["notes"]["n1"])
        self.assertEqual((state["notes"]["n1"]["modified"], state["last"]["error"]), ("1", "quiet-error"))
        self.quiet.down = False
        self.run_once()
        self.assertEqual(self.quiet.docs[1]["md"], "y")

    def test_id_lookup_failing_after_create_makes_no_second_document(self):
        self.notes.put("n1", "T", "x")
        with mock.patch.object(self.quiet, "info", side_effect=BridgeError("quiet-error")):
            self.run_once()
        self.notes.put("n1", "T", "y", modified="2")
        self.assertEqual(self.run_once()["notes"]["n1"]["doc"], "id1")
        self.assertEqual(len(self.quiet.docs), 1)

    def test_one_failing_note_and_one_locked(self):
        self.notes.put("bad", "Secret", None)
        self.notes.put("shut", "Hidden", None, locked=True)
        self.notes.put("good", "G", "x")
        state = self.run_once()
        self.assertEqual(list(state["notes"]), ["good"])
        self.assertEqual((state["last"]["locked"], state["last"]["error"]), (1, "notes-error"))
        self.assertNotIn("shut", self.notes.exports)
        self.assertNotIn("Secret", "".join(self.lines))
        self.run_once()
        self.assertEqual(self.notes.exports.count("bad"), 2)

    def test_deleted_note_and_failed_listing_keep_the_document(self):
        self.notes.put("n1", "T", "x")
        self.run_once()
        self.notes.notes.clear()
        self.run_once()
        self.notes.error = "notes-folder-missing"
        state = self.run_once()
        self.assertEqual((len(self.quiet.docs), state["last"]["error"]), (1, "notes-folder-missing"))
        self.assertIn("n1", state["notes"])

    def test_files_stay_with_their_document_when_the_top_folder_changes(self):
        second = self.library + "-2"
        os.mkdir(second)
        self.notes.put("n1", "One", "a", files=[("a.png", PNG)])
        self.notes.put("n2", "Two", "a")
        self.run_once()
        self.quiet.directory = second
        self.quiet.edit("id2")
        for note, name in (("n1", "One"), ("n2", "Two")):
            self.notes.put(note, name, "b", modified="2", files=[("b.pdf", b"b")])
        self.run_once()
        for doc, library in ((self.quiet.docs[1], self.library), (self.quiet.docs[3], second)):
            paths = [path for _, path in links(doc["md"])]
            self.assertEqual([os.path.exists(os.path.join(library, path)) for path in paths], [True])

    def test_a_provisional_match_is_copied_with_its_files_to_a_new_top_folder(self):
        second = self.library + "-2"
        os.mkdir(second)
        self.notes.put("n1", "One", "a")
        self.run_once()
        job = self.bridge()
        job.state["notes"]["n1"]["provisional"] = True
        job.save()
        self.quiet.directory = second
        self.notes.put("n1", "One", "b", modified="2", files=[("b.pdf", b"b")])
        self.run_once()
        (_, path), = links(self.quiet.docs[2]["md"])
        self.assertTrue(os.path.exists(os.path.join(second, path)))

    def test_attachments(self):
        hostile = "../../.quiet/a b(1)].pdf"
        self.notes.put("n1", "T", "<div>x</div><div>%s</div>" % IMG,
                       files=[("photo.png", PNG), ("same count.png", b"other"), (hostile, b"pdf")], broken=["Scan *1*"])
        state = self.run_once()
        text = self.quiet.docs[1]["md"]
        self.assertEqual(text.count("!["), 2)  # one is shown in the body, the other must not vanish
        self.assertIn("Attachment not copied: Scan \\*1\\*. Open it in Apple Notes.", text)
        self.assertRegex(text, r"\]\(\.assets/apple-notes/[0-9a-f]{12}-a_b_1_\.pdf\)")
        self.assertEqual(state["last"]["error"], "attachment")
        self.assertIsNone(self.run_once()["last"]["error"])  # said once, not for ever
        self.assertEqual(os.listdir(self.library), [".assets"])
        self.assertEqual(len(os.listdir(os.path.join(self.library, bridge.ASSETS))), 3)

    def test_picture_missing_from_the_body_is_added(self):
        self.notes.put("n1", "T", "<div>x</div>", files=[("photo.png", PNG)])
        self.run_once()
        self.assertRegex(self.quiet.docs[1]["md"], r"^x\n\n!\[photo\.png\]\(\.assets/apple-notes/\w{12}-photo\.png\)$")

    def test_dry_run_writes_nothing(self):
        self.shortcut = FakeShortcut()
        self.notes.put("n1", "Private", "x", objects=1)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.bridge().dry_run()
        self.assertEqual(out.getvalue(), "n1: create, or match the same document already in Quiet\n")
        self.assertEqual((self.quiet.docs, os.path.exists(self.data), os.listdir(self.library)), ({}, False, []))
        self.assertEqual(self.shortcut.asked, [])


class Programs(unittest.TestCase):
    """What the wrappers make of the replies of quiet, osascript and shortcuts."""

    def reply(self, code, out="", err=""):
        return mock.patch("bridge.subprocess.run", return_value=subprocess.CompletedProcess([], code, out, err))

    def test_quiet_errors(self):
        quiet = bridge.Quiet()
        quiet.program = "quiet"
        for exit_code, code, expected in ((3, "not_found", NotFound), (4, "stale_rev", Stale),
                                          (1, "no_library", BridgeError), (3, "ambiguous", BridgeError)):
            with self.reply(exit_code, err='note: x\n{"error":{"code":"%s","message":"Private"}}' % code):
                with self.assertRaises(BridgeError) as caught:
                    quiet.info("x")
                self.assertIs(type(caught.exception), expected)
                self.assertEqual(str(caught.exception), "quiet-error")

    def test_no_title_or_text_in_arguments(self):
        quiet = bridge.Quiet()
        quiet.program = "quiet"
        top = {"arg": "Top", "dir": "/", "available": True, "default": True}
        reply = json.dumps({"id": "i", "rev": "r", "title": "Private", "xml": "<title>Private</title>\n"}) + "\n" + json.dumps(
            {"changes": [{"action": action, "path": "p", "rev": "r"} for action in ("created", "saved")]})
        with self.reply(0, reply) as run, mock.patch.object(quiet, "tops", return_value=[top]):
            quiet.write("Apple Notes", "Private", "Private")
            quiet.update("i", "r", "Private")
            quiet.rename("i", "r", "Private")
            quiet.info("Top/Apple Notes/Private.xml")
        for call in run.call_args_list:
            self.assertEqual(call[0][0], ["quiet", "run", "-", "--json"])

    def test_shortcut_command(self):
        def answer(args, **options):
            self.assertEqual((args[:4], args[5], options["timeout"]),
                             (["/usr/bin/shortcuts", "run", "Quiet Bridge Files", "--input-path"], "--output-path", 120))
            self.assertEqual([os.path.basename(args[4]), os.path.basename(args[6])], ["title.txt", "files.zip"])
            with open(args[4], encoding="utf-8") as file:
                self.assertEqual(file.read(), "Privat\u00e9 ")
            folders.append(os.path.dirname(args[4]))
            if with_file:
                with zipfile.ZipFile(args[6], "w") as archive:
                    archive.writestr("a.pdf", b"a")

        folders, with_file = [], True
        with mock.patch("bridge.subprocess.run", answer):
            self.assertEqual(bridge.Shortcut().files("Privat\u00e9 "), [("a.pdf", b"a")])
            with_file = False
            with self.assertRaises(FileNotFoundError):  # no note matched
                bridge.Shortcut().files("Privat\u00e9 ")
        self.assertEqual([os.path.exists(folder) for folder in folders], [False, False])

    def test_zip_is_not_trusted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "x.zip")
            link = zipfile.ZipInfo("link.pdf")
            link.external_attr = 0o120777 << 16
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("../../up.pdf", b"1")
                archive.writestr("/etc/a\\b.pdf", b"2")
                archive.writestr("folder/", b"")
                archive.writestr("__MACOSX/._up.pdf", b"3")
                archive.writestr(link, "/etc/passwd")
            self.assertEqual(bridge.unzip(path), [("up.pdf", b"1"), ("b.pdf", b"2")])
            with mock.patch("bridge.FILES_LIMIT", 5), self.assertRaises(ValueError):
                bridge.unzip(path)
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("r\u00e9sum\u00e9.pdf", b"1")
            with open(path, "rb") as file:
                data = file.read()
            for header, flags in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):  # as macOS: UTF-8, but not marked
                at = data.index(header) + flags
                data = data[:at] + b"\0\0" + data[at + 2:]
            with open(path, "wb") as file:
                file.write(data)
            self.assertEqual(bridge.unzip(path), [("r\u00e9sum\u00e9.pdf", b"1")])
            with open(path, "wb") as file:
                file.write(b"not a zip")
            with self.assertRaises(zipfile.BadZipFile):
                bridge.unzip(path)

    def test_sigterm_leaves_no_temporary_files(self):
        with tempfile.TemporaryDirectory() as home:
            temporary, library = os.path.join(home, "tmp"), os.path.join(home, "library")
            os.mkdir(temporary)
            os.mkdir(library)
            slow = os.path.join(home, "shortcuts")
            with open(slow, "w") as file:
                file.write("#!/bin/sh\nexec sleep 60\n")
            os.chmod(slow, 0o755)
            code = """if True:
                import sys, bridge, test_bridge
                notes = test_bridge.FakeNotes()
                notes.put("n1", "Private", "x", objects=1)
                bridge.Notes = lambda: notes
                bridge.Quiet = lambda folder: test_bridge.FakeQuiet(sys.argv[1])
                bridge.Shortcut.program = sys.argv[2]
                sys.argv[1:] = ["run"]
                sys.exit(bridge.main())"""
            job = subprocess.Popen([sys.executable, "-c", code, library, slow],
                                   cwd=os.path.dirname(os.path.abspath(bridge.__file__)),
                                   env=dict(os.environ, HOME=home, TMPDIR=temporary, PYTHONPATH=os.path.dirname(
                                       os.path.abspath(__file__))))
            try:
                until = time.time() + 20
                while not [1 for _, _, names in os.walk(temporary) if "title.txt" in names] and time.time() < until:
                    time.sleep(0.05)
                self.assertTrue(os.listdir(temporary))
                time.sleep(0.2)
                job.send_signal(signal.SIGTERM)
                code = job.wait(20)
            finally:
                job.kill()
            self.assertEqual((os.listdir(temporary), code), ([], 143))

    def test_signing_failure_is_one_line(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "shortcuts"), "w") as file:
                file.write("#!/bin/sh\necho noise >&2\nexit 1\n")
            os.chmod(os.path.join(folder, "shortcuts"), 0o755)
            script = os.path.join(os.path.dirname(os.path.abspath(bridge.__file__)), "build-shortcut.py")
            done = subprocess.run([sys.executable, script, folder], env=dict(os.environ, PATH=folder + ":/bin"),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual((done.returncode, done.stdout, done.stderr.count("\n")), (1, "", 1))

    def test_status_names_a_missing_shortcut(self):
        with tempfile.TemporaryDirectory() as data:
            bridge.write_json(os.path.join(data, "state.json"), {"last": {"at": 1}, "notes": {
                "a": {"uncopied": 2}, "b": {"uncopied": 0}, "c": {"uncopied": 1, "trashed": True}, "d": {}}})
            for names, end in (("Other\n", '; the shortcut "Quiet Bridge Files" is missing, run install.sh'),
                               ("Other\nQuiet Bridge Files\n", "")):
                with self.reply(0, names), contextlib.redirect_stdout(io.StringIO()) as out:
                    bridge.show_status(data)
                self.assertIn("\nNot copied: files of 1 notes%s\n" % end, out.getvalue())

    def test_missing_document_counts_only_while_the_library_is_there(self):
        quiet = bridge.Quiet()
        here = {"arg": "A", "dir": "/", "available": True, "default": True}
        for tops in ([dict(here, available=False)], [], [here, {"arg": "B", "dir": "/no", "available": False}]):
            with mock.patch.object(quiet, "tops", return_value=tops), self.assertRaises(BridgeError):
                quiet.require("/")
        with mock.patch.object(quiet, "tops", return_value=[here]):
            quiet.require("/")

    def test_notes_errors(self):
        with self.reply(1, err="execution error: Not authorized to send Apple events to Notes. (-1743)"):
            with self.assertRaisesRegex(BridgeError, "^notes-permission$"):
                bridge.Notes().list()
        with self.reply(0, '{"folder":false}'), self.assertRaisesRegex(BridgeError, "^notes-folder-missing$"):
            bridge.Notes().list()

class RealQuiet(bridge.Quiet):
    """The real program on a throwaway library, with what the tests need besides."""

    def edit(self, doc):
        self.script("lib.doc(INPUT.doc).append('mine');", doc=doc)

    def replace(self, old, new):
        code = """for (const f of lib.ls()) for (const e of lib.ls(f.path)) {
            const doc = lib.doc(e.id);
            for (const b of doc.blocks()) {
              const md = doc.markdown(b.id).trim();
              if (md.includes(INPUT.old)) doc.setText(b.id, md.replace(INPUT.old, () => INPUT.new));
            }
        }"""
        self.script(code, old=old, new=new)

    def retitle(self, doc, title):
        self.script("lib.doc(INPUT.doc).rename(INPUT.title);", doc=doc, title=title)

    def texts(self, folder=None):
        code = """const all = [];
            for (const f of lib.ls()) for (const e of lib.ls(f.path)) all.push([f.path, lib.doc(e.id).markdown()]);
            return {all};"""
        return [text for place, text in self.script(code)[0]["all"] if folder in (None, place)]


@unittest.skipUnless(os.environ.get("NOTES_BRIDGE_LIVE"), "set NOTES_BRIDGE_LIVE to a scratch folder")
class Live(Interrupted, unittest.TestCase):
    def setUp(self):
        self.library = tempfile.mkdtemp(prefix="library-", dir=os.environ["NOTES_BRIDGE_LIVE"])
        os.mkdir(os.path.join(self.library, ".quiet"))
        self.notes, self.quiet = FakeNotes(), RealQuiet(library=self.library)
        real, self.commands = subprocess.run, set()

        def record(args, **options):
            self.commands.add(" ".join(args[1:]))
            return real(args, **options)

        patch = mock.patch("bridge.subprocess.run", record)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.assertEqual(self.commands, {"run - --json --library " + self.library})
        self.assertEqual(self.quiet.script("return lib.check();")[0]["issues"], [])

    def bridge(self):
        return bridge.Bridge(self.library + "-data", self.notes, self.quiet, lambda line: None,
                             self.shortcut)

    def run_once(self):
        current = self.bridge()
        self.assertTrue(current.run(), current.errors)
        return current.state["notes"]["n1"]

    def test_create_update_conflict_trash(self):
        notes, quiet = self.notes, self.quiet
        title = "--Plan #1/2 " + "long " * 40
        rich = ("<div>%s</div><div><br></div><div>one [[x]] <b>b</b></div><div>%s</div><div><tt>code</tt></div><ol><li>a<ul>"
                "<li>b</li></ul></li></ol><table><tr><td>1<br>2</td><td>c|d</td></tr></table>" % (title, IMG))
        notes.put("n1", title, rich, files=[("photo.png", PNG), ("a (1).pdf", b"pdf")])
        notes.put("n2", title, "<div>%s</div>" % title)
        first = self.run_once()
        self.assertEqual(quiet.info(first["doc"])["id"], first["doc"])
        os.unlink(self.bridge().path)
        self.assertEqual(self.run_once()["doc"], first["doc"])  # everything we can write is matched again
        self.assertEqual(len(quiet.texts("Apple Notes")), 2)

        notes.put("n1", "Renamed", "two", modified="2")
        second = self.run_once()
        self.assertEqual((second["doc"], second["rev"]), (first["doc"], quiet.info(first["doc"])["rev"]))
        self.assertEqual(quiet.info(first["doc"])["title"], "Renamed")
        notes.put("n1", "Renamed", "<div>Renamed</div>", modified="3")  # empty body
        self.run_once()
        notes.put("n1", "Renamed", "three", modified="4")
        self.assertEqual(self.run_once()["doc"], first["doc"])

        quiet.edit(first["doc"])
        notes.put("n1", "Renamed", "four", modified="5")
        third = self.run_once()
        self.assertNotEqual(third["doc"], first["doc"])
        self.assertIn("three\n\nmine\n", quiet.texts())
        self.assertRegex(quiet.info(third["doc"])["title"], r"^Renamed \(Apple Notes, ")

        quiet.script("lib.remove(INPUT.doc);", doc=third["doc"])
        count = len(quiet.texts())
        notes.put("n1", "Renamed", "five", modified="6")
        self.assertTrue(self.run_once()["trashed"])
        self.assertEqual(len(quiet.texts()), count)

    def test_a_highlight_counts_as_an_edit(self):
        self.notes.put("n1", "T", "x")
        doc = self.run_once()["doc"]
        self.quiet.script("const d = lib.doc(INPUT.doc); d.style(d.blocks()[0].id, {highlight: 'red'});", doc=doc)
        os.unlink(self.bridge().path)
        self.assertNotEqual(self.run_once()["doc"], doc)


if __name__ == "__main__":
    unittest.main()
