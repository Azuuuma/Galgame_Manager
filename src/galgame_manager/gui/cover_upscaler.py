"""2x cover upscaler powered by waifu2x-ncnn-vulkan with CuNNy 4x16-NVL OpenGL fallback."""

from __future__ import annotations

import array
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable

from ..config import data_dir
from ..core.cunny import bundled_cunny_dir
from ..core.metadata import inspect_image_dimensions
from ..core.utils import atomic_write_bytes, sanitized_env, terminate_process_group

CUNNY_COVER_WEIGHTS_NAME = "cunny_4x16_nvl.bin"
CUNNY_WEIGHTS_MAGIC = b"CNY1"
UPSCALE_MIN_DIM = 16
UPSCALE_MAX_DIM = 4096

_GL_RGBA8 = 0x8058
_GL_RGBA16F = 0x881A
_GL_TEXTURE_2D = 0x0DE1
_GL_TEXTURE0 = 0x84C0
_GL_TEXTURE_MIN_FILTER = 0x2801
_GL_TEXTURE_MAG_FILTER = 0x2800
_GL_TEXTURE_WRAP_S = 0x2802
_GL_TEXTURE_WRAP_T = 0x2803
_GL_NEAREST = 0x2600
_GL_CLAMP_TO_EDGE = 0x812F
_GL_TRIANGLES = 0x0004
_GL_BLEND = 0x0BE2
_GL_DEPTH_TEST = 0x0B71


def weights_file_path() -> Path:
    """Return the path to the bundled CuNNy 4x16-NVL binary weight file."""
    return bundled_cunny_dir() / CUNNY_COVER_WEIGHTS_NAME


def load_cunny_4x16_weights(path: Path | None = None) -> dict[str, tuple[tuple[int, ...], array.array]]:
    """Load CuNNy 4x16-NVL float32 weights without numpy or pickle."""
    target = path or weights_file_path()
    raw = target.read_bytes()
    if len(raw) < 8 or raw[:4] != CUNNY_WEIGHTS_MAGIC:
        raise ValueError(f"Invalid CuNNy weights magic in {target}")
    header_len = struct.unpack_from("<I", raw, 4)[0]
    header_end = 8 + header_len
    if header_end > len(raw):
        raise ValueError(f"Truncated CuNNy weights header in {target}")
    header = json.loads(raw[8:header_end].decode("utf-8"))
    tensors_spec = header.get("tensors")
    if not isinstance(tensors_spec, list) or not tensors_spec:
        raise ValueError("Missing tensor metadata in CuNNy weights")

    out: dict[str, tuple[tuple[int, ...], array.array]] = {}
    offset = header_end
    for item in tensors_spec:
        name = str(item[0])
        shape = tuple(int(d) for d in item[1])
        count = 1
        for d in shape:
            count *= d
        nbytes = count * 4
        if offset + nbytes > len(raw):
            raise ValueError(f"Truncated tensor '{name}' in CuNNy weights")
        vals = array.array("f")
        vals.frombytes(raw[offset : offset + nbytes])
        if struct.pack("=H", 1) != struct.pack("<H", 1):
            vals.byteswap()
        out[name] = (shape, vals)
        offset += nbytes
    return out


def _w_at(
    tensor: tuple[tuple[int, ...], array.array],
    oc: int,
    ic: int,
    ky: int,
    kx: int,
) -> float:
    shape, vals = tensor
    _och, ich, kh, kw = shape
    return vals[((oc * ich + ic) * kh + ky) * kw + kx]


def _fmt_f(v: float) -> str:
    return f"{v:.5g}"


def _shader_header(gles: bool) -> str:
    if gles:
        return "#version 300 es\nprecision highp float;\nprecision highp int;\n"
    return "#version 330 core\n"


def build_fullscreen_vertex_shader(*, gles: bool = False) -> str:
    """Return a minimal vertex shader emitting a fullscreen triangle from `gl_VertexID`."""
    return (
        _shader_header(gles)
        + "void main() {\n"
        + "    vec2 pos = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        + "    gl_Position = vec4(pos, 0.0, 1.0);\n"
        + "}\n"
    )


