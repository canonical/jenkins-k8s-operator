# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Functions to operate Jenkins."""

# pylint: disable=too-many-lines

import base64
import copy
import dataclasses
import functools
import hashlib
import io
import json
import logging
import re
import secrets
import shlex
import textwrap
import time
import typing
import xml.etree.ElementTree as ET  # nosec B405 - only serializes Jenkins API XML
from datetime import datetime, timedelta
from pathlib import Path
from time import sleep
from urllib.parse import unquote

import jenkinsapi.custom_exceptions
import jenkinsapi.jenkins
import ops
import requests
import tenacity
import yaml
from jenkinsapi.node import Node
from pydantic import HttpUrl

import state

logger = logging.getLogger(__name__)

WEB_PORT = 8080
JENKINS_PLUGIN_MANAGER_VERSION = "2.13.2"
LOGIN_PATH = "/login?from=%2F"
JENKINS_HEALTH_CHECK_PATH = "/health"
EXECUTABLES_PATH = Path("/srv/jenkins/")
JENKINS_HOME_PATH = Path("/var/lib/jenkins")
JENKINS_JNLP_SECRET_PATTERN = re.compile(r"[0-9a-fA-F]+")
SSH_PROXY_CONFIG_PATH = Path("/etc/ssh/ssh_config.d/00-jenkins-proxy.conf")
# Path to initial Jenkins password file
PASSWORD_FILE_PATH = JENKINS_HOME_PATH / "secrets/initialAdminPassword"
# Path to Jenkins admin API token
API_TOKEN_PATH = JENKINS_HOME_PATH / "secrets/apiToken"
JUJU_API_TOKEN = "juju_api_token"  # nosec
# Path to last executed Jenkins version file, required to override wizard installation
LAST_EXEC_VERSION_PATH = JENKINS_HOME_PATH / Path("jenkins.install.InstallUtil.lastExecVersion")
# Path to Jenkins version file, required to override wizard installation
WIZARD_VERSION_PATH = JENKINS_HOME_PATH / Path("jenkins.install.UpgradeWizard.state")
# The Jenkins bootstrapping config path
CONFIG_FILE_PATH = JENKINS_HOME_PATH / "config.xml"
# The JCasC configuration file path
JCASC_CONFIG_PATH = JENKINS_HOME_PATH / "jenkins.yaml"
# The Jenkins plugins installation directory
PLUGINS_PATH = JENKINS_HOME_PATH / "plugins"
# The Jenkins logging configuration path
LOGGING_CONFIG_PATH = JENKINS_HOME_PATH / "logging.properties"
# The Jenkins logging path as defined in templates/logging.properties file
LOGGING_PATH = JENKINS_HOME_PATH / "logs/jenkins.log"
USER = "jenkins"
GROUP = "jenkins"
BUILT_IN_NODE_NAME = "Built-In Node"
# The Jenkins stable version RSS feed URL
RSS_FEED_URL = "https://www.jenkins.io/changelog-stable/rss.xml"
# The Jenkins WAR downloads page
WAR_DOWNLOAD_URL = "https://updates.jenkins.io/download/war"
# Java system property to run Jenkins in headless mode
SYSTEM_PROPERTY_HEADLESS = "java.awt.headless=true"
# Java system property to load logging configuration from file
SYSTEM_PROPERTY_LOGGING = f"java.util.logging.config.file={LOGGING_CONFIG_PATH}"
DEFAULT_JENKINS_CONFIG = "templates/jenkins-config.xml"
JENKINS_LOGGING_CONFIG = "templates/logging.properties"

ONLINE_CHECK_NAME = "online"

ADMIN_USER = "admin"


class JenkinsError(Exception):
    """Base exception for Jenkins errors."""


class JenkinsPluginError(JenkinsError):
    """An error occurred installing Jenkins plugin."""


class JenkinsBootstrapError(JenkinsError):
    """An error occurred during the bootstrapping process."""


class ValidationError(Exception):
    """An unexpected data is encountered."""


class Environment(typing.TypedDict):
    """Dictionary mapping of Jenkins environment variables.

    Attributes:
        JENKINS_HOME: The Jenkins home directory.
        JENKINS_PREFIX: The prefix in which Jenkins will be accessible.
        CASC_JENKINS_CONFIG: Path to the JCasC configuration file.
        JENKINS_ADMIN_PASSWORD: The admin password for JCasC secret interpolation.
        CONFIGURATION_HASH: The hash of the JCasC configurations applied.
    """

    JENKINS_HOME: str
    JENKINS_PREFIX: str
    CASC_JENKINS_CONFIG: str
    JENKINS_ADMIN_PASSWORD: str
    CONFIGURATION_HASH: str


@dataclasses.dataclass(frozen=True)
class Credentials:
    """Information needed to log into Jenkins.

    Attributes:
        username: The Jenkins account username used to log into Jenkins.
        password_or_token: The Jenkins API token or account password used to log into Jenkins.
    """

    username: str
    password_or_token: str


def get_admin_credentials(container: ops.Container) -> Credentials:
    """Retrieve admin credentials.

    Args:
        container: The Jenkins workload container to interact with filesystem.

    Returns:
        The Jenkins admin account credentials.
    """
    try:
        password_file_contents = str(container.pull(PASSWORD_FILE_PATH, encoding="utf-8").read())
        return Credentials(username=ADMIN_USER, password_or_token=password_file_contents.strip())
    except ops.pebble.PathError as exc:
        logger.debug("Admin password not yet setup.")
        raise JenkinsBootstrapError("Admin password not yet setup.") from exc


def get_api_credentials(container: ops.Container) -> Credentials:
    """Retrieve admin API credentials.

    Args:
        container: The Jenkins workload container.

    Returns:
        Credentials: The Jenkins API Credentials.

    Raises:
        JenkinsBootstrapError: if no API credential has been setup yet.
    """
    try:
        token = str(container.pull(API_TOKEN_PATH, encoding="utf-8").read())
        return Credentials(username=ADMIN_USER, password_or_token=token.strip())
    except ops.pebble.PathError as exc:
        logger.debug("Admin API token not yet setup.")
        raise JenkinsBootstrapError("Admin API credentials not yet setup.") from exc


