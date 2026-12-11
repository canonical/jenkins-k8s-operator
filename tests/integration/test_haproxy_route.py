# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Integration tests for the jenkins-k8s haproxy-route relation.

The combined HAProxy+agent test serves agent discovery through
gateway-api-integrator (GAI, Gateway API) instead of Traefik: Jenkins' native
haproxy-route stays directly integrated with the HAProxy offer for the browser
route, while agent-discovery-ingress is served by a GAI Gateway. LXD machine
agents have no return route to the cluster's LoadBalancer pool, so the test
routes them through a temporary raw-TCP forwarder on the host's LXD bridge
address (see the lxd_agent_route fixture).
"""

import asyncio
import ipaddress
import json
import logging
import shlex
import subprocess  # nosec B404
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator

import kubernetes.client
import kubernetes.config
import pytest
import pytest_asyncio
import requests
from juju.application import Application
from juju.model import Model
from juju.unit import Unit
from pytest_operator.plugin import OpsTest
from requests_toolbelt.adapters.host_header_ssl import HostHeaderSSLAdapter

from .constants import (
    MACHINE_CONTROLLER_NAME,
    AgentRoute,
    ServerRoute,
    expected_jenkins_prefix,
)
from .helpers import assert_job_success, get_model_unit_addresses
from .types_ import KeycloakOIDCMetadata

logger = logging.getLogger(__name__)

EXTERNAL_HOSTNAME = "jenkins.internal"
SPOE_EXTERNAL_HOSTNAME = "jenkins-spoe.internal"
HAPROXY_ROUTE_RELATION = "haproxy-route"
SELF_SIGNED_CERTIFICATES_APP_NAME = "self-signed-certificates"
# gateway-api-integrator (GAI) serves agent-discovery-ingress in this lane
# instead of Traefik: no ingress-configurator and no Traefik are involved.
GAI_APPLICATION_NAME = "gai-agent-ingress"
GAI_CHANNEL = "1/stable"
GAI_REVISION = 196
GAI_GATEWAY_CLASS = "ck-gateway"
GAI_EXTERNAL_HOSTNAME = "jenkins-agent.internal"
AGENT_HOSTS_MARKER = "jenkins-gai-agent-route"
FORWARDER_PORT = 80


@dataclass(frozen=True)
class LxdAgentRoute:
    """The test-local route LXD agent machines use to reach the Gateway."""

    bind_ip: str
    bind_port: int
    gateway_vip: str
    hostname: str


_TCP_FORWARDER_SCRIPT = """\
# Raw TCP forwarder: bind_ip:bind_port -> target_ip:target_port.
#
# Forwards the byte stream unchanged so the HTTP Host header, the request path
# and the WebSocket upgrade survive the hop. Standard library only; the test
# fixture starts it as a subprocess and terminates it during teardown.
import socket
import sys
import threading

bind_ip, bind_port = sys.argv[1], int(sys.argv[2])
target_ip, target_port = sys.argv[3], int(sys.argv[4])


def pump(source, destination):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client):
    try:
        upstream = socket.create_connection((target_ip, target_port), timeout=15)
    except OSError:
        client.close()
        return
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pump, args=(upstream, client), daemon=True).start()


listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    listener.bind((bind_ip, bind_port))
except OSError as exc:
    print(f"BIND_FAILED {exc}", flush=True)
    sys.exit(1)
listener.listen(128)
print(f"LISTENING {bind_ip} {bind_port}", flush=True)
while True:
    client, _ = listener.accept()
    threading.Thread(target=handle, args=(client,), daemon=True).start()
