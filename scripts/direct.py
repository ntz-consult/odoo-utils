#!/usr/bin/env python3
"""Deterministic JSON-2 access to explicitly configured Odoo targets."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from odoo_direct import (
    OdooAuthError,
    OdooConfigError,
    OdooDirect,
    OdooError,
    OdooXmlRpc,
    parse_major_version,
)


MAX_ROWS = 50
MAX_CELL = 100
COMMANDS = frozenset(
    {"test", "search", "read", "search-read", "count", "fields", "exec", "create", "write", "unlink", "batch"}
)
DEFAULT_BATCH_SIZE = 100
DEFAULT_TIMEOUT = 30.0
DEFAULT_BATCH_TIMEOUT = 120.0
READ_COMMANDS = frozenset({"test", "search", "read", "search-read", "count", "fields"})
POLICY_VALUES = {"allow": 0, "ask": 1, "deny": 2}
POLICY_KEYS = frozenset({"read", "create", "write", "unlink", "exec"})
RULE_KEYS = POLICY_KEYS | {"fields", "methods"}
FIELD_OPERATIONS = frozenset({"create", "write"})
# exec of an ORM CRUD method must also pass the policy of that operation.
EXEC_ALIASES = {
    "create": "create", "copy": "create",
    "write": "write", "web_save": "write",
    "unlink": "unlink",
    "read": "read", "web_read": "read", "search": "read", "search_read": "read",
    "web_search_read": "read", "search_count": "read", "fields_get": "read",
}
AUDIT_LOG = "odoo-direct-audit.log"
TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
# Remote targets, their rights and keys come from the odoo-access service (sys-admin decision 31).
ACCESS_SOCKET = "/run/odoo-access/creds.sock"
ACCESS_OPERATIONS = ("read", "create", "write", "unlink", "exec")  # the order of the five letters
SERVICE_KEYS: dict[str, str] = {}  # target -> API key, filled only from the service, never printed


class TargetError(RuntimeError):
    """The requested target or command is incomplete or unsafe."""


def parse_payload_text(raw: str, label: str) -> str:
    if raw == "@-":
        return sys.stdin.read()
    if raw.startswith("@"):
        payload_path = Path(raw[1:])
        try:
            return payload_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise TargetError(f"Unable to read {label} payload file.") from exc
    return raw


def _parse_json_or_literal(text: str, label: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            return ast.literal_eval(text)
        except (SyntaxError, ValueError) as exc:
            raise TargetError(f"Invalid {label}: provide JSON or a Python literal.") from exc


def parse_literal(raw: str, label: str, expected_type):
    text = parse_payload_text(raw, label)
    value = _parse_json_or_literal(text, label)
    if not isinstance(value, expected_type):
        raise TargetError(f"Invalid {label}: expected {expected_type.__name__}.")
    return value


def parse_batch_records(raw: str) -> list[dict]:
    text = parse_payload_text(raw, "batch values").strip()
    if not text:
        raise TargetError("Invalid batch values: empty payload.")
    if text.startswith("["):
        records = _parse_json_or_literal(text, "batch values")
        if not isinstance(records, list):
            raise TargetError("Invalid batch values: expected a list of dicts.")
    else:
        records = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            item = _parse_json_or_literal(stripped, f"batch values line {lineno}")
            records.append(item)
    if not records or not all(isinstance(item, dict) for item in records):
        raise TargetError("Invalid batch values: expected a non-empty list of dicts.")
    return records


def parse_batch_ids(raw: str) -> list[int]:
    text = parse_payload_text(raw, "batch IDs").strip()
    if not text:
        raise TargetError("Invalid batch IDs: empty payload.")
    if text.startswith("["):
        ids = _parse_json_or_literal(text, "batch IDs")
        if not isinstance(ids, list):
            raise TargetError("Invalid batch IDs: expected a list of ints.")
    else:
        ids = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            item = _parse_json_or_literal(stripped, f"batch IDs line {lineno}")
            if isinstance(item, list):
                ids.extend(item)
            else:
                ids.append(item)
    if not ids or not all(isinstance(item, int) and not isinstance(item, bool) for item in ids):
        raise TargetError("Invalid batch IDs: expected a non-empty list of integers.")
    return ids


def resolve_git_root() -> Path:
    configured = os.environ.get("ODOO_DIRECT_PROJECT_ROOT")
    if configured:
        return Path(configured).resolve()
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], text=True, stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise TargetError("odoo-direct must run inside a Git repository.") from exc
    return Path(output.strip()).resolve()


def _config_loader():
    spec = importlib.util.spec_from_file_location(
        "odoo_runtime_config", Path(__file__).with_name("config.py")
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module


def load_project_config() -> dict:
    root = resolve_git_root()
    config_path = Path(os.environ.get("ODOO_DIRECT_CONFIG_FILE", root / ".odoo/config.toml"))
    worktree_path = Path(os.environ.get("ODOO_DIRECT_WORKTREE_FILE", root / ".odoo/worktree.toml"))
    loader = _config_loader()
    try:
        config = loader.load_merged_config(config_path, worktree_path)
        if loader.uses_shared_odoo(root) and not loader.shared_worktree_database(root):
            raise TargetError(
                f"{root} points .odoo at the primary checkout, but its folder name "
                "does not name a private database."
            )
        return loader.apply_shared_worktree_database(config, root)
    except loader.ConfigError as exc:
        raise TargetError(str(exc)) from exc


def secret_variable(target_name: str, database: str = "") -> str:
    token = re.sub(r"[^A-Za-z0-9]", "_", target_name).upper()
    if target_name == "local" and database:
        db_token = re.sub(r"[^A-Za-z0-9]", "_", database).upper()
        scoped = f"ODOO_DIRECT_LOCAL_{db_token}_API_KEY"
        if os.environ.get("ODOO_SHARED_DATABASE") == "1" or scoped in os.environ:
            return scoped
    return f"ODOO_DIRECT_{token}_API_KEY"


def _policy(value, where: str) -> str:
    if value not in POLICY_VALUES:
        raise TargetError(f"{where} has invalid policy {value!r}")
    return value


def validate_model_rules(tag_name: str, tag: dict) -> dict:
    """Validate the optional ``models`` table of one tag and return it."""
    models = tag.get("models", {})
    if not isinstance(models, dict):
        raise TargetError(f"tags.{tag_name}.models must be a table")
    for model, rule in models.items():
        where = f'tags.{tag_name}.models."{model}"'
        if not isinstance(rule, dict):
            raise TargetError(f"{where} must be a table")
        unknown = sorted(set(rule) - RULE_KEYS)
        if unknown:
            raise TargetError(f"{where} has unknown keys: {', '.join(unknown)}")
        for key in sorted(POLICY_KEYS & rule.keys()):
            _policy(rule[key], f"{where}.{key}")
        for section in ("fields", "methods"):
            entries = rule.get(section, {})
            if not isinstance(entries, dict):
                raise TargetError(f"{where}.{section} must be a table")
            for name, value in entries.items():
                _policy(value, f"{where}.{section}.{name}")
    return models


def matching_model(models: dict, model):
    """The model rule that applies: the exact name, else the longest ``prefix.*`` pattern."""
    if not model:
        return None
    if model in models:
        return model
    patterns = [key for key in models if key.endswith(".*") and model.startswith(key[:-1])]
    return max(patterns, key=len, default=None)


def tag_rule(tag_name: str, tag: dict, operation: str, model=None, method=None, fields=None):
    """Return ``(policy, source)`` for one tag; the most specific matching rule wins."""
    policy, source = tag[operation], f"tags.{tag_name}.{operation}"
    models = validate_model_rules(tag_name, tag)
    key = matching_model(models, model)
    if key is None:
        return policy, source
    rule = models[key]
    base = f'tags.{tag_name}.models."{key}"'
    if operation in rule:
        policy, source = rule[operation], f"{base}.{operation}"
    if operation == "exec" and method in rule.get("methods", {}):
        return rule["methods"][method], f"{base}.methods.{method}"
    field_rules = rule.get("fields", {})
    if operation in FIELD_OPERATIONS and fields and field_rules:
        candidates = [
            (field_rules[name], f"{base}.fields.{name}") if name in field_rules else (policy, source)
            for name in fields
        ]
        policy, source = max(candidates, key=lambda item: POLICY_VALUES[item[0]])
    return policy, source


def resolve_rule(config: dict, target_name: str, operation: str, model=None, method=None, fields=None):
    """Return ``(policy, source)``: most specific rule per tag, strictest across tags."""
    target = config["targets"][target_name]
    tag_names = target.get("tags")
    if not isinstance(tag_names, list) or not tag_names:
        raise TargetError(f"Target {target_name!r} must declare at least one tag.")
    results = []
    for tag_name in tag_names:
        tag = config.get("tags", {}).get(tag_name)
        if not isinstance(tag, dict):
            raise TargetError(f"Target {target_name!r} references unknown tag {tag_name!r}.")
        missing = sorted(POLICY_KEYS - tag.keys())
        if missing:
            raise TargetError(f"Tag {tag_name!r} is missing policies: {', '.join(missing)}")
        invalid = {key: tag[key] for key in POLICY_KEYS if tag[key] not in POLICY_VALUES}
        if invalid:
            raise TargetError(f"Tag {tag_name!r} has invalid policies: {invalid}")
        results.append(tag_rule(tag_name, tag, operation, model, method, fields))
    if operation == "exec" and method in EXEC_ALIASES:
        aliased, via = resolve_rule(config, target_name, EXEC_ALIASES[method], model)
        results.append((aliased, f"{via} (via exec {method})"))
    return max(results, key=lambda item: POLICY_VALUES[item[0]])


def resolve_policy(config: dict, target_name: str, operation: str, **scope) -> str:
    return resolve_rule(config, target_name, operation, **scope)[0]


# x2many commands that create (0), update (1) or delete (2) the related record. Link and unlink
# commands (3-6) only change the relation, so they follow the parent model's right.
RECORD_COMMANDS = {0, 1, 2}


def has_record_commands(values: dict) -> bool:
    """True when any x2many command list changes related records, such as ``[(2, 5)]``."""
    return any(
        isinstance(item, (list, tuple)) and item and item[0] in RECORD_COMMANDS
        for value in values.values() if isinstance(value, (list, tuple))
        for item in value
    )


def scoped_policy(config: dict, args: argparse.Namespace):
    """Resolve the policy for a parsed command. Returns ``(policy, source, fields)``."""
    values = None
    records = None
    if args.command in FIELD_OPERATIONS:
        values = parse_literal(args.values, "values", dict)
        fields = sorted(values) if values else None
    elif args.command == "batch" and args.batch_command == "create":
        records = parse_batch_records(args.values)
        args._parsed_records = records
        fields = sorted({key for record in records for key in record}) or None
    elif args.command == "batch" and args.batch_command == "write":
        values = parse_literal(args.values, "values", dict)
        args._parsed_values = values
        fields = sorted(values) if values else None
    else:
        fields = None
    policy, source = resolve_rule(
        config, args.target, args.operation,
        model=getattr(args, "model", None), method=getattr(args, "method", None), fields=fields,
    )
    has_rel = (values and has_record_commands(values)) or (
        records and any(has_record_commands(record) for record in records)
    )
    if policy == "allow" and ".models." in source and has_rel:
        policy, source = "ask", f"{source} (relational commands need approval)"
    return policy, source, fields


def write_audit_entry(entry: dict) -> None:
    try:
        path = resolve_git_root() / ".odoo" / AUDIT_LOG
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
    except (OSError, TargetError) as exc:
        print(f"Warning: audit log not written: {exc}", file=sys.stderr)


def audit(args, label: str, target_config: dict, policy: str, source: str, fields, result) -> None:
    """Append one JSON line per executed change. Values are never logged."""
    if args.command == "batch" or args.operation == "read" or (
        isinstance(result, dict) and result.get("status") == "preview"
    ):
        return
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "target": label,
        "database": target_config["database"],
        "operation": args.operation,
        "model": getattr(args, "model", None),
        "method": getattr(args, "method", None),
        "ids": getattr(args, "ids", None),
        "fields": fields,
        "policy": policy,
        "rule": source,
        "confirmed": bool(getattr(args, "confirm", False)),
        "result_id": result.get("result") if args.operation == "create" and isinstance(result, dict) else None,
    }
    write_audit_entry(entry)


def ask_access(project: str) -> dict:
    """Ask the odoo-access service for the project's connections: one JSON line each way."""
    path = os.environ.get("ODOO_ACCESS_SOCKET", ACCESS_SOCKET)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(path)
            sock.sendall(json.dumps({"project": project}).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data or b"null") or {}
    except (OSError, ValueError) as exc:
        raise TargetError(
            f"The odoo-access service did not answer at {path} ({type(exc).__name__}). Remote targets and "
            "their keys come only from it: check `systemctl status odoo-access` or ask Gerhard."
        ) from exc


