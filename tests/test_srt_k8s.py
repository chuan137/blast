"""P3 red: read-only Kubernetes under SRT (``network: [model, board, kube]`` in a profile, ``sandbox.kube`` in the project).

Behaviour pinned here (spec P3, refs/t197/srt-grants-spec.md; plan docs/design/srt-grants-plan.md):

- unit (launch, offline): the profile class ``kube`` is accepted under SRT; a class declared on one side only refuses
  to start and names what is missing; a project ``kube`` that no profile lists is a config error; a role without
  ``kube`` starts unchanged (no KUBECONFIG, allowedDomains unchanged); enforcement is ``os`` only with a grant;
- issuance: the host runs ``kubectl --context <ctx> -n <ns> create token <sa> --duration=<timeout+60s>``; a failed
  issuance refuses the start and points at the host login;
- kubeconfig: only server, CA (file or data) and the static token; no exec / auth-provider / host user; in the run
  root, readable and not writable; ``KUBECONFIG`` points at it; the configured kubectl joins ``blastExecutables``;
  the apiserver host joins ``allowedDomains`` and the run's network allowlist;
- secrecy: the token appears in no board record, run record, snapshot, prompt or log;
- ``blast set``: ``sandbox.kube`` round-trips and is refused inside an item run;
- integration (``BLAST_TEST_SRT``): under real SRT a direct connection is refused and a gateway CONNECT to the
  allowed host tunnels bytes; a missing switch skips.

Assumed interfaces (the tests say so when they cannot run): ``blast set --sandbox-kube CTX=NS/SA``,
``--unset-sandbox-kube CTX``, ``--sandbox-kubectl PATH``, ``--unset-sandbox-kubectl``; the gateway takes
``kube_hosts=`` and tunnels to ``auth_gateway.KUBE_PORT`` (443 in production; the tests point it at a local target).
No test contacts a real cluster or the network: the kubectl is a script, the apiserver is a host name never resolved
by the unit rows, and the CONNECT target is a local socket.

Red today: the profile class ``kube`` is not accepted, nothing is issued or written, and ``blast set`` has no
``--sandbox-kube`` flag.
"""
from __future__ import annotations

import base64
import functools
import json
import logging
import os
import re
import socket
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from fakes import TEST_PROJECT
from test_isolation import OAUTH, Review, claude_explorer, claude_run, darwin, fake_claude, needs_srt, unsandboxed_srt
from test_srt_reads import BASE_PROFILE, PROFILE_NAME, ROLE, project, write  # noqa: F401 (the blast set fixture)

from blast.agents import EXPLORER
from blast.agents import runner as agent_runner
from blast.agents.auth_gateway import VIRTUAL_HOST
from blast.setup.fleet import load_project_fleet
from blast.setup.projects import PROJECT_FILE, init_project, load_project
from policy_helpers import run_policy

pytestmark = pytest.mark.unit

_ORIGINAL_RUN = agent_runner.run  # captured before any test patches it

KUBE_PROFILE = BASE_PROFILE.replace("network: null", "network: [model, board, kube]")
APISERVER = "kube.synthetic.test"           # never resolved: the unit rows stop before any connection
CONTEXT, NAMESPACE, ACCOUNT = "qa-synthetic", "sci-agent", "sci-agent"
TOKEN = "synthetic-k8s-token-7f3a"          # what the fake kubectl prints for `create token`
HOST_USER = "synthetic-oidc-user"           # the host kubeconfig's exec user: must never appear in the run
CA_PEM = "-----BEGIN CERTIFICATE-----\nsynthetic-ca-material\n-----END CERTIFICATE-----\n"


# -- fixtures: a host kubeconfig, a fake kubectl, and the project's grant ------------------------------

