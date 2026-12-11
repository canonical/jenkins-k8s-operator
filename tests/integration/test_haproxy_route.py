# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Integration tests for the jenkins-k8s haproxy-route relation.

The combined HAProxy+agent test serves agent discovery through
gateway-api-integrator (GAI, Gateway API) instead of Traefik: Jenkins' native
haproxy-route stays directly integrated with the HAProxy offer for the browser
route, while agent-discovery-ingress is served by a GAI Gateway. A bounded
probe from a machine-agent unit fails fast, with prerequisites, when the
published Gateway URL is unreachable from the agent network.
"""

import asyncio
import ipaddress
import json
import logging
import subprocess  # nosec B404
import time
from typing import AsyncGenerator
from urllib.parse import urlparse

import kubernetes.client
import kubernetes.config
import pytest
import pytest_asyncio
import requests
from juju.action import Action
from juju.application import Application
from juju.model import Model
from juju.unit import Unit
from pytest_operator.plugin import OpsTest
from requests_toolbelt.adapters.host_header_ssl import HostHeaderSSLAdapter

from tests.gateway_vip_network import interface_for_node_ip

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
AGENT_DISCOVERY_HOSTNAME = "jenkins-agent.internal"
AGENT_HOSTS_MARKER = "# jenkins-gai-agent-host"
# Bounds for the agent-machine probe of the published Gateway URL: curl's
# total-time bound and the juju action timeout, both in seconds.
AGENT_PROBE_CURL_TIMEOUT = 20
AGENT_PROBE_ACTION_TIMEOUT = 60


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


def _split_probe_output(stdout: str) -> tuple[str, str | None]:
    """Split probe stdout into the response body and the HTTP status.

    The probe command prints the body followed by an ``HTTP_STATUS:<code>``
    marker line; an absent marker means the command never completed cleanly.
    """
    marker = "\nHTTP_STATUS:"
    if marker not in stdout:
        return stdout, None
    body, _, status = stdout.rpartition(marker)
    return body, status.strip() or None


def _action_output_fields(action: Action) -> tuple[str, str, str]:
    """Extract (stdout, stderr, return code) from a Unit.run action result.

    Juju publishes the run result as a flat map with ``stdout``, ``stderr``
    and ``return-code`` keys on the action output; older controllers nested
    the per-unit result, so the known shapes are probed and the raw result is
    surfaced in failure messages when an unexpected shape is seen.
    """
    results = action.results or {}
    if any(key in results for key in ("return-code", "return_code", "stdout", "stderr")):
        stdout = results.get("stdout") or results.get("Stdout") or ""
        stderr = results.get("stderr") or results.get("Stderr") or ""
        code = results.get("return-code") or results.get("return_code") or ""
        return str(stdout), str(stderr), str(code or "")
    containers = [results, results.get("result")]
    for container in containers:
        if not isinstance(container, dict):
            continue
        for value in container.values():
            if not isinstance(value, dict):
                continue
            stdout = value.get("Stdout") or value.get("stdout")
            stderr = value.get("Stderr") or value.get("stderr")
            code = (
                value.get("ReturnCode")
                or value.get("Code")
                or value.get("code")
                or value.get("returncode")
            )
            if stdout is not None or stderr is not None or code is not None:
                return str(stdout or ""), str(stderr or ""), str(code or "")
    return "", "", ""


def _host_interface_for_kubernetes_node(kube_config: str) -> str:
    """Find the host-facing interface used by the local Kubernetes node."""
    kubernetes.config.load_kube_config(config_file=kube_config)
    nodes = kubernetes.client.CoreV1Api().list_node().items
    node_ips = [
        address.address
        for node in nodes
        for address in (node.status.addresses or [])
        if address.type == "InternalIP"
    ]
    interfaces = json.loads(
        subprocess.run(  # nosec
            ["ip", "-j", "-4", "address", "show"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    for node_ip in node_ips:
        try:
            return interface_for_node_ip(node_ip, interfaces)
        except ValueError:
            continue
    raise RuntimeError(
        "No Kubernetes node InternalIP is assigned to this host; cannot install an on-link "
        "Gateway VIP route safely."
    )


async def _assert_agent_can_reach_url(unit: Unit, url: str) -> None:
    """Fail fast when the agent machine cannot reach the published Gateway URL.

    The probe runs a bounded curl on the agent unit through libjuju (Unit.run),
    so it works from any runner context without CLI controller/model plumbing.
    It never skips: an unreachable route fails the test with a sanitized
    diagnostic (URL, port, HTTP status, body snippet) naming the prerequisite.
    """
    command = (
        f"curl -sS -L -m {AGENT_PROBE_CURL_TIMEOUT} -w '\\nHTTP_STATUS:%{{http_code}}\\n' '{url}'"
    )
    action = await unit.run(command, timeout=AGENT_PROBE_ACTION_TIMEOUT)
    await action.wait()
    stdout, stderr, code = _action_output_fields(action)
    body, status = _split_probe_output(stdout)
    if status is None:
        pytest.fail(
            "agent URL probe returned no HTTP status (curl exit code "
            f"{code or 'unknown'}, action status {action.status}): stdout "
            f"{stdout[:200]!r}, stderr {stderr[:200]!r}, raw result "
            f"{str(action.results)[:300]!r}"
        )
    if action.status != "completed" or code not in ("", "0") or status != "200":
        pytest.fail(
            "Gateway route unreachable from the agent machine: the published "
            f"URL {url} (port {urlparse(url).port or 80}) answered HTTP {status} "
            f"(curl exit code {code or 'unknown'}, action status "
            f"{action.status}). Body snippet: {body[:200]!r}. Curl stderr: "
            f"{stderr[:200]!r}. Prerequisite: the cluster Gateway VIP must be "
            "routable from the machine-agent network; where it is not (for "
            "example a LoadBalancer VIP without a return route), a dedicated "
            "KPR/Gateway lane or a routable VIP advertisement is required. "
            "This test fails fast instead of skipping."
        )
    logger.info("phase=agent_url_probe unit=%s url=%s status=%s", unit.name, url, status)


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
    The Gateway uses the cluster's ``ck-gateway`` GatewayClass and HTTPS
    enforcement is off, so GAI publishes the configured plain-HTTP hostname;
    the test maps it to the allocated VIP inside each LXD agent. GAI can briefly
    block while the relation races its app-data
    publication before recovering to active, so this wait tolerates transient
    states and the VIP fixture gates on the real Gateway address.
    """
    gai = await model.deploy(
        "gateway-api-integrator",
        channel=GAI_CHANNEL,
        revision=GAI_REVISION,
        trust=True,
        config={
            "gateway-class": GAI_GATEWAY_CLASS,
            "external-hostname": AGENT_DISCOVERY_HOSTNAME,
            "enforce-https": False,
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


@pytest_asyncio.fixture(name="gateway_vip_host_route")
async def gateway_vip_host_route_fixture(
    gateway_vip: str, kube_config: str
) -> AsyncGenerator[None, None]:
    """Install a temporary on-link host route for this allocated Gateway VIP.

    The Kubernetes node advertises the VIP pool with MetalLB L2. A route via
    the node IP would use the host as its own next hop; instead, send ARP for
    this dynamically allocated VIP on the node-facing interface.
    """
    interface = _host_interface_for_kubernetes_node(kube_config)
    vip_route = f"{ipaddress.ip_address(gateway_vip)}/32"
    # These are fixed iproute2 commands with validated IP/interface arguments; no shell is used.
    existing = subprocess.run(  # nosec
        ["ip", "-4", "route", "show", "exact", vip_route],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    route_created = False
    if existing:
        if f"dev {interface}" not in existing or " via " in f" {existing} ":
            raise RuntimeError(f"Refusing to replace existing Gateway VIP route: {existing}")
    else:
        subprocess.run(  # nosec
            ["sudo", "ip", "-4", "route", "add", vip_route, "dev", interface, "scope", "link"],
            check=True,
        )
        route_created = True

    try:
        selected_route = subprocess.run(  # nosec
            ["ip", "-4", "route", "get", gateway_vip],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if f"dev {interface}" not in selected_route or " via " in f" {selected_route} ":
            raise RuntimeError(
                f"Gateway VIP did not route on-link via {interface}: {selected_route}"
            )
        logger.info(
            "phase=gateway_vip_host_route vip=%s interface=%s route=%s",
            gateway_vip,
            interface,
            selected_route,
        )
        yield
    finally:
        # Read-only neighbor-table diagnostic; arguments come from validated values.
        neighbor = subprocess.run(  # nosec
            ["ip", "-4", "neigh", "show", "to", gateway_vip, "dev", interface],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        logger.info(
            "phase=gateway_vip_neighbor vip=%s interface=%s neighbor=%s",
            gateway_vip,
            interface,
            neighbor or "<none>",
        )
        if route_created:
            subprocess.run(  # nosec
                ["sudo", "ip", "-4", "route", "del", vip_route, "dev", interface],
                check=True,
            )


@pytest_asyncio.fixture(name="agent_gateway_hosts")
async def agent_gateway_hosts_fixture(
    jenkins_machine_agents: Application, gateway_vip: str
) -> AsyncGenerator[None, None]:
    """Map the GAI hostname to its allocated VIP inside disposable LXD agents."""
    vip = str(ipaddress.ip_address(gateway_vip))
    add_command = (
        f"sudo sed -i '/{AGENT_HOSTS_MARKER}$/d' /etc/hosts && "
        f"printf '%s %s {AGENT_HOSTS_MARKER}\\n' '{vip}' '{AGENT_DISCOVERY_HOSTNAME}' "
        "| sudo tee -a /etc/hosts >/dev/null && "
        f"test \"$(getent ahostsv4 '{AGENT_DISCOVERY_HOSTNAME}' | awk 'NR==1 {{print $1}}')\" "
        f"= '{vip}'"
    )
    remove_command = f"sudo sed -i '/{AGENT_HOSTS_MARKER}$/d' /etc/hosts"
    configured_units: list[Unit] = []
    try:
        for unit in jenkins_machine_agents.units:
            configured_units.append(unit)
            action = await unit.run(add_command, timeout=AGENT_PROBE_ACTION_TIMEOUT)
            await action.wait()
            _, stderr, code = _action_output_fields(action)
            if action.status != "completed" or code not in ("", "0"):
                raise RuntimeError(
                    f"Failed to map {AGENT_DISCOVERY_HOSTNAME} on {unit.name}: "
                    f"{stderr[:200]!r} (exit {code or 'unknown'})"
                )
            logger.info(
                "phase=agent_gateway_hosts unit=%s hostname=%s vip=%s",
                unit.name,
                AGENT_DISCOVERY_HOSTNAME,
                vip,
            )
        yield
    finally:
        for unit in configured_units:
            action = await unit.run(remove_command, timeout=AGENT_PROBE_ACTION_TIMEOUT)
            await action.wait()
            _, stderr, code = _action_output_fields(action)
            if action.status != "completed" or code not in ("", "0"):
                logger.error(
                    "Failed to remove temporary Gateway hostname entry from %s: %s",
                    unit.name,
                    stderr[:200],
                )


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
    gateway_vip: str,
    gateway_vip_host_route: None,
    jenkins_machine_agents: Application,
    agent_gateway_hosts: None,
    machine_model: Model,
    ca_cert_path: str,
    jenkins_client_for,
    ops_test: OpsTest,
):
    """
    arrange: relate jenkins-k8s to the HAProxy offer via haproxy-route, to GAI
             via agent-discovery-ingress, and to the cross-model agent offer;
             wait for the deployments to settle.

    act: read the provider-published URL, probe it from an agent machine,
         request the Jenkins UI through HAProxy, and run a job on the agent.

    assert: the published URL is the provider Gateway URL (not a pod-IP
            fallback), the agent-machine probe succeeds, HAProxy redirects to
            OIDC at the shared prefix, and the job runs successfully on the
            agent connected through the Gateway route.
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
    # Cross-model agent offer.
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
    # Jenkins serves the UI and the agent protocol from one global prefix. With
    # haproxy-route as the server route and a path-routed agent route, the agent
    # route defines that prefix, and the charm publishes it to haproxy-route so
    # the server route still reaches Jenkins. GAI matches the same PathPrefix
    # without a rewrite filter, so the prefix survives end to end.
    topology = (ServerRoute.HAPROXY, AgentRoute.PATH)
    prefix = expected_jenkins_prefix(model.name, application.name, topology)

    # Jenkins must receive the provider-published hostname URL, which the LXD
    # agent's temporary hosts entry resolves to the dynamically allocated VIP.
    published_url = await _published_ingress_url(ops_test, application.units[0])
    assert published_url == f"http://{AGENT_DISCOVERY_HOSTNAME}{prefix}", (
        f"expected the provider-published Gateway URL "
        f"http://{AGENT_DISCOVERY_HOSTNAME}{prefix}, "
        f"got {published_url!r}"
    )

    # Fail fast when the published URL is not reachable from the agent machines:
    # the Gateway route is a prerequisite for the agent connection, so probe it
    # before waiting for the agent units. An unreachable route also makes the
    # agent charm fail its readiness hook, and this probe surfaces the
    # prerequisite instead of that downstream hook error.
    await _assert_agent_can_reach_url(jenkins_machine_agents.units[0], f"{published_url}/login")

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

    # The direct unit address carries the same prefix: Jenkins serves nothing at
    # the root once a prefix is set, so a root-URL client would 404 on /computer.
    jenkins_client = await jenkins_client_for(topology)
    assert_job_success(jenkins_client, jenkins_machine_agents.name, "machine")
