import json
import shutil
import subprocess

import pytest

from batuta.sandbox.manager import SandboxManager


def test_sandbox_env_strips_all_api_keys_and_enforces_quotas(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-1")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-2")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-secret-3")
    monkeypatch.setenv("ARAPUCA_SECRET", "ara-secret-4")

    clean_env = SandboxManager.sanitize_env({"AGENT_NETWORK_PROXY": "http://127.0.0.1:18080/v1"})
    assert "OPENAI_API_KEY" not in clean_env
    assert "GEMINI_API_KEY" not in clean_env
    assert "ANTHROPIC_API_KEY" not in clean_env
    assert "ARAPUCA_SECRET" not in clean_env
    assert clean_env["AGENT_NETWORK_PROXY"] == "http://127.0.0.1:18080/v1"

    mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    session = mgr.provision("TICKET-SEC", "/tmp/ws", "batuta/TICKET-SEC", driver="docker")
    cmd = mgr.build_command(session, ["pytest"])

    assert "--cpus=2.0" in cmd
    assert "--memory=4g" in cmd
    assert "--memory-swap=4g" in cmd
    assert "--pids-limit=256" in cmd
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges:true" in cmd
    assert "--user=10001:10001" in cmd
    assert any(arg.startswith("--tmpfs=/tmp:") for arg in cmd)
    assert any(arg.startswith("--tmpfs=/home/batuta:") for arg in cmd)


def _docker_daemon_available() -> bool:
    if shutil.which("docker") is None:
        return False
    proc = subprocess.run(["docker", "info"], capture_output=True, text=True, check=False)
    return proc.returncode == 0


@pytest.mark.skipif(not _docker_daemon_available(), reason="Docker daemon not available")
def test_live_docker_build_and_inspect_if_daemon_available(tmp_path):
    image_tag = "batuta-sandbox:test"
    build_proc = subprocess.run(
        ["docker", "build", "-f", "docker/Dockerfile.sandbox", "-t", image_tag, "docker/"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, build_proc.stderr

    mgr = SandboxManager("config/sandbox.yaml", dry_run=False)
    mgr.config["drivers"]["docker"]["image"] = image_tag
    session = mgr.provision("DOCKER-TEST", str(tmp_path), "batuta/docker-test", driver="docker")

    res = mgr.exec_in_sandbox(session.sandbox_id, ["whoami"])
    assert res.exit_code == 0
    assert res.stdout.strip() == "batuta"
    assert "--network=none" in res.command
    assert "--read-only" in res.command

    # Inspect a brief container to verify HostConfig security flags
    inspect_name = f"{session.sandbox_id}-inspect"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            inspect_name,
            f"--runtime={mgr._resolve_docker_runtime()}",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user=10001:10001",
            image_tag,
            "sleep",
            "5",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    try:
        insp = subprocess.run(
            ["docker", "inspect", inspect_name],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(insp.stdout)[0]
        assert data["HostConfig"]["NetworkMode"] == "none"
        assert data["HostConfig"]["ReadonlyRootfs"] is True
        cap_drop = data["HostConfig"]["CapDrop"] or []
        assert cap_drop == ["ALL"] or (
            len(cap_drop) >= 10
            and {"CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_SETUID"}.issubset(cap_drop)
        )
    finally:
        subprocess.run(["docker", "rm", "-f", inspect_name], capture_output=True, check=False)
        mgr.destroy(session.sandbox_id)