class Jenkins:
    """Wrapper for Jenkins functionality.

    Attrs:
        web_url: the Jenkins web URL.
        login_url: the Jenkins login URL.
        version: the Jenkins version.
    """

    def __init__(self, jenkins_prefix: str, admin_password: str, container: ops.Container):
        """Construct a Jenkins class.

        Args:
            jenkins_prefix: The URL path prefix where Jenkins is exposed.
            admin_password: The Jenkins admin password.
            container: The Jenkins workload container.
        """
        self._jenkins_prefix = jenkins_prefix
        self._admin_password = admin_password
        self._container = container

    @property
    def web_url(self) -> str:
        """Get the Jenkins web URL.

        Returns: the web URL.
        """
        return f"http://localhost:{WEB_PORT}{self._jenkins_prefix}"

    @property
    def login_url(self) -> str:
        """Get the Jenkins login URL.

        Returns: the login URL.
        """
        return f"{self.web_url}{LOGIN_PATH}"

    @property
    def version(self) -> str:
        """Get the Jenkins server version.

        Raises:
            JenkinsError: if Jenkins is unreachable.

        Returns:
            The Jenkins server version.
        """
        try:
            return requests.get(self.web_url, timeout=10).headers["X-Jenkins"]
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
        ) as exc:
            logger.error("Failed to get Jenkins version, %s", exc)
            raise JenkinsError("Failed to get Jenkins version.") from exc

    def _is_ready(self) -> bool:
        """Check if Jenkins webserver is ready.

        Returns:
            True if Jenkins server is online. False otherwise.
        """
        try:
            return requests.get(self.login_url, timeout=10).ok
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            return False

    def _is_api_ready(self) -> bool:
        """Check if Jenkins API is fully functional (crumb issuance works).

        This is a stronger readiness check than _is_ready. Jenkins may serve pages
        (login_url returns 200) before its security subsystem is fully initialized.
        This method verifies that the crumb issuer endpoint is functional, which is
        required for API token generation during bootstrap.

        Returns:
            True if Jenkins API is fully functional. False otherwise.
        """
        try:
            resp = requests.get(
                f"{self.web_url}/crumbIssuer/api/json",
                auth=("admin", self._admin_password),
                timeout=10,
            )
            return resp.ok and "crumb" in resp.json()
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.JSONDecodeError,
        ):
            return False

    def wait_ready(
        self, timeout: int = 300, check_interval: int = 10, api_ready: bool = True
    ) -> None:
        """Wait until Jenkins service is up.

        Args:
            timeout: Time in seconds to wait for jenkins to become ready in 10 second intervals.
            check_interval: Time in seconds to wait between ready checks.
            api_ready: Whether to require API readiness (crumb issuer available) instead of
                only web readiness.

        Raises:
            TimeoutError: if Jenkins status check did not pass within the timeout duration.
        """
        start = time.monotonic()
        logger.info(
            "phase=wait_ready start web_url=%s api_ready=%s timeout=%s check_interval=%s",
            self.web_url,
            api_ready,
            timeout,
            check_interval,
        )
        try:
            if api_ready:
                result = _wait_for(
                    self._is_api_ready, timeout=timeout, check_interval=check_interval
                )
            else:
                result = _wait_for(self._is_ready, timeout=timeout, check_interval=check_interval)
            logger.info(
                "phase=wait_ready success web_url=%s api_ready=%s elapsed_s=%.2f",
                self.web_url,
                api_ready,
                time.monotonic() - start,
            )
            return result
        except TimeoutError as exc:
            logger.warning(
                "phase=wait_ready timeout web_url=%s api_ready=%s elapsed_s=%.2f",
                self.web_url,
                api_ready,
                time.monotonic() - start,
            )
            raise TimeoutError("Timed out waiting for Jenkins to become ready.") from exc

    def get_admin_user_client(self) -> jenkinsapi.jenkins.Jenkins:
        """Get the Jenkins client.

        Args:
            client_credentials: The credentials of a Jenkins user with access to the Jenkins API.

        Returns:
            The Jenkins client.
        """
        return jenkinsapi.jenkins.Jenkins(
            baseurl=self.web_url,
            username=ADMIN_USER,
            password=self._admin_password,
            timeout=60,
        )

    def get_admin_api_client(self) -> jenkinsapi.jenkins.Jenkins:
        """Get the Jenkins client authenticated with admin API token.

        Returns:
            The Jenkins client authenticated with admin API token.

        Raises:
            JenkinsBootstrapError: if admin API credentials are not yet available.
        """
        try:
            credentials = get_api_credentials(self._container)
            return jenkinsapi.jenkins.Jenkins(
                baseurl=self.web_url,
                username=credentials.username,
                password=credentials.password_or_token,
                timeout=60,
            )
        except JenkinsBootstrapError as exc:
            logger.debug("Admin API credentials not yet available.")
            raise JenkinsBootstrapError("Admin API credentials not yet available.") from exc

    def _get_api_client(self) -> jenkinsapi.jenkins.Jenkins:
        """Get the Jenkins client.

        Returns:
            The Jenkins client.
        """
        credentials = get_api_credentials(self._container)
        return jenkinsapi.jenkins.Jenkins(
            baseurl=self.web_url,
            username=credentials.username,
            password=credentials.password_or_token,
            timeout=60,
        )

    @tenacity.retry(
        stop=tenacity.stop_after_attempt(5),
        wait=tenacity.wait_exponential(multiplier=2, min=2, max=30),
        retry=tenacity.retry_if_exception_type(jenkinsapi.custom_exceptions.JenkinsAPIException),
        before_sleep=tenacity.before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def generate_admin_user_token(self) -> None:
        """Generate and store the admin user API token with retry.

        Creates a fresh client on each attempt to ensure a new session/crumb pair.

        Raises:
            JenkinsBootstrapError: if the token can not be generated after retries.
        """
        try:
            client = self.get_admin_user_client()
            token: str = client.generate_new_api_token(JUJU_API_TOKEN)
            self._container.push(API_TOKEN_PATH, token, user=USER, group=GROUP)
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            # Check if security is disabled before retrying
            try:
                check_response = requests.get(
                    f"{self.web_url}/manage/api/json?tree=useSecurity",
                    timeout=10,
                )
                if check_response.status_code == 200 and not check_response.json()["useSecurity"]:
                    # Security disabled — write placeholder token
                    self._container.push(
                        API_TOKEN_PATH,
                        f"placeholder-{secrets.token_hex(16)}",
                        user=USER,
                        group=GROUP,
                    )
                    return
            except (requests.exceptions.JSONDecodeError, KeyError):
                logger.error("Failed parsing jenkins's security config, will retry")
            logger.warning(
                "Token generation failed (API response may indicate crumb/session race): %s",
                exc,
            )
            raise JenkinsBootstrapError("Failed to generate user token.") from exc

    def get_node_secret(self, node_name: str) -> str:
        """Get node secret from jenkins.

        Args:
            node_name: The registered node to fetch the secret from.

        Returns:
            The Jenkins agent node secret.

        Raises:
            JenkinsError: if an error occurred running groovy script getting the node secret.
        """
        client = self._get_api_client()
        try:
            script = (
                f"println(jenkins.model.Jenkins.getInstance()"
                f'.getComputer("{node_name}").getJnlpMac())'
            )
            secret = client.run_groovy_script(script).strip()
            if not JENKINS_JNLP_SECRET_PATTERN.fullmatch(secret):
                raise JenkinsError(f"No valid JNLP secret for node {node_name}.")
            return secret
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to run get_node_secret groovy script, %s", exc)
            raise JenkinsError("Failed to run groovy script getting node secret.") from exc

    def _get_node_config(self, agent_meta: state.AgentMeta) -> dict[str, typing.Any]:
        """Get agent node configuration dictionary values.

        Args:
            agent_meta: The Jenkins agent metadata to create the node from.

        Returns:
            A dictionary mapping of agent configuration values.
        """
        client = self._get_api_client()
        node = Node(
            jenkins_obj=client,
            baseurl=self.web_url,
            nodename=agent_meta.name,
            node_dict={
                "num_executors": int(agent_meta.executors),
                "node_description": agent_meta.name,
                "remote_fs": agent_meta.remote_fs or "/var/lib/jenkins",
                "labels": agent_meta.labels,
                "exclusive": False,
            },
            poll=False,
        )
        attribs = node.get_node_attributes()
        meta = json.loads(attribs["json"])

        meta["launcher"]["webSocket"] = True
        attribs["json"] = json.dumps(meta)
        return attribs

    def add_agent_node(self, agent_meta: state.AgentMeta) -> None:
        """Add a Jenkins agent node.

        Args:
            agent_meta: The Jenkins agent metadata to create the node from.

        Raises:
            JenkinsError: if an error occurred running groovy script creating the node.
        """
        client = self._get_api_client()
        try:
            config = self._get_node_config(agent_meta=agent_meta)
            client.create_node_with_config(name=agent_meta.name, config=config)
        except jenkinsapi.custom_exceptions.AlreadyExists:
            pass
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to add agent node, %s", exc)
            raise JenkinsError("Failed to add agent node.") from exc

    def reconcile_agent_node(self, node: Node, agent_meta: state.AgentMeta) -> None:
        """Reconcile an existing agent node with relation metadata.

        The complete agent metadata is accepted here so all node properties owned
        by this relation can be reconciled in one configuration update. The node
        name is the identity; executors and labels are always managed, while the
        remote filesystem is managed only when explicitly supplied.

        Args:
            node: The existing Jenkins agent node.
            agent_meta: The desired agent metadata.

        Raises:
            JenkinsError: if an error occurred updating the node configuration.
        """
        try:
            config_tree = node._get_config_element_tree()  # pylint: disable=protected-access
            desired_elements = {
                "numExecutors": str(agent_meta.executors),
                "label": agent_meta.labels,
            }
            if agent_meta.remote_fs is not None:
                desired_elements["remoteFS"] = agent_meta.remote_fs

            changed = False
            for element_name, desired_value in desired_elements.items():
                element = config_tree.find(element_name)
                if element is None:
                    element = ET.SubElement(config_tree, element_name)
                    current_value = ""
                else:
                    current_value = element.text or ""
                if element_name == "remoteFS":
                    values_match = current_value.rstrip("/") == desired_value.rstrip("/")
                else:
                    values_match = current_value == desired_value
                if not values_match:
                    element.text = desired_value
                    changed = True
            if changed:
                node.upload_config(ET.tostring(config_tree))
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to reconcile agent node configuration, %s", exc)
            raise JenkinsError("Failed to reconcile agent node configuration.") from exc

    def list_agent_nodes(self) -> list[jenkinsapi.node.Node]:
        """Get agent nodes from Jenkins.

        Raises:
            JenkinsError: if there was an error listing agent nodes.

        Returns:
            Registered Jenkins agent nodes.
        """
        client = self._get_api_client()
        try:
            return client.get_nodes().values()
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to list agent nodes, %s", exc)
            raise JenkinsError("Failed to list agent nodes.") from exc

    def remove_agent_node(self, agent_name: str) -> None:
        """Remove a Jenkins agent node.

        Args:
            agent_name: The agent node name to remove.

        Raises:
            JenkinsError: if an error occurred running groovy script removing the node.
        """
        client = self._get_api_client()
        try:
            client.delete_node(nodename=agent_name)
        except jenkinsapi.custom_exceptions.UnknownNode:
            logger.info("Agent node %s is already absent", agent_name)
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to delete agent node, %s", exc)
            raise JenkinsError("Failed to delete agent node.") from exc

    def _is_shutdown(self, client: jenkinsapi.jenkins.Jenkins) -> bool:
        """Return status of Jenkins whether it is shutting down.

        Args:
            client: The API client used to communicate with the Jenkins server.

        Returns:
            True if the Jenkins server is shutdown, False otherwise.
        """
        try:
            res = client.requester.get_url(self.web_url)
        except requests.ConnectionError:
            # If jenkins is unavailable to connect, it is shutting down.
            return True
        return res.status_code == 503

    def _wait_jenkins_job_shutdown(self, client: jenkinsapi.jenkins.Jenkins) -> None:
        """Wait for jenkins to finish the job and shutdown.

        Args:
            client: The API client used to communicate with the Jenkins server.

        Raises:
            TimeoutError: if it timed out waiting for jenkins to be shutdown. It could be caused by
                a long running job.
        """
        try:
            _wait_for(
                functools.partial(self._is_shutdown, client),
                timeout=300,
                check_interval=1,
            )
        except TimeoutError as exc:
            raise TimeoutError("Timed out waiting for Jenkins to be shutdown.") from exc

    def safe_restart(self) -> None:
        """Safely restart Jenkins server after all jobs are done executing.

        Raises:
            JenkinsError: if there was an API error calling safe restart.
        """
        client = self._get_api_client()
        try:
            # Workaround for https://github.com/pycontribs/jenkinsapi/issues/844
            client.safe_restart(wait_for_reboot=False)
            self._wait_jenkins_job_shutdown(client)
        except (
            requests.exceptions.HTTPError,
            requests.exceptions.ConnectionError,
            jenkinsapi.custom_exceptions.JenkinsAPIException,
        ) as exc:
            logger.error("Failed to restart Jenkins, %s", exc)
            raise JenkinsError("Failed to restart Jenkins safely.") from exc

    # This groovy script is tested in integration test.
    def _invalidate_sessions(self) -> int:  # pragma: no cover
        """Invalidate active Jenkins user sessions and return renewed user count."""
        client = self._get_api_client()
        result = client.run_groovy_script("""
    import jenkins.model.Jenkins;
    import jenkins.security.seed.UserSeedProperty;
    def renewed = 0;
    def skipped = 0;
    if (UserSeedProperty.DISABLE_USER_SEED) {
        println "session_seed_revocation_disabled=true renewed=0 skipped=0";
    } else {
        Jenkins.instance.getAllUsers().each { user ->
            def seed = user.getProperty(UserSeedProperty.class);
            if (seed != null) {
                seed.renewSeed();
                user.save();
                renewed++;
            } else {
                skipped++;
            }
        }
        println "session_seed_revocation_disabled=false renewed=${renewed} skipped=${skipped}";
    }""")
        result = (result or "").strip()
        match = re.search(
            r"session_seed_revocation_disabled=(true|false) renewed=(\d+) skipped=(\d+)",
            result,
        )
        if match is None:
            logger.warning("phase=session_seed_revocation unexpected_result=%s", result)
            return 0
        disabled = match.group(1) == "true"
        renewed = int(match.group(2))
        skipped = int(match.group(3))
        if disabled:
            logger.warning("phase=session_seed_revocation disabled=true")
        logger.info(
            "phase=session_seed_revocation disabled=%s renewed=%d skipped=%d",
            disabled,
            renewed,
            skipped,
        )
        return renewed

    # This groovy script is tested in integration test.
    def _set_new_password(self, new_password: str) -> None:  # pragma: no cover
        """Set new password for admin user.

        Args:
            new_password: New password to set for admin user.
        """
        client = self._get_api_client()
        client.run_groovy_script(
            'User.getById("admin",false).addProperty(hudson.security.'
            "HudsonPrivateSecurityRealm.Details"
            f'.fromPlainPassword("{new_password}"));'
        )

    def rotate_credentials(self, container: ops.Container) -> str:
        """Invalidate all Jenkins sessions and create new password for admin account.

        Args:
            container: The workload container.

        Raises:
            JenkinsError: if any error happened running the groovy script to invalidate sessions.

        Returns:
            The new generated password.
        """
        new_password = secrets.token_hex(16)
        try:
            self._invalidate_sessions()
            self._set_new_password(new_password)
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to invalidate sessions, %s", exc)
            raise JenkinsError("Failed to invalidate sessions") from exc
        container.push(
            PASSWORD_FILE_PATH,
            new_password,
            encoding="utf-8",
            user=USER,
            group=GROUP,
        )
        return new_password

    def remove_unlisted_plugins(
        self, plugins: typing.Iterable[str] | None, container: ops.Container
    ) -> None:
        """Remove plugins that are not in the list of desired plugins.

        Args:
            plugins: The list of plugins that can be installed.
            container: The workload container.

        Raises:
            JenkinsPluginError: if there was an error removing unlisted plugin or there are plugins
                currently being installed.
            JenkinsError: if there was an error restarting Jenkins after removing the plugin.
            TimeoutError: if it took too long to restart Jenkins after removing the plugin.
        """
        if not plugins:
            return

        try:
            _wait_plugins_install(container=container)
        except TimeoutError as exc:
            raise JenkinsPluginError("Plugins currently being installed.") from exc

        client = self._get_api_client()
        res = client.run_groovy_script("""
    def plugins = jenkins.model.Jenkins.instance.getPluginManager().getPlugins()
    plugins.each {
        println "${it.getShortName()} (${it.getVersion()}) => ${it.getDependencies()}"
    }
    """)
        dependency_lookup = _build_dependencies_lookup(res.splitlines())
        allowed_plugins = _get_allowed_plugins(plugins, dependency_lookup)
        plugins_to_remove = set(dependency_lookup.keys()) - set(allowed_plugins)
        if not plugins_to_remove:
            return

        try:
            client.delete_plugins(plugin_list=plugins_to_remove, restart=False)
        except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
            logger.error("Failed to remove the following plugins: %s, %s", plugins_to_remove, exc)
            raise JenkinsPluginError("Failed to remove plugins.") from exc

        logger.debug("Removed %s", plugins_to_remove)
        top_level_plugins = _filter_dependent_plugins(plugins_to_remove, dependency_lookup)
        try:
            # Do not use Jenkins /safeRestart here. Removing the monitoring
            # plugin can make its servlet-filter cleanup fail before Jenkins
            # exits (JENKINS-70352), leaving the process stuck in Restarting.
            container.restart(state.JENKINS_SERVICE_NAME)
            self.wait_ready()
        except (JenkinsError, TimeoutError) as exc:
            logger.error("Failed to restart Jenkins after removing plugins, %s", exc)
            raise

        _set_jenkins_system_message(
            message="The following plugins have been removed by the system administrator: "
            f"{', '.join(top_level_plugins)}\n"
            f"To allow the plugins, please include them in the plugins configuration of the charm.",
            client=client,
        )


def _wait_for(
    func: typing.Callable[[], typing.Any], timeout: int = 300, check_interval: int = 10
) -> typing.Any:
    """Wait for function execution to become truthy.

    Args:
        func: A callback function to wait to return a truthy value.
        timeout: Time in seconds to wait for function result to become truthy.
        check_interval: Time in seconds to wait between ready checks.

    Raises:
        TimeoutError: if the callback function did not return a truthy value within timeout.
    """
    start_time = now = datetime.now()
    min_wait_seconds = timedelta(seconds=timeout)
    while now - start_time < min_wait_seconds:
        result = func()
        if result:
            return result
        now = datetime.now()
        sleep(check_interval)
    result = func()
    if result:
        return result
    raise TimeoutError()


class StorageMountError(JenkinsBootstrapError):
    """Represents an error probing for Jenkins storage mount.

    Attributes:
        msg: Explanation of the error.
    """

    def __init__(self, msg: str):
        """Initialize a new instance of the StorageMountError exception.

        Args:
            msg: Explanation of the error.
        """
        self.msg = msg


def is_storage_ready(container: typing.Optional[ops.Container]) -> bool:
    """Return whether the Jenkins home directory is mounted and owned by jenkins.

    Args:
        container: The Jenkins workload container.

    Raises:
        StorageMountError: if there was an error getting storage information.

    Returns:
        True if home directory is mounted and owned by jenkins, False otherwise.
    """
    if not container or not container.can_connect():
        return False
    mount_info: str = container.pull("/proc/mounts").read()
    if str(JENKINS_HOME_PATH) not in mount_info:
        return False
    proc: ops.pebble.ExecProcess = container.exec(["stat", "-c", "%U", str(JENKINS_HOME_PATH)])
    try:
        stdout, _ = proc.wait_output()
    except (ops.pebble.ChangeError, ops.pebble.ExecError) as exc:
        raise StorageMountError("Error fetching storage ownership info.") from exc
    return "jenkins" in stdout


def is_jenkins_ready(container: typing.Optional[ops.Container]) -> bool:
    """Return whether the Jenkins service is running and operational.

    Args:
        container: The Jenkins workload container.

    Returns:
        True if Jenkins service is ready and healthy. False otherwise.
    """
    if not container or not container.can_connect():
        return False
    try:
        online_check = container.get_check(ONLINE_CHECK_NAME)
    except ops.ModelError:
        logger.warning("Jenkins service not yet initialized", exc_info=True)
        return False
    return online_check.status == ops.pebble.CheckStatus.UP


def _install_config(container: ops.Container, filename: str, destination_path: Path) -> None:
    """Install jenkins-config.xml.

    Args:
        container: The Jenkins workload container.
        filename: the source file to copy contents from.
        destination_path: the target path.

    Raises:
        JenkinsBootstrapError: if the config can not be installed.

    """
    try:
        jenkins_config_file = Path(filename).read_text(encoding="utf-8")
        container.push(
            destination_path,
            jenkins_config_file,
            user=USER,
            group=GROUP,
            make_dirs=True,
        )
    except ops.pebble.PathError as exc:
        raise JenkinsBootstrapError("Failed to install configuration.") from exc


def _install_configs(container: ops.Container, jenkins_config_file: str) -> None:
    """Install jenkins-config.xml and logging files.

    Args:
        container: The Jenkins workload container.
        jenkins_config_file: the path to the Jenkins configuration file to install.
    """
    _install_config(container, jenkins_config_file, CONFIG_FILE_PATH)


def install_default_config(container: ops.Container) -> None:
    """Install default jenkins-config.xml.

    Args:
        container: The Jenkins workload container.
    """
    _install_config(container, DEFAULT_JENKINS_CONFIG, CONFIG_FILE_PATH)


def install_logging_config(container: ops.Container) -> None:
    """Install logging config.

    Args:
        container: The Jenkins workload container.
    """
    # Logs directory needs to be created for Jenkins to write logs upon initialization
    container.make_dir(LOGGING_PATH.parent, make_parents=True, user=USER, group=GROUP)
    _install_config(container, JENKINS_LOGGING_CONFIG, LOGGING_CONFIG_PATH)


def _get_groovy_proxy_args(proxy_config: state.ProxyConfig) -> typing.Iterable[str]:
    """Get proxy arguments for proxy configuration Groovy script.

    Args:
        proxy_config: The proxy settings to apply.

    Yields:
        Groovy script proxy arguments.
    """
    if proxy_config.https_proxy:
        yield f"'{proxy_config.https_proxy.host}'"
        yield f"{proxy_config.https_proxy.port}"
        yield f"'{unquote(proxy_config.https_proxy.username or '')}'"
        yield f"'{unquote(proxy_config.https_proxy.password or '')}'"
    else:
        # http proxy and https proxy value cannot both be None since proxy_config would be parsed
        # as None.
        proxy_config.http_proxy = typing.cast(HttpUrl, proxy_config.http_proxy)
        yield f"'{proxy_config.http_proxy.host}'"
        yield f"{proxy_config.http_proxy.port}"
        yield f"'{unquote(proxy_config.http_proxy.username or '')}'"
        yield f"'{unquote(proxy_config.http_proxy.password or '')}'"
    if proxy_config.no_proxy:
        yield f"'{proxy_config.no_proxy}'"


PLUGIN_NAME_GROUP = r"^([a-zA-Z0-9-_]+)"
WHITESPACE = r"\s*"
VERSION_GROUP = r"\((.*?)\)"
DEPENDENCIES_GROUP = r"\[(.*?)\]"
PLUGIN_CAPTURE = rf"{PLUGIN_NAME_GROUP}{WHITESPACE}{VERSION_GROUP}"
PLUGIN_LINE_CAPTURE = rf"{PLUGIN_CAPTURE} => {DEPENDENCIES_GROUP}"


def _get_plugin_name(plugin_info: str) -> str:
    """Get plugin name given a plugin info string of format <plugin-shortname> (<plugin-version>).

    Args:
        plugin_info: Text containing plugin name and plugin version.

    Raises:
        ValidationError: if the plugin info string does not conform to expected format.

    Returns:
        The plugin shortname.
    """
    match = re.match(PLUGIN_CAPTURE, plugin_info)
    if not match:
        raise ValidationError(f"No plugin matched in: {plugin_info}")
    return match.group(1)


def _plugin_temporary_files_exist(container: ops.Container) -> bool:
    """Check if plugin temporary file exists in the plugins installation directory.

    Args:
        container: The Jenkins workload container.

    Returns:
        True if temporary plugin download file exists, False otherwise.
    """
    if container.list_files(path=str(PLUGINS_PATH), pattern="*.tmp"):
        logger.warning("Plugins being downloaded, waiting until further actions.")
        return True
    return False


def _wait_plugins_install(container: ops.Container, timeout: int = 60 * 5) -> None:
    """Wait until all plugins are installed.

    This function checks for any .tmp files in the plugins directory which indicates that a user
    might be installing plugins through the UI.

    Args:
        container: The Jenkins workload container.
        timeout: Timeout in seconds to wait for plugins to be installed.
    """
    _wait_for(
        lambda: not _plugin_temporary_files_exist(container),
        timeout=timeout,
        check_interval=5,
    )


def _build_dependencies_lookup(
    plugin_dependency_outputs: typing.Iterable[str],
) -> dict[str, tuple[str, ...]]:
    """Build a lookup table of plugin short name to list of dependency plugin's short names.

    Args:
        plugin_dependency_outputs: The plugin dependency output from Jenkins Groovy script.

    Returns:
        The dependency lookup table.
    """
    dependency_lookup: dict[str, tuple[str, ...]] = {}
    for line in plugin_dependency_outputs:
        match = re.match(PLUGIN_LINE_CAPTURE, line)
        if not match:
            continue
        plugin, dependencies = match.group(1), match.group(3)
        if not dependencies:
            dependency_lookup[plugin] = ()
            continue
        try:
            dependency_lookup[plugin] = tuple(
                _get_plugin_name(dependency) for dependency in dependencies.split(", ")
            )
        except ValidationError as exc:
            logger.error("Invalid plugin dependency, %s", exc)
            continue
    return dependency_lookup


def _get_allowed_plugins(
    allowed_plugins: typing.Iterable[str],
    dependency_lookup: typing.Mapping[str, typing.Iterable[str]],
    seen: set[str] | None = None,
) -> typing.Iterable[str]:
    """Get the plugin short names of allowed plugins and their dependencies.

    Args:
        allowed_plugins: The allowed plugins short names to add to allowed plugins with their
            dependencies.
        dependency_lookup: The plugin dependency lookup table.
        seen: Whether the plugin has been yielded already during recursive traversal.

    Yields:
        The allowed plugin short name.
    """
    if seen is None:
        seen = set()
    for plugin in allowed_plugins:
        if plugin in seen:
            continue
        yield plugin
        seen.add(plugin)
        try:
            dependencies = dependency_lookup[plugin]
        except KeyError:
            logger.warning("Plugin %s not found in dependency lookup.", plugin)
            continue
        yield from _get_allowed_plugins(dependencies, dependency_lookup, seen)


def _filter_dependent_plugins(
    plugins: typing.Iterable[str],
    dependency_lookup: typing.Mapping[str, typing.Iterable[str]],
) -> set[str]:
    """Filter out dependencies from the iterable consisting of all plugins.

    This method filters out any plugins that is a dependency of another plugin, returning top level
    plugins only.

    Args:
        plugins: Plugins to filter out dependency plugins from.
        dependency_lookup: The dependency lookup table.

    Returns:
        All plugins that are not dependency of another plugin.
    """
    dependent_plugins: set[str] = set()
    for _, dependencies in dependency_lookup.items():
        dependent_plugins = dependent_plugins.union(dependencies)
    return set(plugins) - dependent_plugins


def _set_jenkins_system_message(message: str, client: jenkinsapi.jenkins.Jenkins) -> None:
    """Set a system message on Jenkins.

    Args:
        message: The system message to display.
        client: The API client used to communicate with the Jenkins server.

    Raises:
        JenkinsError: if the groovy script to set system message failed.
    """
    try:
        # escape newline character to set the message in the script as a single line string.
        message = "\\n".join(message.split("\n"))
        script = textwrap.dedent(f"""
            Jenkins j = Jenkins.instance
            j.systemMessage = "{message}"
            """)
        client.run_groovy_script(script)
    except jenkinsapi.custom_exceptions.JenkinsAPIException as exc:
        logger.error("Failed to set system message, %s", exc)
        raise JenkinsError("Failed to set system message.") from exc


def reconcile_ssh_proxy_config(
    container: ops.Container, proxy_config: state.SshProxyConfig | None
) -> None:
    """Reconcile the charm-managed OpenSSH HTTP CONNECT proxy drop-in.

    Args:
        container: The Jenkins workload container.
        proxy_config: The optional SSH proxy settings.

    """
    if proxy_config is None:
        container.remove_path(SSH_PROXY_CONFIG_PATH, recursive=True)
        return

    host = f"[{proxy_config.host}]" if ":" in proxy_config.host else proxy_config.host
    endpoint = shlex.quote(f"{host}:{proxy_config.port}".replace("%", "%%"))
    container.push(
        SSH_PROXY_CONFIG_PATH,
        f"Host *\n    ProxyCommand /usr/bin/nc -X connect -x {endpoint} %h %p\n",
        make_dirs=True,
        permissions=0o644,
        user="root",
        group="root",
    )


def unlock_wizard(container: ops.Container, version: str) -> None:
    """Write to executed version and updated version file to bypass Jenkins setup wizard.

    Args:
        container: The Jenkins workload container.
        version: The version to write to the files to bypass the wizard.

    Raises:
        JenkinsBootstrapError: if the wizard can not be unlocked.
    """
    try:
        container.push(
            LAST_EXEC_VERSION_PATH,
            version,
            encoding="utf-8",
            make_dirs=True,
            user=USER,
            group=GROUP,
        )
        container.push(
            WIZARD_VERSION_PATH,
            version,
            encoding="utf-8",
            make_dirs=True,
            user=USER,
            group=GROUP,
        )
    except ops.pebble.PathError as exc:
        raise JenkinsError("Failed to unlock wizard.") from exc


def install_plugins(
    container: ops.Container,
    plugins: list[str],
    proxy_config: state.ProxyConfig | None = None,
) -> None:
    """Install Jenkins plugins.

    Download Jenkins plugins. A restart is required for the changes to take effect.

    Args:
        container: The Jenkins workload container.
        plugins: The list of plugins to install.
        proxy_config: The proxy settings to apply.

    Raises:
        JenkinsBootstrapError: if an error occurred installing the plugin.
    """
    plugin_names = sorted(set(plugins))
    logger.info(
        "phase=plugin_install start manager_version=%s plugin_count=%d plugins=%s "
        "proxy_configured=%s timeout_s=600",
        JENKINS_PLUGIN_MANAGER_VERSION,
        len(plugin_names),
        plugin_names,
        proxy_config is not None,
    )
    proxy_args = [] if not proxy_config else _get_java_proxy_args(proxy_config)
    command = [
        "java",
        *proxy_args,
        "-jar",
        f"jenkins-plugin-manager-{JENKINS_PLUGIN_MANAGER_VERSION}.jar",
        "-w",
        "jenkins.war",
        "-d",
        str(PLUGINS_PATH),
        "-p",
        " ".join(plugin_names),
        "--latest",
    ]
    timeout_s = 600
    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    started_at = time.monotonic()
    try:
        proc: ops.pebble.ExecProcess = container.exec(
            command,
            working_dir=str(EXECUTABLES_PATH),
            timeout=timeout_s,
            user=USER,
            group=GROUP,
            stdout=stdout_buffer,
            stderr=stderr_buffer,
        )
        proc.wait()
    except ops.pebble.Error as exc:
        elapsed_s = time.monotonic() - started_at
        change = getattr(exc, "change", None)
        tasks = getattr(change, "tasks", []) if change else []
        task_summaries = [
            {
                "status": getattr(task, "status", None),
                "summary": getattr(task, "summary", None),
            }
            for task in tasks
        ]
        logger.error(
            "phase=plugin_install failed elapsed_s=%.1f error_type=%s "
            "change_id=%s change_status=%s change_summary=%s tasks=%s error=%s",
            elapsed_s,
            type(exc).__name__,
            getattr(change, "id", None),
            getattr(change, "status", None),
            getattr(change, "summary", None),
            task_summaries,
            exc,
        )
        _log_plugin_install_output(stdout_buffer.getvalue(), stderr_buffer.getvalue())
        _log_plugin_install_processes(container)
        raise JenkinsBootstrapError("Failed to install plugins.") from exc
    else:
        logger.info(
            "phase=plugin_install completed elapsed_s=%.1f plugin_count=%d",
            time.monotonic() - started_at,
            len(plugin_names),
        )


def _log_plugin_install_output(stdout: str, stderr: str) -> None:
    """Log bounded, redacted plugin-manager output after a failure."""
    logger.error(
        "phase=plugin_install output stdout_lines=%d stdout_tail=%s "
        "stderr_lines=%d stderr_tail=%s",
        len(stdout.splitlines()),
        _safe_plugin_install_output_tail(stdout),
        len(stderr.splitlines()),
        _safe_plugin_install_output_tail(stderr),
    )


def _safe_plugin_install_output_tail(output: str) -> str:
    """Return a bounded output tail with common secret values redacted."""
    tail = "\n".join(output.splitlines()[-50:])[-8192:]
    return re.sub(
        r"(?i)(password|passwd|token|authorization)([=:]\s*)[^\s]+",
        r"\1\2<redacted>",
        tail or "<empty>",
    )


def _log_plugin_install_processes(container: ops.Container) -> None:
    """Log safe process metadata after a plugin installation failure.

    Command lines are intentionally excluded because authenticated proxy arguments
    may contain credentials. Process state and elapsed time distinguish a Java
    process waiting on I/O from one consuming CPU without exposing arguments.
    """
    try:
        process = container.exec(
            ["ps", "-eo", "pid=,ppid=,stat=,etime=,%cpu=,%mem=,rss=,vsz=,wchan=,comm="],
            timeout=10,
        )
        stdout, _ = process.wait_output()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "phase=plugin_install process_snapshot_failed error_type=%s",
            type(exc).__name__,
        )
        return

    process_lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    logger.error(
        "phase=plugin_install process_snapshot process_count=%d processes=%s",
        len(process_lines),
        process_lines,
    )


