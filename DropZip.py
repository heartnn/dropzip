#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SmartUltraZIP —— 拖放压缩为 ZIP，成功后把源文件移入回收站。
引擎优先级：
  1. 同目录外置 7za.exe
  2. PyInstaller onefile 内置 7za.exe (sys._MEIPASS / 7za.exe)
  3. 回退：deflate 包 (libdeflate)
"""

import ctypes
import os
import re
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

from send2trash import send2trash

# ==================== 配置 ====================
LIBDEFLATE_LEVEL = 12          # libdeflate 顶格
SEVENZA_EXTRA: list[str] = []  # 想再榨一点可填 ["-mfb=258", "-mpass=15"]
BIG_FILE_WARN_MB = 512         # Python 引擎需整文件进内存，超过此值提示一下
BAR_WIDTH = 28                 # 终端进度条长度


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_bundled_dir() -> Path | None:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return None


def resolve_7za(app_dir: Path) -> tuple[Path | None, str]:
    """
    返回 (7za路径, 来源标签):
      - ("external", "外置 7za.exe")
      - ("bundled",  "内置 7za.exe")
      - (None,       "")
    """
    ext_7za = app_dir / "7za.exe"
    if ext_7za.is_file():
        return ext_7za, "external"

    bundled_dir = get_bundled_dir()
    if bundled_dir is not None:
        in_7za = bundled_dir / "7za.exe"
        if in_7za.is_file():
            return in_7za, "bundled"

    return None, ""


def detect_console_state() -> tuple[bool, bool]:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", write_through=True)
            except Exception:
                pass
    can_print = sys.stdout is not None and not getattr(sys.stdout, "closed", False)
    is_tty = bool(sys.stdin and not sys.stdin.closed and sys.stdin.isatty())
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            h_out, h_in = k32.GetStdHandle(-11), k32.GetStdHandle(-10)
            mode = ctypes.c_uint()
            invalid = (0, -1, 0xFFFFFFFFFFFFFFFF)
            out_ok = (h_out not in invalid) and (k32.GetConsoleMode(h_out, ctypes.byref(mode)) != 0)
            in_ok = (h_in not in invalid) and (k32.GetConsoleMode(h_in, ctypes.byref(mode)) != 0)
            if h_out in invalid:
                can_print = False
            is_tty = is_tty and out_ok and in_ok
        except Exception:
            is_tty = False
    return can_print, is_tty


def safe_pause(is_tty: bool) -> None:
    if not is_tty:
        return
    try:
        if sys.stdin is None or sys.stdin.closed or not sys.stdin.isatty():
            return
        input("\n⏎ 按回车键退出...")
    except (EOFError, OSError, KeyboardInterrupt):
        pass


def human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def format_bar(pct: float, width: int = BAR_WIDTH, spinner: str = "") -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    filled = min(width, max(0, filled))
    if filled >= width:
        bar = "█" * width
    else:
        bar = "█" * filled + "▓" + "░" * (width - filled - 1)
    suffix = f" {spinner}" if spinner else ""
    return f"[{bar}] {pct:5.1f}%{suffix}"


def normalize_argv_paths(raw_args: list[str]) -> list[Path]:
    items: list[Path] = []
    for raw in raw_args:
        cleaned = raw.strip().strip('"').strip("'")
        if not cleaned:
            continue
        p = Path(os.path.abspath(cleaned))
        try:
            p = p.resolve()
        except Exception:
            pass
        if p.exists() and p not in items:
            items.append(p)
    return items


def collect_entries(items: list[Path], out) -> tuple[list[tuple[Path, str]], int]:
    """(真实路径, zip 内路径)，保留空目录；跳过不可读/坏链接并返回总字节数。"""
    entries: list[tuple[Path, str]] = []
    total_bytes = 0

    for item in items:
        try:
            is_dir = item.is_dir()
        except OSError as e:
            out(f"⚠️ 跳过无法访问的项目 {item.name}: {e}")
            continue

        if is_dir:
            entries.append((item, item.name))
            try:
                children = sorted(item.rglob("*"))
            except OSError as e:
                out(f"⚠️ 遍历目录不完整 {item.name}: {e}")
                children = []
            for f in children:
                try:
                    rel = f"{item.name}/{f.relative_to(item).as_posix()}"
                    if f.is_symlink() and not f.exists():
                        out(f"⚠️ 跳过损坏软链接: {rel}")
                        continue
                    if f.is_file():
                        sz = f.stat().st_size
                        entries.append((f, rel))
                        total_bytes += sz
                    elif f.is_dir():
                        entries.append((f, rel))
                except OSError as e:
                    out(f"⚠️ 跳过无法读取的条目 {f.name}: {e}")
        else:
            try:
                if item.is_symlink() and not item.exists():
                    out(f"⚠️ 跳过损坏软链接: {item.name}")
                    continue
                sz = item.stat().st_size
                entries.append((item, item.name))
                total_bytes += sz
            except OSError as e:
                out(f"⚠️ 跳过无法读取的文件 {item.name}: {e}")

    return entries, total_bytes


def next_available_zip_path(parent: Path, stem: str, items: list[Path]) -> Path:
    """同名已存在时改用 `xxx (1).zip`、`xxx (2).zip` ..."""
    candidate = parent / f"{stem}.zip"
    idx = 1
    while candidate.exists() or candidate in items:
        candidate = parent / f"{stem} ({idx}).zip"
        idx += 1
    return candidate


def remove_partial(output_zip: Path) -> None:
    try:
        output_zip.unlink(missing_ok=True)
    except OSError:
        pass


# ==================== 引擎 A：7za.exe ====================
def compress_with_7za(sevenza: Path, items: list[Path], output_zip: Path,
                      out, can_print: bool) -> None:
    cmd = [
        str(sevenza), "a", "-tzip", "-mm=Deflate", "-mx=9", "-mmt=on",
        "-y", "-bso0", "-bsp1", "-bse2",
        *SEVENZA_EXTRA,
        str(output_zip), *[str(p) for p in items],
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=flags,
    )
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    tail = b""
    last_pct = -1.0
    spin_idx = 0
    spin_chars = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    t0 = time.perf_counter()

    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(256)
            if not chunk:
                break
            data = tail + chunk
            text = data.decode("utf-8", "replace")
            stdout_chunks.append(text)
            for m in re.finditer(rb"(\d{1,3})%", data):
                pct = float(min(100, int(m.group(1))))
                elapsed = time.perf_counter() - t0
                spin = spin_chars[spin_idx % len(spin_chars)]
                spin_idx += 1
                if pct != last_pct or can_print:
                    last_pct = pct
                    if can_print:
                        try:
                            bar = format_bar(pct, spinner=spin if pct < 100 else "✓")
                            print(f"\r   {bar}  {elapsed:5.1f}s", end="", flush=True)
                        except Exception:
                            pass
            tail = data[-8:]

        err_bytes = proc.stderr.read() if proc.stderr is not None else b""
        if err_bytes:
            stderr_chunks.append(err_bytes.decode("utf-8", "replace"))
        proc.wait()
    except BaseException:
        try:
            proc.kill()
            proc.wait()
        except Exception:
            pass
        remove_partial(output_zip)
        raise

    if can_print and last_pct >= 0:
        elapsed = time.perf_counter() - t0
        try:
            print(f"\r   {format_bar(100.0, spinner='✓')}  {elapsed:5.1f}s", flush=True)
        except Exception:
            out("")

    err_text = re.sub(r"[\r\b]+", " ", "".join(stderr_chunks)).strip()
    out_text = re.sub(r"[\r\b]+", " ", "".join(stdout_chunks)).strip()

    if err_text:
        out("   [7za 日志/警告]")
        for line in err_text.splitlines()[-20:]:
            out(f"   │ {line}")
    elif out_text and proc.returncode != 0:
        out(f"   │ {out_text[-400:]}")

    if proc.returncode != 0:
        remove_partial(output_zip)
        detail = (err_text or out_text)[-400:]
        raise RuntimeError(f"7za 返回码 {proc.returncode}｜{detail}")


# ==================== 引擎 B：deflate (libdeflate 12) ====================
def compress_with_deflate(entries: list[tuple[Path, str]], total_bytes: int,
                          output_zip: Path, out, can_print: bool) -> None:
    import deflate

    lock = threading.Lock()
    state = {
        "arc": "",
        "size": 0,
        "done_bytes": 0,
        "encoding": False,
        "stop": False,
    }
    t0 = time.perf_counter()

    def render_live(spin: str = "") -> None:
        if not can_print:
            return
        with lock:
            done_b = state["done_bytes"]
            cur_sz = state["size"] if state["encoding"] else 0
            arc = state["arc"]
            encoding = state["encoding"]
        est_bytes = min(total_bytes, done_b + int(cur_sz * 0.5)) if total_bytes else total_bytes
        pct = (est_bytes / total_bytes * 100.0) if total_bytes else 100.0
        elapsed = time.perf_counter() - t0
        bar = format_bar(pct, spinner=spin if encoding else "·")
        label = f"编码 {arc}" if encoding else "就绪"
        line = f"\r   {bar}  {elapsed:5.1f}s  {label}"
        try:
            print(line[:110].ljust(110), end="", flush=True)
        except Exception:
            pass

    def ticker() -> None:
        chars = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        i = 0
        while True:
            with lock:
                if state["stop"]:
                    break
                encoding = state["encoding"]
            if encoding:
                render_live(chars[i % len(chars)])
                i += 1
            time.sleep(0.12)

    class BufferedCompressor:
        """libdeflate 不是流式的：先攒整个文件，flush 时一次压完。"""
        def __init__(self):
            self._buf = bytearray()

        def compress(self, data):
            self._buf += data
            return b""

        def flush(self):
            data = bytes(self._buf)
            self._buf = bytearray()
            if not data:
                return b"\x03\x00"
            with lock:
                state["encoding"] = True
            try:
                return deflate.deflate_compress(data, LIBDEFLATE_LEVEL)
            finally:
                with lock:
                    state["encoding"] = False

    orig = getattr(zipfile, "_get_compressor", None)
    if orig is None:
        raise RuntimeError("当前 Python 的 zipfile 不支持替换压缩器")

    def patched(compress_type, compresslevel=None):
        if compress_type == zipfile.ZIP_DEFLATED:
            return BufferedCompressor()
        return orig(compress_type, compresslevel)

    total_files = sum(1 for p, _ in entries if p.is_file())
    done_files = 0
    zipfile._get_compressor = patched

    worker = threading.Thread(target=ticker, daemon=True)
    if can_print:
        worker.start()

    try:
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=9, allowZip64=True) as zf:
            for p, arc in entries:
                if not p.is_file():
                    zf.write(p, arc)
                    if can_print:
                        try:
                            print("\r" + " " * 110 + "\r", end="", flush=True)
                        except Exception:
                            pass
                    out(f"   [目录] {arc}/")
                    continue

                done_files += 1
                size = p.stat().st_size
                with lock:
                    state["arc"] = arc
                    state["size"] = size
                    state["encoding"] = False

                if size > BIG_FILE_WARN_MB * 1024 * 1024:
                    if can_print:
                        try:
                            print("\r" + " " * 110 + "\r", end="", flush=True)
                        except Exception:
                            pass
                    out(f"   ⚠️ 大文件 {arc} ({human_size(size)})，约需 {human_size(size)} 内存")

                f_t0 = time.perf_counter()
                zf.write(p, arc)
                dt = time.perf_counter() - f_t0

                with lock:
                    state["done_bytes"] += size
                    done_b = state["done_bytes"]
                    state["encoding"] = False

                pct = (done_b / total_bytes * 100.0) if total_bytes else 100.0
                if can_print:
                    try:
                        print("\r" + " " * 110 + "\r", end="", flush=True)
                    except Exception:
                        pass
                out(
                    f"   [{done_files}/{total_files}] {format_bar(pct, width=16)} "
                    f"{arc} ({human_size(size)}, {dt:.2f}s)"
                )
    except BaseException:
        remove_partial(output_zip)
        raise
    finally:
        with lock:
            state["stop"] = True
        zipfile._get_compressor = orig
        if can_print:
            worker.join(timeout=0.5)
            try:
                print(f"\r   {format_bar(100.0, spinner='✓')}".ljust(110), flush=True)
            except Exception:
                pass


# ==================== 主流程 ====================
def main() -> int:
    app_dir = get_app_dir()
    can_print, is_tty = detect_console_state()

    def out(msg: str) -> None:
        if can_print:
            try:
                print(msg, flush=True)
            except Exception:
                pass

    sevenza, sevenza_kind = resolve_7za(app_dir)

    if len(sys.argv) == 2 and sys.argv[1] in ("--check", "--help", "/?"):
        out(f"Python {sys.version.split()[0]}")
        out(f"目录: {app_dir}")
        if sevenza:
            kind_cn = "外置 7za.exe" if sevenza_kind == "external" else "内置 7za.exe (onefile)"
            out(f"引擎: {kind_cn} ({sevenza})")
        else:
            try:
                import deflate  # noqa: F401
                ver = getattr(deflate, "__version__", "未知版本")
                out(f"引擎: 回退 libdeflate {LIBDEFLATE_LEVEL} (deflate 包 {ver})")
            except ImportError:
                out("引擎: 无！请 pip install deflate，或提供 7za.exe（外置/打包内置）")
        safe_pause(is_tty)
        return 0

    if len(sys.argv) < 2:
        out("❌ 请将文件/文件夹拖放到本程序上（--check 查看引擎）")
        safe_pause(is_tty)
        return 1

    items = normalize_argv_paths(sys.argv[1:])
    if not items:
        out("❌ 未找到有效的拖放文件/文件夹")
        safe_pause(is_tty)
        return 1

    if sevenza:
        engine = "7za"
        if sevenza_kind == "external":
            engine_desc = f"外置 7za.exe (Deflate -mx=9) [{sevenza}]"
        else:
            engine_desc = f"内置 7za.exe (onefile, Deflate -mx=9) [{sevenza}]"
    else:
        try:
            import deflate  # noqa: F401
        except ImportError:
            out("❌ 没找到外置/内置 7za.exe，也没装 deflate 包")
            out("   二选一：pip install deflate  或  提供 7za.exe")
            safe_pause(is_tty)
            return 1
        engine = "deflate"
        engine_desc = f"回退 libdeflate {LIBDEFLATE_LEVEL} (deflate 包)"

    first = items[0]
    output_zip = next_available_zip_path(first.parent, first.stem, items)

    out(f"📁 源文件 ({len(items)} 项):")
    for item in items:
        out(f"   • {item.name}")
    out(f"\n🎯 输出: {output_zip.name}")
    out(f"⚡ 引擎: {engine_desc}\n")

    t_start = time.perf_counter()
    try:
        if engine == "7za":
            _, total_bytes = collect_entries(items, out)
            compress_with_7za(sevenza, items, output_zip, out, can_print)
        else:
            entries, total_bytes = collect_entries(items, out)
            compress_with_deflate(entries, total_bytes, output_zip, out, can_print)

        total_elapsed = time.perf_counter() - t_start
        zip_size = output_zip.stat().st_size
        ratio = (1 - zip_size / total_bytes) * 100 if total_bytes else 0
        out(f"\n✅ 压缩完成！（总耗时 {total_elapsed:.2f}s）")
        out(f"   大小: {human_size(zip_size)} (压缩率 {ratio:.1f}%)")
    except Exception as e:
        out(f"\n❌ 压缩失败: {e}")
        safe_pause(is_tty)
        return 1

    out("\n🗑️  正在将源文件移至回收站...")
    failed = []
    for item in items:
        try:
            if item == output_zip:
                continue
            send2trash(os.fspath(item))
            out(f"   ✓ {item.name}")
        except Exception as e:
            failed.append(item.name)
            out(f"   ✗ {item.name} ({e})")

    if failed:
        out(f"\n⚠️  {len(failed)} 项未移动（可能被占用）")
    else:
        out("\n✅ 全部源文件已移入回收站")

    safe_pause(is_tty)
    return 0


if __name__ == "__main__":
    sys.exit(main())
