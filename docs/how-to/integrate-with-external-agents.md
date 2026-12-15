# How to integrate with external agent charms

We consider any agent charm to be `external` when they don't have layer-3 connectivity with the `jenkins-k8s` charm. To integrate with those agent charms, we'll leverage the `jenkins-k8s` charm's `agent-discovery-ingress` integration.

The `agent-discovery-ingress` integration can be used with any charm that supports the `:ingress` interface. One example is the [traefik-k8s](https://charmhub.io/traefik-k8s) charm.
```bash
juju integrate jenkins-k8s:agent-discovery-ingress traefik-k8s:ingress
```

Agents considered `external` have to be integrated using a cross-model integration. To integrate with such agent, simply integrate with the ingress provider charm as mentioned above and then integrate with the agent charm's offer endpoint.
```bash
juju integrate jenkins-k8s:agent-discovery-ingress traefik-k8s:ingress
juju integrate jenkins-k8s:agent <offer-endpoint>
```

## Route selection

The `agent-discovery-ingress` relation is independent from the Jenkins server
`ingress` relation. When both are related, the dedicated agent URL is preferred.
If only `ingress` is related, it is used as the agent fallback and the charm
warns that the route may be protected. A pending ingress endpoint puts the charm
in `WaitingStatus` instead of publishing a pod address.

Jenkins serves the UI and the agent connection from one URL prefix, so both
relations must expose the same path. Both path routing mode and subdomain
routing mode satisfy this when used on both relations. Mixed modes, such as a
path-routed server ingress with a subdomain agent ingress, put the charm in
`BlockedStatus`. See [ADR-001](../adr/001_agent_ingress_path_prefix.md).

The `haproxy-route` relation is a server/browser route and is never used as an
agent endpoint. If agents are related, direct HAProxy routing requires either a
dedicated `agent-discovery-ingress` route or a server `ingress` fallback. A
related `haproxy-route` also requires `external-hostname`. The charm publishes
the Jenkins prefix as the HAProxy route path, so HAProxy forwards `/<prefix>/...`
unchanged and a non-root server ingress path can be combined with
`haproxy-route`.

## Networking considerations
The charm assumes that:
1. There are connectivity between the Juju controller of the `jenkins-k8s` charm and the Juju controller of the agent charm trying to connect with the `jenkins-k8s` charm.
2. The agent can resolve the ingress host name provided by the `jenkins-k8s` charm and the resulting IP address is reachable, and there are firewall rules in place to allow HTTP traffic.
3. In case a reverse proxy is present, it is also expected that the HTTP connection coming from the agent charm is allowed to be upgraded into a WebSocket connection. The reverse proxy should also be configured with a suitable idle timeout for WebSocket connections to avoid intermittent agent disconnection.

## Preserve manually managed nodes

A Jenkins node can be managed outside Juju, including through the Jenkins UI, REST API, or
external automation. These nodes do not need to be configured through JCasC or Git.

Declare their names or shell-style patterns in the `external-agent-nodes` charm configuration so
relation reconciliation can preserve them:

```bash
juju config jenkins-k8s external-agent-nodes="toronto-switch-backup,baremetal-ppc64el-*"
```

For example, if an external provider gives nodes names beginning with `ec2-`, protect them with
`external-agent-nodes="ec2-*"`.

This configuration is an ownership declaration only. The charm does not create, configure, or
delete matching nodes. Labels, executors, launch settings, workspace paths, and credentials remain
managed by the external system. Patterns use shell-style matching and exact names continue to work
as before.

Relation-managed agent nodes are cleaned up when their relation departs. During reconciliation,
any Jenkins node that is not present in a current agent relation is also removed unless its name
matches an entry in `external-agent-nodes`. Relation-managed nodes keep manual label and executor
changes after creation; only an explicitly published `remote_fs` value is reconciled. Matching
`external-agent-nodes` entries are excluded from all relation reconciliation, so their labels,
executors, workspace paths, and other settings are not changed. If an external node also appears in
relation data, the charm keeps the relation data needed for connectivity but does not create or
update the Jenkins node. Ensure every externally managed node matches an entry before enabling this
configuration, otherwise it will be treated as unmanaged and removed.
