# -*- coding: utf-8 -*-
"""视频字幕合成：把字幕按 ASS 样式硬烧进视频画面。

参考 VideoCaptioner 的「字幕合成」：
    - 只做硬字幕（libass 渲染），不封装软字幕轨
    - 字幕先解析成条目，再按样式重新生成 ASS，保证样式可控
    - 字号 / 描边 / 边距按视频高度相对 1080p 缩放
    - 默认样式取自 VideoCaptioner 的 ass-default 预设

与 VideoCaptioner 的一处有意差异：字体默认用 Windows 自带的
「Microsoft YaHei」，不额外打包 Noto Sans SC；需要时可手动填写字体名。

输出: {原名}_subtitled.mp4（或输出文件夹下的同名文件）。
"""

from __future__ import annotations

import html
import os
import re
import shutil
import tempfile
from typing import Dict, List, Optional, Tuple

from ..core.amf import build_encode_args
from ..core.ffmpeg import FFmpegRunner, build_faststart_args, build_progress_args
from ..core.models import CancelledError, TaskResult, ToolContext, ToolError
from ..core.paths import ensure_dir, human_size, remove_files, validate_path
from ..core.probe import get_audio_streams, get_duration, get_video_size
from ..core.textio import read_text
from .remove_srt import Cue, parse_clock_to_ms, parse_srt

DEFAULT_FONT = "Microsoft YaHei"

#: 三套 ASS 预设，数值来自 VideoCaptioner resource/subtitle_style/ass-*.json
#: 字号 / 描边 / 边距均为 1080p 基准值，实际使用时按视频高度缩放。
STYLE_PRESETS: Dict[str, Dict[str, object]] = {
    "default": {
        "label": "默认",
        "font_size": 40.0,
        "primary_color": "#ffffff",
        "outline_color": "#000000",
        "outline_width": 2.0,
        "bold": True,
        "spacing": 3.2,
        "margin_bottom": 30.0,
    },
    "anime": {
        "label": "动漫",
        "font_size": 46.0,
        "primary_color": "#fff5f3",
        "outline_color": "#f58709",
        "outline_width": 2.6,
        "bold": True,
        "spacing": 2.6,
        "margin_bottom": 20.0,
    },
    "vertical": {
        "label": "竖屏",
        "font_size": 34.0,
        "primary_color": "#65ff5a",
        "outline_color": "#000000",
        "outline_width": 2.0,
        "bold": True,
        "spacing": 4.0,
        "margin_bottom": 182.0,
    },
}

STYLE_CHOICES = [
    ("默认（白字黑边，参考 VideoCaptioner）", "default"),
    ("动漫（暖色描边）", "anime"),
    ("竖屏（底部高边距）", "vertical"),
]

#: 质量档位 -> (CRF / QP, libx264 preset)
QUALITY_PRESETS = {
    "high": (18, "slow"),
    "medium": (23, "medium"),
    "low": (28, "fast"),
}

QUALITY_CHOICES = [
    ("高（CRF/QP 18，较慢）", "high"),
    ("中（CRF/QP 23，推荐）", "medium"),
    ("低（CRF/QP 28，较快）", "low"),
]

ENCODER_CHOICES = [
    ("CPU 编码（libx264，兼容性最好）", "cpu"),
    ("AMD 显卡加速（h264_amf）", "amd"),
]

#: 可以直接流复制进 MP4 的音频编码
_MP4_AUDIO_CODECS = {"aac", "mp3", "mp2", "ac3", "eac3", "alac"}

_VTT_TIME_RE = re.compile(
    r"(\d{1,3}:\d{1,2}(?::\d{1,2})?[.,]\d{1,3})"
    r"\s*-->\s*"
    r"(\d{1,3}:\d{1,2}(?::\d{1,2})?[.,]\d{1,3})"
)
_TAG_RE = re.compile(r"<[^>]+>")
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")


# ----------------------------------------------------------------------
# 字幕解析
# ----------------------------------------------------------------------
def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _clean_cue_text(text: str) -> str:
    """去掉 HTML 标签并保留换行，空行由调用方过滤。"""
    text = html.unescape(_TAG_RE.sub("", text))
    return _normalize_newlines(text).strip()


