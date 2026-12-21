# SRT grants — implementation plan

Status: P0 (this documentation), P1 (skills under SRT) and P2 (extra read-only paths) are done. P3 (kube) is done. The design lives in
[agent-runtime.md](agent-runtime.md#srt-grants) and
[fleet-config.md](fleet-config.md#sandbox-grants). cc-tasks integration (P4) is separate
and outside this repository.

## Rules for every phase

- New grants take effect in `srt_settings` and apply to every SRT runtime. Only `--plugin-dir` is Claude-specific.
- Credentials (host kubeconfig, OAuth, k8s token) never reach a sandbox-readable path or any record.
- Read-only comes from the OS (SRT) or server RBAC, not from prompts or tool lists.
- The nine retained safety patches stay. A role without the new fields behaves as before.
- No test connects to a real cluster or external network. Real-SRT tests use `BLAST_TEST_SRT`.
- `uv run pytest` is green at the end of each phase. Nothing is pushed.

## P1 — skills under SRT

**Steps**
1. `prepare` builds `role_plugin` as before and copies it to `<root>/plugin`. The run root, not scratch, holds it.
2. Add the path to `allowRead`, not to `allowWrite`. Carry it on `Launch`/ctx so `build_command` can see it.
3. Claude `build_command` passes `--plugin-dir <root>/plugin` under SRT. It still passes no hook and no settings.

**Acceptance**
- Unit: the SRT command has `--plugin-dir <root>/plugin`; the path is in `allowRead` and not in `allowWrite`; a role without skills gets no flag.
- Real SRT: `Skill` lists `blast:<name>`.

## P2 — extra read-only paths

**Steps**
1. Add `reads` to the profile fields and the permission snapshot (classes only). `reads` can only narrow.
2. Add `sandbox` to `project.json`, with `blast set` to write and clear it.
3. Merge profile and project in `blast.policy.resolve`/launch. Fail naming the missing side when a profile lists a class the project lacks, or the project declares a class no profile lists; a role without `reads` is unchanged.
4. `srt_settings` adds each path and its git directories (`_git_dirs`) to `allowRead` and `denyWrite`.
5. Extend the launch probe: each path is readable and not writable. List the paths in the prompt.
6. Reject non-existent paths and paths that overlap `BLAST_HOME`, the user home, login files or the Keychain, checked both ways.

**Acceptance**
- Unit: each rejection above, the one-sided declaration, and the set/clear commands.
- Real SRT: a read succeeds and a write fails with `Operation not permitted`.

## P3 — read-only Kubernetes

**Steps**
1. Allow `kube` in the SRT network check (`engine.py`), keeping the gateway-only default. `_srt_enforcement` counts it as enforced only with the gateway and contexts both present.
2. Per run, the host issues a token with `kubectl --context <ctx> -n <ns> create token <sa> --duration=<timeout+60s>`. A timeout applies. Failure becomes a readable start error that points at the host login.
3. Build a static kubeconfig in the run root from the context's server and CA only (file or inline data). Never copy the user section. Point `KUBECONFIG` at it, read-only.
4. Add `CONNECT host:443` pass-through to the auth gateway for the allowed hosts. Other `CONNECT` stays refused. Add those hosts to `allowedDomains` and to the launch record (hosts, never tokens).
5. Add the configured `kubectl` to the `process_exec` allowlist.
5a. `sandbox.kube` follows the same rule as `sandbox.reads`: a profile with `network: kube` and no project `kube` fails the start and names what is missing; a project `kube` that no profile in the fleet lists is a config error; a role without `kube` is unchanged.
6. Probe: a direct non-allowed connection is refused; an allowed `CONNECT` works.

**Gateway authentication.** SRT sets `HTTPS_PROXY` itself, without credentials, and its `NO_PROXY` includes `localhost`. The generated kubeconfig therefore writes `proxy-url: http://run:<run token>@localhost:<port>` for every cluster. A real `kubectl` ignores `NO_PROXY` for `proxy-url` and sends `Proxy-Authorization: Basic` on `CONNECT`. The gateway accepts it (password = run token, constant-time compare) and keeps the allow-list and port 443 limit. The token lives only in the run-root kubeconfig (mode 0600). An opt-in test (`BLAST_TEST_KUBECTL`) runs a real `kubectl` through the gateway to a local TLS fake apiserver.

**Acceptance**
- Unit: a fake `kubectl` script for issuance and failure; several kubeconfig fixtures; a search of run records and board events finds no token.
- End to end: a local fake apiserver and fake `CONNECT` target. No real cluster.

## Risks

| # | Risk | Status | Check |
| --- | --- | --- | --- |
| 1 | A read-only `--plugin-dir` may not be enough; Claude may need to write a plugin cache | Assumed | Real-SRT test; if it fails, look at scratch and home write needs |
| 2 | `build_command` has no run root (`runtimes.py`; the root is only in `isolation.py`) | Measured gap | Store the plugin path on `Launch`/ctx in `prepare` |
| 3 | SRT may filter `host:443` before the gateway port sees `CONNECT` | Assumed | Fake `CONNECT` target under real SRT, with the host in `allowedDomains` |
| 4 | `kubectl` may ignore `HTTPS_PROXY`; DNS and certificate paths (`/etc/ssl`) may be unreadable | Assumed | Fake apiserver with self-signed TLS, real `kubectl`, real SRT |
| 5 | Token issuance needs a live host login that can prompt or expire | Works on the host; not implemented | Timeout, readable error, fake-`kubectl` unit tests |
| 6 | The host kubeconfig has `certificate-authority` files or `-data`; contexts may use exec users | Assumed | Fixtures for each; read the cluster section only |
| 7 | The SRT network check rejects `kube` today (`engine.py`) | Measured blocker | Failing test first: `[model, board, kube]` accepted under SRT |
| 8 | The snapshot records through `asdict` and must hold no secrets | Measured | Test that no token appears in records |
| 9 | The overlap check could block only a grant that contains a protected path, not one inside it (such as `~/.ssh/x`) | Fixed in P2 | `_overlaps` checks both directions for the grant and its git directories; the user home is refused only as a grant's child |
| 10 | Profiles are agent-editable, project resources are not; class names must map to fixed project keys | Design dependency | A profile class missing from the project fails the start and names it |
| 11 | Only Claude SRT is qualified for the read-only Explorer | Assumed | Grants apply to the SRT runtimes already supported; confirm with the lead |
