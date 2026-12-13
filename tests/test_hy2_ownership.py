"""Native UDP ownership and shared TBF integration."""
import contextlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

MENU = runpy.run_path(str(Path(__file__).resolve().parents[1] / "hy2-menu.py"))
G = MENU["GUARD"]
OWNER = "a" * 32
OTHER = "b" * 32


class Ownership(unittest.TestCase):
    def test_mixed_cleanup(self):
        state = G["empty_state"]()
        for address, owner in [("192.0.2.1", "-"), ("192.0.2.2", OWNER), ("2001:db8::3", OTHER)]:
            state = G["mutate"](state, 40100, "ban", [address], owner)
        state = G["mutate"](state, 40100, "pause", [], OWNER)
        state = G["mutate"](state, 40100, "allow", ["192.0.2.4"], "-")
        version = G["version"](state)
        for op, addresses in (("allow", ["192.0.2.5"]), ("clear", []),
                              ("unban", ["192.0.2.2", "192.0.2.1"]), ("ban", ["192.0.2.1"])):
            with self.assertRaises(G["GuardError"]):
                G["mutate"](state, 40100, op, addresses, OWNER)
            self.assertEqual(version, G["version"](state))
        fresh = G["mutate"](state, 40100, "forget", [], OWNER)
        self.assertEqual(fresh["paused"], [])
        self.assertEqual(fresh["allowed"], {"40100": ["192.0.2.4/32"]})
        self.assertEqual(fresh["bans"], {"40100": ["192.0.2.1/32", "2001:db8::3/128"]})
        self.assertEqual(fresh["owners"], {"ban:40100:2001:db8::3/128": OTHER})

    def test_bad_tag_never_independent(self):
        label = MENU["VIEWS"]["guard_label"]
        for bad in ("", "-", None, 0, "a" * 31):
            state = dict(G["empty_state"](), paused=[40100], owners={"pause:40100": bad})
            with self.assertRaises(G["GuardError"]):
                G["canonical"](state)
            self.assertEqual(label(state, {"hy2-guard-pause:40100"}, "40100", "pause"), "归属异常")

    def test_restore_rejects_conflict(self):
        state = G["mutate"](G["empty_state"](), 40100, "pause", [], OWNER)
        row = {"chain": "input", "comment": "hy2-guard-pause:40100",
               "expr": [{"match": {"left": {"payload": {"protocol": "udp", "field": "dport"}},
                                   "right": 40100}}]}
        live = subprocess.CompletedProcess([], 0, json.dumps({"nftables": [{"rule": row}]}))
        with patch.dict(G["restore"].__globals__, table_exists=lambda: True, load=lambda: state,
                        apply=lambda data: self.fail("overwrote conflicting rule")), \
                patch.object(subprocess, "run", return_value=live), self.assertRaises(G["GuardError"]):
            G["restore"]()

    def test_recover_subset_but_reject_changed_or_duplicate_rules(self):
        state = G["mutate"](G["empty_state"](), 40100, "ban", ["192.0.2.1"], OWNER)
        state = G["mutate"](state, 40100, "pause", [], "-")
        address = {"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "saddr"}},
                             "right": "192.0.2.1"}}
        row = {"chain": "pre", "comment": G["stamped"](state, "ban:40100:192.0.2.1/32"),
               "expr": [address, {"match": {"op": "==", "right": 40100,
                        "left": {"payload": {"protocol": "udp", "field": "dport"}}}},
                        {"counter": {"bytes": 500}}, {"drop": None}]}

        def check(*rows, recovery=True):
            data = json.dumps({"nftables": [{"rule": r} for r in rows]})
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, data)):
                return G["verify_live"](state, recovery=recovery)

        self.assertFalse(check())
        self.assertFalse(check(row))
        with self.assertRaises(G["GuardError"]):
            check(row, recovery=False)
        with self.assertRaises(G["GuardError"]):
            check(row, row)
        with self.assertRaises(G["GuardError"]):
            check(dict(row, expr=row["expr"][:-1] + [{"accept": None}]))
        address["match"]["right"] = "192.0.2.99"
        with self.assertRaises(G["GuardError"]):
            check(row)

    def test_equivalent_source_formats(self):
        parse = G["source_networks"]
        want = parse("192.0.2.0/31")
        self.assertEqual(want, parse({"set": ["192.0.2.1", "192.0.2.0"]}))
        self.assertEqual(want, parse({"range": ["192.0.2.0", "192.0.2.1"]}))
        self.assertEqual(want, parse({"prefix": {"addr": "192.0.2.0", "len": 31}}))

    def test_restore_never_writes_on_failed_inventory_or_broken_state(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            with patch.dict(G["restore"].__globals__, STATE=path,
                            apply=lambda _: self.fail("unexpected write")), \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
                path.write_text("{")
                with self.assertRaises(G["GuardError"]):
                    G["restore"]()
                run.assert_not_called()
                path.write_text(json.dumps(G["empty_state"]()))
                with self.assertRaises(G["GuardError"]):
                    G["restore"]()

    def test_global_ipv6_unban_after_expiry(self):
        state = G["mutate"](G["empty_state"](), 40100, "ban", ["2001:db8::1"], "-")
        action = MENU["firewall_action"]
        api = SimpleNamespace(Failure=RuntimeError)
        calls = []
        with patch.dict(MENU["HELPER"], snapshot=lambda *_: ({}, None, "")), \
                patch.dict(G, load=lambda: state), \
                patch.dict(action.__globals__, node_rows=lambda _: [], field=lambda *_: "2001:db8::1",
                           confirm=lambda _: True, dispatch=lambda *args: calls.append(args)):
            action(api, "black-del", "移出", "40100", None)
            self.assertEqual(calls[0][3]["HY2_GUARD_OWNER"], "-")
            self.assertEqual(calls[0][-1], ["2001:db8::1/128"])
            with patch.dict(G, load=G["empty_state"]), self.assertRaises(RuntimeError):
                action(api, "black-add", "加入", "40100", None)
            self.assertEqual(len(calls), 1)

    def test_main_and_temp_scopes(self):
        node = dict(kind="hy2", main=True, instance=OWNER, label="HY2")
        api = SimpleNamespace(Failure=RuntimeError)
        scope = MENU["scope"]
        with patch.dict(MENU["HELPER"], snapshot=lambda *_: ({}, None, ""), principal=lambda _: (OTHER, "主节点", False)), \
                patch.dict(G, load=G["empty_state"]):
            self.assertEqual(scope(api, "40100", "pause", node, True)[0]["HY2_GUARD_OWNER"], "-")
            node["main"] = False
            self.assertEqual(scope(api, "40100", "pause", node, True)[0]["HY2_GUARD_OWNER"], OWNER)
            with patch.dict(scope.__globals__, field=lambda *_: "2"):
                self.assertEqual(scope(api, "40100", "pause", node, False)[0]["HY2_GUARD_OWNER"], "-")
            with patch.dict(G, load=lambda: dict(G["empty_state"](), paused=[40100])):
                with self.assertRaises(RuntimeError):
                    scope(api, "40100", "pause", node, True)
                self.assertEqual(scope(api, "40100", "pause", node, False)[0]["HY2_GUARD_OWNER"], "-")

    def test_first_policy_failure_restores_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "main.env"
            before = b"MAIN_PORT=40100\nINSTALL_EPOCH=1700000000\nMAIN_PASSWORD=test\n"
            path.write_bytes(before)
            meta = MENU["DATA"]["fields"](path)
            node = dict(port="40100", main=True, meta=meta, path=path, instance=MENU["DATA"]["identity"](meta))

            def fail(*args, **kw):
                self.assertIn(kw["env"]["JIESHU_RULE_OWNER"], path.read_text())
                raise RuntimeError("rejected")

            api = SimpleNamespace(Failure=RuntimeError, atomic=Path.write_bytes, run=fail)
            policy = MENU["node_policy"]
            with patch.dict(policy.__globals__, node_lock=contextlib.nullcontext), \
                    patch.dict(MENU["HELPER"], locked=contextlib.nullcontext, read_policies=lambda: {},
                               identity_at=lambda *a, **kw: "-"), self.assertRaisesRegex(RuntimeError, "rejected"):
                policy(api, node, "up", "40100", "10")
            self.assertEqual(before, path.read_bytes())
            self.assertNotIn("PORTBW_OWNER", meta)

    def test_duplicate_owner(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "temp.env"
            path.write_text(f"PORTBW_OWNER=\nPORTBW_OWNER={OWNER}\n")
            with self.assertRaises(ValueError):
                MENU["DATA"]["fields"](path)
