#!/usr/bin/env python3
"""Persist pause, allowlist and blocklist rules for HY2 UDP listeners.

This never edits HY2 quota/IP-limit tables or the WireGuard routing policy.
All nft updates use a single atomic batch, with separate owned chains.
"""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

TABLE = "hy2_manual_guard"
ROOT = Path("/var/lib/hy2/manual-guard")
STATE = ROOT / "state.json"
LOCK = Path("/run/lock/hy2-manual-guard.lock")
DEST = Path("/usr/local/sbin/hy2-guard")
UNIT = Path("/etc/systemd/system/hy2-manual-guard.service")
TEMP_STATE = Path("/var/lib/hy2/temp")
MAIN_META = Path("/var/lib/hy2/main/main.env")


class GuardError(Exception):
    pass


def run(args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def require_root():
    if os.geteuid() != 0:
        raise GuardError("需要 root 权限")


def port_number(value):
    if not re.fullmatch(r"[0-9]{1,5}", str(value)):
        raise GuardError("端口必须为 1..65535 的十进制数")
    n = int(value)
    if not 1 <= n <= 65535:
        raise GuardError("端口超出范围")
    return n


def network(value):
    try:
        return str(ipaddress.ip_network(value, strict=True))
    except ValueError as exc:
        raise GuardError(f"非法 IP 或 CIDR，网段必须使用规范网络地址：{value}") from exc


def canonical(data):
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise GuardError("无效的防火墙元数据版本")
    paused = data.get("paused")
    bans = data.get("bans")
    allowed = data.get("allowed", {})
    if not isinstance(paused, list) or not isinstance(bans, dict) or not isinstance(allowed, dict):
        raise GuardError("防火墙元数据字段异常")
    if any(not isinstance(rows, list) or not rows or any(not isinstance(a, str) for a in rows)
           for rows in allowed.values()):
        raise GuardError("白名单字段异常")
    pset = set()
    for p in paused:
        if not isinstance(p, int) or isinstance(p, bool):
            raise GuardError("暂停端口格式异常")
        pset.add(port_number(p))
    found = {}
    for port, addresses in bans.items():
        p = port_number(port)
        if not isinstance(addresses, list):
            raise GuardError("黑名单字段异常")
        found[str(p)] = sorted({network(a) for a in addresses},
                               key=lambda x: (ipaddress.ip_network(x).version, x))
    result = {"schema": 1, "paused": sorted(pset),
            "bans": dict(sorted(found.items(), key=lambda kv: int(kv[0]))),
            "allowed": {str(port_number(port)): sorted({network(value) for value in addresses})
                        for port, addresses in allowed.items() if addresses}}


    owners = data.get("owners", {})
    if not isinstance(owners, dict) or not owners.keys() <= rule_keys(result) or any(
            not isinstance(v, str) or not re.fullmatch("[0-9a-f]{32}", v) for v in owners.values()):
        raise GuardError("防火墙归属标记异常")
    if owners:
        result["owners"] = dict(owners)
    return result


def rule_keys(state):
    keys = {f"pause:{p}" for p in state["paused"]}
    keys.update(f"allow:{p}" for p in state.get("allowed", {}))
    keys.update(f"ban:{p}:{addr}" for p, rows in state["bans"].items() for addr in rows)
    return keys


def version(state):
    return hashlib.sha256(json.dumps(canonical(state), sort_keys=True).encode()).hexdigest()


def instance(port):
    matches = []
    for path in (MAIN_META, *TEMP_STATE.glob("hy2-temp-*.env")):
        if get_meta(path, "MAIN_PORT" if path == MAIN_META else "PORT") != str(port):
            continue
        fields = ("TAG", "CREATE_EPOCH", "INSTALL_EPOCH", "PORT", "MAIN_PORT", "PASSWORD", "MAIN_PASSWORD")
        values = [get_meta(path, key) for key in fields]
        if path != MAIN_META and (values[0] != path.stem or not values[1].isdigit() or not values[5]):
            raise GuardError("节点实例字段异常")
        matches.append(hashlib.sha256("\0".join(values).encode()).hexdigest()[:32])
    if len(matches) != 1:
        raise GuardError("无法唯一确认 HY2 实例")
    return matches[0]


def stamped(data, key, suffix=""):
    token = data.get("owners", {}).get(key)
    return "hy2-guard-" + key + suffix + (f" jieshu-node:{token}" if token else "")


def source_networks(value):
    # nft may print a singleton, a set, prefixes or coalesced adjacent ranges.
    items = value.get("set", [value]) if isinstance(value, dict) else [value]
    nets = []
    for item in items:
        if isinstance(item, dict) and "range" in item:
            first, last = map(ipaddress.ip_address, item["range"])
            nets.extend(ipaddress.summarize_address_range(first, last))
        else:
            if isinstance(item, dict):
                prefix = item["prefix"]
                item = (prefix["addr"], prefix["len"])
            nets.append(ipaddress.ip_network(item))
    return list(ipaddress.collapse_addresses(nets))


def recovery_matches(row, key, suffix, state):
    # Check only matches generated by nft_commands. Ignore counters and handles.
    matches = [e["match"] for e in row["expr"] if "match" in e]
    if not any("drop" in e for e in row["expr"]):
        return False
    kind, port, *rest = key.split(":", 2)
    sources = [m for m in matches if m["left"].get("payload", {}).get("field") == "saddr"]
    if kind == "pause":
        return not sources and any(m["left"] == {"meta": {"key": "iifname"}} and
                                   m["op"] == "!=" and m["right"] == "lo" for m in matches)
    if kind == "ban":
        expected = [ipaddress.ip_network(rest[0])]
        family = expected[0].version
    else:
        family = int(suffix[1:])
        nets = map(ipaddress.ip_network, state["allowed"][port])
        expected = list(ipaddress.collapse_addresses(n for n in nets if n.version == family))
    if not expected:
        return not sources and any(m["left"] == {"meta": {"key": "nfproto"}} and
                                   m["op"] == "==" and m["right"] in (f"ipv{family}", 2 if family == 4 else 10)
                                   for m in matches)
    return (len(sources) == 1 and sources[0]["op"] == ("==" if kind == "ban" else "!=")
            and sources[0]["left"]["payload"]["protocol"] == ("ip" if family == 4 else "ip6")
            and source_networks(sources[0]["right"]) == expected)


def verify_live(state, *, recovery=False):
    """Audit requires exact ownership. Only recovery may accept a verified subset."""
    output = subprocess.run(["nft", "-j", "list", "table", "inet", TABLE],
                            text=True, capture_output=True)
    if output.returncode:
        raise GuardError("无法读取 HY2 运行规则，禁止覆盖")
    try:
        entries = json.loads(output.stdout)["nftables"]
        if not isinstance(entries, list):
            raise ValueError
        rows = [x["rule"] for x in entries if "rule" in x]
        remaining = {("pre" if key.startswith("ban:") else "input", key.split(":")[1],
                      stamped(state, key, suffix)): (key, suffix) for key in rule_keys(state)
                     for suffix in ((":4", ":6") if key.startswith("allow:") else ("",))}
        for row in rows:
            match, = [e["match"] for e in row["expr"] if
                      e.get("match", {}).get("left", {}).get("payload") == {"protocol":"udp", "field":"dport"}]
            rule = remaining.pop((row["chain"], str(match["right"]), row["comment"]), None)
            if not rule:
                raise GuardError("HY2 运行与持久化归属不一致，禁止覆盖")
            if recovery and (match["op"] != "==" or not recovery_matches(row, *rule, state)):
                raise GuardError("HY2 运行规则内容冲突，禁止覆盖")
        if remaining and not recovery:
            raise GuardError("HY2 运行规则缺失")
        return not remaining
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise GuardError("HY2 运行规则结构异常") from error


def mutate(state, port, command, addresses, owner):
    p = str(port)
    owners = state.setdefault("owners", {})
    allowed = state.setdefault("allowed", {})
    bans = state["bans"]
    keys = {key for key in rule_keys(state) if key.split(":")[1] == p}
    if command == "forget":
        selected = {key for key in keys if owners.get(key) == owner}
    elif command == "clear":
        selected = {key for key in keys if key.startswith("ban:")}
    elif command in ("ban", "unban"):
        selected = {f"ban:{p}:{network(a)}" for a in addresses}
    else:
        selected = {("pause:" if command in ("pause", "resume") else "allow:") + p}
    if command == "ban" and selected & keys:
        raise GuardError("黑名单已存在，请核对原归属")
    if any(owners.get(k, "-") != owner for k in selected & keys):
        raise GuardError("规则归属不同，禁止跨归属操作")
    if command in ("resume", "unban", "unallow") and selected - keys:
        raise GuardError("目标规则不存在")
    for key in selected:
        if command in ("pause", "allow", "ban"):
            if owner != "-":
                owners[key] = owner
            if command == "pause":
                state["paused"].append(port)
            elif command == "allow":
                allowed[p] = [network(a) for a in addresses]
            else:
                bans.setdefault(p, []).append(key.split(":", 2)[2])
        else:
            owners.pop(key, None)
            if key.startswith("pause:"):
                state["paused"].remove(port)
            elif key.startswith("allow:"):
                allowed.pop(p)
            else:
                bans[p].remove(key.split(":", 2)[2])
                if not bans[p]:
                    del bans[p]
    return canonical(state)


def empty_state():
    return {"schema": 1, "paused": [], "bans": {}}


def load():
    if not STATE.exists():
        return empty_state()
    try:
        return canonical(json.loads(STATE.read_text(encoding="utf-8")))
    except (ValueError, TypeError, OSError) as exc:
        raise GuardError(f"拒绝加载损坏的状态文件 {STATE}: {exc}") from exc


def save(data):
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ROOT, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".guard-", dir=ROOT)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as h:
            json.dump(canonical(data), h, sort_keys=True, ensure_ascii=False, indent=2)
            h.write("\n")
            h.flush()
            os.fsync(h.fileno())
        os.replace(tmp, STATE)
        root_fd = os.open(ROOT, os.O_DIRECTORY)
        try:
            os.fsync(root_fd)
        finally:
            os.close(root_fd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def get_meta(path, key):
    if not path.is_file():
        return ""
    values = [line.split("=", 1)[1] for line in path.read_text(encoding="utf-8").splitlines()
              if line.startswith(key + "=")]
    if len(values) > 1:
        raise GuardError("节点字段重复")
    return values[0] if values else ""


def require_hy2_port(port):
    # Prevent accidental block of SSH or unrelated services on the VPS.
    if get_meta(MAIN_META, "MAIN_PORT") == str(port):
        return
    for path in TEMP_STATE.glob("hy2-temp-*.env"):
        if get_meta(path, "PORT") == str(port):
            return
    raise GuardError(f"端口 {port} 不属于受管理的 HY2 节点；禁止修改其他服务")


def table_exists():
    # Only a successful inventory can establish absence.
    result = subprocess.run(["nft", "-j", "list", "tables"], text=True, capture_output=True)
    if result.returncode:
        raise GuardError("无法读取 nft 表清单")
    try:
        entries = json.loads(result.stdout)["nftables"]
        if not isinstance(entries, list):
            raise ValueError
        return any(t["family"] == "inet" and t["name"] == TABLE
                   for item in entries if (t := item.get("table")))
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise GuardError("nft 表清单异常") from error


def nft_commands(data, exists):
    data = canonical(data)
    cmds = []
    if exists:
        # Atomic batch: there is no packet-processing gap between flush/add.
        cmds += [f"flush chain inet {TABLE} input",
                 f"flush chain inet {TABLE} pre"]
    else:
        cmds += [f"add table inet {TABLE}",
                 f"add chain inet {TABLE} input {{ type filter hook input priority -20; policy accept; }}",
                 f"add chain inet {TABLE} pre {{ type filter hook prerouting priority -150; policy accept; }}"]
    for port in data["paused"]:
        cmds.append(f'add rule inet {TABLE} input iifname != "lo" udp dport {port} counter drop comment "{stamped(data, f"pause:{port}")}"')
    for p, addresses in data["bans"].items():
        for cidr in addresses:
            typ = "ip6" if ipaddress.ip_network(cidr).version == 6 else "ip"
            cmds.append(f'add rule inet {TABLE} pre {typ} saddr {cidr} udp dport {p} counter drop comment "{stamped(data, f"ban:{p}:{cidr}")}"')
    for port, addresses in data["allowed"].items():
        for family, selector in ((4, "ip"), (6, "ip6")):
            allowed = [addr for addr in addresses if ipaddress.ip_network(addr).version == family]
            source = f'{selector} saddr != {{ {", ".join(allowed)} }} ' if allowed else ""
            cmds.append(f'add rule inet {TABLE} input meta nfproto ipv{family} '
                        f'{source}udp dport {port} counter drop comment "{stamped(data, f"allow:{port}", f":{family}")}"')
    return "\n".join(cmds) + "\n"


def apply(data):
    if not shutil.which("nft"):
        raise GuardError("缺少 nftables")
    batch = nft_commands(data, table_exists())
    try:
        run(["nft", "-f", "-"], input=batch)
    except subprocess.CalledProcessError as exc:
        raise GuardError(f"nft 原子规则更新失败：{exc}") from exc


def update(data):
    old = load()
    fresh = canonical(data)
    # nft -f is all-or-nothing; if disk persistence fails restore old rules.
    apply(fresh)
    try:
        save(fresh)
    except OSError:
        apply(old)
        raise


def lock():
    LOCK.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    handle = open(LOCK, "a+", encoding="utf-8")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def status():
    obj = load()
    verify_live(obj)

    def label(key):
        owner = obj.get("owners", {}).get(key)
        if not owner:
            return "[独立端口]"
        try:
            return "[节点专属]" if instance(key.split(":")[1]) == owner else "[已失配]"
        except GuardError:
            return "[无法确认]"

    print("=== HY2 managed manual firewall ===")
    print("PAUSED:", ", ".join((str(p) + label(f"pause:{p}") for p in obj["paused"])) or "-")
    for p, addresses in obj["bans"].items():
        print(f"BAN {p}:", ", ".join(a + label(f"ban:{p}:{a}") for a in addresses) or "-")
    if not obj["bans"]:
        print("BANS: -")
    for p, addresses in obj.get("allowed", {}).items():
        print(f"ALLOW {p}", label(f"allow:{p}"), ", ".join(addresses))


def audit():
    obj = load()
    verify_live(obj)
    print(f"GUARD AUDIT OK: {len(obj['paused'])} paused, "
          f"{sum(map(len, obj['bans'].values()))} bans")


def install():
    require_root()
    if not shutil.which("nft"):
        raise GuardError("请先安装 nftables")
    ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(ROOT, 0o700)
    with lock():
        if table_exists():
            if not STATE.exists():
                raise GuardError("已存在同名 nft 表但无管理记录，拒绝接管")
            verify_live(load(), recovery=True)
    src = Path(__file__).resolve()
    DEST.parent.mkdir(parents=True, exist_ok=True)
    if src != DEST:
        shutil.copyfile(src, DEST)
    os.chmod(DEST, 0o755)
    if not STATE.exists():
        save(empty_state())
    UNIT.write_text(
        "[Unit]\nDescription=Restore managed HY2 port pauses and CIDR bans\n"
        "After=local-fs.target nftables.service\nBefore=network-pre.target\n"
        "Wants=network-pre.target\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        "ExecStart=/usr/local/sbin/hy2-guard restore\n\n"
        "[Install]\nWantedBy=multi-user.target\n", encoding="utf-8")
    os.chmod(UNIT, 0o644)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "hy2-manual-guard.service"])
    with lock():
        restore()
    run(["systemctl", "start", "hy2-manual-guard.service"])
    print("GUARD INSTALL OK; no HY2/WG services restarted")


