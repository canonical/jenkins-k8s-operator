# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Jenkins-k8s jenkins agent node unit tests."""

# Need access to protected functions for testing
# pylint:disable=protected-access

import json
import xml.etree.ElementTree as ET  # nosec B405 - trusted test fixture XML
from secrets import token_hex
from unittest.mock import MagicMock, patch

import jenkinsapi
import ops
import pytest

import jenkins
import state


def _jenkins_instance(container: ops.Container) -> jenkins.Jenkins:
    """Create Jenkins client wrapper for tests."""
    return jenkins.Jenkins("/", "admin-password", container)


@pytest.fixture(name="agent_meta")
def agent_meta_fixture() -> state.AgentMeta:
    """Return sample agent metadata."""
    return state.AgentMeta(executors="3", labels="x86_64", name="agent_node_0")


def test_list_agent_nodes_success(container: ops.Container, mock_client: MagicMock):
    """list_agent_nodes returns list of nodes on success."""
    mock_node = MagicMock()
    mock_client.get_nodes.return_value = {"node": mock_node}

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        result = list(_jenkins_instance(container).list_agent_nodes())

    assert result == [mock_node]


def test_list_agent_nodes_raises_on_api_error(container: ops.Container, mock_client: MagicMock):
    """list_agent_nodes raises JenkinsError on API failure."""
    mock_client.get_nodes.side_effect = jenkinsapi.custom_exceptions.JenkinsAPIException()

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        pytest.raises(jenkins.JenkinsError),
    ):
        list(_jenkins_instance(container).list_agent_nodes())


def test_get_node_secret_success(container: ops.Container, mock_client: MagicMock):
    """get_node_secret returns the secret on success."""
    expected_secret = token_hex(8)
    mock_client.run_groovy_script.return_value = f"{expected_secret}\n"

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        node_secret = _jenkins_instance(container).get_node_secret("jenkins-agent")

    assert node_secret == expected_secret


def test_get_node_secret_raises_on_api_error(container: ops.Container, mock_client: MagicMock):
    """get_node_secret raises JenkinsError on API failure."""
    mock_client.run_groovy_script.side_effect = jenkinsapi.custom_exceptions.JenkinsAPIException()

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        pytest.raises(jenkins.JenkinsError),
    ):
        _jenkins_instance(container).get_node_secret("jenkins-agent")


def test_add_agent_node_exception_raises_on_api_error(
    container: ops.Container,
    mock_client: MagicMock,
    agent_meta: state.AgentMeta,
):
    """add_agent_node raises JenkinsError on API error."""
    mock_client.create_node_with_config.side_effect = (
        jenkinsapi.custom_exceptions.JenkinsAPIException()
    )

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        patch.object(jenkins.Jenkins, "_get_node_config", return_value={"json": "{}"}),
        pytest.raises(jenkins.JenkinsError),
    ):
        _jenkins_instance(container).add_agent_node(agent_meta)


def test_add_agent_node_exception_swallows_already_exists(
    container: ops.Container,
    mock_client: MagicMock,
    agent_meta: state.AgentMeta,
):
    """add_agent_node swallows AlreadyExists exception."""
    mock_client.create_node_with_config.side_effect = jenkinsapi.custom_exceptions.AlreadyExists()

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        patch.object(jenkins.Jenkins, "_get_node_config", return_value={"json": "{}"}),
    ):
        _jenkins_instance(container).add_agent_node(agent_meta)


def test_add_agent_node(
    container: ops.Container, mock_client: MagicMock, agent_meta: state.AgentMeta
):
    """add_agent_node creates node with generated config."""
    config = {"json": '{"dummy": true}'}

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        patch.object(jenkins.Jenkins, "_get_node_config", return_value=config),
    ):
        _jenkins_instance(container).add_agent_node(agent_meta)

    mock_client.create_node_with_config.assert_called_once_with(
        name=agent_meta.name, config=config
    )


