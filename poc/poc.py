#!/usr/bin/env python3
"""Local two-node Nethermind lab. Stands in for the consensus client through the Engine API."""
import argparse, base64, hashlib, hmac, json, os, pathlib, secrets, subprocess, sys, time, urllib.request

from eth_account import Account
from eth_keys import keys
from eth_utils import to_checksum_address

ROOT = pathlib.Path(__file__).resolve().parent
RUN = ROOT / ".run"
NODES = {"a": (18545, 18551, "172.30.99.10"), "b": (28545, 28551, "172.30.99.11")}
ZERO = "0x" + "00" * 32
# Throwaway keys derived from public strings. Never fund them on a real network.
KEYS = [hashlib.sha256(f"nethermind-poc-account-{i}".encode()).digest() for i in range(5)]
NODE_KEYS = {n: hashlib.sha256(f"nethermind-poc-node-{n}".encode()).digest() for n in NODES}


class RpcError(Exception):
    pass


def _post(port, method, params, headers=None, timeout=30):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}", body, {"Content-Type": "application/json", **(headers or {})})
    # The nodes are always local, so never send this through an HTTP proxy.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        out = json.load(r)
    if out.get("error"):
        raise RpcError(f"{method}: {out['error']}")
    return out["result"]


def rpc(method, *params, node="a", timeout=30):
    return _post(NODES[node][0], method, list(params), timeout=timeout)


def engine(method, *params, node="a"):
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
    msg = b64(b'{"alg":"HS256","typ":"JWT"}') + b"." + b64(json.dumps({"iat": int(time.time())}).encode())
    secret = bytes.fromhex((RUN / "jwt.hex").read_text().strip())
    token = msg + b"." + b64(hmac.new(secret, msg, hashlib.sha256).digest())
    return _post(NODES[node][1], method, list(params), {"Authorization": "Bearer " + token.decode()})


def enode(n):
    pub = keys.PrivateKey(NODE_KEYS[n]).public_key.to_bytes().hex()
    return f"enode://{pub}@{NODES[n][2]}:30303"


def compose(*args, **kw):
    env = {**os.environ, **{f"NODE_{n.upper()}_KEY": NODE_KEYS[n].hex() for n in NODES},
           **{f"NODE_{n.upper()}_ENODE": enode(n) for n in NODES}}
    return subprocess.run(["docker", "compose", "-p", "nmpoc", "-f", str(ROOT / "docker-compose.yml"), *args],
                          env=env, check=True, **kw)


def up(fork="bpo2", fork_in=60):
    down()
    RUN.mkdir(exist_ok=True)
    g = json.loads((ROOT / "config/genesis.base.json").read_text())
    for k in KEYS:
        g["alloc"][Account.from_key(k).address] = {"balance": hex(10**24)}
    if fork != "bpo2":
        g["config"]["amsterdamTime"] = 0 if fork == "amsterdam" else int(time.time()) + fork_in
        g["config"]["blobSchedule"]["amsterdam"] = g["config"]["blobSchedule"]["bpo2"]
    (RUN / "genesis.json").write_text(json.dumps(g, indent=1))
    (RUN / "jwt.hex").write_text(secrets.token_hex(32))
    compose("up", "-d")
    wait_for(lambda: all(int(rpc("net_peerCount", node=n), 16) == 1 for n in NODES), 90, "nodes to start and peer")
    # A node drops gossiped transactions until its sync mode settles after the first block, so probe until one arrives.
    mine()

    def gossip_ready():
        tx = send(to="0x" + "ab" * 20, account=4)
        time.sleep(1.5)
        return rpc("eth_getTransactionByHash", tx, node="b")

    wait_for(gossip_ready, 30, "transaction gossip")
    mine()


def down():
    RUN.mkdir(exist_ok=True)
    compose("down", "-v", "--remove-orphans", stderr=subprocess.DEVNULL)


def wait_for(cond, timeout, what):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            if cond():
                return
        except (OSError, RpcError) as e:
            last = e
        time.sleep(0.5)
    raise SystemExit(f"timed out waiting for {what} (last error: {last}). See: docker logs nmpoc-node-a-1")


def is_amsterdam(ts):
    t = json.loads((RUN / "genesis.json").read_text())["config"].get("amsterdamTime")
    return t is not None and ts >= t


def fcu(head, attrs=None, node="a", amsterdam=False):
    state = {"headBlockHash": head, "safeBlockHash": ZERO, "finalizedBlockHash": ZERO}
    return engine("engine_forkchoiceUpdatedV4" if amsterdam else "engine_forkchoiceUpdatedV3", state, attrs, node=node)


def build(node="a", wait=1.0):
    """Builds a payload from the node's mempool. Mutate the result before import_block to test block validation."""
    parent = rpc("eth_getBlockByNumber", "latest", False, node=node)
    ts = max(int(time.time()), int(parent["timestamp"], 16) + 1)
    ams = is_amsterdam(ts)
    attrs = {"timestamp": hex(ts), "prevRandao": "0x" + secrets.token_hex(32),
             "suggestedFeeRecipient": "0x" + "fe" * 20, "withdrawals": [], "parentBeaconBlockRoot": ZERO}
    if ams:
        attrs |= {"slotNumber": hex(int(parent["number"], 16) + 1), "targetGasLimit": hex(60_000_000)}
    r = fcu(parent["hash"], attrs, node, ams)
    if not r.get("payloadId"):
        raise RpcError(f"no payload id: {r}")
    time.sleep(wait)
    p = engine("engine_getPayloadV6" if ams else "engine_getPayloadV5", r["payloadId"], node=node)
    return {"payload": p["executionPayload"], "requests": p.get("executionRequests") or [], "amsterdam": ams,
            "blob_hashes": ["0x01" + hashlib.sha256(bytes.fromhex(c[2:])).hexdigest()[2:]
                            for c in p["blobsBundle"]["commitments"]]}


