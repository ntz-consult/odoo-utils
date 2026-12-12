#!/usr/bin/env python3
"""Tests for named odoo-direct targets and operation policies."""

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).with_name("direct.py")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "direct"))
SPEC = importlib.util.spec_from_file_location("odoo_direct_cli", SCRIPT)
CLI = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
sys.modules[SPEC.name] = CLI
SPEC.loader.exec_module(CLI)


def config():
    return {
        "version": 1,
        "tags": {
            "production": {"read": "allow", "create": "ask", "write": "ask", "unlink": "ask", "exec": "ask"},
            "develop": {"read": "allow", "create": "allow", "write": "allow", "unlink": "ask", "exec": "ask"},
            "locked": {"read": "allow", "create": "deny", "write": "deny", "unlink": "deny", "exec": "deny"},
        },
        "targets": {
            "production-17": {"odoo_version": 17, "url": "https://legacy.example.com", "database": "live17", "username": "agent@example.com", "tags": ["production"]},
            "production": {"odoo_version": 19, "url": "https://example.odoo.com", "database": "live", "tags": ["production"]},
            "upgrade-19": {"odoo_version": 19, "url": "http://127.0.0.1:8096", "database": "upgrade", "tags": ["develop"]},
        },
    }


class DirectCliTests(unittest.TestCase):
    def test_shared_local_database_uses_its_own_key(self):
        value = config()
        value['targets']['local'] = {'odoo_version': 19, 'url': 'http://localhost:8096',
                                     'database': 'ibcorr_ticket_17', 'tags': ['develop']}
        with patch.dict(os.environ, {'ODOO_SHARED_DATABASE': '1',
                                    'ODOO_DIRECT_LOCAL_API_KEY': 'wrong-primary-key',
                                    'ODOO_DIRECT_LOCAL_IBCORR_TICKET_17_API_KEY': 'worktree-key'}, clear=True):
            client, target, _ = CLI.target_client(value, 'local')
        self.assertEqual(target['api_key'], 'worktree-key')

    def test_shared_local_database_does_not_fall_back_to_primary_key(self):
        value = config()
        value['targets']['local'] = {'odoo_version': 19, 'url': 'http://localhost:8096',
                                     'database': 'ibcorr_ticket_17', 'tags': ['develop']}
        with patch.dict(os.environ, {'ODOO_SHARED_DATABASE': '1',
                                    'ODOO_DIRECT_LOCAL_API_KEY': 'wrong-primary-key'}, clear=True):
            with self.assertRaisesRegex(CLI.TargetError, 'LOCAL_IBCORR_TICKET_17_API_KEY'):
                CLI.target_client(value, 'local')

    def test_derived_secret_name(self):
        with patch.dict(os.environ, {"ODOO_DIRECT_UPGRADE_19_API_KEY": "key"}, clear=True):
            client, target, label = CLI.target_client(config(), "upgrade-19")
        self.assertEqual(client.database, "upgrade")
        self.assertEqual(target["url"], "http://127.0.0.1:8096")
        self.assertEqual(label, "upgrade-19")

    def test_odoo_17_selects_xml_rpc(self):
        with patch.dict(os.environ, {"ODOO_DIRECT_PRODUCTION_17_API_KEY": "key"}, clear=True):
            client, target, label = CLI.target_client(config(), "production-17")
        self.assertEqual(client.transport, "xml-rpc")
        self.assertEqual(client.username, "agent@example.com")
        self.assertEqual(target["odoo_version"], 17)
        self.assertEqual(label, "production-17")

    def test_xml_rpc_requires_username(self):
        value = config()
        del value["targets"]["production-17"]["username"]
        with patch.dict(os.environ, {"ODOO_DIRECT_PRODUCTION_17_API_KEY": "key"}, clear=True):
            with self.assertRaisesRegex(CLI.TargetError, "username"):
                CLI.target_client(value, "production-17")

    def test_saas_version_string_selects_json2(self):
        value = config()
        value["targets"]["production"]["odoo_version"] = "saas~19.3.1.3"
        with patch.dict(os.environ, {"ODOO_DIRECT_PRODUCTION_API_KEY": "key"}, clear=True):
            client, target, label = CLI.target_client(value, "production")
        self.assertEqual(client.transport, "json-2")
        self.assertEqual(client.odoo_version, 19)
        self.assertEqual(target["odoo_version"], 19)
        self.assertEqual(label, "production")

    def test_dotted_version_selects_json2(self):
        value = config()
        value["targets"]["production"]["odoo_version"] = "19.3.1.3"
        with patch.dict(os.environ, {"ODOO_DIRECT_PRODUCTION_API_KEY": "key"}, clear=True):
            client, _target, _label = CLI.target_client(value, "production")
        self.assertEqual(client.odoo_version, 19)

    def test_versions_before_17_are_rejected(self):
        value = config()
        value["targets"]["production-17"]["odoo_version"] = 16
        with self.assertRaisesRegex(CLI.TargetError, "minimum is 17"):
            CLI.target_client(value, "production-17")

    def test_connection_test_rejects_version_mismatch(self):
        client = MagicMock(odoo_version=17, transport="xml-rpc")
        client.server_major_version.return_value = 18
        args = CLI.build_parser().parse_args(["production-17", "test"])
        with self.assertRaisesRegex(CLI.TargetError, "server reports Odoo 18"):
            CLI.execute_command(client, args, "allow")
        client.context_get.assert_not_called()

    def test_connection_test_accepts_matching_saas_major(self):
        client = MagicMock(odoo_version=19, transport="json-2")
        client.server_major_version.return_value = 19
        client.context_get.return_value = {"uid": 2}
        client.search_count.return_value = 4
        args = CLI.build_parser().parse_args(["production", "test"])
        result = CLI.execute_command(client, args, "allow")
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["odoo version"], 19)

    def test_strictest_tag_wins(self):
        value = config()
        value["targets"]["upgrade-19"]["tags"] = ["develop", "locked"]
        self.assertEqual(CLI.resolve_policy(value, "upgrade-19", "write"), "deny")

    def test_missing_operation_policy_fails(self):
        value = config()
        del value["tags"]["develop"]["exec"]
        with self.assertRaisesRegex(CLI.TargetError, "missing policies: exec"):
            CLI.resolve_policy(value, "upgrade-19", "write")

    def test_config_allows_production_write(self):
        value = config()
        value["tags"]["production"]["write"] = "allow"
        self.assertEqual(CLI.resolve_policy(value, "production", "write"), "allow")

    def test_ask_previews_without_write(self):
        client = MagicMock()
        client.read.return_value = [{"id": 4, "name": "Before"}]
        args = CLI.build_parser().parse_args(["production", "write", "res.partner", "[4]", "{'name': 'After'}"])
        self.assertEqual(CLI.execute_command(client, args, "ask")["status"], "preview")
        client.write.assert_not_called()

    def test_allow_writes_and_reads_back(self):
        client = MagicMock()
        client.read.side_effect = [[{"id": 4, "name": "Before"}], [{"id": 4, "name": "After"}]]
        client.write.return_value = True
        args = CLI.build_parser().parse_args(["upgrade-19", "write", "res.partner", "[4]", "{'name': 'After'}"])
        result = CLI.execute_command(client, args, "allow")
        self.assertEqual(result["readback"][0]["name"], "After")

    def test_deny_never_calls_target(self):
        client = MagicMock()
        args = CLI.build_parser().parse_args(["upgrade-19", "create", "res.partner", "{'name': 'No'}"])
        with self.assertRaisesRegex(CLI.TargetError, "denies create"):
            CLI.execute_command(client, args, "deny")
        client.create.assert_not_called()

    def test_target_listing_hides_secret(self):
        output = io.StringIO()
        with patch.dict(os.environ, {"ODOO_DIRECT_PRODUCTION_API_KEY": "hidden"}, clear=True), redirect_stdout(output):
            CLI.print_targets(config(), True)
        self.assertIn('"credentials": "configured"', output.getvalue())
        self.assertNotIn("hidden", output.getvalue())


