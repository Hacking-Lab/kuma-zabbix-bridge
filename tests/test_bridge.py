import configparser
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

APP = Path(__file__).resolve().parents[1] / "root" / "opt" / "app"
sys.path.insert(0, str(APP))

import app
import bridge
import discovery
import landing
import reconciliation
import status_pages


def config():
    settings = configparser.ConfigParser(interpolation=None)
    settings.read(APP / "config.example.ini")
    settings["kuma"].update(username="operator", password="synthetic%password", sync_token="diag")
    settings["status_page"]["protected_deployment"] = "true"
    return settings


def trigger(command="sshd not running", host="Host Alpha", triggerid="19", **kwargs):
    return dict(triggerid=triggerid, description=command, priority="4", lastchange="0",
                status="0", state="0", value="0",
                hosts=[dict(hostid=triggerid, host=host.replace(" ", "_"), name=host)]) | kwargs


def rpc_for(rows):
    def rpc(params):
        if params.get("countOutput"):
            return str(len(rows))
        ids = params.get("triggerids")
        return [row for row in rows if ids is None or row["triggerid"] in ids]
    return rpc


class DiscoveryTests(unittest.TestCase):
    def test_filters_spaces_and_deterministic_multihost(self):
        row = trigger()
        row["hosts"].insert(0, dict(hostid="20", host="alternate", name="Alternate"))
        rows = [row, trigger(host="test server", triggerid="2"),
                trigger(command="Unrelated", triggerid="3"),
                trigger(command="litellm network not running", triggerid="4", value="1")]
        with patch.object(discovery.Inventory, "rpc", side_effect=rpc_for(rows)):
            services = discovery.Inventory(config()).services(reconcile=True)
        self.assertEqual(len(services), 2)
        self.assertEqual(services[0]["ambiguous_hosts"], ["19", "20"])
        self.assertTrue(services[0]["url"].endswith("/Host%20Alpha/sshd-not-running"))

    def test_partial_empty_duplicate_and_collision(self):
        for rows, count in [([trigger()], "2"), ([], "0"), ([trigger(), trigger()], "2"),
                            ([trigger(), trigger(command="sshd  not running", triggerid="20")], "2")]:
            with self.subTest(rows=rows, count=count):
                with patch.object(discovery.Inventory, "rpc", side_effect=[rows, count]):
                    with self.assertRaises(bridge.BridgeError):
                        discovery.Inventory(config()).services(reconcile=True)

    def test_problem_only_blocked(self):
        settings = config()
        settings["monitoring"]["only_problem_triggers"] = "true"
        with self.assertRaisesRegex(bridge.BridgeError, "only_problem_triggers"):
            discovery.Inventory(settings).services(reconcile=True)

    def test_tls_bundle_and_rpc_validation(self):
        settings = config()
        with tempfile.NamedTemporaryFile() as ca:
            settings["zabbix"]["ca_bundle"] = ca.name
            settings["zabbix"]["token"] = "fixture"
            inventory = discovery.Inventory(settings)
            with patch.object(discovery.requests, "post") as post:
                post.return_value.status_code = 200
                post.return_value.json.return_value = dict(jsonrpc="2.0", id=1, result=[])
                self.assertEqual(inventory.rpc({}), [])
                self.assertEqual(post.call_args.kwargs["verify"], ca.name)
                self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer fixture")
                post.return_value.json.return_value = dict(jsonrpc="2.0", id=1, error={})
                with self.assertRaises(bridge.BridgeError):
                    inventory.rpc({})
        with self.assertRaisesRegex(bridge.BridgeError, "bundle"):
            inventory.rpc({})

    def test_live_health_recovery_and_fail_closed(self):
        client = app.create_app(config()).test_client()
        path = "/check/Host%20Alpha/sshd-not-running"
        responses = [[trigger()], [trigger()], [trigger(value="1")], [trigger()],
                     [trigger(state="1")], [trigger(status="1")], [trigger(value="2")],
                     [], bridge.BridgeError("Zabbix API failed")]
        with patch.object(discovery.Inventory, "rpc", side_effect=responses) as rpc:
            self.assertEqual([client.get(path).status_code for _ in range(8)],
                             [200, 503, 200, 503, 503, 503, 503, 503])
            self.assertEqual(client.get("/check/missing/no-match").status_code, 404)
        self.assertNotIn("triggerids", rpc.call_args_list[0].args[0])
        self.assertTrue(all(call.args[0]["triggerids"] == ["19"] for call in rpc.call_args_list[1:]))

    def test_diagnostics_and_retired_http_sync(self):
        client = app.create_app(config()).test_client()
        self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(client.get("/services?token=diag").status_code, 401)
        self.assertEqual(client.get("/cache", headers={"Authorization": "Bearer diag"}).status_code, 200)
        self.assertEqual(client.post("/sync-kuma?token=diag&apply=true").status_code, 410)
        with patch.object(discovery.Inventory, "rpc", return_value=[trigger()]):
            response = client.get("/debug/triggers?failed_only=true",
                                  headers={"Authorization": "Bearer diag"})
        self.assertEqual(response.json, [])


