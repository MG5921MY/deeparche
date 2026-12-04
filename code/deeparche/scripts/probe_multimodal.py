#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多模态输入探测（工具脚本）——OpenAI-compatible Chat Completions。

用途（scripts/ 官方工具）：
  探测各网关/直连对 **image / audio / video** 的真实接受度与理解度，
  供产品多模态路由、能力表与发行说明引用。

设计：
- **stdlib only**（零新依赖——与仓库脚本纪律一致）
- 自动定位仓库根 `.env`（键名见 PROVIDERS；**密钥不打印、不入库**）
- 自生成/复用真值样例（蓝圆 PNG · 双蜂鸣 WAV · 红→绿 MP4）——避免模型瞎猜
- 判定：HIT（命中真值）/ OK / AMBIGUOUS / REJECT / SKIP
- 结果 JSON 默认写 reports/（可用 --out 覆盖）

用法（在仓库任意位置）：
  python -m deeparche.scripts.probe_multimodal
  python code/deeparche/scripts/probe_multimodal.py --providers mimo
  python code/deeparche/scripts/probe_multimodal.py --models mimo-v2.6-flash --modalities image,audio

网关备注（实测 2026-09-27）：
- opencode_go：需 header `x-opencode-session`（env MY_SESSION_TOKEN）
- commandcode_gota：模型名带厂商前缀 `xiaomi/mimo-2.6-flash`；
  Provider API **schema 仅 text+image**（audio/video 拒绝——官方设计）
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import struct
import sys
import time
import urllib.error
import urllib.request
import wave
import zlib
from pathlib import Path

# scripts/ → code/deeparche → code → repo
_SCRIPT = Path(__file__).resolve()
_ROOT_CANDIDATES = [
    _SCRIPT.parents[3],  # <repo>/code/deeparche/scripts/x.py
    _SCRIPT.parents[2],
    Path.cwd(),
]


def find_root() -> Path:
    for p in _ROOT_CANDIDATES:
        if (p / ".env").is_file() or (p / "code" / "deeparche").is_dir():
            return p
    return Path.cwd()


ROOT = find_root()
ENV_PATH = ROOT / ".env"
# 落点**单源**（2026-10-13 收口）：此前 `.tmp/multimodal_probe/`（**在 room 之外**）
# ——铁律是"临时数据只落 `<repo>/.tmp/scratch/`"，故经统一管理器取目录。
sys.path.insert(0, str(ROOT / "code"))
from deeparche.scripts.scratch import scratch_dir                      # noqa: E402

OUT_DIR = scratch_dir("multimodal_probe")
ASSET_DIR = OUT_DIR / "assets"
RESULT_JSON = OUT_DIR / "last_result.json"

PROVIDERS = {
    "mimo": {
        "label": "MiMo (xiaomimimo)",
        "base_url": "https://api.xiaomimimo.com",
        "api_key_env": "MIMO_API_KEY",
        "models": ["mimo-v2.6-flash", "mimo-v2.5-pro"],
    },
    "opencode_go": {
        "label": "OpenCode Go (zen)",
        "base_url": "https://opencode.ai/zen/go/v1",
        "api_key_env": "OPENCODE_GO_API_KEY",
        "headers_env": {"x-opencode-session": "MY_SESSION_TOKEN"},
        "models": ["mimo-v2.6-flash", "deepseek-chat"],
    },
    "commandcode_gota": {
        "label": "CommandCode Gota",
        "base_url": "https://api.commandcode.ai/provider/v1/",
        "api_key_env": "COMMANDCODE_GOTA_API_KEY",
        "model_map": {
            "mimo-v2.6-flash": "xiaomi/mimo-v2.6-flash",
            "deepseek-chat": "deepseek/deepseek-chat",
        },
        "models": ["xiaomi/mimo-v2.6-flash"],
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "api_key_env": "DEEPSEEK_API_KEY",
        "models": ["deepseek-chat"],
    },
}

# 真值样例（gen_samples）：蓝圆白底 · 两声 880Hz · 红→绿
MODALITY_PROMPTS = {
    "text": "只回复两个字：收到",
    "image": "图中是什么颜色、什么形状？必须说出颜色和形状；看不到就说「看不到」。",
    "audio": "音频里有几声蜂鸣（滴）？说出次数和是否有人声；听不到就说「听不到」。",
    "video": "视频里的主色如何变化？必须说出颜色顺序；无法处理就说「无法处理视频」。",
}
TRUTH = {
    "image": ("蓝", "圆"),
    "audio": ("2", "两", "双", "second"),
    "video": ("红", "green", "绿"),
}


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def png_blue_circle(size: int = 96) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    cx = cy = size / 2.0
    r = size * 0.32
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                row += bytes([30, 90, 220])
            else:
                row += bytes([255, 255, 255])
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


