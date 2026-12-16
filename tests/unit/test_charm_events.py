# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Jenkins-k8s charm event-routing unit tests."""

# Need access to protected functions for testing
# pylint:disable=protected-access

import secrets
import typing
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import ops
import pytest

import precondition
from charm import JenkinsK8sOperatorCharm

from .helpers import WAITING_STATUS_NAME
from .types_ import Harness, HarnessWithContainer


@pytest.mark.parametrize(
    "event_spec",
    [
        pytest.param(ops.StorageAttachedEvent, id="storage-attached"),
        pytest.param(ops.PebbleReadyEvent, id="pebble-ready"),
        pytest.param(ops.UpdateStatusEvent, id="update-status"),
    ],
)
def test_workload_not_ready(harness: Harness, event_spec: type):
    """
    arrange: given a charm with storage attached but no container connectivity.
    act: when _reconcile is triggered by an event.
    assert: the charm falls into waiting status.
    """
    harness.add_storage("jenkins-home", count=1, attach=True)
    harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness.charm)

    jenkins_charm._reconcile(MagicMock(spec=event_spec))

    assert jenkins_charm.unit.status.name == WAITING_STATUS_NAME


@pytest.mark.parametrize(
    "event_spec",
    [
        pytest.param(ops.StorageAttachedEvent, id="storage-attached"),
        pytest.param(ops.PebbleReadyEvent, id="pebble-ready"),
        pytest.param(ops.UpdateStatusEvent, id="update-status"),
    ],
)
def test_storage_not_ready(harness: Harness, event_spec: type):
    """
    arrange: given a charm with container connectivity but no storage attached.
    act: when _reconcile is triggered by an event.
    assert: the charm falls into waiting status.
    """
    harness.begin()
    container = harness.model.unit.get_container("jenkins")
    harness.set_can_connect(container, True)
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness.charm)

    jenkins_charm._reconcile(MagicMock(spec=event_spec))

    assert jenkins_charm.unit.status.name == WAITING_STATUS_NAME


@pytest.mark.parametrize(
    "event_type",
    [
        pytest.param(ops.RelationJoinedEvent, id="joined"),
        pytest.param(ops.RelationDepartedEvent, id="departed"),
        pytest.param(ops.RelationChangedEvent, id="changed"),
    ],
)
def test__agent_relation_handlers_reconcile_agents(
    harness_container: HarnessWithContainer, event_type: type[ops.EventBase]
):
    """
    arrange: given a started charm and downstream reconcile steps stubbed.
    act: when an agent relation event triggers _reconcile.
    assert: _reconcile_agents is called.
    """
    harness_container.harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    with (
        patch.object(jenkins_charm, "_reconcile_storage"),
        patch.object(
            jenkins_charm,
            "_reconcile_pre_startup_configurations",
            return_value="hash123",
        ),
        patch.object(jenkins_charm, "_reconcile_admin", return_value="secret"),
        patch("jenkins.Jenkins.wait_ready"),
        patch.object(jenkins_charm, "_reconcile_api_token"),
        patch.object(jenkins_charm, "_reconcile_agents") as reconcile_agents_mock,
        patch.object(jenkins_charm, "_reconcile_agent_discovery"),
        patch.object(jenkins_charm, "_reconcile_plugins"),
    ):
        event = MagicMock(spec=event_type)
        if event_type is ops.RelationDepartedEvent:
            event.relation = SimpleNamespace(name="agent", data={})
            event.departing_unit = None
        jenkins_charm._reconcile(event)

    reconcile_agents_mock.assert_called_once()


@pytest.mark.parametrize(
    "event_spec",
    [
        pytest.param(ops.EventBase, id="ready"),
        pytest.param(ops.EventBase, id="revoked"),
    ],
)
def test__agent_discovery_ingress_handlers_reconfigure_agents(
    harness_container: HarnessWithContainer, event_spec: type
):
    """
    arrange: given a started charm and downstream reconcile steps stubbed.
    act: when an ingress event triggers _reconcile.
    assert: _reconcile_agent_discovery is called.
    """
    harness_container.harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    with (
        patch.object(jenkins_charm, "_reconcile_storage"),
        patch.object(
            jenkins_charm,
            "_reconcile_pre_startup_configurations",
            return_value="hash123",
        ),
        patch.object(jenkins_charm, "_reconcile_admin", return_value="secret"),
        patch("jenkins.Jenkins.wait_ready"),
        patch.object(jenkins_charm, "_reconcile_api_token"),
        patch.object(jenkins_charm, "_reconcile_agents"),
        patch.object(jenkins_charm, "_reconcile_agent_discovery") as reconcile_discovery_mock,
        patch.object(jenkins_charm, "_reconcile_plugins"),
    ):
        jenkins_charm._reconcile(MagicMock(spec=event_spec))

    reconcile_discovery_mock.assert_called_once()


