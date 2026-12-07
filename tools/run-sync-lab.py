"""一時ファイルシステム上の強制停止・再起動試験用の子プロセス。"""
import argparse
import json
import os
from pathlib import Path
import signal

from cloud_sync import SyncError
from sync_lab import advance, device_path, inspect_handoff, journals, prepare
from sync_lab_actions import conflict_history, indexed
from sync_lab_game import game_session, game_status
from sync_lab_storage import lock, read, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("device")
    parser.add_argument("action", choices=("prepare", "apply", "recover", "game", "status", "conflicts", "history", "resolve", "restore", "handoff-inspect", "audit"))
    parser.add_argument("--rclone", type=Path)
    parser.add_argument("--pause")
    parser.add_argument("--transaction")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--conflict")
    parser.add_argument("--choice", choices=("local", "remote", "defer"))
    parser.add_argument("--origin")
    parser.add_argument("--name")
    parser.add_argument("--sha256")
    parser.add_argument("--confirm")
    args = parser.parse_args()

    def checkpoint(label):
        if label == args.pause:
            print(label, flush=True)
            os.kill(os.getpid(), signal.SIGSTOP)

    try:
        if args.action in {"prepare", "resolve", "restore"}:
            request = None
            if args.action == "resolve":
                require(args.conflict and args.choice, "conflict_and_choice_required")
                request = {"kind": "resolve", "id": args.conflict, "choice": args.choice}
            elif args.action == "restore":
                require(args.origin and args.name and args.sha256, "archive_selection_required")
                request = {"kind": "restore", "origin": args.origin, "name": args.name,
                           "sha256": args.sha256}
            result = prepare(args.root, args.device, checkpoint=checkpoint, online=not args.offline,
                             request=request, confirm=args.confirm)
        elif args.action == "audit":
            device = device_path(args.root, args.device)
            with lock(device / "gate"):
                pending, _ = journals(device)
                result = {"pending": pending.name if pending else None}
        elif args.action == "handoff-inspect":
            result = "offline" if args.offline else inspect_handoff(args.root, details=True)
        elif args.action == "status":
            result = game_status(args.root, args.device, online=not args.offline, verify=args.verify)
        elif args.action in {"conflicts", "history"}:
            device = device_path(args.root, args.device)
            with lock(device / "gate"):
                result = (conflict_history(device) if args.action == "history"
                          else list(indexed(device)["conflicts"].values()))
                if args.action == "conflicts":
                    pending = read(device / "pending")
                    intent = read(device / "start")
                    record = intent["record"] if intent else (
                        read(device / "transactions" / pending / "journal") if pending else {})
                    action = record.get("action")
                    if action and action.get("conflict") and not any(
                        item["id"] == action["conflict"]["id"] for item in result
                    ):
                        result.append(action["conflict"])
                    for item in result:
                        active = action and action["request"].get("id") == item["id"]
                        item["state"] = "resolving" if active else "unresolved"
        elif args.action == "game":
            with game_session(args.root, args.device):
                checkpoint("game")
            result = "game_exited"
        else:
            if args.rclone is None:
                parser.error("--rclone が必要です")
            result = advance(args.root, args.device, args.rclone, recover=args.action == "recover",
                             checkpoint=checkpoint, transaction_id=args.transaction, online=not args.offline)
        print(json.dumps(result, ensure_ascii=False) if isinstance(result, (list, dict)) else result)
    except (SyncError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
