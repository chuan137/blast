"""Read-only Kubernetes for an SRT run: the project's grant, a short-lived token and a kubeconfig of its own.

The host issues one service-account token per run (``kubectl create token``, so the host's login and its
RBAC decide what it may read) and writes a kubeconfig holding only the cluster's server, its CA and that
token. The host kubeconfig, its exec plugins and its credentials never enter the sandbox. The token lives
in the run's kubeconfig only: no record, log, snapshot or prompt holds it."""
from __future__ import annotations

import base64
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import yaml

from ..core.projects import ProjectError, load_project

ISSUE_TIMEOUT = 60.0     # seconds the host waits for kubectl (an exec login may open a browser)
EXTRA_LIFETIME = 60      # token lifetime beyond the run's timeout, in seconds


@dataclass(frozen=True)
class KubeGrant:
    """What the project grants: its contexts (name -> (namespace, service account)) and its kubectl."""
    contexts: Mapping[str, Tuple[str, str]]
    kubectl: Path


@dataclass(frozen=True)
class KubeAccess:
    """A run's resolved access: its kubeconfig, the kubectl and the apiserver hosts."""
    config: Path
    kubectl: Path
    hosts: Tuple[str, ...]

    def record(self) -> Dict[str, Any]:
        """Non-secret facts only: the tokens exist in the kubeconfig file and nowhere else."""
        return {"kubectl": str(self.kubectl), "hosts": list(self.hosts)}


def project_grant(home: Path, project: str) -> Optional[Dict[str, Any]]:
    """The project's ``sandbox.kube`` as stored; None when it has none or the project is unreadable."""
    try:
        return load_project(home, project).sandbox.get("kube") or None
    except (ProjectError, OSError, ValueError):
        return None


def check_grant(declared: Optional[Mapping[str, Any]], *, wanted: bool, fleet_lists: bool) -> Optional[KubeGrant]:
    """Meet the profile's ``kube`` (``wanted``) with the project's grant. One side only is a config error that
    names what is missing; a role without kube beside a granted project (some profile lists it) is unchanged."""
    contexts = (declared or {}).get("contexts") or {}
    kubectl = (declared or {}).get("kubectl")
    if not wanted:
        if declared and not fleet_lists:
            raise ValueError("the project's sandbox.kube is set, but no profile in the fleet lists kube in network")
        return None
    if not contexts:
        raise ValueError("the profile declares network: kube, but the project's sandbox.kube has no contexts "
                         "(blast set --sandbox-kube CONTEXT=NAMESPACE/SERVICEACCOUNT)")
    if not kubectl:
        raise ValueError("the profile declares network: kube, but the project's sandbox.kube has no kubectl "
                         "(blast set --sandbox-kubectl PATH)")
    path = Path(kubectl).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"sandbox.kube kubectl {kubectl!r} is not an existing absolute file path")
    parsed = {}
    for ctx, target in contexts.items():
        namespace, sep, account = str(target).partition("/")
        if not sep or not namespace or not account:
            raise ValueError(f"sandbox.kube context {ctx!r}: {target!r} is not NAMESPACE/SERVICEACCOUNT")
        parsed[str(ctx)] = (namespace, account)
    return KubeGrant(parsed, path.resolve())


def _host_kubeconfigs() -> list:
    raw = os.environ.get("KUBECONFIG")
    paths = [Path(p) for p in raw.split(os.pathsep) if p] if raw else [Path.home() / ".kube" / "config"]
    return paths


def _cluster_of(context: str) -> Dict[str, Any]:
    """The ``cluster`` entry (server and CA only) of ``context`` in the host kubeconfig."""
    contexts, clusters = {}, {}
    for path in _host_kubeconfigs():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError(f"cannot read the host kubeconfig {path}: {exc.__class__.__name__}") from None
        if not isinstance(data, dict):
            continue
        for entry in data.get("contexts") or ():
            contexts.setdefault(entry.get("name"), (entry.get("context") or {}, path))
        for entry in data.get("clusters") or ():
            clusters.setdefault(entry.get("name"), (entry.get("cluster") or {}, path))
    if context not in contexts:
        raise ValueError(f"kube context {context!r} is not in the host kubeconfig")
    name = contexts[context][0].get("cluster")
    if name not in clusters:
        raise ValueError(f"kube context {context!r} names cluster {name!r}, which the host kubeconfig lacks")
    cluster, path = clusters[name]
    server = cluster.get("server")
    if not isinstance(server, str):
        raise ValueError(f"cluster {name!r} has no server")
    out: Dict[str, Any] = {"server": server}
    if cluster.get("certificate-authority-data"):
        out["certificate-authority-data"] = str(cluster["certificate-authority-data"])
    elif cluster.get("certificate-authority"):
        ca = Path(str(cluster["certificate-authority"])).expanduser()
        ca = ca if ca.is_absolute() else path.parent / ca
        try:
            out["certificate-authority-data"] = base64.b64encode(ca.read_bytes()).decode()
        except OSError as exc:
            raise ValueError(f"cannot read the CA file of cluster {name!r}: {exc.__class__.__name__}") from None
    return out


def api_host(server: str) -> str:
    """The apiserver host name; the gateway tunnels port 443 only."""
    parts = urlsplit(server)
    if parts.scheme != "https" or not parts.hostname or parts.port not in (None, 443):
        raise ValueError(f"the apiserver {server!r} must be https on port 443 to be reached through the gateway")
    return parts.hostname.lower()


def issue_token(grant: KubeGrant, context: str, timeout: float) -> str:
    """One token for the context's service account, valid a little longer than the run. A failure is a
    readable error that points at the host login."""
    namespace, account = grant.contexts[context]
    cmd = [str(grant.kubectl), "--context", context, "-n", namespace, "create", "token", account,
           f"--duration={int(timeout) + EXTRA_LIFETIME}s"]
    hint = (f"could not issue a Kubernetes token for context {context!r}: log in on the host "
            f"(for example `kubectl --context {context} get ns`) and start again")
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=ISSUE_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{hint} ({exc.__class__.__name__})") from None
    token = done.stdout.strip()
    if done.returncode != 0 or not token:
        reason = (done.stderr.strip().splitlines() or [""])[0][:200]
        raise ValueError(f"{hint}: {reason}" if reason else hint)
    return token


def prepare(grant: KubeGrant, root: Path, timeout: float) -> KubeAccess:
    """Issue the run's tokens and write its kubeconfig (``root/kubeconfig``, mode 0600, tokens only)."""
    clusters, users, contexts, hosts = [], [], [], []
    for i, context in enumerate(sorted(grant.contexts)):
        cluster = _cluster_of(context)
        hosts.append(api_host(cluster["server"]))
        token = issue_token(grant, context, timeout)
        clusters.append({"name": f"cluster{i}", "cluster": cluster})
        users.append({"name": f"run{i}", "user": {"token": token}})
        contexts.append({"name": context, "context": {"cluster": f"cluster{i}", "user": f"run{i}",
                                                      "namespace": grant.contexts[context][0]}})
    config = {"apiVersion": "v1", "kind": "Config", "current-context": contexts[0]["name"],
              "clusters": clusters, "users": users, "contexts": contexts}
    path = root / "kubeconfig"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle)
    return KubeAccess(path, grant.kubectl, tuple(dict.fromkeys(hosts)))
