# Global Odoo commands

Run commands from any directory inside a configured Git repository:

```bash
odoo-init-env
odoo-run
odoo-test --list-tests MODULE
odoo-test --test MODULE file.py:Class.test_method
odoo-install --update MODULE
odoo-fresh
odoo-direct targets
odoo-direct local test
```

The shared layout is:

```text
.odoo/config.toml    committed project and target configuration
.odoo/secrets.env    ignored credentials (remote keys may come from an access service instead)
.odoo/worktree.toml  ignored machine overrides (in a worktree with its own .odoo: its database and ports)
.odoo/dump.sql       ignored odoo-fresh source
.odoo/odoo.conf      ignored generated server configuration
```

On Solomon, worktrees share the main `.odoo` and get a private pool allocation.
Worktree creation allocates it with
`odoo-worktree-ports assign PROJECT --root PATH --db DATABASE`. The allocation is
stored as `odoo-worktree.toml` in that worktree's private Git metadata, never
through the shared `.odoo` symlink. `odoo-url` only reads; `odoo-run` and `odoo-test`
repair a missing allocation before they start. Report `odoo-url` to the user (`https://<folder>.solomon/`), never a
localhost link.

Create a runtime with explicit ports for a worktree with its own `.odoo` directory:

```bash
odoo-init-env --worktree --db REPO_BRANCH --http-port 8201 --test-range-start 10000
```

Configure a declared target's API key with `odoo-direct-init TARGET`. Inspect
targets and their credential status with `odoo-direct targets`.

Run each command with `--help` for its complete options.

Refresh a local database from an Odoo.sh daily backup (no project data in this repo):

```bash
odoo_sh_refresh.py --config CONFIG.toml --check      # read-only preflight
odoo_sh_refresh.py --config CONFIG.toml --rehearse   # everything up to the swap; never swaps
odoo_sh_refresh.py --config CONFIG.toml              # full run
```

The config names the SSH source, the target database and checkout, the lock, the state
folder and the project SQL (see the docstring). A run never triggers an Odoo.sh backup,
never starts an Odoo server. At the swap it stops the live Odoo of the checkout, if one is running, and does not restart it.

For a worktree that shares `.odoo`, the target database must match the private
database resolved by `odoo-fresh`, not the main checkout's database. Point `conf`
at that worktree's generated configuration. Keep its refresh status and data-source
stamp outside the shared `.odoo` directory so the main checkout's stamp stays accurate.
