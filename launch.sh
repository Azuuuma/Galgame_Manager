#!/usr/bin/env bash
set -uo pipefail

# Pure-GUI launcher & first-run graphical installer for SteamOS Desktop Mode.
# Users never need to open a terminal: double-click Galgame_Manager.desktop instead.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/Galgame_Manager"
VENV_PY="$APP_HOME/venv/bin/python"
LOG_FILE="$APP_HOME/install.log"

# Detect UI language (zh / ja / en) for native kdialog/zenity dialogs
RAW_LANG="$(printf '%s' "${LC_ALL:-${LANGUAGE:-${LC_MESSAGES:-${LANG:-zh}}}}" | tr '[:upper:]' '[:lower:]')"
case "$RAW_LANG" in
  ja*) UI_LANG="ja" ;;
  zh*) UI_LANG="zh" ;;
  *)   UI_LANG="en" ;;
esac

if [[ "$UI_LANG" == "ja" ]]; then
  MSG_NO_INST_TITLE="起動失敗"
  MSG_NO_INST_BODY="install_steamos.sh が見つかりません"
  MSG_WELCOME_TITLE="初回セットアップ"
  MSG_WELCOME_BODY="GUI 環境（約 200 MB）をユーザーフォルダに自動導入します
パスワード不要・システム変更なし

開始しますか？"
  MSG_PROG_TITLE="セットアップ中..."
  MSG_PROG_INIT="準備中..."
  MSG_FAIL_TITLE="セットアップ失敗"
  MSG_FAIL_BODY_PREFIX="導入に失敗しました（コード: "
  MSG_FAIL_BODY_SUFFIX="）
ネットワークを確認して再試行してください
ログ："
elif [[ "$UI_LANG" == "en" ]]; then
  MSG_NO_INST_TITLE="Launch Failed"
  MSG_NO_INST_BODY="install_steamos.sh not found"
  MSG_WELCOME_TITLE="First-Time Setup"
  MSG_WELCOME_BODY="Install GUI environment (~200 MB) into your user folder
No password or system changes required

Continue?"
  MSG_PROG_TITLE="Setting up..."
  MSG_PROG_INIT="Preparing..."
  MSG_FAIL_TITLE="Setup Failed"
  MSG_FAIL_BODY_PREFIX="Setup failed (code: "
  MSG_FAIL_BODY_SUFFIX=")
Check your network and try again
Log: "
else
  MSG_NO_INST_TITLE="启动失败"
  MSG_NO_INST_BODY="未找到 install_steamos.sh"
  MSG_WELCOME_TITLE="首次配置"
  MSG_WELCOME_BODY="将自动配置图形界面环境（约 200 MB）到用户目录
无需密码，不修改系统盘

是否开始？"
  MSG_PROG_TITLE="正在配置..."
  MSG_PROG_INIT="准备中..."
  MSG_FAIL_TITLE="配置失败"
  MSG_FAIL_BODY_PREFIX="配置失败（代码: "
  MSG_FAIL_BODY_SUFFIX="）
请检查网络后重试
日志："
fi

is_gui_ready() {
  [[ -x "$VENV_PY" ]] && "$VENV_PY" -c "import PySide6" >/dev/null 2>&1
}

