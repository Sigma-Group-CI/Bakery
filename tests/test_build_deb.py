"""
<summary>
Tests for tools/build-deb.sh, written from the specification: the arguments it
refuses, the control data, the file layout, ownership and modes, the md5sums
and the launcher.
</summary>
<remarks>
The stage is assembled in a temporary folder from the repository's own
bakery_app, icons, bakery.desktop and LICENSE, with the version stamped in. A
few stage files are given odd modes (600 and 700) to prove that the package
normalises them. The launcher is only ever run from a stubbed copy whose
interpreter is a one line script; the application is never started. Nothing is
written outside temporary folders and the real home folder is not touched. Run
with:
    python3 -m unittest discover -s tests -t .
</remarks>
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "build-deb.sh"
VERSION = "7.8.9"


def _env(home: str) -> dict:
    """<summary>A copy of the environment with HOME redirected to a temporary folder.</summary>
    <param name="home">The folder to use as HOME.</param>
    <returns>The environment mapping for subprocess calls.</returns>"""
    env = dict(os.environ)
    env["HOME"] = home
    return env


def make_stage(dest: pathlib.Path, version: str) -> pathlib.Path:
    """<summary>Build a stage folder from the repository's runtime files.</summary>
    <remarks>Plants a __pycache__ folder, a bakery.json and an install.sh that must
    not reach the package, and gives some files modes 600 and 700.</remarks>
    <param name="dest">The folder to create the stage in.</param>
    <param name="version">The value to stamp into __version__.</param>
    <returns>The stage folder.</returns>"""
    stage = dest / "stage"
    shutil.copytree(ROOT / "bakery_app", stage / "bakery_app",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "icons", stage / "icons")
    shutil.copy2(ROOT / "bakery.desktop", stage / "bakery.desktop")
    shutil.copy2(ROOT / "LICENSE", stage / "LICENSE")
    init = stage / "bakery_app" / "__init__.py"
    text = init.read_text()
    text = re.sub(r'^__version__\s*=.*$', f'__version__ = "{version}"', text, flags=re.M)
    init.write_text(text)
    (stage / "bakery_app" / "__pycache__").mkdir()
    (stage / "bakery_app" / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"junk")
    (stage / "bakery.json").write_text("{}\n")
    (stage / "install.sh").write_text("#!/bin/sh\n")
    os.chmod(stage / "bakery_app" / "model.py", 0o600)
    os.chmod(stage / "bakery_app" / "sql.py", 0o700)
    os.chmod(stage / "LICENSE", 0o600)
    os.chmod(stage / "bakery.desktop", 0o700)
    for png in (stage / "icons").glob("*.png"):
        os.chmod(png, 0o600)
        break
    os.chmod(stage / "icons", 0o700)
    return stage


def run_script(args: list[str], home: str) -> subprocess.CompletedProcess:
    """<summary>Run tools/build-deb.sh through bash with the given arguments.</summary>
    <param name="args">Arguments after the script name.</param>
    <param name="home">A temporary HOME.</param>
    <returns>The completed process with captured output.</returns>"""
    return subprocess.run(["bash", str(SCRIPT), *args], cwd=ROOT, env=_env(home),
                          capture_output=True, text=True, timeout=300)


class ArgumentTests(unittest.TestCase):
    """<summary>The script refuses bad input and leaves no package behind.</summary>"""

    def setUp(self):
        """<summary>Create a temporary folder holding a good stage and an output folder.</summary>"""
        self.tmp = tempfile.TemporaryDirectory(prefix="bakery-deb-args-")
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.out = self.base / "out"
        self.out.mkdir()

    def assert_refused(self, args):
        """<summary>Assert a non zero exit and no .deb in the output folder.</summary>
        <param name="args">Arguments to pass.</param>"""
        result = run_script(args, self.tmp.name)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(self.out.glob("*.deb")), [])

    def test_no_arguments(self):
        """<summary>No arguments is refused.</summary>"""
        self.assert_refused([])

    def test_too_few_arguments(self):
        """<summary>Two arguments is refused.</summary>"""
        stage = make_stage(self.base, VERSION)
        self.assert_refused([str(stage), VERSION])

    def test_too_many_arguments(self):
        """<summary>Four arguments is refused.</summary>"""
        stage = make_stage(self.base, VERSION)
        self.assert_refused([str(stage), VERSION, str(self.out), "extra"])

    def test_version_must_be_three_numbers(self):
        """<summary>Versions that are not three numbers are refused.</summary>"""
        for bad in ("1.0", "1.0.x", "dev", "1.0.0.400", "v1.0.0", ""):
            with self.subTest(version=bad):
                holder = pathlib.Path(tempfile.mkdtemp(dir=self.tmp.name))
                good = make_stage(holder, bad or "x")
                self.assert_refused([str(good), bad, str(self.out)])

    def test_stage_version_must_match(self):
        """<summary>A stage whose __version__ is dev, or differs, is refused.</summary>"""
        for stamped in ("dev", "1.2.3"):
            with self.subTest(stamped=stamped):
                holder = pathlib.Path(tempfile.mkdtemp(dir=self.tmp.name))
                stage = make_stage(holder, stamped)
                self.assert_refused([str(stage), VERSION, str(self.out)])


class PackageTests(unittest.TestCase):
    """<summary>The package built from a good stage matches the specification.</summary>"""

    @classmethod
    def setUpClass(cls):
        """<summary>Build one package and extract its data and control parts once.</summary>"""
        cls.tmp = tempfile.TemporaryDirectory(prefix="bakery-deb-pkg-")
        cls.addClassCleanup(cls.tmp.cleanup)
        base = pathlib.Path(cls.tmp.name)
        cls.stage = make_stage(base, VERSION)
        cls.out = base / "out"
        cls.out.mkdir()
        cls.result = run_script([str(cls.stage), VERSION, str(cls.out)], cls.tmp.name)
        cls.deb = cls.out / f"bakery_{VERSION}_all.deb"
        cls.data = base / "data"
        cls.ctrl = base / "ctrl"
        cls.listing: list[tuple[str, str, str]] = []
        if cls.deb.exists():
            subprocess.run(["dpkg-deb", "-x", str(cls.deb), str(cls.data)], check=True)
            subprocess.run(["dpkg-deb", "-e", str(cls.deb), str(cls.ctrl)], check=True)
            out = subprocess.run(["dpkg-deb", "-c", str(cls.deb)], check=True,
                                 capture_output=True, text=True).stdout
            for line in out.splitlines():
                parts = line.split(None, 5)
                name = parts[5].split(" -> ")[0].split(" link to ")[0]
                cls.listing.append((parts[0], parts[1], name))

    def setUp(self):
        """<summary>Fail clearly if the build itself did not produce the package.</summary>"""
        self.assertEqual(self.result.returncode, 0, self.result.stdout + self.result.stderr)
        self.assertTrue(self.deb.exists(), "bakery_<version>_all.deb was not written")

    def field(self, name: str) -> str:
        """<summary>Read one control field with dpkg-deb.</summary>
        <param name="name">The field name.</param>
        <returns>Its value.</returns>"""
        return subprocess.run(["dpkg-deb", "-f", str(self.deb), name], capture_output=True,
                              text=True, check=True).stdout.strip()

    def test_control_fields(self):
        """<summary>Package, Version, Architecture and Maintainer are as specified.</summary>"""
        self.assertEqual(self.field("Package"), "bakery")
        self.assertEqual(self.field("Version"), VERSION)
        self.assertEqual(self.field("Architecture"), "all")
        self.assertEqual(self.field("Maintainer"),
                         "c0def0rc0ffee <c0def0rc0ffee@users.noreply.github.com>")

    def test_depends(self):
        """<summary>Depends names python3, PyQt6 and pymssql and leaves Docker out.</summary>"""
        depends = self.field("Depends")
        for needed in ("python3", "python3-pyqt6", "python3-pymssql"):
            self.assertIn(needed, [d.strip().split(" ")[0] for d in depends.split(",")])
        self.assertNotIn("docker", depends.lower())

    def test_control_files_are_control_and_md5sums_only(self):
        """<summary>There are no maintainer scripts.</summary>"""
        self.assertEqual(sorted(p.name for p in self.ctrl.iterdir()), ["control", "md5sums"])

    def test_expected_files_present(self):
        """<summary>The runtime files sit where the specification says.</summary>"""
        d = self.data
        self.assertTrue((d / "usr/lib/bakery/bakery_app/__init__.py").is_file())
        self.assertTrue(list((d / "usr/lib/bakery/bakery_app").glob("*.py")))
        self.assertTrue((d / "usr/lib/bakery/icons").is_dir())
        self.assertTrue((d / "usr/share/applications/bakery.desktop").is_file())
        self.assertTrue(list((d / "usr/share/icons/hicolor").glob("*/apps/bakery.png")))
        self.assertTrue((d / "usr/share/icons/hicolor/scalable/apps/bakery.svg").is_file())
        self.assertTrue((d / "usr/share/doc/bakery/copyright").is_file())
        self.assertTrue((d / "usr/bin/bakery").is_file())

    def test_version_is_stamped_in_package(self):
        """<summary>The packaged __init__.py carries the version.</summary>"""
        text = (self.data / "usr/lib/bakery/bakery_app/__init__.py").read_text()
        self.assertIn(f'__version__ = "{VERSION}"', text)

    def test_desktop_entry(self):
        """<summary>The menu entry runs bakery and uses the bakery icon.</summary>"""
        lines = (self.data / "usr/share/applications/bakery.desktop").read_text().splitlines()
        self.assertIn("Exec=bakery", lines)
        self.assertIn("Icon=bakery", lines)

    def test_nothing_unwanted(self):
        """<summary>No pycache, bakery.json or install.sh anywhere.</summary>"""
        for _perm, _owner, name in self.listing:
            self.assertNotIn("__pycache__", name)
            self.assertFalse(name.endswith(".pyc"), name)
            self.assertNotEqual(pathlib.PurePosixPath(name).name, "bakery.json")
            self.assertNotEqual(pathlib.PurePosixPath(name).name, "install.sh")

    def test_nothing_outside_usr(self):
        """<summary>Every path is the root or under /usr.</summary>"""
        for _perm, _owner, name in self.listing:
            clean = name.lstrip(".")
            self.assertTrue(clean in ("", "/") or clean.startswith("/usr"), name)

    def test_owned_by_root(self):
        """<summary>Every entry is root:root.</summary>"""
        self.assertTrue(self.listing)
        for _perm, owner, name in self.listing:
            self.assertEqual(owner, "root/root", name)

    def test_modes_normalised(self):
        """<summary>Folders and the launcher are 755, every other file 644.</summary>"""
        for perm, _owner, name in self.listing:
            if perm.startswith("l"):
                continue
            if perm.startswith("d"):
                self.assertEqual(perm, "drwxr-xr-x", name)
            elif name.rstrip("/").endswith("/usr/bin/bakery"):
                self.assertEqual(perm, "-rwxr-xr-x", name)
            else:
                self.assertEqual(perm, "-rw-r--r--", name)

    def test_md5sums_correct_and_complete(self):
        """<summary>Every listed sum matches and every regular file is listed.</summary>"""
        listed = {}
        for line in (self.ctrl / "md5sums").read_text().splitlines():
            digest, name = line.split(None, 1)
            listed[name.strip()] = digest
        self.assertTrue(listed)
        for name, digest in listed.items():
            body = (self.data / name).read_bytes()
            self.assertEqual(hashlib.md5(body).hexdigest(), digest, name)
        for path in self.data.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertIn(str(path.relative_to(self.data)), listed)

    def run_launcher(self, extra_env: dict, remove: tuple = ()) -> str:
        """<summary>Run a stubbed copy of the launcher and return what the stub printed.</summary>
        <remarks>The interpreter path is replaced by a script that prints BAKERY_FILE,
        so the application is never started.</remarks>
        <param name="extra_env">Variables to add.</param>
        <param name="remove">Variables to remove first.</param>
        <returns>The stub's output with the trailing newline removed.</returns>"""
        work = pathlib.Path(tempfile.mkdtemp(dir=self.tmp.name))
        stub = work / "python3"
        stub.write_text('#!/bin/sh\necho "$BAKERY_FILE"\n')
        os.chmod(stub, 0o755)
        text = (self.data / "usr/bin/bakery").read_text()
        self.assertIn("/usr/bin/python3", text)
        launcher = work / "bakery"
        launcher.write_text(text.replace("/usr/bin/python3", str(stub)))
        env = _env(str(work / "home"))
        for key in ("BAKERY_FILE", "XDG_CONFIG_HOME", *remove):
            env.pop(key, None)
        env.update(extra_env)
        done = subprocess.run(["bash", str(launcher)], env=env, capture_output=True,
                              text=True, timeout=30, cwd=work)
        return done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""

    def test_launcher_default_data_file(self):
        """<summary>Without XDG_CONFIG_HOME the data file is under HOME/.config.</summary>"""
        home = "/nonexistent-home"
        got = self.run_launcher({"HOME": home})
        self.assertEqual(got, f"{home}/.config/bakery/bakery.json")

    def test_launcher_uses_xdg_config_home(self):
        """<summary>XDG_CONFIG_HOME wins when set.</summary>"""
        got = self.run_launcher({"XDG_CONFIG_HOME": "/nonexistent-xdg", "HOME": "/nonexistent-home"})
        self.assertEqual(got, "/nonexistent-xdg/bakery/bakery.json")

    def test_launcher_keeps_existing_bakery_file(self):
        """<summary>A BAKERY_FILE already set is left alone.</summary>"""
        got = self.run_launcher({"BAKERY_FILE": "/nonexistent-set/b.json"})
        self.assertEqual(got, "/nonexistent-set/b.json")


if __name__ == "__main__":
    unittest.main()
