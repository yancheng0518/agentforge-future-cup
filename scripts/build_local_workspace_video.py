"""Build the 2026-12-02 local-workspace video from recorded UI stills and timed audio.

This builder makes no model calls. Supply the preserved media directory containing
video-plan.json, assets/, and audio/{manifest,captions}.json + narration.wav.
Requires Pillow and imageio-ffmpeg; use the isolated release media venv.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import wave
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps
import imageio_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
W, H, FPS = 1920, 1080, 24
FONT = Path("C:/Windows/Fonts/msyh.ttc")
BOLD = Path("C:/Windows/Fonts/msyhbd.ttc")
BG, PANEL, INK, MUTED, BLUE = "#101c2e", "#192941", "#f4f7fc", "#aebdd0", "#7cb8ff"


def digest(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def font(n, bold=False):
    return ImageFont.truetype(str(BOLD if bold else FONT), n)


def wrapped(text, f, width):
    result, line = [], ""
    for ch in text:
        if ch == "\n" or f.getlength(line + ch) > width:
            result.append(line)
            line = "" if ch == "\n" else ch
        else:
            line += ch
    if line:
        result.append(line)
    return result


def block(draw, xy, text, size, color=INK, width=440, spacing=14, bold=False):
    x, y = xy
    f = font(size, bold)
    for line in wrapped(text, f, width):
        draw.text((x, y), line, font=f, fill=color)
        y += size + spacing
    return y


def paste_asset(im, media, spec, box):
    asset = Image.open(media / "assets" / spec["asset"]).convert("RGB")
    if spec.get("crop"):
        asset = asset.crop(tuple(spec["crop"]))
    x, y, w, h = box
    tile = Image.new("RGB", (w, h), "#ffffff")
    scaled = ImageOps.contain(asset, (w, h), Image.Resampling.LANCZOS)
    tile.paste(scaled, ((w - scaled.width) // 2, (h - scaled.height) // 2))
    im.paste(tile, (x, y))


def scene_frame(media, scene, index, total, out):
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((56, 34), "AgentForge", fill=INK, font=font(35, True))
    d.text((300, 43), "本地工作区 · 2026.12.02", fill=MUTED, font=font(23))
    d.rounded_rectangle((1492, 31, 1864, 82), radius=24, fill="#25466a")
    d.text((1520, 40), "真实工单记录回看", fill="#d5e8ff", font=font(27))
    d.text((56, 112), scene["title"], fill=INK, font=font(49, True))
    d.text((56, 177), scene.get("subtitle", ""), fill=MUTED, font=font(24))
    box = (56, 228, 1288, 660)
    if scene.get("layout") == "two":
        for j, spec in enumerate(scene["images"]):
            paste_asset(im, media, spec, (56, 265 + j * 310, 1288, 286))
            d.text((64, 234 + j * 310), spec.get("label", ""), font=font(22), fill=BLUE)
    else:
        paste_asset(im, media, scene["images"][0], box)
    d.rounded_rectangle((1380, 228, 1864, 888), radius=18, fill=PANEL)
    y = block(d, (1412, 260), scene["kicker"], 27, BLUE, 420, 10, True)
    y += 26
    for item in scene["notes"]:
        d.rounded_rectangle((1414, y + 12, 1421, y + 19), 3, fill=BLUE)
        y = block(d, (1440, y), item, 28, INK, 380, 12) + 28
    block(d, (1412, 815), scene.get("aside_footer", ""), 20, MUTED, 420, 8)
    d.text((56, 908), scene["source"], fill=MUTED, font=font(21))
    d.line((56, 950, 1864, 950), fill="#35445a", width=2)
    d.text((56, 1010), f"{index:02d}/{total:02d}", fill=MUTED, font=font(22))
    d.text((1688, 1010), "记录回看", fill=MUTED, font=font(22))
    im.save(out)


def title_frame(media, final, out):
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((116, 145), "AgentForge", font=font(78, True), fill=INK)
    d.text((120, 265), "围绕真实目录工作的多智能体开发工作台", font=font(45), fill=BLUE)
    if final:
        block(d, (120, 405), "五个受控 Python / Node 工程\n完成应用后独立复验", 51, INK, 1650, 24, True)
        block(d, (120, 638), "其他语言可浏览分析；实际执行需匹配环境并另行验证。\n本机命令使用当前用户权限，必须明确许可。", 31, MUTED, 1650, 20)
    else:
        block(d, (120, 425), "关联目录 → 按需读取 → 实际分工\n真实测试 → 审查差异 → 确认应用", 48, INK, 1650, 26, True)
        d.text((120, 671), "真实工单记录回看 · UI 静态画面按章节编排", font=font(31), fill=MUTED)
    d.text((120, 925), "2026.12.02  /  本地工作区重构交付", font=font(27), fill=MUTED)
    im.save(out)


def stamp(sec, ass=False):
    units = round(sec * (100 if ass else 1000))
    h, units = divmod(units, 360000 if ass else 3600000)
    m, units = divmod(units, 6000 if ass else 60000)
    s, fraction = divmod(units, 100 if ass else 1000)
    return f"{h}:{m:02d}:{s:02d}.{fraction:02d}" if ass else f"{h:02d}:{m:02d}:{s:02d},{fraction:03d}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media-dir", type=Path, default=ROOT / ".agentforge/local-refactor-release-video")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "submission/local-workspace-20261201")
    args = parser.parse_args()
    media, output = args.media_dir.resolve(), args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    build = media / "build"
    build.mkdir(parents=True, exist_ok=True)
    plan = json.loads((media / "video-plan.json").read_text(encoding="utf-8"))
    audio = json.loads((media / "audio/manifest.json").read_text(encoding="utf-8"))
    cues = json.loads((media / "audio/captions.json").read_text(encoding="utf-8"))
    if isinstance(cues, dict):
        cues = cues["cues"]
    lead, tail = 3.0, 3.0
    with wave.open(str(media / "audio/narration.wav"), "rb") as src:
        params, pcm = src.getparams(), src.readframes(src.getnframes())
    silence = bytes(round(lead * params.framerate) * params.nchannels * params.sampwidth)
    with wave.open(str(build / "soundtrack.wav"), "wb") as dst:
        dst.setparams(params)
        dst.writeframes(silence + pcm + silence)
    title_frame(media, False, build / "00-title.png")
    title_frame(media, True, build / "09-end.png")
    timeline = [{"frame": "00-title.png", "start": 0, "duration": lead}]
    for i, (scene, seg) in enumerate(zip(plan["scenes"], audio["segments"]), 1):
        assert scene["id"] == seg["chapter"]
        frame = f"{i:02d}-{scene['id']}.png"
        scene_frame(media, scene, i, len(plan["scenes"]), build / frame)
        length = seg["duration"] + seg["pause_after"]
        if scene.get("alternate_image"):
            half = length / 2
            timeline.append({"frame": frame, "start": lead + seg["start"], "duration": half})
            alternate = dict(scene)
            alternate["images"] = [scene["alternate_image"]]
            alternate["subtitle"] = scene.get("alternate_subtitle", scene["subtitle"])
            alternate_frame = f"{i:02d}-{scene['id']}-b.png"
            scene_frame(media, alternate, i, len(plan["scenes"]), build / alternate_frame)
            timeline.append({"frame": alternate_frame, "start": lead + seg["start"] + half, "duration": length - half})
        else:
            timeline.append({"frame": frame, "start": lead + seg["start"], "duration": length})
    timeline.append({"frame": "09-end.png", "start": lead + audio["duration_including_pauses"], "duration": tail})
    duration = lead + audio["duration_including_pauses"] + tail
    srt, events = [], []
    for i, cue in enumerate(cues, 1):
        start, end, text = cue["start"] + lead, cue["end"] + lead, cue["text"]
        assert start < end <= duration
        srt.append(f"{i}\n{stamp(start)} --> {stamp(end)}\n{text}\n")
        safe = text.replace("{", "（").replace("}", "）")
        events.append(f"Dialogue: 0,{stamp(start, True)},{stamp(end, True)},Default,,0,0,0,,{safe}")
    (output / "介绍视频.srt").write_text("\n".join(srt), encoding="utf-8-sig")
    ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Microsoft YaHei,38,&H00FFFFFF,&H00FFFFFF,&H002E1C10,&H002E1C10,0,0,0,0,100,100,0,0,1,1,0,2,180,180,43,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""" + "\n".join(events) + "\n"
    (build / "captions.ass").write_text(ass, encoding="utf-8-sig")
    listing = []
    for shot in timeline:
        listing += [f"file '{shot['frame']}'", f"duration {shot['duration']:.6f}"]
    listing += [f"file '{timeline[-1]['frame']}'"]
    (build / "frames.ffconcat").write_text("\n".join(listing), encoding="utf-8")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    movie = output / "介绍视频.mp4"
    cmd = [ffmpeg, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", "frames.ffconcat", "-i", "soundtrack.wav", "-vf", "fps=24,ass=captions.ass", "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-af", "apad", "-t", str(math.ceil(duration * FPS) / FPS), "-movflags", "+faststart", str(movie)]
    result = subprocess.run(cmd, cwd=build, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (build / "encode.log").write_text(result.stderr, encoding="utf-8")
    result.check_returncode()
    receipt = {"schema": "agentforge.local-video-build.v1", "date": "2026-12-02", "duration_target": duration, "duration_24fps": math.ceil(duration * FPS) / FPS, "size": [W, H], "fps": FPS, "subtitle_cues": len(cues), "narration_voice": audio["voice"], "tts_public_text_only": True, "ui_presentation": "recorded UI stills explicitly labeled as record review; no simulated live actions", "timeline": timeline, "video": str(movie.relative_to(ROOT)), "video_sha256": digest(movie), "subtitle_sha256": digest(output / "介绍视频.srt"), "plan_sha256": digest(media / "video-plan.json"), "assets": {p.name: digest(p) for p in sorted((media / "assets").glob("*.png"))}, "source_audio_sha256": digest(media / "audio/narration.wav"), "encode_command": cmd, "builder_sha256": digest(__file__)}
    (media / "build-receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: receipt[k] for k in ["video", "duration_24fps", "subtitle_cues", "video_sha256"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
