"""Irodori-TTS v5 学習ラッパー。本家 train.py に --auto-resume だけを足す。

本家の学習本体（lib/irodori5/irodori_tts/training/）は編集しない。
output_dir に周期チェックポイントがあれば最新のものを --resume に差し込み、
残りの引数をそのまま本家 train.py に渡す。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
V5_LIB_DIR = PROJECT_ROOT / "lib" / "irodori5"
# irodori_tts パッケージは lib/irodori5 以下にある（v3 と同名パッケージなので lib/ 直下ではない）
for p in (str(PROJECT_ROOT), str(V5_LIB_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from irodori_tts.training.checkpoints import list_periodic_checkpoints


def _latest_periodic_checkpoint(output_dir: str) -> Path | None:
    """output_dir 内の周期チェックポイントのうち最新のものを返す。無ければ None。"""
    checkpoints = list_periodic_checkpoints(Path(output_dir).expanduser())
    return checkpoints[0][1] if checkpoints else None


def main() -> None:
    argv = sys.argv[1:]
    if "--auto-resume" in argv:
        auto_idx = argv.index("--auto-resume")
        argv.pop(auto_idx)
        output_dir = None
        if "--output-dir" in argv:
            output_dir = argv[argv.index("--output-dir") + 1]
        if output_dir is None:
            print("エラー: --auto-resume には --output-dir が必要です", file=sys.stderr, flush=True)
            sys.exit(1)
        if "--resume" in argv:
            print("エラー: --auto-resume と --resume は併用できません", file=sys.stderr, flush=True)
            sys.exit(1)
        latest = _latest_periodic_checkpoint(output_dir)
        if latest is None:
            print("auto-resume: 周期チェックポイントが見つかりません。最初から学習を開始します", flush=True)
        else:
            print(f"auto-resume: {latest} から再開します", flush=True)
            argv[auto_idx:auto_idx] = ["--resume", str(latest)]

    from train import main as train_main

    sys.argv = ["train.py", *argv]
    train_main()


if __name__ == "__main__":
    main()
