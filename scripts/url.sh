#!/bin/bash
# odoo-url: print this project's/worktree's test URL on the solomon machine (fallback: tailnet IP).
ODOO_RUNTIME_MODE=project
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"
case "$PROJECT_NAME" in
    aprza|aprgsh)
        echo "Error: $PROJECT_NAME has no local server; use its named Odoo.sh staging or upgrade URL." >&2
        exit 1 ;;
esac
python3 "$SCRIPT_DIR/ports.py" guard --root "$PROJECT_ROOT" || exit 1
echo "http://solomon:${HTTP_PORT}"
echo "fallback: http://100.105.180.75:${HTTP_PORT}"
