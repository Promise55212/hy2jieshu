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