def restore():
    state = load()
    if table_exists() and verify_live(state, recovery=True):
        return
    apply(state)
    verify_live(state)


def cli():
    parser = argparse.ArgumentParser(
        description="HY2 independent port pause and source IP/CIDR blacklist")
    choices = parser.add_subparsers(dest="command", required=True)
    for command in ("pause", "resume", "clear", "forget", "unallow", "status", "audit",
                    "restore", "install"):
        p = choices.add_parser(command)
        if command in ("pause", "resume", "clear", "forget", "unallow"):
            p.add_argument("port")
        if command == "forget":
            # Older binaries reject this flag instead of wiping the entire port.
            p.add_argument("--owned-only", action="store_true")
    for command in ("ban", "unban"):
        p = choices.add_parser(command)
        p.add_argument("port")
        p.add_argument("network", nargs="+")
    allow = choices.add_parser("allow")
    allow.add_argument("port")
    allow.add_argument("networks", nargs="+")
    args = parser.parse_args()
    require_root()
    if args.command == "install":
        install()
        return
    if args.command == "status":
        status()
        return
    if args.command == "audit":
        audit()
        return
    with lock():
        if args.command == "restore":
            restore()
            print("GUARD RESTORE OK")
            return
        port = port_number(args.port)
        if args.command in ("pause", "ban", "allow"):
            require_hy2_port(port)
        state = load()
        expected = os.environ.get("HY2_GUARD_VERSION")
        if expected is not None and version(state) != expected:
            raise GuardError("规则已变化，请重新查询")
        verify_live(state)
        owner = os.environ.get("HY2_GUARD_OWNER", "-")
        if args.command == "forget":
            owner = instance(port)
        elif owner != "-" and instance(port) != owner:
            raise GuardError("HY2 节点已变化")
        addresses = getattr(args, "network", None) or getattr(args, "networks", [])
        before = version(state)
        fresh = mutate(state, port, args.command, addresses, owner)
        if version(fresh) != before:
            update(fresh)
        print(f"GUARD {args.command.upper()} OK: {port}")


if __name__ == "__main__":
    try:
        cli()
    except (GuardError, OSError, subprocess.CalledProcessError) as exc:
        print(f"GUARD ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
