"""`export --as-of DAY`: the manuscript as it stood when a day ended, from
version history (as_of.py), exported beside today's under a dated name.

Hermetic: a scratch workspace whose versions are back-dated in its own
database, real pandoc for the Google Doc case, and `_fake_google`; no
network, no model, no spend.
Run: python3 tests/test_export_as_of.py
"""
from __future__ import annotations

import contextlib
import datetime
import io
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

# test_passes pins the config/.env/client lookups away from the real ones.
import test_passes  # noqa: E402,F401

from _fake_google import FakeGoogle  # noqa: E402
from authorlm import as_of, gdocs  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402

AUGUST = {"toc.toml": '[[chapter]]\nfile = "wood.md"\n\n'
                      '[[chapter]]\nfile = "lake.md"\nparent = "wood.md"\n',
          "wood.md": "# The Wood\n\nThe wood as it was in August.\n",
          "lake.md": "# The Lake\n\nThe lake in August.\n",
          "stray.md": "# Stray\n\nOutside the book.\n"}
OCTOBER = {"toc.toml": AUGUST["toc.toml"]
           + '\n[[chapter]]\nfile = "hill.md"\n',
           "wood.md": "# The Wood\n\nThe wood rewritten in October.\n",
           "hill.md": "# The Hill\n\nNew in October.\n"}


class AsOfTests(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws, self.ms = self.tmp / "ws", self.tmp / "ws" / "Little"
        self.ms.mkdir(parents=True)
        (self.ms / "_pictures").mkdir()
        self.write(AUGUST)
        self.google = FakeGoogle()
        self.saved = gdocs.get_service, gdocs.get_docs_service
        gdocs.get_service = gdocs.get_docs_service = lambda *a, **k: self.google
        self.cli("init", "--name", "Little", "--path", str(self.ms),
                 "--extraction", "off")
        self.cli("collect")
        self.backdate("2026-08-01T12:00:00Z")
        self.write(OCTOBER)
        self.cli("collect")
        self.backdate("2026-10-05T12:00:00Z", newest_only=True)

    def tearDown(self):
        gdocs.get_service, gdocs.get_docs_service = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, files: dict) -> None:
        for name, text in files.items():
            (self.ms / name).write_text(text, encoding="utf-8")

    def database(self) -> sqlite3.Connection:
        return sqlite3.connect(next(self.ws.rglob("authorlm.db")))

    def backdate(self, moment: str, newest_only: bool = False) -> None:
        """Move the versions recorded so far (or only the newest) to
        `moment`, as if they had been recorded then."""
        with self.database() as db:
            if newest_only:
                db.execute("UPDATE manuscript_versions SET created_at = ? "
                           "WHERE version_no = (SELECT MAX(version_no) "
                           "FROM manuscript_versions)", (moment,))
            else:
                db.execute("UPDATE manuscript_versions SET created_at = ?",
                           (moment,))

    def cli(self, *argv: str, code: int = 0) -> str:
        """Run the CLI, check its exit code, return what it printed."""
        out, got = io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                cli_main(["--workspace", str(self.ws), *argv])
            except SystemExit as stop:
                got = stop.code or 0
                if isinstance(got, str):
                    out.write(got)
                    got = 1
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def test_a_past_day_gives_its_text_and_its_table_of_contents(self):
        out = self.cli("export", "md", "--as-of", "2026-08-02")
        written = self.ms / "_exports" / "Little as of 2026-08-02.md"
        text = written.read_text(encoding="utf-8")
        self.assertIn("The wood as it was in August.", text)
        self.assertIn("The lake in August.", text)
        self.assertNotIn("October", text)
        self.assertNotIn("Outside the book", text)   # not in the toc then
        self.assertIn("next version recorded 2026-10-0", out)

    def test_a_later_day_gives_the_later_version(self):
        self.cli("export", "md", "--as-of", "2026-10-06")
        text = (self.ms / "_exports" / "Little as of 2026-10-06.md").read_text()
        self.assertIn("The wood rewritten in October.", text)
        self.assertIn("New in October.", text)

    def test_todays_export_is_left_alone(self):
        self.cli("export", "md")
        today = self.ms / "_exports" / "Little.md"
        before = today.read_text(encoding="utf-8")
        self.cli("export", "md", "--as-of", "2026-08-02")
        self.assertEqual(today.read_text(encoding="utf-8"), before)

    def test_a_day_before_any_version_is_declined(self):
        out = self.cli("export", "md", "--as-of", "2026-07-01", code=1)
        self.assertIn("no version recorded on or before 2026-07-01", out)

    def test_a_malformed_day_is_declined(self):
        out = self.cli("export", "md", "--as-of", "Oct 2", code=1)
        self.assertIn("YYYY-MM-DD", out)

    def test_an_old_numbered_table_of_contents_becomes_a_flat_one(self):
        self.assertEqual(
            as_of.flat_toc_from_old("# Table of Contents\n\n"
                                    "1. preface.md — Preface\n"
                                    "2. sermons.md — The Seven Sermons\n"),
            '[[chapter]]\nfile = "preface.md"\n\n'
            '[[chapter]]\nfile = "sermons.md"\n\n')

    def test_the_day_ends_on_this_machines_clock(self):
        moment = as_of.end_of_day_utc(datetime.date(2026, 8, 2))
        local = datetime.datetime.fromisoformat(moment + "+00:00").astimezone()
        self.assertEqual((local.date(), local.hour, local.minute),
                         (datetime.date(2026, 8, 3), 0, 0))

    @unittest.skipUnless(shutil.which("pandoc"), "pandoc is not on PATH")
    def test_a_google_doc_of_a_past_day_is_its_own_doc(self):
        self.cli("export", "docx", "--upload", "--as-doc")
        out = self.cli("export", "docx", "--as-of", "2026-08-02",
                       "--upload", "--as-doc")
        docs = {x["name"]: d for d, x in self.google.docs.items() if x["tabs"]}
        self.assertIn("Little as of 2026-08-02", docs)
        self.assertIn("Little", docs)          # today's Doc is still there
        past = docs["Little as of 2026-08-02"]
        self.assertEqual(self.google.outline(past),
                         [(0, "The Wood"), (1, "The Lake")])
        self.assertIn("Uploaded on Drive", out)
        again = self.cli("export", "docx", "--as-of", "2026-08-02",
                         "--upload", "--as-doc")
        self.assertIn("Replaced on Drive", again)

    @unittest.skipUnless(shutil.which("pandoc"), "pandoc is not on PATH")
    def test_two_files_with_one_heading_get_two_tab_titles(self):
        (self.ms / "lake.md").write_text("# The Wood\n\nA second wood.\n")
        self.cli("collect")
        self.cli("export", "docx", "--upload", "--as-doc")
        doc = next(d for d, x in self.google.docs.items() if x["tabs"])
        self.assertEqual(self.google.outline(doc)[:2],
                         [(0, "The Wood"), (1, "The Wood (lake)")])

if __name__ == "__main__":
    unittest.main()