def access_tag(rights: dict) -> dict:
    """Five-letter rights as an odoo-direct tag: R/W allow, A ask, - deny; the ``*`` row is the base."""
    def policies(code: str) -> dict:
        if not re.fullmatch(r"[RA-][WA-]{4}", str(code)):
            raise TargetError(f"The odoo-access service sent an invalid rights code {code!r}.")
        return {op: "allow" if ch in "RW" else "ask" if ch == "A" else "deny" for op, ch in zip(ACCESS_OPERATIONS, code)}
    tag = policies(rights.get("*", "-----"))
    tag["models"] = {model: policies(code) for model, code in rights.items() if model != "*"}
    return tag


def add_access_targets(config: dict) -> None:
    """Add the project's remote targets from the odoo-access service. A target in config.toml wins."""
    project = (config.get("project") or {}).get("name")
    if not project:
        return
    answer = ask_access(project)
    if not answer.get("ok"):
        raise TargetError(f"The odoo-access service refused: {answer.get('error', 'no reason given')}")
    targets, tags = config.setdefault("targets", {}), config.setdefault("tags", {})
    for conn in answer.get("connections") or []:
        name = conn["name"]
        if name in targets:
            continue
        tag_name = f"odoo-access:{name}"
        tags[tag_name] = access_tag(conn.get("rights") or {})
        targets[name] = {"url": conn["url"], "database": conn["database"], "odoo_version": conn["odoo_version"],
                         "username": conn.get("login", ""), "tags": [tag_name], "source": "odoo-access"}
        SERVICE_KEYS[name] = conn["api_key"]
    config["access_unavailable"] = {
        item["name"]: item["reason"] for item in answer.get("unavailable") or [] if item["name"] not in targets
    }