def test__upgrade_charm_reconciles_storage_and_agents(
    harness_container: HarnessWithContainer,
):
    """
    arrange: given a started charm and downstream reconcile steps stubbed.
    act: when the upgrade-charm event triggers _reconcile.
    assert: _reconcile_storage is called.
    """
    harness_container.harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    with (
        patch.object(jenkins_charm, "_reconcile_storage") as reconcile_storage_mock,
        patch.object(
            jenkins_charm,
            "_reconcile_pre_startup_configurations",
            return_value="hash123",
        ),
        patch.object(jenkins_charm, "_reconcile_admin", return_value="secret"),
        patch("jenkins.Jenkins.wait_ready"),
        patch.object(jenkins_charm, "_reconcile_api_token"),
        patch.object(jenkins_charm, "_reconcile_agents"),
        patch.object(jenkins_charm, "_reconcile_agent_discovery"),
        patch.object(jenkins_charm, "_reconcile_plugins"),
    ):
        jenkins_charm._reconcile(MagicMock(spec=ops.UpgradeCharmEvent))

    reconcile_storage_mock.assert_called_once()


@pytest.mark.parametrize(
    "event_type,should_reconcile_storage",
    [
        pytest.param(ops.StorageAttachedEvent, True, id="storage-attached"),
        pytest.param(ops.UpgradeCharmEvent, True, id="upgrade-charm"),
        pytest.param(ops.PebbleReadyEvent, False, id="pebble-ready"),
        pytest.param(ops.UpdateStatusEvent, False, id="update-status"),
        pytest.param(ops.ConfigChangedEvent, False, id="config-changed"),
    ],
)
def test_storage_reconciliation_is_limited_to_storage_lifecycle_events(
    harness_container: HarnessWithContainer,
    event_type: type[ops.EventBase],
    should_reconcile_storage: bool,
):
    """Storage ownership is reconciled only on attach and upgrade events."""
    harness_container.harness.begin()
    charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    with (
        patch.object(charm, "_reconcile_storage") as reconcile_storage_mock,
        patch.object(charm, "_get_state", return_value=None),
    ):
        charm._reconcile(MagicMock(spec=event_type))

    if should_reconcile_storage:
        reconcile_storage_mock.assert_called_once_with(harness_container.container)
    else:
        reconcile_storage_mock.assert_not_called()


@pytest.mark.parametrize(
    "event_type",
    [
        pytest.param(ops.StorageAttachedEvent, id="storage-attached"),
        pytest.param(ops.UpgradeCharmEvent, id="upgrade-charm"),
    ],
)
def test_storage_lifecycle_events_defer_when_preconditions_fail(
    harness_container: HarnessWithContainer, event_type: type[ops.EventBase]
):
    """Storage lifecycle events wait for prerequisites instead of losing the repair."""
    harness_container.harness.begin()
    charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)
    event = MagicMock(spec=event_type)

    with patch(
        "precondition.check",
        return_value=precondition._CheckResult(success=False, reason="not ready"),
    ):
        charm._reconcile(event)

    event.defer.assert_called_once()


def test_storage_reconciliation_timeout_keeps_unit_waiting_for_action(
    harness_container: HarnessWithContainer,
):
    """A failed lifecycle repair is recoverable without leaving the unit errored."""
    harness_container.harness.begin()
    charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)
    event = MagicMock(spec=ops.StorageAttachedEvent)
    error = ops.pebble.ChangeError(err="timed out", change=MagicMock())

    with patch.object(charm, "_reconcile_storage", side_effect=error):
        charm._reconcile(event)

    assert charm._storage_repair_state.pending is True
    assert charm.unit.status.name == WAITING_STATUS_NAME
    assert "reconcile-storage" in charm.unit.status.message
    event.defer.assert_not_called()


