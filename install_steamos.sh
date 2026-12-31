#!/usr/bin/env bash
set -euo pipefail

# Galgame_Manager installer for SteamOS Desktop Mode (zero root, survives OS updates).
# Normally invoked automatically with a graphical progress bar via Galgame_Manager.desktop -> launch.sh.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/Galgame_Manager"
VENV_DIR="$APP_HOME/venv"
BIN_DIR="$APP_HOME/bin"
SRC_DST="$APP_HOME/app"

# Detect UI language (zh / ja / en) matching launch.sh
RAW_LANG="$(printf '%s' "${LC_ALL:-${LANGUAGE:-${LC_MESSAGES:-${LANG:-zh}}}}" | tr '[:upper:]' '[:lower:]')"
case "$RAW_LANG" in
  ja*) UI_LANG="ja" ;;
  zh*) UI_LANG="zh" ;;
  *)   UI_LANG="en" ;;
esac

if [[ "$UI_LANG" == "ja" ]]; then
  MSG_STEP_1="プログラムファイルをコピー中..."
  MSG_STEP_2="Python と PySide6 を導入中（初回 約 1〜3 分）..."
  MSG_STEP_3="補助ツールをダウンロード中 (winetricks / 7zz / waifu2x)..."
  MSG_STEP_4="ショートカットを作成中..."
  MSG_UV_FALLBACK="    システム Python に ensurepip/venv がないため、uv で自動構築します..."
  MSG_WARN_WT="    警告: winetricks のダウンロードに失敗しました（任意コンポーネントのため続行します）"
  MSG_WARN_7Z="    警告: 7zz のダウンロードに失敗しました（任意コンポーネントのため続行します）"
  MSG_DONE="Galgame_Manager のセットアップが完了しました！"
elif [[ "$UI_LANG" == "en" ]]; then
  MSG_STEP_1="Copying application files..."
  MSG_STEP_2="Installing Python & PySide6 (first run ~1-3 min)..."
  MSG_STEP_3="Downloading optional tools (winetricks / 7zz / waifu2x)..."
  MSG_STEP_4="Creating shortcuts..."
  MSG_UV_FALLBACK="    System Python lacks ensurepip/venv; provisioning automatically via uv..."
  MSG_WARN_WT="    Warning: winetricks download failed (optional component, continuing)"
  MSG_WARN_7Z="    Warning: 7zz download failed (optional component, continuing)"
  MSG_DONE="Galgame_Manager setup complete!"
else
  MSG_STEP_1="复制程序文件..."
  MSG_STEP_2="安装 Python 与 PySide6（首次约 1~3 分钟）..."
  MSG_STEP_3="下载可选工具 (winetricks / 7zz / waifu2x)..."
  MSG_STEP_4="创建快捷方式..."
  MSG_UV_FALLBACK="    系统 Python 缺少 ensurepip/venv，使用独立版 uv 自动配置环境..."
  MSG_WARN_WT="    警告: winetricks 下载失败（可选组件，不影响主程序安装）"
  MSG_WARN_7Z="    警告: 7zz 下载失败（可选组件，不影响标准镜像直挂）"
  MSG_DONE="Galgame_Manager 安装完成！"
fi

SKIP_EXTRAS=0
CLI_ONLY=0
EXTRAS_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --skip-extras) SKIP_EXTRAS=1 ;;
    --cli-only) CLI_ONLY=1 ;;
    --extras-only) EXTRAS_ONLY=1 ;;
    -h|--help)
      echo "Usage: $0 [--cli-only] [--skip-extras] [--extras-only]"
      echo "  --cli-only     CLI mode only (skip PySide6)"
      echo "  --skip-extras  Skip optional winetricks / 7zz download"
      echo "  --extras-only  Install optional winetricks / 7zz and desktop shortcuts only"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: $0 [--cli-only] [--skip-extras] [--extras-only]" >&2
      exit 2
      ;;
  esac
done

emit_step() {
  echo "GALGAME_MANAGER_STEP:$1:4:$2"
  echo "==> [$1/4] $2"
}

if [[ "$EXTRAS_ONLY" -eq 0 ]]; then
  emit_step 1 "$MSG_STEP_1"
  mkdir -p "$APP_HOME" "$BIN_DIR" "$SRC_DST"

  if [[ "$SCRIPT_DIR" != "$SRC_DST" ]]; then
    rm -rf "$SRC_DST/src"
    cp -r "$SCRIPT_DIR/src" "$SRC_DST/src"
    find "$SRC_DST/src" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
    find "$SRC_DST/src" -type f -name "*.py[cod]" -delete 2>/dev/null || true
    cp "$SCRIPT_DIR/pyproject.toml" "$SCRIPT_DIR/run_galgame_manager.sh" "$SCRIPT_DIR/launch.sh" "$SCRIPT_DIR/install_steamos.sh" "$SCRIPT_DIR/uninstall_steamos.sh" "$SRC_DST/"
    cp -f "$SCRIPT_DIR"/README*.md "$SRC_DST/" 2>/dev/null || true
  fi
  chmod +x "$SRC_DST/run_galgame_manager.sh" "$SRC_DST/launch.sh" "$SRC_DST/install_steamos.sh" "$SRC_DST/uninstall_steamos.sh"
  chmod +x "$SRC_DST/src/galgame_manager/cunny_bin/cunny-run" "$SRC_DST/src/galgame_manager/cunny_bin/gamescope-cunny" 2>/dev/null || true
else
  mkdir -p "$APP_HOME" "$BIN_DIR" "$SRC_DST"
fi

