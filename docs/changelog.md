# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 2026-12-15

- Initialize relation-managed Jenkins nodes with agent `labels`, `executors`, and `remote_fs`
  values only on creation. Existing nodes preserve manually managed labels and executors; only
  explicitly published `remote_fs` changes continue to be reconciled.
- Refresh the `jcasc-environment-secrets` Juju secret content on every reconcile so
  updated secret revisions are injected as Jenkins environment variables.

## 2026-11-18

- Limit automatic Jenkins home ownership reconciliation to the Jenkins home
  mount point, avoiding recursive walks during charm hooks.
- Add the `reconcile-storage` action with configurable recursive repair and
  timeout options for existing deployments.
- Allow `external-agent-nodes` entries to use shell-style patterns while preserving exact-name
  matching and relation-name collision protection.
- Allow external-agent nodes to opt out of relation reconciliation while retaining relation secret
  publication for connectivity.

Each revision is versioned by the date of the revision.

## 2026-11-20

- Use Jenkins' `/health` endpoint for the Pebble readiness check so authenticated deployments
  report readiness based on Jenkins health rather than access to the root page.

## 2026-11-16

- Removed the Jenkins `monitoring` plugin requirement. Session invalidation now
  uses Jenkins core user-session seeds, and deployments with a non-empty
  `allowed-plugins` setting may remove `monitoring` during reconciliation.

## 2026-10-28

- `agent-discovery-ingress` forwards the Jenkins path prefix instead of
  stripping it, so path-routed agents connect. Mismatched server and agent
  paths are blocked. See [ADR-001](adr/001_agent_ingress_path_prefix.md).
- `haproxy-route` publishes the resolved Jenkins prefix as the route path, so a
  HAProxy-fronted deployment keeps serving Jenkins when the agent route defines
  a path prefix. Non-root `ingress` paths can now be combined with
  `haproxy-route`.

## 2026-10-14

- Migrated the `terraform/charm` Terraform module to the CC008 Charm
  Terraform Module standard: renamed `versions.tf` to `terraform.tf`, split
  charm deployment into `model_uuid`/`units` variables, added the
  `provides`/`requires` endpoint-object outputs, added `terraform/MAJOR_VERSION`
  (symlinked into the module), and added the `terraform_modules_compliance`,
  `test_terraform_modules`, `terraform_modules_release`, and
  `generate_terraform_docs` CI workflows. Note the following default changes:
  the charm module's `base` now defaults to `null` (the charm's own base
  default applies) instead of `ubuntu@24.04`, `constraints` now defaults to
  `null` instead of `""`, and `config` is now a flat `map(string)` keyed by
  the charmcraft.yaml option names (for example, `"jcasc-repository"`) instead of a
  typed object with underscore-named attributes.
- Removed the `terraform/product` Terraform module. A Jenkins deployment can
  connect to any number of Jenkins agents, so compose the `terraform/charm`
  module with the jenkins-agent-k8s charm module directly instead.

## 2026-10-07

- Add optional OpenSSH proxy configuration using an explicit `ssh-proxy-address`.
- Add `netcat-openbsd` to the Jenkins image for HTTP CONNECT tunneling.

## 2026-09-16

- Decouple `agent-discovery-ingress`, `ingress`, and `haproxy-route`.
- Prefer the dedicated agent route, wait for pending ingress data, and block
  unsafe direct-HAProxy agent topologies or conflicting non-root server paths.

## 2026-08-26

- Remove the unsupported `auth-proxy` relation, OAuth2-proxy integration, and
  automatic unsecured Jenkins mode. Existing deployments must migrate to an
  external edge-authentication solution while keeping Jenkins' own security
  realm enabled.

## 2026-08-25

- Preserve manually managed Jenkins nodes during agent relation reconciliation.
- Add `external-agent-nodes` configuration to declare externally managed node names and reject
  relation name collisions.
- Clean up relation-managed nodes from departing relation data without deleting arbitrary nodes.

## 2026-08-24

- Use Jenkins' unauthenticated login endpoint for the Pebble readiness check so deployments
  with anonymous access disabled are reported ready once Jenkins is serving requests.

## 2026-08-17

- Use optional agent `remote_fs` relation metadata when registering Jenkins nodes; absent
  metadata leaves existing controller-side remote roots untouched and creates new nodes with an
  empty remote root.
- Reconcile existing Jenkins node remote filesystem settings when agent
  relation metadata changes.

## 2026-07-23

- Fix plugin reconciliation to skip plugin removal when `plugins` is unset or empty.

## 2026-07-08

- Add `jcasc-environment-secrets` charm configuration option to inject Juju secrets as environment variables for JCasC interpolation; secret rotation triggers automatic charm reconciliation.

## 2026-06-30

- Add `jcasc-repository` charm configuration option to support JCasC configuration from git repositories with optional private repository authentication and mutual exclusion validation with `jcasc-config`.

## 2026-02-02

- Add Java `system-properties` configuration to charm config.

## 2026-01-11

- Remove agent number of relations limit.

## 2025-12-17

- Moved charm-architecture.md from Explanation to Reference category.

### 2025-12-02

- Add documentation on upgrading the charm.

### 2025-11-11

- Add missing outputs to the Terraform product module.

### 2025-09-29

- Terraform product module supports ingress, certificates, oauth2-proxy.

### 2025-09-23

- Support updated auth-proxy relation.

### 2025-09-18

- Fixed issue where naming the application deployment to "jenkins" would not add relation data with
    the agents.

### 2025-09-16

- Fix issue where the agents were not reconciled in previous revisions to reconcile on charm 
    upgrade.

### 2025-09-15

- Updated charm to use Noble base.

### 2025-09-10

- Added terraform module for charm and Jenkins product.
- Fix issue with service check which did not correctly report when service is ready for
    interaction.

### 2025-09-09

- Ejected deprecated `agent-deprecated`:`jenkins-slave` relation.

### 2025-09-05

- Fix issue with Jenkins agent node server discovery when ingress is applied to server.
- Fix race condition with agent trying to register before service ready.

### 2025-09-02

- Upgrade Jenkins version to latest LTS (v2.516.2).
- Upgrade Ubuntu base to Noble.

### 2025-05-01

- Added how-to landing page.

### 2025-04-01

- docs: changelog added.