def test_pending_storage_repair_blocks_ordinary_reconciliation(
    harness_container: HarnessWithContainer,
):
    """Normal events do not start Jenkins while ownership repair is pending."""
    harness_container.harness.begin()
    charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)
    charm._storage_repair_state.pending = True

    with patch.object(charm, "_get_state") as get_state_mock:
        charm._reconcile(MagicMock(spec=ops.UpdateStatusEvent))

    assert charm.unit.status.name == WAITING_STATUS_NAME
    assert "reconcile-storage" in charm.unit.status.message
    get_state_mock.assert_not_called()


def test_storage_reconciliation_precedes_state_derivation(
    harness_container: HarnessWithContainer,
):
    """Storage repair is attempted even when state derivation is unavailable."""
    harness_container.harness.begin()
    charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)
    calls: list[str] = []

    def reconcile_storage(_container: ops.Container) -> None:
        calls.append("storage")

    def get_state() -> None:
        calls.append("state")
        return None

    with (
        patch.object(charm, "_reconcile_storage", side_effect=reconcile_storage),
        patch.object(charm, "_get_state", side_effect=get_state),
    ):
        charm._reconcile(MagicMock(spec=ops.StorageAttachedEvent))

    assert calls == ["storage", "state"]


def test_secret_changed_observer_registered(harness: Harness):
    """
    arrange: given a charm being initialized.
    act: when the charm is set up.
    assert: the secret_changed event observer targets _on_secret_changed.
    """
    harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness.charm)

    observers = typing.cast(list[tuple[str, str, str, str]], jenkins_charm.framework._observers)

    assert any(
        method_name == "_on_secret_changed" and event_kind == "secret_changed"
        for _, method_name, _, event_kind in observers
    )
    assert hasattr(jenkins_charm, "_on_secret_changed")


def test_jcasc_environment_secrets_injected_during_reconcile(
    harness_container: HarnessWithContainer,
):
    """
    arrange: given a charm with jcasc-environment-secrets configured.
    act: when _reconcile is triggered.
    assert: the environment secrets are injected into jenkins_environment.
    """
    secret_id = f"secret:{secrets.token_hex(4)}"
    harness_container.harness.update_config({"jcasc-environment-secrets": secret_id})
    harness_container.harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    # Mock the secret retrieval to return test environment variables
    def mock_get_secret(**kwargs):
        mock_secret = MagicMock()
        mock_secret.get_content.return_value = {"VAR1": "value1", "VAR2": "value2"}
        return mock_secret

    # Capture the jenkins_environment dict passed to _reconcile_pebble
    captured_env = {}

    def capture_reconcile_pebble(container, state, jenkins_environment):
        captured_env.update(jenkins_environment)

    with (
        patch.object(jenkins_charm, "_reconcile_storage"),
        patch.object(
            jenkins_charm,
            "_reconcile_pre_startup_configurations",
            return_value="hash123",
        ),
        patch.object(jenkins_charm, "_reconcile_admin", return_value="secret"),
        patch("jenkins.Jenkins.wait_ready"),
        patch.object(jenkins_charm, "_reconcile_api_token"),
        patch.object(jenkins_charm, "_reconcile_agents"),
        patch.object(jenkins_charm, "_reconcile_agent_discovery"),
        patch.object(jenkins_charm, "_reconcile_plugins"),
        patch.object(
            jenkins_charm.model,
            "get_secret",
            side_effect=mock_get_secret,
        ),
        patch.object(
            jenkins_charm,
            "_reconcile_pebble",
            side_effect=capture_reconcile_pebble,
        ),
    ):
        jenkins_charm._reconcile(MagicMock(spec=ops.UpdateStatusEvent))

    # Verify the injected secrets are present in jenkins_environment
    assert captured_env.get("VAR1") == "value1"
    assert captured_env.get("VAR2") == "value2"


