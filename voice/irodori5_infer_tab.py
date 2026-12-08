import asyncio
import re
import dataclasses
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
import httpx
from send2trash import send2trash
from mutagen.flac import FLAC
from mutagen.id3 import COMM, USLT
from mutagen.wave import WAVE
from nicegui import app, background_tasks, helpers, ui
from common.nicegui_audioplayer_alt import PlyrAltControl, plyr_alt, plyr_alt_control
from common.irodori5_preset import Irodori5Preset
from common.message_dialog import show_input_dialog
from common.setting import cnfg
from voice.voice_app_ctx import VoiceCtx

SERVER_URL = "http://127.0.0.1:7870"
KNOWN_MODELS = ["Irodori-TTS-v5-Small"]
IRODORI5_LORA_SUB_DIR = "irodori5_lora"
IRODORI5_VOICES_SUB_DIR = "irodori5_voices"
LORA_EXPLICIT_NONE = "__none__"
LORA_RELOAD = "__reload__"
VOICE_EXPLICIT_NONE = "__none__"
VOICE_RELOAD = "__reload__"
IRODORI5_RESULT_MEDIA_ROUTE = "/irodori5-result-media"
_IRODORI5_RESULT_MEDIA_ROUTES: set[str] = set()


@dataclasses.dataclass(frozen=True)
class InferJob:
    """Irodori-TTS v5 推論キューに積む設定一式。"""

    text: str
    voice_caption: str | None
    style_caption: str | None
    voice: str | None
    lora_adapter: str | None
    lora_scale: float
    cfg_scale_text: float
    cfg_scale_speaker: float
    cfg_scale_voice: float
    cfg_scale_style: float
    cfg_scale_tag: float
    num_steps: int
    response_format: str
    out_path: Path