def scoped():
    value = config()
    value["tags"]["production"]["models"] = {
        "helpdesk.ticket": {
            "create": "allow",
            "write": "allow",
            "fields": {"stage_id": "ask"},
            "methods": {"message_post": "allow"},
        },
        "res.partner": {"write": "deny"},
    }
    return value


class ModelRuleTests(unittest.TestCase):
    def test_legacy_config_unchanged(self):
        value = config()
        self.assertEqual(CLI.resolve_policy(value, "production", "write", model="res.partner"), "ask")
        self.assertEqual(CLI.resolve_policy(value, "upgrade-19", "write", model="res.partner"), "allow")
        self.assertEqual(CLI.resolve_rule(value, "production", "read")[1], "tags.production.read")

    def test_model_rule_overrides_tag(self):
        policy, source = CLI.resolve_rule(scoped(), "production", "write", model="helpdesk.ticket")
        self.assertEqual(policy, "allow")
        self.assertEqual(source, 'tags.production.models."helpdesk.ticket".write')
        self.assertEqual(CLI.resolve_policy(scoped(), "production", "create", model="helpdesk.ticket"), "allow")

    def test_other_models_keep_tag_policy(self):
        self.assertEqual(CLI.resolve_policy(scoped(), "production", "write", model="sale.order"), "ask")
        self.assertEqual(CLI.resolve_policy(scoped(), "production", "create", model="sale.order"), "ask")

    def test_unlink_and_exec_not_widened(self):
        value = scoped()
        self.assertEqual(CLI.resolve_policy(value, "production", "unlink", model="helpdesk.ticket"), "ask")
        self.assertEqual(
            CLI.resolve_policy(value, "production", "exec", model="helpdesk.ticket", method="action_x"), "ask"
        )

    def test_field_rule_strictest_touched_field(self):
        value = scoped()
        self.assertEqual(
            CLI.resolve_policy(value, "production", "write", model="helpdesk.ticket", fields=["name"]), "allow"
        )
        policy, source = CLI.resolve_rule(
            value, "production", "write", model="helpdesk.ticket", fields=["name", "stage_id"]
        )
        self.assertEqual(policy, "ask")
        self.assertEqual(source, 'tags.production.models."helpdesk.ticket".fields.stage_id')

    def test_method_rule(self):
        self.assertEqual(
            CLI.resolve_policy(scoped(), "production", "exec", model="helpdesk.ticket", method="message_post"),
            "allow",
        )

    def test_exec_alias_cannot_bypass_unlink(self):
        value = scoped()
        value["tags"]["production"]["models"]["helpdesk.ticket"]["exec"] = "allow"
        value["tags"]["production"]["models"]["helpdesk.ticket"]["methods"]["unlink"] = "allow"
        policy, source = CLI.resolve_rule(value, "production", "exec", model="helpdesk.ticket", method="unlink")
        self.assertEqual(policy, "ask")
        self.assertIn("via exec unlink", source)
        self.assertEqual(
            CLI.resolve_policy(value, "production", "exec", model="helpdesk.ticket", method="write"), "allow"
        )
        self.assertEqual(
            CLI.resolve_policy(value, "production", "exec", model="sale.order", method="write"), "ask"
        )

    def test_model_rule_can_tighten(self):
        self.assertEqual(CLI.resolve_policy(scoped(), "production", "write", model="res.partner"), "deny")

    def test_strictest_tag_still_wins(self):
        value = scoped()
        value["targets"]["production"]["tags"] = ["production", "locked"]
        self.assertEqual(CLI.resolve_policy(value, "production", "write", model="helpdesk.ticket"), "deny")

    def test_invalid_rules_rejected(self):
        value = config()
        value["tags"]["production"]["models"] = {"helpdesk.ticket": {"wirte": "allow"}}
        with self.assertRaisesRegex(CLI.TargetError, "unknown keys: wirte"):
            CLI.resolve_policy(value, "production", "write", model="sale.order")
        value["tags"]["production"]["models"] = {"helpdesk.ticket": {"write": "yes"}}
        with self.assertRaisesRegex(CLI.TargetError, "invalid policy"):
            CLI.resolve_policy(value, "production", "write", model="helpdesk.ticket")
        value["tags"]["production"]["models"] = {"helpdesk.ticket": {"methods": {"message_post": "always"}}}
        with self.assertRaisesRegex(CLI.TargetError, "invalid policy"):
            CLI.resolve_policy(value, "production", "read")

    def test_record_commands_detected(self):
        self.assertTrue(CLI.has_record_commands({"line_ids": [[2, 5]]}))
        self.assertTrue(CLI.has_record_commands({"tag_ids": [(0, 0, {"name": "New"})]}))
        self.assertTrue(CLI.has_record_commands({"line_ids": [(1, 5, {"name": "x"})]}))
        self.assertFalse(CLI.has_record_commands({"tag_ids": [(4, 1)]}))
        self.assertFalse(CLI.has_record_commands({"tag_ids": [(3, 1), (5,), (6, 0, [1, 2])]}))
        self.assertFalse(CLI.has_record_commands({"tag_ids": [1, 2], "name": "x"}))