def parse_vtt(content: str) -> List[Cue]:
    """解析 WebVTT：跳过头部 / NOTE / STYLE / REGION 块。"""
    content = _normalize_newlines(content).lstrip("\ufeff")
    cues: List[Cue] = []
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = block.strip("\n").split("\n")
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            continue
        first = lines[0].strip()
        if first.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue

        time_idx = -1
        match = None
        for i, line in enumerate(lines):
            match = _VTT_TIME_RE.search(line)
            if match:
                time_idx = i
                break
        if time_idx < 0 or match is None:
            continue

        try:
            start_ms = parse_clock_to_ms(match.group(1))
            end_ms = parse_clock_to_ms(match.group(2))
        except ValueError:
            continue
        if end_ms <= start_ms:
            continue

        text = _clean_cue_text("\n".join(lines[time_idx + 1:]))
        if text:
            cues.append(Cue(start_ms=start_ms, end_ms=end_ms, text=text))
    return cues


def parse_ass(content: str) -> List[Cue]:
    """解析 ASS/SSA 的 [Events] 段，只取时间轴与文本。"""
    content = _normalize_newlines(content).lstrip("\ufeff")
    cues: List[Cue] = []
    in_events = False
    fields = [
        "Layer", "Start", "End", "Style", "Name",
        "MarginL", "MarginR", "MarginV", "Effect", "Text",
    ]

    for raw_line in content.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue

        if line.lower().startswith("format:"):
            parsed = [f.strip() for f in line.split(":", 1)[1].split(",")]
            if "Start" in parsed and "End" in parsed and "Text" in parsed:
                fields = parsed
            continue
        if not line.lower().startswith("dialogue:"):
            continue

        maxsplit = max(len(fields) - 1, 1)
        parts = line.split(":", 1)[1].split(",", maxsplit)
        if len(parts) < len(fields):
            continue
        parts = [p.strip() for p in parts]
        try:
            start = fields.index("Start")
            end = fields.index("End")
            text_idx = fields.index("Text")
        except ValueError:
            continue
        try:
            start_ms = parse_clock_to_ms(parts[start])
            end_ms = parse_clock_to_ms(parts[end])
        except ValueError:
            continue
        if end_ms <= start_ms:
            continue

        text = ",".join(parts[text_idx:]) if text_idx < len(parts) - 1 else parts[text_idx]
        text = _ASS_OVERRIDE_RE.sub("", text)
        text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        text = _normalize_newlines(text).strip()
        if text:
            cues.append(Cue(start_ms=start_ms, end_ms=end_ms, text=text))
    return cues


def parse_subtitle_file(path: str) -> List[Cue]:
    """按扩展名解析字幕文件为字幕条目列表。"""
    ext = os.path.splitext(path)[1].lower()
    content = read_text(path)
    if ext == ".srt":
        cues = parse_srt(content)
        cleaned: List[Cue] = []
        for cue in cues:
            text = _clean_cue_text(cue.text)
            if text:
                cleaned.append(Cue(cue.start_ms, cue.end_ms, text))
        return cleaned
    if ext == ".vtt":
        return parse_vtt(content)
    if ext in (".ass", ".ssa"):
        return parse_ass(content)
    return []


# ----------------------------------------------------------------------
# ASS 生成
# ----------------------------------------------------------------------
def _ass_color(hex_color: str) -> str:
    """#RRGGBB -> ASS 的 &H00BBGGRR。"""
    h = hex_color.strip().lstrip("#")
    if len(h) != 6:
        h = "ffffff"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b}{g}{r}".upper()


def _ass_time(ms: int) -> str:
    """毫秒 -> ASS 时间 H:MM:SS.cc。"""
    cs = max(0, int(round(ms / 10.0)))
    hours, rem = divmod(cs, 360000)
    minutes, rem = divmod(rem, 6000)
    seconds, centis = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


def _escape_ass_text(text: str) -> str:
    text = _normalize_newlines(text)
    text = text.replace("{", "\\{").replace("}", "\\}")
    return text.replace("\n", "\\N")