class KumaTests(unittest.TestCase):
    def setUp(self):
        self.settings = config()
        self.api = Mock()
        self.api.get_status_pages.return_value = []
        self.api.add_status_page.return_value = {"ok": True}
        self.api.get_monitors.return_value = []
        self.api._build_monitor_data.side_effect = lambda **data: data
        self.api._call.return_value = {"monitorID": 42}
        self.api.delete_monitor.return_value = {}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.rows = [trigger()]

        @contextmanager
        def client(_):
            yield self.api

        for patcher in (
            patch.object(bridge, "APP_DIR", self.directory),
            patch.object(status_pages, "APP_DIR", self.directory),
            patch.object(landing, "APP_DIR", self.directory),
            patch.object(discovery.Inventory, "rpc", side_effect=rpc_for(self.rows)),
            patch.object(reconciliation, "kuma_client", client),
            patch.object(status_pages, "kuma_client", client),
            patch.object(landing, "kuma_client", client),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def monitor(self, host="Host Alpha", service="sshd-not-running", monitor_id=1, managed=False):
        url = discovery.monitor_url(self.settings["flask"]["base_url"], host, service)
        name = f"{host} / {service}"
        return dict(id=monitor_id, name=name, url=url, type="http",
                    description=reconciliation.marker(name, url) if managed else "Manual")

    def test_preview_apply_and_conditions(self):
        preview = reconciliation.reconcile(self.settings)
        self.assertEqual(preview["created"][0]["result"], "DRY_RUN")
        self.api._call.assert_not_called()
        result = reconciliation.reconcile(self.settings, apply=True)
        self.assertEqual(result["created_count"], 1)
        event, data = self.api._call.call_args.args
        self.assertEqual(event, "add")
        self.assertEqual(data["conditions"], [])
        self.assertEqual((data["interval"], data["retryInterval"], data["maxretries"]), (300, 60, 3))
        self.assertEqual(data["accepted_statuscodes"], ["200-299"])

    def test_literal_space_url_and_same_name_conflict(self):
        monitor = self.monitor()
        monitor["url"] = monitor["url"].replace("%20", " ")
        self.api.get_monitors.return_value = [monitor]
        self.assertEqual(reconciliation.reconcile(self.settings, apply=True)["existing_count"], 1)
        monitor["url"] += "?unexpected=yes"
        self.assertEqual(reconciliation.reconcile(self.settings, apply=True)["failed_count"], 1)
        self.api._call.assert_not_called()

    def test_duplicate_monitor_name_or_id(self):
        for second in (self.monitor(monitor_id=2), self.monitor(host="Other")):
            with self.subTest(second=second):
                self.api.get_monitors.return_value = [self.monitor(), second]
                self.assertEqual(reconciliation.reconcile(self.settings, apply=True)["status"], "NOK")
        self.api._call.assert_not_called()

    def test_explicit_deletion_excludes_manual_and_checks_limits(self):
        manual = self.monitor(host="Manual", monitor_id=2)
        stale = self.monitor(host="Old", monitor_id=3, managed=True)
        self.api.get_monitors.return_value = [self.monitor(), manual, stale]
        self.assertEqual(reconciliation.reconcile(self.settings)["would_delete_count"], 1)
        self.assertEqual(reconciliation.reconcile(self.settings, delete=True)["status"], "NOK")
        self.api.delete_monitor.assert_not_called()
        self.api.get_monitors.return_value.append(self.monitor(host="Older", monitor_id=4, managed=True))
        self.assertEqual(reconciliation.reconcile(self.settings, apply=True, delete=True)["status"], "NOK")
        self.api.delete_monitor.assert_not_called()
        self.api.get_monitors.return_value.pop()
        self.assertEqual(reconciliation.reconcile(self.settings, apply=True, delete=True)["deleted_count"], 1)
        self.api.delete_monitor.assert_called_once_with(3)

    def test_status_page_assignment_blocks_deletion(self):
        stale = self.monitor(host="Old", monitor_id=3, managed=True)
        self.api.get_monitors.return_value = [self.monitor(), stale]
        self.api.get_status_pages.return_value = [{"slug": "health"}]
        page = {"publicGroupList": [{"name": "Existing", "monitorList": [{"id": 3}]}]}
        with patch.object(status_pages, "public_page", return_value=page):
            result = reconciliation.reconcile(self.settings, apply=True, delete=True)
        self.assertIn("status-page assignment", result["failed"][0]["error"])
        self.api.delete_monitor.assert_not_called()

    def test_failed_add_blocks_deletion(self):
        self.api._call.return_value = {"ok": False}
        self.api.get_monitors.return_value = [self.monitor(host="Old", monitor_id=3, managed=True)]
        self.assertEqual(reconciliation.reconcile(self.settings, apply=True, delete=True)["status"], "NOK")
        self.api.delete_monitor.assert_not_called()

    def test_failed_login(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.login.return_value = {"ok": False}
        with patch.object(bridge, "UptimeKumaApi", return_value=client):
            with self.assertRaisesRegex(bridge.BridgeError, "login"):
                with bridge.kuma_client(self.settings):
                    self.fail("Unauthenticated client was yielded")

    def test_page_preview_without_monitors_and_slug_guard(self):
        preview = status_pages.reconcile_page(self.settings)
        self.assertEqual(preview, dict(groups=1, assignments=1, missing_monitors=1, action="preview-create"))
        plan = status_pages.reconcile_page(self.settings, include_plan=True)["planned_groups"]
        self.assertEqual(plan[0]["monitorList"][0]["name"], "sshd-not-running")
        self.assertIsNone(plan[0]["monitorList"][0]["id"])
        self.api.add_status_page.assert_not_called()
        self.api._call.assert_not_called()
        self.settings["status_page"]["slug"] = "health"
        with self.assertRaisesRegex(bridge.BridgeError, "Only zabbix-infrastructure"):
            status_pages.reconcile_page(self.settings, apply=True)

    def page_fixture(self, exists=False, change_readback=False):
        slug = bridge.PAGE_SLUG
        current = dict(slug=slug, title="Old", icon="/upload/custom.png", id=12,
                       domainNameList=[], published=True, theme="dark")
        old = [dict(id=7, name="Host Alpha", monitorList=[])] if exists else []
        state = {"config": current, "publicGroupList": old}
        self.api.get_status_pages.return_value = [{"slug": slug}] if exists else []
        self.api.get_monitors.return_value = [self.monitor()]

        def call(event, data):
            if event == "getStatusPage":
                return {"config": state["config"]}
            _, page, icon, groups = data
            self.assertEqual(icon, "/upload/custom.png")
            self.assertEqual(page["theme"], "dark")
            groups[0].setdefault("id", 9)
            state.update(config=dict(page), publicGroupList=groups)
            if change_readback:
                state["config"]["published"] = False
            return {"publicGroupList": groups}

        self.api._call.side_effect = call
        return state, patch.object(status_pages, "public_page", return_value=state)

    def test_page_create_update_backup_and_idempotence(self):
        state, public = self.page_fixture()
        with public:
            self.assertEqual(status_pages.reconcile_page(self.settings, apply=True)["action"], "created")
        self.api.add_status_page.assert_called_once()
        state, public = self.page_fixture(exists=True)
        with public:
            result = status_pages.reconcile_page(self.settings, apply=True)
            self.assertEqual(result["action"], "updated")
            self.assertEqual(status_pages.reconcile_page(self.settings, apply=True)["action"], "unchanged")
        self.assertEqual(state["publicGroupList"][0]["id"], 7)
        path = self.directory / "backups" / result["backup"]
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(path.read_text())["socket_config"]["title"], "Old")

    def test_page_backup_failure_and_bad_persisted_config(self):
        _, public = self.page_fixture(exists=True)
        with public, patch.object(status_pages, "backup", side_effect=OSError):
            with self.assertRaisesRegex(bridge.BridgeError, "backup"):
                status_pages.reconcile_page(self.settings, apply=True)
        self.assertEqual([call.args[0] for call in self.api._call.call_args_list], ["getStatusPage"])
        _, public = self.page_fixture(exists=True, change_readback=True)
        with public, self.assertRaisesRegex(bridge.BridgeError, "Persisted"):
            status_pages.reconcile_page(self.settings, apply=True)

    def test_duplicate_assignments_and_wrong_readback(self):
        groups = [{"name": "a", "monitorList": [{"id": 1}, {"id": 1}]}]
        with self.assertRaisesRegex(bridge.BridgeError, "duplicate"):
            status_pages.group_signature(groups)
        _, public = self.page_fixture()
        with public as read:
            read.return_value = {"publicGroupList": [{"id": 9, "name": "Host Alpha",
                                                     "monitorList": [{"id": 99, "sendUrl": False}]}]}
            with self.assertRaisesRegex(bridge.BridgeError, "assignments"):
                status_pages.reconcile_page(self.settings, apply=True)

    def test_landing_modes_and_atomic_failure(self):
        slugs = ["health", bridge.PAGE_SLUG, "hidden"]
        self.api.get_status_pages.return_value = [{"slug": slug} for slug in slugs]
        self.api._call.side_effect = lambda _, slug: dict(
            config=dict(slug=slug, title=slug.title(), published=slug != "hidden"),
        )
        self.assertEqual(landing.refresh(self.settings), 1)
        path = self.directory / "data" / "status_pages.json"
        original = path.read_text()
        health = json.loads(original)["pages"][0]
        self.assertEqual(health["url"], "https://kuma.example.com/status/health")
        self.assertEqual(health["kuma_url"], "https://kuma.example.com")
        self.settings["landing"]["include_infrastructure"] = "true"
        with patch.object(landing.os, "replace", side_effect=OSError):
            with self.assertRaises(OSError):
                landing.refresh(self.settings)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(landing.refresh(self.settings), 2)

    def test_mutation_lock_across_processes(self):
        code = (
            "from pathlib import Path; import bridge,sys; bridge.APP_DIR = Path(sys.argv[1]); "
            "lock = bridge.lock('mutation'); lock.__enter__(); lock.__exit__(None, None, None)"
        )
        env = dict(os.environ, PYTHONPATH=str(APP))
        cmd = [sys.executable, "-c", code, str(self.directory)]
        with bridge.lock("mutation") as fd:
            blocked = subprocess.run(cmd, env=env, capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("holds the lock", blocked.stderr)
            env[bridge.MUTATION_LOCK_ENV] = str(fd)
            inherited = subprocess.run(cmd, env=env, pass_fds=(fd,), capture_output=True)
            self.assertEqual(inherited.returncode, 0, inherited.stderr)

    def test_daily_serialization_preview_and_failure(self):
        spec = importlib.util.spec_from_file_location("daily_sync", APP / "daily-sync.py")
        daily = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(daily)
        with patch.object(daily, "log"), patch.object(daily.subprocess, "run") as run:
            daily.run_daily(False)
            self.assertEqual([call.args[0][1] for call in run.call_args_list],
                             ["sync-kuma.py", "create_status_pages_by_host.py"])
            run.reset_mock()
            with bridge.lock("daily"), self.assertRaisesRegex(bridge.BridgeError, "holds the lock"):
                daily.run_daily(True)
            run.assert_not_called()
            run.side_effect = subprocess.TimeoutExpired("step", 1800)
            with self.assertRaisesRegex(bridge.BridgeError, "Failed sync-kuma"):
                daily.run_daily(True)
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
