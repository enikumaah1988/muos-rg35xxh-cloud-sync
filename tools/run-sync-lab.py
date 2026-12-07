"""一時ファイルシステム上の強制停止・再起動試験用の子プロセス。"""
import argparse
import os
from pathlib import Path
import signal

from cloud_sync import SyncError
from sync_lab import advance, prepare
from sync_lab_game import game_session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("device")
    parser.add_argument("action", choices=("prepare", "apply", "recover", "game"))
    parser.add_argument("--rclone", type=Path)
    parser.add_argument("--pause")
    parser.add_argument("--transaction")
    args = parser.parse_args()

    def checkpoint(label):
        if label == args.pause:
            print(label, flush=True)
            os.kill(os.getpid(), signal.SIGSTOP)

    try:
        if args.action == "prepare":
            result = prepare(args.root, args.device, checkpoint=checkpoint)
        elif args.action == "game":
            with game_session(args.root, args.device):
                checkpoint("game")
            result = "game_exited"
        else:
            if args.rclone is None:
                parser.error("--rclone が必要です")
            result = advance(args.root, args.device, args.rclone, recover=args.action == "recover",
                             checkpoint=checkpoint, transaction_id=args.transaction)
        print(result)
    except (SyncError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
