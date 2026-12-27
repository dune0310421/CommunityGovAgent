"""Claude Code 的 Docker 工具。首次调用启动容器，同一 Issue 共用容器中的 /tmp。"""

import json
import os
import subprocess
import sys
from pathlib import Path


def docker(command, repo, image, workdir, env_script):
    cid = Path(repo).parent / "container"
    if not cid.exists():
        subprocess.run(["docker", "run", "-d", "--rm", "--pull=missing", "--cidfile", str(cid),
                        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                        "--cpus=2", "--memory=4g", "--pids-limit=192", "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",
                        "--user", f"{os.getuid() or 65534}:{os.getgid() or 65534}", "-v", f"{repo}:{workdir}:ro",
                        "-w", workdir, "--entrypoint", "/bin/sleep", image, "600"],
                       check=True, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=120)
    args = ["docker", "exec", cid.read_text().strip(), "timeout", "-k", "5", "120", "bash", "-c"]
    if env_script:
        args.extend(['source "$1" >/dev/null || exit 125; exec bash -c "$2"', "verify", env_script])
    args.append(command)
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL) as proc:
        output = proc.stdout.read(12001)
        for _ in iter(lambda: proc.stdout.read(65536), b""):
            pass
        suffix = "\n[输出截断]" if len(output) > 12000 else ""
        return f"exit={proc.wait()}\n" + output[:12000].decode("utf-8", "replace") + suffix


def respond(method, params):
    if method == "initialize":
        return dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                    serverInfo={"name": "verify", "version": "1"})
    if method == "tools/list":
        schema = dict(type="object", properties={"command": {"type": "string"}}, required=["command"])
        return {"tools": [dict(name="docker", description="在离线 CPU 容器内执行最小复现命令。", inputSchema=schema)]}
    if method == "tools/call" and params["name"] == "docker":
        try:
            output = docker(params["arguments"]["command"], *sys.argv[1:])
            return {"content": [{"type": "text", "text": output}]}
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
            return {"isError": True, "content": [{"type": "text", "text": f"Docker 无法执行：{type(exc).__name__}"}]}
    return {}


if __name__ == "__main__":
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            result = respond(request["method"], request.get("params", {}))
            print(json.dumps(dict(jsonrpc="2.0", id=request["id"], result=result)), flush=True)
