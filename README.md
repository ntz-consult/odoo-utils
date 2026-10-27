# Odoo utilities

Global `odoo-*` commands for running, testing, refreshing, and accessing Odoo
projects. Install the wrappers under `~/.local/share/odoo/bin` with
`scripts/install.sh`.

Every command resolves the current Git repository and reads `.odoo/config.toml`.
Credentials stay in ignored `.odoo/secrets.env`, or for remote targets in an access
service (`direct/README.md`). In the main checkout, ignored
`.odoo/worktree.toml` holds machine overrides; a worktree with its own `.odoo` keeps
its allocation there. Worktrees that share `.odoo` keep a private allocation in Git
worktree metadata as `odoo-worktree.toml`. They never inherit the main port.

On Solomon, worktree creation runs
`odoo-worktree-ports assign PROJECT --root PATH --db DATABASE`. It writes the
allocation without starting a server or reserving a port. `odoo-url` prints the user test URL as
`http://solomon:<assigned-port>`; loopback URLs remain internal tooling addresses.

See [scripts/README.md](scripts/README.md) for runtime commands and
[direct/README.md](direct/README.md) for named Odoo targets.
