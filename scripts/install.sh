#!/bin/bash

# Install or update Odoo modules in a project database
# Installs if not installed, updates if already installed
#
# Usage:
#   ./install_odoo.sh              # Show help (no action)
#   ./install_odoo.sh --list      # List all modules with status
#   ./install_odoo.sh --all       # Install all uninstalled modules
#   ./install_odoo.sh --install <module_name>   # Install single module
#   ./install_odoo.sh --uninstall <module_name> # Uninstall single module
#   ./install_odoo.sh --update <module_name>    # Update single module
#   ./install_odoo.sh --path <directory>     # Custom addons path
#
# Environment (see .env):
#   ODOO_ROOT    - Odoo source root
#   PROJECT_ROOT - Project addons root
#   DB_NAME      - Project database name
#   PYTHON_PATH - Python venv bin directory

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

APPROVED_NOTE=""
RAW_ARGS=("$@")
BROAD_RUN_LOG="${ODOO_BROAD_RUN_LOG:-$HOME/.local/state/odoo-utils/broad-runs.log}"

log_broad_run() {
    local kind="$1"
    mkdir -p "$(dirname "$BROAD_RUN_LOG")" 2>/dev/null || true
    printf '%s user=%s cwd=%s db=%s tool=odoo-install kind="%s" approval="%s" args="%s"\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${USER:-unknown}" "$PWD" "${DB_NAME:-unknown}" \
        "$kind" "$APPROVED_NOTE" "${RAW_ARGS[*]}" >> "$BROAD_RUN_LOG" 2>/dev/null || true
}

