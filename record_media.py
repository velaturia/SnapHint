from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, Signal

from app_paths import bundled_ffmpeg_dirs


_CREATE_NO_WINDOW = 0x08000000


def find_ffmpeg() -> str | None:
    for folder in bundled_ffmpeg_dirs():
        cand = folder / "ffmpeg.exe"
        if cand.exists():
            return str(cand)
    found = shutil.which("ffmpeg")
    if found:
        return found
    # Common WinGet / scoop / chocolatey install roots fallback
    winget_root = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"
    if winget_root.exists():
        for exe in winget_root.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"):
            return str(exe)
    return None


def find_ffprobe(ffmpeg_exe: str | None = None) -> str | None:
    if ffmpeg_exe:
        cand = Path(ffmpeg_exe).with_name("ffprobe.exe")
        if cand.exists():
            return str(cand)
    for folder in bundled_ffmpeg_dirs():
        cand = folder / "ffprobe.exe"
        if cand.exists():
            return str(cand)
    found = shutil.which("ffprobe")
    if found:
        return found
    winget_root = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"
    if winget_root.exists():
        for exe in winget_root.glob("Gyan.FFmpeg*/*/bin/ffprobe.exe"):
            return str(exe)
    return None


def _positive_number(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _probe_media_info(path: Path, ffmpeg_exe: str | None, fallback_dur: float) -> dict[str, Any]:
    info: dict[str, Any] = {
        "width": 640,
        "height": 360,
        "duration": max(0.2, fallback_dur),
        "has_audio": False,
        "fps": 30.0,
    }
    ffprobe = find_ffprobe(ffmpeg_exe)
    if not ffprobe or not path.exists():
        return info
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "stream=codec_type,width,height,r_frame_rate,duration:format=duration",
                "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=4.0,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return info
        data = json.loads(proc.stdout)
        fmt_dur = _positive_number(data.get("format", {}).get("duration"))
        if fmt_dur is not None:
            info["duration"] = max(0.1, fmt_dur)
        for st in data.get("streams", []):
            ctype = st.get("codec_type")
            if ctype == "video":
                for field in ("width", "height"):
                    dimension = _positive_number(st.get(field))
                    if dimension is not None and dimension >= 1:
                        info[field] = int(dimension)
                if fmt_dur is None:
                    stream_dur = _positive_number(st.get("duration"))
                    if stream_dur is not None:
                        info["duration"] = max(0.1, stream_dur)
                numerator, _, denominator = str(st.get("r_frame_rate") or "").partition("/")
                num, den = _positive_number(numerator), _positive_number(denominator)
                if num is not None and den is not None and 1.0 <= num / den <= 120.0:
                    info["fps"] = num / den
            elif ctype == "audio":
                info["has_audio"] = True
    except Exception:
        pass
    return info


class _FFmpegStalledError(RuntimeError):
    pass


class _EditCancelled(Exception):
    pass


def _check_cancelled(cancelled: threading.Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise _EditCancelled


def _run_ffmpeg(
    ffmpeg: str, args: list[str], *, stall_timeout: float = 90.0,
    closing: threading.Event | None = None, track_decode_progress: bool = False,
    cancelled: threading.Event | None = None,
) -> None:
    _check_cancelled(cancelled)
    # Progress is written outside the output file, so a stalled decoder can be
    # detected even when the container has buffered its output.
    with tempfile.TemporaryDirectory(prefix="snapai_ffmpeg_", ignore_cleanup_errors=True) as folder:
        progress = Path(folder) / "progress"
        output = Path(args[-1])
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-nostats",
             "-progress", str(progress), *args],
            stdout=subprocess.DEVNULL, stderr=errors, creationflags=_CREATE_NO_WINDOW,
        ) as proc:
            last_motion = time.monotonic()
            signature = None
            while proc.poll() is None:
                if cancelled is not None and cancelled.is_set():
                    proc.kill()
                    raise _EditCancelled
                try:
                    proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                try:
                    size = output.stat().st_size
                except OSError:
                    size = 0
                try:
                    with progress.open("rb") as log:
                        log.seek(max(0, progress.stat().st_size - 4096))
                        values = tuple(line for line in log if line.startswith((b"frame=", b"out_time_us=")))[-4:]
                except OSError:
                    values = ()
                decoded = os.fstat(errors.fileno()).st_size if track_decode_progress else 0
                current = (size, values, decoded)
                if current != signature:
                    signature = current
                    last_motion = time.monotonic()
                else:
                    timeout = min(45.0, stall_timeout) if closing is not None and closing.is_set() else stall_timeout
                    if time.monotonic() - last_motion >= timeout:
                        proc.kill()
                        raise _FFmpegStalledError("FFmpeg 长时间没有处理进度")
            _check_cancelled(cancelled)
            if proc.returncode != 0:
                size = errors.seek(0, os.SEEK_END)
                errors.seek(max(0, size - 4096))
                lines = errors.read().decode("utf-8", errors="replace").splitlines()
                detail = "\n".join(line for line in lines if not line.startswith("[Eval @")).strip()
                raise RuntimeError(detail or "FFmpeg 处理失败")