class MainPolicyTests(unittest.TestCase):
    def run_main(self, value, argv):
        client = MagicMock()
        client.read.return_value = [{"id": 4, "name": "Before"}]
        client.write.return_value = True
        client.create.return_value = 9
        target = {"url": "https://example.odoo.com", "database": "live", "api_key": "k", "odoo_version": 19}
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / ".odoo").mkdir()
            env = {"ODOO_DIRECT_PROJECT_ROOT": root}
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(CLI, "load_project_config", return_value=value), \
                    patch.object(CLI, "target_client", return_value=(client, target, "production")), \
                    redirect_stdout(io.StringIO()) as output:
                CLI.main(["--json", *argv])
            log = Path(root) / ".odoo" / CLI.AUDIT_LOG
            lines = log.read_text().splitlines() if log.exists() else []
        return client, json.loads(output.getvalue()), lines

    def test_rule_allowed_write_runs_and_is_audited(self):
        client, out, lines = self.run_main(
            scoped(), ["production", "write", "helpdesk.ticket", "[4]", "{'name': 'Secret text'}"]
        )
        client.write.assert_called_once_with("helpdesk.ticket", [4], {"name": "Secret text"})
        self.assertEqual(out["policy"], "allow")
        self.assertEqual(out["rule"], 'tags.production.models."helpdesk.ticket".write')
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["fields"], ["name"])
        self.assertFalse(entry["confirmed"])
        self.assertNotIn("Secret text", lines[0])

    def test_rule_allowed_create_records_new_id(self):
        _client, _out, lines = self.run_main(scoped(), ["production", "create", "helpdesk.ticket", "{'name': 'T'}"])
        self.assertEqual(json.loads(lines[0])["result_id"], 9)

    def test_other_model_previews_without_audit(self):
        client, out, lines = self.run_main(
            scoped(), ["production", "write", "sale.order", "[4]", "{'name': 'After'}"]
        )
        client.write.assert_not_called()
        self.assertEqual(out["result"]["status"], "preview")
        self.assertEqual(lines, [])

    def test_relational_commands_fall_back_to_ask(self):
        client, out, _lines = self.run_main(
            scoped(), ["production", "write", "helpdesk.ticket", "[4]", "{'name': [(2, 5)]}"]
        )
        client.write.assert_not_called()
        self.assertEqual(out["policy"], "ask")
        self.assertIn("relational commands", out["rule"])

    def test_tag_level_allow_keeps_relational_commands(self):
        client, _out, _lines = self.run_main(
            config(), ["upgrade-19", "write", "res.partner", "[4]", "{'name': [(4, 5)]}"]
        )
        client.write.assert_called_once()

    def test_confirmed_ask_is_audited(self):
        client, _out, lines = self.run_main(
            scoped(), ["production", "write", "sale.order", "[4]", "{'name': 'After'}", "--confirm"]
        )
        client.write.assert_called_once()
        self.assertTrue(json.loads(lines[0])["confirmed"])



