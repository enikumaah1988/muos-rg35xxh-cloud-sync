"""架空セーブで永続同期、別プロセスによる強制終了、復旧を検証する。"""
import argparse
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from cloud_sync import SyncError
from sync_lab import advance, cloud_files, create_lab, defer_before_publication, prepare, register
from sync_lab_game import confirm_save, game_session, run_with_deadline, set_enabled
from sync_lab_storage import digest, inventory, new_dir, read, save, write_tree

WORKER = Path(__file__).with_name("run-sync-lab.py")
RCLONE = None


class LabTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "isolated"
        create_lab(self.root)
        self.cloud = self.root / "cloud"
        for device in ("a", "b", "c"):
            register(self.root, device)

    def device(self, name):
        return self.root / "devices" / name

    def files(self, name):
        return self.device(name) / "files"

    def put(self, name, relative, content):
        write_tree(self.files(name), relative, content)

    def head(self):
        return read(self.cloud / "head")

    def baseline(self, name):
        return read(self.device(name) / "baseline")

    def journal(self, name, operation):
        return read(self.device(name) / "transactions" / operation / "journal")

    def archive(self, name, operation, content):
        path = self.device(name) / "transactions" / operation / "archive" / digest(content)
        data = path.read_bytes()
        self.assertEqual(digest(data), digest(content))
        return data

    def command(self, name, action, *options):
        return [sys.executable, str(WORKER), str(self.root), name, action,
                "--rclone", str(RCLONE), *options]

    def paused(self, name, action, point):
        process = subprocess.Popen(self.command(name, action, "--pause", point),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)
        self.addCleanup(self.kill_worker, process)
        with selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(ready.select(8), f"停止点に到達しません: {point}")
        self.assertEqual(process.stdout.readline().strip(), point)
        return process

    @staticmethod
    def kill_worker(process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=8)

    def recover(self, name, operation):
        result = subprocess.run(self.command(name, "recover", "--transaction", operation),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def sync(self, name):
        operation = prepare(self.root, name)
        self.assertEqual(advance(self.root, name, RCLONE), "ok")
        return operation

    def assert_complete(self, name, operation, expected):
        record = self.journal(name, operation)
        self.assertEqual(record["phase"], "complete")
        self.assertTrue(record["finalized"])
        self.assertIsNone(record["error"])
        self.assertIsNone(read(self.device(name) / "pending"))
        manifest = {path: digest(data) for path, data in expected.items()}
        state = self.baseline(name)
        self.assertEqual(state["transaction"], operation)
        self.assertEqual(state["files"], manifest)
        self.assertEqual(self.head(), {"snapshot": state, "pending": None})
        self.assertEqual(inventory(self.files(name)), manifest)
        self.assertEqual(inventory(cloud_files(self.cloud, state)), manifest)
        for path, data in expected.items():
            self.assertEqual((self.files(name) / path).read_bytes(), data)
            self.assertEqual((cloud_files(self.cloud, state) / path).read_bytes(), data)
        for side in record["before"].values():
            for content in side.values():
                archive = self.device(name) / "transactions" / operation / "archive" / content
                self.assertEqual(digest(archive.read_bytes()), content)

    def test_single_and_both_missing_restore(self):
        self.put("a", "snes/game.srm", b"original")
        self.sync("a")
        (self.files("a") / "snes/game.srm").unlink()
        self.assert_complete("a", self.sync("a"), {"snes/game.srm": b"original"})

        # 共有側での正当な外部世代更新を模擬し、旧世代はそのまま保全する。
        current = self.head()["snapshot"]
        external = "f" * 32
        new_dir(new_dir(self.cloud / "generations" / external) / "files")
        save(self.cloud / "head", {"pending": None, "snapshot": {
            "generation": current["generation"] + 1, "transaction": external, "files": {}}})
        (self.files("a") / "snes/game.srm").unlink()
        self.assert_complete("a", self.sync("a"), {"snes/game.srm": b"original"})

    def test_update_archives_previous_version_and_restore(self):
        self.put("a", "game.srm", b"old")
        self.sync("a")
        self.put("a", "game.srm", b"updated")
        update = self.sync("a")
        self.assert_complete("a", update, {"game.srm": b"updated"})
        self.assertEqual(self.journal("a", update)["plan"]["keep"]["game.srm"]["remote"]["category"], "archive")
        old = self.archive("a", update, b"old")
        self.put("a", "game.srm", old)
        self.assert_complete("a", self.sync("a"), {"game.srm": b"old"})

    def test_initial_and_normal_conflicts(self):
        self.put("a", "game.srm", b"remote initial")
        self.sync("a")
        self.put("b", "game.srm", b"local initial")
        first = self.sync("b")
        self.assertEqual(self.journal("b", first)["mode"], "initial")
        self.assert_complete("b", first, {"game.srm": b"remote initial"})
        self.assertEqual(self.archive("b", first, b"local initial"), b"local initial")
        self.put("a", "game.srm", b"remote updated")
        self.sync("a")
        self.put("b", "game.srm", b"local updated")
        second = self.sync("b")
        record = self.journal("b", second)
        self.assertEqual(record["mode"], "normal")
        self.assertEqual(record["plan"]["conflicts"], {"game.srm": {
            "remote": digest(b"remote updated"), "local": digest(b"local updated")}})
        for content in (b"remote updated", b"local updated"):
            self.assertEqual(self.archive("b", second, content), content)
        self.assert_complete("b", second, {"game.srm": b"remote updated"})

    def test_disable_and_reenable_preserve_baseline(self):
        self.put("a", "game.srm", b"original")
        self.sync("a")
        self.sync("b")
        old = self.baseline("b")
        set_enabled(self.root, "b", False)
        (self.files("b") / "game.srm").unlink()
        self.put("a", "game.srm", b"new")
        self.sync("a")
        published = self.head()
        self.assertEqual(prepare(self.root, "b"), "disabled")
        self.assertEqual(self.head(), published)
        self.assertEqual(self.baseline("b"), old)
        self.assertEqual(inventory(self.files("b")), {})
        set_enabled(self.root, "b", True)
        self.assert_complete("b", self.sync("b"), {"game.srm": b"new"})

    def test_killed_initial_pipeline_then_idempotent_recovery(self):
        for index, point in enumerate(("preflight", "archive_file", "stage_file", "after_cloud",
                                       "local_file", "before_baseline", "after_baseline",
                                       "after_complete")):
            with self.subTest(point=point):
                # 毎回、新しい端末で初回失敗を再現する。
                device = f"fresh{index}"
                register(self.root, device)
                self.put(device, "game.srm", b"initial")
                self.put(device, "second.srm", b"second")
                previous = self.head()["snapshot"]
                if point == "preflight":
                    process = self.paused(device, "prepare", point)
                    operation = next((self.device(device) / "transactions").iterdir()).name
                else:
                    operation = prepare(self.root, device)
                    process = self.paused(device, "apply", point)
                self.kill_worker(process)
                self.assertEqual(process.returncode, -signal.SIGKILL)
                if point not in {"after_baseline", "after_complete"}:
                    self.assertEqual(self.baseline(device)["generation"], 0)
                if point in {"preflight", "archive_file", "stage_file"}:
                    self.assertEqual(self.head(), {"snapshot": previous, "pending": None})
                    self.assertEqual((self.files(device) / "game.srm").read_bytes(), b"initial")
                else:
                    self.assertEqual(self.head()["pending"], operation)
                self.assertFalse(self.journal(device, operation)["finalized"])
                self.recover(device, operation)
                self.assert_complete(device, operation, {"game.srm": b"initial", "second.srm": b"second"})
                self.recover(device, operation)
                self.assertEqual(self.head()["snapshot"]["generation"], previous["generation"] + 1)

    def test_normal_kill_during_partial_local_publication(self):
        self.put("a", "game.srm", b"old")
        self.put("a", "second.srm", b"old second")
        self.sync("a")
        self.sync("b")
        old = self.baseline("b")
        self.put("a", "game.srm", b"new")
        self.put("a", "second.srm", b"new second")
        self.sync("a")
        operation = prepare(self.root, "b")
        process = self.paused("b", "apply", "local_file")
        self.kill_worker(process)
        self.assertEqual((self.files("b") / "game.srm").read_bytes(), b"new")
        self.assertEqual((self.files("b") / "second.srm").read_bytes(), b"old second")
        self.assertEqual(self.baseline("b"), old)
        self.assertEqual(self.archive("b", operation, b"old"), b"old")
        self.recover("b", operation)
        self.assert_complete("b", operation, {"game.srm": b"new", "second.srm": b"new second"})

    def test_capacity_failure_keeps_old_data_and_retries(self):
        for name, key in (("a", "archive_limit"), ("b", "stage_limit")):
            with self.subTest(key=key):
                self.put(name, "game.srm", b"data")
                operation = prepare(self.root, name)
                previous = self.head()
                previous_base = self.baseline(name)
                with self.assertRaisesRegex(SyncError, key.replace("limit", "full")):
                    advance(self.root, name, RCLONE, **{key: 1})
                self.assertEqual(self.head(), previous)
                self.assertEqual(self.baseline(name), previous_base)
                self.assertEqual((self.files(name) / "game.srm").read_bytes(), b"data")
                self.assertEqual(self.journal(name, operation)["error"], key.replace("limit", "full"))
                self.recover(name, operation)
                self.assert_complete(name, operation, {"game.srm": b"data"})

    def test_journal_corruption_or_loss_stops_before_writing(self):
        for name in ("a", "b", "c"):
            self.put(name, "game.srm", b"before")
            operation = prepare(self.root, name)
            journal = self.device(name) / "transactions" / operation / "journal"
            if name == "a":
                journal.write_bytes(journal.read_bytes().replace(b"planned", b"staged"))
            elif name == "b":
                journal.unlink()
            else:
                shutil.rmtree(journal.parent)
            self.assertEqual(read(self.device(name) / "pending"), operation)
            root_before = self.head()
            with self.assertRaisesRegex(SyncError, "record_|journal_missing"):
                advance(self.root, name, RCLONE, recover=True)
            with self.assertRaisesRegex(SyncError, "record_|journal_missing"):
                prepare(self.root, name)
            self.assertEqual(self.head(), root_before)
            self.assertEqual(self.baseline(name)["generation"], 0)
            self.assertEqual((self.files(name) / "game.srm").read_bytes(), b"before")

    def test_loss_of_archive_or_unexpected_local_write_blocks_completion(self):
        for name in ("a", "b"):
            with self.subTest(device=name):
                self.put(name, "game.srm", b"new")
                operation = prepare(self.root, name)
                process = self.paused(name, "apply", "after_cloud")
                self.kill_worker(process)
                old_base = self.baseline(name)
                if name == "a":
                    affected = self.device(name) / "transactions" / operation / "archive" / digest(b"new")
                else:
                    affected = self.files(name) / "game.srm"
                old_content = affected.read_bytes()
                affected.write_bytes(b"outside edit")
                with self.assertRaisesRegex(SyncError, "content_changed|local_changed"):
                    advance(self.root, name, RCLONE, recover=True)
                self.assertEqual(affected.read_bytes(), b"outside edit")
                self.assertEqual(self.baseline(name), old_base)
                self.assertEqual(self.head()["pending"], operation)
                self.assertNotEqual(self.journal(name, operation)["phase"], "complete")
                affected.write_bytes(old_content)
                self.recover(name, operation)

    def test_contended_publish_old_generation_rejected_then_replanned(self):
        self.put("a", "a.srm", b"A")
        self.put("b", "b.srm", b"B")
        first = prepare(self.root, "a")
        stale = prepare(self.root, "b")
        process = self.paused("a", "apply", "after_cloud")
        rejected = subprocess.run(self.command("b", "apply"), capture_output=True, text=True, timeout=5)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("busy", rejected.stderr)
        self.kill_worker(process)
        with self.assertRaisesRegex(SyncError, "cloud_recovery_required"):
            advance(self.root, "b", RCLONE)
        self.assertEqual(self.head()["pending"], first)
        self.recover("a", first)
        self.assertEqual(advance(self.root, "b", RCLONE, recover=True), "replan")
        self.assertEqual(self.journal("b", stale)["phase"], "stale")
        self.assertEqual(self.baseline("b")["generation"], 0)
        self.assertEqual((self.files("b") / "b.srm").read_bytes(), b"B")
        self.assert_complete("b", self.sync("b"), {"a.srm": b"A", "b.srm": b"B"})
        self.put("c", "c.srm", b"C")
        expected = {"a.srm": b"A", "b.srm": b"B", "c.srm": b"C"}
        self.assert_complete("c", self.sync("c"), expected)
        self.assert_complete("a", self.sync("a"), expected)

    def test_game_lock_unsettled_and_offline_survive_process_exit(self):
        process = self.paused("a", "game", "game")
        with self.assertRaisesRegex(SyncError, "busy"):
            prepare(self.root, "a")
        self.assertEqual(prepare(self.root, "a", online=False), "offline")
        self.assertEqual(run_with_deadline(self.root, "a", RCLONE, 0, online=False), "offline")
        self.kill_worker(process)
        with self.assertRaisesRegex(SyncError, "save_unsettled"):
            prepare(self.root, "a")
        self.assertEqual(read(self.device("a") / "game"), {"settled": False, "unsent": True})
        confirm_save(self.root, "a")
        self.assertEqual(read(self.device("a") / "game"), {"settled": True, "unsent": True})
        self.put("a", "game.srm", b"saved")
        self.assert_complete("a", self.sync("a"), {"game.srm": b"saved"})
        self.assertEqual(read(self.device("a") / "game"), {"settled": True, "unsent": False})

    def test_game_cannot_start_during_sync_or_after_timeout_needing_recovery(self):
        self.put("a", "game.srm", b"saved")
        operation = prepare(self.root, "a")
        worker = self.paused("a", "apply", "after_cloud")
        with self.assertRaisesRegex(SyncError, "busy"):
            with game_session(self.root, "a"):
                self.fail("同期中にゲームを起動しました")
        self.kill_worker(worker)
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            defer_before_publication(self.root, "a")
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            with game_session(self.root, "a"):
                self.fail("復旧待ちにゲームを起動しました")
        self.recover("a", operation)

        self.put("a", "game.srm", b"next")
        pending = prepare(self.root, "a")
        previous = self.head()
        self.assertEqual(run_with_deadline(self.root, "a", RCLONE, 2, pause="stage_file"), "timeout")
        record = self.journal("a", pending)
        self.assertTrue(record["started"])
        self.assertEqual(record["phase"], "archived")
        self.assertEqual(self.head(), previous)
        self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"next")
        self.assertEqual(self.baseline("a"), previous["snapshot"])
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            advance(self.root, "a", RCLONE)
        self.assertEqual(defer_before_publication(self.root, "a"), "deferred")
        self.assertEqual(self.journal("a", pending)["phase"], "deferred")
        self.assertEqual(self.head(), previous)
        with game_session(self.root, "a"):
            self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"next")
        confirm_save(self.root, "a")
        self.assert_complete("a", self.sync("a"), {"game.srm": b"next"})


    def test_supervisor_kills_the_transfer_child(self):
        self.put("a", "game.srm", b"save")
        operation = prepare(self.root, "a")
        launched = Path(self.temp.name) / "transfer-pid"
        helper = Path(self.temp.name) / "transfer"
        helper.write_text(
            f"#!{sys.executable}\n"
            "import os, time\nfrom pathlib import Path\n"
            f"Path({str(launched)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(60)\n", encoding="utf-8")
        helper.chmod(0o700)
        self.assertEqual(run_with_deadline(self.root, "a", helper, 2), "timeout")
        pid = int(launched.read_text())
        status = Path(f"/proc/{pid}/status")
        try:
            state = next(line for line in status.read_text().splitlines() if line.startswith("State:"))
            self.assertRegex(state, r"State:\s+Z\b")
        except FileNotFoundError:
            pass
        self.assertEqual(self.journal("a", operation)["phase"], "archived")
        self.assertEqual(self.head()["snapshot"]["generation"], 0)
        self.assertEqual(self.archive("a", operation, b"save"), b"save")
        self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"save")
        self.recover("a", operation)
        self.assert_complete("a", operation, {"game.srm": b"save"})

    def test_linked_entries_are_refused(self):
        external = Path(self.temp.name) / "outside"
        external.write_bytes(b"dummy")
        link = self.files("a") / "game.srm"
        link.symlink_to(external)
        os.link(external, self.files("b") / "game.srm")
        for name in ("a", "b"):
            with self.assertRaisesRegex(SyncError, "invalid_entry"):
                prepare(self.root, name)
            self.assertEqual(self.baseline(name)["generation"], 0)
            self.assertIsNone(read(self.device(name) / "pending"))
        self.assertEqual(self.head()["snapshot"]["files"], {})
        self.assertEqual(external.read_bytes(), b"dummy")

    def test_corrupt_shared_files_cannot_be_treated_as_authorized_deletion(self):
        self.put("a", "game.srm", b"original")
        operation = self.sync("a")
        shared = self.head()
        (cloud_files(self.cloud, shared["snapshot"]) / "game.srm").unlink()
        with self.assertRaisesRegex(SyncError, "cloud_integrity"):
            prepare(self.root, "a")
        self.assertEqual(self.head(), shared)
        self.assertEqual(self.baseline("a"), shared["snapshot"])
        self.assertIsNone(read(self.device("a") / "pending"))
        self.assertEqual(self.archive("a", operation, b"original"), b"original")
        self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"original")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", required=True, type=Path)
    args, remaining = parser.parse_known_args()
    RCLONE = args.rclone
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