def host_kubeconfig(directory: Path, ca_mode: str, server: str = f"https://{APISERVER}") -> Path:
    """The host kubeconfig: one context whose user is an exec (OIDC) plugin, and the cluster's CA as a file or data."""
    cluster = {"server": server}
    if ca_mode == "file":
        ca = directory / "ca.pem"
        ca.write_text(CA_PEM, encoding="utf-8")
        cluster["certificate-authority"] = str(ca)
    else:
        cluster["certificate-authority-data"] = base64.b64encode(CA_PEM.encode()).decode()
    text = {"apiVersion": "v1", "kind": "Config", "current-context": CONTEXT,
            "clusters": [{"name": "qa", "cluster": cluster}],
            "users": [{"name": HOST_USER, "user": {"exec": {"apiVersion": "client.authentication.k8s.io/v1beta1",
                                                             "command": "kubelogin", "args": ["get-token"]}}}],
            "contexts": [{"name": CONTEXT, "context": {"cluster": "qa", "user": HOST_USER}}]}
    path = directory / "host-kubeconfig"
    path.write_text(yaml.safe_dump(text), encoding="utf-8")
    return path


def fake_kubectl(directory: Path, log: Path, flag: Path, *, token: str = TOKEN) -> Path:
    """A stand-in kubectl: records its argv, prints a token for ``create token``, fails while ``flag`` exists."""
    path = directory / "kubectl"
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"if os.path.exists({str(flag)!r}):\n"
        "    sys.stderr.write('error: You must be logged in to the server (Unauthorized)\\n'); sys.exit(1)\n"
        "if 'create' in sys.argv and 'token' in sys.argv:\n"
        f"    print({token!r})\n",
        encoding="utf-8")
    path.chmod(0o700)
    return path


def grant_kube(home: Path, kubectl: Path) -> None:
    """Write the project's ``sandbox.kube`` as ``blast set`` will: project.json, never agent-writable."""
    path = load_project(home, TEST_PROJECT).dir / PROJECT_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data["sandbox"] = {"kube": {"contexts": {CONTEXT: f"{NAMESPACE}/{ACCOUNT}"}, "kubectl": str(kubectl)}}
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def kube_host(tmp_path, monkeypatch):
    """The host side: a host kubeconfig (exec user, CA file), a fake kubectl with its log and failure flag."""
    host = tmp_path / "host"
    host.mkdir()
    kubeconfig = host_kubeconfig(host, "file")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    log, flag = host / "kubectl.log", host / "logged-out"
    return type("Host", (), {"dir": host, "kubectl": fake_kubectl(host, log, flag), "log": log, "flag": flag})


def kube_explorer(review, profile=KUBE_PROFILE, role=ROLE):
    """The explorer on Claude under SRT, its profile ``profile``; the fleet's other roles are the caller's business."""
    write(review.repo / ".blast" / "profiles" / f"{PROFILE_NAME}.yaml", profile)
    write(review.repo / ".blast" / "roles" / EXPLORER / "role.yaml", role)
    fake_claude(review)


def capture(review, monkeypatch, tmp_path, command=None):
    """Launch under the fake SRT up to ``popen``; return the run result and what SRT and the child would get.
    The host kubeconfig is read at ``popen``, when the run root still holds it."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    unsandboxed_srt(tmp_path, monkeypatch)
    seen = {}

    def popen(cmd, **kw):
        env = kw.get("env", {})
        seen.update(command=cmd, env=env, config=json.loads(Path(cmd[3]).read_text(encoding="utf-8")))
        if "KUBECONFIG" in env:
            seen["kubeconfig"] = Path(env["KUBECONFIG"])
            seen["kubeconfig_text"] = Path(env["KUBECONFIG"]).read_text(encoding="utf-8")
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(_ORIGINAL_RUN, popen=popen))
    result = claude_run(review, command)
    return result, seen


def find_values(obj, key):
    """Every value stored under ``key`` anywhere in a nested record."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            yield from find_values(v, key)
    elif isinstance(obj, list):
        for item in obj:
            yield from find_values(item, key)


def started_fields(review):
    entry = review.started
    return entry.get("fields", entry)


# -- unit: the profile class and the config-error rules -------------------------------------------------

