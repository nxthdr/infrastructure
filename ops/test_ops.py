"""Unit tests: `make test-ops`. No network, no secrets."""

import copy
import re
import unittest

import deploy
import state
import verify

HOSTS = {"vltaaa01": {"group": "vlt", "target": "u@h", "probing": True},
         "coreams01": {"group": "core", "target": "u@c", "probing": False}}


def container(**kwargs):
    return {"id": "1", "image": "sha256:a", "status": "running", "restarts": 0,
            "started": "", "health": ""} | kwargs


def healthy():
    session = {"up": 1, "exported": 2, "imported": 250000}
    host = {"bird": True, "bird_exporter": True}
    return {
        "taken_at": 0,
        "hosts": {
            "vltaaa01": host | {"containers": {"saimiris": container()},
                                "sessions": {"VultrUplink/v6": dict(session)}},
            "coreams01": host | {"containers": {"grafana": container()},
                                 "sessions": {"IXP/v6": dict(session, exported=265000)}, "alerts": []},
        },
        "sites": dict(verify.SITES),
        "pipelines": {"bmp": 10, "flows": 10, "saimiris": {"vltaaa01": 5}},
    }


def alert(name, severity="critical"):
    return {"labels": {"alertname": name, "severity": severity}, "status": {}}


class Evaluate(unittest.TestCase):
    def failures(self, change, baseline=True):
        state = healthy()
        change(state)
        return verify.evaluate(copy.deepcopy(state), HOSTS, healthy() if baseline else None)[0]

    def test_healthy(self):
        self.assertEqual(self.failures(lambda s: None), [])
        self.assertEqual(self.failures(lambda s: None, baseline=False), [])

    def test_probing_prefixes_withdrawn(self):  # incident 2026-09-02
        def change(s):
            s["hosts"]["vltaaa01"]["sessions"]["VultrUplink/v6"]["exported"] = 0
        self.assertTrue(any("announces no probing" in f for f in self.failures(change, False)))
        self.assertTrue(any("exports 0" in f for f in self.failures(change)))

    def test_one_lost_announcement_matters_but_table_churn_does_not(self):
        self.assertTrue(verify.lost_prefixes(2, 1))
        self.assertFalse(verify.lost_prefixes(265000, 260000))
        self.assertTrue(verify.lost_prefixes(265000, 100000))

    def test_containers(self):
        def set_container(**kwargs):
            return lambda s: s["hosts"]["coreams01"]["containers"].update(grafana=container(**kwargs))
        self.assertTrue(self.failures(set_container(status="restarting")))
        self.assertTrue(self.failures(set_container(id="2", restarts=1)))
        self.assertFalse(self.failures(set_container(id="2")))
        self.assertTrue(self.failures(lambda s: s["hosts"]["coreams01"]["containers"].clear()))

    def test_short_lived_containers_are_ignored(self):
        state = '{"Status": "running", "StartedAt": ""}'
        lines = [f"/bird|1|sha256:a|0|false|{state}", f"/awesome_murdock|2|sha256:b|0|true|{state}"]
        self.assertEqual(list(verify.parse_containers(lines)), ["bird"])

    def test_alerts(self):
        def add(*alerts):
            return lambda s: s["hosts"]["coreams01"].update(alerts=list(alerts))
        self.assertTrue(self.failures(add(alert("X", "warning"))))
        self.assertFalse(self.failures(add(alert("X", "warning")), baseline=False))
        silenced = alert("X") | {"status": {"silencedBy": ["id"]}}
        self.assertFalse(self.failures(add(silenced)))
        self.assertTrue(self.failures(lambda s: s["hosts"]["coreams01"].update(alerts=None)))

    def test_unreachable_host_and_silent_pipeline(self):
        self.assertTrue(self.failures(lambda s: s["hosts"].update(vltaaa01={"error": "x"})))
        self.assertTrue(self.failures(lambda s: s["pipelines"].update(bmp=0)))
        self.assertTrue(self.failures(lambda s: s["pipelines"].update(saimiris={})))

    def test_existing_problem_does_not_fail_a_comparison(self):
        state = healthy()
        state["sites"]["https://nxthdr.dev/"] = 500
        fail, warn = verify.evaluate(state, HOSTS, copy.deepcopy(state))
        self.assertEqual(fail, [])
        self.assertTrue(any("already the case" in w for w in warn))