def _get_java_proxy_args(proxy_config: state.ProxyConfig) -> typing.Iterable[str]:
    """Get JVM system property arguments for proxy.

    Args:
        proxy_config: The proxy settings to apply.

    Yields:
        JVM System property proxy arguments.
    """
    if proxy_config.http_proxy:
        yield f"-Dhttp.proxyHost={proxy_config.http_proxy.host}"
        yield f"-Dhttp.proxyPort={proxy_config.http_proxy.port}"
        if proxy_config.http_proxy.username and proxy_config.http_proxy.password:
            yield f"-Dhttp.proxyUser={unquote(proxy_config.http_proxy.username)}"
            yield f"-Dhttp.proxyPassword={unquote(proxy_config.http_proxy.password)}"
    if proxy_config.https_proxy:
        yield f"-Dhttps.proxyHost={proxy_config.https_proxy.host}"
        yield f"-Dhttps.proxyPort={proxy_config.https_proxy.port}"
        if proxy_config.https_proxy.username and proxy_config.https_proxy.password:
            yield f"-Dhttps.proxyUser={unquote(proxy_config.https_proxy.username)}"
            yield f"-Dhttps.proxyPassword={unquote(proxy_config.https_proxy.password)}"
    if proxy_config.no_proxy:
        formatted_no_proxy_hosts = "|".join(proxy_config.no_proxy.split(","))
        yield f'-Dhttp.nonProxyHosts="{formatted_no_proxy_hosts}"'