_DXGI_H264_ENCODERS = {0x10DE: "h264_nvenc", 0x1002: "h264_amf", 0x8086: "h264_qsv"}
_D3D11_H264_ENCODERS = {"h264_nvenc", "h264_amf"}


def _h264_options(
    encoder: str | None, quality: int, *, live: bool = False, d3d11_frames: bool = False,
) -> list[str]:
    if encoder is None:
        return ["-c:v", "libx264", "-preset", "ultrafast" if live else "veryfast",
                "-crf", str(quality), "-pix_fmt", "yuv420p"]

    args = ["-c:v", encoder, "-bf", "0"]
    if encoder == "h264_nvenc":
        args += ["-preset", "p4", "-tune", "ll", "-rc", "vbr", "-cq", str(quality),
                 "-b:v", "0", "-delay", "0"]
    elif encoder == "h264_amf":
        args += ["-usage", "lowlatency", "-quality", "balanced", "-rc", "cqp",
                 "-qp_i", str(quality), "-qp_p", str(quality + 2), "-async_depth", "2"]
    elif encoder == "h264_qsv":
        args += ["-preset", "veryfast", "-global_quality", str(quality),
                 "-look_ahead", "0", "-async_depth", "1"]
    else:
        args += ["-hw_encoding", "1", "-rate_control", "quality", "-quality", str(100 - quality)]

    if not d3d11_frames:
        args += ["-pix_fmt", "nv12"]
    return args


def _export_gif(
    ffmpeg: str, source: Path, output: Path, video_filter: str, *, input_options: tuple[str, ...] = (),
    closing: threading.Event | None = None,
    cancelled: threading.Event | None = None,
) -> None:
    palette = output.with_name(f"{output.stem}_palette.png")
    # The palette is produced only at EOF. Track decoded frames until then.
    decode_progress = "setpts='PTS+0*if(eq(mod(N,120),0),print(N,16),0)'"
    try:
        _run_ffmpeg(ffmpeg, [
            *input_options, "-i", str(source), "-vf",
            f"{video_filter},{decode_progress},palettegen=max_colors=256:stats_mode=diff",
            "-frames:v", "1", "-update", "1", str(palette),
        ], closing=closing, track_decode_progress=True, cancelled=cancelled)
        _run_ffmpeg(ffmpeg, [
            *input_options, "-i", str(source), "-i", str(palette), "-filter_complex",
            f"[0:v]{video_filter}[video];[video][1:v]paletteuse=dither=bayer:bayer_scale=3",
            "-loop", "0", str(output),
        ], closing=closing, cancelled=cancelled)
    finally:
        _remove_staging_file(palette)


def _remove_staging_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _staging_path(path: Path) -> Path:
    return path.with_name(f".{path.stem}.{uuid.uuid4().hex}{path.suffix}")