class Deploy(unittest.TestCase):
    def change(self, address, actions, before=None, after=None):
        kind = address.split(".")[-2]
        return {"resource_changes": [{
            "address": address, "type": kind, "mode": "managed",
            "change": {"actions": actions, "before": before, "after": after}}]}

    def test_out_of_scope_changes_are_refused(self):
        for address, actions in (
            ("vultr_instance.vlt_server", ["update"]), ("docker_network.dmz", ["delete", "create"]),
            ("docker_container.loki", ["update"]), ("docker_container.grafana", ["delete"]),
        ):
            with self.assertRaises(deploy.DeployError):
                deploy.summarize_changes(self.change(address, actions), "", "grafana")

    def test_values_are_never_shown(self):
        plan = self.change("docker_container.grafana", ["delete", "create"],
                           {"env": ["P=old-secret"]}, {"env": ["P=new-secret"]})
        lines, replaced = deploy.summarize_changes(plan, "", "grafana")
        self.assertTrue(replaced)
        self.assertIn("env", lines[0])
        self.assertNotIn("secret", lines[0])

    def test_rsync_output(self):
        output = ">fc...... a/x.yml\n<f+++++++ new\n.f..t.... same\ncd+++++++ dir/\n"
        self.assertEqual(deploy.parse_rsync(output, "loki"),
                         ["/home/nxthdr/loki/a/x.yml", "/home/nxthdr/loki/new"])

    def test_every_real_container_is_found(self):
        core = deploy.find_containers(deploy.BASE_DIR / "terraform/coreams01.tf")
        self.assertEqual(core["proxy-ipv4"], "proxy_ipv4")
        self.assertIn("saimiris_gateway", core)
        ixp = deploy.find_containers(deploy.BASE_DIR / "terraform/modules/ixp/main.tf")
        self.assertEqual({"alloy", "bird", "tailscale"} - ixp.keys(), set())

    def test_host_must_be_chosen(self):
        hosts = verify.load_hosts()
        with self.assertRaises(deploy.DeployError):
            deploy.find_targets("alloy", "", hosts)
        self.assertEqual(deploy.find_targets("alloy", "ixpcdg01", hosts),
                         [("ixpcdg01", "module.ixp_ixpcdg01.", "alloy")])
        self.assertEqual(len(deploy.find_targets("alloy", "all", hosts)), len(hosts))
        self.assertEqual(deploy.find_targets("grafana", "", hosts), [("coreams01", "", "grafana")])


class Proxies(unittest.TestCase):
    def test_every_site_is_served_over_ipv4(self):
        def sites(path):
            text = (verify.BASE_DIR / "templates/config/core/coreams01" / path).read_text()
            return set(re.findall(r"^([\w.-]+\.\w+) \{", text, re.M))
        ipv6 = sites("proxy/config/Caddyfile.j2")
        self.assertIn("nxthdr.dev", ipv6)
        self.assertEqual(ipv6 - sites("proxy-ipv4/config/Caddyfile"), set())


class State(unittest.TestCase):
    def test_names_and_retention(self):
        names = [state.backup_name(b'{"serial": 7}', now=t) for t in range(0, 40 * 86400, 86400)]
        self.assertTrue(all(state.NAME.match(n) for n in names))
        self.assertEqual(state.outdated(names), names[:10])
        self.assertEqual(state.outdated(names[:5]), [])

    def test_only_backup_names_are_read(self):
        with self.assertRaises(state.StateError):
            state.read_backup("coreams01", "x; reboot")

    def test_backup_hosts_exist(self):
        self.assertEqual(set(state.BACKUP_HOSTS) - verify.load_hosts().keys(), set())


if __name__ == "__main__":
    unittest.main()