def build_jcasc_config(
    jcasc_config: dict[str, typing.Any],
    proxy_config: typing.Optional[state.ProxyConfig] = None,
) -> typing.Dict[str, typing.Any]:
    """Build the desired JCasC config by merging user config with charm-managed sections.

    Injects admin credentials (local securityRealm) when the user hasn't provided one.

    Args:
        jcasc_config: User-provided JCasC mapping from charm config.
        proxy_config: Optional model proxy configuration to inject into Jenkins config.

    Returns:
        The merged JCasC configuration dict.
    """
    config = copy.deepcopy(jcasc_config)
    jenkins_section: typing.Dict[str, typing.Any] = config.get("jenkins") or {}

    # Inject admin credentials if securityRealm not provided by user
    if "securityRealm" not in jenkins_section:
        jenkins_section["securityRealm"] = {
            "local": {
                "allowsSignup": True,
                "users": [{"id": "admin", "password": "${JENKINS_ADMIN_PASSWORD}"}],
            }
        }

    # Updates managed by the charm, user not expected to update Jenkins manually
    jenkins_section["disabledAdministrativeMonitors"] = [
        "hudson.model.UpdateCenter$CoreUpdateMonitor"
    ]

    # When a model proxy is configured, the charm owns the whole JCasC proxy
    # block; user JCasC proxy configuration is not mixed in. Without a model
    # proxy, the user's proxy block passes through untouched.
    proxy = proxy_config.https_proxy or proxy_config.http_proxy if proxy_config else None
    if proxy:
        host, port = proxy.host, proxy.port
        proxy_block = {
            "name": host,
        }
        # Pydantic v2 fills a scheme-default port (80/443); only emit an explicit port.
        if port and f":{port}" in str(proxy):
            proxy_block["port"] = str(port)
        # Credentials only from the model proxy URL; never write empty strings.
        if proxy.username is not None:
            proxy_block["userName"] = unquote(proxy.username)
        if proxy.password is not None:
            proxy_block["secretPassword"] = unquote(proxy.password)
        jenkins_section["proxy"] = proxy_block

    config["jenkins"] = jenkins_section
    return config


