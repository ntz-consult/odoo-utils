#!/bin/bash
# Each worktree database gets its own filestore folder, filled once with hard links to the
# primary checkout's files (Gerhard, 2026-10-26). No file data is copied, and a deletion in one
# folder (Odoo's clean-up after rebuilding assets, a refresh's rsync --delete) no longer removes
# the file anywhere else. Before this, worktrees shared the primary folder through a symlink.
#
# Source it and call `odoo_link_main_filestore ROOT`, or run it: filestore_link.sh [ROOT]
# Idempotent: an existing non-empty folder is the worktree's own and is left alone (never
# refilled). An old symlink is converted. If hard links fail it falls back to the symlink with a
# warning, so a start is never blocked. The primary checkout is left untouched.

_fsl_key() { python3 -c 'import json,sys
d=json.loads(sys.argv[1])
for k in sys.argv[2].split("."):
    d = d.get(k) if isinstance(d, dict) else None
print("" if d is None else d)' "$1" "$2"; }

_fsl_json() {
    local root="$1" cfg="$1/.odoo/config.toml" wt="$1/.odoo/worktree.toml"
    local here; here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    [[ -f "$cfg" ]] || { echo '{}'; return; }
    python3 "$here/config.py" json "$cfg" "$wt" "$root" 2>/dev/null || echo '{}'
}

# Print "<data_dir>|<db>" for a checkout (defaults as in common.sh).
odoo_filestore_identity() {
    local root="$1" json data db
    json="$(_fsl_json "$root")"
    data="$(_fsl_key "$json" odoo.data_dir)"; data="${data:-$root/.odoo/odoo-data}"
    db="$(_fsl_key "$json" database.name)"; db="${db:-$(basename "$root")}"
    printf '%s|%s\n' "${data/#\~/$HOME}" "$db"
}

odoo_link_main_filestore() {
    local root main id mid data db mdata mdb link target tmp
    root="$(cd "${1:-.}" && git rev-parse --show-toplevel 2>/dev/null)" || { echo "filestore-link: not a Git worktree: ${1:-.}" >&2; return 1; }
    root="$(cd "$root" && pwd -P)"
    main="$(git -C "$root" worktree list --porcelain | awk '/^worktree / {print substr($0, 10); exit}')"
    main="$(cd "$main" && pwd -P)"
    [[ "$root" != "$main" ]] || return 0   # the primary checkout owns the real filestore
    id="$(odoo_filestore_identity "$root")"; data="${id%%|*}"; db="${id#*|}"
    mid="$(odoo_filestore_identity "$main")"; mdata="${mid%%|*}"; mdb="${mid#*|}"
    target="$mdata/filestore/$mdb"
    link="$data/filestore/$db"
    # Sessions moved to a private data_dir. The existing filestore folder stays put, and
    # this link points at it. Do not copy it into the private directory.
    if [[ -L "$link" && "$db" != "$mdb" ]]; then
        kept="$mdata/filestore/$db"
        if [[ -d "$kept" && "$(readlink -f -- "$link")" == "$(readlink -f -- "$kept")" ]]; then
            echo "filestore-link: $link already points at the worktree folder; leaving it" >&2
            return 0
        fi
    fi
    if [[ "$db" == "$mdb" && "$data" == "$mdata" ]] || [[ "$link" -ef "$target" && ! -L "$link" ]]; then
        echo "filestore-link: $link is the primary filestore itself; nothing to do" >&2; return 0
    fi
    mkdir -p -- "$target" "$data/filestore" || return 1
    if [[ -d "$link" && ! -L "$link" ]]; then
        [[ -z "$(ls -A -- "$link")" ]] || return 0   # the worktree's own folder: never refill it
        rmdir -- "$link" || return 1
    elif [[ -e "$link" && ! -L "$link" ]]; then
        echo "filestore-link: $link exists and is not a directory; leaving it" >&2; return 1
    fi
    tmp="$link.tmp-$$"
    rm -rf -- "$tmp"
    if cp -al -- "$target" "$tmp" 2>/dev/null; then
        [[ -L "$link" ]] && { echo "filestore-link: converting shared link $link" >&2; rm -f -- "$link"; }
        mv -T -- "$tmp" "$link" && echo "filestore-link: $link hard-linked from $target" >&2
        return
    fi
    rm -rf -- "$tmp"
    [[ -L "$link" ]] && return 0
    echo "Warning: filestore-link: hard links from $target failed; linking the shared folder instead" >&2
    ln -s -- "$target" "$link"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    odoo_link_main_filestore "${1:-.}"
fi
