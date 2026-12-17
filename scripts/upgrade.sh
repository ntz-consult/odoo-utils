#!/bin/bash
# odoo-upgrade MODULE[,MODULE...] [-- extra odoo-bin args]
# Updates modules in this project's dev DB (-u ... --stop-after-init) and FAILS
# (non-zero) if odoo-bin exits non-zero OR the log shows ERROR/CRITICAL,
# a DB connection loss, or a registry load failure. Log: .odoo/upgrade-<ts>.log
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

APPROVED_NOTE=""
RAW_ARGS=("$@")
BROAD_RUN_LOG="${ODOO_BROAD_RUN_LOG:-$HOME/.local/state/odoo-utils/broad-runs.log}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --approved)
            if [[ $# -lt 2 ]]; then
                echo "Error: --approved requires Gerhard's approval note" >&2
                exit 2
            fi
            APPROVED_NOTE="$2"
            shift 2
            ;;
        *)
            break
            ;;
    esac
done

[[ $# -ge 1 && "$1" != -* ]] || { echo "Usage: odoo-upgrade MODULE[,MODULE...] [-- ODOO_ARGS...]" >&2; exit 2; }
MODS="$1"; shift; [[ "${1:-}" == "--" ]] && shift

IFS=',' read -ra MOD_LIST <<< "$MODS"
IS_BROAD=false
BROAD_REASON=""
for m in "${MOD_LIST[@]}"; do
    if [[ "$m" == "all" || "$m" == "base" ]]; then
        IS_BROAD=true
        BROAD_REASON="module '$m' in odoo-upgrade $MODS"
        break
    fi
done
if [[ "$IS_BROAD" != "true" && ${#MOD_LIST[@]} -gt 3 ]]; then
    IS_BROAD=true
    BROAD_REASON="${#MOD_LIST[@]} modules in one odoo-upgrade ($MODS)"
fi

if [[ "$IS_BROAD" == "true" ]]; then
    if [[ -n "$APPROVED_NOTE" && ${#APPROVED_NOTE} -ge 4 ]]; then
        mkdir -p "$(dirname "$BROAD_RUN_LOG")" 2>/dev/null || true
        printf '%s user=%s cwd=%s db=%s tool=odoo-upgrade kind="%s" approval="%s" args="%s"\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${USER:-unknown}" "$PWD" "${DB_NAME:-unknown}" \
            "$BROAD_REASON" "$APPROVED_NOTE" "${RAW_ARGS[*]}" >> "$BROAD_RUN_LOG" 2>/dev/null || true
    else
        echo "Error: Refused broad module upgrade ($BROAD_REASON)." >&2
        echo "Rule: Upgrade only changed modules (odoo/rules/AGENTS.md, \"Test and migration scope\")." >&2
        echo "Ask Gerhard before running a bulk or 'all' upgrade." >&2
        exit 2
    fi
fi

for m in "${MOD_LIST[@]}"; do
    mig_dir="$PROJECT_ROOT/$m/migrations"
    if [[ -d "$mig_dir" ]]; then
        scripts=$(find "$mig_dir" -type f -name "*.py" 2>/dev/null | sort)
        if [[ -n "$scripts" ]]; then
            count=$(printf '%s\n' "$scripts" | wc -l | tr -d ' ')
            echo "Migration preflight: $m has $count migration script(s):"
            printf '%s\n' "$scripts" | sed 's/^/  - /'
        fi
    fi
done

LOG="$ENV_DIR/upgrade-$(date +%Y%m%d-%H%M%S).log"
echo "Updating $MODS in $DB_NAME (${DB_HOST:-localhost}:${DB_PORT:-5432}); log: $LOG"
start=$(date +%s); set +e
"$PYTHON_PATH/python" "$ODOO_BIN" -c "$CONF_FILE" -u "$MODS" --stop-after-init --http-port=0 "$@" 2>&1 | tee "$LOG"
rc=${PIPESTATUS[0]}; set -e
bad=$(grep -cE ' (ERROR|CRITICAL) |OperationalError|InterfaceError|server closed the connection|Failed to load registry' "$LOG" || true)
echo "odoo-bin exit=$rc, error lines=$bad, $(( $(date +%s)-start ))s"
if [[ $rc -ne 0 || $bad -gt 0 ]]; then echo "UPGRADE FAILED" >&2; exit $(( rc ? rc : 1 )); fi
echo "UPGRADE OK"
