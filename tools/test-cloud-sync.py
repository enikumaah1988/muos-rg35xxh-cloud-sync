"""偽 Drive とローカル CLI の安全性を架空データで検証する。"""
import importlib.util
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest

from cloud_sync import Device, FakeDrive, Profile, Scope, sync

SAVE = Scope("snes", "snes9x", "save")
ROM = Scope("snes", "snes9x", "rom")


class FakeDriveTests(unittest.TestCase):
    def setUp(self):
        self.drive = FakeDrive()
        self.a = Device(Profile("handheld", "rg35xxh", frozenset({SAVE, ROM})))
        self.b = Device(Profile("phone", "android", frozenset({SAVE})))

    def seed(self):
        self.a.files[SAVE] = {"game.srm": b"original"}
        self.assertEqual(sync(self.a, self.drive, SAVE), "ok")
        self.assertEqual(sync(self.b, self.drive, SAVE), "ok")

    def test_both_directions_and_conflicts(self):
        self.seed()
        self.a.files[SAVE]["game.srm"] = b"handheld"
        self.b.files[SAVE]["game.srm"] = b"phone"
        self.b.files[SAVE]["other.srm"] = b"other"
        self.assertEqual(sync(self.a, self.drive, SAVE), "ok")
        self.assertEqual(sync(self.b, self.drive, SAVE), "ok")
        self.assertEqual(set(next(iter(self.drive.conflicts.values())).values()), {b"handheld", b"phone"})
        self.assertEqual(self.b.files[SAVE]["game.srm"], b"handheld")
        self.assertEqual(sync(self.a, self.drive, SAVE), "ok")
        self.assertEqual(self.a.files[SAVE]["other.srm"], b"other")
        self.assertEqual(len(self.drive.conflicts), 1)

    def test_deletions_restore_and_edit_wins_over_missing(self):
        self.seed()
        self.a.files[SAVE].clear()
        self.drive.files[SAVE].clear()
        self.assertEqual(sync(self.a, self.drive, SAVE), "ok")
        self.assertEqual(self.a.files[SAVE]["game.srm"], b"original")
        self.a.files[SAVE].clear()
        self.drive.files[SAVE]["game.srm"] = b"edited"
        self.assertEqual(sync(self.a, self.drive, SAVE), "ok")
        self.assertEqual(self.a.files[SAVE]["game.srm"], b"edited")

    def test_failures_preserve_baseline_and_retry(self):
        self.seed()
        previous = self.a.last_success
        self.a.files[SAVE]["game.srm"] = b"changed"
        for fault, status in (("authentication", "authentication"),
                              ("interrupted", "interrupted"), ("integrity", "verification_failed")):
            with self.subTest(fault=fault):
                self.drive.fault = fault
                self.assertEqual(sync(self.a, self.drive, SAVE), status)
                self.assertEqual(self.a.baselines[SAVE]["game.srm"], b"original")
                self.assertEqual(self.drive.files[SAVE]["game.srm"], b"original")
                self.assertEqual(self.a.last_success, previous)
        self.drive.fault = None
        self.drive.capacity = 1
        self.assertEqual(sync(self.a, self.drive, SAVE), "remote_full")
        self.drive.capacity = 1024
        self.a.capacity = 1
        self.assertEqual(sync(self.a, self.drive, SAVE), "local_full")
        self.a.capacity = 1024
        self.assertEqual(sync(self.a, self.drive, SAVE), "ok")
        self.assertEqual(self.drive.files[SAVE]["game.srm"], b"changed")

    def test_selection_and_state_compatibility(self):
        for system in ("nds", "ps2"):
            with self.assertRaises(ValueError):
                Profile("handheld", "rg35xxh", frozenset({Scope(system, "example", "rom")}))
        self.assertEqual(sync(self.b, self.drive, ROM), "disabled")
        with self.assertRaises(ValueError):
            Scope("snes", "snes9x", "state")
        handheld_state = Scope("snes", "snes9x", "state", "arm-build-a")
        android_state = Scope("snes", "snes9x", "state", "android-build")
        self.a = Device(Profile("handheld", "rg35xxh", frozenset({handheld_state})))
        self.b = Device(Profile("phone", "android", frozenset({android_state})))
        self.a.files[handheld_state] = {"game.state": b"dummy state"}
        self.assertEqual(sync(self.a, self.drive, handheld_state), "ok")
        self.assertEqual(sync(self.b, self.drive, android_state), "ok")
        self.assertEqual(self.b.files[android_state], {})

    def test_lock_offline_and_ambiguous_paths(self):
        self.assertEqual(sync(self.a, self.drive, SAVE, online=False), "offline")
        with self.drive.lock:
            self.assertEqual(sync(self.a, self.drive, SAVE), "busy")
        for files, status in (({"../file": b"x"}, "invalid_path"),
                              ({"A/file": b"x", "a/other": b"y"}, "ambiguous_name"),
                              ({"a": b"x", "a/other": b"y"}, "ambiguous_name")):
            self.a.files[SAVE] = files
            self.assertEqual(sync(self.a, self.drive, SAVE), status)
        self.assertEqual(self.drive.files, {})

    def test_rom_size_and_bounded_history(self):
        payload = b"D" * (8 * 1024 * 1024)
        self.a.files[ROM] = {"game.bin": payload}
        self.assertEqual(sync(self.a, self.drive, ROM), "ok")
        self.assertEqual(self.drive.files[ROM]["game.bin"], payload)
        self.drive.fault = "authentication"
        for _ in range(31):
            self.assertEqual(sync(self.a, self.drive, SAVE), "authentication")
        self.assertEqual(len(self.a.history), 30)


class LocalVerificationTests(unittest.TestCase):
    def test_success_exit_cannot_publish_incomplete_initial(self):
        spec = importlib.util.spec_from_file_location("lab_cli", Path(__file__).with_name("sync-local.py"))
        lab = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lab)
        with TemporaryDirectory() as folder:
            root = Path(folder) / "lab"
            lab.create_lab(root)
            pair = lab.prepare_pair(root, "rg35xxh", "snes9x", "save")
            (pair / "left" / "game.srm").write_bytes(b"dummy")
            def child(command, **kwargs):
                return CompletedProcess(command, 0, stdout=" ".join(lab.REQUIRED_FLAGS))
            with self.assertRaisesRegex(RuntimeError, "内容が一致"):
                lab.execute(root, "rg35xxh", "snes9x", "save", Path(__file__),
                            "initial", runner=child)
            self.assertTrue((pair / "state" / "recovery-required").exists())
            self.assertFalse((pair / "state" / "initial-ok").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
