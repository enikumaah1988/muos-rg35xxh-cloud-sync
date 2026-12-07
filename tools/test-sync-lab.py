"""架空セーブで永続同期、別プロセスによる強制終了、復旧を検証する。"""
import argparse
import json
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
from sync_lab import advance, check_snapshot, create_lab, defer_before_publication, inspect_handoff, object_path, prepare, register
from sync_lab_actions import conflict_history, indexed
from sync_lab_game import confirm_save, game_session, game_status, run_with_deadline, set_enabled
from sync_lab_storage import digest, inventory, read, save, write_tree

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

    def recover(self, name, operation, expected="ok"):
        result = subprocess.run(self.command(name, "recover", "--transaction", operation),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), expected)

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
        self.assertEqual(state["transaction"], operation if manifest != record["head"]["files"]
                         else record["head"]["transaction"])
        self.assertEqual(state["files"], manifest)
        self.assertEqual(self.head(), {"snapshot": state, "pending": None})
        self.assertEqual(inventory(self.files(name)), manifest)
        check_snapshot(self.cloud, state)
        for path, data in expected.items():
            self.assertEqual((self.files(name) / path).read_bytes(), data)
            self.assertEqual(object_path(self.cloud, digest(data)).read_bytes(), data)
        for before in record["plan"]["keep"].values():
            for entry in before.values():
                content = entry["sha256"]
                if entry["category"] != "official":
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
        external_snapshot = {"generation": current["generation"] + 1, "transaction": external, "files": {}}
        save(self.cloud / "generations" / external, external_snapshot)
        save(self.cloud / "head", {"pending": None, "snapshot": external_snapshot})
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
        restoration = self.sync("a")
        self.assert_complete("a", restoration, {"game.srm": b"old"})
        self.assertEqual(self.journal("a", restoration)["shared_bytes"], 0)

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
                self.put("a", "game.srm", b"remote")
                self.put("a", "download.srm", b"download")
                if index == 0:
                    self.sync("a")
                self.put(device, "game.srm", b"initial")
                unique = f"new{index}.srm"
                self.put(device, unique, b"second")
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
                expected = {"game.srm": b"remote", "download.srm": b"download",
                            **{f"new{i}.srm": b"second" for i in range(index + 1)}}
                self.assert_complete(device, operation, expected)
                self.recover(device, operation, "already_complete")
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
        self.put("c", "game.srm", b"prior")
        self.sync("c")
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
                self.assert_complete(name, operation, {"game.srm": b"prior"})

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
        self.put("c", "game.srm", b"old")
        self.sync("c")
        for name in ("a", "b"):
            with self.subTest(device=name):
                self.put(name, "game.srm", b"new")
                self.put(name, f"{name}.srm", b"publish")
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
        self.assertFalse((self.device("a") / "transactions" / operation / "archive").exists())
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
        object_path(self.cloud, digest(b"original")).unlink()
        with self.assertRaisesRegex(SyncError, "cloud_integrity"):
            prepare(self.root, "a")
        self.assertEqual(self.head(), shared)
        self.assertEqual(self.baseline("a"), shared["snapshot"])
        self.assertIsNone(read(self.device("a") / "pending"))
        self.assertEqual(self.journal("a", operation)["plan"]["keep"]["game.srm"]["local"]["category"], "official")
        self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"original")


    def test_start_interruptions_reconstruct_only_with_start_proof(self):
        for index, point in enumerate(("start_intent_writing", "start_intent_synced",
                                       "start_intent_replaced", "start_pending", "start_directory",
                                       "start_journal_writing", "start_journal_synced",
                                       "start_journal_replaced", "start_sealed")):
            with self.subTest(point=point):
                name = f"start{index}"
                register(self.root, name)
                self.put(name, f"{name}.srm", b"save")
                original = self.head()
                worker = self.paused(name, "prepare", point)
                self.kill_worker(worker)
                self.assertEqual(self.head(), original)
                self.assertEqual(self.baseline(name)["generation"], 0)
                self.assertEqual((self.files(name) / f"{name}.srm").read_bytes(), b"save")
                intent = read(self.device(name) / "start")
                if point in {"start_intent_writing", "start_intent_synced"}:
                    self.assertIsNone(intent)
                    self.assertIsNone(read(self.device(name) / "pending"))
                    operation = self.sync(name)
                else:
                    operation = intent["record"]["id"]
                    self.assertTrue(game_status(self.root, name)["recovery"])
                    self.recover(name, operation)
                self.assertEqual(self.journal(name, operation)["phase"], "complete")
                self.assertIsNone(read(self.device(name) / "start"))
                self.assertIsNone(read(self.device(name) / "pending"))

    def test_start_evidence_distinguishes_orphan_damage_and_edit(self):
        for name, point in (("a", "start_sealed"), ("b", "start_pending"), ("c", "start_pending")):
            self.put(name, f"{name}.srm", b"data")
            self.kill_worker(self.paused(name, "prepare", point))
        intent = read(self.device("a") / "start")
        operation = intent["record"]["id"]
        journal = self.device("a") / "transactions" / operation / "journal"
        save(self.device("a") / "pending", None)
        # 開始証明が一致する孤立ジャーナルだけ再接続する。
        self.recover("a", operation)
        self.assertEqual(self.journal("a", operation)["phase"], "complete")
        self.assertTrue(journal.exists())
        operation = read(self.device("b") / "pending")
        self.put("b", "b.srm", b"external edit")
        with self.assertRaisesRegex(SyncError, "start_local_changed"):
            advance(self.root, "b", RCLONE, recover=True)
        self.assertEqual(read(self.device("b") / "pending"), operation)
        self.assertEqual((self.files("b") / "b.srm").read_bytes(), b"external edit")
        # 別端末が進んだ世代を検証し、古い開始計画が公開されないことを確認する。
        previous = self.head()
        self.assertEqual(advance(self.root, "c", RCLONE, recover=True), "replan")
        self.assertEqual(self.head(), previous)
        self.assertEqual(self.baseline("c")["generation"], 0)
        self.assertEqual((self.files("c") / "c.srm").read_bytes(), b"data")
        self.assert_complete("c", self.sync("c"), {"a.srm": b"data", "c.srm": b"data"})

    def test_repeated_interruptions_and_release_boundaries(self):
        self.put("a", "game.srm", b"changed")
        operation = prepare(self.root, "a")
        for action, point in (("apply", "generation_object"), ("recover", "generation_manifest"),
                              ("recover", "after_shared_clear"), ("recover", "before_local_clear")):
            worker = self.paused("a", action, point)
            self.kill_worker(worker)
            self.assertEqual(read(self.device("a") / "pending"), operation)
            self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"changed")
            if point.startswith("generation"):
                self.assertEqual(self.head()["snapshot"]["generation"], 0)
                self.assertEqual(self.baseline("a")["generation"], 0)
            else:
                self.assertIsNone(self.head()["pending"])
                self.assertEqual(self.baseline("a")["transaction"], operation)
        self.recover("a", operation)
        self.assert_complete("a", operation, {"game.srm": b"changed"})
        self.assertEqual(self.head()["snapshot"]["generation"], 1)
        self.assertEqual(list((self.root / "staging").iterdir()), [])

    def test_lost_owner_records_never_trigger_takeover(self):
        self.put("a", "game.srm", b"save")
        operation = prepare(self.root, "a")
        self.kill_worker(self.paused("a", "apply", "after_cloud"))
        (self.device("a") / "transactions" / operation / "journal").unlink()
        held = self.head()
        self.assertEqual(inspect_handoff(self.root), {
            "operation": operation, "generation": 1, "status": "owner_recovery_required"})
        with self.assertRaisesRegex(SyncError, "record_unreadable"):
            advance(self.root, "a", RCLONE, recover=True)
        with self.assertRaisesRegex(SyncError, "cloud_recovery_required"):
            prepare(self.root, "b")
        self.assertEqual(self.head(), held)
        self.assertEqual(self.baseline("b")["generation"], 0)
        self.assertEqual(object_path(self.cloud, digest(b"save")).read_bytes(), b"save")

    def test_persistent_conflicts_block_game_and_noop_creates_nothing(self):
        self.put("a", "game.srm", b"remote")
        self.sync("a")
        self.put("b", "game.srm", b"new local")
        prior = self.head()
        operation = self.sync("b")
        self.assertEqual(self.head(), prior)
        self.assertEqual(self.archive("b", operation, b"new local"), b"new local")
        for _ in range(10):
            self.assertEqual(prepare(self.root, "b"), "noop")
        self.assertEqual(len(list((self.device("b") / "transactions").iterdir())), 1)
        self.assertEqual(len(list((self.cloud / "generations").iterdir())), 1)
        status = game_status(self.root, "b", online=False)
        self.assertTrue(status["offline"])
        self.assertTrue(status["shared_unconfirmed"])
        self.assertFalse(status["synced"])
        self.assertEqual(len(status["conflicts"]), 1)
        self.assertEqual(indexed(self.device("b"))["conflicts"][status["conflicts"][0]]["origin"], operation)
        result = subprocess.run(self.command("b", "game"), capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unresolved_conflict", result.stderr)
        self.assertEqual((self.files("b") / "game.srm").read_bytes(), b"remote")


    def action(self, name, request):
        options = {
            "resolve": ("--conflict", "--choice"),
            "restore": ("--origin", "--name", "--sha256"),
        }[request["kind"]]
        arguments = [item for option in options for item in (option, request[
            {"--conflict": "id"}.get(option, option[2:])
        ])]
        command = self.command(name, request["kind"], *arguments)
        preview = json.loads(subprocess.check_output(command, text=True, timeout=8))
        return subprocess.check_output([*command, "--confirm", preview["confirmation"]],
                                       text=True, timeout=8).strip()

    def make_conflicts(self, *names):
        for name in names:
            self.put("a", name, b"remote " + name.encode())
            self.put("b", name, b"local " + name.encode())
        self.sync("a")
        operation = self.sync("b")
        return operation, {item["name"]: key for key, item in indexed(self.device("b"))["conflicts"].items()}

    def test_initial_offline_and_checked_current_status(self):
        status = game_status(self.root, "a")
        self.assertTrue(status["initial_unsynced"])
        self.assertFalse(status["synced"])
        self.assertIsNone(status["last_success"])
        self.put("a", "game.srm", b"save")
        operation = self.sync("a")
        self.assertTrue(game_status(self.root, "a", verify=True)["synced"])
        offline = game_status(self.root, "a", online=False)
        self.assertTrue(offline["shared_unconfirmed"])
        self.assertFalse(offline["synced"])
        self.assertEqual(offline["last_success"]["id"], operation)
        self.put("a", "game.srm", b"edit")
        current = game_status(self.root, "a")
        self.assertTrue(current["local_changed"] and current["unsent"])
        self.assertFalse(current["content_verified"])

    def test_local_only_partial_recovery_with_two_other_writers(self):
        for name in ("game.srm", "second.srm"):
            self.put("b", name, b"old")
        initial = self.sync("b")
        download = prepare(self.root, "a")
        self.kill_worker(self.paused("a", "apply", "local_file"))
        self.assertEqual(self.head()["snapshot"]["transaction"], initial)
        self.assertIsNone(self.head()["pending"])
        self.put("b", "game.srm", b"middle")
        self.sync("b")
        self.kill_worker(self.paused("a", "recover", "before_local_clear"))
        self.assertEqual(self.baseline("a")["transaction"], initial)
        self.sync("c")
        self.put("c", "game.srm", b"new c")
        latest = self.sync("c")
        self.recover("a", download, "resync_required")
        self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"old")
        self.assertEqual(self.head()["snapshot"]["transaction"], latest)
        self.assertTrue(game_status(self.root, "a", verify=True)["resync_required"])
        self.assertFalse(game_status(self.root, "a", verify=True)["synced"])
        self.recover("a", download, "historical_complete")
        self.assertEqual(self.baseline("a")["transaction"], initial)
        self.assert_complete("a", self.sync("a"), {"game.srm": b"new c", "second.srm": b"old"})
        self.assertTrue(game_status(self.root, "a", verify=True)["synced"])

    def test_explicit_local_and_remote_choices_keep_history_and_allow_game(self):
        origin, ids = self.make_conflicts("one.srm", "two.srm")
        deferred = {"kind": "resolve", "id": ids["one.srm"], "choice": "defer"}
        self.assertEqual(self.action("b", deferred), "deferred")
        self.assertEqual(set(indexed(self.device("b"))["conflicts"]), set(ids.values()))
        for filename, choice in (("one.srm", "local"), ("two.srm", "remote")):
            request = {"kind": "resolve", "id": ids[filename], "choice": choice}
            operation = self.action("b", request)
            self.assertEqual(advance(self.root, "b", RCLONE), "ok")
            content = f"{choice} {filename}".encode()
            self.assertEqual((self.files("b") / filename).read_bytes(), content)
            self.assertEqual(self.archive("b", operation, f"remote {filename}".encode()),
                             f"remote {filename}".encode())
            self.assertEqual(self.archive("b", origin, f"local {filename}".encode()),
                             f"local {filename}".encode())
            history = {item["id"]: item for item in conflict_history(self.device("b"))}
            self.assertEqual(history[ids[filename]]["resolved_by"], operation)
            self.assertEqual(history[ids[filename]]["adopted"], choice)
            if filename == "one.srm":
                with self.assertRaisesRegex(SyncError, "unresolved_conflict"):
                    with game_session(self.root, "b"):
                        self.fail("別の未解決競合が残っています")
        with game_session(self.root, "b"):
            self.assertEqual((self.files("b") / "one.srm").read_bytes(), b"local one.srm")
        self.assertEqual(indexed(self.device("b"))["conflicts"], {})

    def test_resolution_requires_reconfirmation_and_survives_interruption(self):
        _, ids = self.make_conflicts("game.srm")
        request = {"kind": "resolve", "id": ids["game.srm"], "choice": "local"}
        preview = prepare(self.root, "b", request=request)
        self.put("a", "game.srm", b"new share")
        self.sync("a")
        with self.assertRaisesRegex(SyncError, "reconfirmation_required"):
            prepare(self.root, "b", request=request, confirm=preview["confirmation"])
        operation = self.action("b", request)
        self.kill_worker(self.paused("b", "apply", "after_cloud"))
        self.assertIn(ids["game.srm"], indexed(self.device("b"))["conflicts"])
        self.recover("b", operation)
        self.assert_complete("b", operation, {"game.srm": b"local game.srm"})
        self.assertEqual(self.archive("b", operation, b"new share"), b"new share")
        self.assertEqual(indexed(self.device("b"))["conflicts"], {})

    def test_resolution_confirmed_plan_can_go_stale_and_index_commit_recovers(self):
        _, ids = self.make_conflicts("game.srm")
        key = ids["game.srm"]
        request = {"kind": "resolve", "id": key, "choice": "local"}
        stale = self.action("b", request)
        self.put("a", "game.srm", b"next")
        self.sync("a")
        self.assertEqual(advance(self.root, "b", RCLONE), "reconfirmation_required")
        self.assertEqual(self.journal("b", stale)["phase"], "stale")
        self.assertIn(key, indexed(self.device("b"))["conflicts"])
        operation = self.action("b", request)
        self.kill_worker(self.paused("b", "apply", "before_local_clear"))
        result = subprocess.run(self.command("b", "conflicts"), capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(item["id"], item["state"]) for item in json.loads(result.stdout)],
                         [(key, "resolving")])
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            with game_session(self.root, "b"):
                self.fail("保留解除前に起動しました")
        self.recover("b", operation)
        self.assertEqual(indexed(self.device("b"))["conflicts"], {})
        self.assertEqual(len([item for item in conflict_history(self.device("b"))
                              if item["id"] == key and item["state"] == "resolved"]), 1)

    def test_restore_is_new_generation_and_archives_current_on_restart(self):
        self.put("a", "game.srm", b"old")
        self.sync("a")
        self.put("a", "game.srm", b"current")
        origin = self.sync("a")
        request = {"kind": "restore", "origin": origin, "name": "game.srm", "sha256": digest(b"old")}
        operation = self.action("a", request)
        self.kill_worker(self.paused("a", "apply", "after_cloud"))
        self.assertEqual((self.files("a") / "game.srm").read_bytes(), b"current")
        self.assertEqual(self.archive("a", operation, b"current"), b"current")
        self.recover("a", operation)
        self.assert_complete("a", operation, {"game.srm": b"old"})
        self.assertEqual(self.head()["snapshot"]["generation"], 3)

    def test_capacity_areas_stop_before_formal_writes(self):
        for area in ("local", "work", "shared", "evidence"):
            with self.subTest(area=area):
                self.put("a", "game.srm", area.encode())
                operation = prepare(self.root, "a")
                before = self.head()
                baseline = self.baseline("a")
                with self.assertRaisesRegex(SyncError, "capacity_" + area):
                    advance(self.root, "a", RCLONE, capacity_limits={area: 1})
                self.assertEqual(self.head(), before)
                self.assertEqual(self.baseline("a"), baseline)
                self.assertEqual((self.files("a") / "game.srm").read_bytes(), area.encode())
                self.assertFalse((self.root / "evidence" / operation).exists())
                self.recover("a", operation)
                self.assertTrue(self.journal("a", operation)["capacity"]["free_by_filesystem"])

    def test_independent_evidence_survives_owner_loss_and_detects_damage(self):
        self.put("a", "game.srm", b"old")
        self.sync("a")
        self.put("a", "game.srm", b"new")
        operation = prepare(self.root, "a")
        self.kill_worker(self.paused("a", "apply", "after_cloud"))
        shutil.rmtree(self.device("a"))
        held = self.head()
        self.assertEqual(inspect_handoff(self.root)["operation"], operation)
        folder = self.root / "evidence" / operation
        obj = folder / "objects" / digest(b"old")
        self.assertEqual(obj.read_bytes(), b"old")
        obj.write_bytes(b"corrupt")
        with self.assertRaisesRegex(SyncError, "content_changed"):
            inspect_handoff(self.root)
        obj.unlink()
        with self.assertRaises(FileNotFoundError):
            inspect_handoff(self.root)
        self.assertEqual(self.head(), held)
        self.assertEqual(self.baseline("b")["generation"], 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", required=True, type=Path)
    args, remaining = parser.parse_known_args()
    RCLONE = args.rclone
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