def test_add_agent_node_websocket(
    container: ops.Container, mock_client: MagicMock, agent_meta: state.AgentMeta
):
    """add_agent_node uses websocket-enabled node config path."""
    config = {"json": '{"launcher": {"webSocket": true}}'}

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        patch.object(
            jenkins.Jenkins, "_get_node_config", return_value=config
        ) as get_node_config_mock,
    ):
        _jenkins_instance(container).add_agent_node(agent_meta)

    get_node_config_mock.assert_called_once_with(agent_meta=agent_meta)


def test_get_node_config_builds_websocket_enabled_node_config(
    container: ops.Container, mock_client: MagicMock, agent_meta: state.AgentMeta
):
    """_get_node_config builds node config and forces launcher.webSocket=true."""
    base_payload = {"launcher": {"stapler-class": "hudson.slaves.JNLPLauncher"}}
    fake_node = MagicMock()
    fake_node.get_node_attributes.return_value = {"json": json.dumps(base_payload)}

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        patch.object(jenkins, "Node", return_value=fake_node) as node_ctor,
    ):
        config = _jenkins_instance(container)._get_node_config(agent_meta)

    rendered = json.loads(config["json"])
    assert rendered["launcher"]["webSocket"] is True
    node_ctor.assert_called_once()
    node_kwargs = node_ctor.call_args.kwargs
    assert node_kwargs["jenkins_obj"] == mock_client
    assert node_kwargs["baseurl"] == _jenkins_instance(container).web_url
    assert node_kwargs["nodename"] == agent_meta.name
    assert node_kwargs["node_dict"] == {
        "num_executors": int(agent_meta.executors),
        "node_description": agent_meta.name,
        "remote_fs": "/var/lib/jenkins",
        "labels": agent_meta.labels,
        "exclusive": False,
    }
    assert node_kwargs["poll"] is False


def test_get_node_config_uses_agent_remote_fs(container: ops.Container, mock_client: MagicMock):
    """_get_node_config uses the remote filesystem from relation metadata."""
    agent_meta = state.AgentMeta(
        executors="3", labels="x86_64", name="agent_node_0", remote_fs="/workspace/jenkins"
    )
    fake_node = MagicMock()
    fake_node.get_node_attributes.return_value = {
        "json": json.dumps({"launcher": {"stapler-class": "hudson.slaves.JNLPLauncher"}})
    }

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        patch.object(jenkins, "Node", return_value=fake_node) as node_ctor,
    ):
        _jenkins_instance(container)._get_node_config(agent_meta)

    assert node_ctor.call_args.kwargs["node_dict"]["remote_fs"] == "/workspace/jenkins"


def test_reconcile_agent_node_remote_fs_changes_only_remote_fs(
    container: ops.Container, mock_client: MagicMock
):
    """reconcile_agent_node_remote_fs updates remoteFS without touching other fields."""
    node = MagicMock()
    node.name = "agent_node_0"
    node._get_config_element_tree.return_value = ET.fromstring(  # nosec B314 - trusted test fixture XML
        "<node><numExecutors>2</numExecutors><label>old manual</label>"
        "<remoteFS>/var/lib/jenkins</remoteFS></node>"
    )

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        _jenkins_instance(container).reconcile_agent_node_remote_fs(node, "/workspace/jenkins")

    node._get_config_element_tree.assert_called_once_with()
    node.upload_config.assert_called_once()
    updated = ET.fromstring(node.upload_config.call_args.args[0])  # nosec B314 - trusted test fixture XML
    assert updated.findtext("numExecutors") == "2"
    assert updated.findtext("label") == "old manual"
    assert updated.findtext("remoteFS") == "/workspace/jenkins"


def test_reconcile_agent_node_remote_fs_adds_missing_element(
    container: ops.Container, mock_client: MagicMock
):
    """reconcile_agent_node_remote_fs creates remoteFS when absent and preserves other fields."""
    node = MagicMock()
    node.name = "agent_node_0"
    node._get_config_element_tree.return_value = ET.fromstring(  # nosec B314 - trusted test fixture XML
        "<node><numExecutors>2</numExecutors><label>old manual</label></node>"
    )

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        _jenkins_instance(container).reconcile_agent_node_remote_fs(node, "/workspace/jenkins")

    node.upload_config.assert_called_once()
    updated = ET.fromstring(node.upload_config.call_args.args[0])  # nosec B314 - trusted test fixture XML
    assert updated.findtext("numExecutors") == "2"
    assert updated.findtext("label") == "old manual"
    assert updated.findtext("remoteFS") == "/workspace/jenkins"