sync_installed_copy() {
  # If the user runs Galgame_Manager.desktop from a newly copied folder, keep ~/.local/share/Galgame_Manager/app in sync
  # so the existing Desktop shortcut also gets the updated version automatically.
  local dst="$APP_HOME/app"
  if [[ -d "$SCRIPT_DIR/src/galgame_manager" && "$SCRIPT_DIR" != "$dst" && -d "$dst" ]]; then
    local needs_sync=0
    if ! diff -rq -x "__pycache__" -x "*.pyc" "$SCRIPT_DIR/src" "$dst/src" >/dev/null 2>&1 \
       || ! cmp -s "$SCRIPT_DIR/pyproject.toml" "$dst/pyproject.toml" 2>/dev/null; then
      needs_sync=1
    else
      local script_name
      for script_name in run_galgame_manager.sh launch.sh install_steamos.sh uninstall_steamos.sh; do
        if [[ -f "$SCRIPT_DIR/$script_name" ]] && ! cmp -s "$SCRIPT_DIR/$script_name" "$dst/$script_name" 2>/dev/null; then
          needs_sync=1
          break
        fi
      done
    fi
    if [[ "$needs_sync" -eq 1 ]]; then
      rm -rf "$dst/src"
      cp -r "$SCRIPT_DIR/src" "$dst/src"
      find "$dst/src" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
      find "$dst/src" -type f -name "*.py[cod]" -delete 2>/dev/null || true
      cp -f "$SCRIPT_DIR/pyproject.toml" "$SCRIPT_DIR/run_galgame_manager.sh" \
            "$SCRIPT_DIR/launch.sh" "$SCRIPT_DIR/install_steamos.sh" "$SCRIPT_DIR/uninstall_steamos.sh" "$dst/" 2>/dev/null || true
      cp -f "$SCRIPT_DIR"/README*.md "$dst/" 2>/dev/null || true
      chmod +x "$dst/run_galgame_manager.sh" "$dst/launch.sh" "$dst/install_steamos.sh" "$dst/uninstall_steamos.sh" 2>/dev/null || true
      chmod +x "$dst/src/galgame_manager/cunny_bin/cunny-run" "$dst/src/galgame_manager/cunny_bin/gamescope-cunny" 2>/dev/null || true
      # Refresh hicolor icon, existing desktop shortcuts, and Steam CuNNy launcher wrapper
      PYTHONPATH="$dst/src" "$VENV_PY" -c "from galgame_manager.core.desktop import create_desktop_shortcuts; from galgame_manager.core.cunny import ensure_cunny_steam_launcher; create_desktop_shortcuts(only_existing=True); ensure_cunny_steam_launcher()" >/dev/null 2>&1 || true
    fi
  fi
}

launch_gui() {
  sync_installed_copy
  local src_dir="$APP_HOME/app/src"
  if [[ -d "$SCRIPT_DIR/src/galgame_manager" ]]; then
    src_dir="$SCRIPT_DIR/src"
  fi
  export PYTHONPATH="$src_dir${PYTHONPATH:+:$PYTHONPATH}"
  exec "$VENV_PY" -m galgame_manager.main "$@"
}

# Fast path: already installed (or explicit CLI invocation)
if [[ "${1:-}" == "--cli" ]]; then
  exec bash "$SCRIPT_DIR/run_galgame_manager.sh" "$@"
fi
if is_gui_ready; then
  launch_gui "$@"
fi

# Detect available native desktop dialog backend (SteamOS KDE ships kdialog)
UI="none"
if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
  if command -v kdialog >/dev/null 2>&1; then
    UI="kdialog"
  elif command -v zenity >/dev/null 2>&1; then
    UI="zenity"
  fi
fi

QDBUS=""
for candidate in qdbus6 qdbus qdbus-qt6 qdbus-qt5; do
  if command -v "$candidate" >/dev/null 2>&1; then
    QDBUS="$candidate"
    break
  fi
done

ui_confirm() {
  local title="$1" msg="$2"
  case "$UI" in
    kdialog) kdialog --title "$title" --yesno "$msg" ;;
    zenity)  zenity --title="$title" --question --width=440 --text="$msg" ;;
    *)       return 0 ;;
  esac
}

ui_error() {
  local title="$1" msg="$2" details="$3"
  case "$UI" in
    kdialog)
      if [[ -n "$details" ]]; then
        kdialog --title "$title" --detailederror "$msg" "$details" || \
          kdialog --title "$title" --error "$msg"
      else
        kdialog --title "$title" --error "$msg"
      fi
      ;;
    zenity)
      zenity --title="$title" --error --width=480 --text="${msg}

${details}"
      ;;
    *)
      printf '%s\n%s\n%s\n' "$title" "$msg" "$details" >&2
      ;;
  esac
}

INSTALLER="$SCRIPT_DIR/install_steamos.sh"
if [[ ! -f "$INSTALLER" && -f "$APP_HOME/app/install_steamos.sh" ]]; then
  INSTALLER="$APP_HOME/app/install_steamos.sh"
fi
if [[ ! -f "$INSTALLER" ]]; then
  ui_error "$MSG_NO_INST_TITLE" "$MSG_NO_INST_BODY" ""
  exit 1
fi

if ! ui_confirm "$MSG_WELCOME_TITLE" "$MSG_WELCOME_BODY"; then
  exit 0
fi

mkdir -p "$APP_HOME"
: > "$LOG_FILE"
STATUS_FILE="$APP_HOME/.install_rc.$$"
rm -f "$STATUS_FILE"

DBUS_SVC=""
DBUS_OBJ=""
ZENITY_PID=""
FIFO_PATH=""
PIPE_PATH=""