def tab_irodori5_infer(ctx: VoiceCtx):
    queue: asyncio.Queue[InferJob] = asyncio.Queue()
    state = {"current": None, "worker_started": False}
    lora_select_holder = {"value": None}
    lora_scale_holder = {"value": None}
    lora_scale_value = {"value": 1.0}
    voice_caption_value = {"value": ""}
    style_caption_value = {"value": ""}
    voice_select_holder = {"value": None}
    voice_options = {"value": {VOICE_EXPLICIT_NONE: "なし（voiceなし）", VOICE_RELOAD: "メニューを更新"}}
    cfg_scale_values = {"text": 3.0, "speaker": 5.0, "voice": 3.0, "style": 5.0, "tag": 5.0}
    result_control = PlyrAltControl()
    result_list_holder: dict[str, ui.column | None] = {"value": None}

    def check_health() -> tuple[bool, str | None]:
        """サーバーの /health を叩いて (起動中か, runtime.checkpoint) を返す。"""
        try:
            res = httpx.get(f"{SERVER_URL}/health", timeout=2.0)
            if res.status_code != 200:
                return False, None
            data = res.json()
            if data.get("status") != "ok":
                return False, None
            # v5はロード後に runtime.checkpoint に入る（v3の model.checkpoint ではない）
            return True, data.get("runtime", {}).get("checkpoint")
        except Exception:
            return False, None

    def build_launch_command(model_name: str) -> str:
        """サーバー起動コマンドの文字列を組み立てる。"""
        cli = Path(__file__).parent.parent / "cli" / "irodori5_server.py"
        return f'{sys.executable} "{cli}" --model-path {model_name}'

    def copy_launch_command(model_name: str):
        cmd = build_launch_command(model_name)
        ui.run_javascript(f"navigator.clipboard.writeText({cmd!r})")
        ui.notify("コマンドをコピーしました")

    def list_server_voices() -> dict[str, str]:
        """Irodori-TTS v5 サーバーの voice 一覧を選択肢として返す。"""
        options = {VOICE_EXPLICIT_NONE: "なし（voiceなし）"}
        try:
            res = httpx.get(f"{SERVER_URL}/v1/audio/voices", timeout=3.0)
            res.raise_for_status()
            data = res.json()
            for item in data.get("data", []):
                voice_id = item.get("id")
                if isinstance(voice_id, str) and voice_id:
                    options[voice_id] = voice_id
        except Exception:
            pass
        options[VOICE_RELOAD] = "メニューを更新"
        return options

    def list_lora_adapters() -> dict[str, str]:
        """models_dir/irodori5_lora 内の LoRA アダプターを選択肢として返す。"""
        base = cnfg.models_dir / IRODORI5_LORA_SUB_DIR
        options = {LORA_EXPLICIT_NONE: "なし（LoRAなし）"}
        if base.exists():
            paths = sorted(
                metadata.parent
                for metadata in base.rglob("irodori_lora_metadata.json")
                if metadata.is_file()
            )
            for path in paths:
                options[str(path)] = path.relative_to(base).as_posix()
        options[LORA_RELOAD] = "再読み込み"
        return options

    def normalize_path_text(path: str | None) -> str:
        """比較用にパス文字列を正規化する。"""
        if not path:
            return ""
        try:
            return str(Path(path).expanduser().resolve()).casefold()
        except Exception:
            return str(path).replace("/", "\\").casefold()

    def lora_base_checkpoint(adapter_path: str | None) -> str | None:
        """LoRA metadata から作成元ベースモデルの checkpoint path を読む。"""
        if not adapter_path:
            return None
        metadata_path = Path(adapter_path) / "irodori_lora_metadata.json"
        if not metadata_path.is_file():
            return None
        try:
            data = json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        base_init = data.get("base_init")
        if not isinstance(base_init, dict):
            return None
        checkpoint_path = base_init.get("checkpoint_path")
        return checkpoint_path if isinstance(checkpoint_path, str) else None

    def is_lora_compatible(adapter_path: str | None) -> bool:
        """サーバーの起動中モデルと LoRA の作成元が違う場合は False を返す。"""
        base_checkpoint = lora_base_checkpoint(adapter_path)
        if not base_checkpoint:
            return True
        running, server_checkpoint = check_health()
        if not running or not server_checkpoint:
            return True
        return normalize_path_text(base_checkpoint) == normalize_path_text(server_checkpoint)

    def max_stem_index(parent: Path, base_stem: str) -> int:
        """親フォルダ内の base_stem / base_stem_NN の最大連番を返す（本体のみなら 0、無ければ -1）。"""
        if not parent.exists():
            return -1
        prefix = f"{base_stem}_"
        max_index = -1
        for p in parent.iterdir():
            if not p.is_file():
                continue
            if p.stem == base_stem:
                max_index = max(max_index, 0)
            elif p.stem.startswith(prefix) and p.stem[len(prefix):].isdigit():
                max_index = max(max_index, int(p.stem[len(prefix):]))
        return max_index

    def make_output_path(prefix: str, fmt: str, *, voice: str | None = None, lora: str | None = None, steps: int | None = None) -> Path:
        """日時展開済みプレフィクスから出力ファイルパスを作る。%voice %lora %step を置換する。"""
        lora_safe = "_".join(Path(lora).parts[-2:]) if lora else ""
        text = (prefix or "irodori5").strip() or "irodori5"
        text = text.replace("%voice", voice or "").replace("%lora", lora_safe).replace("%step", str(steps) if steps is not None else "")
        expanded = datetime.now().strftime(text.strip() or "irodori5")
        relative = Path(expanded)
        parent = cnfg.outputs_dir / relative.parent
        stem = re.sub(r'[:*?"<>|]', "_", relative.name) or "irodori5"
        return parent / f"{stem}.{fmt}"

    def unique_output_path(path: Path) -> Path:
        """保存直前の実ファイル状態を見て、既存の最大連番の次の番号を出力ファイルパスに使う。"""
        index = max_stem_index(path.parent, path.stem) + 1
        stem = path.stem if index == 0 else f"{path.stem}_{index:02d}"
        return path.with_name(f"{stem}{path.suffix}")

    def media_url_for_file(path: Path) -> str:
        """保存済み音声ファイルをブラウザから読める URL に変換する。"""
        resolved = path.resolve()
        parent = resolved.parent
        route_id = hashlib.sha1(str(parent).encode("utf-8")).hexdigest()[:10]
        route = f"{IRODORI5_RESULT_MEDIA_ROUTE}/{route_id}"
        if route not in _IRODORI5_RESULT_MEDIA_ROUTES:
            app.add_media_files(route, str(parent))
            _IRODORI5_RESULT_MEDIA_ROUTES.add(route)
        ts = int(path.stat().st_mtime * 1000) if path.exists() else int(datetime.now().timestamp() * 1000)
        return f"{route}/{quote(resolved.name)}?t={ts}"

    def format_result_params(job: InferJob, seed: str | None) -> str:
        """生成結果欄に表示する推論パラメータを短く整形する。"""
        params = (
            f"steps={job.num_steps}, "
            f"cfg_text={job.cfg_scale_text:g}, cfg_speaker={job.cfg_scale_speaker:g}, "
            f"cfg_voice={job.cfg_scale_voice:g}, cfg_style={job.cfg_scale_style:g}, cfg_tag={job.cfg_scale_tag:g}, "
            f"seed={seed or ''}"
        )
        if job.voice:
            params += f", voice={job.voice}"
        if job.voice_caption:
            params += ", voice_caption=有"
        if job.style_caption:
            params += ", style_caption=有"
        if job.lora_adapter:
            lora_path = Path(job.lora_adapter)
            lora = "/".join(lora_path.parts[-2:])
            params += f", lora={lora}, lora_scale={job.lora_scale:g}"
        return params

    def add_result_player(path: Path, job: InferJob, seed: str | None):
        """生成結果欄の先頭に PlyrAlt プレイヤーと推論情報を追加する。"""
        result_list = result_list_holder["value"]
        if result_list is None:
            return
        with ui.column() as section:
            section.classes("w-full gap-1 mb-3")
            with ui.row().classes("w-full items-center gap-2"):
                with ui.element("div").classes("flex-1 min-w-0"):
                    plyr_alt(
                        media_url_for_file(path),
                        path.name,
                        control=result_control,
                    )
                delete_btn = ui.button(icon="delete").props("flat square dense color=grey")

                def on_delete_click(btn=delete_btn, p=path, s=section):
                    if btn.text == "削除する":
                        send2trash(p)
                        s.delete()
                    else:
                        btn.text = "削除する"
                        btn.props("color=negative")

                delete_btn.on_click(on_delete_click)
            ui.label(f"入力: {job.text}").classes(
                "w-full text-xs text-grey-9"
            ).style("white-space: pre-wrap; overflow-wrap: anywhere;")
            ui.label(f"パラメータ: {format_result_params(job, seed)}").classes(
                "w-full text-xs text-grey-8"
            ).style("overflow-wrap: anywhere;")
        section.move(result_list, target_index=0)

    def enqueue_infer():
        """UI の現在値をジョブ化して推論キューに追加する。"""
        text = (text_input.value or "").strip()
        if not text:
            ui.notify("テキストを入力してください", type="warning")
            return

        try:
            num_steps = max(1, int(float(num_steps_input.value or 40)))
        except ValueError:
            ui.notify("ステップ数は数値で入力してください", type="warning")
            return

        fmt = format_select.value or "wav"
        if fmt not in ("wav", "flac"):
            ui.notify("フォーマットを選択してください", type="warning")
            return

        cnfg.voice.save()
        voice_caption = voice_caption_value["value"].strip() or None
        style_caption = style_caption_value["value"].strip() or None

        voice_select = voice_select_holder["value"]
        selected_voices: list[str] = voice_select.value if voice_select else []
        lora_select = lora_select_holder["value"]
        selected_loras: list[str] = lora_select.value if lora_select else []
        # 有効なLoRAだけ残す。EXPLICIT_NONEはNone（LoRAなし）に変換。空リストの場合はLoRAなし1件として扱う
        def _normalize_lora(v: str) -> str | None:
            return None if v == LORA_EXPLICIT_NONE else v
        valid_loras: list[str | None] = [_normalize_lora(v) for v in selected_loras if v not in (LORA_RELOAD,)]
        lora_list: list[str | None] = valid_loras if valid_loras else [None]
        # 有効なvoiceだけ残す。EXPLICIT_NONEはNone（voiceなし）に変換
        def _normalize_voice(v: str) -> str | None:
            return None if v == VOICE_EXPLICIT_NONE else v
        valid_voices: list[str | None] = [_normalize_voice(v) for v in selected_voices if v not in (VOICE_RELOAD,)]
        # voice_caption がある場合も voice なしで voice design になる
        voice_list: list[str | None] = valid_voices if valid_voices else [None]
        for lora in lora_list:
            if lora and not is_lora_compatible(lora):
                lora_path = Path(lora)
                lora_label = "/".join(lora_path.parts[-2:])
                ui.notify(
                    f"LoRA「{lora_label}」は起動中のベースモデルと違うモデルで作成されています。"
                    "対応するモデルでサーバーを起動し直してください。",
                    type="warning",
                )
                return
        # voice_caption と参照音声は併用できない（v5はどちらか一方）
        if voice_caption and len(voice_list) > 0 and voice_list != [None]:
            ui.notify(
                "voice_caption（話者指定）と参照音声は併用できません。どちらか一方を指定してください。",
                type="warning",
            )
            return
        # lora × voice の直積でジョブを積む
        jobs: list[InferJob] = []
        for lora in lora_list:
            for voice_val in voice_list:
                out_path = make_output_path(cnfg.voice.irodori5_tts_output_prefix, fmt, voice=voice_val, lora=lora, steps=num_steps)
                job_out_path = unique_output_path(out_path) if (len(lora_list) * len(voice_list)) > 1 else out_path
                jobs.append(InferJob(
                    text=text,
                    voice_caption=voice_caption,
                    style_caption=style_caption,
                    voice=voice_val,
                    lora_adapter=lora,
                    lora_scale=float(
                        lora_scale_holder["value"].value
                        if lora_scale_holder["value"] is not None
                        else 1.0
                    ),
                    cfg_scale_text=float(cfg_scale_values["text"]),
                    cfg_scale_speaker=float(cfg_scale_values["speaker"]),
                    cfg_scale_voice=float(cfg_scale_values["voice"]),
                    cfg_scale_style=float(cfg_scale_values["style"]),
                    cfg_scale_tag=float(cfg_scale_values["tag"]),
                    num_steps=num_steps,
                    response_format=fmt,
                    out_path=job_out_path,
                ))
        for job in jobs:
            queue.put_nowait(job)
        start_worker()
        queue_status.refresh()
        count = len(jobs)
        msg = f"推論キューに{count}件追加しました" if count > 1 else f"推論キューに追加しました: {jobs[0].out_path.name}"
        ui.notify(msg, position="bottom-right")

    def clear_queue():
        """待機中の推論ジョブだけをキューから削除する。"""
        count = 0
        while True:
            try:
                job = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            queue.task_done()
            count += 1
        queue_status.refresh()
        ui.notify(f"待機中の推論を {count} 件クリアしました", position="bottom-right")

    def build_payload(job: InferJob) -> dict:
        """Irodori-TTS v5 サーバーへ送る JSON payload を作る。"""
        irodori = {
            "num_steps": job.num_steps,
            "cfg_scale_text": job.cfg_scale_text,
            "cfg_scale_speaker": job.cfg_scale_speaker,
            "cfg_scale_voice": job.cfg_scale_voice,
            "cfg_scale_style": job.cfg_scale_style,
            "cfg_scale_tag": job.cfg_scale_tag,
        }
        if job.voice_caption:
            irodori["voice_caption"] = job.voice_caption
        if job.style_caption:
            irodori["style_caption"] = job.style_caption
        if job.lora_adapter:
            irodori["lora_adapter"] = job.lora_adapter
            irodori["lora_scale"] = job.lora_scale
        payload = {
            "model": "irodori-tts",
            "input": job.text,
            "response_format": job.response_format,
            "irodori": irodori,
        }
        if job.voice is not None:
            payload["voice"] = job.voice
        else:
            payload["irodori"]["no_ref"] = True
        return payload

    def save_audio_metadata(path: Path, job: InferJob, seed: str | None) -> None:
        """生成音声に入力テキストと推論パラメータを書き込む。"""
        description = (
            f"cfg_scale_text:{job.cfg_scale_text}, "
            f"cfg_scale_speaker:{job.cfg_scale_speaker}, "
            f"cfg_scale_voice:{job.cfg_scale_voice}, "
            f"cfg_scale_style:{job.cfg_scale_style}, "
            f"cfg_scale_tag:{job.cfg_scale_tag}, "
            f"seed:{seed or ''}"
        )
        if job.lora_adapter:
            lora_path = Path(job.lora_adapter)
            lora_label = "/".join(lora_path.parts[-2:])
            description += f" ,lora:{lora_label}, lora_scale:{job.lora_scale}"
        if job.response_format == "flac":
            audio = FLAC(path)
            audio["lyrics"] = job.text
            audio["description"] = description
            audio.save()
            return
        if job.response_format == "wav":
            audio = WAVE(path)
            if audio.tags is None:
                audio.add_tags()
            if audio.tags is not None:
                audio.tags.delall("USLT")
                audio.tags.delall("COMM")
                audio.tags.add(USLT(encoding=3, lang="jpn", desc="", text=job.text))
                audio.tags.add(COMM(encoding=3, lang="jpn", desc="", text=description))
                audio.save()

    async def worker():
        """推論キューを順番に処理し、返ってきた音声をファイルに保存する。"""
        while True:
            job = await queue.get()
            state["current"] = job
            queue_status.refresh()
            try:
                async with httpx.AsyncClient(timeout=600) as client:
                    res = await client.post(
                        f"{SERVER_URL}/v1/audio/speech",
                        json=build_payload(job),
                    )
                    try:
                        res.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        raise RuntimeError(res.text or str(exc)) from exc
                out_path = unique_output_path(job.out_path)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(res.content)
                seed = res.headers.get("X-Irodori-Seed")
                save_audio_metadata(out_path, job, seed)
                add_result_player(out_path, job, seed)
                ui.notify(f"推論結果を書き出しました: {out_path.name}", position="bottom-right")
            except Exception as exc:
                ui.notify(f"推論に失敗しました: {exc}", type="negative", position="bottom-right")
            finally:
                state["current"] = None
                queue.task_done()
                queue_status.refresh()

    def start_worker():
        """推論ワーカーを必要な時に一度だけ起動する。"""
        if state["worker_started"]:
            return
        state["worker_started"] = True
        background_tasks.create(
            helpers.await_with_context(worker(), ui.context.client),
            name="irodori5_infer_worker",
        )
    ui.markdown(
        f"**モデルデータパス** → `{cnfg.models_dir.as_posix()}/irodori5`<br>"
        f"**LoRAパス** → `{cnfg.models_dir.as_posix()}/irodori5_lora`<br>"
        f"**Voicesパス** → `{cnfg.models_dir.as_posix()}/irodori5_voices`<br>"
    )

    # ═══════════════════════════════════════════════════════════════════════════════
    # サーバーステータス
    # ═══════════════════════════════════════════════════════════════════════════════
    with ui.expansion("サーバーステータス", value=True).classes(
        "rounded-borders brdr overflow-hidden w-full"
    ).props('header-class="bg-grey-2 text-black"'):

        _health: tuple[bool, str | None] = (False, None)

        @ui.refreshable
        def status_card():
            running, model_id = _health
            with ui.column():
                with ui.row().classes("items-center gap-2"):
                    async def on_refresh_click():
                        nonlocal _health
                        loop = asyncio.get_event_loop()
                        _health = await loop.run_in_executor(None, check_health)
                        status_card.refresh()
                        if _health[0]:
                            loop2 = asyncio.get_event_loop()
                            voice_options["value"] = await loop2.run_in_executor(None, list_server_voices)
                            voice_select_view.refresh()
                    ui.button("ステータス更新", on_click=on_refresh_click)
                    if running:
                        ui.label("起動しています")
                        if model_id:
                            ui.label(f"model: {model_id}")
                    else:
                        ui.label("起動していません")
                ui.label(
                    "Irodori-TTS v5 サーバー起動方法：モデルを選択し、コマンドをコピーボタンを押して、クリップボードにコピーされたコマンドをターミナルで実行してください。"
                    "起動完了したら更新ボタンを押して確認してください。"
                ).classes("infotxt")
                with ui.row().classes("items-center gap-2"):
                    model_select = ui.select(
                        KNOWN_MODELS, value=KNOWN_MODELS[0], label="モデル"
                    ).props("outlined dense options-dense style='width: 280px;'")
                    ui.button(
                        "起動コマンドをコピー",
                        on_click=lambda: copy_launch_command(model_select.value),
                    )

        status_card()

        async def _initial_health_check():
            nonlocal _health
            loop = asyncio.get_event_loop()
            _health = await loop.run_in_executor(None, check_health)
            status_card.refresh()
        ui.timer(0, _initial_health_check, once=True)

    # ═══════════════════════════════════════════════════════════════════════════════
    # 推論
    # ═══════════════════════════════════════════════════════════════════════════════
    with ui.expansion("推論", value=True).classes(
        "rounded-borders brdr overflow-hidden w-full"
    ).props('header-class="bg-grey-2 text-black"'):
        ui.label("推論サーバーで生成処理を行い書き出しフォルダに保存します。サーバーが起動していることを確認してください。LoRAやVoiceを複数選択すると、それぞれのパラメータのキューを複数実行します。「なし」の項目を明示することで、不使用のキューを含ませることができます。ファイル名に %Y-%m-%d などの日付時刻フォーマットを入れると現在日時で置き換えられます。%voice %lora %step を入れると設定パラメータで置き換えられます。「/」を入れるとサブフォルダが作成されます。重複するファイル名は連番が付けられます。").classes("infotxt")
        ui.label("voice は上記 Voices パスに .wav や .flac や .speaker.safetensors ファイルを置くことで認識されます。参照音声を使う場合、長め（できれば30秒以上）のものが推奨されます。").classes("infotxt")
        ui.label("voice_caption（話者指定）と style_caption（話し方指定）はテキストで声をデザインします。voice_caption は参照音声と併用できません。テキスト内の [タグ] は話法や非言語音声の制御に使えます。").classes("infotxt")
        # ── プリセット ───────────────────────────────────────────
        delete_confirm_state: dict[str, bool] = {}

        def apply_preset(p: dict) -> None:
            preset = Irodori5Preset.from_dict(p)
            warnings: list[str] = []

            text_input.set_value(preset.text)
            voice_caption_value["value"] = preset.voice_caption
            style_caption_value["value"] = preset.style_caption
            caption_view.refresh()

            lora_sel = lora_select_holder["value"]
            if lora_sel is not None:
                available_lora = set(lora_sel.options.keys()) if isinstance(lora_sel.options, dict) else set(lora_sel.options)
                missing_lora = [v for v in preset.lora_adapter if v not in available_lora]
                valid_lora = [v for v in preset.lora_adapter if v in available_lora]
                lora_sel.set_value(valid_lora)
                if missing_lora:
                    warnings.append(f"LoRA: {', '.join(missing_lora)}")
            lora_scale_value["value"] = preset.lora_scale
            if lora_scale_holder["value"] is not None:
                lora_scale_holder["value"].set_value(preset.lora_scale)

            opts = voice_options["value"]
            available_voices = set(opts.keys()) if isinstance(opts, dict) else set(opts)
            missing_voices = [v for v in preset.voices if v not in available_voices]
            valid_voices = [v for v in preset.voices if v in available_voices]
            voice_select_view.refresh()
            if voice_select_holder["value"] is not None:
                voice_select_holder["value"].set_value(valid_voices)
            if missing_voices:
                warnings.append(f"voice: {', '.join(missing_voices)}")

            for key, default in (("text", 3.0), ("speaker", 5.0), ("voice", 3.0), ("style", 5.0), ("tag", 5.0)):
                slider = cfg_sliders.get(key)
                if slider is not None:
                    slider.set_value(getattr(preset, f"cfg_scale_{key}"))
                cfg_scale_values[key] = getattr(preset, f"cfg_scale_{key}")
            num_steps_input.set_value(preset.num_steps)
            format_select.set_value(preset.response_format)

            if warnings:
                ui.notify(f"プリセット「{preset.name}」を適用しました（見つからなかった項目: {' / '.join(warnings)}）", type="warning", timeout=6000)
            else:
                ui.notify(f"プリセット「{preset.name}」を適用しました")

        async def on_add_preset() -> None:
            name = await show_input_dialog("プリセット名を入力してください", placeholder="プリセット名")
            if not name or not name.strip():
                return
            name = name.strip()
            lora_sel = lora_select_holder["value"]
            voice_sel = voice_select_holder["value"]
            preset = Irodori5Preset(
                name=name,
                text=text_input.value or "",
                voice_caption=voice_caption_value["value"],
                style_caption=style_caption_value["value"],
                lora_adapter=list(lora_sel.value) if lora_sel else [],
                lora_scale=float(lora_scale_value["value"]),
                voices=list(voice_sel.value) if voice_sel else [],
                cfg_scale_text=float(cfg_scale_values["text"]),
                cfg_scale_speaker=float(cfg_scale_values["speaker"]),
                cfg_scale_voice=float(cfg_scale_values["voice"]),
                cfg_scale_style=float(cfg_scale_values["style"]),
                cfg_scale_tag=float(cfg_scale_values["tag"]),
                num_steps=int(float(num_steps_input.value or 40)),
                response_format=format_select.value or "wav",
            )
            cnfg.voice.add_irodori5_preset(preset)
            preset_menu_view.refresh()
            ui.notify(f"プリセット「{name}」を保存しました")

        @ui.refreshable
        def preset_menu_view() -> None:
            delete_confirm_state.clear()
            with ui.row().classes("items-center"):
                preset_btn = ui.button("プリセット", icon="tune").props("flat dense")
                with preset_btn, ui.menu():
                    presets: list[dict] = cnfg.voice.irodori5_presets
                    if not presets:
                        with ui.menu_item(auto_close=False):
                            ui.label("プリセットがありません").classes("text-grey-6 text-sm")
                    for p in presets:
                        pname: str = p.get("name", "")
                        with ui.menu_item(auto_close=False):
                            with ui.row().classes("items-center gap-2 w-full"):
                                ui.label(pname).classes("flex-1 cursor-pointer").on(
                                    "click", lambda _e, _p=p: apply_preset(_p)
                                )
                                trash_btn = ui.button(icon="delete").props(
                                    "flat dense size=sm color=grey"
                                )
                                def _on_trash(btn=trash_btn, name=pname):
                                    if delete_confirm_state.get(name):
                                        cnfg.voice.delete_irodori5_preset(name)
                                        preset_menu_view.refresh()
                                    else:
                                        delete_confirm_state[name] = True
                                        btn.set_text("削除する")
                                        btn.props("color=negative")
                                trash_btn.on_click(_on_trash)
                    ui.separator()
                    with ui.menu_item(on_click=on_add_preset, auto_close=True):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("add")
                            ui.label("プリセットを追加")

        with ui.row().classes("justify-end w-full"):
            preset_menu_view()
        # ────────────────────────────────────────────────────────

        text_input = ui.textarea(label="テキスト").props("outlined autogrow").classes("w-full")

        @ui.refreshable
        def caption_view():
            voice_caption_input = ui.textarea(
                label="voice_caption（話者指定：誰が話すか）",
                value=voice_caption_value["value"],
            ).props("outlined autogrow").classes("w-full")
            voice_caption_input.on_value_change(
                lambda e: voice_caption_value.__setitem__("value", e.value or "")
            )
            style_caption_input = ui.textarea(
                label="style_caption（話し方指定：どう話すか）",
                value=style_caption_value["value"],
            ).props("outlined autogrow").classes("w-full")
            style_caption_input.on_value_change(
                lambda e: style_caption_value.__setitem__("value", e.value or "")
            )

        caption_view()

        @ui.refreshable
        def lora_select_view():
            def on_lora_change(e):
                lora_select = lora_select_holder["value"]
                if lora_select is None:
                    return
                values: list = e.value if isinstance(e.value, list) else []
                if LORA_RELOAD in values:
                    lora_select.set_value([])
                    lora_select_view.refresh()

            with ui.row().classes("items-center gap-3 w-full no-wrap"):
                lora_select = ui.select(
                    options=list_lora_adapters(),
                    value=[],
                    label="LoRA選択",
                    multiple=True,
                ).props("outlined dense options-dense use-chips").classes("flex-grow")
                lora_select_holder["value"] = lora_select # type: ignore
                lora_select.on_value_change(on_lora_change)
                with ui.column().classes("gap-1"):
                    with ui.row().classes("items-center gap-1"):
                        ui.label("LoRA適用率").classes("text-xs")
                        ui.button(icon="restart_alt").props(
                            "flat dense round size=sm color=grey"
                        ).on_click(lambda: lora_scale_slider.set_value(1.0))
                    with ui.row().classes("items-center gap-2"):
                        lora_scale_slider = ui.slider(
                            min=0,
                            max=2,
                            step=0.05,
                            value=lora_scale_value["value"],
                        ).classes("w-48")
                        lora_scale_holder["value"] = lora_scale_slider # type: ignore
                        lora_scale_slider.on_value_change(
                            lambda e: lora_scale_value.__setitem__(
                                "value", float(e.value) # type: ignore
                            )
                        )
                        ui.label().bind_text_from(
                            lora_scale_slider,
                            "value",
                            lambda v: f"{float(v):.2g}",
                        ).classes("w-4")

        lora_select_view()

        @ui.refreshable
        def voice_select_view():
            async def on_voice_change(e):
                voice_select = voice_select_holder["value"]
                if voice_select is None:
                    return
                values: list = e.value if isinstance(e.value, list) else []
                if VOICE_RELOAD in values:
                    voice_select.set_value([])
                    loop = asyncio.get_event_loop()
                    voice_options["value"] = await loop.run_in_executor(None, list_server_voices)
                    voice_select_view.refresh()
                    return

            voice_select = ui.select(
                options=voice_options["value"],
                value=[],
                label="voice",
                multiple=True,
            ).props("outlined dense options-dense use-chips").classes("w-full")
            voice_select_holder["value"] = voice_select # type: ignore
            voice_select.on_value_change(on_voice_change)

        voice_select_view()

        async def _initial_voice_options_load():
            loop = asyncio.get_event_loop()
            voice_options["value"] = await loop.run_in_executor(None, list_server_voices)
            voice_select_view.refresh()
        ui.timer(0, _initial_voice_options_load, once=True)

        cfg_sliders: dict[str, ui.slider] = {}

        def cfg_slider_row(key: str, label: str, default: float) -> None:
            with ui.column().classes("gap-1"):
                with ui.row().classes("items-center gap-1"):
                    ui.label(label).classes("text-base")
                    ui.button(icon="restart_alt").props("flat dense round size=sm color=grey").on_click(
                        lambda k=key, d=default: cfg_sliders[k].set_value(d)
                    )
                with ui.row().classes("items-center gap-2"):
                    slider = ui.slider(
                        min=0, max=10, step=0.1, value=cfg_scale_values[key]
                    ).props("label").classes("w-56")
                    cfg_sliders[key] = slider
                    slider.on_value_change(
                        lambda e, k=key: cfg_scale_values.__setitem__(k, float(e.value))
                    )
                    ui.label().bind_text_from(slider, "value", lambda v: f"{v:.1f}")

        with ui.row().classes("items-start gap-4 w-full flex-wrap"):
            cfg_slider_row("text", "cfg_scale_text", 3.0)
            cfg_slider_row("speaker", "cfg_scale_speaker", 5.0)
            cfg_slider_row("voice", "cfg_scale_voice", 3.0)
            cfg_slider_row("style", "cfg_scale_style", 5.0)
            cfg_slider_row("tag", "cfg_scale_tag", 5.0)

        with ui.row().classes("items-center gap-4"):
            num_steps_input = ui.number(label="ステップ数", value=40, min=1, format="%d").props(
                "outlined dense style='width: 120px;'"
            )
            prefix_input = ui.input(
                label="ファイル名",
                value=cnfg.voice.irodori5_tts_output_prefix,
            ).props("outlined dense style='width: 320px;'")
            prefix_input.bind_value(cnfg.voice, "irodori5_tts_output_prefix")
            format_select = ui.select(
                options=["wav", "flac"],
                value="wav",
                label="フォーマット",
            ).props("outlined dense options-dense style='width: 140px;'")
            ui.button("推論", on_click=enqueue_infer)

        @ui.refreshable
        def queue_status():
            current = state["current"]
            with ui.column().classes("gap-1 w-full"):
                with ui.row().classes("items-center gap-4"):
                    ui.button("キューをクリア", on_click=clear_queue).props("dense").set_enabled(queue.qsize() > 0)
                    ui.label(f"待機中: {queue.qsize()} 件")
                    if current:
                        ui.label(f"処理中: {current.out_path.name}")
                    else:
                        ui.label("処理中: なし")

    # ═══════════════════════════════════════════════════════════════════════════════
    # 生成結果
    # ═══════════════════════════════════════════════════════════════════════════════
    with ui.expansion("生成結果", value=True).classes(
        "rounded-borders brdr overflow-hidden w-full"
    ).props('header-class="bg-grey-2 text-black"'):
        with ui.column().classes("w-full gap-2"):
            queue_status()
            plyr_alt_control(result_control)
            result_list_holder["value"] = ui.column().classes("w-full gap-2")