def _build_cin_fragment_shader(
    weights: dict[str, tuple[tuple[int, ...], array.array]],
    *,
    gles: bool = False,
) -> str:
    w_t = weights["cin.weight"]
    b_t = weights["cin.bias"][1]
    lines: list[str] = [
        _shader_header(gles),
        "uniform sampler2D u_src;",
        "uniform vec2 u_src_size;",
        "out vec4 fragColor;",
        "void main() {",
        "    ivec2 fpos = ivec2(gl_FragCoord.xy);",
        "    ivec2 pos = fpos >> 1;",
        "    int og = ((fpos.y & 1) << 1) | (fpos.x & 1);",
        "    ivec2 maxp = ivec2(u_src_size + vec2(0.5)) - ivec2(1);",
    ]
    for ky in range(3):
        dy = ky - 1
        for kx in range(3):
            dx = kx - 1
            lines.append(
                f"    vec3 s{ky}{kx} = texelFetch(u_src, clamp(pos + ivec2({dx}, {dy}), ivec2(0), maxp), 0).rgb;"
            )
    lines.append("    vec4 acc = vec4(0.0);")
    for og in range(4):
        kw_if = "if" if og == 0 else "else if"
        cond = f" (og == {og})" if og < 3 else ""
        branch = f"    {kw_if}{cond} {{" if og < 3 else "    else {"
        lines.append(branch)
        b_vals = ", ".join(_fmt_f(b_t[4 * og + c]) for c in range(4))
        lines.append(f"        acc = vec4({b_vals});")
        for ky in range(3):
            for kx in range(3):
                cols: list[str] = []
                for ic in range(3):
                    for r in range(4):
                        cols.append(_fmt_f(_w_at(w_t, 4 * og + r, ic, ky, kx)))
                lines.append(f"        acc += mat3x4({', '.join(cols)}) * s{ky}{kx};")
        lines.append("    }")
    lines.append("    fragColor = clamp(acc, vec4(0.0), vec4(1.0));")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _build_hidden_conv_fragment_shader(
    weights: dict[str, tuple[tuple[int, ...], array.array]],
    layer_name: str,
    *,
    gles: bool = False,
) -> str:
    w_t = weights[f"{layer_name}.weight"]
    lines: list[str] = [
        _shader_header(gles),
        "uniform sampler2D u_feat;",
        "uniform vec2 u_src_size;",
        "out vec4 fragColor;",
        "void main() {",
        "    ivec2 fpos = ivec2(gl_FragCoord.xy);",
        "    ivec2 pos = fpos >> 1;",
        "    int og = ((fpos.y & 1) << 1) | (fpos.x & 1);",
        "    ivec2 maxp = ivec2(u_src_size + vec2(0.5)) - ivec2(1);",
        "    vec4 acc = vec4(0.0);",
    ]
    for ig in range(4):
        gx = ig & 1
        gy = ig >> 1
        for ky in range(3):
            dy = ky - 1
            for kx in range(3):
                dx = kx - 1
                lines.append(
                    f"    vec4 s{ig}_{ky}{kx} = texelFetch(u_feat, "
                    f"clamp(pos + ivec2({dx}, {dy}), ivec2(0), maxp) * 2 + ivec2({gx}, {gy}), 0);"
                )
    for og in range(4):
        if og == 0:
            lines.append("    if (og == 0) {")
        elif og < 3:
            lines.append(f"    else if (og == {og}) {{")
        else:
            lines.append("    else {")
        for ig in range(4):
            for ky in range(3):
                for kx in range(3):
                    cols: list[str] = []
                    for c in range(4):
                        for r in range(4):
                            cols.append(_fmt_f(_w_at(w_t, 4 * og + r, 4 * ig + c, ky, kx)))
                    lines.append(f"        acc += mat4({', '.join(cols)}) * s{ig}_{ky}{kx};")
        lines.append("    }")
    lines.append("    fragColor = clamp(acc, vec4(0.0), vec4(1.0));")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _build_cout_shuffle_fragment_shader(
    weights: dict[str, tuple[tuple[int, ...], array.array]],
    *,
    gles: bool = False,
) -> str:
    w_t = weights["cout.weight"]
    b_t = weights["cout.bias"][1]
    lines: list[str] = [
        _shader_header(gles),
        "uniform sampler2D u_feat;",
        "uniform sampler2D u_src;",
        "uniform vec2 u_src_size;",
        "out vec4 fragColor;",
        "void main() {",
        "    ivec2 opos = ivec2(gl_FragCoord.xy);",
        "    ivec2 pos = opos >> 1;",
        "    int sub = ((opos.y & 1) << 1) | (opos.x & 1);",
        "    ivec2 maxp = ivec2(u_src_size + vec2(0.5)) - ivec2(1);",
        "    vec2 uv = (vec2(opos) + vec2(0.5)) / (u_src_size * 2.0);",
        "    vec3 base_rgb = texture(u_src, uv).rgb;",
        "    vec3 delta = vec3(0.0);",
    ]
    for ig in range(4):
        gx = ig & 1
        gy = ig >> 1
        for ky in range(3):
            dy = ky - 1
            for kx in range(3):
                dx = kx - 1
                lines.append(
                    f"    vec4 s{ig}_{ky}{kx} = texelFetch(u_feat, "
                    f"clamp(pos + ivec2({dx}, {dy}), ivec2(0), maxp) * 2 + ivec2({gx}, {gy}), 0);"
                )
    for sub in range(4):
        if sub == 0:
            lines.append("    if (sub == 0) {")
        elif sub < 3:
            lines.append(f"    else if (sub == {sub}) {{")
        else:
            lines.append("    else {")
        b_vals = ", ".join(_fmt_f(b_t[ch * 4 + sub]) for ch in range(3))
        lines.append(f"        delta = vec3({b_vals});")
        for ig in range(4):
            for ky in range(3):
                for kx in range(3):
                    cols: list[str] = []
                    for c in range(4):
                        for ch in range(3):
                            cols.append(_fmt_f(_w_at(w_t, ch * 4 + sub, 4 * ig + c, ky, kx)))
                    lines.append(f"        delta += mat4x3({', '.join(cols)}) * s{ig}_{ky}{kx};")
        lines.append("    }")
    lines.append("    fragColor = vec4(clamp(base_rgb + delta, vec3(0.0), vec3(1.0)), 1.0);")
    lines.append("}")
    return "\n".join(lines) + "\n"