def require_target(config: dict, target_name: str) -> None:
    """Raise a clear error for a target that is neither in config.toml nor handed out by the service."""
    if target_name in (config.get("targets") or {}):
        return
    reason = (config.get("access_unavailable") or {}).get(target_name)
    if reason:
        raise TargetError(f"Target {target_name!r} is not available: {reason}.")
    declared = ", ".join(sorted(config.get("targets") or {})) or "none"
    raise TargetError(f"Unknown target {target_name!r}. Declared targets: {declared}")


def target_client(config: dict, target_name: str, timeout: float = DEFAULT_TIMEOUT):
    if not TARGET_NAME_RE.fullmatch(target_name):
        raise TargetError(f"Invalid target name: {target_name!r}")
    targets = config.get("targets")
    if not isinstance(targets, dict) or target_name not in targets:
        declared = ", ".join(sorted(targets or {})) or "none"
        raise TargetError(f"Unknown target {target_name!r}. Declared targets: {declared}")
    target = targets[target_name]
    if not isinstance(target, dict):
        raise TargetError(f"Target {target_name!r} must be a mapping.")
    try:
        version = parse_major_version(target.get("odoo_version"))
    except ValueError as exc:
        raise TargetError(
            f"Target {target_name!r} must declare odoo_version as a major number "
            "or version string (for example 19 or saas~19.3.1.3)."
        ) from exc
    if version < 17:
        raise TargetError(f"Target {target_name!r} runs unsupported Odoo {version}; minimum is 17.")
    from_service = target_name in SERVICE_KEYS and target.get("source") == "odoo-access"
    variable = "the odoo-access service" if from_service else secret_variable(target_name, target.get("database", ""))
    resolved = {
        "url": target.get("url", ""),
        "database": target.get("database", ""),
        "api_key": SERVICE_KEYS[target_name] if from_service else os.environ.get(variable, ""),
        "odoo_version": version,
    }
    if version < 19:
        resolved["username"] = target.get("username", "")
    missing = [key for key, value in resolved.items() if not value]
    if missing:
        detail = variable if "api_key" in missing else ", ".join(missing)
        raise TargetError(f"Target {target_name!r} is missing configuration: {detail}")
    client = (
        OdooDirect(config=resolved, timeout=timeout)
        if version >= 19
        else OdooXmlRpc(config=resolved, timeout=timeout)
    )
    return client, resolved, target_name