def wav_two_beeps(rate: int = 16000) -> bytes:
    import io

    def tone(freq: float, ms: int, amp: int = 8000) -> bytes:
        n = int(rate * ms / 1000)
        return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / rate)))
                        for i in range(n))

    buf = io.BytesIO()
    frames = tone(880, 120) + b"\x00\x00" * int(rate * 0.08) + tone(880, 120)
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def mp4_red_then_green() -> bytes | None:
    import shutil
    import subprocess
    import tempfile

    ffmpeg = shutil.which("ffmpeg")
    out = ASSET_DIR / "sample.mp4"
    if out.is_file() and out.stat().st_size > 0:
        return out.read_bytes()
    if not ffmpeg:
        return None
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td) / "t.mp4"
            subprocess.run(
                [ffmpeg, "-y",
                 "-f", "lavfi", "-i", "color=c=red:s=128x128:d=0.4:r=10",
                 "-f", "lavfi", "-i", "color=c=green:s=128x128:d=0.4:r=10",
                 "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                 "-pix_fmt", "yuv420p", str(tmp)],
                check=True, capture_output=True, timeout=30)
            data = tmp.read_bytes()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return data
    except Exception:
        return None


def ensure_assets() -> dict[str, tuple[bytes, str, str]]:
    """已存在真值样例优先（不得覆盖 gen 后的文件）。"""
    ASSET_DIR.mkdir(parents=True, exist_ok=True)

    def load_or(path: Path, builder, mime: str):
        if path.is_file() and path.stat().st_size > 0:
            return (path.read_bytes(), mime, path.name)
        data = builder()
        if data:
            path.write_bytes(data)
        return (data, mime, path.name) if data else None

    assets: dict[str, tuple[bytes, str, str]] = {}
    img = load_or(ASSET_DIR / "sample.png", png_blue_circle, "image/png")
    if img:
        assets["image"] = img
    aud = load_or(ASSET_DIR / "sample.wav", wav_two_beeps, "audio/wav")
    if aud:
        assets["audio"] = aud
    vid = load_or(ASSET_DIR / "sample.mp4", mp4_red_then_green, "video/mp4")
    if vid:
        assets["video"] = vid
    return assets


def normalize_base_url(base_url: str) -> str:
    url = base_url.rstrip("/")
    if not url or url.endswith("/v1") or url.endswith("/provider") or url.endswith("/zen/go"):
        return url
    return url + "/v1"


def data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def build_content(modality: str, assets: dict):
    if modality == "text":
        return MODALITY_PROMPTS["text"]
    if modality not in assets:
        return None
    raw, mime, _ = assets[modality]
    url = data_url(raw, mime)
    if modality == "image":
        return [
            {"type": "text", "text": MODALITY_PROMPTS["image"]},
            {"type": "image_url", "image_url": {"url": url}},
        ]
    if modality == "audio":
        return [
            {"type": "text", "text": MODALITY_PROMPTS["audio"]},
            {"type": "input_audio", "input_audio": {"data": url, "format": "wav"}},
        ]
    if modality == "video":
        return [
            {"type": "text", "text": MODALITY_PROMPTS["video"]},
            {"type": "video_url", "video_url": {"url": url}, "fps": 1},
        ]
    return None


def chat_once(*, base_url: str, api_key: str, model: str, content,
              timeout: float, extra_headers: dict | None = None) -> dict:
    url = base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.0,
        "max_tokens": 64,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "DeepArche-MultimodalProbe/1.0",
    }
    if extra_headers:
        headers.update({k: v for k, v in extra_headers.items() if v})
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
        elapsed = time.time() - t0
        data = json.loads(raw.decode("utf-8", "replace"))
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        text = msg.get("content") or ""
        if isinstance(text, list):
            text = " ".join(str(x.get("text", x)) for x in text)
        rtext = msg.get("reasoning_content") or msg.get("reasoning") or ""
        if isinstance(rtext, list):
            rtext = " ".join(str(x) for x in rtext)
        return {
            "ok": True, "http": status, "elapsed": round(elapsed, 2),
            "text": (str(text).strip() or str(rtext).strip())[:240],
            "content": str(text).strip()[:240],
            "reasoning": str(rtext).strip()[:240],
            "model_used": data.get("model"),
            "usage": data.get("usage") or {},
        }
    except urllib.error.HTTPError as e:
        body_txt = ""
        try:
            body_txt = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        return {"ok": False, "http": e.code, "elapsed": round(time.time() - t0, 2),
                "error": body_txt or e.reason}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "http": 0, "elapsed": round(time.time() - t0, 2),
                "error": f"{type(e).__name__}: {e}"}