def build_cunny_gl_shaders(
    weights: dict[str, tuple[tuple[int, ...], array.array]],
    *,
    gles: bool = False,
) -> dict[str, str]:
    """Build the vertex shader and 6 fragment shaders for CuNNy 4x16-NVL."""
    return {
        "vert": build_fullscreen_vertex_shader(gles=gles),
        "cin": _build_cin_fragment_shader(weights, gles=gles),
        "conv0": _build_hidden_conv_fragment_shader(weights, "conv.0", gles=gles),
        "conv1": _build_hidden_conv_fragment_shader(weights, "conv.1", gles=gles),
        "conv2": _build_hidden_conv_fragment_shader(weights, "conv.2", gles=gles),
        "conv3": _build_hidden_conv_fragment_shader(weights, "conv.3", gles=gles),
        "cout": _build_cout_shuffle_fragment_shader(weights, gles=gles),
    }


def upscaled_cover_cache_path(source_path: Path, *, cache_root: Path | None = None) -> Path | None:
    """Return the deterministic cached PNG path for a CuNNy-upscaled copy of `source_path`."""
    try:
        st = source_path.stat()
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    root = cache_root or (data_dir() / "covers" / "upscaled_cunny_4x16")
    key = f"4x16-nvl:v3:{source_path.resolve()}:{st.st_mtime_ns}:{st.st_size}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return root / f"{digest}.png"


def waifu2x_cover_cache_path(source_path: Path, *, cache_root: Path | None = None) -> Path | None:
    """Return the deterministic cached PNG path for a waifu2x 2x upscaled copy of `source_path`."""
    try:
        st = source_path.stat()
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    root = cache_root or (data_dir() / "covers" / "upscaled_waifu2x_2x")
    key = f"waifu2x-cunet-2x-n1:v1:{source_path.resolve()}:{st.st_mtime_ns}:{st.st_size}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return root / f"{digest}.png"


def find_waifu2x_runtime(
    extra_dirs: list[Path] | None = None,
) -> tuple[Path, Path, int] | None:
    """Locate `waifu2x-ncnn-vulkan` and its 2x anime model directory.

    Returns `(binary_path, model_dir, noise_level)` preferring `models-cunet` (`-n 1` light denoise),
    then `models-upconv_7_anime_style_art_rgb`, or `None` if not installed.
    """
    candidates: list[Path] = [
        data_dir() / "bin" / "waifu2x" / "waifu2x-ncnn-vulkan",
        data_dir() / "bin" / "waifu2x-ncnn-vulkan",
        bundled_cunny_dir() / "waifu2x" / "waifu2x-ncnn-vulkan",
    ]
    for d in extra_dirs or []:
        candidates.append(d / "waifu2x-ncnn-vulkan")
        candidates.append(d / "waifu2x" / "waifu2x-ncnn-vulkan")
    which_bin = shutil.which("waifu2x-ncnn-vulkan")
    if which_bin:
        candidates.append(Path(which_bin))

    for bin_path in candidates:
        try:
            if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
                continue
        except OSError:
            continue
        base_dir = bin_path.resolve().parent
        model_checks = (
            (base_dir / "models-cunet", "noise1_scale2.0x_model", 1),
            (base_dir / "models-cunet", "noise0_scale2.0x_model", 0),
            (base_dir / "models-cunet", "scale2.0x_model", -1),
            (base_dir / "models-upconv_7_anime_style_art_rgb", "noise1_scale2.0x_model", 1),
            (base_dir / "models-upconv_7_anime_style_art_rgb", "scale2.0x_model", -1),
        )
        for mdir, stem, noise in model_checks:
            if (mdir / f"{stem}.param").is_file() and (mdir / f"{stem}.bin").is_file():
                return bin_path.resolve(), mdir, noise
    return None