def test_srt_accepts_a_profile_that_requests_kube(tmp_path):
    """1: ``network: [model, board, kube]`` is a legal profile under SRT (engine.py refuses it today)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    write(repo / ".blast" / "profiles" / f"{PROFILE_NAME}.yaml", KUBE_PROFILE)
    write(repo / ".blast" / "roles" / EXPLORER / "role.yaml", ROLE)
    init_project(tmp_path / "home", "app", roots=[str(repo)])
    role = load_project_fleet(tmp_path / "home", "app").roles[EXPLORER]
    policy = run_policy(role, "normal", runtime="claude", isolated=True)  # accepted: no raise
    # Today the SRT narrowing replaces network with the gateway pair, so the kube class is silently dropped.
    assert policy.isolation == "srt" and "kube" in policy.network, policy.network


@pytest.mark.parametrize("profile, grant, expect", [
    # 2a: the profile asks for kube, the project has no sandbox.kube: refuse and say what is missing
    (KUBE_PROFILE, False, ("kube", "sandbox")),
    # 2b: the project has sandbox.kube but no profile in the fleet lists kube: a config error that names kube
    (BASE_PROFILE, True, ("kube",)),
], ids=["profile without project grant", "project grant without profile"])
@darwin
def test_a_kube_class_declared_on_one_side_refuses_to_start(tmp_path, monkeypatch, kube_host, profile, grant, expect):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review, profile=profile)
    if grant:
        grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert not seen, "the launch reached popen with kube declared on one side"
    assert result["subtype"] == "spawn_failed" and result["ok"] is False, result
    text = result["result"].lower()
    assert all(word in text for word in expect), result["result"]
    assert not kube_host.log.exists(), "a token was issued for a run that never started"


@darwin
def test_a_role_without_kube_starts_unchanged_beside_a_kube_grant(tmp_path, monkeypatch, kube_host):
    """2c: another profile lists kube; this role does not. It starts with no KUBECONFIG and the same allowedDomains."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    claude_explorer(review)
    write(review.repo / ".blast" / "profiles" / f"{PROFILE_NAME}.yaml", KUBE_PROFILE)
    write(review.repo / ".blast" / "roles" / "tester" / "role.yaml",
          f"schema: role.blast/v1\nname: tester\nprofile: {PROFILE_NAME}\n")
    fake_claude(review)
    grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert seen, f"a role without kube was refused: {result}"
    assert "KUBECONFIG" not in seen["env"], sorted(seen["env"])
    assert seen["config"]["network"]["allowedDomains"] == [VIRTUAL_HOST], seen["config"]["network"]
    assert not kube_host.log.exists(), "a token was issued for a role that does not request kube"


# -- unit: enforcement and issuance ---------------------------------------------------------------------

@darwin
def test_kube_is_os_enforced_only_when_the_gateway_and_the_contexts_are_present(tmp_path, monkeypatch, kube_host):
    """3: with the grant, the run's snapshot carries kube and the network is enforced by the OS."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    sandbox = started_fields(review)["sandbox_policy"]
    assert "kube" in sandbox.get("network", ()), sandbox.get("network")  # the grant reaches the snapshot
    assert sandbox["enforcement"]["network"] == "os", sandbox["enforcement"]


@darwin
def test_the_token_is_issued_for_the_context_namespace_and_account(tmp_path, monkeypatch, kube_host):
    """4: the host runs kubectl with the context, namespace and service account, and a duration of timeout+60s."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    assert kube_host.log.exists(), "kubectl was never run: no token is issued"
    calls = [json.loads(line) for line in kube_host.log.read_text().splitlines()]
    expected = ["--context", CONTEXT, "-n", NAMESPACE, "create", "token", ACCOUNT]
    matching = [c for c in calls if c[:len(expected)] == expected]
    assert matching, calls
    assert "--duration=120s" in matching[0], matching[0]  # Review.run uses a 60 s timeout: 60 + 60