def test_reconcile_agent_node_remote_fs_does_not_change_matching(
    container: ops.Container, mock_client: MagicMock
):
    """reconcile_agent_node_remote_fs leaves a node unchanged when remoteFS matches."""
    node = MagicMock()
    node.name = "agent_node_0"
    node._get_config_element_tree.return_value = ET.fromstring(  # nosec B314 - trusted test fixture XML
        "<node><numExecutors>1</numExecutors><label>manual</label>"
        "<remoteFS>/workspace/jenkins</remoteFS></node>"
    )

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        _jenkins_instance(container).reconcile_agent_node_remote_fs(node, "/workspace/jenkins")

    node.upload_config.assert_not_called()


def test_reconcile_agent_node_remote_fs_raises_on_api_error(
    container: ops.Container, mock_client: MagicMock
):
    """reconcile_agent_node_remote_fs wraps Jenkins API errors."""
    node = MagicMock()
    node.name = "agent_node_0"
    node._get_config_element_tree.return_value = ET.fromstring(  # nosec B314 - trusted test fixture XML
        "<node><numExecutors>1</numExecutors><label>manual</label>"
        "<remoteFS>/var/lib/jenkins</remoteFS></node>"
    )
    node.upload_config.side_effect = jenkinsapi.custom_exceptions.JenkinsAPIException()

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        pytest.raises(jenkins.JenkinsError),
    ):
        _jenkins_instance(container).reconcile_agent_node_remote_fs(node, "/workspace/jenkins")


def test_remove_agent_node_success(container: ops.Container, mock_client: MagicMock):
    """remove_agent_node removes the node on success."""
    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        _jenkins_instance(container).remove_agent_node("jenkins-agent-0")

    mock_client.delete_node.assert_called_once_with(nodename="jenkins-agent-0")


def test_remove_agent_node_ignores_missing_node(container: ops.Container, mock_client: MagicMock):
    """Removing an already absent node is idempotent."""
    mock_client.delete_node.side_effect = jenkinsapi.custom_exceptions.UnknownNode()

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        _jenkins_instance(container).remove_agent_node("jenkins-agent-0")


def test_remove_agent_node_raises_on_api_error(container: ops.Container, mock_client: MagicMock):
    """remove_agent_node raises JenkinsError on API failure."""
    mock_client.delete_node.side_effect = jenkinsapi.custom_exceptions.JenkinsAPIException

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        pytest.raises(jenkins.JenkinsError),
    ):
        _jenkins_instance(container).remove_agent_node("jenkins-agent-0")


def test_reconcile_agent_node_remote_fs_ignores_trailing_slash_difference(
    container: ops.Container, mock_client: MagicMock
):
    """Equivalent remoteFS paths with different trailing slashes do not churn."""
    node = MagicMock()
    node.name = "agent_node_0"
    node._get_config_element_tree.return_value = ET.fromstring(  # nosec B314 - trusted test fixture XML
        "<node><numExecutors>1</numExecutors><label>machine</label>"
        "<remoteFS>/workspace/jenkins</remoteFS></node>"
    )

    with patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client):
        _jenkins_instance(container).reconcile_agent_node_remote_fs(node, "/workspace/jenkins/")

    node.upload_config.assert_not_called()


@pytest.mark.parametrize(
    "invalid_secret",
    [
        pytest.param("", id="empty"),
        pytest.param("null", id="null"),
        pytest.param("stack trace", id="stack-trace"),
    ],
)
def test_get_node_secret_rejects_invalid_script_results(
    container: ops.Container, mock_client: MagicMock, invalid_secret: str
):
    """get_node_secret rejects HTTP-200 script failures and empty results."""
    mock_client.run_groovy_script.return_value = invalid_secret

    with (
        patch.object(jenkins.Jenkins, "_get_api_client", return_value=mock_client),
        pytest.raises(jenkins.JenkinsError, match="No valid JNLP secret"),
    ):
        _jenkins_instance(container).get_node_secret("agent")