def scale_style(preset: Dict[str, object], height: int) -> Dict[str, object]:
    """按视频高度相对 1080p 缩放样式数值。"""
    scale = max(height, 1) / 1080.0

    def _scaled(key: str) -> float:
        return round(float(preset[key]) * scale, 1)

    return {
        **preset,
        "font_size": _scaled("font_size"),
        "outline_width": _scaled("outline_width"),
        "spacing": _scaled("spacing"),
        "margin_bottom": _scaled("margin_bottom"),
    }


def build_ass(
    cues: List[Cue],
    width: int,
    height: int,
    style: Dict[str, object],
    font_name: str,
) -> str:
    """生成 ASS 文本（PlayRes 使用视频实际分辨率）。"""
    font = (font_name or "").strip() or DEFAULT_FONT
    bold = -1 if style.get("bold") else 0
    style_line = (
        "Style: Default,"
        f"{font},{style['font_size']},"
        f"{_ass_color(str(style['primary_color']))},&H000000FF,"
        f"{_ass_color(str(style['outline_color']))},&H80000000,"
        f"{bold},0,0,0,100,100,{style['spacing']},0,1,"
        f"{style['outline_width']},0,2,20,20,{style['margin_bottom']},1"
    )

    lines = [
        "[Script Info]",
        "Title: Video Process Subtitle",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        style_line,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text",
    ]

    for cue in cues:
        start_ms = max(0, int(cue.start_ms))
        end_ms = max(start_ms + 10, int(cue.end_ms))
        lines.append(
            f"Dialogue: 0,{_ass_time(start_ms)},{_ass_time(end_ms)},"
            f"Default,,0,0,0,,{_escape_ass_text(cue.text)}"
        )

    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------
# ffmpeg 合成
# ----------------------------------------------------------------------
def _escape_filter_path(path: str) -> str:
    """转义 ffmpeg 滤镜里的文件路径（Windows 盘符冒号 / 单引号）。"""
    p = os.path.abspath(path).replace("\\", "/")
    p = p.replace("'", "\\'")
    p = p.replace(":", "\\:")
    return p


def _build_audio_args(video_file: str) -> Tuple[List[str], List[str]]:
    """返回 (map 参数, 编码参数)。无音轨时都为空列表。"""
    streams = get_audio_streams(video_file)
    if not streams:
        return [], []
    codec = str(streams[0].get("codec_name") or "").lower()
    maps = ["-map", "0:a:0?"]
    if codec in _MP4_AUDIO_CODECS:
        return maps, ["-c:a", "copy"]
    return maps, ["-c:a", "aac", "-b:a", "192k"]


def _output_path(video_file: str, output_dir: str) -> str:
    out_dir = output_dir or (os.path.dirname(os.path.abspath(video_file)) or ".")
    ensure_dir(out_dir)
    stem = os.path.splitext(os.path.basename(video_file))[0]
    return os.path.join(out_dir, f"{stem}_subtitled.mp4")


