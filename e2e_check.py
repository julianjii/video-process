# -*- coding: utf-8 -*-
"""端到端冒烟验证脚本：对每个工具跑一次真实 ffmpeg 调用。

用法: python e2e_check.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from video_process.core.models import LogLevel, Settings, ToolContext
from video_process.core.probe import get_duration, check_amf_support

WORK = os.path.join(tempfile.gettempdir(), "vp-e2e")
PASS, FAIL = [], []


def mkctx(quiet=True):
    def log(msg, lvl=LogLevel.INFO):
        if not quiet or lvl in (LogLevel.ERROR, LogLevel.WARNING):
            print(f"    | {msg}")
    return ToolContext(
        on_log=log,
        on_progress=lambda p: None,
        is_cancelled=lambda: False,
        settings=Settings(overwrite=True),
    )


def make_video(path, duration=12, freq=440):
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi",
         "-i", f"testsrc=duration={duration}:size=320x240:rate=25",
         "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-shortest", path],
        capture_output=True,
    )
    return path


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name} {detail}")


def duration_of(p):
    d = get_duration(p)
    return d if d else 0.0


def stream_hash(path, kind="v"):
    """取某类流（v/a）的 md5 流哈希，用于验证流确实是被原样复制的。"""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", f"0:{kind}",
         "-c", "copy", "-f", "streamhash", "-hash", "md5", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return proc.stdout.strip()


def loudness(path):
    """返回 (mean_volume, max_volume)，单位 dB；解析失败返回 (None, None)。"""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", "0:a",
         "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    mean = peak = None
    for line in proc.stderr.splitlines():
        try:
            if "mean_volume:" in line:
                mean = float(line.rsplit("mean_volume:", 1)[1].split("dB")[0])
            elif "max_volume:" in line:
                peak = float(line.rsplit("max_volume:", 1)[1].split("dB")[0])
        except (IndexError, ValueError):
            continue
    return mean, peak


def check_remote_subtitle():
    """用本地 mock HTTP 服务覆盖：上传 → 轮询 → 下载 → 覆盖保存。"""
    print("\n[18] 远程音频转字幕（本地 mock HTTP 服务）")
    import http.server
    import json
    import threading

    from video_process.tools.remote_subtitle import (
        normalize_base_url,
        transcribe_audio_batch,
    )

    rd = os.path.join(WORK, "remote")
    os.makedirs(rd, exist_ok=True)
    audio = os.path.join(rd, "测试 音频.mp3")
    with open(audio, "wb") as fh:
        fh.write(b"ID3" + b"\x00" * 128)

    srt_text = (
        "1\n"
        "00:00:00,320 --> 00:00:03,850\n"
        "大家好，今天我们来测试一下语音转字幕。\n"
    )
    state = {"uploads": 0, "polls": {}, "body": b"", "ctype": ""}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):  # 静默访问日志
            pass

        def _json(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _base(self):
            return f"http://127.0.0.1:{self.server.server_address[1]}"

        def do_GET(self):
            if self.path == "/healthz":
                self._json(200, {
                    "status": "ok", "cuda_corrupted": False,
                    "reason": "", "active_tasks": 0,
                })
                return
            if self.path.endswith("/srt"):
                body = srt_text.encode("utf-8")
                self.send_response(200)
                self.send_header(
                    "Content-Type", "application/x-subrip; charset=utf-8"
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/api/subtitles/tasks/"):
                task_id = self.path.rsplit("/", 1)[-1]
                count = state["polls"].get(task_id, 0) + 1
                state["polls"][task_id] = count
                if count < 2:
                    self._json(200, {
                        "task_id": task_id, "status": "processing",
                        "progress": "⏳ 正在处理分段 1-2 / 2",
                        "filename": os.path.basename(audio),
                        "language": "Chinese", "created_at": 0,
                        "started_at": 0, "finished_at": None,
                    })
                else:
                    self._json(200, {
                        "task_id": task_id, "status": "succeeded",
                        "progress": "✅ 字幕生成完成",
                        "filename": os.path.basename(audio),
                        "language": "Chinese", "created_at": 0,
                        "started_at": 0, "finished_at": 1,
                        "srt_filename": "测试 音频.srt",
                        "srt_url": (
                            self._base()
                            + f"/api/subtitles/tasks/{task_id}/srt"
                        ),
                        "duration": 3.85, "segment_count": 1,
                    })
                return
            self.send_error(404)

        def do_POST(self):
            if self.path != "/api/subtitles/tasks":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            state["body"] = self.rfile.read(length)
            state["ctype"] = self.headers.get("Content-Type", "")
            state["uploads"] += 1
            task_id = f"mock{state['uploads']}"
            self._json(202, {
                "task_id": task_id, "status": "queued",
                "filename": os.path.basename(audio),
                "language": "Chinese",
                "status_path": f"/api/subtitles/tasks/{task_id}",
                "status_url": (
                    self._base() + f"/api/subtitles/tasks/{task_id}"
                ),
                "created_at": 0,
            })

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    keys = ("NO_PROXY", "no_proxy")
    saved_env = {key: os.environ.get(key) for key in keys}
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"

    srt_path = os.path.join(rd, "测试 音频.srt")
    try:
        check(
            "remote 地址补全 https",
            normalize_base_url(" x.gradio.live/ ") == "https://x.gradio.live",
        )

        link_events = []
        ctx = mkctx()
        ctx.on_link = lambda text: link_events.append(
            (text, dict(state["polls"]))
        )

        result = transcribe_audio_batch(
            base, [audio], language="Chinese", ctx=ctx,
            poll_interval=0.05,
        )
        check("remote 转换成功", result.success, result.message)
        check("remote 上传一次", state["uploads"] == 1,
              f"实际 {state['uploads']}")
        check(
            "remote 请求为 multipart 且含文件名",
            "multipart/form-data" in state["ctype"]
            and b'name="file"' in state["body"]
            and "测试 音频.mp3".encode("utf-8") in state["body"],
            state["ctype"],
        )
        check(
            "remote 返回查询地址",
            len(result.links) == 1
            and "/api/subtitles/tasks/" in str(result.links[0]),
            str(result.links),
        )
        check(
            "remote 上传受理即回传查询地址（不必等任务结束）",
            len(link_events) == 1
            and link_events[0][0] == str(result.links[0])
            and link_events[0][1] == {},
            str(link_events),
        )
        check("remote 至少轮询两次",
              state["polls"].get("mock1", 0) >= 2, str(state["polls"]))
        check("remote SRT 保存到音频同目录",
              os.path.isfile(srt_path), srt_path)

        content = ""
        if os.path.isfile(srt_path):
            with open(srt_path, "r", encoding="utf-8") as fh:
                content = fh.read()
        check("remote SRT 内容正确", content == srt_text, content[:40])

        with open(srt_path, "w", encoding="utf-8") as fh:
            fh.write("旧字幕")
        again = transcribe_audio_batch(
            base, [audio], language="Chinese", ctx=mkctx(),
            poll_interval=0.05,
        )
        with open(srt_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        check("remote 同名 SRT 直接覆盖",
              again.success and content == srt_text, again.message)

        # 视频文件：先提取 MP3 到临时目录上传，上传后删除
        video = make_video(os.path.join(rd, "带音轨.mp4"), 2)
        video_result = transcribe_audio_batch(
            base, [video], language="Chinese", ctx=mkctx(),
            poll_interval=0.05,
        )
        video_srt = os.path.join(rd, "带音轨.srt")
        video_mp3 = os.path.join(rd, "带音轨.mp3")
        check(
            "remote 视频自动提取音轨并保存字幕",
            video_result.success and os.path.isfile(video_srt),
            video_result.message,
        )
        check(
            "remote 视频 MP3 为临时文件（不落在视频目录）",
            not os.path.exists(video_mp3),
            video_mp3,
        )
        check(
            "remote 上传内容为 MP3",
            'filename="带音轨.mp3"'.encode("utf-8") in state["body"]
            and b"audio/mpeg" in state["body"]
            and b"ftyp" not in state["body"],
            repr(state["body"][:60]),
        )

        # 其他服务端读不了的音频：只生成临时 MP3，不落在源文件目录
        m4a = os.path.join(rd, "临时音频.m4a")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi",
             "-i", "sine=frequency=440:duration=2",
             "-c:a", "aac", m4a],
            capture_output=True,
        )
        m4a_result = transcribe_audio_batch(
            base, [m4a], language="Chinese", ctx=mkctx(),
            poll_interval=0.05,
        )
        check(
            "remote 不支持格式转临时 MP3（不落地到源目录）",
            m4a_result.success
            and os.path.isfile(os.path.join(rd, "临时音频.srt"))
            and not os.path.exists(os.path.join(rd, "临时音频.mp3"))
            and b"audio/mpeg" in state["body"],
            m4a_result.message,
        )

        empty = os.path.join(rd, "empty.mp3")
        open(empty, "wb").close()
        uploads_before = state["uploads"]
        rejected = transcribe_audio_batch(base, [empty], ctx=mkctx())
        check(
            "remote 本地拦截 0 字节文件",
            not rejected.success and state["uploads"] == uploads_before,
            rejected.message,
        )

        missing = transcribe_audio_batch(
            base, [os.path.join(rd, "不存在.mp3")], ctx=mkctx()
        )
        check("remote 拦截不存在的文件", not missing.success, missing.message)
    finally:
        server.shutdown()
        server.server_close()
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main():
    if os.path.exists(WORK):
        shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK)
    print(f"工作目录: {WORK}\n")

    amf = check_amf_support()
    print(f"AMF 编码器: {amf or '无（跳过 AMD 相关用例）'}\n")

    # ---------- 准备素材 ----------
    src1 = make_video(os.path.join(WORK, "a.mp4"), 12)
    src2 = make_video(os.path.join(WORK, "b.mp4"), 8, 880)
    mergedir = os.path.join(WORK, "merge")
    os.makedirs(mergedir)
    shutil.copy(src1, os.path.join(mergedir, "01.mp4"))
    shutil.copy(src2, os.path.join(mergedir, "02.mp4"))

    # ---------- 1. merge ----------
    print("\n[1] 视频合并 (TS 快速模式)")
    from video_process.tools.merge import merge_videos
    r = merge_videos(mergedir, mode=1, ctx=mkctx())
    out = os.path.join(mergedir, "01_02_merge_videos.mp4")
    check("merge 成功", r.success, r.message)
    check("merge 输出存在", os.path.exists(out))
    if os.path.exists(out):
        d = duration_of(out)
        check("merge 时长 ≈ 20s", 18.5 < d < 21.5, f"(实际 {d:.2f}s)")

    # 有 AMF 时补测模式3（concat + AMF 重编码），这条分支只能靠真机覆盖。
    # 用独立目录：merge 会扫描输入目录下的全部视频，混进上一次产物会算错时长
    if check_amf_support():
        amd_dir = os.path.join(WORK, "merge-amd")
        os.makedirs(amd_dir)
        for name in ("a.mp4", "b.mp4"):
            subprocess.run(["ffmpeg", "-y", "-i", src1, "-c", "copy",
                            os.path.join(amd_dir, name)], capture_output=True)
        cout = os.path.join(amd_dir, "gpu_merge.mp4")
        r = merge_videos(amd_dir, mode=3, output_file=cout, ctx=mkctx())
        check("merge 模式3(AMF) 成功", r.success, r.message)
        if os.path.exists(cout):
            d = duration_of(cout)
            check("merge 模式3 时长 ≈ 24s", 22 < d < 26, f"(实际 {d:.2f}s)")

    # ---------- 2. trim_edges ----------
    print("\n[2] 开头结尾裁剪（时间点语义，保留 2s-8s）")
    from video_process.tools.trim_edges import trim_edges
    r = trim_edges(src1, start="2", end="8", ctx=mkctx())
    check("trim_edges 成功", r.success, r.message)
    if r.outputs:
        d = duration_of(r.outputs[0])
        check("trim 时长 ≈ 6s", 5.0 < d < 7.5, f"(实际 {d:.2f}s)")
        check("trim 命名 _trim_edges", "_trim_edges" in r.outputs[0])

    if check_amf_support():
        r = trim_edges(src1, start="2", end="8", mode="amd",
                       output=os.path.join(WORK, "a_amd.mp4"), ctx=mkctx())
        check("trim_edges AMD 模式成功", r.success, r.message)
        if os.path.exists(os.path.join(WORK, "a_amd.mp4")):
            d = duration_of(os.path.join(WORK, "a_amd.mp4"))
            check("trim AMD 时长 ≈ 6s", 5.0 < d < 7.5, f"(实际 {d:.2f}s)")

    # ---------- 4. remove_segments ----------
    print("\n[4] 片段删除（删 3s-5s 与 8s-10s）+ 字幕同步")
    from video_process.tools.remove_segments import remove_segments
    # 造一条同名 SRT
    srt_src = os.path.join(WORK, "a.srt")
    with open(srt_src, "w", encoding="utf-8") as f:
        for i, (s, e) in enumerate([(0, 2), (2, 3), (5, 8), (10, 12)], 1):
            f.write(f"{i}\n00:00:{s:02d},000 --> 00:00:{e:02d},000\n字幕{i}\n\n")
    r = remove_segments(src1, segments="3-5,8-10", sync_srt=True, ctx=mkctx())
    check("remove_segments 成功", r.success, r.message)
    proc = os.path.join(WORK, "a_processed.mp4")
    check("输出 _processed.mp4", os.path.exists(proc))
    if os.path.exists(proc):
        d = duration_of(proc)
        check("删除后时长 ≈ 8s", 7.0 < d < 9.5, f"(实际 {d:.2f}s)")
    check("字幕同步产物存在", os.path.exists(os.path.join(WORK, "a_processed.srt")))

    if check_amf_support():
        print("\n[4b] 片段删除 AMD 模式（删 3s-5s 与 8s-10s）")
        rad = os.path.join(WORK, "remove-amd")
        os.makedirs(rad)
        shutil.copy(src1, os.path.join(rad, "a.mp4"))
        r = remove_segments(os.path.join(rad, "a.mp4"), segments="3-5,8-10",
                            mode="amd", sync_srt=False, ctx=mkctx())
        check("remove_segments AMD 模式成功", r.success, r.message)
        amd_proc = os.path.join(rad, "a_processed.mp4")
        check("remove AMD 输出 _processed.mp4", os.path.exists(amd_proc))
        if os.path.exists(amd_proc):
            d = duration_of(amd_proc)
            check("remove AMD 删除后时长 ≈ 8s", 7.5 < d < 8.6, f"(实际 {d:.2f}s)")

    # ---------- 5. extract_segments ----------
    print("\n[5] 片段提取（提取 开头-2s 与 6s-结尾）")
    from video_process.tools.extract_segments import extract_segments
    ed = os.path.join(WORK, "extract")
    r = extract_segments(src1, segments="开头-2,6-结尾", output_dir=ed, ctx=mkctx())
    check("extract_segments 成功", r.success, r.message)
    check("extract 输出 2 个片段", len(r.outputs) == 2, f"(实际 {len(r.outputs)})")
    if len(r.outputs) == 2:
        d1, d2 = duration_of(r.outputs[0]), duration_of(r.outputs[1])
        check("extract 片段1 ≈ 2s", 1.5 < d1 < 3.0, f"(实际 {d1:.2f}s)")
        check("extract 片段2 ≈ 6s", 5.0 < d2 < 7.5, f"(实际 {d2:.2f}s)")

    # ---------- 6. split_video ----------
    print("\n[6] 视频分割（在 4s 处切开）")
    from video_process.tools.split_video import split_video
    sd = os.path.join(WORK, "split")
    os.makedirs(sd, exist_ok=True)
    shutil.copy(src1, os.path.join(sd, "s.mp4"))
    r = split_video(os.path.join(sd, "s.mp4"), split_points="4",
                    mode="fast", output_dir=sd, ctx=mkctx())
    check("split 成功", r.success, r.message)
    p1, p2 = os.path.join(sd, "s_1.mp4"), os.path.join(sd, "s_2.mp4")
    check("split 输出 2 段", os.path.exists(p1) and os.path.exists(p2))
    if os.path.exists(p1) and os.path.exists(p2):
        d1, d2 = duration_of(p1), duration_of(p2)
        check("split 时长合理", 3.0 < d1 < 5.5 and 6.5 < d2 < 9.0,
              f"({d1:.2f}s + {d2:.2f}s)")

    # ---------- 7. compress ----------
    print("\n[7] 视频压缩（medium）")
    from video_process.tools.compress import compress_video
    cd = os.path.join(WORK, "compress")
    os.makedirs(cd)
    shutil.copy(src1, os.path.join(cd, "c.mp4"))
    if amf:
        r = compress_video(cd, quality="medium", ctx=mkctx())
        check("compress 成功", r.success, r.message)
        comp = os.path.join(cd, "c_compressed.mp4")
        check("compress 输出 _compressed", os.path.exists(comp))
        if os.path.exists(comp):
            # 再次运行：只应压缩原始 c.mp4，不得对已压缩产物二次压缩
            r2 = compress_video(cd, quality="medium", ctx=mkctx())
            nested = os.path.join(cd, "c_compressed_compressed.mp4")
            check("compress 不重复压缩已压缩文件", not os.path.exists(nested))
            check("compress 二次运行仅处理原文件",
                  r2.success and len(r2.outputs) == 1, r2.message)
    else:
        check("compress 跳过（无 AMF）", True, "(环境无 AMF)")

    # ---------- 8. convert ----------
    print("\n[8] 转换 MP4（极速模式）")
    from video_process.tools.convert import convert_to_mp4
    vd = os.path.join(WORK, "convert")
    os.makedirs(vd)
    mkv = os.path.join(vd, "v.mkv")
    subprocess.run(["ffmpeg", "-y", "-i", src1, "-c", "copy", mkv],
                   capture_output=True)
    r = convert_to_mp4(mkv, mode=1, ctx=mkctx())
    check("convert 成功", r.success, r.message)
    check("convert 输出 .mp4", os.path.exists(os.path.join(vd, "v.mp4")))

    if check_amf_support():
        amd = os.path.join(WORK, "convert-amd")
        os.makedirs(amd)
        subprocess.run(["ffmpeg", "-y", "-i", src1, "-c", "copy",
                        os.path.join(amd, "v.mkv")], capture_output=True)
        r = convert_to_mp4(os.path.join(amd, "v.mkv"), mode=3, ctx=mkctx())
        check("convert 模式3(AMF) 成功", r.success, r.message)
        amd_out = [p for p in r.outputs if os.path.exists(p)]
        check("convert 模式3 输出存在", bool(amd_out), str(r.outputs))
        if amd_out:
            d = duration_of(amd_out[0])
            check("convert 模式3 时长 ≈ 12s", 10.5 < d < 13.5, f"(实际 {d:.2f}s)")

    # ---------- 9. extract_audio ----------
    print("\n[9] 音轨提取")
    from video_process.tools.extract_audio import extract_audio
    ad = os.path.join(WORK, "audio")
    os.makedirs(ad)
    r = extract_audio(src1, output_dir=ad, ctx=mkctx())
    check("audio 成功", r.success, r.message)
    check("audio 输出 .mp3", os.path.exists(os.path.join(ad, "a.mp3")))

    # ---------- 10. extract_frame ----------
    print("\n[10] 视频截图")
    from video_process.tools.extract_frame import extract_frame
    fd = os.path.join(WORK, "frame")
    os.makedirs(fd)
    r = extract_frame(src1, time_position="5", output_dir=fd, ctx=mkctx())
    check("frame 成功", r.success, r.message)
    check("frame 输出 .jpg", os.path.exists(os.path.join(fd, "a_time5s.jpg")))

    # ---------- 11. srt_to_ass ----------
    print("\n[11] SRT 转 ASS")
    from video_process.tools.srt_to_ass import srt_to_ass
    subd = os.path.join(WORK, "sub")
    os.makedirs(subd)
    shutil.copy(srt_src, os.path.join(subd, "a.srt"))
    r = srt_to_ass(os.path.join(subd, "a.srt"), ctx=mkctx())
    check("srt2ass 成功", r.success, r.message)
    ass = os.path.join(subd, "a.ass")
    check("ass 输出存在", os.path.exists(ass))
    if os.path.exists(ass):
        txt = open(ass, encoding="utf-8").read()
        check("ass 含文泉驿正黑", "文泉驿正黑" in txt)
        check("ass 含 Dialogue", "Dialogue:" in txt)

    # ---------- 11b. 视频字幕合成（硬字幕） ----------
    print("\n[11b] 视频字幕合成（硬字幕）")
    from video_process.core.probe import get_audio_streams, get_video_size
    from video_process.tools.video_subtitle import burn_video_subtitles, parse_ass, parse_vtt

    vsrc = os.path.join(WORK, "subsrc.mp4")
    make_video(vsrc, duration=4)
    vsub = os.path.join(WORK, "subsrc.srt")
    with open(vsub, "w", encoding="utf-8") as f:
        f.write(
            "1\n00:00:01,000 --> 00:00:03,500\n"
            "字幕合成测试字幕合成测试字幕合成测试\n"
        )
    r = burn_video_subtitles(vsrc, vsub, ctx=mkctx())
    check("video-subtitle 成功", r.success, r.message)
    burned = os.path.join(WORK, "subsrc_subtitled.mp4")
    check("合成输出存在", os.path.exists(burned))
    if os.path.exists(burned):
        check("输出分辨率不变", get_video_size(burned) == (320, 240),
              str(get_video_size(burned)))
        check("输出时长 ≈ 4s", 3.5 < duration_of(burned) < 4.6,
              f"({duration_of(burned):.2f}s)")
        check("输出含音频流", bool(get_audio_streams(burned)))

        def _region(path, t, vf):
            res = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", str(t), "-i", path,
                 "-frames:v", "1", "-vf", vf, "-f", "rawvideo",
                 "-pix_fmt", "rgb24", "-"],
                capture_output=True,
            )
            return res.stdout

        # 字幕区（底部）与源视频差异应明显大于画面顶部（仅重编码误差）
        crop_bottom = "crop=320:60:0:180"
        crop_top = "crop=320:60:0:10"
        a = _region(vsrc, 2, crop_bottom)
        b = _region(burned, 2, crop_bottom)
        diff_bottom = (sum(abs(x - y) for x, y in zip(a, b)) / max(len(a), 1))
        a2 = _region(vsrc, 2, crop_top)
        b2 = _region(burned, 2, crop_top)
        diff_top = (sum(abs(x - y) for x, y in zip(a2, b2)) / max(len(a2), 1))
        check("字幕已烧进画面（底部差异明显大于顶部）",
              diff_bottom > diff_top * 1.5 and diff_bottom > 2.0,
              f"(底部 {diff_bottom:.2f} / 顶部 {diff_top:.2f})")

    empty_srt = os.path.join(WORK, "empty.srt")
    with open(empty_srt, "w", encoding="utf-8") as f:
        f.write("\n")
    r = burn_video_subtitles(vsrc, empty_srt, ctx=mkctx())
    check("无字幕条目时失败", not r.success, r.message)

    # 解析器覆盖 VTT / ASS
    vtt_cues = parse_vtt(
        "WEBVTT\n\nNOTE x\n\n00:00:01.000 --> 00:00:02.000\n<i>你好</i>\n"
    )
    check("VTT 解析", len(vtt_cues) == 1 and vtt_cues[0].text == "你好",
          str(vtt_cues))
    ass_cues = parse_ass(
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,"
        "0,0,0,,{\\i1}你好\\N世界\n"
    )
    check("ASS 解析取时间与文本",
          len(ass_cues) == 1 and ass_cues[0].text == "你好\n世界",
          str(ass_cues))

    # ---------- 12. remove_srt ----------
    print("\n[12] SRT 时间段删除")
    from video_process.tools.remove_srt import remove_srt_segments
    r = remove_srt_segments(srt_src, "2-5", ctx=mkctx())
    check("srt-remove 成功", r.success, r.message)
    removed = os.path.join(WORK, "a_removed.srt")
    check("输出 _removed.srt", os.path.exists(removed))
    if os.path.exists(removed):
        txt = open(removed, encoding="utf-8").read()
        # 原 10-12 段应前移 3s -> 07-09
        check("时间已前移 (10->07)", "00:00:07,000" in txt, "")

    # ---------- 14. timeline ----------
    print("\n[14] 时间线计算器")
    from video_process.tools.timeline import calculate_timeline
    tl = ("00:00 开场\n02:10 正片\n01:33:00 [广告] 广告\n01:35:00 继续")
    r = calculate_timeline(tl, ctx=mkctx())
    check("timeline 成功", r.success, r.message)
    if r.outputs:
        check("timeline 移除广告行", "[广告]" not in r.outputs[0])
        check("timeline 前移 2 分钟", "01:33:00 继续" in r.outputs[0])

    # ---------- 15. zh_convert ----------
    print("\n[15] 文本繁简转换（OpenCC）")
    try:
        import opencc  # noqa: F401
    except ImportError:
        check("zh_convert 跳过（未安装 opencc）", True,
              "(pip install opencc-python-reimplemented)")
    else:
        from video_process.tools.zh_convert import convert_text
        src = "我们使用鼠标和软件，里面有个窗口"
        r = convert_text(src, "s2twp", ctx=mkctx())
        check("zh_convert 成功", r.success, r.message)
        tw = r.outputs[0] if r.outputs else ""
        check("zh_convert 转台湾正体", tw == "我們使用滑鼠和軟體，裡面有個視窗", tw)
        check("zh_convert 转繁体标准",
              convert_text(src, "s2t").outputs[0] == "我們使用鼠標和軟件，裏面有個窗口")
        check("zh_convert 转回简体",
              convert_text(tw, "tw2sp").outputs[0] == src)
        check("zh_convert 空文本报错", not convert_text("  ").success)
        check("zh_convert 无效配置报错", not convert_text(src, "bogus").success)

    # ---------- 16. 命令行入口 ----------
    print("\n[16] 命令行入口（CLI）")
    import contextlib
    import io

    from video_process import cli
    from video_process.settings_store import load_settings

    _parser, cli_tools = cli.build_parser(load_settings())
    check("cli 生成全部子命令", len(cli_tools) == 18, f"实际 {len(cli_tools)} 个")
    check("cli 不暴露纯界面面板 settings", "settings" not in cli_tools)

    missing = []
    for tool_id, (definition, sub) in cli_tools.items():
        help_text = sub.format_help()
        for spec in definition.specs:
            flag = "--" + spec.name.replace("_", "-")
            if flag not in help_text:
                missing.append(f"{tool_id} {flag}")
    check("cli 每个参数都进了 --help", not missing, "、".join(missing[:5]))

    out, err = io.StringIO(), io.StringIO()
    timeline_text = "00:00 开场\n01:00 [广告] 广告内容\n02:00 正片"
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["timeline", "--text", timeline_text])
    check("cli timeline 退出码 0", code == 0, err.getvalue().strip()[:80])
    check("cli 结果写 stdout、日志写 stderr",
          "01:00 正片" in out.getvalue() and "广告区间" in err.getvalue(),
          out.getvalue().strip())

    with contextlib.redirect_stderr(io.StringIO()):
        try:
            cli.main(["no-such-tool"])
            code = 0
        except SystemExit as exc:
            code = exc.code
    check("cli 未知子命令返回 2", code == 2, f"code={code}")

    # ---------- 17. adjust_volume ----------
    print("\n[17] 音量调整（视频不重编码）")
    from video_process.core.probe import get_audio_streams
    from video_process.tools.adjust_volume import TMP_MARKER, adjust_volume

    vd = os.path.join(WORK, "volume")
    os.makedirs(vd)
    vsrc = make_video(os.path.join(vd, "a.mp4"), 12)
    hash_before = stream_hash(vsrc, "v")
    mean_before, _ = loudness(vsrc)

    r = adjust_volume(vsrc, gain_db=-6, limiter=False, ctx=mkctx())
    check("volume 成功", r.success, r.message)
    check("volume 原地替换（同名同目录）",
          len(r.outputs) == 1
          and os.path.normcase(r.outputs[0]) == os.path.normcase(vsrc),
          str(r.outputs))
    check("volume 无临时文件残留",
          not [n for n in os.listdir(vd) if TMP_MARKER in n],
          str(os.listdir(vd)))
    d = duration_of(vsrc)
    check("volume 时长 ≈ 12s", 11.0 < d < 13.0, f"(实际 {d:.2f}s)")
    check("volume 视频流未重新编码（流哈希一致）",
          bool(hash_before) and hash_before == stream_hash(vsrc, "v"),
          hash_before)
    check("volume 仍有音轨", bool(get_audio_streams(vsrc)))
    mean_after, _ = loudness(vsrc)
    ok_loud = (mean_before is not None and mean_after is not None
               and -7.5 < mean_after - mean_before < -4.5)
    check("volume 响度下降约 6dB", ok_loud, f"({mean_before} -> {mean_after})")

    r = adjust_volume(vsrc, gain_db=0, ctx=mkctx())
    check("volume 拒收 0 dB", not r.success, r.message)

    r = adjust_volume(vsrc, gain_db=30, limiter=True, ctx=mkctx())
    _, peak = loudness(vsrc)
    check("volume 削顶保护生效（峰值不超过 0dB）",
          r.success and peak is not None and peak <= 0.5,
          f"(峰值 {peak} dB)")

    # ---------- 18. 远程字幕（mock） ----------
    check_remote_subtitle()

    # ---------- 汇总 ----------
    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("\n失败项:")
        for f in FAIL:
            print(f"  - {f}")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
