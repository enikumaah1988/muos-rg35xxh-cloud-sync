"""正式アプリ境界の架空データ試験。"""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from cloud_app import CloudApp, Scope, demo_app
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
        self.assertEqual(app.job["result"], "ok")
        self.assertFalse(app.enabled(first))
        app.toggle(first)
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
        result = subprocess.run([output / "mux_launch.sh", output], capture_output=True, text=True)
        self.assertEqual(result.returncode, 69)
        self.assertIn("実機ランタイム未検証", result.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", type=Path, required=True)
    args, remaining = parser.parse_known_args()
    RCLONE = args.rclone.resolve(strict=True)
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