def print_targets(config: dict, as_json: bool) -> None:
    targets = config.get("targets", {})
    rows = []
    for name, target in sorted(targets.items()):
        from_service = target.get("source") == "odoo-access" and name in SERVICE_KEYS
        has_key = from_service or os.environ.get(secret_variable(name, target.get("database", "")))
        rows.append({
            "target": name,
            "database": target.get("database", ""),
            "endpoint": urlsplit(target.get("url", "")).netloc,
            "tags": ", ".join(target.get("tags", [])),
            "odoo": target.get("odoo_version", ""),
            "credentials": "configured" if has_key else "missing",
            "source": "odoo-access" if from_service else "config.toml",
        })
    for name, reason in sorted((config.get("access_unavailable") or {}).items()):
        rows.append({"target": name, "source": "odoo-access", "credentials": reason})
    if as_json:
        print(json.dumps(rows, sort_keys=True))
    else:
        print_table(rows)


def clean_cell(value) -> str:
    if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], int):
        rendered = f"{value[1]} ({value[0]})"
    else:
        rendered = str(value if value is not None else "")
    rendered = rendered.replace("|", "\\|").replace("\n", " ")
    return rendered if len(rendered) <= MAX_CELL else rendered[: MAX_CELL - 3] + "..."


def print_table(rows: list[dict]) -> None:
    if not rows:
        print("No records found.")
        return
    shown = rows[:MAX_ROWS]
    columns: list[str] = []
    for row in shown:
        columns.extend(key for key in row if key not in columns)
    print("| " + " | ".join(columns) + " |")
    print("| " + " | ".join("---" for _ in columns) + " |")
    for row in shown:
        print("| " + " | ".join(clean_cell(row.get(key, "")) for key in columns) + " |")


