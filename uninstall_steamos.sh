#!/usr/bin/env bash
set -euo pipefail

# Galgame_Manager uninstaller for SteamOS Desktop Mode (zero root).
# Supports both GUI confirmation (kdialog / zenity) and CLI flags.
# Installed games (e.g. ~/Documents/Galgame) and Steam compatdata are NOT deleted.

APP_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/Galgame_Manager"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}/Galgame_Manager"
CLI_LINK="$HOME/.local/bin/galgame_manager"
APP_DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/galgame_manager.desktop"
USER_DESKTOP="$HOME/Desktop/Galgame_Manager.desktop"

AUTO_YES=0
KEEP_DATA=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes) AUTO_YES=1 ;;
    --keep-data) KEEP_DATA=1 ;;
    -h|--help)
      echo "Usage: $0 [-y|--yes] [--keep-data]"
      echo "  -y, --yes    Skip confirmation prompt and uninstall immediately"
      echo "  --keep-data  Keep library.json, settings.json, covers, and registry backups"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: $0 [-y|--yes] [--keep-data]" >&2
      exit 2
      ;;
  esac
done

# Detect UI language (zh / ja / en) matching launch.sh
RAW_LANG="$(printf '%s' "${LC_ALL:-${LANGUAGE:-${LC_MESSAGES:-${LANG:-zh}}}}" | tr '[:upper:]' '[:lower:]')"
case "$RAW_LANG" in
  ja*) UI_LANG="ja" ;;
  zh*) UI_LANG="zh" ;;
  *)   UI_LANG="en" ;;
esac

if [[ "$UI_LANG" == "ja" ]]; then
  MSG_TITLE="Galgame マネージャーのアンインストール"
  MSG_CONFIRM="Galgame_Manager のプログラム、仮想環境、キャッシュ、ショートカットを削除します

※ インストール済みのゲーム本体（~/Documents/Galgame）や Steam のゲームデータ（compatdata）は削除されません

続行しますか？"
  MSG_DONE="Galgame マネージャーをアンインストールしました"
elif [[ "$UI_LANG" == "en" ]]; then
  MSG_TITLE="Uninstall Visual Novel Manager"
  MSG_CONFIRM="Remove Galgame_Manager app files, virtual environment, cache, and shortcuts

Installed games (~/Documents/Galgame) and Steam compatdata will NOT be deleted

Continue?"
  MSG_DONE="Visual Novel Manager has been uninstalled"
else
  MSG_TITLE="卸载 Galgame 管理器"
  MSG_CONFIRM="将删除 Galgame_Manager 的程序文件、Python 环境、缓存与桌面快捷方式

注意：不会删除已安装的游戏本体（~/Documents/Galgame）和 Steam 兼容层数据（compatdata）

确定要卸载吗？"
  MSG_DONE="Galgame 管理器已卸载完成"
fi

UI="none"
if [[ "$AUTO_YES" -eq 0 && -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
  if command -v kdialog >/dev/null 2>&1; then
    UI="kdialog"
  elif command -v zenity >/dev/null 2>&1; then
    UI="zenity"
  fi
fi

ui_confirm() {
  local title="$1" msg="$2"
  case "$UI" in
    kdialog) kdialog --title "$title" --yesno "$msg" ;;
    zenity)  zenity --title="$title" --question --width=460 --text="$msg" ;;
    *)
      printf '%s\n\n' "$msg"
      read -r -p "[y/N] " reply
      [[ "$reply" =~ ^[Yy]$ ]]
      ;;
  esac
}

ui_info() {
  local title="$1" msg="$2"
  case "$UI" in
    kdialog) kdialog --title "$title" --msgbox "$msg" ;;
    zenity)  zenity --title="$title" --info --width=420 --text="$msg" ;;
    *)       echo "✓ $msg" ;;
  esac
}

if [[ "$AUTO_YES" -eq 0 ]]; then
  if ! ui_confirm "$MSG_TITLE" "$MSG_CONFIRM"; then
    exit 0
  fi
fi

# Leave APP_HOME if invoked from inside it before deleting
cd "$HOME"

# Strip gm-cunny-launch from Steam LaunchOptions before deleting bin/gm-cunny-launch
# so games remain launchable directly from the Steam client after uninstall.
if [[ -d "$APP_HOME/app/src" ]]; then
  PY_BIN="$APP_HOME/venv/bin/python"
  [[ -x "$PY_BIN" ]] || PY_BIN="python3"
  PYTHONPATH="$APP_HOME/app/src" "$PY_BIN" -c "from galgame_manager.core.steam import strip_cunny_launcher_from_all_steam_games; strip_cunny_launcher_from_all_steam_games()" >/dev/null 2>&1 || true
fi

# Remove desktop, icon & CLI shortcuts
rm -f "$CLI_LINK" "$APP_DESKTOP" "$USER_DESKTOP"
HICOLOR_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor"
rm -f "$HICOLOR_DIR"/scalable/apps/galgame_manager.svg \
      "$HICOLOR_DIR"/*/apps/galgame_manager.png 2>/dev/null || true

# Remove cache directory
rm -rf "$CACHE_HOME"

# Remove installed app & environment
if [[ "$KEEP_DATA" -eq 1 ]]; then
  rm -rf "$APP_HOME/app" "$APP_HOME/venv" "$APP_HOME/bin" "$APP_HOME/install.log"
else
  rm -rf "$APP_HOME"
fi

# Refresh desktop menu and icon caches if available
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "${XDG_DATA_HOME:-$HOME/.local/share}/applications" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -d "$HICOLOR_DIR" ]]; then
  gtk-update-icon-cache -f -t "$HICOLOR_DIR" >/dev/null 2>&1 || true
fi

ui_info "$MSG_TITLE" "$MSG_DONE"