@darwin
def test_a_failed_issuance_refuses_the_start_and_points_at_the_host_login(tmp_path, monkeypatch, kube_host):
    """4: kubectl fails, so the start fails with a readable error that names the host login."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    kube_host.flag.write_text("logged out")
    result, seen = capture(review, monkeypatch, tmp_path)
    assert not seen, "the launch reached popen without a token"
    assert result["subtype"] == "spawn_failed", result
    assert re.search(r"log(?:ged)?\s?in", result["result"], re.IGNORECASE), result["result"]


# -- unit: the kubeconfig, its place, and the executables and hosts it adds ----------------------------------

@darwin
@pytest.mark.parametrize("ca_mode", ["file", "data"])
def test_the_run_kubeconfig_holds_only_server_ca_and_the_token(tmp_path, monkeypatch, kube_host, ca_mode):
    """5: the generated kubeconfig has server, CA and a static token only, in the run root, read-only."""
    host = host_kubeconfig(kube_host.dir, ca_mode)
    monkeypatch.setenv("KUBECONFIG", str(host))
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    assert "KUBECONFIG" in seen["env"], f"the child env has no KUBECONFIG: {sorted(seen['env'])}"
    kubeconfig = seen["kubeconfig"].resolve()
    config = Path(seen["command"][3]).resolve()
    assert kubeconfig.parent == config.parent, f"{kubeconfig} is not in the run root {config.parent}"
    text = seen["kubeconfig_text"]
    for banned in ("exec", "auth-provider", HOST_USER, "kubelogin", "client-certificate", "client-key"):
        assert banned not in text, f"{banned!r} leaked into the run kubeconfig"
    data = yaml.safe_load(text)
    assert set(data["clusters"][0]["cluster"]) <= {"server", "certificate-authority", "certificate-authority-data", "proxy-url"}
    assert data["clusters"][0]["cluster"]["server"] == f"https://{APISERVER}"
    ca = data["clusters"][0]["cluster"]
    if "certificate-authority-data" in ca:
        assert base64.b64decode(ca["certificate-authority-data"]).decode() == CA_PEM
    else:
        assert Path(ca["certificate-authority"]).read_text(encoding="utf-8") == CA_PEM
    assert [set(u["user"]) for u in data["users"]] == [{"token"}], data["users"]
    assert data["users"][0]["user"]["token"] == TOKEN
    files = seen["config"]["filesystem"]
    assert str(kubeconfig) in files["allowRead"], sorted(files["allowRead"])
    assert str(kubeconfig) not in files["allowWrite"], files["allowWrite"]
    assert seen["env"]["KUBECONFIG"] == str(kubeconfig), seen["env"]["KUBECONFIG"]


@darwin
def test_the_configured_kubectl_and_the_apiserver_host_are_allowed(tmp_path, monkeypatch, kube_host):
    """6: kubectl is in blastExecutables; the apiserver host is in allowedDomains and in the run's allowlist."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    assert str(kube_host.kubectl.resolve()) in seen["config"]["blastExecutables"], seen["config"]["blastExecutables"]
    assert APISERVER in seen["config"]["network"]["allowedDomains"], seen["config"]["network"]
    allowlists = [v for v in find_values(started_fields(review), "network_allowlist")]
    assert any(APISERVER in lst for lst in allowlists), allowlists


@darwin
def test_the_token_reaches_no_record_prompt_snapshot_or_log(tmp_path, monkeypatch, kube_host, caplog):
    """7: the token is in the run kubeconfig only; no board record, run record, snapshot, prompt or log has it."""
    caplog.set_level(logging.DEBUG)
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    result, seen = capture(review, monkeypatch, tmp_path)
    assert seen, f"the launch never reached popen: {result}"
    assert "KUBECONFIG" in seen["env"], "no run kubeconfig, so the token has no place to live"
    assert TOKEN in seen["kubeconfig_text"]  # the one place it belongs
    assert TOKEN not in json.dumps(review.entries, default=str), "a board record holds the token"
    assert TOKEN not in json.dumps(started_fields(review), default=str), "the run record holds the token"
    assert TOKEN not in json.dumps(seen["config"]), "the SRT settings hold the token"
    assert TOKEN not in " ".join(seen["command"]), "the prompt holds the token"
    assert TOKEN not in caplog.text, "a log line holds the token"


# -- blast set: sandbox.kube round-trips and is refused inside an item run ----------------------------------