def sync_jcasc_config(container: ops.Container, configuration_yaml: str) -> str:
    """Write JCasC config to disk, with short-circuit if unchanged.

    Runs before Jenkins is up (during pre-startup), so live validation (check endpoint)
    and reload are not available. Validation happens asynchronously at runtime when
    Jenkins reads the config on startup.

    Args:
        container: The Jenkins workload container.
        configuration_yaml: The full YAML string to write.

    Returns:
        The SHA256 hash of the configuration written.

    Raises:
        ops.pebble.APIError: if the container push fails.
    """
    jcasc_path = str(JCASC_CONFIG_PATH)

    try:
        current = container.pull(jcasc_path).read()
    except (ops.pebble.PathError, FileNotFoundError):
        current = ""

    # TODO (performance enhancement): Calculate file hash via pebble exec on-disk instead of
    # pulling YAML to operator side. Reduces memory overhead and improves performance for
    # large configs. Track as: github.com/canonical/jenkins-k8s-operator/issues/<ticket>
    config_hash = hashlib.sha256(configuration_yaml.encode("utf-8")).hexdigest()
    old_config_hash = hashlib.sha256(current.encode("utf-8")).hexdigest()
    if old_config_hash == config_hash:
        return config_hash

    container.push(
        jcasc_path,
        configuration_yaml,
        encoding="utf-8",
        user=USER,
        group=GROUP,
        make_dirs=True,
    )
    return config_hash


