from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running from a PyInstaller / frozen executable."""
    return bool(getattr(sys, "frozen", False))


def runtime_dir() -> Path:
    """Directory containing the executable (frozen) or project scripts (source)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resource_dir() -> Path:
    """Directory containing bundled read-only resources (assets, internal data)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return runtime_dir()
    return Path(__file__).resolve().parent


def _is_dir_writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".snapai_write_", delete=True):
            pass
        return True
    except OSError:
        return False


def _is_system_install_dir(folder: Path) -> bool:
    resolved = str(folder.resolve()).lower()
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "SystemRoot", "WINDIR"):
        base = os.environ.get(env_name)
        if not base:
            continue
        base_norm = str(Path(base).resolve()).lower().rstrip("\\")
        if resolved == base_norm or resolved.startswith(base_norm + "\\"):
            return True
    return False


def config_dir() -> Path:
    """Return the writable directory for user configuration.

    - Source mode: keeps config.json in the project folder (unchanged behavior).
    - Frozen mode: portable alongside the exe when writable and outside system
      install directories; otherwise falls back to %APPDATA%\\SnapAI.
    """
    if not is_frozen():
        return Path(__file__).resolve().parent

    app_dir = runtime_dir()
    if (app_dir / "portable.flag").exists() and _is_dir_writable(app_dir):
        return app_dir
    if not _is_system_install_dir(app_dir) and _is_dir_writable(app_dir):
        return app_dir

    appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    fallback = appdata / "SnapAI"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def assets_dir() -> Path:
    """Locate the assets folder across both frozen and source layouts."""
    for candidate in (resource_dir() / "assets", runtime_dir() / "assets"):
        if candidate.exists():
            return candidate
    return resource_dir() / "assets"


def bundled_ffmpeg_dirs() -> tuple[Path, ...]:
    """Candidate directories for bundled ffmpeg/ffprobe binaries."""
    rt = runtime_dir()
    res = resource_dir()
    candidates = [rt / "ffmpeg", rt / "bin", res / "ffmpeg", res / "bin"]
    seen: list[Path] = []
    for path in candidates:
        if path not in seen:
            seen.append(path)
    return tuple(seen)


def comtypes_gen_dir() -> Path:
    """Writable directory for comtypes generated wrappers in frozen builds."""
    local_app = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    folder = local_app / "SnapAI" / "comtypes_gen"
    folder.mkdir(parents=True, exist_ok=True)
    return folder