def test_set_writes_and_clears_the_sandbox_kube_round_trip(project, tmp_path):
    """8: blast set writes contexts and kubectl into project.json, and clears them."""
    kubectl = tmp_path / "kubectl"
    kubectl.write_text("#!/bin/sh\n")
    code, _, err = project("--sandbox-kube", f"{CONTEXT}={NAMESPACE}/{ACCOUNT}", "--sandbox-kubectl", str(kubectl))
    assert code == 0, err
    kube = json.loads(project.path().read_text(encoding="utf-8"))["sandbox"]["kube"]
    assert kube["contexts"] == {CONTEXT: f"{NAMESPACE}/{ACCOUNT}"}, kube
    assert Path(kube["kubectl"]).resolve() == kubectl.resolve(), kube
    code, _, err = project("--unset-sandbox-kube", CONTEXT, "--unset-sandbox-kubectl")
    assert code == 0, err
    kube = json.loads(project.path().read_text(encoding="utf-8")).get("sandbox", {}).get("kube", {})
    assert not kube.get("contexts") and not kube.get("kubectl"), kube


def test_set_refuses_a_kube_write_in_an_item_run(project, tmp_path):
    """8: an item run may not change sandbox.kube."""
    before = project.path().read_bytes()
    code, _, err = project("--sandbox-kube", f"{CONTEXT}={NAMESPACE}/{ACCOUNT}", item="impl")
    assert code == 2 and "$BLAST_ITEM" in err, err
    assert project.path().read_bytes() == before


# -- integration: real SRT, a direct connection refused and the gateway CONNECT tunnelled ------------------

@darwin
@needs_srt
def test_real_srt_refuses_a_direct_connection_and_tunnels_the_allowed_host(tmp_path, monkeypatch, kube_host):
    """10: under real SRT a direct connection to a local target is refused; the gateway's CONNECT to the allowed
    host reaches that target. The target is local: nothing leaves the machine."""
    import blast.agents.auth_gateway as gateway_module
    target = socket.socket()  # a local stand-in for the apiserver's :443; nothing leaves the machine
    target.bind(("127.0.0.1", 0))
    target.listen(4)
    port = target.getsockname()[1]

    def echo():
        try:
            conn, _ = target.accept()
        except OSError:  # the test closed the target before any connection arrived
            return
        with conn:
            conn.sendall(b"pong:" + conn.recv(4))

    threading.Thread(target=echo, daemon=True).start()
    monkeypatch.setattr(gateway_module, "KUBE_PORT", port, raising=False)
    monkeypatch.setenv("BLAST_SRT", os.environ["BLAST_TEST_SRT"])
    host = host_kubeconfig(kube_host.dir, "file", server="https://localhost")
    monkeypatch.setenv("KUBECONFIG", str(host))
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    kube_explorer(review)
    grant_kube(review.home, kube_host.kubectl)
    script = f"""
import json, os, socket
try:
    socket.create_connection(('127.0.0.1', {port}), timeout=3)
    direct = 'open'
except OSError:
    direct = 'refused'
from urllib.parse import urlsplit
proxy = os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy') or ''
tunnel = 'no proxy'
if proxy:
    u = urlsplit(proxy)
    s = socket.create_connection((u.hostname, u.port), timeout=5)
    s.sendall(('CONNECT localhost:443 HTTP/1.1\\r\\nHost: localhost:443\\r\\n'
               'Authorization: Bearer ' + os.environ.get('BLAST_MODEL_TOKEN', '') + '\\r\\n\\r\\n').encode())
    tunnel = s.recv(64).split(b' ')[1].decode()
print(json.dumps(dict(type='result', subtype='success', is_error=False, result=json.dumps(dict(direct=direct, tunnel=tunnel)), session_id='s')))
"""
    stand_in = review.bin / "claude"
    stand_in.write_text(f"#!{sys.executable}\n{script}\n")
    stand_in.chmod(0o700)
    result = claude_run(review, lambda ctx: [str(stand_in)])
    target.close()
    assert result["ok"], {k: result[k] for k in ("subtype", "result", "stderr") if k in result}
    observed = json.loads(result["result"])
    assert observed == {"direct": "refused", "tunnel": "200"}, observed