def _get_workload_yaml_files(container: ops.Container, config_path: str) -> list[str]:
    """List JCasC YAML file paths under a workload-container path.

    Runs ``find`` in the Jenkins workload container to locate ``*.yaml`` and
    ``*.yml`` files under ``config_path`` (a directory of YAML files or a single
    YAML file), then re-sorts charm-side into ``*.yaml`` (sorted) followed by
    ``*.yml`` (sorted) to preserve a deterministic merge order.

    Args:
        container: The Jenkins workload container.
        config_path: Absolute path in the workload to a YAML file or a directory
            of YAML files.

    Returns:
        Deterministically ordered list of absolute workload YAML file paths, or
        an empty list if the path does not exist or holds no YAML files.
    """
    find_cmd = ["find", config_path, "-name", "*.yaml", "-o", "-name", "*.yml"]
    try:
        stdout, _ = container.exec(find_cmd).wait_output()
    except ops.pebble.ExecError:
        # `find` exits non-zero when path doesn't exist, is inaccessible, or permission denied.
        return []
    found = [line for line in stdout.splitlines() if line.strip()]
    yaml_files = sorted(path for path in found if path.endswith(".yaml"))
    yml_files = sorted(path for path in found if path.endswith(".yml"))
    return yaml_files + yml_files


