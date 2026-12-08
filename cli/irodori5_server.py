import sys
from pathlib import Path
import argparse
import os
import json

PROJECT_ROOT = Path(__file__).resolve().parents[1]
V5_LIB_DIR = PROJECT_ROOT / "lib" / "irodori5"
# irodori_tts / irodori_tts_server が v3 (lib/) と同名なので、lib/irodori5 だけをパスに通す
for p in (str(V5_LIB_DIR),):
    if p not in sys.path:
        sys.path.insert(0, p)

parser = argparse.ArgumentParser(description="Irodori-TTS v5 サーバ")
parser.add_argument("--model-path", default=None, help="モデルパス（models_dir/irodori5 以下のサブパスかファイルパス。省略時はconfig.jsonから自動解決）")
parser.add_argument("--host", default="127.0.0.1")
parser.add_argument("--port", type=int, default=7870, help="デフォルト:7870")
args = parser.parse_args()

model_sub_path = "Irodori-TTS-v5-Small"
voices_dir = "voices"

config_path = PROJECT_ROOT / "config.json"
try:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    models_dir = config.get("models_dir")
    if not models_dir:
        raise ValueError
    voices_dir = str(Path(models_dir) / "irodori5_voices")
    hf_token = config.get("hf_token")
    if hf_token:
        os.environ["HF_TOKEN"] = hf_token
except Exception:
    print("エラー: config.jsonの読み込みに失敗しました", file=sys.stderr)
    sys.exit(1)

model_path = args.model_path
if model_path is None:
    model_path = str(Path(models_dir) / "irodori5" / model_sub_path)
# ファイルパスが渡されなければ models_dir/irodori5 以下のサブパスとして解決する
# （"Irodori-TTS-v5-Small"、"Quantized/int8-weight-only" など）
if not Path(model_path).is_file():
    candidate = Path(models_dir) / "irodori5" / model_path
    if candidate.is_file():
        model_path = str(candidate)
    elif (candidate / "model.safetensors").is_file():
        model_path = str(candidate / "model.safetensors")
if not Path(model_path).is_file():
    print(f"エラー: モデルファイルが見つかりません: {model_path}", file=sys.stderr)
    sys.exit(1)

print(f"model:{model_path}")
print(f"voices:{voices_dir}")
os.environ["IRODORI_CHECKPOINT"] = model_path
os.environ["IRODORI_VOICES_DIR"] = voices_dir
# os.environ["IRODORI_PRELOAD"] = "1"

# 本家の __main__.py は irodori_openai_tts.app:app（本家パッケージ名）を指すため、
# ここから直接 uvicorn を起動して lib/irodori5 内の app を使う
import uvicorn

if __name__ == "__main__":
    uvicorn.run("irodori_tts_server.app:app", host=args.host, port=args.port)