"""


def _has_relation(application: Application, endpoint_name: str) -> bool:
    """Return whether the application already has a relation at an endpoint."""
    return any(
        endpoint.name == endpoint_name
        for relation in application.relations
        for endpoint in relation.endpoints
        if endpoint.application_name == application.name
    )


async def _ensure_relation(
    model: Model, application: Application, endpoint_name: str, target: str
) -> None:
    """Create a relation when absent, making each test self-contained."""
    if not _has_relation(application, endpoint_name):
        await model.integrate(f"{application.name}:{endpoint_name}", target)


def _assert_tproxy_sysctl_compatible() -> None:
    """Fail fast when the kernel would martian-drop the TPROXY'd Gateway path.

    tailscaled and similar tools set ``net.ipv4.conf.all.src_valid_mark=1``, which
    makes Cilium's stack-TPROXY (fwmark ``0x200`` -> table 2004 ``local default dev
    lo``) resolve packet sources as local. With ``accept_local=0`` the kernel then
    drops those packets as martian sources (cilium/cilium#46260). The Gateway path
    under test therefore needs ``src_valid_mark=1`` together with
    ``accept_local=1``. This gate only reads sysctls; it never changes them.
    """

    def _read(name: str) -> str:
        return Path(f"/proc/sys/net/ipv4/conf/all/{name}").read_text().strip()

    if _read("src_valid_mark") == "1" and _read("accept_local") != "1":
        pytest.fail(
            "net.ipv4.conf.all.src_valid_mark=1 with accept_local!=1 makes Cilium's "
            "TPROXY Gateway path drop packets as martian sources (cilium/cilium#46260). "
            "Set the runtime value before rerunning (this test never persists sysctl "
            "changes): sudo sysctl -w net.ipv4.conf.all.accept_local=1"
        )


def _host_ipv4_interfaces() -> list[tuple[str, str, ipaddress.IPv4Network]]:
    """Return (interface, address, network) for every IPv4 address on the host."""
    result = subprocess.run(  # nosec B603 B607
        ["ip", "-4", "-j", "addr", "show"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"'ip -4 -j addr show' failed: {result.stderr.strip()}")
    interfaces = []
    for link in json.loads(result.stdout):
        for addr_info in link.get("addr_info", []):
            if addr_info.get("family") != "inet":
                continue
            local = addr_info.get("local")
            # iproute2 spells the JSON key "prefixlen" (no underscore).
            prefix_len = addr_info.get("prefixlen")
            if local is None or prefix_len is None:
                continue
            interfaces.append(
                (
                    link["ifname"],
                    str(local),
                    ipaddress.ip_network(f"{local}/{prefix_len}", strict=False),
                )
            )
    return interfaces


def _discover_bind_ip(agent_ip: str) -> str:
    """Return the host address facing the agent network for the given agent IP.

    The forwarder must bind an address that exists on the test host and that the
    LXD agent machines can reach. The host interface whose network contains the
    agent address is exactly that bridge address.
    """
    interfaces = _host_ipv4_interfaces()
    matches = {
        (ifname, address)
        for ifname, address, network in interfaces
        if ipaddress.ip_address(agent_ip) in network
    }
    if len(matches) != 1:
        pytest.fail(
            f"expected exactly one host interface on agent network {agent_ip}, "
            f"got {sorted(matches)}; host IPv4 interfaces: "
            f"{[(ifname, address, str(network)) for ifname, address, network in interfaces]}"
        )
    ifname, address = matches.pop()
    logger.info("phase=lxd_bind_ip agent_ip=%s interface=%s bind_ip=%s", agent_ip, ifname, address)
    return address


def _assert_bind_ip_safe(bind_ip: str) -> None:
    """Never bind a wildcard address or the host's upstream address.

    The validated topology binds the forwarder to the LXD-facing bridge address
    only: a wildcard bind would expose it on the physical network, and the host
    upstream address (e.g. 10.201.0.3) must stay untouched.
    """
    if ipaddress.ip_address(bind_ip).is_unspecified:
        pytest.fail(f"forwarder must not bind the wildcard address {bind_ip!r}")
    default_route = subprocess.run(  # nosec B603 B607
        ["ip", "-4", "route", "show", "default"], capture_output=True, text=True, check=False
    )
    if default_route.returncode != 0:
        return
    parts = default_route.stdout.split()
    if "src" not in parts:
        return
    upstream_src = parts[parts.index("src") + 1]
    if bind_ip == upstream_src:
        pytest.fail(
            f"forwarder must not bind the host upstream address {upstream_src!r}; "
            "bind the LXD-facing bridge address only"
        )


def _assert_no_apache_conflict() -> None:
    """Verify apache2 (a common :80 occupant) is not active.

    Port occupancy itself is checked by the forwarder's own bind: the listener
    only starts serving after a successful bind, and BIND_FAILED distinguishes
    "address already in use" from permission errors.
    """
    apache: subprocess.CompletedProcess[str] | None = None
    try:
        apache = subprocess.run(  # nosec B603 B607
            ["systemctl", "is-active", "apache2"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        apache = None
    if apache is not None and apache.returncode == 0 and apache.stdout.strip() == "active":
        pytest.fail(
            "apache2 is active and would conflict with the test forwarder on :80; stop it "
            "before rerunning (this test never stops services)"
        )


def _bind_requires_privilege(port: int) -> bool:
    """Return whether binding the port requires elevated privileges.

    Ports below ``net.ipv4.ip_unprivileged_port_start`` need
    CAP_NET_BIND_SERVICE. The kernel threshold is read read-only; fall back to
    the traditional 1024 when the file is unavailable.
    """
    try:
        threshold = int(Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text().strip())
    except (OSError, ValueError):
        threshold = 1024
    return port < threshold


def _start_forwarder(
    tmp_path: Path, bind_ip: str, port: int, gateway_vip: str
) -> subprocess.Popen[str]:
    """Start the raw-TCP forwarder subprocess and confirm it is listening.

    Binding a privileged port (e.g. 80) needs CAP_NET_BIND_SERVICE, so the
    forwarder runs through passwordless sudo when the port is privileged. sudo
    execs the interpreter, so teardown terminates the forwarder directly. The
    forwarder prints LISTENING only after a successful bind, which is also the
    authoritative port-availability check.
    """
    script = tmp_path / "gateway_tcp_forwarder.py"
    script.write_text(_TCP_FORWARDER_SCRIPT, encoding="utf-8")
    command = [sys.executable, str(script), bind_ip, str(port), gateway_vip, str(port)]
    if _bind_requires_privilege(port):
        command = ["sudo", "-n", *command]
    process = subprocess.Popen(  # nosec B603
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    first_line = process.stdout.readline() if process.stdout is not None else ""
    if not first_line.startswith("LISTENING"):
        try:
            _, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            _, stderr = process.communicate()
        pytest.fail(
            f"Gateway forwarder failed to start on {bind_ip}:{port}: "
            f"{first_line.strip()!r} {(stderr or '').strip()!r}"
        )
    logger.info(
        "phase=gateway_forwarder listening=%s:%s target=%s:%s", bind_ip, port, gateway_vip, port
    )
    return process


def _stop_forwarder(process: subprocess.Popen[str]) -> None:
    """Terminate the forwarder subprocess, escalating to kill if needed."""
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


async def _add_agent_hosts_entry(
    ops_test: OpsTest, machine_model: Model, unit: Unit, bind_ip: str
) -> None:
    """Map the dedicated agent hostname to the forwarder on one agent unit.

    The agent units live on the machine-model controller, so the juju ssh calls
    target it explicitly instead of relying on the current controller context.
    /etc/hosts is root-owned, so the write runs through passwordless sudo.
    """
    entry = f"{bind_ip} {GAI_EXTERNAL_HOSTNAME} # {AGENT_HOSTS_MARKER}"
    quoted = shlex.quote(entry)
    write_command = shlex.quote(
        f"grep -qF {quoted} /etc/hosts || printf '%s\\n' {quoted} >> /etc/hosts"
    )
    model_target = ["-m", f"{MACHINE_CONTROLLER_NAME}:{machine_model.name}"]
    ret, _, stderr = await ops_test.juju(
        "ssh", *model_target, unit.name, f"sudo -n sh -c {write_command}"
    )
    assert ret == 0, f"failed to add hosts entry on {unit.name}: {stderr}"
    ret, stdout, stderr = await ops_test.juju(
        "ssh", *model_target, unit.name, f"getent hosts {GAI_EXTERNAL_HOSTNAME}"
    )
    assert ret == 0 and bind_ip in stdout, (
        f"{GAI_EXTERNAL_HOSTNAME} does not resolve to {bind_ip} on {unit.name}: "
        f"{stdout!r} {stderr}"
    )
    logger.info("phase=agent_hosts unit=%s entry=%r", unit.name, entry)


async def _remove_agent_hosts_entry(ops_test: OpsTest, machine_model: Model, unit: Unit) -> None:
    """Remove the marker-tagged hosts entry from one agent unit (best effort)."""
    ret, _, stderr = await ops_test.juju(
        "ssh",
        "-m",
        f"{MACHINE_CONTROLLER_NAME}:{machine_model.name}",
        unit.name,
        f"sudo -n sed -i '\\|{AGENT_HOSTS_MARKER}|d' /etc/hosts",
    )
    if ret != 0:
        logger.warning("failed to remove hosts marker from %s: %s", unit.name, stderr)


def _get_gateway_ip_address(
    custom_api: kubernetes.client.CustomObjectsApi, namespace: str, name: str
) -> str | None:
    """Return the IPAddress advertised in a Gateway resource status, if any."""
    try:
        gateway = custom_api.get_namespaced_custom_object(
            group="gateway.networking.k8s.io",
            version="v1",
            namespace=namespace,
            plural="gateways",
            name=name,
        )
    except kubernetes.client.ApiException as exc:
        if exc.status == 404:
            return None
        raise
    for address in (gateway.get("status") or {}).get("addresses") or []:
        if address.get("type") == "IPAddress" and address.get("value"):
            return str(address["value"])
    return None


async def _published_ingress_url(ops_test: OpsTest, unit: Unit) -> str | None:
    """Return the URL the provider published on the agent-discovery relation."""
    ret, stdout, stderr = await ops_test.juju("show-unit", "--format", "json", unit.name)
    assert ret == 0, f"juju show-unit failed for {unit.name}: {stderr}"
    for relation_info in json.loads(stdout)[unit.name].get("relation-info", []):
        if relation_info.get("endpoint") != "agent-discovery-ingress":
            continue
        ingress_raw = (relation_info.get("application-data") or {}).get("ingress")
        if ingress_raw:
            return str(json.loads(ingress_raw)["url"])
    return None


@pytest_asyncio.fixture(scope="module", name="gai_agent_ingress")
async def gai_agent_ingress_fixture(model: Model) -> Application:
    """Deploy gateway-api-integrator (GAI) serving agent discovery via a Gateway.

    GAI replaces Traefik in this lane. The Jenkins charm relates to GAI's
    ``gateway`` endpoint (ingress interface) through ``agent-discovery-ingress``.
    The Gateway uses the cluster's ``ck-gateway`` GatewayClass; HTTPS enforcement
    is off so the published URL is plain HTTP on port 80, and the dedicated
    external hostname gives agents a stable name to resolve through the test's
    local forwarder instead of the cluster VIP. GAI can briefly block while the
    relation races its app-data publication before recovering to active, so this
    wait tolerates transient states and the VIP fixture gates on the real
    Gateway address.
    """
    gai = await model.deploy(
        "gateway-api-integrator",
        channel=GAI_CHANNEL,
        revision=GAI_REVISION,
        trust=True,
        config={
            "gateway-class": GAI_GATEWAY_CLASS,
            "enforce-https": False,
            "external-hostname": GAI_EXTERNAL_HOSTNAME,
        },
        application_name=GAI_APPLICATION_NAME,
    )
    await model.wait_for_idle(
        apps=[gai.name],
        status="active",
        timeout=20 * 60,
        idle_period=30,
    )
    return gai


@pytest_asyncio.fixture(scope="module", name="gateway_vip")
async def gateway_vip_fixture(
    model: Model, gai_agent_ingress: Application, kube_config: str
) -> str:
    """Discover the VIP the cluster load balancer assigned to the GAI Gateway."""
    kubernetes.config.load_kube_config(config_file=kube_config)
    custom_api = kubernetes.client.CustomObjectsApi()
    deadline = time.monotonic() + 5 * 60
    while True:
        vip = _get_gateway_ip_address(custom_api, model.name, gai_agent_ingress.name)
        if vip:
            logger.info(
                "phase=gateway_vip gateway=%s namespace=%s vip=%s",
                gai_agent_ingress.name,
                model.name,
                vip,
            )
            return vip
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Gateway {gai_agent_ingress.name!r} in namespace {model.name!r} received no "
                "IPAddress within 300s. Check 'kubectl get gateway -n <model> <gateway>' "
                "status conditions and the gateway-api-integrator unit status."
            )
        await asyncio.sleep(5)


@pytest_asyncio.fixture(scope="function", name="lxd_agent_route")
async def lxd_agent_route_fixture(
    ops_test: OpsTest,
    tmp_path: Path,
    machine_model: Model,
    jenkins_machine_agents: Application,
    gateway_vip: str,
) -> AsyncGenerator[LxdAgentRoute, None]:
    """Route LXD agents to the Gateway VIP through a temporary host forwarder.

    The LXD machine network has no return route to the cluster's LoadBalancer
    pool, so agents cannot reach the Gateway VIP directly. The validated
    accommodation starts a raw-TCP forwarder on the host's LXD-facing bridge
    address (the agents' next hop) that forwards to the dynamically discovered
    Gateway VIP, preserving HTTP Host headers and paths byte for byte. Each
    agent unit resolves the dedicated external hostname to that bridge address
    through /etc/hosts, added and removed within this fixture's lifecycle.

    The forwarder is a test-only subprocess and the hosts mappings are removed
    during teardown even when the test fails; nothing is persisted and no
    sysctl, package or service state is changed. The bind address is discovered
    from the host interfaces (never a wildcard, never the host upstream
    address); apache2 must not be active, and the forwarder's own bind is the
    authoritative port-availability check. Binding the privileged port 80 runs
    the forwarder through passwordless sudo; the /etc/hosts writes run through
    passwordless sudo on the agent machines.
    """
    _assert_tproxy_sysctl_compatible()
    agent_ips = await get_model_unit_addresses(machine_model, jenkins_machine_agents.name)
    assert agent_ips, f"no unit addresses found for {jenkins_machine_agents.name}"
    bind_ip = _discover_bind_ip(agent_ips[0])
    _assert_bind_ip_safe(bind_ip)
    _assert_no_apache_conflict()
    forwarder = _start_forwarder(tmp_path, bind_ip, FORWARDER_PORT, gateway_vip)
    try:
        for unit in jenkins_machine_agents.units:
            await _add_agent_hosts_entry(ops_test, machine_model, unit, bind_ip)
        yield LxdAgentRoute(
            bind_ip=bind_ip,
            bind_port=FORWARDER_PORT,
            gateway_vip=gateway_vip,
            hostname=GAI_EXTERNAL_HOSTNAME,
        )
    finally:
        for unit in jenkins_machine_agents.units:
            try:
                await _remove_agent_hosts_entry(ops_test, machine_model, unit)
            except Exception:  # pragma: no cover - teardown must not mask test results
                logger.exception("hosts entry cleanup failed for %s", unit.name)
        _stop_forwarder(forwarder)


@pytest_asyncio.fixture(scope="module", name="self_signed_certificates")
async def self_signed_certificates_fixture(machine_model: Model) -> Application:
    """Deploy self-signed-certificates to the machine model."""
    self_signed_certificates = await machine_model.deploy(
        SELF_SIGNED_CERTIFICATES_APP_NAME,
        channel="1/stable",
    )
    assert isinstance(self_signed_certificates, Application)
    return self_signed_certificates


@pytest_asyncio.fixture(scope="module", name="haproxy")
async def haproxy_fixture(
    machine_model: Model, self_signed_certificates: Application
) -> Application:
    """Deploy HAProxy to the machine model and create an offer for CMR."""
    haproxy = await machine_model.deploy(
        "haproxy",
        channel="2.8/edge",
        config={"external-hostname": EXTERNAL_HOSTNAME},
    )
    await machine_model.integrate(
        f"{haproxy.name}:certificates", f"{self_signed_certificates.name}:certificates"
    )
    await machine_model.wait_for_idle(
        apps=[haproxy.name, self_signed_certificates.name], status="active", timeout=20 * 60
    )
    # Create offer for cross-model relation with jenkins-k8s
    await machine_model.create_offer(
        f"{haproxy.name}:{HAPROXY_ROUTE_RELATION}", HAPROXY_ROUTE_RELATION
    )
    return haproxy


@pytest_asyncio.fixture(scope="module", name="ca_cert_path")
async def ca_cert_path_fixture(
    self_signed_certificates: Application,
    tmp_path_factory: pytest.TempPathFactory,
) -> str:
    """Fetch the self-signed CA certificate and write it to a temp file.

    Used to verify TLS connections against HAProxy's self-signed cert instead
    of disabling certificate verification outright.
    """
    unit = self_signed_certificates.units[0]
    action = await unit.run_action("get-ca-certificate")
    await action.wait()
    ca_certificate = action.results["ca-certificate"]

    ca_cert_file = tmp_path_factory.mktemp("certs") / "ca.pem"
    ca_cert_file.write_text(ca_certificate, encoding="utf-8")
    return str(ca_cert_file)


@pytest_asyncio.fixture(scope="module", name="oauth_integrator")
async def oauth_integrator_fixture(
    machine_model: Model,
    keycloak_oidc_meta: KeycloakOIDCMetadata,
) -> Application:
    """Deploy oauth-external-idp-integrator configured for Keycloak.

    This charm bridges an external OIDC provider (Keycloak) to the oauth
    interface that haproxy-spoe-auth requires. This is a machine charm.
    """
    # Parse well_known_endpoint to extract base URL
    # e.g. http://10.1.2.3:8080/realms/oidc_test/.well-known/openid-configuration
    base_url = keycloak_oidc_meta.well_known_endpoint.rsplit("/.well-known", 1)[0]

    integrator = await machine_model.deploy(
        "oauth-external-idp-integrator",
        channel="latest/edge",
        config={
            "client_id": keycloak_oidc_meta.client_id,
            "client_secret": keycloak_oidc_meta.client_secret,
            "issuer_url": base_url,
            "authorization_endpoint": f"{base_url}/protocol/openid-connect/auth",
            "token_endpoint": f"{base_url}/protocol/openid-connect/token",
            "introspection_endpoint": f"{base_url}/protocol/openid-connect/token/introspect",
            "jwks_endpoint": f"{base_url}/protocol/openid-connect/certs",
            "userinfo_endpoint": f"{base_url}/protocol/openid-connect/userinfo",
            "scope": "openid email profile",
        },
    )
    await machine_model.wait_for_idle(apps=[integrator.name], status="blocked", timeout=20 * 60)
    return integrator


@pytest_asyncio.fixture(scope="module", name="haproxy_spoe_auth")
async def haproxy_spoe_auth_fixture(
    machine_model: Model,
    oauth_integrator: Application,
) -> Application:
    """Deploy haproxy-spoe-auth configured for the SPOE hostname.

    The hostname config MUST match Jenkins' external-hostname for the
    SPOE protection to apply to the correct backend. This is a machine charm.
    """
    spoe_auth = await machine_model.deploy(
        "haproxy-spoe-auth",
        channel="latest/edge",
        config={"hostname": SPOE_EXTERNAL_HOSTNAME},
    )
    # haproxy-spoe-auth requires oauth relation (optional: false)
    await machine_model.integrate(f"{spoe_auth.name}:oauth", f"{oauth_integrator.name}:oauth")
    await machine_model.wait_for_idle(
        apps=[oauth_integrator.name], status="active", timeout=20 * 60
    )
    # haproxy-spoe-auth also requires the spoe-auth relation (wired in the
    # haproxy_with_spoe fixture); until then it stays blocked, so only wait
    # for the oauth side to settle here.
    await machine_model.wait_for_idle(
        apps=[spoe_auth.name],
        status="blocked",
        timeout=20 * 60,
    )
    return spoe_auth


@pytest_asyncio.fixture(scope="module", name="haproxy_with_spoe")
async def haproxy_with_spoe_fixture(
    machine_model: Model,
    haproxy: Application,
    haproxy_spoe_auth: Application,
) -> Application:
    """Deploy HAProxy and wire up the SPOE auth chain on the machine model.

    Creates the full chain (all on machine model):
    haproxy -> spoe-auth -> haproxy-spoe-auth -> oauth -> oauth-integrator -> Keycloak

    Reuses the same haproxy deployment as the `haproxy` fixture (module-scoped)
    instead of deploying a second haproxy + self-signed-certificates pair.
    """
    # Point haproxy at the SPOE-protected hostname (must match haproxy-spoe-auth's
    # hostname config for SPOE to apply to the correct backend).
    await haproxy.set_config({"external-hostname": SPOE_EXTERNAL_HOSTNAME})
    # Wire haproxy to haproxy-spoe-auth via spoe-auth relation
    await machine_model.integrate(
        f"{haproxy.name}:spoe-auth", f"{haproxy_spoe_auth.name}:spoe-auth"
    )
    await machine_model.wait_for_idle(
        apps=[haproxy.name, haproxy_spoe_auth.name],
        status="active",
        timeout=20 * 60,
    )
    return haproxy


@pytest.mark.abort_on_fail
async def test_haproxy_route_serves_jenkins(
    model: Model,
    application: Application,
    haproxy: Application,
    machine_model: Model,
    ca_cert_path: str,
):
    """
    arrange: deploy haproxy on machine model and set jenkins external-hostname.

    act: relate jenkins-k8s and haproxy via CMR on haproxy-route, wait for idle.
    assert: HAProxy serves Jenkins for the configured Host header.
    """
    await application.set_config({"external-hostname": EXTERNAL_HOSTNAME})

    # Cross-model relation: k8s model (jenkins) -> machine model (haproxy).
    await _ensure_relation(
        model,
        application,
        HAPROXY_ROUTE_RELATION,
        f"{MACHINE_CONTROLLER_NAME}:admin/{machine_model.name}.{HAPROXY_ROUTE_RELATION}",
    )
    await machine_model.wait_for_idle(apps=[haproxy.name], wait_for_active=True, timeout=20 * 60)
    await model.wait_for_idle(apps=[application.name], wait_for_active=True, timeout=20 * 60)

    haproxy_ip = (await get_model_unit_addresses(machine_model, haproxy.name))[0]
    # HAProxy is fronted by TLS (self-signed-certificates relation), so plain HTTP
    # requests are redirected (302) to HTTPS. Query HTTPS directly, verifying
    # against the deployment's own self-signed CA certificate. The cert is issued
    # for EXTERNAL_HOSTNAME, not the raw IP, so HostHeaderSSLAdapter is used to
    # verify the Host header against the cert instead of the connection IP.
    session = requests.Session()
    session.mount("https://", HostHeaderSSLAdapter())
    response = session.get(
        f"https://{haproxy_ip}",
        headers={"Host": EXTERNAL_HOSTNAME},
        timeout=30,
        allow_redirects=False,
        verify=ca_cert_path,
    )
    # Jenkins' own security realm answers (no SPOE in this tier): unauthenticated
    # access returns 403 with the Jenkins auth page, or 200 if a login page is served.
    assert response.status_code in (200, 403), (
        f"unexpected status {response.status_code}: {response.text[:200]}"
    )
    assert "jenkins" in response.text.lower() or "Authentication required" in response.text


@pytest.mark.abort_on_fail
async def test_haproxy_spoe_redirects_to_oidc(
    model: Model,
    application: Application,
    haproxy_with_spoe: Application,
    machine_model: Model,
    keycloak_oidc_meta: KeycloakOIDCMetadata,
    ca_cert_path: str,
):
    """
    arrange: deploy full SPOE auth stack (haproxy + haproxy-spoe-auth +
             oauth-integrator + keycloak) and jenkins with external-hostname.

    act: relate jenkins-k8s to haproxy via CMR on haproxy-route, send unauthenticated request.

    assert: HAProxy redirects to Keycloak OIDC login (302 to /realms/.../auth).
    """
    # Configure Jenkins with the SPOE-protected hostname
    await application.set_config({"external-hostname": SPOE_EXTERNAL_HOSTNAME})

    # Cross-model relation: k8s model (jenkins) -> machine model (haproxy).
    await _ensure_relation(
        model,
        application,
        HAPROXY_ROUTE_RELATION,
        f"{MACHINE_CONTROLLER_NAME}:admin/{machine_model.name}.{HAPROXY_ROUTE_RELATION}",
    )
    await machine_model.wait_for_idle(
        apps=[haproxy_with_spoe.name], wait_for_active=True, timeout=20 * 60
    )
    await model.wait_for_idle(apps=[application.name], wait_for_active=True, timeout=20 * 60)

    haproxy_ip = (await get_model_unit_addresses(machine_model, haproxy_with_spoe.name))[0]

    # HAProxy is fronted by TLS (self-signed-certificates relation); query HTTPS
    # directly, verifying against the deployment's own self-signed CA
    # certificate. The cert is issued for SPOE_EXTERNAL_HOSTNAME, not the raw
    # IP, so HostHeaderSSLAdapter is used to verify the Host header against the
    # cert instead of the connection IP. The 302 we assert on is the
    # SPOE->OIDC redirect, not a plain HTTP->HTTPS upgrade redirect.
    session = requests.Session()
    session.mount("https://", HostHeaderSSLAdapter())
    response = session.get(
        f"https://{haproxy_ip}",
        headers={"Host": SPOE_EXTERNAL_HOSTNAME},
        timeout=30,
        allow_redirects=False,  # Don't follow redirects - we want to see the 302
        verify=ca_cert_path,
    )

    # SPOE auth redirects unauthenticated requests to OIDC provider
    # Expected: 302 redirect to Keycloak's authorization endpoint
    assert response.status_code == 302, (
        f"Expected 302 redirect to OIDC, got {response.status_code}: {response.text[:200]}"
    )

    location = response.headers.get("Location", "")
    # Verify redirect is to Keycloak (the OIDC provider)
    # Location should contain the Keycloak realm's auth endpoint
    assert keycloak_oidc_meta.realm in location or "openid-connect/auth" in location, (
        f"Expected redirect to Keycloak OIDC, got Location: {location}"
    )


@pytest.mark.abort_on_fail
async def test_haproxy_server_and_gateway_agent_discovery(
    model: Model,
    application: Application,
    haproxy_with_spoe: Application,
    gai_agent_ingress: Application,
    lxd_agent_route: LxdAgentRoute,
    jenkins_machine_agents: Application,
    machine_model: Model,
    ca_cert_path: str,
    jenkins_client_for,
    ops_test: OpsTest,
):
    """Verify HAProxy serves the Jenkins UI while GAI serves agent discovery.

    Jenkins' native haproxy-route stays directly integrated with the HAProxy
    offer (browser route behind SPOE/OIDC), the cross-model agent offer is
    preserved, and agent-discovery-ingress is served by gateway-api-integrator
    instead of Traefik. Agents reach the Gateway through the lxd_agent_route
    forwarder because the LXD machine network has no return route to the
    cluster VIP pool.
    """
    await application.set_config({"external-hostname": SPOE_EXTERNAL_HOSTNAME})

    # Cross-model relation: k8s model (jenkins) -> machine model (haproxy).
    await _ensure_relation(
        model,
        application,
        HAPROXY_ROUTE_RELATION,
        f"{MACHINE_CONTROLLER_NAME}:admin/{machine_model.name}.{HAPROXY_ROUTE_RELATION}",
    )
    # Agent discovery through GAI's gateway endpoint (ingress interface).
    await _ensure_relation(
        model, application, "agent-discovery-ingress", f"{gai_agent_ingress.name}:gateway"
    )
    # Cross-model agent offer, established only after the forwarder and the
    # agent /etc/hosts mappings are in place so the first agent connection
    # already resolves through the Gateway route.
    await _ensure_relation(
        model, application, "agent", f"{MACHINE_CONTROLLER_NAME}:admin/{machine_model.name}.agent"
    )

    await model.wait_for_idle(
        apps=[application.name, gai_agent_ingress.name],
        wait_for_active=True,
        timeout=20 * 60,
    )
    await machine_model.wait_for_idle(
        apps=[haproxy_with_spoe.name], wait_for_active=True, timeout=20 * 60
    )
    # The agent application can still be in maintenance while the CMR is
    # established. Do not enqueue a Jenkins job until its units are active;
    # otherwise Jenkins reports all nodes offline while the charm is installing.
    await machine_model.wait_for_idle(
        apps=[jenkins_machine_agents.name],
        status="active",
        idle_period=30,
        timeout=20 * 60,
        check_freq=5,
    )

    # Jenkins serves the UI and the agent protocol from one global prefix. With
    # haproxy-route as the server route and a path-routed agent route, the agent
    # route defines that prefix, and the charm publishes it to haproxy-route so
    # the server route still reaches Jenkins. GAI matches the same PathPrefix
    # without a rewrite filter, so the prefix survives end to end.
    topology = (ServerRoute.HAPROXY, AgentRoute.PATH)
    prefix = expected_jenkins_prefix(model.name, application.name, topology)

    # The charm must publish the GAI hostname URL (not the pod-IP fallback) to
    # agents: the dedicated external-hostname with enforce-https=false makes GAI
    # publish http://jenkins-agent.internal/<prefix>, which agents resolve
    # through the forwarder.
    published_url = await _published_ingress_url(ops_test, application.units[0])
    assert published_url == f"http://{GAI_EXTERNAL_HOSTNAME}{prefix}", (
        f"expected the GAI hostname URL http://{GAI_EXTERNAL_HOSTNAME}{prefix}, "
        f"got {published_url!r}"
    )

    haproxy_ip = (await get_model_unit_addresses(machine_model, haproxy_with_spoe.name))[0]
    session = requests.Session()
    session.mount("https://", HostHeaderSSLAdapter())
    server_response = session.get(
        f"https://{haproxy_ip}{prefix}",
        headers={"Host": SPOE_EXTERNAL_HOSTNAME},
        timeout=30,
        allow_redirects=False,
        verify=ca_cert_path,
    )
    assert server_response.status_code == 302, (
        f"Expected 302 redirect to OIDC at {prefix}, got {server_response.status_code}: "
        f"{server_response.text[:200]}"
    )
    location = server_response.headers.get("Location", "")
    assert "openid-connect/auth" in location, (
        f"Expected the SPOE OIDC redirect, got Location: {location}"
    )

    # The agent route serves the JNLP jar without OIDC (SPOE fronts the HAProxy
    # browser route only) and preserves the prefix: fetch it through the
    # forwarder exactly like the LXD agents do.
    jar_response = requests.get(
        f"http://{lxd_agent_route.bind_ip}:{lxd_agent_route.bind_port}{prefix}/jnlpJars/agent.jar",
        headers={"Host": lxd_agent_route.hostname},
        timeout=60,
    )
    assert jar_response.status_code == 200, (
        f"Expected the agent JNLP jar from the Gateway route, got "
        f"{jar_response.status_code}: {jar_response.content[:200]!r}"
    )
    assert jar_response.content[:4] == b"PK\x03\x04", "agent.jar response is not a Java archive"

    # The direct unit address carries the same prefix: Jenkins serves nothing at
    # the root once a prefix is set, so a root-URL client would 404 on /computer.
    jenkins_client = await jenkins_client_for(topology)
    assert_job_success(jenkins_client, jenkins_machine_agents.name, "machine")