cleanup_ui() {
  if [[ -n "$DBUS_SVC" ]]; then
    if [[ -n "$QDBUS" ]]; then
      "$QDBUS" "$DBUS_SVC" "$DBUS_OBJ" close >/dev/null 2>&1 || true
    elif command -v busctl >/dev/null 2>&1; then
      busctl --user call "$DBUS_SVC" "$DBUS_OBJ" org.kde.kdialog.ProgressDialog close >/dev/null 2>&1 || true
    else
      local pid="${DBUS_SVC##*-}"
      [[ "$pid" =~ ^[0-9]+$ ]] && kill "$pid" >/dev/null 2>&1 || true
    fi
    DBUS_SVC=""
  fi
  if [[ -n "$FIFO_PATH" ]]; then
    exec 3>&- 2>/dev/null || true
    rm -f "$FIFO_PATH"
    FIFO_PATH=""
  fi
  if [[ -n "$ZENITY_PID" ]]; then
    kill "$ZENITY_PID" >/dev/null 2>&1 || true
    ZENITY_PID=""
  fi
  [[ -n "$PIPE_PATH" ]] && rm -f "$PIPE_PATH"
  rm -f "$STATUS_FILE"
}
trap cleanup_ui EXIT

update_progress() {
  local step="$1" total="$2" text="$3"
  if [[ "$UI" == "kdialog" && -n "$DBUS_SVC" && -n "$QDBUS" ]]; then
    "$QDBUS" "$DBUS_SVC" "$DBUS_OBJ" setLabelText "$text" >/dev/null 2>&1 || true
    "$QDBUS" "$DBUS_SVC" "$DBUS_OBJ" Set "" value "$step" >/dev/null 2>&1 || \
      "$QDBUS" "$DBUS_SVC" "$DBUS_OBJ" set "" value "$step" >/dev/null 2>&1 || true
  elif [[ "$UI" == "zenity" && -n "$FIFO_PATH" ]]; then
    local pct=$(( step * 100 / (total > 0 ? total : 4) ))
    printf '# %s\n%d\n' "$text" "$pct" >&3 2>/dev/null || true
  fi
}

if [[ "$UI" == "kdialog" ]]; then
  ref="$(kdialog --title "$MSG_PROG_TITLE" --progressbar "$MSG_PROG_INIT" 4 2>/dev/null || true)"
  if [[ -n "$ref" ]]; then
    read -r DBUS_SVC DBUS_OBJ <<< "$ref"
    [[ -n "$QDBUS" ]] && "$QDBUS" "$DBUS_SVC" "$DBUS_OBJ" showCancelButton false >/dev/null 2>&1 || true
  fi
elif [[ "$UI" == "zenity" ]]; then
  FIFO_PATH="$APP_HOME/.progress.$$.fifo"
  mkfifo "$FIFO_PATH"
  zenity --progress --title="$MSG_PROG_TITLE" --text="$MSG_PROG_INIT" \
    --width=420 --no-cancel --auto-close < "$FIFO_PATH" >/dev/null 2>&1 &
  ZENITY_PID=$!
  exec 3>"$FIFO_PATH"
fi

PIPE_PATH="$APP_HOME/.instpipe.$$.fifo"
mkfifo "$PIPE_PATH"
(
  set +e
  bash "$INSTALLER" > "$PIPE_PATH" 2>&1
  echo $? > "$STATUS_FILE"
) &
INST_BG_PID=$!

while IFS= read -r line; do
  printf '%s\n' "$line" >> "$LOG_FILE"
  if [[ "$line" == GALGAME_MANAGER_STEP:* ]]; then
    rest="${line#GALGAME_MANAGER_STEP:}"
    step="${rest%%:*}"
    rest="${rest#*:}"
    total="${rest%%:*}"
    msg="${rest#*:}"
    update_progress "$step" "$total" "$msg"
  fi
done < "$PIPE_PATH"

wait "$INST_BG_PID" 2>/dev/null || true
rm -f "$PIPE_PATH"
RC="$(cat "$STATUS_FILE" 2>/dev/null || echo 1)"

cleanup_ui

if [[ "${RC}" -ne 0 ]] || ! is_gui_ready; then
  TAIL_LOG="$(tail -n 30 "${LOG_FILE}" 2>/dev/null || true)"
  ERR_MSG="${MSG_FAIL_BODY_PREFIX}${RC}${MSG_FAIL_BODY_SUFFIX}${LOG_FILE}"
  ui_error "$MSG_FAIL_TITLE" "$ERR_MSG" "$TAIL_LOG"
  exit 1
fi

launch_gui "$@"