def burn_video_subtitles(
    video_path: str,
    subtitle_path: str,
    style: str = "default",
    font_name: str = DEFAULT_FONT,
    quality: str = "medium",
    encoder: str = "cpu",
    output_dir: str = "",
    ctx: Optional[ToolContext] = None,
) -> TaskResult:
    """把字幕按 ASS 样式硬烧进视频。

    参数:
        video_path:    输入视频文件
        subtitle_path: 字幕文件（.srt / .vtt / .ass / .ssa）
        style:         样式预设 default / anime / vertical
        font_name:     ASS 字体名
        quality:       质量档位 high / medium / low
        encoder:       cpu（libx264）或 amd（h264_amf）
        output_dir:    输出目录，空表示视频同目录
    """
    ctx = ctx or ToolContext()

    ok, video_file, err = validate_path(video_path, kind="file")
    if not ok:
        return TaskResult(success=False, message=err)
    if not os.path.isfile(video_file):
        return TaskResult(success=False, message=f"视频文件不存在: {video_file}")

    ok, subtitle_file, err = validate_path(subtitle_path, kind="file")
    if not ok:
        return TaskResult(success=False, message=err)
    if not os.path.isfile(subtitle_file):
        return TaskResult(success=False, message=f"字幕文件不存在: {subtitle_file}")
    if os.path.splitext(subtitle_file)[1].lower() not in (".srt", ".vtt", ".ass", ".ssa"):
        return TaskResult(
            success=False,
            message="字幕仅支持 .srt / .vtt / .ass / .ssa 格式",
        )

    if style not in STYLE_PRESETS:
        return TaskResult(
            success=False,
            message=f"无效的样式预设 '{style}'，可选: {' / '.join(STYLE_PRESETS)}",
        )
    if quality not in QUALITY_PRESETS:
        return TaskResult(
            success=False,
            message=f"无效的质量档位 '{quality}'，可选: {' / '.join(QUALITY_PRESETS)}",
        )
    if encoder not in ("cpu", "amd"):
        return TaskResult(success=False, message=f"无效的编码方式 '{encoder}'")

    size = get_video_size(video_file)
    if size is None:
        return TaskResult(
            success=False,
            message=f"无法获取视频分辨率: {os.path.basename(video_file)}",
        )
    width, height = size

    ctx.log(f"视频: {os.path.basename(video_file)} ({width}x{height})")
    ctx.log(f"字幕: {os.path.basename(subtitle_file)}")

    try:
        cues = parse_subtitle_file(subtitle_file)
    except (OSError, UnicodeDecodeError) as exc:
        return TaskResult(success=False, message=f"读取字幕失败: {exc}")
    if not cues:
        return TaskResult(
            success=False,
            message=f"字幕文件中没有有效的字幕条目: {os.path.basename(subtitle_file)}",
        )

    preset = STYLE_PRESETS[style]
    scaled = scale_style(preset, height)
    ctx.log(
        f"样式: {preset['label']} | 字体: {font_name or DEFAULT_FONT} | "
        f"字号: {scaled['font_size']} | 字幕条数: {len(cues)}"
    )

    out_file = _output_path(video_file, output_dir)
    crf, cpu_preset = QUALITY_PRESETS[quality]

    temp_dir = tempfile.mkdtemp(prefix="vp_sub_")
    ass_file = os.path.join(temp_dir, "sub.ass")
    try:
        with open(ass_file, "w", encoding="utf-8") as fh:
            fh.write(build_ass(cues, width, height, scaled, font_name))

        audio_maps, audio_args = _build_audio_args(video_file)
        cmd = [
            "ffmpeg", "-y", "-i", video_file,
            "-vf", f"ass='{_escape_filter_path(ass_file)}'",
            "-map", "0:v:0", *audio_maps,
        ]

        if encoder == "amd":
            try:
                v_args = build_encode_args(
                    ctx, video_file, quality="balanced", usage="transcoding",
                    cqp=True, qp=crf, encoder="h264_amf",
                )
            except RuntimeError as exc:
                return TaskResult(success=False, message=str(exc))
            v_args += ["-pix_fmt", "yuv420p"]
            ctx.log(f"编码: AMD h264_amf | QP={crf}")
        else:
            v_args = [
                "-c:v", "libx264", "-crf", str(crf), "-preset", cpu_preset,
                "-pix_fmt", "yuv420p",
            ]
            ctx.log(f"编码: CPU libx264 | CRF={crf} | preset={cpu_preset}")

        if audio_args == ["-c:a", "copy"]:
            ctx.log("音频: 流复制")
        elif audio_args:
            ctx.log("音频: 源编码不适合 MP4，转 AAC 192k")
        else:
            ctx.log("音频: 无音轨")

        cmd += [
            *v_args, *audio_args,
            *build_progress_args(),
            *build_faststart_args(out_file),
            out_file,
        ]

        runner = FFmpegRunner(ctx)
        ctx.log(f"输出: {out_file}")
        try:
            runner.run(cmd, duration=get_duration(video_file), description="  合成中...")
        except CancelledError:
            remove_files([out_file])
            raise
        except ToolError as exc:
            remove_files([out_file])
            ctx.error(f"合成失败: {exc}")
            return TaskResult(success=False, message=f"字幕合成失败: {exc}")

        if not os.path.exists(out_file):
            ctx.error("合成失败：未生成输出文件")
            return TaskResult(success=False, message="字幕合成失败：未生成输出文件")

        ctx.success(f"完成: {out_file} ({human_size(os.path.getsize(out_file))})")
        return TaskResult(
            success=True,
            message="字幕合成完成",
            outputs=[out_file],
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
