"""正式アプリ境界の架空データ試験。"""
import argparse
from dataclasses import replace
from unittest.mock import patch
import time
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from cloud_app import CloudApp, Scope, demo_app, reopen_app
from cloud_sync import SyncError
from sync_lab import advance, cloud_head, create_lab, prepare, register
from sync_lab_actions import conflict_history, indexed
from sync_lab_game import game_session, game_status
from sync_lab_storage import read, save, write_tree

RCLONE = None


class AppTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cs-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def lab(self):
        root = self.root / "test"
        create_lab(root)
        register(root, "a")
        return root, root / "devices" / "a"

    def test_guard_detects_lost_pending_and_orphan_without_history_scan(self):
        root, device = self.lab()
        write_tree(device / "files", "dummy.srm", b"test")
        operation = prepare(root, "a")
        save(device / "pending", None)
        with self.assertRaisesRegex(SyncError, "journal_missing"):
            with game_session(root, "a"):
                self.fail("孤立ジャーナルがある状態で起動しました")
        with self.assertRaisesRegex(SyncError, "journal_missing"):
            prepare(root, "a")
        save(device / "pending", operation)
        self.assertEqual(advance(root, "a", RCLONE), "ok")
        (device / "transactions" / ("f" * 32)).mkdir()
        with self.assertRaisesRegex(SyncError, "directory_changed"):
            with game_session(root, "a"):
                self.fail("履歴領域の不明な変更で起動しました")

    def test_guard_corruption_and_missing_record_block_game_and_prepare(self):
        root, device = self.lab()
        guard = device / "guard"
        for data in (b"broken", None):
            if data:
                guard.write_bytes(data)
            else:
                guard.unlink()
            self.assertTrue(game_status(root, "a", online=False)["recovery"])
            with self.assertRaisesRegex(SyncError, "record_unreadable"):
                with game_session(root, "a"):
                    self.fail("管理情報の異常で起動しました")
            with self.assertRaisesRegex(SyncError, "record_unreadable"):
                prepare(root, "a")

    def test_offline_never_enters_shared_operation(self):
        root, device = self.lab()
        write_tree(device / "files", "dummy.srm", b"local")
        operation = prepare(root, "a")
        head = (root / "cloud" / "head").read_bytes()
        journal = (device / "transactions" / operation / "journal").read_bytes()
        gate = root / "cloud" / "gate"
        gate.unlink()
        for recover in (False, True):
            self.assertEqual(advance(root, "a", RCLONE, recover=recover, online=False), "offline")
        self.assertEqual(prepare(root, "a", online=False, request={"kind": "restore"}), "offline")
        self.assertTrue(game_status(root, "a", online=False)["shared_unconfirmed"])
        self.assertEqual((root / "cloud" / "head").read_bytes(), head)
        self.assertEqual((device / "transactions" / operation / "journal").read_bytes(), journal)

    def test_profile_default_separation_compatibility_and_disabled_recovery(self):
        scopes = [
            Scope("snes", "core", "save", "game", "v1", "架空", True),
            Scope("snes", "core", "save", "game", "v2", "架空", True),
            Scope("snes", "core", "state", "game", "unknown", "架空"),
            Scope("snes", "core", "rom", "game", "rom-v1", "架空", True),
            Scope("ps2", "core", "rom", "game", "rom-v1", "架空", True),
        ]
        app = CloudApp(self.root, RCLONE, scopes)
        first, second, unknown, rom, unsupported = [scope.id for scope in scopes]
        self.assertFalse(any(row["enabled"] for row in app.state()["scopes"]))
        for denied in (unknown, unsupported):
            with self.assertRaisesRegex(SyncError, "compatibility_unverified"):
                app.toggle(denied)
        app.set_online(True)
        app.toggle(first)
        location = app.location(first)
        write_tree(location / "devices" / app.device / "files", "game.srm", b"only format one")
        prepare(location, app.device)
        app.toggle(first)
        with self.assertRaisesRegex(SyncError, "scope_disabled"):
            app.start(first, "sync")
        app.start(first, "recover")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "scope_disabled")
        self.assertEqual(cloud_head(location / "cloud")["snapshot"]["generation"], 0)
        self.assertFalse(app.enabled(first))
        app.toggle(first)
        app.start(first, "recover")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "ok")
        self.assertTrue(app.enabled(first))
        for key in (second, rom):
            self.assertEqual(cloud_head(app.location(key) / "cloud")["snapshot"]["files"], {})
        areas = app.storage(first)
        self.assertEqual(areas.keys(), {"management", "game", "staging", "archive", "shared", "evidence"})
        self.assertEqual(areas["management"].failure_domain, areas["evidence"].failure_domain)

    def test_mock_drive_list_auth_and_capacity_fail_closed(self):
        app = demo_app(self.root, RCLONE)
        key = next(iter(app.scopes))
        adapter = app.adapters[key]
        root = app.location(key)
        head = cloud_head(root / "cloud")
        listing = adapter.inspect(root / "cloud", head)
        self.assertEqual(listing["root_id"], adapter.root_id)
        self.assertTrue(listing["objects"][0]["object_id"].startswith(adapter.root_id))
        for name, error in (("duplicate", "drive_duplicate_name"), ("incomplete", "drive_list_incomplete")):
            adapter.fault = name
            with self.assertRaisesRegex(SyncError, error):
                prepare(root, app.device, transport=adapter)
        adapter.fault = None
        operation = prepare(root, app.device, transport=adapter)
        adapter.auth = "expired"
        with self.assertRaisesRegex(SyncError, "drive_auth_expired"):
            advance(root, app.device, RCLONE, transport=adapter)
        self.assertEqual(cloud_head(root / "cloud"), head)
        adapter.auth = "valid"
        self.assertEqual(advance(root, app.device, RCLONE, recover=True, transport=adapter), "ok")
        self.assertIsNotNone(operation)
        write_tree(root / "devices" / app.device / "files", "game.srm", b"more")
        prepare(root, app.device, transport=adapter)
        adapter.quota_available = 1
        with self.assertRaisesRegex(SyncError, r"drive_quota:\d+"):
            advance(root, app.device, RCLONE, transport=adapter)
        self.assertEqual(cloud_head(root / "cloud"), head)

    def test_mock_drive_disconnect_unknown_publication_and_old_generation(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        app = CloudApp(self.root, RCLONE, [scope])
        key, adapter = scope.id, app.adapters[scope.id]
        root = app.location(key)
        write_tree(root / "devices" / app.device / "files", "game.srm", b"new data")
        prepare(root, app.device, transport=adapter)
        adapter.fault = "disconnect"
        with self.assertRaisesRegex(SyncError, "drive_interrupted"):
            advance(root, app.device, RCLONE, transport=adapter)
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)
        self.assertEqual(len(list((root / "cloud" / "objects").iterdir())), 1)
        adapter.fault = "unknown"
        with self.assertRaisesRegex(SyncError, "drive_publication_unknown"):
            advance(root, app.device, RCLONE, recover=True, transport=adapter)
        head = cloud_head(root / "cloud")
        self.assertEqual(head["snapshot"]["generation"], 1)
        self.assertEqual(adapter.handoff()["operation"], head["pending"])
        adapter.fault = None
        self.assertEqual(advance(root, app.device, RCLONE, recover=True, transport=adapter), "ok")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"], head["snapshot"])
        with self.assertRaisesRegex(SyncError, "drive_generation_changed"):
            adapter.before_publish(root / "cloud", {"head": {"generation": 0}})
        owner = root / "devices" / app.device
        write_tree(owner / "files", "game.srm", b"owner's final version")
        prepare(root, app.device, transport=adapter)
        adapter.fault = "unknown"
        with self.assertRaisesRegex(SyncError, "drive_publication_unknown"):
            advance(root, app.device, RCLONE, transport=adapter)
        reservation = cloud_head(root / "cloud")
        (owner / "transactions" / reservation["pending"] / "journal").unlink()
        adapter.fault = None
        register(root, "observer")
        self.assertEqual(adapter.handoff()["operation"], reservation["pending"])
        with self.assertRaisesRegex(SyncError, "cloud_recovery_required"):
            prepare(root, "observer", transport=adapter)
        self.assertEqual(cloud_head(root / "cloud"), reservation)

    def test_app_refuses_double_start_and_conflict_metadata_is_historical(self):
        app = demo_app(self.root, RCLONE)
        key = next(iter(app.scopes))
        app.toggle(key)
        app.set_online(True)
        wait, entered = threading.Event(), threading.Event()
        adapter = app.adapters[key]
        inspect = adapter.inspect

        def pause(*args):
            entered.set()
            if not wait.wait(timeout=8):
                raise SyncError("test_timeout")
            return inspect(*args)
        adapter.inspect = pause
        app.start(key, "sync")
        try:
            self.assertTrue(entered.wait(6))
            with self.assertRaisesRegex(SyncError, "busy"):
                app.start(key, "sync")
        finally:
            wait.set()
            app.worker.join(timeout=15)
            adapter.inspect = inspect
        self.assertEqual(app.job["result"], "ok")
        device = app.location(key) / "devices" / app.device
        key_id = next(iter(indexed(device)["conflicts"]))
        item = app.conflict(key, key_id)
        self.assertEqual(item["game"], "dummy-game")
        self.assertEqual(item["version_details"]["remote"]["observed_device"], "dummy-peer")
        for value in item["version_details"].values():
            self.assertTrue(value["archive_verified"] and value["size"] > 0 and value["observed_at"])
        save(device / "scope", {"id": "changed", "core": "different"})
        previous = conflict_history(device)[0]
        self.assertEqual(previous["scope"]["core"], "snes9x")
        self.assertEqual(previous["scope"]["compatibility"], "dummy-format-v1")

    def test_package_candidate_is_safe_and_complete(self):
        tools = Path(__file__).parent
        output = self.root / "package"
        subprocess.run([sys.executable, tools / "prepare-cloud-package.py", output], check=True)
        self.assertTrue((output / "preview" / "index.html").is_file())
        self.assertTrue((output / "tools" / "run-cloud-app.py").is_file())
        self.assertTrue((output / "tools" / "sync_transfer.py").is_file())
        self.assertTrue((output / "docs" / "device-validation.md").is_file())
        self.assertIn("(docs/device-validation.md)", (output / "README.md").read_text())
        self.assertIn("(../README.md)", (output / "docs" / "cloud-sync-design.md").read_text())
        result = subprocess.run([output / "mux_launch.sh", output], capture_output=True, text=True)
        self.assertEqual(result.returncode, 69)
        self.assertIn("実機ランタイム未検証", result.stderr)


    def test_runtime_compatibility_and_saved_profile_are_rechecked(self):
        app = demo_app(self.root, RCLONE)
        key = next(iter(app.scopes))
        app.toggle(key)
        app.set_online(True)
        app.scopes[key] = replace(app.scopes[key], compatibility_verified=False)
        with self.assertRaisesRegex(SyncError, "compatibility_unverified"):
            app.start(key, "sync")
        app.scopes[key] = replace(app.scopes[key], compatibility_verified=True)
        profile = read(app.profile_path)
        for invalid in ([key, key], ["unknown"], {"not": "a list"}):
            save(app.profile_path, {**profile, "enabled": invalid})
            with self.assertRaisesRegex(SyncError, "profile_invalid"):
                app.start(key, "sync")
        save(app.profile_path, profile)

    def test_publication_rechecks_scope_but_recovery_uses_recorded_plan(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        app = CloudApp(self.root, RCLONE, [scope])
        key = scope.id
        root = app.location(key)
        app.toggle(key)
        app.set_online(True)
        write_tree(root / "devices" / app.device / "files", "game.srm", b"dummy")
        adapter = app.adapters[key]
        store_manifest = adapter.store_manifest

        def revoke(snapshot):
            store_manifest(snapshot)
            app.scopes[key] = replace(scope, compatibility_verified=False)

        adapter.store_manifest = revoke
        app.start(key, "sync")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "compatibility_unverified")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)
        self.assertTrue(game_status(root, app.device, online=False)["recovery"])
        device = root / "devices" / app.device
        operation = read(device / "pending")
        baseline = read(device / "baseline")
        held = (root / "evidence" / operation / "manifest").read_bytes()
        adapter.store_manifest = store_manifest
        app.start(key, "recover", transaction_id=operation)
        app.worker.join(timeout=15)
        # ジャーナルに計画があっても、未公開の処理には現在の承認が必要。
        self.assertEqual(app.job["result"], "compatibility_unverified")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)
        self.assertEqual(read(device / "pending"), operation)
        self.assertEqual(read(device / "baseline"), baseline)
        self.assertEqual((device / "files" / "game.srm").read_bytes(), b"dummy")
        self.assertEqual((root / "evidence" / operation / "manifest").read_bytes(), held)
        with self.assertRaisesRegex(SyncError, "approval_required"):
            advance(root, app.device, RCLONE, recover=True, transaction_id=operation)
        app.scopes[key] = scope
        app.start(key, "recover", transaction_id=operation)
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "ok")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["transaction"], operation)

    def test_unknown_publication_reconciles_without_republishing_after_revocation(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        app = CloudApp(self.root, RCLONE, [scope])
        key = scope.id
        root = app.location(key)
        app.toggle(key)
        app.set_online(True)
        write_tree(root / "devices" / app.device / "files", "game.srm", b"dummy")
        adapter = app.adapters[key]
        adapter.fault = "unknown"
        app.start(key, "sync")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "drive_publication_unknown")
        held = adapter.head()
        adapter.fault = None
        app.scopes[key] = replace(scope, compatibility_verified=False)
        with patch.object(adapter, "publish", side_effect=AssertionError("二重公開")) as publish:
            app.start(key, "recover", transaction_id=held["pending"])
            app.worker.join(timeout=15)
        publish.assert_not_called()
        self.assertEqual(app.job["result"], "ok")
        self.assertEqual(adapter.head()["snapshot"], held["snapshot"])
        self.assertIsNone(adapter.head()["pending"])

    def test_local_only_partial_restore_finishes_existing_application_after_revocation(self):
        app = demo_app(self.root, RCLONE)
        key = next(iter(app.scopes))
        scope = app.scopes[key]
        root = app.location(key)
        device = root / "devices" / app.device
        peer = root / "devices" / "dummy-peer"
        (device / "files" / "game.srm").unlink()
        write_tree(peer / "files", "extra.srm", b"another dummy")
        self.assertIsNotNone(prepare(root, "dummy-peer"))
        self.assertEqual(advance(root, "dummy-peer", RCLONE), "ok")
        app.toggle(key)
        app.set_online(True)
        authorization = lambda: app.authorize(key)
        operation = prepare(root, app.device, transport=app.adapters[key], authorize=authorization)

        def after_first_write(phase):
            if phase == "local_file":
                raise SyncError("interrupted")

        with self.assertRaisesRegex(SyncError, "interrupted"):
            advance(root, app.device, RCLONE, transport=app.adapters[key],
                    authorize=authorization, checkpoint=after_first_write)
        self.assertEqual(len(list((device / "files").iterdir())), 1)
        head = cloud_head(root / "cloud")
        app.scopes[key] = replace(scope, compatibility_verified=False)
        app.start(key, "recover", transaction_id=operation)
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "ok")
        self.assertEqual({p.name for p in (device / "files").iterdir()}, {"game.srm", "extra.srm"})
        self.assertEqual(cloud_head(root / "cloud"), head)

    def test_storage_adapter_cannot_report_capacity_for_different_destination(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        app = CloudApp(self.root, RCLONE, [scope])
        root = app.location(scope.id)
        write_tree(root / "devices" / app.device / "files", "game.srm", b"dummy")
        app.toggle(scope.id)
        app.set_online(True)
        storage = app.storages[scope.id]
        areas = storage.areas()
        first = areas["game"]
        storage.areas = lambda: {**areas, "game": replace(first, path=self.root)}
        app.start(scope.id, "sync")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "storage_layout_mismatch")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)
        storage.areas = lambda: {**areas, "game": replace(first, free_bytes=0)}
        app.start(scope.id, "recover")
        app.worker.join(timeout=15)
        self.assertTrue(app.job["result"].startswith("capacity_filesystem:"))
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)

    def test_engine_uses_shared_operations_and_checks_listing_matches_head(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        app = CloudApp(self.root, RCLONE, [scope])
        root, adapter = app.location(scope.id), app.adapters[scope.id]
        write_tree(root / "devices" / app.device / "files", "sample.srm", b"candidate")
        prepare(root, app.device, transport=adapter)
        names = ("head", "listing", "transfer", "store_manifest", "publish", "reconcile",
                 "verify_snapshot", "preserve", "evidence", "release")
        from contextlib import ExitStack
        with ExitStack() as stack:
            observed = {name: stack.enter_context(patch.object(adapter, name, wraps=getattr(adapter, name)))
                        for name in names}
            self.assertEqual(advance(root, app.device, RCLONE, transport=adapter), "ok")
            for name in names:
                self.assertTrue(observed[name].called, name)
        head = adapter.head()
        with patch.object(adapter, "listing", return_value={
            "complete": True, "generation": head["snapshot"]["generation"], "objects": []
        }), self.assertRaisesRegex(SyncError, "drive_list_mismatch"):
            prepare(root, app.device, transport=adapter)
        self.assertEqual(adapter.head(), head)

    def test_transfer_cancel_waits_for_child_and_keeps_recovery_material(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        pid_file = self.root / "pid"
        fake = self.root / "slow-rclone"
        fake.write_text(f"#!{sys.executable}\n"
                        "from pathlib import Path\nimport os, time, signal\n"
                        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                        "time.sleep(60)\n")
        fake.chmod(0o700)
        app = CloudApp(self.root, fake, [scope])
        root = app.location(scope.id)
        device = root / "devices" / app.device
        write_tree(device / "files", "dummy.srm", b"keep me")
        app.toggle(scope.id)
        app.set_online(True)
        app.start(scope.id, "sync")
        self.addCleanup(app.shutdown, 5)
        deadline = time.monotonic() + 8
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        pid = int(pid_file.read_text())
        self.assertEqual(app.request_stop(), "stop_requested")
        self.assertEqual(app.state()["job"]["stop_state"], "stop_requested")
        with self.assertRaisesRegex(SyncError, "busy"):
            app.start(scope.id, "sync")
        with self.assertRaises(SyncError):
            with game_session(root, app.device):
                self.fail("転送が停止する前に起動しました")
        self.assertTrue(app.shutdown(6))
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertTrue(app.job["transfer_stop_confirmed"])
        self.assertEqual(app.job["stop_state"], "recovery_wait")
        operation = read(device / "pending")
        self.assertTrue(operation)
        self.assertTrue((device / "transactions" / operation / "journal").is_file())
        self.assertEqual((device / "files" / "dummy.srm").read_bytes(), b"keep me")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)
        app.rclone = RCLONE
        app.start(scope.id, "recover")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "ok")


    def test_supervisor_reaps_escaped_descendant(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        child_pid = self.root / "child.pid"
        fake = self.root / "forking-rclone"
        child = ("from pathlib import Path; import os, signal, time; "
                 "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 f"Path({str(child_pid)!r}).write_text(str(os.getpid())); time.sleep(60)")
        fake.write_text(f"#!{sys.executable}\n"
                        "import subprocess, sys, signal, time\n"
                        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
                        "time.sleep(60)\n")
        fake.chmod(0o700)
        app = CloudApp(self.root, fake, [scope])
        self.addCleanup(app.shutdown, 6)
        app.toggle(scope.id)
        app.set_online(True)
        root = app.location(scope.id)
        device = root / "devices" / app.device
        write_tree(device / "files", "dummy.srm", b"keep")
        app.start(scope.id, "sync")
        deadline = time.monotonic() + 8
        while not child_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        pid = int(child_pid.read_text())
        self.assertEqual(app.request_stop(), "stop_requested")
        self.assertTrue(app.shutdown(6))
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertTrue(app.job["transfer_stop_confirmed"])
        self.assertIsNone(read(device / "transfer"))
        self.assertIsNotNone(read(device / "pending"))
        self.assertEqual((device / "files" / "dummy.srm").read_bytes(), b"keep")

    def test_supervisor_loss_keeps_fence_and_rejects_operations(self):
        scope = Scope("snes", "core", "save", "game", "v1", "架空", True)
        fake = self.root / "failed-supervision"
        fake.write_text(f"#!{sys.executable}\nimport os, signal\nos.kill(os.getppid(), signal.SIGKILL)\n")
        fake.chmod(0o700)
        app = CloudApp(self.root, fake, [scope])
        app.toggle(scope.id)
        app.set_online(True)
        root = app.location(scope.id)
        device = root / "devices" / app.device
        write_tree(device / "files", "dummy.srm", b"keep")
        app.start(scope.id, "sync")
        app.worker.join(timeout=12)
        self.assertEqual(app.job["result"], "transfer_unconfirmed")
        self.assertFalse(app.job["transfer_stop_confirmed"])
        self.assertEqual(read(device / "transfer"), read(device / "pending"))
        self.assertEqual(read(root / "cloud" / "transfer"), read(device / "pending"))
        register(root, "observer")
        with self.assertRaisesRegex(SyncError, "transfer_unconfirmed"):
            prepare(root, "observer")
        for mode in ("sync", "recover"):
            with self.assertRaisesRegex(SyncError, "transfer_unconfirmed"):
                app.start(scope.id, mode)
        with self.assertRaisesRegex(SyncError, "transfer_unconfirmed"):
            with game_session(root, app.device):
                self.fail("停止未確認でゲームを起動した")
        self.assertEqual(cloud_head(root / "cloud")["snapshot"]["generation"], 0)

    def test_reopen_rejects_foreign_and_missing_workspace_without_writes(self):
        app = demo_app(self.root, RCLONE, host_managed=True)
        key = next(iter(app.scopes))
        app.toggle(key)
        app.set_online(True)
        app.start(key, "sync")
        app.worker.join(timeout=15)
        self.assertEqual(app.job["result"], "ok")
        self.assertTrue(app.shutdown(5))
        digest_before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        for fields in ({"device": "other"}, {"group": "other"}):
            with self.assertRaisesRegex(SyncError, "invalid_host_workspace"):
                reopen_app(self.root, RCLONE, **fields)
        reopened = reopen_app(self.root, RCLONE)
        self.assertTrue(reopened.enabled(key))
        self.assertTrue(reopened.state()["scopes"][0]["conflicts"])
        self.assertEqual(digest_before, {path: path.read_bytes() for path in self.root.rglob("*")
                                         if path.is_file()})
        binding = app.location(key) / "mock-root"
        binding.unlink()
        with self.assertRaises(SyncError):
            reopen_app(self.root, RCLONE)
        self.assertFalse(binding.exists())
        self.assertEqual(len(list(self.root.glob("s-*"))), len(app.scopes))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", type=Path, required=True)
    args, remaining = parser.parse_known_args()
    RCLONE = args.rclone.resolve(strict=True)
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