def _video_segment_duration(ffprobe: str | None, ffmpeg: str, video: Path) -> float:
    if ffprobe:
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=duration", "-of", "default=nw=1:nk=1", str(video)],
                capture_output=True, text=True, timeout=8.0, creationflags=_CREATE_NO_WINDOW, check=True,
            )
            duration = float(proc.stdout.strip())
            if math.isfinite(duration) and duration > 0:
                return duration
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    proc = subprocess.run(
        [ffmpeg, "-v", "error", "-nostats", "-progress", "pipe:1", "-i", str(video),
         "-map", "0:v:0", "-c:v", "copy", "-f", "null", "-"],
        capture_output=True, text=True, timeout=30.0, creationflags=_CREATE_NO_WINDOW, check=True,
    )
    times = []
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "out_time_us" and value.isdigit():
            times.append(int(value) / 1_000_000)
    if not times or max(times) <= 0:
        raise RuntimeError(f"无法读取录屏分段时长：{video.name}")
    return max(times)


class _FinalizeWorker(QThread):
    finished_ok = Signal(str, float, dict)
    failed = Signal(str)
    notice = Signal(str)

    def __init__(
        self,
        ffmpeg_exe: str,
        fmt: str,
        video_segments: list[Path],
        audio_segments: list[Path],
        out_path: Path,
        temp_dir: Path,
        duration_secs: float,
        gif_fps: int = 15,
        with_audio: bool = False,
        normalize_video: bool = False,
        audio_offsets: dict[str, float] | None = None,
        closing: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self._ffmpeg = ffmpeg_exe
        self._fmt = fmt
        self._video_segs = video_segments
        self._audio_segs = audio_segments
        self._out_path = out_path
        self._temp_dir = temp_dir
        self._duration = duration_secs
        self._gif_fps = max(8, min(30, int(gif_fps or 15)))
        self._with_audio = with_audio
        self._normalize_video = normalize_video
        self._audio_offsets = audio_offsets or {}
        self._closing = closing

    def _concat_files(self, files: list[Path], out_file: Path, *, normalize_video: bool = False) -> Path:
        if len(files) == 1:
            return files[0]
        list_path = out_file.with_suffix(".txt")
        lines = []
        for path in files:
            safe = path.as_posix().replace("'", "'\\''")
            lines.append(f"file '{safe}'")
        list_path.write_text("\n".join(lines), encoding="utf-8")
        # Give mixed H.264 segments one set of stream parameters for MP4 players.
        codec = ["-c", "copy"]
        if normalize_video:
            codec = [*_h264_options(None, 19), "-fps_mode", "passthrough", "-enc_time_base", "1:90000",
                     "-video_track_timescale", "90000"]
        _run_ffmpeg(self._ffmpeg, [
            "-f", "concat", "-safe", "0", "-i", str(list_path), *codec, str(out_file)
        ], closing=self._closing)
        return out_file

    def _aligned_audio(self, videos: list[Path], audio_by_stem: dict[str, Path]) -> tuple[Path, bool]:
        ffprobe = find_ffprobe(self._ffmpeg)
        missing_audio = False
        tracks = []
        for video in videos:
            duration = _video_segment_duration(ffprobe, self._ffmpeg, video)
            audio = audio_by_stem.get(video.stem)
            target = self._temp_dir / f"aligned_{video.stem}.wav"
            output_args = ["-t", f"{duration:.6f}", "-ac", "2", "-ar", "48000",
                           "-c:a", "pcm_s16le", str(target)]
            if audio is not None:
                try:
                    offset = self._audio_offsets.get(video.stem, 0.0)
                    filters = []
                    if offset < -0.005:
                        filters.append(f"atrim=start={-offset:.6f},asetpts=PTS-STARTPTS")
                    elif offset > 0.005:
                        filters.append(f"adelay={round(offset * 1000)}:all=1")
                    args = ["-i", str(audio), "-af", ",".join([*filters, "apad"]), *output_args]
                    _run_ffmpeg(self._ffmpeg, args, closing=self._closing)
                    tracks.append(target)
                    continue
                except _FFmpegStalledError:
                    raise
                except RuntimeError:
                    pass
            missing_audio = True
            _run_ffmpeg(self._ffmpeg, ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", *output_args],
                        closing=self._closing)
            tracks.append(target)
        return self._concat_files(tracks, self._temp_dir / "merged_a.wav"), missing_audio

    def run(self) -> None:
        staging = _staging_path(self._out_path)
        try:
            videos = [p for p in self._video_segs if p.is_file() and p.stat().st_size > 0]
            if not videos:
                raise RuntimeError("没有捕获到有效视频画面。")
            self._out_path.parent.mkdir(parents=True, exist_ok=True)
            video = self._concat_files(
                videos, self._temp_dir / "merged_v.mp4",
                normalize_video=self._normalize_video and self._fmt == "mp4",
            )
            warning = ""
            if self._fmt == "gif":
                vf = f"fps={self._gif_fps},scale='min(960,iw)':-1:flags=lanczos"
                _export_gif(self._ffmpeg, video, staging, vf, closing=self._closing)
            else:
                audio_by_stem = {
                    p.stem: p for p in self._audio_segs if p.is_file() and p.stat().st_size > 44
                }
                args = ["-i", str(video), "-map", "0:v:0", "-c:v", "copy"]
                if audio_by_stem:
                    audio, missing_audio = self._aligned_audio(videos, audio_by_stem)
                    args = ["-i", str(video), "-i", str(audio), "-map", "0:v:0",
                            "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]
                    if missing_audio:
                        warning = "部分分段的系统声不可用，已在对应时段补静音。"
                elif self._with_audio:
                    warning = "系统声不可用，已保存完整画面。"
                _run_ffmpeg(self._ffmpeg, [*args, "-movflags", "+faststart", str(staging)], closing=self._closing)

            if not staging.is_file() or staging.stat().st_size == 0:
                raise RuntimeError("输出文件为空。")
            info = _probe_media_info(staging, self._ffmpeg, self._duration)
            # On Windows rename fails if a file already occupies the destination.
            staging.rename(self._out_path)
        except Exception as exc:
            self.failed.emit(f"保存录制失败：{exc}。原始分段保留在 {self._temp_dir}")
        else:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            if warning:
                self.notice.emit(warning)
            self.finished_ok.emit(str(self._out_path), self._duration, info)
        finally:
            _remove_staging_file(staging)


class _EditMediaWorker(QThread):
    """Applies trim, crop, speed, mute, and/or MP4->GIF conversion using FFmpeg."""

    finished_ok = Signal(str, float, bool, dict)
    failed = Signal(str)

    def __init__(
        self,
        ffmpeg_exe: str,
        src_path: Path,
        out_path: Path,
        target_fmt: str,  # "mp4" | "gif"
        duration_secs: float,
        start_sec: float,
        end_sec: float,
        crop_px: tuple[int, int, int, int] | None,  # (x, y, w, h) in source pixels
        speed: float,  # 0.5 | 1.0 | 1.5 | 2.0
        has_audio: bool,
        mute_audio: bool,
        src_fps: float = 30.0,
        replace_source: bool = False,
        hardware_encoder: str | None = None,
    ) -> None:
        super().__init__()
        self._ffmpeg = ffmpeg_exe
        self._hardware_encoder = hardware_encoder
        self._cancelled = threading.Event()
        self._src_path = Path(src_path)
        self._out_path = Path(out_path)
        self._replace_source = replace_source
        self._target_fmt = "gif" if target_fmt == "gif" else "mp4"
        self._duration = max(0.1, float(duration_secs))
        self._start = max(0.0, float(start_sec))
        self._end = max(self._start + 0.1, min(self._duration, float(end_sec)))
        self._crop_px = crop_px
        self._speed = max(0.5, min(2.0, float(speed)))
        self._has_audio = bool(has_audio)
        self._mute_audio = bool(mute_audio)
        self._src_fps = max(10.0, min(60.0, float(src_fps or 30.0)))

    def prepare_for_quit(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        staging = _staging_path(self._out_path)
        try:
            _check_cancelled(self._cancelled)
            original_stat = self._src_path.stat()
            self._out_path.parent.mkdir(parents=True, exist_ok=True)
            is_trimmed = self._start > 0.02 or self._end < self._duration - 0.02
            span = max(0.1, self._end - self._start)
            out_dur = max(0.1, span / self._speed)

            seek = self._start if self._start > 1.0 and self._src_path.suffix.lower() != ".gif" else 0.0
            input_options = ["-ss", f"{seek:.6f}"] if seek else []
            trim = f"start={self._start - seek:.6f}:end={self._end - seek:.6f}"
            v_chain: list[str] = []
            if is_trimmed:
                v_chain.append(f"trim={trim},setpts=PTS-STARTPTS")
            else:
                v_chain.append("setpts=PTS-STARTPTS")

            if self._crop_px is not None:
                cx, cy, cw, ch = self._crop_px
                cw = max(16, int(cw) & ~1)
                ch = max(16, int(ch) & ~1)
                cx = max(0, int(cx))
                cy = max(0, int(cy))
                v_chain.append(f"crop={cw}:{ch}:{cx}:{cy}")

            if abs(self._speed - 1.0) > 0.01:
                v_chain.append(f"setpts=PTS/{self._speed:.4f}")

            keep_audio = (
                self._target_fmt == "mp4"
                and self._has_audio
                and not self._mute_audio
                and self._src_path.suffix.lower() != ".gif"
            )

            if self._target_fmt == "gif":
                gif_fps = 15 if self._src_path.suffix.lower() != ".gif" else int(max(10, min(24, round(self._src_fps))))
                v_chain.append(f"fps={gif_fps}")
                v_chain.append("scale='min(960,iw)':-1:flags=lanczos")
                _export_gif(
                    self._ffmpeg, self._src_path, staging, ",".join(v_chain),
                    input_options=tuple(input_options), cancelled=self._cancelled,
                )
            else:
                v_chain.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
                if self._speed > 1.01:
                    out_fps = min(60, max(24, int(round(self._src_fps))))
                    v_chain.append(f"fps={out_fps}")
                v_filter = ",".join(v_chain)

                if keep_audio:
                    a_chain: list[str] = []
                    if is_trimmed:
                        a_chain.append(f"atrim={trim},asetpts=PTS-STARTPTS")
                    else:
                        a_chain.append("asetpts=PTS-STARTPTS")
                    if abs(self._speed - 1.0) > 0.01:
                        a_chain.append(f"atempo={self._speed:.4f}")
                    a_filter = ",".join(a_chain)
                    fcomp = f"[0:v]{v_filter}[vout];[0:a]{a_filter}[aout]"
                    cmd = [
                        *input_options, "-i", str(self._src_path),
                        "-filter_complex", fcomp,
                        "-map", "[vout]",
                        "-map", "[aout]",
                        "-c:a", "aac",
                        "-b:a", "192k",
                    ]
                else:
                    cmd = [
                        *input_options, "-i", str(self._src_path),
                        "-vf", v_filter,
                        "-an",
                    ]

                encoders = (self._hardware_encoder, None) if self._hardware_encoder is not None else (None,)
                for encoder in encoders:
                    try:
                        _run_ffmpeg(self._ffmpeg, [
                            *cmd, *_h264_options(encoder, 19), "-movflags", "+faststart", str(staging),
                        ], cancelled=self._cancelled)
                        if staging.is_file() and staging.stat().st_size > 0:
                            break
                        raise RuntimeError("剪辑输出文件为空。")
                    except RuntimeError:
                        if encoder is None:
                            raise
                        _remove_staging_file(staging)

            if not staging.is_file() or staging.stat().st_size == 0:
                raise RuntimeError("剪辑输出文件为空。")
            _check_cancelled(self._cancelled)
            info = _probe_media_info(staging, self._ffmpeg, out_dur)
            final_path = self._out_path
            replaced = False
            if self._replace_source:
                for attempt in range(5):
                    try:
                        current_stat = self._src_path.stat()
                        if (current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns) != (
                            original_stat.st_ino, original_stat.st_size, original_stat.st_mtime_ns
                        ):
                            break
                        _check_cancelled(self._cancelled)
                        os.replace(staging, self._src_path)
                        final_path = self._src_path
                        replaced = True
                        break
                    except FileNotFoundError:
                        break
                    except PermissionError:
                        if attempt < 4:
                            time.sleep(0.10)
            if not replaced:
                _check_cancelled(self._cancelled)
                staging.rename(final_path)
            self.finished_ok.emit(str(final_path), out_dur, replaced, info)
        except _EditCancelled:
            pass
        except Exception as exc:
            self.failed.emit(f"剪辑失败：{exc}")
        finally:
            _remove_staging_file(staging)