require_broad_approval() {
    local kind="$1"
    if [[ -n "$APPROVED_NOTE" && ${#APPROVED_NOTE} -ge 4 ]]; then
        log_broad_run "$kind"
        return 0
    fi
    echo "Error: Refused bulk module operation ($kind)." >&2
    echo "Rule: Update or install only changed modules (odoo/rules/AGENTS.md, \"Test and migration scope\")." >&2
    echo "Use: odoo-install --update <module> (or --install <module>). Ask Gerhard before running bulk updates." >&2
    exit 2
}

get_module_version() {
    local module="$1"
    PGPASSWORD="${DB_PASSWORD:-}" psql -h "${DB_HOST:-localhost}" -p "${DB_PORT:-5432}" -U "${DB_USER:-odoo}" -d "$DB_NAME" -t -c "SELECT latest_version FROM ir_module_module WHERE name = '$module';" 2>/dev/null | tr -d ' '
}

print_pending_migrations() {
    local module="$1"
    local mig_dir="$ADDONS_PATH/$module/migrations"
    if [ -d "$mig_dir" ]; then
        local scripts
        scripts=$(find "$mig_dir" -type f -name "*.py" 2>/dev/null | sort)
        if [ -n "$scripts" ]; then
            local installed_ver
            installed_ver=$(get_module_version "$module")
            local count
            count=$(printf '%s\n' "$scripts" | wc -l | tr -d ' ')
            echo "Migration preflight: $module (installed=${installed_ver:-unknown}) has $count migration script(s):"
            printf '%s\n' "$scripts" | sed 's/^/  - /'
        fi
    fi
}

get_module_state() {
    local module="$1"
    PGPASSWORD="${DB_PASSWORD:-}" psql -h "${DB_HOST:-localhost}" -p "${DB_PORT:-5432}" -U "${DB_USER:-odoo}" -d "$DB_NAME" -t -c "SELECT state FROM ir_module_module WHERE name = '$module';" 2>/dev/null | tr -d ' '
}

get_all_modules() {
    local path="$1"
    find "$path" -maxdepth 1 -type d ! -name ".*" ! -path "$path" | while read -r dir; do
        if [ -f "$dir/__manifest__.py" ] || [ -f "$dir/__openerp__.py" ]; then
            basename "$dir"
        fi
    done | sort -u
}

module_exists_in_folder() {
    local module="$1"
    [ -d "$ADDONS_PATH/$module" ]
}

list_modules() {
    echo "Modules in $ADDONS_PATH:"
    echo "--------------------------------------------------------------------------------"

    for module in $(get_all_modules "$ADDONS_PATH"); do
        state=$(get_module_state "$module")
        if [ "$state" = "installed" ]; then
            echo "  $module: installed"
        elif [ "$state" = "uninstalled" ]; then
            echo "  $module: uninstalled"
        elif [ "$state" = "to upgrade" ]; then
            echo "  $module: to upgrade"
        elif [ "$state" = "to install" ]; then
            echo "  $module: to install"
        else
            echo "  $module: not found in database"
        fi
    done
}

install_single_module() {
    local module="$1"

    if ! module_exists_in_folder "$module"; then
        echo "Error: Module '$module' not found in $ADDONS_PATH"
        exit 1
    fi

    state=$(get_module_state "$module")
    if [ "$state" = "installed" ]; then
        echo "Module '$module' is already installed. Use --update to upgrade."
        exit 1
    fi

    echo "Installing module: $module"
    echo "--------------------------------------------------------------------------------"
    "$ODOO_BIN" -c "$CONF_FILE" -i "$module" --stop-after-init
    echo ""
    echo "Install complete!"
}

uninstall_single_module() {
    local module="$1"

    state=$(get_module_state "$module")
    if [ "$state" != "installed" ]; then
        echo "Error: Module '$module' is not installed (state: $state)"
        exit 1
    fi

    echo "Uninstalling module: $module"
    echo "--------------------------------------------------------------------------------"
    "$ODOO_BIN" -c "$CONF_FILE" -u "$module" --stop-after-init
    echo ""
    echo "Uninstall complete!"
}

update_single_module() {
    local module="$1"

    case ",$module," in
        *,all,*|*,base,*)
            require_broad_approval "bulk module update: --update $module"
            ;;
    esac

    if ! module_exists_in_folder "$module"; then
        echo "Error: Module '$module' not found in $ADDONS_PATH"
        exit 1
    fi

    state=$(get_module_state "$module")
    if [ "$state" != "installed" ]; then
        echo "Error: Module '$module' is not installed (state: $state). Use --install first."
        exit 1
    fi

    print_pending_migrations "$module"
    echo "Updating module: $module"
    echo "--------------------------------------------------------------------------------"
    "$ODOO_BIN" -c "$CONF_FILE" -u "$module" --stop-after-init
    echo ""
    echo "Update complete!"
}

install_all_uninstalled() {
    require_broad_approval "install all uninstalled modules: --all"
    MODULES_LIST=$(get_all_modules "$ADDONS_PATH")

    TO_INSTALL=""

    for module in $MODULES_LIST; do
        state=$(get_module_state "$module")

        if [ "$state" = "installed" ]; then
            echo "Module $module: installed (skipping)"
        elif [ "$state" = "uninstalled" ] || [ -z "$state" ]; then
            echo "Module $module: uninstalled (will install)"
            TO_INSTALL="${TO_INSTALL:+$TO_INSTALL,}$module"
        fi
    done

    if [ -z "$TO_INSTALL" ]; then
        echo ""
        echo "No uninstalled modules to install."
        exit 0
    fi

    echo ""
    echo "Using configuration: $CONF_FILE"
    echo ""
    echo "Installing modules: $TO_INSTALL"
    echo "--------------------------------------------------------------------------------"
    "$ODOO_BIN" -c "$CONF_FILE" -i "$TO_INSTALL" --stop-after-init
    echo ""
    echo "Install complete!"
}

update_all_modules() {
    require_broad_approval "update all installed custom modules: --update-all"
    MODULES_LIST=$(get_all_modules "$ADDONS_PATH")

    TO_UPDATE=""

    for module in $MODULES_LIST; do
        state=$(get_module_state "$module")

        if [ "$state" = "installed" ]; then
            echo "Module $module: installed (will update)"
            TO_UPDATE="${TO_UPDATE:+$TO_UPDATE,}$module"
        else
            echo "Module $module: $state (skipping)"
        fi
    done

    if [ -z "$TO_UPDATE" ]; then
        echo ""
        echo "No installed modules to update."
        exit 0
    fi

    echo ""
    echo "Using configuration: $CONF_FILE"
    echo ""
    echo "Updating modules: $TO_UPDATE"
    echo "--------------------------------------------------------------------------------"
    "$ODOO_BIN" -c "$CONF_FILE" -u "$TO_UPDATE" --stop-after-init
    echo ""
    echo "Update complete!"
}

show_usage() {
    echo "Usage: $0 [OPTIONS]"
    echo ""
    echo "Options:"
    echo "  --path <directory>       Custom addons path (default: $PROJECT_ROOT)"
    echo "  --list                   List all modules with their installation status"
    echo "  --all                    Install all uninstalled modules"
    echo "  --install <module_name>  Install a single module"
    echo "  --uninstall <module_name> Uninstall a single module"
    echo "  --update <module_name>   Update a single module (must be already installed)"
    echo "  --update-all             Update all installed modules"
    echo "  -h, --help               Show this help message"
    echo ""
    echo "Environment:"
    echo "  ODOO_ROOT=$ODOO_ROOT"
    echo "  DB_NAME=$DB_NAME"
    echo "  PYTHON_PATH=$PYTHON_PATH"
    echo ""
    echo "With no arguments, shows this help message."
}

ADDONS_PATH="$PROJECT_ROOT"

ACTION=""
MODULE_ARG=""

while [ $# -gt 0 ]; do
    case "$1" in
        --path)
            ADDONS_PATH="$2"
            shift 2
            ;;
        --list)
            ACTION="list"
            shift
            ;;
        --all)
            ACTION="all"
            shift
            ;;
        --install)
            ACTION="install"
            MODULE_ARG="$2"
            shift 2
            ;;
        --uninstall)
            ACTION="uninstall"
            MODULE_ARG="$2"
            shift 2
            ;;
        --update)
            ACTION="update"
            MODULE_ARG="$2"
            shift 2
            ;;
        --update-all)
            ACTION="update-all"
            shift
            ;;
        --approved)
            if [ $# -lt 2 ]; then
                echo "Error: --approved requires Gerhard's approval note" >&2
                exit 2
            fi
            APPROVED_NOTE="$2"
            shift 2
            ;;
        -h|--help)
            show_usage
            exit 0
            ;;
        *)
            echo "Error: Unknown option '$1'"
            show_usage
            exit 1
            ;;
    esac
done

case "$ACTION" in
    list)
        list_modules
        ;;
    all)
        install_all_uninstalled
        ;;
    install)
        if [ -z "$MODULE_ARG" ]; then
            echo "Error: --install requires a module name"
            exit 1
        fi
        install_single_module "$MODULE_ARG"
        ;;
    uninstall)
        if [ -z "$MODULE_ARG" ]; then
            echo "Error: --uninstall requires a module name"
            exit 1
        fi
        uninstall_single_module "$MODULE_ARG"
        ;;
    update)
        if [ -z "$MODULE_ARG" ]; then
            echo "Error: --update requires a module name"
            exit 1
        fi
        update_single_module "$MODULE_ARG"
        ;;
    update-all)
        update_all_modules
        ;;
    *)
        show_usage
        ;;
esac