def new_payload(b, node):
    return engine("engine_newPayloadV5" if b["amsterdam"] else "engine_newPayloadV4",
                  b["payload"], b["blob_hashes"], ZERO, b["requests"], node=node)


def import_block(b, nodes=("a", "b")):
    h = b["payload"]["blockHash"]
    for n in nodes:
        s = new_payload(b, n)
        if s["status"] != "VALID":
            raise RpcError(f"node {n} did not accept {h}: {s}")
        fcu(h, node=n, amsterdam=b["amsterdam"])
    return h


def mine(count=1, nodes=("a", "b"), wait=1.0):
    for _ in range(count):
        b = build(wait=wait)
        h = import_block(b, nodes)
        print(f"block {int(b['payload']['blockNumber'], 16)} {h} txs={len(b['payload']['transactions'])}"
              f" fork={'amsterdam' if b['amsterdam'] else 'bpo2'}")
    return h


def send(to=None, data="0x", value=0, gas=1_000_000, account=0, node="a", **over):
    key = KEYS[account]
    tx = {"chainId": 1337, "nonce": int(rpc("eth_getTransactionCount", Account.from_key(key).address, "pending", node=node), 16),
          "gas": gas, "maxFeePerGas": 10**11, "maxPriorityFeePerGas": 10**9, "value": value, "data": data, "type": 2, **over}
    if to:
        tx["to"] = to_checksum_address(to)
    return rpc("eth_sendRawTransaction", "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().removeprefix("0x"), node=node)


def status():
    for n in NODES:
        head = rpc("eth_getBlockByNumber", "latest", False, node=n)
        print(n, rpc("web3_clientVersion", node=n), "head", int(head["number"], 16), head["hash"],
              "peers", int(rpc("net_peerCount", node=n), 16))


def smoke():
    def check(name, ok):
        print("PASS" if ok else "FAIL", name)
        if not ok:
            sys.exit(1)

    head = lambda n: rpc("eth_getBlockByNumber", "latest", False, node=n)["hash"]
    # Runtime code stores calldata word 0 in slot 0; the prefix is a 10-byte constructor returning it.
    tx = send(data="0x6006600a5f3960065ff3" + "5f355f550000")
    wait_for(lambda: rpc("eth_getTransactionByHash", tx, node="b"), 15, "tx gossip a -> b")
    check("transaction gossiped over devp2p", True)
    mine()
    rec = rpc("eth_getTransactionReceipt", tx)
    check("contract deployed", rec and rec["status"] == "0x1")
    call = send(to=rec["contractAddress"], data="0x" + "2a".rjust(64, "0"))
    mine()
    check("contract executed, same state on both nodes",
          all(int(rpc("eth_getStorageAt", rec["contractAddress"], "0x0", "latest", node=n), 16) == 42 for n in NODES))
    check("debug_traceTransaction works", len(rpc("debug_traceTransaction", call, {})["structLogs"]) > 0)
    check("both nodes agree on head", head("a") == head("b"))

    bad = build()
    bad["payload"]["stateRoot"] = "0x" + "11" * 32
    check("tampered payload rejected (block hash mismatch)", new_payload(bad, "b")["status"] == "INVALID")

    # B only learns the head hash, so it has to download the blocks from A over devp2p.
    h = mine(3, nodes=("a",))
    ams = is_amsterdam(int(rpc("eth_getBlockByNumber", "latest", False)["timestamp"], 16))
    fcu(h, node="b", amsterdam=ams)
    wait_for(lambda: head("b") == h, 60, "node b to sync over devp2p")
    check("node b synced blocks over devp2p", True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    u = s.add_parser("up", help="start a fresh chain (deletes the previous one)")
    u.add_argument("--fork", choices=["bpo2", "amsterdam", "transition"], default="bpo2")
    u.add_argument("--fork-in", type=int, default=60, help="seconds until Amsterdam, for --fork transition")
    m = s.add_parser("mine", help="produce blocks")
    m.add_argument("count", type=int, nargs="?", default=1)
    m.add_argument("--only-a", action="store_true", help="do not give the blocks to node b")
    for name, text in (("status", "show both heads"), ("smoke", "end-to-end check"), ("accounts", "funded keys"), ("down", "delete the chain")):
        s.add_parser(name, help=text)
    a = p.parse_args()
    if a.cmd == "up":
        up(a.fork, a.fork_in)
        status()
    elif a.cmd == "mine":
        mine(a.count, ("a",) if a.only_a else ("a", "b"))
    elif a.cmd == "accounts":
        for k in KEYS:
            print(Account.from_key(k).address, "0x" + k.hex())
    else:
        globals()[a.cmd]()


if __name__ == "__main__":
    main()
