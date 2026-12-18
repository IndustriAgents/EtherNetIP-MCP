import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

repo = Path(__file__).resolve().parents[1]
package = json.loads((repo / "npm/package.json").read_text())
# The command named after the package, or the only one.
command = (
    package["name"] if package["name"] in package["bin"] else next(iter(package["bin"]))
)
mode = sys.argv[1]
wheel_name = package["name"].replace("-", "_") + "-" + package["version"] + "-py3-none-any.whl"
wheel = repo / "npm/vendor" / wheel_name
temporary = tempfile.TemporaryDirectory(prefix="protocol-package-smoke-")
artifact_root = Path(temporary.name)
shutil.copy2(wheel, artifact_root / wheel.name)
wheel = artifact_root / wheel.name
if mode == "npm":
    tarball = repo / "npm" / (package["name"] + "-" + package["version"] + ".tgz")
    subprocess.run(
        [
            "npm",
            "install",
            "--prefix",
            str(artifact_root),
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            str(tarball),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    launcher = (
        artifact_root
        / "node_modules"
        / package["name"]
        / "bin/cli.mjs"
    )
cmd = (
    ["uv", "tool", "run", "--isolated", "--from", str(wheel), command]
    if mode == "python"
    else ["node", "--", str(launcher)]
)
# Never inherit a configured industrial target or an explicit environment/map file.
protocol_prefixes = (
    "BACNET_", "DNP3_", "ETHERCAT_", "ENIP_", "ETHERNETIP_", "MODBUS_",
    "MQTT_", "SPARKPLUG_", "PROFIBUS_", "PROFINET_", "S7_", "S7COMM_",
    "REGISTER_MAP_FILE",
)
env = {key: value for key, value in os.environ.items() if not key.startswith(protocol_prefixes)}
env.update(
    {
        "ETHERCAT_BACKEND": "mock",
        "PROFINET_BACKEND": "none",
        "PROFIBUS_BACKEND": "mock",
        "MQTT_BROKER_URL": "mqtt://127.0.0.1:1",
        "MODBUS_HOST": "127.0.0.1",
        "MODBUS_PORT": "1",
        "S7_HOST": "127.0.0.1",
        "S7_PORT": "1",
        "ENIP_HOST": "127.0.0.1",
    }
)
for k in list(env):
    if any(
        w in k
        for w in [
            "WRITES_ENABLED",
            "SYSTEM_CMDS_ENABLED",
            "CONFIG_CMDS_ENABLED",
            "STATE_CHANGE_ENABLED",
            "POLICY_FILE",
        ]
    ):
        env.pop(k, None)
proc = subprocess.Popen(
    cmd,
    cwd="/tmp",
    env=env,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    bufsize=1,
)
q = queue.Queue()
errors = []


def stdout():
    for line in proc.stdout:
        try:
            q.put(json.loads(line))
        except ValueError:
            q.put({"invalid_stdout": line})
    q.put({"eof": True})


threading.Thread(target=stdout, daemon=True).start()
threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True).start()


def send(value):
    proc.stdin.write(json.dumps(value) + "\n")
    proc.stdin.flush()


def response(id):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        msg = q.get(timeout=max(0.01, deadline - time.monotonic()))
        if "eof" in msg or "invalid_stdout" in msg:
            raise AssertionError((msg, "".join(errors)[-1500:]))
        if msg.get("id") == id:
            return msg
    raise TimeoutError()


try:
    send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "artifact-smoke", "version": "1"},
            },
        }
    )
    init = response(1)
    assert init["result"]["serverInfo"]["version"] == package["version"], init
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tools = response(2)["result"]["tools"]
    contract = json.loads((repo / "contract/tools.json").read_text())
    assert [t["name"] for t in tools] == [t["name"] for t in contract["tools"]]
    for actual, expected in zip(tools, contract["tools"]):
        for key in ("name", "description", "inputSchema", "outputSchema", "annotations"):
            assert actual.get(key) == expected.get(key), (key, actual, expected)
    route = next((name, r) for name, r in contract["routes"].items() if "selector" in r)
    send(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": route[0],
                "arguments": {route[1]["selector"]: "invalid-mode"},
            },
        }
    )
    result = response(3)["result"]
    assert result["isError"] is True and result["structuredContent"]["success"] is False
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])
    send({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "get_connection_status", "arguments": {}},
    })
    status = response(4)["result"]
    envelope = status["structuredContent"]
    assert envelope == json.loads(status["content"][0]["text"])
    assert envelope["success"] is True and not status.get("isError", False)
    capabilities = envelope["data"]["capabilities"]
    assert capabilities["scope"] == "backend_support"
    assert capabilities["device_verified"] is False
    assert set(capabilities["operations"]) == {tool["name"] for tool in tools}
    assert any(not op["enabled"] for op in capabilities["operations"].values())
    print(repo.name, mode, "OK", len(tools), "tools and offline capabilities", flush=True)
finally:
    proc.stdin.close()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=10)
    if proc.returncode not in (0, -15):
        raise AssertionError((proc.returncode, "".join(errors)[-1200:]))

    temporary.cleanup()