def access_answer():
    return {"ok": True, "project": "ibcorr", "connections": [
        {"name": "production", "url": "https://other.odoo.com", "database": "ignored", "odoo_version": 19,
         "login": "", "api_key": "service-key-production", "rights": {"*": "RAAAA"}},
        {"name": "live", "url": "https://ibcorr.odoo.com", "database": "ibcorr-main", "odoo_version": 19, "login": "",
         "api_key": "service-key-live",
         "rights": {"*": "RAAAA", "helpdesk.ticket": "RWWAA", "helpdesk.*": "R----", "account.analytic.line": "RWWWW"}},
        {"name": "old", "url": "https://old.example.com", "database": "old17", "odoo_version": 17,
         "login": "api@example.com", "api_key": "service-key-old", "rights": {"*": "R-A--"}},
    ], "unavailable": [{"name": "staging", "reason": "paused on the access page"}]}


def with_access(value=None, answer=None):
    value = value or config()
    value["project"] = {"name": "ibcorr"}
    with patch.object(CLI, "ask_access", return_value=answer or access_answer()) as ask:
        CLI.add_access_targets(value)
    ask.assert_called_once_with("ibcorr")
    return value


class AccessServiceTests(unittest.TestCase):
    """Remote targets that are not in config.toml come from the odoo-access service."""

    def setUp(self):
        CLI.SERVICE_KEYS.clear()

    def test_service_targets_are_added_and_config_targets_win(self):
        value = with_access()
        self.assertEqual(value["targets"]["production"]["url"], "https://example.odoo.com")  # config.toml wins
        self.assertNotIn("production", CLI.SERVICE_KEYS)
        self.assertEqual(value["targets"]["live"]["database"], "ibcorr-main")
        self.assertEqual(value["targets"]["old"]["username"], "api@example.com")

    def test_service_key_is_used_and_never_an_environment_key(self):
        value = with_access()
        with patch.dict(os.environ, {"ODOO_DIRECT_LIVE_API_KEY": "file-key"}, clear=True):
            _client, target, _ = CLI.target_client(value, "live")
        self.assertEqual(target["api_key"], "service-key-live")

    def test_five_letters_become_the_same_policies(self):
        value = with_access()
        rule = lambda op, model=None, method=None: CLI.resolve_policy(value, "live", op, model=model, method=method)
        self.assertEqual([rule(op) for op in ("read", "create", "write", "unlink", "exec")],
                         ["allow", "ask", "ask", "ask", "ask"])
        self.assertEqual([rule(op, "helpdesk.ticket") for op in ("read", "create", "write", "unlink", "exec")],
                         ["allow", "allow", "allow", "ask", "ask"])
        self.assertEqual(rule("write", "account.analytic.line"), "allow")
        self.assertEqual(rule("exec", "helpdesk.ticket", "write"), "ask")  # exec stays ask, alias allow: strictest
        self.assertEqual(rule("exec", "account.analytic.line", "unlink"), "allow")
        old = [CLI.resolve_policy(value, "old", op) for op in ("read", "create", "write", "unlink", "exec")]
        self.assertEqual(old, ["allow", "deny", "ask", "deny", "deny"])

    def test_a_model_pattern_covers_the_models_under_it_and_exact_wins(self):
        value = with_access()
        self.assertEqual(CLI.resolve_rule(value, "live", "write", model="helpdesk.stage"),
                         ("deny", 'tags.odoo-access:live.models."helpdesk.*".write'))
        self.assertEqual(CLI.resolve_policy(value, "live", "write", model="helpdesk.ticket"), "allow")
        self.assertEqual(CLI.resolve_policy(value, "live", "write", model="helpdesks.x"), "ask")

    def test_relational_rule_still_applies_to_service_rights(self):
        value = with_access()
        args = CLI.build_parser().parse_args(["live", "write", "account.analytic.line", "[4]", "{'tag_ids': [(0, 0, {'name': 'New'})]}"])
        policy, source, _ = CLI.scoped_policy(value, args)
        self.assertEqual(policy, "ask")
        self.assertIn("relational commands", source)

    def test_linking_existing_tags_follows_the_model_right(self):
        value = with_access()
        for tags in ("[(4, 7)]", "[(3, 7)]", "[(6, 0, [7, 8])]"):
            args = CLI.build_parser().parse_args(["live", "write", "helpdesk.ticket", "[4]", f"{{'tag_ids': {tags}}}"])
            self.assertEqual(CLI.scoped_policy(value, args)[0], "allow", tags)

    def test_paused_or_unknown_target_says_why(self):
        value = with_access()
        with self.assertRaisesRegex(CLI.TargetError, "staging.*paused on the access page"):
            CLI.require_target(value, "staging")
        with self.assertRaisesRegex(CLI.TargetError, "Unknown target 'nope'"):
            CLI.require_target(value, "nope")

    def test_no_project_name_means_no_service_targets(self):
        value = config()
        with patch.object(CLI, "ask_access") as ask:
            CLI.add_access_targets(value)
        ask.assert_not_called()
        self.assertNotIn("live", value["targets"])

    def test_service_down_is_a_clear_error(self):
        value = config()
        value["project"] = {"name": "ibcorr"}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"ODOO_ACCESS_SOCKET": str(Path(tmp) / "none.sock")}):
            with self.assertRaisesRegex(CLI.TargetError, "odoo-access service"):
                CLI.add_access_targets(value)

    def test_a_refusal_is_a_clear_error(self):
        value = config()
        value["project"] = {"name": "ibcorr"}
        with patch.object(CLI, "ask_access", return_value={"ok": False, "error": "Unknown project ibcorr."}):
            with self.assertRaisesRegex(CLI.TargetError, "Unknown project ibcorr"):
                CLI.add_access_targets(value)

    def test_ask_access_speaks_one_json_line_over_the_socket(self):
        import socketserver, threading

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                self.wfile.write(json.dumps({"ok": True, "project": request["project"], "connections": []}).encode() + b"\n")

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "creds.sock")
            server = socketserver.UnixStreamServer(path, Handler)
            threading.Thread(target=server.handle_request, daemon=True).start()
            with patch.dict(os.environ, {"ODOO_ACCESS_SOCKET": path}):
                self.assertEqual(CLI.ask_access("ibcorr"), {"ok": True, "project": "ibcorr", "connections": []})
            server.server_close()

    def test_targets_list_shows_where_each_target_comes_from(self):
        value = with_access()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()) as output:
            CLI.print_targets(value, True)
        rows = {row["target"]: row for row in json.loads(output.getvalue())}
        self.assertEqual(rows["live"]["source"], "odoo-access")
        self.assertEqual(rows["live"]["credentials"], "configured")
        self.assertEqual(rows["production"]["source"], "config.toml")
        self.assertEqual(rows["staging"], {"target": "staging", "source": "odoo-access",
                                           "credentials": "paused on the access page"})
        self.assertNotIn("service-key", output.getvalue())


