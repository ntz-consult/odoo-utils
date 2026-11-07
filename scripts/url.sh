#!/bin/bash
# odoo-url: print this checkout's test URL, https://<folder>.solomon/odoo.
ODOO_RUNTIME_MODE=project
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"
case "$PROJECT_NAME" in
    aprza|aprgsh)
        echo "Error: $PROJECT_NAME has no local server; use its named Odoo.sh staging or upgrade URL." >&2
        exit 1 ;;
esac
python3 "$SCRIPT_DIR/ports.py" guard --root "$PROJECT_ROOT" || exit 1
HOST="$(odoo_test_host "$PROJECT_ROOT")"
echo "https://${HOST}/odoo"