def fetch_jcasc_repository(  # noqa: C901 (complexity unavoidable: token/path handling)
    container: ops.Container,
    url: str,
    token: typing.Optional[tuple[str, str]] = None,
    config_path: str = "jcasc",
    branch: str = "main",
    proxy_config: typing.Optional[state.ProxyConfig] = None,
) -> str:
    """Clone a git repository in the workload and return merged YAML.

    The clone runs inside the Jenkins workload container (which has ``git`` and
    the model's network/proxy reachability), into a throwaway temp directory that
    is removed before returning. Auth is threaded via an in-memory
    ``http.extraHeader`` so the token never appears in the URL, the process table,
    or ``.git/config``.

    Args:
        container: The Jenkins workload container.
        url: HTTPS URL of the git repository.
        token: Optional (username, token/password) tuple for authentication.
        config_path: Path within the repository: a directory of YAML files or a
            single YAML file. Defaults to "jcasc".
        branch: Git branch to check out. Defaults to "main".
        proxy_config: Optional model proxy configuration to forward to git.

    Returns:
        Merged YAML content as a string from all YAML files under config_path,
        or the content of a single YAML file if config_path points to a file.

    Raises:
        JenkinsBootstrapError: if git clone fails, path not found, or YAML merging
            fails.
    """
    # Note: branch parameter allows integration tests to reference test data from
    # feature branches without requiring merge to main first. Defaults to "main"
    # for backward compatibility. If the branch does not exist on the remote, the
    # git clone will fail with a clear error message.
    dest = f"/tmp/jcasc-clone-{secrets.token_hex(8)}"  # noqa: S108  # nosec: B108 (transient workload dir)

    clone_command = ["git"]
    if token:
        username, password = token
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        clone_command += ["-c", f"http.extraHeader=Authorization: Basic {credentials}"]
    clone_command += [
        "clone",
        "--branch",
        branch,
        "--depth",
        "1",
        "--single-branch",
        "--no-tags",
        url,
        dest,
    ]

    environment = None
    if proxy_config:  # pragma: no cover
        environment = {}
        if proxy_config.http_proxy:  # pragma: no cover
            environment["HTTP_PROXY"] = str(proxy_config.http_proxy)
            environment["http_proxy"] = str(proxy_config.http_proxy)
        if proxy_config.https_proxy:  # pragma: no cover
            environment["HTTPS_PROXY"] = str(proxy_config.https_proxy)
            environment["https_proxy"] = str(proxy_config.https_proxy)
        if proxy_config.no_proxy:  # pragma: no cover
            environment["NO_PROXY"] = proxy_config.no_proxy
            environment["no_proxy"] = proxy_config.no_proxy

    try:
        try:
            logger.info(
                "Cloning JCasC repository: url=%s branch=%s config_path=%s dest=%s",
                url,
                branch,
                config_path,
                dest,
            )
            container.exec(clone_command, environment=environment, timeout=300).wait_output()
            logger.info("Repository clone successful: %s", url)
        except (ops.pebble.ChangeError, ops.pebble.ExecError) as exc:
            # Log traceback but not the command args (which may contain auth token in env).
            logger.error(
                "Failed to clone repository: url=%s branch=%s", url, branch, exc_info=True
            )
            raise JenkinsBootstrapError(f"Failed to clone repository {url}") from exc

        yaml_files = _get_workload_yaml_files(container, f"{dest}/{config_path}")
        logger.info(
            "Found %d YAML files in repository path '%s': %s",
            len(yaml_files),
            config_path,
            yaml_files,
        )
        if not yaml_files:
            raise JenkinsBootstrapError(
                f"Path '{config_path}' not found or no YAML files in repository {url}"
            )

        merged_config: dict[str, typing.Any] = {}
        for yaml_file in yaml_files:
            try:
                content = yaml.safe_load(container.pull(yaml_file, encoding="utf-8").read())
                logger.info(
                    "Loaded YAML file %s, top-level keys: %s",
                    yaml_file,
                    list(content.keys()) if isinstance(content, dict) else "not a dict",
                )
            except ops.pebble.PathError as exc:
                raise JenkinsBootstrapError(f"Cannot read YAML file {yaml_file}: {exc}") from exc
            except yaml.YAMLError as exc:
                raise JenkinsBootstrapError(f"Invalid YAML in {yaml_file}: {exc}") from exc
            if content and isinstance(content, dict):
                for key, value in content.items():
                    if (
                        key in merged_config
                        and isinstance(merged_config[key], dict)
                        and isinstance(value, dict)
                    ):
                        merged_config[key].update(value)
                    else:
                        merged_config[key] = value

        logger.info(
            "Merged JCasC configuration from repository, top-level keys: %s",
            list(merged_config.keys()),
        )
        return yaml.dump(merged_config, default_flow_style=False)
    finally:
        try:
            container.exec(["rm", "-rf", dest]).wait_output()
        except ops.pebble.Error:
            logger.warning("Failed to remove temporary clone directory %s", dest)
