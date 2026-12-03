# Egress of the cloner container — plan

Status: **PLAN + TESTS ONLY. Nothing here is installed.** Until it is, the README says
"НЕ деплоить публично" and `test_egress.py::test_readme_warns_...` enforces that.

Residual risk #1: the cloner has network access (it must reach github.com) and clones untrusted
data. Today it can also reach (measured by `tests/sandbox_real/test_egress.py`, which currently
shows these as strict `xfail`):

| Reachable today | Why it matters |
| --- | --- |
| the Docker host through `host-gateway` | any service bound on the host / published port |
| the host's own IP addresses | same, via the LAN address |
| `github.com:80` (any port on any host) | a compromised git process can talk to anything |
| (cloud VMs) `169.254.169.254` | instance credentials: the classic SSRF-to-takeover path |
| (flat networks) RFC1918 neighbours | databases, admin panels, other VMs |

Already closed and guarded by tests: neighbouring containers (icc=false on the clone network,
Docker's bridge isolation for other networks).

## Target policy

From the clone network the cloner may open TCP connections to **public addresses on port 443** and
send DNS queries to **named resolvers only**. Everything else is dropped:
RFC1918 (`10/8`, `172.16/12`, `192.168/16`), CGNAT `100.64/10`, link-local `169.254/16` (metadata),
loopback `127/8`, multicast/reserved `224/3`, and the host itself.

## Why `DOCKER-USER` alone is not enough

`DOCKER-USER` is evaluated in the **FORWARD** path. Traffic from a container to an address that
belongs to the host itself (the bridge gateway, the host's LAN IP, a published port) is **INPUT**,
not FORWARD, and never sees `DOCKER-USER`. So two chains are needed:

1. `DOCKER-USER` (forwarded traffic: internet, metadata, RFC1918 neighbours);
2. `INPUT` (traffic to the host itself).

Both rules are keyed on the **bridge interface**, so the clone network gets a fixed bridge name.

## The rules

Network (compose): `com.docker.network.bridge.name: devpilot-clone0` (today the name is random
`br-<id>`); IPv6 stays disabled on that network (`enable_ipv6` false) and `ip6tables` gets the same
policy as a default-drop for the bridge.

DNS: the container gets explicit resolvers (`dns: [1.1.1.1, 9.9.9.9]` in the spec: a constant in
`sandbox.py`, not configuration) instead of the host's resolver, which on clouds is RFC1918 or
`169.254.x` and would have to be allowed otherwise.

```sh
BR=devpilot-clone0
DNS="1.1.1.1 9.9.9.9"
PRIVATE="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,127.0.0.0/8,224.0.0.0/3"

iptables -N DEVPILOT-CLONE 2>/dev/null || iptables -F DEVPILOT-CLONE
for ns in $DNS; do
  iptables -A DEVPILOT-CLONE -p udp -d $ns --dport 53 -j ACCEPT
  iptables -A DEVPILOT-CLONE -p tcp -d $ns --dport 53 -j ACCEPT
done
iptables -A DEVPILOT-CLONE -d $PRIVATE -j DROP
iptables -A DEVPILOT-CLONE -p tcp --dport 443 -j ACCEPT
iptables -A DEVPILOT-CLONE -j DROP

# forwarded traffic leaving the clone bridge (not bridge-internal: icc=false covers that)
iptables -C DOCKER-USER -i $BR ! -o $BR -j DEVPILOT-CLONE 2>/dev/null \
  || iptables -I DOCKER-USER 1 -i $BR ! -o $BR -j DEVPILOT-CLONE
# traffic to the host itself
iptables -C INPUT -i $BR -j DROP 2>/dev/null || iptables -I INPUT 1 -i $BR -j DROP
```

(Only packets entering the host FROM the clone bridge are matched, so return traffic of allowed
connections (it enters from the outside interface) is untouched. DNS to a resolver on the host
itself is deliberately not allowed: the INPUT drop covers it.)

Persistence: a systemd unit `devpilot-egress.service` (`After=docker.service`,
`PartOf=docker.service`) re-applies the script on boot and on every Docker restart; the script is
idempotent (`-C` before `-I`, flush-and-refill of the dedicated chain).

Docker Desktop (dev machines): the rules would live inside its VM and cannot be installed from
the host. Dev keeps the unfiltered network and the README warning stays accurate for it; the
filter is a **Linux-server** control, verified on a Linux runner.

## Limits of this design (be honest about them)

- "Public address, port 443" still allows `evil.example:443`. A compromised `git` can exfiltrate to
  any HTTPS host. Tightening that means an **egress proxy with a domain allowlist**
  (`github.com`, `codeload.github.com`, `objects.githubusercontent.com`) as the *only* reachable
  address, or the GitHub IP ranges from `api.github.com/meta` refreshed by a timer. Recommended as
  the next step, not required for closing risk #1 as the user stated it.
- IMDSv2 hop limit 1 and "metadata disabled for the instance role" are *additional* cloud-side
  mitigations; do both. They do not replace the filter.
- Rules protect the clone network only. The analyzer has `network_mode: none` already.

## Test plan (`apps/api/tests/sandbox_real/test_egress.py`)

Written, running, **expected red** where the hole is real:

| Test | Today | After the rules |
| --- | --- | --- |
| cloner → host via `host-gateway` | strict xfail (reaches it) | must pass |
| cloner → host's own IP | strict xfail (reaches it) | must pass |
| cloner → `169.254.169.254` | loud skip locally (no IMDS); runs on cloud runners | must pass |
| cloner → `github.com:80` | strict xfail | must pass |
| cloner → neighbour on its network / on another network | pass (guards) | keep passing |
| cloner → `github.com:443`, DNS | pass | **must keep passing** |
| README warns "НЕ деплоить публично" | pass (flag False) | flips with `EGRESS_FILTER_IMPLEMENTED` |

Every blocked target has a **positive control** (the same probe from a plain container must
connect), otherwise the test fails instead of reporting a vacuous "blocked".

Not yet decided / needs the owner: where the rules are installed in CI so the "after" column can
be proven on ubuntu-latest (a job that runs the script with `sudo` before `pytest -m docker`) —
this plan does not add that job, because adding it is the deployment step.

## Acceptance (to remove the README warning)

1. `devpilot-clone0` bridge name + `dns` constant merged; script and unit reviewed.
2. On a Linux host with the rules installed: all tests above pass, the three `xfail` markers are
   removed (strict xfail forces this) and `EGRESS_FILTER_IMPLEMENTED = True`.
3. The same suite passes on a **cloud VM** (metadata test not skipped).
4. Restarting `docker` and rebooting the host keeps the rules (checked by the same suite).
