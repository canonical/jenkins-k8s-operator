# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Integration tests for jenkins-k8s-operator charm."""

import logging
from typing import AsyncGenerator

import jenkinsapi.jenkins
import pytest_asyncio
import requests
from juju.application import Application
from juju.model import Model

import state

from .helpers import assert_job_success, ensure_relation

logger = logging.getLogger(__name__)


@pytest_asyncio.fixture(scope="function", name="extra_jenkins_k8s_agents")
async def extra_jenkins_k8s_agents_fixture(
    model: Model,
) -> AsyncGenerator[Application, None]:
    """The Jenkins k8s agent."""
    agent_app: Application = await model.deploy(
        "jenkins-agent-k8s",
        base="ubuntu@24.04",
        config={"jenkins_agent_labels": "k8s-extra"},
        channel="latest/edge",
        application_name="jenkins-agent-k8s-extra",
    )
    await model.wait_for_idle(apps=[agent_app.name], status="blocked")
    yield agent_app


async def test_jenkins_wizard_bypass(web_address: str):
    """Verify Jenkins wizard is bypassed and login is shown.

    arrange: given an active Jenkins charm's unit ip.
    act: when web application is accessed
    assert: wizard is bypassed and a login screen is shown.
    """
    response = requests.get(f"{web_address}/login", params={"from": "/"}, timeout=10)

    # This should not appear since when Jenkins setup is complete, the wizard should have been
    # bypassed.
    assert "Unlock Jenkins" not in str(response.content), "Jenkins setup wizard not bypassed."
    assert "Sign in to Jenkins" in str(response.content)


async def test_jenkins_k8s_agent_relation(
    model: Model,
    application: Application,
    jenkins_k8s_agents: Application,
    extra_jenkins_k8s_agents: Application,
    jenkins_client: jenkinsapi.jenkins.Jenkins,
):
    """Verify k8s agent relation lifecycle and deregistration.

    arrange: given jenkins-k8s-agent and jenkins server charms.
    act:
        1. when the server charm is related to the k8s agent charm.
        2. when the relation is removed.
    assert:
        1. the relation succeeds and the k8s agent is able to run jobs successfully.
        2. the k8s agent is deregistered from Jenkins.
    """
    # 1. Relate jenkins-k8s charm to the jenkins-k8s-agent charm.
    await ensure_relation(
        model=model,
        application=application,
        other_application=jenkins_k8s_agents,
    )
    await ensure_relation(
        model=model,
        application=application,
        other_application=extra_jenkins_k8s_agents,
    )

    # Agent relation metadata uses unit names with slashes replaced by hyphens.
    jenkins_k8s_agent_node = jenkins_k8s_agents.units[0].name.replace("/", "-")
    extra_jenkins_k8s_agent_node = extra_jenkins_k8s_agents.units[0].name.replace("/", "-")
    node_names = sorted(jenkins_client.nodes.iterkeys())
    logger.info(
        "Jenkins agent nodes after relation: expected=%s actual=%s",
        [jenkins_k8s_agent_node, extra_jenkins_k8s_agent_node],
        node_names,
    )

    # 1. Assert that the node is registered and is able to run jobs successfully.
    assert_job_success(jenkins_client, jenkins_k8s_agent_node, "k8s")
    assert_job_success(jenkins_client, extra_jenkins_k8s_agent_node, "k8s-extra")
    assert jenkins_client.get_node(jenkins_k8s_agent_node).get_config_element("remoteFS") == (
        "/var/lib/jenkins"
    )
    assert jenkins_client.get_node(extra_jenkins_k8s_agent_node).get_config_element(
        "remoteFS"
    ) == ("/var/lib/jenkins")

    # 2. Remove the relation
    await application.remove_relation(
        state.AGENT_RELATION, f"{jenkins_k8s_agents.name}:{state.AGENT_RELATION}"
    )
    await application.remove_relation(
        state.AGENT_RELATION, f"{extra_jenkins_k8s_agents.name}:{state.AGENT_RELATION}"
    )
    await model.wait_for_idle(
        apps=[application.name, jenkins_k8s_agents.name, extra_jenkins_k8s_agents.name]
    )

    # 2. Assert that the agent nodes are deregistered from Jenkins.
    node_names = sorted(jenkins_client.nodes.iterkeys())
    logger.info(
        "Jenkins agent nodes after relation removal: removed=%s remaining=%s",
        [jenkins_k8s_agent_node, extra_jenkins_k8s_agent_node],
        node_names,
    )
    assert jenkins_k8s_agent_node not in node_names
    assert extra_jenkins_k8s_agent_node not in node_names


async def test_manually_managed_node_survives_agent_relation(
    model: Model,
    application: Application,
    jenkins_k8s_agents: Application,
    jenkins_client: jenkinsapi.jenkins.Jenkins,
):
    """Preserve a manually created node through agent relation reconciliation."""
    node_name = "manual-external-agent"
    jenkins_client.create_node(
        name=node_name,
        num_executors=1,
        node_description="Created outside Juju",
        remote_fs="/var/lib/jenkins",
        labels="external",
    )

    try:
        await application.set_config({"external-agent-nodes": node_name})
        await model.wait_for_idle(apps=[application.name], wait_for_active=True)

        await ensure_relation(
            model=model,
            application=application,
            other_application=jenkins_k8s_agents,
            renew=True,
        )

        assert jenkins_client.get_node(node_name).get_config_element("description") == (
            "Created outside Juju"
        )

        await application.remove_relation(
            state.AGENT_RELATION, f"{jenkins_k8s_agents.name}:{state.AGENT_RELATION}"
        )
        await model.wait_for_idle(
            apps=[application.name, jenkins_k8s_agents.name], wait_for_active=False
        )
        assert any(node_name == key for key in jenkins_client.nodes.iterkeys())
    finally:
        await application.reset_config(["external-agent-nodes"])
        if any(node_name == key for key in jenkins_client.nodes.iterkeys()):
            jenkins_client.delete_node(node_name)


async def test_relation_agent_preserves_manual_node_settings(
    model: Model,
    application: Application,
    jenkins_k8s_agents: Application,
    jenkins_client: jenkinsapi.jenkins.Jenkins,
):
    """Preserve manual labels and executors when agent relation metadata changes."""
    await ensure_relation(
        model=model,
        application=application,
        other_application=jenkins_k8s_agents,
    )
    node_name = jenkins_k8s_agents.units[0].name.replace("/", "-")
    try:
        node = jenkins_client.get_node(node_name)
        node.set_config_element("label", "manual-label extra-label")
        node.set_config_element("numExecutors", "5")

        await jenkins_k8s_agents.set_config(
            {
                "jenkins_agent_labels": "changed-label",
                "jenkins_agent_executors": "9",
            }
        )
        await model.wait_for_idle(
            apps=[application.name, jenkins_k8s_agents.name],
            wait_for_active=True,
        )

        node = jenkins_client.get_node(node_name)
        assert node.get_config_element("label") == "manual-label extra-label"
        assert node.get_config_element("numExecutors") == "5"
    finally:
        await jenkins_k8s_agents.set_config(
            {"jenkins_agent_labels": "k8s", "jenkins_agent_executors": "0"}
        )
        await application.remove_relation(
            state.AGENT_RELATION, f"{jenkins_k8s_agents.name}:{state.AGENT_RELATION}"
        )
        await model.wait_for_idle(
            apps=[application.name, jenkins_k8s_agents.name],
            wait_for_active=False,
        )