def test__on_secret_changed_updates_jenkins_env_from_new_secret_revision(
    harness_container: HarnessWithContainer,
):
    """
    arrange: given a secret with a tracked revision and a newer secret revision.
    act: when secret_changed triggers reconcile after the secret is updated.
    assert: new keys and changed values reach the Jenkins Pebble layer.
    """
    secret_id = f"secret:{secrets.token_hex(4)}"
    harness = harness_container.harness
    harness.update_config({"jcasc-environment-secrets": secret_id})
    harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness.charm)
    container = harness_container.container

    tracked_content = {"OIDC_CLIENT_ID": "old-client-id", "APP_ID": "old-app-id"}
    latest_content = dict(tracked_content)

    mock_secret = MagicMock()

    def get_content(*, refresh: bool = False) -> dict[str, str]:
        """Simulate Juju returning the tracked revision unless refreshed."""
        if refresh:
            tracked_content.clear()
            tracked_content.update(latest_content)
        return dict(tracked_content)

    mock_secret.get_content.side_effect = get_content
    admin_secret = MagicMock()
    admin_secret.get_content.return_value = {}

    def get_secret(**kwargs: typing.Any) -> MagicMock:
        """Return the environment secret by ID and the admin secret by label."""
        return mock_secret if kwargs.get("id") else admin_secret

    layers = []
    replan_mock = MagicMock()

    with (
        patch.object(jenkins_charm, "_reconcile_storage"),
        patch.object(
            jenkins_charm,
            "_reconcile_pre_startup_configurations",
            return_value="hash123",
        ),
        patch.object(jenkins_charm, "_reconcile_admin", return_value="secret"),
        patch("jenkins.Jenkins.wait_ready"),
        patch.object(jenkins_charm, "_reconcile_api_token"),
        patch.object(jenkins_charm, "_reconcile_agents"),
        patch.object(jenkins_charm, "_reconcile_agent_discovery"),
        patch.object(jenkins_charm, "_reconcile_plugins"),
        patch.object(jenkins_charm.model, "get_secret", side_effect=get_secret),
        patch.object(
            container, "add_layer", side_effect=lambda _, layer, **__: layers.append(layer)
        ),
        patch.object(container, "replan", replan_mock),
    ):
        jenkins_charm._reconcile(MagicMock(spec=ops.UpdateStatusEvent))
        initial_env = layers[-1].to_dict()["services"]["jenkins"]["environment"]
        assert initial_env["OIDC_CLIENT_ID"] == "old-client-id"
        assert initial_env["APP_ID"] == "old-app-id"

        latest_content.update(
            {
                "OIDC_CLIENT_ID": "new-client-id",
                "APP_ID": "new-app-id",
                "GITHUB_APP_ID": "123456",
            }
        )
        event = MagicMock(spec=ops.SecretChangedEvent)
        event.secret.id = secret_id
        jenkins_charm._on_secret_changed(event)

    updated_env = layers[-1].to_dict()["services"]["jenkins"]["environment"]
    assert updated_env["OIDC_CLIENT_ID"] == "new-client-id"
    assert updated_env["APP_ID"] == "new-app-id"
    assert updated_env["GITHUB_APP_ID"] == "123456"
    assert replan_mock.call_count == 2


def test__on_secret_changed_triggers_reconcile_for_matching_secret(
    harness_container: HarnessWithContainer,
):
    """
    arrange: given a charm with jcasc-environment-secrets configured.
    act: when _on_secret_changed is called with a matching secret URI.
    assert: _reconcile is triggered.
    """
    secret_id = f"secret:{secrets.token_hex(4)}"
    harness_container.harness.update_config({"jcasc-environment-secrets": secret_id})
    harness_container.harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    event = MagicMock(spec=ops.SecretChangedEvent)
    event.secret.id = secret_id

    with patch.object(jenkins_charm, "_reconcile") as reconcile_mock:
        jenkins_charm._on_secret_changed(event)

    reconcile_mock.assert_called_once_with(event)


def test__on_secret_changed_does_not_trigger_reconcile_for_unconfigured_secret(
    harness_container: HarnessWithContainer,
):
    """
    arrange: given a charm without jcasc-environment-secrets configured.
    act: when _on_secret_changed is called with a secret URI.
    assert: _reconcile is not triggered.
    """
    harness_container.harness.begin()
    jenkins_charm = typing.cast(JenkinsK8sOperatorCharm, harness_container.harness.charm)

    event = MagicMock(spec=ops.SecretChangedEvent)
    event.secret.id = "secret:some-other-secret"

    with patch.object(jenkins_charm, "_reconcile") as reconcile_mock:
        jenkins_charm._on_secret_changed(event)

    reconcile_mock.assert_not_called()