if [[ "$CLI_ONLY" -eq 0 && "$EXTRAS_ONLY" -eq 0 ]]; then
  emit_step 2 "$MSG_STEP_2"
  if python3 -m venv "$VENV_DIR" 2>/dev/null && "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1; then
    "$VENV_DIR/bin/python" -m pip install --upgrade pip
    "$VENV_DIR/bin/python" -m pip install -e "$SRC_DST[gui]"
  else
    echo "$MSG_UV_FALLBACK"
    rm -rf "$VENV_DIR"
    UV_BIN="$(command -v uv || true)"
    if [[ -z "$UV_BIN" && -x "$HOME/.local/bin/uv" ]]; then
      UV_BIN="$HOME/.local/bin/uv"
    elif [[ -z "$UV_BIN" && -x "$HOME/.cargo/bin/uv" ]]; then
      UV_BIN="$HOME/.cargo/bin/uv"
    fi
    if [[ -z "$UV_BIN" ]]; then
      curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
      if [[ -x "$HOME/.local/bin/uv" ]]; then
        UV_BIN="$HOME/.local/bin/uv"
      elif [[ -x "$HOME/.cargo/bin/uv" ]]; then
        UV_BIN="$HOME/.cargo/bin/uv"
      else
        UV_BIN="$(command -v uv)"
      fi
    fi
    "$UV_BIN" venv "$VENV_DIR" --python 3.12
    "$UV_BIN" pip install --python "$VENV_DIR/bin/python" -e "$SRC_DST[gui]"
  fi
fi

# Optional helper binaries (only used as fallbacks / optional presets)
if [[ "$SKIP_EXTRAS" -eq 0 ]]; then
  emit_step 3 "$MSG_STEP_3"
  if [[ ! -x "$BIN_DIR/winetricks" ]] && ! command -v winetricks >/dev/null 2>&1; then
    if curl -fsSL --connect-timeout 15 --max-time 60 \
      "https://raw.githubusercontent.com/Winetricks/winetricks/master/src/winetricks" \
      -o "$BIN_DIR/winetricks.tmp"; then
      chmod +x "$BIN_DIR/winetricks.tmp"
      mv "$BIN_DIR/winetricks.tmp" "$BIN_DIR/winetricks"
    else
      rm -f "$BIN_DIR/winetricks.tmp"
      echo "$MSG_WARN_WT"
    fi
  fi

  if [[ ! -x "$BIN_DIR/7zz" ]] && ! command -v 7zz >/dev/null 2>&1 && ! command -v 7z >/dev/null 2>&1; then
    ARCH="$(uname -m)"
    if [[ "$ARCH" == "x86_64" ]]; then
      TMP_TAR="$APP_HOME/7z.tar.xz"
      if curl -fsSL --connect-timeout 15 --max-time 90 \
        "https://www.7-zip.org/a/7z2409-linux-x64.tar.xz" -o "$TMP_TAR"; then
        tar -xJf "$TMP_TAR" -C "$BIN_DIR" 7zz 2>/dev/null || true
        [[ -f "$BIN_DIR/7zz" ]] && chmod +x "$BIN_DIR/7zz"
      else
        echo "$MSG_WARN_7Z"
      fi
      rm -f "$TMP_TAR"
    fi
  fi

  if [[ ! -x "$BIN_DIR/waifu2x/waifu2x-ncnn-vulkan" ]]; then
    ARCH="$(uname -m)"
    if [[ "$ARCH" == "x86_64" ]]; then
      TMP_ZIP="$APP_HOME/waifu2x.zip"
      TMP_DIR="$APP_HOME/.waifu2x_extract"
      if curl -fsSL --connect-timeout 15 --max-time 120 \
        "https://github.com/nihui/waifu2x-ncnn-vulkan/releases/download/20250915/waifu2x-ncnn-vulkan-20250915-linux.zip" \
        -o "$TMP_ZIP"; then
        rm -rf "$TMP_DIR"
        mkdir -p "$BIN_DIR/waifu2x/models-cunet" "$TMP_DIR"
        python3 -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$TMP_ZIP" "$TMP_DIR" 2>/dev/null || true
        W2X_ROOT="$TMP_DIR/waifu2x-ncnn-vulkan-20250915-linux"
        if [[ -f "$W2X_ROOT/waifu2x-ncnn-vulkan" ]]; then
          cp "$W2X_ROOT/waifu2x-ncnn-vulkan" "$BIN_DIR/waifu2x/waifu2x-ncnn-vulkan"
          chmod +x "$BIN_DIR/waifu2x/waifu2x-ncnn-vulkan"
          cp "$W2X_ROOT"/models-cunet/*scale2.0x_model.* "$BIN_DIR/waifu2x/models-cunet/" 2>/dev/null || true
        fi
      fi
      rm -rf "$TMP_ZIP" "$TMP_DIR"
    fi
  fi
fi

emit_step 4 "$MSG_STEP_4"
mkdir -p "$HOME/.local/bin"
ln -sfn "$SRC_DST/run_galgame_manager.sh" "$HOME/.local/bin/galgame_manager"

if [[ "$CLI_ONLY" -eq 0 ]]; then
  PY_BIN="$VENV_DIR/bin/python"
  [[ -x "$PY_BIN" ]] || PY_BIN="python3"
  PYTHONPATH="$SRC_DST/src" "$PY_BIN" -c "from galgame_manager.core.desktop import create_desktop_shortcuts; from galgame_manager.core.cunny import ensure_cunny_steam_launcher; create_desktop_shortcuts(); ensure_cunny_steam_launcher()"
fi

echo "✓ $MSG_DONE"
