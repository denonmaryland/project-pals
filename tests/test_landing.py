"""T228: landing in a row on a moving main costs one full suite, not three.

Two topics are tested on the same main and ask to land (pal landing ask records that main). The first
lands as is. When the second lands, main has moved: pal land compares the files the new main commits
touched with the second topic's own files. None in common: it lands after rerunning only the tests
that cover its files, on the merged tree, and main owes one full suite (pal landing owed). Some in
common: it refuses, names them, and nothing moves. A targeted test that fails on the merge also
refuses. Everything runs in throwaway repositories with fake herdr-app / hc / systemctl.
Run: python3 -m unittest tests.test_landing
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pals_tmp  # noqa: E402
import test_land_base  # noqa: E402

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))

# A tiny project with two modules and a test for each: a test writes its name to $LAND_LOG when it runs,
# and fails when the project has a file called BROKEN.
TEST = '''import os, unittest
from pathlib import Path
class T(unittest.TestCase):
    def test_it(self):
        """covers bin/{mod}.py ({mod})"""
        with open(os.environ["LAND_LOG"], "a") as f:
            f.write("{name}\\n")
        self.assertFalse((Path(__file__).parent.parent / "BROKEN").exists())
'''


class Landing(test_land_base.LandBase):
    def setUp(self):
        super().setUp()
        self.log = self.t / "ran.log"
        self.env["LAND_LOG"] = str(self.log)
        self.git("checkout", "-q", "main")
        (self.repo / "bin").mkdir()
        (self.repo / "tests").mkdir()
        for mod in ("alpha", "beta"):
            self.write(f"bin/{mod}.py", f"X = 1  # {mod}\n")
            self.write(f"tests/test_{mod}.py", TEST.format(mod=mod, name=f"test_{mod}"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a project with tests")
        self.git("checkout", "-q", "crew/parked")   # the folder parked on another branch, as in real life
        self.main0 = self.git("rev-parse", "main")

    def change(self, wt, path, text):
        self.write(path, text, at=wt["path"])
        self.git("add", "-A", at=wt["path"])
        self.git("commit", "-q", "-m", f"change {path}", at=wt["path"])
        return self.git("rev-parse", "HEAD", at=wt["path"])

    def ran(self):
        return self.log.read_text().split() if self.log.exists() else []

    def landing(self, *args):
        return self.pal("landing", *args)

    def home_items(self):
        p = self.data / "crew-home" / "home.json"
        return json.loads(p.read_text())["items"] if p.exists() else []

    def test_two_lands_on_a_moving_main(self):
        x, y = self.topic("x"), self.topic("y")
        self.change(x, "bin/alpha.py", "X = 2\n")
        tip_y = self.change(y, "bin/beta.py", "X = 3\n")
        for t in ("Builder#x", "Builder#y"):
            r = self.landing("ask", t)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(f"tested on main {self.main0[:7]}", r.stdout)
        asks = [i for i in self.home_items() if i["kind"] == "ask"]
        self.assertEqual(len(asks), 2)
        self.assertIn(f"Tested on main {self.main0[:7]}", asks[0]["body"])
        self.assertIn("Also waiting to land: Builder#x", asks[1]["body"], "the second ask says who's ahead")
        # The first land: main is where it was tested, so nothing reruns and nothing is owed.
        r = self.pal("land", "Builder#x", click=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("no full suite owed", self.landing("owed").stdout)
        main1 = self.git("rev-parse", "main")
        # The second: main moved (alpha.py), y touches only beta.py. It lands after rerunning test_beta
        # alone on the merge, no re-merge asked of the topic, and main owes one full suite.
        r = self.pal("land", "Builder#y", click=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.ran(), ["test_beta"], "only the tests that cover y's files")
        self.assertIn("reran tests/test_beta.py", r.stdout)
        self.assertEqual(self.git("log", "-1", "--format=%P", "main").split(), [main1, tip_y])
        owed = json.loads(self.landing("owed", "--json").stdout)
        self.assertEqual(list(owed.values())[0]["topics"], ["Builder#y"])
        self.assertEqual(list(owed.values())[0]["main"], self.git("rev-parse", "main"))
        notes = [i for i in self.home_items() if i["kind"] == "note"]
        self.assertTrue(notes and "had moved 2 commits" in notes[-1]["body"] and "test_beta" in notes[-1]["body"],
                        "Home says main moved (x's commit and its merge) and what reran")
        self.assertEqual(json.loads(self.landing("ls", "--json").stdout)["pending"], {}, "both lands are off the queue")
        self.assertIn("cleared", self.landing("owed", "--clear").stdout)
        self.assertIn("no full suite owed", self.landing("owed").stdout)
        self.assertEqual(self.git("rev-parse", "crew/parked"), self.parked0)

    def test_shared_files_send_it_back(self):
        x, z = self.topic("x"), self.topic("z")
        self.change(x, "bin/alpha.py", "X = 2\n")
        self.change(z, "bin/alpha.py", "X = 2\nY = 1\n")   # merges cleanly, but the same file moved under it
        self.assertEqual(self.landing("ask", "Builder#z").returncode, 0)
        self.assertEqual(self.pal("land", "Builder#x", click=True).returncode, 0)
        main1 = self.git("rev-parse", "main")
        r = self.pal("land", "Builder#z", click=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bin/alpha.py", r.stdout + r.stderr)
        self.assertIn("full suite", r.stdout + r.stderr)
        self.assertEqual(self.git("rev-parse", "main"), main1, "nothing landed")
        self.assertEqual(self.ran(), [], "nothing was rerun either: it needs the real retest")

    def test_a_targeted_failure_refuses(self):
        x, w = self.topic("x"), self.topic("w")
        self.change(x, "bin/alpha.py", "X = 2\n")
        self.change(w, "BROKEN", "")
        self.change(w, "tests/test_beta.py", TEST.format(mod="beta", name="test_beta") + "# touched\n")
        self.assertEqual(self.landing("ask", "Builder#w").returncode, 0)
        self.assertEqual(self.pal("land", "Builder#x", click=True).returncode, 0)
        main1 = self.git("rev-parse", "main")
        r = self.pal("land", "Builder#w", click=True)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("tests/test_beta.py", r.stdout + r.stderr)
        self.assertEqual(self.git("rev-parse", "main"), main1)
        self.assertEqual(self.ran(), ["test_beta"])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1 + 2, "the trial checkout is gone")

    def test_tested_on_is_the_owners_and_hexadecimal(self):
        x = self.topic("x")
        self.change(x, "bin/alpha.py", "X = 2\n")
        r = self.pal("land", "Builder#x", "--tested-on", "main;rm", click=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--tested-on takes a commit id", r.stdout + r.stderr)
        self.assertNotEqual(self.pal("land", "Builder#x", "--tested-on", self.main0).returncode, 0, "no click, no land")
        self.assertEqual(self.git("rev-parse", "main"), self.main0)


# Landing reuses LandBase's throwaway project and topics, not its tests (they run in their own file).
for _name in dir(test_land_base.LandBase):
    if _name.startswith("test_"):
        setattr(Landing, _name, None)


class TestsFor(unittest.TestCase):
    def setUp(self):
        import crewland
        self.cl = crewland
        self.tree = Path(pals_tmp.mkdtemp(prefix="pals-testsfor-"))
        (self.tree / "tests").mkdir()
        for name, text in (("test_update.py", "import crewupdate\n"), ("test_status.mjs", "load('mods/crew-status/main.js')\n"),
                           ("test_js.mjs", "import '../lib/crew.js'\n"), ("test_other.py", "nothing here: crewupdates\n")):
            (self.tree / "tests" / name).write_text(text)

    def names(self, files):
        return [p.name for p in self.cl.tests_for(self.tree, files)]

    def test_mapping(self):
        self.assertEqual(self.names(["bin/crewupdate.py"]), ["test_update.py"], "a whole word, not crewupdates")
        self.assertEqual(self.names(["mods/crew-status/main.js"]), ["test_status.mjs"])
        self.assertEqual(self.names(["lib/crew.js"]), ["test_js.mjs"])
        self.assertEqual(self.names(["docs/notes.md", "README.md"]), [], "docs need no test")
        self.assertEqual(len(self.names(["tests/pals_tmp.py"])), 4, "a shared test helper reruns them all")
        self.assertEqual(self.names(["tests/test_other.py"]), ["test_other.py"], "a changed test reruns itself")


if __name__ == "__main__":
    unittest.main()
