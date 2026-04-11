#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_USER="${SUDO_USER:-${USER:-$(id -un)}}"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
if [[ -z "$TARGET_HOME" ]]; then
    TARGET_HOME="$HOME"
fi

if [[ -n "${SUDO_USER:-}" ]]; then
    TARGET_XDG_DATA_HOME="$TARGET_HOME/.local/share"
    TARGET_XDG_BIN_HOME="$TARGET_HOME/.local/bin"
else
    TARGET_XDG_DATA_HOME="${XDG_DATA_HOME:-$TARGET_HOME/.local/share}"
    TARGET_XDG_BIN_HOME="${XDG_BIN_HOME:-$TARGET_HOME/.local/bin}"
fi

INSTALL_ROOT="$TARGET_XDG_DATA_HOME/dabstream2hackrf"
APP_DIR="$INSTALL_ROOT/app"
VENV_DIR="$INSTALL_ROOT/venv"
LAUNCHER_DIR="$TARGET_XDG_BIN_HOME"
LAUNCHER_PATH="$LAUNCHER_DIR/dabstream2hackrf"
DESKTOP_DIR="$TARGET_XDG_DATA_HOME/applications"
DESKTOP_PATH="$DESKTOP_DIR/dabstream2hackrf.desktop"

APT_PACKAGES=(
    ca-certificates
    python3
    python3-venv
    python3-pip
    python3-gi
    gir1.2-gtk-3.0
    python3-zmq
    odr-dabmod
    hackrf
)

DRY_RUN=0
SKIP_APT=0
SKIP_TOOLS=0
SKIP_APP=0
FORCE_REBUILD=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Installe dabstream2hackrf et ses dependances systeme
(odr-dabmod, hackrf_transfer, GTK et Python).

Options:
  --dry-run         Affiche les actions sans rien modifier.
  --skip-apt        N'installe pas les paquets systeme via apt.
  --skip-tools      Option conservee pour compatibilite, sans effet.
  --skip-app        Ne reinstalle pas l'application ni le lanceur.
  --force-rebuild   Option conservee pour compatibilite, sans effet.
  -h, --help        Affiche cette aide.

Exemple:
  ./scripts/install-app.sh
EOF
}

log() {
    printf '%s\n' "$*"
}

warn() {
    printf 'warning: %s\n' "$*" >&2
}

run() {
    log "+ $*"
    if [[ "$DRY_RUN" -eq 0 ]]; then
        "$@"
    fi
}

require_command() {
    local name="$1"
    if ! command -v "$name" >/dev/null 2>&1; then
        printf 'commande requise absente: %s\n' "$name" >&2
        exit 1
    fi
}

sudo_prefix() {
    if [[ "$EUID" -eq 0 ]]; then
        return 0
    fi
    require_command sudo
    printf 'sudo\n'
}

install_apt_dependencies() {
    require_command apt-get
    local sudo_cmd
    sudo_cmd="$(sudo_prefix || true)"

    if [[ -n "$sudo_cmd" ]]; then
        run "$sudo_cmd" apt-get update
        run "$sudo_cmd" apt-get install -y "${APT_PACKAGES[@]}"
    else
        run apt-get update
        run apt-get install -y "${APT_PACKAGES[@]}"
    fi
}

repair_ownership() {
    if [[ -z "${SUDO_USER:-}" ]]; then
        return
    fi

    local path
    for path in "$INSTALL_ROOT" "$LAUNCHER_PATH" "$DESKTOP_PATH"; do
        if [[ -e "$path" ]]; then
            run chown -R "$TARGET_USER:$TARGET_GROUP" "$path"
        fi
    done
}

copy_application_tree() {
    run rm -rf "$APP_DIR"
    run mkdir -p "$APP_DIR"
    run cp -a "$ROOT_DIR/src" "$APP_DIR/src"
    run cp -a "$ROOT_DIR/pyproject.toml" "$APP_DIR/pyproject.toml"
    run cp -a "$ROOT_DIR/README.md" "$APP_DIR/README.md"
}

install_python_app() {
    run mkdir -p "$INSTALL_ROOT"
    copy_application_tree

    if [[ ! -x "$VENV_DIR/bin/python" ]]; then
        run python3 -m venv --system-site-packages "$VENV_DIR"
    fi

    run "$VENV_DIR/bin/python" -m pip install --no-deps --force-reinstall "$APP_DIR"
}

write_launcher() {
    run mkdir -p "$LAUNCHER_DIR"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log "+ write $LAUNCHER_PATH"
        return
    fi
    cat >"$LAUNCHER_PATH" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export DABSTREAM_ODR_DABMOD="$(command -v odr-dabmod)"
export DABSTREAM_HACKRF_TRANSFER="$(command -v hackrf_transfer)"
exec "$VENV_DIR/bin/python" -m dabstream2hackrf "\$@"
EOF
    chmod 755 "$LAUNCHER_PATH"
}

write_desktop_entry() {
    run mkdir -p "$DESKTOP_DIR"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log "+ write $DESKTOP_PATH"
        return
    fi
    cat >"$DESKTOP_PATH" <<EOF
[Desktop Entry]
Type=Application
Name=dabstream2hackrf
Comment=ETI and EDI streams to HackRF One
Exec=$LAUNCHER_PATH
Icon=$APP_DIR/src/dabstream2hackrf/assets/logo.svg
Terminal=false
Categories=AudioVideo;Network;
EOF
}

main() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --dry-run)
                DRY_RUN=1
                ;;
            --skip-apt)
                SKIP_APT=1
                ;;
            --skip-tools)
                SKIP_TOOLS=1
                ;;
            --skip-app)
                SKIP_APP=1
                ;;
            --force-rebuild)
                FORCE_REBUILD=1
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                printf 'option inconnue: %s\n' "$1" >&2
                usage >&2
                exit 1
                ;;
        esac
        shift
    done

    require_command python3
    if [[ "$SKIP_TOOLS" -eq 1 ]]; then
        warn "--skip-tools n'a plus d'effet: aucun outil externe n'est compile."
    fi
    if [[ "$FORCE_REBUILD" -eq 1 ]]; then
        warn "--force-rebuild n'a plus d'effet: aucun outil externe n'est compile."
    fi

    if [[ -n "${SUDO_USER:-}" ]]; then
        warn "script lance avec sudo, installation cible: $TARGET_USER ($TARGET_HOME)"
    fi

    run mkdir -p "$INSTALL_ROOT"

    if [[ "$SKIP_APT" -eq 0 ]]; then
        install_apt_dependencies
    fi

    if [[ "$SKIP_APP" -eq 0 ]]; then
        install_python_app
        write_launcher
        write_desktop_entry
    fi

    repair_ownership

    log
    log "Installation terminee."
    log "Utilisateur cible : $TARGET_USER"
    log "Lanceur : $LAUNCHER_PATH"
    log "Desktop : $DESKTOP_PATH"
    log "System tools : odr-dabmod, hackrf_transfer"
}

main "$@"