class BatchTests(unittest.TestCase):
    def run_batch(self, value, argv, client=None):
        if client is None:
            client = MagicMock()
            client.create_batch.side_effect = lambda model, chunk, context=None: list(range(100, 100 + len(chunk)))
            client.write.return_value = True
            client.unlink.return_value = True
            client.call.return_value = True
        target = {"url": "https://example.odoo.com", "database": "live", "api_key": "k", "odoo_version": 19}
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / ".odoo").mkdir()
            env = {"ODOO_DIRECT_PROJECT_ROOT": root}
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(CLI, "load_project_config", return_value=value), \
                    patch.object(CLI, "target_client", return_value=(client, target, "upgrade-19")), \
                    redirect_stdout(io.StringIO()) as output:
                CLI.main(["--json", *argv])
            log = Path(root) / ".odoo" / CLI.AUDIT_LOG
            lines = log.read_text().splitlines() if log.exists() else []
        return client, json.loads(output.getvalue()), lines

    def test_batch_create_chunks_jsonl_and_audits_without_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = Path(tmp) / "records.jsonl"
            payload.write_text(
                "\n".join(json.dumps({"name": f"Secret-{i}"}) for i in range(5)) + "\n",
                encoding="utf-8",
            )
            client = MagicMock()
            next_id = iter(range(10, 15))
            client.create_batch.side_effect = lambda m, chunk, context=None: [next(next_id) for _ in chunk]
            client, out, lines = self.run_batch(
                config(),
                ["upgrade-19", "batch", "create", "res.partner", f"@{payload}", "--batch-size", "2"],
                client=client,
            )
        self.assertEqual(client.create_batch.call_count, 3)
        self.assertEqual(out["result"]["created"], 5)
        self.assertEqual(out["result"]["ids"], [10, 11, 12, 13, 14])
        self.assertEqual(out["result"]["batches"], 3)
        self.assertEqual(len(lines), 3)
        self.assertNotIn("Secret-", "\n".join(lines))

    def test_batch_create_checks_field_and_relational_rules_across_all_records(self):
        client = MagicMock()
        records = json.dumps([{"name": "OK"}, {"name": "Risky", "stage_id": 2}])
        client, out, lines = self.run_batch(
            scoped(),
            ["production", "batch", "create", "helpdesk.ticket", records],
            client=client,
        )
        client.create_batch.assert_not_called()
        self.assertEqual(out["policy"], "ask")
        self.assertEqual(out["result"]["status"], "preview")
        self.assertEqual(lines, [])

        rel_records = json.dumps([{"name": "OK"}, {"name": "Rel", "tag_ids": [[0, 0, {"name": "New"}]]}])
        client2 = MagicMock()
        client2, out2, _ = self.run_batch(
            scoped(),
            ["production", "batch", "create", "helpdesk.ticket", rel_records],
            client=client2,
        )
        client2.create_batch.assert_not_called()
        self.assertEqual(out2["policy"], "ask")
        self.assertIn("relational commands", out2["rule"])

    def test_batch_create_deny_blocks_before_calling_odoo(self):
        value = config()
        value["targets"]["upgrade-19"]["tags"] = ["develop", "locked"]
        client = MagicMock()
        with self.assertRaisesRegex(CLI.TargetError, "denies create"):
            self.run_batch(
                value,
                ["upgrade-19", "batch", "create", "res.partner", '[{"name": "A"}]'],
                client=client,
            )
        client.create_batch.assert_not_called()

    def test_batch_create_checkpoint_resumes_after_partial_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = Path(tmp) / "records.json"
            payload.write_text(json.dumps([{"name": f"R{i}"} for i in range(5)]), encoding="utf-8")
            ckpt = Path(tmp) / "ckpt.jsonl"

            client1 = MagicMock()
            calls = []

            def flaky_create(model, chunk, context=None):
                calls.append(len(chunk))
                if len(calls) == 2:
                    raise CLI.OdooError("boom on chunk 2")
                return [100 + i for i in range(len(chunk))]

            client1.create_batch.side_effect = flaky_create
            with self.assertRaisesRegex(CLI.OdooError, "boom on chunk 2"):
                self.run_batch(
                    config(),
                    [
                        "upgrade-19", "batch", "create", "res.partner", f"@{payload}",
                        "--batch-size", "2", "--checkpoint", str(ckpt),
                    ],
                    client=client1,
                )
            self.assertEqual(len(ckpt.read_text().splitlines()), 1)

            client2 = MagicMock()
            seq = iter([200, 201, 202])
            client2.create_batch.side_effect = lambda m, chunk, context=None: [next(seq) for _ in chunk]
            client2, out, _ = self.run_batch(
                config(),
                [
                    "upgrade-19", "batch", "create", "res.partner", f"@{payload}",
                    "--batch-size", "2", "--checkpoint", str(ckpt),
                ],
                client=client2,
            )
            self.assertEqual(client2.create_batch.call_count, 2)
            self.assertEqual(out["result"]["resumed"], 2)
            self.assertEqual(out["result"]["created"], 3)
            self.assertEqual(out["result"]["ids"], [100, 101, 200, 201, 202])

            with self.assertRaisesRegex(CLI.TargetError, "belongs to 'res.partner' for model"):
                self.run_batch(
                    config(),
                    [
                        "upgrade-19", "batch", "create", "account.move", f"@{payload}",
                        "--batch-size", "2", "--checkpoint", str(ckpt),
                    ],
                )

    def test_batch_exec_enforces_exec_aliases_and_chunks(self):
        value = scoped()
        value["tags"]["production"]["models"]["helpdesk.ticket"]["exec"] = "allow"
        value["tags"]["production"]["models"]["helpdesk.ticket"]["methods"]["unlink"] = "allow"
        client = MagicMock()
        client, out, _ = self.run_batch(
            value,
            ["production", "batch", "exec", "helpdesk.ticket", "unlink", "[1, 2, 3]", "--batch-size", "2"],
            client=client,
        )
        client.call.assert_not_called()
        self.assertEqual(out["policy"], "ask")
        self.assertIn("via exec unlink", out["rule"])

        client2 = MagicMock()
        client2.call.return_value = True
        client2, out2, lines = self.run_batch(
            config(),
            ["upgrade-19", "batch", "exec", "account.move", "action_post", "[1, 2, 3, 4, 5]", "--batch-size", "2", "--confirm"],
            client=client2,
        )
        self.assertEqual(client2.call.call_count, 3)
        self.assertEqual(out2["result"]["processed"], 5)
        self.assertEqual(len(lines), 3)

    def test_batch_unlink_and_write_chunk_ids(self):
        client = MagicMock()
        client.unlink.return_value = True
        client, out, lines = self.run_batch(
            config(),
            ["upgrade-19", "batch", "unlink", "res.partner", "[1, 2, 3]", "--batch-size", "2", "--confirm"],
            client=client,
        )
        self.assertEqual(client.unlink.call_count, 2)
        self.assertEqual(out["result"]["processed"], 3)
        self.assertEqual(len(lines), 2)

        client2 = MagicMock()
        client2.write.return_value = True
        client2, out2, lines2 = self.run_batch(
            config(),
            ["upgrade-19", "batch", "write", "res.partner", "[1, 2, 3]", '{"active": false}', "--batch-size", "2"],
            client=client2,
        )
        self.assertEqual(client2.write.call_count, 2)
        self.assertEqual(out2["result"]["processed"], 3)
        self.assertEqual(len(lines2), 2)

if __name__ == "__main__":
    unittest.main()
