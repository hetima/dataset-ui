import dataclasses


@dataclasses.dataclass
class Irodori5Preset:
    """Irodori-TTS v5 推論セクションのオプション設定1件分。"""

    name: str = ""
    text: str = ""
    voice_caption: str = ""
    style_caption: str = ""
    lora_adapter: list[str] = dataclasses.field(default_factory=list)
    lora_scale: float = 1.0
    voices: list[str] = dataclasses.field(default_factory=list)
    cfg_scale_text: float = 3.0
    cfg_scale_speaker: float = 5.0
    cfg_scale_voice: float = 3.0
    cfg_scale_style: float = 5.0
    cfg_scale_tag: float = 5.0
    num_steps: int = 40
    response_format: str = "wav"

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Irodori5Preset":
        """未知キーを無視して復元。将来フィールドが追加されても旧 JSON を読める。"""
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})