class Waifu2xCoverUpscaler:
    """Dedicated anime-art 2x cover upscaler powered by `waifu2x-ncnn-vulkan` (Vulkan GPU)."""

    def __init__(
        self,
        *,
        extra_dirs: list[Path] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._extra_dirs = extra_dirs
        self._log = log
        self._runtime = find_waifu2x_runtime(extra_dirs=extra_dirs)
        self._logged_init = False
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[str] | None = None
        self._cancelled = False

    def cancel(self) -> None:
        """Stop any in-flight waifu2x subprocess cleanly on shutdown."""
        with self._proc_lock:
            self._cancelled = True
            proc = self._active_proc
        if proc is not None:
            terminate_process_group(proc, term_timeout=1.0, kill_timeout=0.5)

    def _emit_log(self, msg: str) -> None:
        if self._log is not None:
            try:
                self._log(msg)
            except Exception:
                pass

    @property
    def available(self) -> bool:
        return self._runtime is not None

    def upscale_cover_file(
        self,
        source_path: Path,
        *,
        cache_root: Path | None = None,
    ) -> Path | None:
        """Upscale `source_path` 2x with waifu2x and cache the PNG, returning the cached path."""
        if self._runtime is None or self._cancelled:
            return None
        dest = waifu2x_cover_cache_path(source_path, cache_root=cache_root)
        if dest is None:
            return None
        try:
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
        except OSError:
            pass
        if not should_upscale_cover_file(source_path):
            return None

        bin_path, model_dir, noise = self._runtime
        if not self._logged_init:
            self._logged_init = True
            self._emit_log(
                f"[waifu2x] Using {model_dir.name} (2x, noise={noise}) for cover upscaling"
            )

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{dest.stem}_",
                suffix=".png",
                dir=str(dest.parent),
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            cmd = [
                str(bin_path),
                "-i",
                str(source_path),
                "-o",
                str(tmp_path),
                "-s",
                "2",
                "-n",
                str(noise),
                "-m",
                str(model_dir),
                "-f",
                "png",
            ]
            proc = subprocess.Popen(
                cmd,
                env=sanitized_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            with self._proc_lock:
                self._active_proc = proc
                cancelled = self._cancelled
            if cancelled:
                terminate_process_group(proc, term_timeout=1.0, kill_timeout=0.5)
                return None
            try:
                stdout_txt, stderr_txt = proc.communicate(timeout=30.0)
            except subprocess.TimeoutExpired:
                terminate_process_group(proc, term_timeout=1.0, kill_timeout=0.5)
                self._emit_log(f"[waifu2x] Timeout on {source_path.name}")
                return None
            finally:
                with self._proc_lock:
                    if self._active_proc is proc:
                        self._active_proc = None
            if self._cancelled:
                return None
            if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                detail = (stderr_txt or stdout_txt or "").strip().splitlines()
                tail = detail[-1] if detail else f"rc={proc.returncode}"
                self._emit_log(f"[waifu2x] Failed on {source_path.name}: {tail}")
                return None
            os.replace(str(tmp_path), str(dest))
            tmp_path = None
            self._emit_log(
                f"[waifu2x] Upscaled {source_path.name} (2x {model_dir.name})"
            )
            return dest
        except Exception as exc:
            self._emit_log(f"[waifu2x] Exception ({source_path.name}): {exc}")
            return None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass


def should_upscale_cover_file(source_path: Path) -> bool:
    """Return True for any non-empty cover file within safe GPU texture bounds (all covers upscaled)."""
    try:
        if not source_path.is_file() or source_path.stat().st_size <= 0:
            return False
        with source_path.open("rb") as fh:
            head = fh.read(65536)
    except OSError:
        return False
    dims = inspect_image_dimensions(head)
    if dims is None:
        # Allow formats whose header isn't parsed by inspect_image_dimensions (e.g. WebP/large-EXIF JPEG)
        # to be decoded and checked directly by QImage.
        return True
    w, h = dims
    longest = max(w, h)
    shortest = min(w, h)
    return shortest >= UPSCALE_MIN_DIM and longest <= UPSCALE_MAX_DIM


class CunnyGLCoverUpscaler:
    """Lazy-initialized offscreen OpenGL 2x upscaler running CuNNy 4x16-NVL on the GUI thread."""

    def __init__(
        self,
        weights_path: Path | None = None,
        *,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._weights_path = weights_path
        self._log = log
        self._initialized = False
        self._available = False
        self._context = None
        self._surface = None
        self._vao = None
        self._programs: dict[str, object] = {}
        self._is_gles = False

    def _emit_log(self, msg: str) -> None:
        if self._log is not None:
            try:
                self._log(msg)
            except Exception:
                pass

    @property
    def available(self) -> bool:
        return self._available

    def _ensure_init(self) -> bool:
        if self._initialized:
            return self._available
        self._initialized = True
        try:
            from PySide6.QtGui import QOffscreenSurface, QOpenGLContext, QSurfaceFormat
            from PySide6.QtOpenGL import (
                QOpenGLShader,
                QOpenGLShaderProgram,
                QOpenGLVertexArrayObject,
            )

            weights = load_cunny_4x16_weights(self._weights_path)
            ctx = None
            surface = None
            is_gles = False
            for mode in ("gl33", "gles30", "default"):
                fmt = QSurfaceFormat()
                if mode == "gl33":
                    fmt.setRenderableType(QSurfaceFormat.RenderableType.OpenGL)
                    fmt.setVersion(3, 3)
                    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
                elif mode == "gles30":
                    fmt.setRenderableType(QSurfaceFormat.RenderableType.OpenGLES)
                    fmt.setVersion(3, 0)
                cand_ctx = QOpenGLContext()
                cand_ctx.setFormat(fmt)
                if not cand_ctx.create():
                    continue
                cand_surf = QOffscreenSurface()
                cand_surf.setFormat(cand_ctx.format())
                cand_surf.create()
                if not cand_surf.isValid() or not cand_ctx.makeCurrent(cand_surf):
                    cand_surf.destroy()
                    continue
                ctx = cand_ctx
                surface = cand_surf
                is_gles = cand_ctx.isOpenGLES()
                break

            if ctx is None or surface is None:
                self._emit_log("[CuNNy-Cover] Failed to create offscreen OpenGL context")
                return False

            self._context = ctx
            self._surface = surface
            self._is_gles = is_gles

            shaders = build_cunny_gl_shaders(weights, gles=is_gles)
            programs: dict[str, QOpenGLShaderProgram] = {}
            for key in ("cin", "conv0", "conv1", "conv2", "conv3", "cout"):
                prog = QOpenGLShaderProgram()
                ok_v = prog.addShaderFromSourceCode(
                    QOpenGLShader.ShaderTypeBit.Vertex, shaders["vert"]
                )
                ok_f = prog.addShaderFromSourceCode(
                    QOpenGLShader.ShaderTypeBit.Fragment, shaders[key]
                )
                if not (ok_v and ok_f and prog.link()):
                    self._emit_log(f"[CuNNy-Cover] Shader '{key}' compile/link failed: {prog.log().strip()}")
                    ctx.doneCurrent()
                    self.cleanup()
                    return False
                programs[key] = prog

            vao = QOpenGLVertexArrayObject()
            vao.create()
            self._vao = vao
            self._programs = programs
            actual_fmt = ctx.format()
            self._emit_log(
                f"[CuNNy-Cover] Initialized CuNNy 4x16-NVL offscreen upscaler "
                f"({'GLES' if is_gles else 'OpenGL'} {actual_fmt.majorVersion()}.{actual_fmt.minorVersion()})"
            )
            ctx.doneCurrent()
            self._available = True
            return True
        except Exception as exc:
            self._emit_log(f"[CuNNy-Cover] Init exception: {exc}")
            self.cleanup()
            return False

    def upscale_qimage(self, image) -> object | None:
        """Upscale a `QImage` by 2x using CuNNy 4x16-NVL; returns a new `QImage` or None."""
        if image is None or image.isNull():
            return None
        w, h = image.width(), image.height()
        if min(w, h) < UPSCALE_MIN_DIM or max(w, h) > UPSCALE_MAX_DIM:
            return None
        if not self._ensure_init():
            return None
        ctx = self._context
        surface = self._surface
        if ctx is None or surface is None or not ctx.makeCurrent(surface):
            return None

        src_tex = None
        fbo_a = None
        fbo_b = None
        fbo_out = None
        try:
            from PySide6.QtGui import QImage
            from PySide6.QtOpenGL import (
                QOpenGLFramebufferObject,
                QOpenGLFramebufferObjectFormat,
                QOpenGLTexture,
            )

            rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
            # QOpenGLTexture(QImage) uploads row 0 (top) to GL texel y=0 directly,
            # matching top-down PyTorch conv/pixel_shuffle and fbo_out.toImage(False).
            src_tex = QOpenGLTexture(
                rgba,
                QOpenGLTexture.MipMapGeneration.DontGenerateMipMaps,
            )
            src_tex.setMinMagFilters(QOpenGLTexture.Filter.Linear, QOpenGLTexture.Filter.Linear)
            src_tex.setWrapMode(QOpenGLTexture.WrapMode.ClampToEdge)
            if not src_tex.isCreated() or src_tex.textureId() == 0:
                self._emit_log("[CuNNy-Cover] Failed to upload source texture")
                return None
            gl = ctx.functions()

            tw, th = w * 2, h * 2
            feat_fmt = QOpenGLFramebufferObjectFormat()
            feat_fmt.setInternalTextureFormat(_GL_RGBA16F)
            fbo_a = QOpenGLFramebufferObject(tw, th, feat_fmt)
            if not fbo_a.isValid():
                feat_fmt.setInternalTextureFormat(_GL_RGBA8)
                fbo_a = QOpenGLFramebufferObject(tw, th, feat_fmt)
            fbo_b = QOpenGLFramebufferObject(tw, th, feat_fmt)

            out_fmt = QOpenGLFramebufferObjectFormat()
            out_fmt.setInternalTextureFormat(_GL_RGBA8)
            fbo_out = QOpenGLFramebufferObject(tw, th, out_fmt)
            if not (fbo_a.isValid() and fbo_b.isValid() and fbo_out.isValid()):
                self._emit_log(f"[CuNNy-Cover] Failed to allocate FBOs for {tw}x{th}")
                return None

            for fbo in (fbo_a, fbo_b):
                gl.glBindTexture(_GL_TEXTURE_2D, fbo.texture())
                gl.glTexParameteri(_GL_TEXTURE_2D, _GL_TEXTURE_MIN_FILTER, _GL_NEAREST)
                gl.glTexParameteri(_GL_TEXTURE_2D, _GL_TEXTURE_MAG_FILTER, _GL_NEAREST)
                gl.glTexParameteri(_GL_TEXTURE_2D, _GL_TEXTURE_WRAP_S, _GL_CLAMP_TO_EDGE)
                gl.glTexParameteri(_GL_TEXTURE_2D, _GL_TEXTURE_WRAP_T, _GL_CLAMP_TO_EDGE)

            if self._vao is not None:
                self._vao.bind()
            gl.glDisable(_GL_BLEND)
            gl.glDisable(_GL_DEPTH_TEST)
            gl.glViewport(0, 0, tw, th)
            fw, fh = float(w), float(h)

            # Pass 1: cin (src -> fbo_a)
            fbo_a.bind()
            prog = self._programs["cin"]
            prog.bind()
            src_tex.bind(0)
            gl.glUniform1i(prog.uniformLocation("u_src"), 0)
            gl.glUniform2f(prog.uniformLocation("u_src_size"), fw, fh)
            gl.glDrawArrays(_GL_TRIANGLES, 0, 3)
            prog.release()
            fbo_a.release()

            # Passes 2..5: conv0..conv3 (ping-pong between fbo_a and fbo_b)
            read_fbo, write_fbo = fbo_a, fbo_b
            for key in ("conv0", "conv1", "conv2", "conv3"):
                write_fbo.bind()
                prog = self._programs[key]
                prog.bind()
                gl.glActiveTexture(_GL_TEXTURE0)
                gl.glBindTexture(_GL_TEXTURE_2D, read_fbo.texture())
                gl.glUniform1i(prog.uniformLocation("u_feat"), 0)
                gl.glUniform2f(prog.uniformLocation("u_src_size"), fw, fh)
                gl.glDrawArrays(_GL_TRIANGLES, 0, 3)
                prog.release()
                write_fbo.release()
                read_fbo, write_fbo = write_fbo, read_fbo

            # Pass 6: cout + pixel_shuffle + bilinear residual (read_fbo + src -> fbo_out)
            fbo_out.bind()
            prog = self._programs["cout"]
            prog.bind()
            gl.glActiveTexture(_GL_TEXTURE0)
            gl.glBindTexture(_GL_TEXTURE_2D, read_fbo.texture())
            gl.glUniform1i(prog.uniformLocation("u_feat"), 0)
            src_tex.bind(1)
            gl.glUniform1i(prog.uniformLocation("u_src"), 1)
            gl.glUniform2f(prog.uniformLocation("u_src_size"), fw, fh)
            gl.glDrawArrays(_GL_TRIANGLES, 0, 3)
            prog.release()
            gl.glActiveTexture(_GL_TEXTURE0)
            gl.glFinish()
            result = fbo_out.toImage(False)
            fbo_out.release()

            if self._vao is not None:
                self._vao.release()
            return result if not result.isNull() else None
        except Exception as exc:
            self._emit_log(f"[CuNNy-Cover] Upscale exception ({w}x{h}): {exc}")
            return None
        finally:
            try:
                if src_tex is not None:
                    src_tex.destroy()
            except Exception:
                pass
            del fbo_out, fbo_b, fbo_a
            ctx.doneCurrent()

    def upscale_cover_file(
        self,
        source_path: Path,
        *,
        cache_root: Path | None = None,
    ) -> Path | None:
        """Upscale `source_path` 2x with CuNNy 4x16-NVL and cache the PNG, returning the cached path."""
        dest = upscaled_cover_cache_path(source_path, cache_root=cache_root)
        if dest is None:
            return None
        try:
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
        except OSError:
            pass
        if not should_upscale_cover_file(source_path):
            return None
        try:
            from PySide6.QtCore import QBuffer, QIODevice
            from PySide6.QtGui import QImage

            img = QImage(str(source_path))
            if img.isNull():
                return None
            out_img = self.upscale_qimage(img)
            if out_img is None or out_img.isNull():
                return None
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            ok = out_img.save(buf, "PNG")
            buf.close()
            raw_png = bytes(buf.data())
            if not ok or not raw_png:
                return None
            atomic_write_bytes(dest, raw_png)
            self._emit_log(
                f"[CuNNy-Cover] Upscaled {source_path.name}: "
                f"{img.width()}x{img.height()} -> {out_img.width()}x{out_img.height()}"
            )
            return dest
        except Exception as exc:
            self._emit_log(f"[CuNNy-Cover] Save exception ({source_path.name}): {exc}")
            return None

    def cleanup(self) -> None:
        """Release all OpenGL resources cleanly."""
        ctx = self._context
        surf = self._surface
        try:
            if ctx is not None and surf is not None and ctx.makeCurrent(surf):
                if self._vao is not None:
                    self._vao.destroy()
                self._programs.clear()
                ctx.doneCurrent()
        except Exception:
            pass
        self._vao = None
        self._programs = {}
        try:
            if surf is not None:
                surf.destroy()
        except Exception:
            pass
        self._surface = None
        self._context = None
        self._available = False


class CoverUpscaleQueue:
    """Non-blocking cover upscaling queue (prefers waifu2x Vulkan worker; falls back to CuNNy GL)."""

    def __init__(
        self,
        parent,
        on_upscaled: Callable[[str, str], None],
        *,
        upscaler: CunnyGLCoverUpscaler | None = None,
        waifu2x: Waifu2xCoverUpscaler | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        from PySide6.QtCore import QObject, QTimer, Signal

        class _Bridge(QObject):
            upscaled = Signal(str, str, str)  # (target_key, raw_path, upscaled_path)
            fallback_to_gl = Signal(str, str)  # (target_key, raw_path)
            log_msg = Signal(str)

        self._bridge = _Bridge(parent)
        self._bridge.upscaled.connect(self._on_bg_upscaled)
        self._bridge.fallback_to_gl.connect(self._enqueue_gl_fallback)
        if log is not None:
            self._bridge.log_msg.connect(log)

        self._upscaler = upscaler or CunnyGLCoverUpscaler(log=log)
        self._waifu2x = (
            waifu2x
            if waifu2x is not None
            else (Waifu2xCoverUpscaler(log=self._bridge.log_msg.emit) if upscaler is None else None)
        )
        self._use_waifu2x = bool(self._waifu2x is not None and self._waifu2x.available)
        self._on_upscaled = on_upscaled
        self._pending: list[tuple[str, Path]] = []
        self._queued_paths: set[str] = set()
        self._failed_paths: set[str] = set()
        self._disabled = False

        # Background queue for waifu2x subprocesses (keeps GUI thread completely responsive)
        self._bg_lock = threading.Lock()
        self._bg_cond = threading.Condition(self._bg_lock)
        self._bg_pending: list[tuple[str, Path]] = []
        self._bg_stop = False
        self._bg_thread: threading.Thread | None = None

        self._timer = QTimer(parent)
        self._timer.setSingleShot(True)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self._process_next)

    def _ensure_bg_worker(self) -> None:
        if self._bg_thread is not None and self._bg_thread.is_alive():
            return
        self._bg_stop = False
        self._bg_thread = threading.Thread(
            target=self._bg_worker_loop,
            name="waifu2x-cover-upscaler",
            daemon=True,
        )
        self._bg_thread.start()

    def _bg_worker_loop(self) -> None:
        while True:
            with self._bg_cond:
                while not self._bg_stop and not self._bg_pending:
                    self._bg_cond.wait(timeout=0.5)
                if self._bg_stop:
                    return
                target_key, src = self._bg_pending.pop(0)
            if self._waifu2x is None:
                return
            out_path = self._waifu2x.upscale_cover_file(src)
            if self._bg_stop:
                return
            if out_path is not None:
                self._bridge.upscaled.emit(target_key, str(src), str(out_path))
            else:
                self._bridge.fallback_to_gl.emit(target_key, str(src))

    def _on_bg_upscaled(self, target_key: str, raw_path: str, upscaled_path: str) -> None:
        self._queued_paths.discard(raw_path)
        if self._disabled:
            return
        self._on_upscaled(target_key, upscaled_path)

    def _enqueue_gl_fallback(self, target_key: str, raw_path: str) -> None:
        if self._disabled:
            self._queued_paths.discard(raw_path)
            return
        src = Path(raw_path)
        self._queued_paths.add(str(src))
        self._pending.append((target_key, src))
        if not self._timer.isActive():
            self._timer.start()

    def prioritize(self, target_key: str) -> None:
        """Move any queued upscale job for `target_key` to the front of the queue."""
        if not target_key or self._disabled:
            return
        with self._bg_cond:
            for idx, (k, _src) in enumerate(self._bg_pending):
                if k == target_key:
                    if idx > 0:
                        self._bg_pending.insert(0, self._bg_pending.pop(idx))
                    break
        for idx, (k, _src) in enumerate(self._pending):
            if k == target_key:
                if idx > 0:
                    self._pending.insert(0, self._pending.pop(idx))
                break

    def resolve_or_enqueue(self, target_key: str, raw_path: str) -> str:
        """Return cached upscaled path immediately if ready; otherwise enqueue and return `raw_path`."""
        if not raw_path or self._disabled:
            return raw_path
        src = Path(raw_path)

        if self._use_waifu2x:
            dest_w2x = waifu2x_cover_cache_path(src)
            if dest_w2x is not None:
                try:
                    if dest_w2x.is_file() and dest_w2x.stat().st_size > 0:
                        return str(dest_w2x)
                except OSError:
                    pass
            key_str = str(src)
            if key_str in self._queued_paths or key_str in self._failed_paths:
                return raw_path
            if not should_upscale_cover_file(src):
                self._failed_paths.add(key_str)
                return raw_path
            self._queued_paths.add(key_str)
            self._ensure_bg_worker()
            with self._bg_cond:
                self._bg_pending.append((target_key, src))
                self._bg_cond.notify()
            return raw_path

        dest = upscaled_cover_cache_path(src)
        if dest is not None:
            try:
                if dest.is_file() and dest.stat().st_size > 0:
                    return str(dest)
            except OSError:
                pass
        key_str = str(src)
        if key_str in self._queued_paths or key_str in self._failed_paths:
            return raw_path
        if not should_upscale_cover_file(src):
            self._failed_paths.add(key_str)
            return raw_path
        self._queued_paths.add(key_str)
        self._pending.append((target_key, src))
        if not self._timer.isActive():
            self._timer.start()
        return raw_path

    def _process_next(self) -> None:
        if self._disabled or not self._pending:
            return
        target_key, src = self._pending.pop(0)
        key_str = str(src)
        self._queued_paths.discard(key_str)
        out_path = self._upscaler.upscale_cover_file(src)
        if out_path is not None:
            self._on_upscaled(target_key, str(out_path))
        else:
            self._failed_paths.add(key_str)
            if self._upscaler._initialized and not self._upscaler.available:
                self._disabled = True
                self._pending.clear()
                self._queued_paths.clear()
                return
        if self._pending:
            self._timer.start()

    def cleanup(self) -> None:
        self._disabled = True
        self._timer.stop()
        with self._bg_cond:
            self._bg_stop = True
            self._bg_pending.clear()
            self._bg_cond.notify_all()
        if self._waifu2x is not None:
            self._waifu2x.cancel()
        if self._bg_thread is not None and self._bg_thread.is_alive():
            self._bg_thread.join(timeout=1.5)
        self._pending.clear()
        self._queued_paths.clear()
        self._upscaler.cleanup()