def verdict(modality: str, res: dict) -> str:
    if res.get("skipped"):
        return "SKIP"
    if not res.get("ok"):
        return "REJECT"
    text = res.get("text") or ""
    if modality == "text":
        return "OK" if text else "AMBIGUOUS"
    keys = TRUTH.get(modality) or ()
    hit = any(k in text for k in keys) if keys else False
    deny = ("看不到", "无法", "不能", "不支持", "not support", "cannot",
            "unable", "no audio", "no video", "no image", "听不到")
    if any(d in text.lower() for d in deny):
        return "AMBIGUOUS"
    return "HIT" if hit else "OK"


def main() -> int:
    ap = argparse.ArgumentParser(description="DeepArche 多模态输入探测")
    ap.add_argument("--providers",
                    default="mimo,opencode_go,commandcode_gota,deepseek")
    ap.add_argument("--models", default="", help="逗号分隔；空=各厂默认")
    ap.add_argument("--modalities", default="text,image,audio,video")
    ap.add_argument("--timeout", type=float, default=45.0)
    ap.add_argument("--out", default=str(RESULT_JSON), help="结果 JSON 路径")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    env = load_env(ENV_PATH)
    assets = ensure_assets()
    only_models = [m.strip() for m in args.models.split(",") if m.strip()]
    mods = [m.strip() for m in args.modalities.split(",") if m.strip()]
    prov_keys = [p.strip() for p in args.providers.split(",") if p.strip()]
    if prov_keys == ["all"]:
        prov_keys = list(PROVIDERS.keys())

    rows = []
    print(f"ROOT={ROOT}")
    print(f"ENV={'ok' if env else 'MISSING'} assets={sorted(assets)} mods={mods}")
    print("-" * 100)

    for pk in prov_keys:
        meta = PROVIDERS.get(pk)
        if not meta:
            print(f"[skip] unknown provider {pk}")
            continue
        base = normalize_base_url(meta["base_url"])
        key = env.get(meta["api_key_env"], "")
        if not key:
            print(f"[skip] {meta['label']}: missing {meta['api_key_env']}")
            continue
        extra = {}
        for hk, ev in (meta.get("headers_env") or {}).items():
            if env.get(ev):
                extra[hk] = env[ev]
        for model in (only_models or meta["models"]):
            for mod in mods:
                content = build_content(mod, assets)
                if content is None:
                    rows.append({"provider": pk, "model": model, "modality": mod,
                                 "verdict": "SKIP", "http": 0, "text": "无样例",
                                 "elapsed": 0})
                    print(f"{pk:16} {model:24} {mod:5}  SKIP (no asset)")
                    continue
                if args.dry_run:
                    rows.append({"provider": pk, "model": model, "modality": mod,
                                 "verdict": "DRY", "http": 0, "text": "", "elapsed": 0})
                    continue
                wire = (meta.get("model_map") or {}).get(model, model)
                res = chat_once(base_url=base, api_key=key, model=wire,
                                content=content, timeout=args.timeout,
                                extra_headers=extra)
                v = verdict(mod, res)
                rows.append({"provider": pk, "base_url": base, "model": model,
                             "wire_model": wire, "modality": mod, "verdict": v, **res})
                snippet = (res.get("text") or res.get("error") or "")[:60].replace("\n", " ")
                print(f"{pk:16} {model:24} {mod:5}  {v:9} http={res.get('http')} "
                      f"{res.get('elapsed')}s  {snippet}")

    print("\n" + "=" * 100)
    print("矩阵（HIT=命中真值 · OK · AMBIGUOUS · REJECT · SKIP）")
    for mod in mods:
        print(f"\n[{mod}]")
        for r in rows:
            if r.get("modality") != mod:
                continue
            print(f"  {r['provider']:16} {r['model']:24} -> {r.get('verdict')}"
                  f"  http={r.get('http')}  {(r.get('text') or r.get('error') or '')[:50]}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "root": str(ROOT),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "truth": {"image": "蓝色圆形", "audio": "两声880Hz蜂鸣", "video": "红→绿"},
        "rows": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())