def render_result(command: str, result) -> None:
    if command == "batch" and isinstance(result, dict):
        summary = {key: value for key, value in result.items() if key not in ("ids", "chunks")}
        if isinstance(result.get("ids"), list) and result["ids"]:
            summary["first_id"] = result["ids"][0]
            summary["last_id"] = result["ids"][-1]
        print_table([summary])
    elif command == "fields" and isinstance(result, dict):
        print_table([
            {
                "field": name,
                "type": details.get("type", ""),
                "required": bool(details.get("required")),
                "readonly": bool(details.get("readonly")),
                "label": details.get("string", ""),
            }
            for name, details in sorted(result.items())
        ])
    elif command == "search" and isinstance(result, list):
        print_table([{"id": record_id} for record_id in result])
    elif isinstance(result, list) and (not result or isinstance(result[0], dict)):
        print_table(result)
    elif isinstance(result, dict):
        print_table([result])
    elif result is not None:
        print(result)


def _load_checkpoint(path: Path, expected: dict, total: int) -> tuple[int, int, list[int]]:
    if not path.exists():
        return 0, 0, []
    resumed_offset = 0
    chunk_count = 0
    prior_ids: list[int] = []
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TargetError(f"Unable to read checkpoint file {path}: {exc}") from exc
    for lineno, line in enumerate(raw_lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise TargetError(f"Corrupt checkpoint line {lineno} in {path}: {exc}") from exc
        for key in ("target", "model", "operation", "method"):
            if expected.get(key) is not None and entry.get(key) != expected.get(key):
                raise TargetError(
                    f"Checkpoint {path} belongs to {entry.get(key)!r} for {key}, expected {expected.get(key)!r}."
                )
        if entry.get("offset") != resumed_offset or not isinstance(entry.get("count"), int) or entry["count"] <= 0:
            raise TargetError(
                f"Checkpoint {path} line {lineno} has non-contiguous offset {entry.get('offset')!r} "
                f"(expected {resumed_offset})."
            )
        resumed_offset += entry["count"]
        chunk_count += 1
        if isinstance(entry.get("ids"), list):
            prior_ids.extend(entry["ids"])
    if resumed_offset > total:
        raise TargetError(f"Checkpoint {path} offset {resumed_offset} exceeds input size {total}.")
    return resumed_offset, chunk_count, prior_ids


def _append_checkpoint(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def execute_batch(
    client: OdooDirect,
    args: argparse.Namespace,
    policy: str = "ask",
    *,
    label: str = "",
    on_chunk=None,
):
    approved = policy == "allow" or getattr(args, "confirm", False)
    if policy == "deny":
        raise TargetError(f"The selected target denies {args.operation} operations.")
    batch_size = args.batch_size
    if batch_size < 1:
        raise TargetError("Batch size must be at least 1.")

    sub = args.batch_command
    if sub == "create":
        items = getattr(args, "_parsed_records", None)
        if items is None:
            items = parse_batch_records(args.values)
        context = parse_literal(args.context, "context", dict) if args.context else None
        fields = sorted({key for record in items for key in record})
    elif sub == "write":
        items = parse_batch_ids(args.ids)
        values = getattr(args, "_parsed_values", None)
        if values is None:
            values = parse_literal(args.values, "values", dict)
        fields = sorted(values)
    elif sub == "unlink":
        items = parse_batch_ids(args.ids)
        fields = None
    elif sub == "exec":
        items = parse_batch_ids(args.ids)
        kwargs = parse_literal(args.kwargs, "keyword arguments", dict)
        context = parse_literal(args.context, "context", dict) if args.context else None
        fields = None
    else:
        raise TargetError(f"Unknown batch command: {sub!r}")

    total = len(items)
    num_batches = (total + batch_size - 1) // batch_size
    preview = {
        "status": "preview",
        "operation": args.operation,
        "batch_command": sub,
        "model": args.model,
        "count": total,
        "batch_size": batch_size,
        "batches": num_batches,
    }
    if fields is not None:
        preview["fields"] = fields
    if sub == "exec":
        preview["method"] = args.method
        preview["context"] = context or {}
        preview["kwargs"] = kwargs
    if not approved:
        if not args.json:
            print_table([preview])
            print("No changes made. Re-run with --confirm only after explicit user approval.")
        return preview

    ckpt_path = Path(args.checkpoint) if getattr(args, "checkpoint", None) else None
    ckpt_meta = {
        "target": label or args.target,
        "model": args.model,
        "operation": args.operation,
        "method": getattr(args, "method", None),
    }
    resumed = 0
    chunk_index = 0
    all_ids: list[int] = []
    if ckpt_path is not None:
        resumed, chunk_index, all_ids = _load_checkpoint(ckpt_path, ckpt_meta, total)

    chunks_summary = []
    processed = 0
    t_total = time.monotonic()

    for offset in range(resumed, total, batch_size):
        chunk = items[offset : offset + batch_size]
        t0 = time.monotonic()
        try:
            if sub == "create":
                created_ids = client.create_batch(args.model, chunk, context=context)
                chunk_ids = created_ids
                all_ids.extend(created_ids)
            elif sub == "write":
                client.write(args.model, chunk, values)
                chunk_ids = chunk
            elif sub == "unlink":
                client.unlink(args.model, chunk)
                chunk_ids = chunk
            else:
                client.call(args.model, args.method, ids=chunk, context=context, **kwargs)
                chunk_ids = chunk
        except (OdooError, TargetError) as exc:
            raise type(exc)(
                f"Batch {chunk_index} failed at offset {offset} ({resumed + processed}/{total} completed): {exc}"
            ) from exc
        elapsed = round(time.monotonic() - t0, 4)
        processed += len(chunk)
        chunk_info = {"chunk": chunk_index, "offset": offset, "count": len(chunk), "elapsed_s": elapsed}
        chunks_summary.append(chunk_info)
        if on_chunk is not None:
            on_chunk(chunk_info, chunk_ids)
        if ckpt_path is not None:
            ckpt_entry = {**ckpt_meta, **chunk_info}
            if sub == "create":
                ckpt_entry["ids"] = chunk_ids
            _append_checkpoint(ckpt_path, ckpt_entry)
        if not args.json:
            print(
                f"Batch {chunk_index + 1}: offset={offset} count={len(chunk)} "
                f"elapsed={elapsed:.2f}s ({resumed + processed}/{total})",
                file=sys.stderr,
                flush=True,
            )
        chunk_index += 1

    total_elapsed = round(time.monotonic() - t_total, 4)
    rate = round(processed / total_elapsed, 2) if total_elapsed > 0 and processed > 0 else 0.0
    summary = {
        "status": "ok",
        "operation": args.operation,
        "batch_command": sub,
        "model": args.model,
        "total": total,
        "resumed": resumed,
        "processed": processed,
        "batch_size": batch_size,
        "batches": len(chunks_summary),
        "elapsed_s": total_elapsed,
        "records_per_sec": rate,
        "chunks": chunks_summary,
    }
    if sub == "create":
        summary["created"] = processed
        summary["ids"] = all_ids
    elif sub == "exec":
        summary["method"] = args.method
    return summary


def execute_command(client: OdooDirect, args: argparse.Namespace, policy: str = "ask", *, label: str = "", on_chunk=None):
    if args.command == "batch":
        return execute_batch(client, args, policy, label=label, on_chunk=on_chunk)
    approved = policy == "allow" or getattr(args, "confirm", False)
    if policy == "deny":
        raise TargetError(f"The selected target denies {args.operation} operations.")
    if args.operation == "read" and not approved:
        return {"status": "approval-required", "operation": "read", "command": args.command}
    if args.command == "test":
        actual_version = client.server_major_version()
        if actual_version != client.odoo_version:
            raise TargetError(
                f"Target declares Odoo {client.odoo_version}, but the server reports Odoo {actual_version}."
            )
        context = client.context_get()
        count = client.search_count("res.partner", [])
        return {
            "status": "connected", "transport": client.transport,
            "odoo version": actual_version, "uid": context.get("uid"), "res.partner count": count,
        }
    if args.command == "search":
        return client.search(args.model, parse_literal(args.domain, "domain", list), limit=args.limit)
    if args.command == "read":
        fields = parse_literal(args.fields, "fields", list) if args.fields else None
        return client.read(args.model, parse_literal(args.ids, "IDs", list), fields)
    if args.command == "search-read":
        fields = parse_literal(args.fields, "fields", list) if args.fields else None
        return client.search_read(
            args.model, parse_literal(args.domain, "domain", list), fields, limit=args.limit
        )
    if args.command == "count":
        return client.search_count(args.model, parse_literal(args.domain, "domain", list))
    if args.command == "fields":
        return client.call(args.model, "fields_get")

    if args.command == "create":
        values = parse_literal(args.values, "values", dict)
        preview = {"status": "preview", "operation": "create", "model": args.model, "values": values}
        if not args.json:
            print_table([{"field": key, "new": value} for key, value in values.items()])
        if not approved:
            if not args.json:
                print("No changes made. Re-run with --confirm only after explicit user approval.")
            return preview
        record_id = client.create(args.model, values)
        return {"result": record_id, "readback": client.read(args.model, [record_id])}

    ids = parse_literal(args.ids, "IDs", list)
    if args.command == "write":
        values = parse_literal(args.values, "values", dict)
        records = client.read(args.model, ids, list(values))
        preview = {
            "status": "preview", "operation": "write", "model": args.model,
            "ids": ids, "current": records, "values": values,
        }
        if not args.json:
            print_table([
                {"id": record["id"], "field": field, "current": record.get(field), "new": value}
                for record in records
                for field, value in values.items()
            ])
        if not approved:
            if not args.json:
                print("No changes made. Re-run with --confirm only after explicit user approval.")
            return preview
        result = client.write(args.model, ids, values)
        return {"result": result, "readback": client.read(args.model, ids, list(values))}
    if args.command == "unlink":
        records = client.read(args.model, ids, ["display_name"])
        preview = {
            "status": "preview", "operation": "unlink", "model": args.model,
            "ids": ids, "current": records,
        }
        if not args.json:
            print_table(records)
        if not approved:
            if not args.json:
                print("No changes made. Re-run with --confirm only after explicit user approval.")
            return preview
        return client.unlink(args.model, ids)

    kwargs = parse_literal(args.kwargs, "keyword arguments", dict)
    context = parse_literal(args.context, "context", dict) if args.context else None
    preview = {
        "status": "preview", "operation": "exec", "model": args.model,
        "method": args.method, "ids": ids, "context": context or {}, "kwargs": kwargs,
    }
    if not args.json:
        print_table([{
        "model": args.model,
        "method": args.method,
        "ids": ids,
        "context": context or {},
        "kwargs": kwargs,
        }])
    if not approved:
        if not args.json:
            print("No method called. Re-run with --confirm only after explicit user approval.")
        return preview
    return client.call(args.model, args.method, ids=ids or None, context=context, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="odoo-direct",
        description="Deterministic Odoo model access to a named target from .odoo/config.toml.",
    )
    parser.add_argument("--json", action="store_true", help="Emit one machine-readable JSON object")
    parser.add_argument("--timeout", type=float, default=None, help="HTTP request timeout in seconds")
    parser.add_argument("target", help="Target name declared in .odoo/config.toml")
    subparsers = parser.add_subparsers(dest="command", required=True)
    def add_read_approval(command_parser):
        command_parser.add_argument("--confirm", action="store_true")
        command_parser.set_defaults(operation="read")
    def add_batch_common(command_parser):
        command_parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
        command_parser.add_argument("--checkpoint", help="JSONL file to record completed chunks for resume")
        command_parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS)
        command_parser.add_argument("--confirm", action="store_true")

    test = subparsers.add_parser("test", help="Verify the selected connection and Odoo version")
    add_read_approval(test)
    search = subparsers.add_parser("search")
    search.add_argument("model")
    search.add_argument("domain")
    search.add_argument("--limit", type=int)
    add_read_approval(search)
    read = subparsers.add_parser("read")
    read.add_argument("model")
    read.add_argument("ids")
    read.add_argument("fields", nargs="?")
    add_read_approval(read)
    search_read = subparsers.add_parser("search-read")
    search_read.add_argument("model")
    search_read.add_argument("domain")
    search_read.add_argument("fields", nargs="?")
    search_read.add_argument("--limit", type=int)
    add_read_approval(search_read)
    count = subparsers.add_parser("count")
    count.add_argument("model")
    count.add_argument("domain", nargs="?", default="[]")
    add_read_approval(count)
    fields = subparsers.add_parser("fields")
    fields.add_argument("model")
    add_read_approval(fields)
    execute = subparsers.add_parser("exec")
    execute.add_argument("model")
    execute.add_argument("method")
    execute.add_argument("--ids", default="[]")
    execute.add_argument("--context")
    execute.add_argument("--kwargs", default="{}")
    execute.add_argument("--confirm", action="store_true")
    execute.set_defaults(operation="exec")
    create = subparsers.add_parser("create")
    create.add_argument("model")
    create.add_argument("values")
    create.add_argument("--confirm", action="store_true")
    create.set_defaults(operation="create")
    write = subparsers.add_parser("write")
    write.add_argument("model")
    write.add_argument("ids")
    write.add_argument("values")
    write.add_argument("--confirm", action="store_true")
    write.set_defaults(operation="write")
    unlink = subparsers.add_parser("unlink")
    unlink.add_argument("model")
    unlink.add_argument("ids")
    unlink.add_argument("--confirm", action="store_true")
    unlink.set_defaults(operation="unlink")

    batch = subparsers.add_parser("batch", help="Chunked create, write, unlink, or exec with optional checkpointing")
    batch_sub = batch.add_subparsers(dest="batch_command", required=True)
    b_create = batch_sub.add_parser("create", help="Create records in chunks from JSON, JSONL, @file, or @-")
    b_create.add_argument("model")
    b_create.add_argument("values")
    b_create.add_argument("--context")
    add_batch_common(b_create)
    b_create.set_defaults(operation="create")
    b_write = batch_sub.add_parser("write", help="Write one values dict across chunked IDs")
    b_write.add_argument("model")
    b_write.add_argument("ids")
    b_write.add_argument("values")
    add_batch_common(b_write)
    b_write.set_defaults(operation="write")
    b_unlink = batch_sub.add_parser("unlink", help="Unlink records in chunks")
    b_unlink.add_argument("model")
    b_unlink.add_argument("ids")
    add_batch_common(b_unlink)
    b_unlink.set_defaults(operation="unlink")
    b_exec = batch_sub.add_parser("exec", help="Call a model method on chunked IDs")
    b_exec.add_argument("model")
    b_exec.add_argument("method")
    b_exec.add_argument("ids")
    b_exec.add_argument("--context")
    b_exec.add_argument("--kwargs", default="{}")
    add_batch_common(b_exec)
    b_exec.set_defaults(operation="exec")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw in (["-h"], ["--help"]):
        build_parser().parse_args(raw)
        return 0
    config = load_project_config()
    if raw and raw[0] == "targets":
        try:
            add_access_targets(config)
        except TargetError as exc:
            print(f"Warning: {exc}", file=sys.stderr)
        print_targets(config, "--json" in raw[1:])
        return 0
    args = build_parser().parse_args(raw)
    if args.target not in (config.get("targets") or {}):
        add_access_targets(config)
        require_target(config, args.target)
    timeout = args.timeout if args.timeout is not None else (
        DEFAULT_BATCH_TIMEOUT if args.command == "batch" else DEFAULT_TIMEOUT
    )
    if timeout <= 0:
        raise TargetError("Timeout must be greater than 0.")
    client, target_config, label = target_client(config, args.target, timeout=timeout)
    policy, source, fields = scoped_policy(config, args)
    endpoint = urlsplit(target_config["url"]).netloc or "invalid-host"
    if not args.json:
        print(f"Target: {label}")
        print(f"Database: {target_config['database']}")
        print(f"Endpoint: {endpoint}", flush=True)
        print(f"Policy: {args.operation}={policy} ({source})", flush=True)

    def audit_chunk(chunk_info: dict, chunk_ids: list[int]) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "target": label,
            "database": target_config["database"],
            "operation": args.operation,
            "batch": chunk_info["chunk"],
            "offset": chunk_info["offset"],
            "count": chunk_info["count"],
            "model": getattr(args, "model", None),
            "method": getattr(args, "method", None),
            "fields": fields,
            "policy": policy,
            "rule": source,
            "confirmed": bool(getattr(args, "confirm", False)),
            "result_ids_count": len(chunk_ids) if args.operation == "create" else None,
        }
        write_audit_entry(entry)

    result = execute_command(
        client, args, policy, label=label, on_chunk=audit_chunk if args.command == "batch" else None
    )
    audit(args, label, target_config, policy, source, fields, result)
    if args.json:
        print(json.dumps({
            "target": label,
            "database": target_config["database"],
            "endpoint": endpoint,
            "policy": policy,
            "result": result,
            "rule": source,
        }, sort_keys=True))
    else:
        render_result(args.command, result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (TargetError, OdooAuthError, OdooConfigError, OdooError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
