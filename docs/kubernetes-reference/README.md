# Flux app-template deployment example

This reference replaces the old scheduled CronJob with a single
[app-template 5.3.0 HelmRelease](kubernetes/apps/default/plaid-firefly-sync/app/helmrelease.yaml).
It follows the same three roles as Compose: a private admin webpage, a public
Plaid webhook receiver, and a portless worker sidecar. All three run in one
Pod with one replica and a `Recreate` strategy so SQLite WAL has one active
writer host. Only the admin and webhook have Kubernetes Services and Ingresses.
The [app-template reference](https://bjw-s-labs.github.io/helm-charts/docs/app-template/)
documents this chart's controllers, services, ingress and persistence values.

The files are an example to copy into your private Flux repository. They are
not included in the root Compose deployment.

## Fill in the deployment

1. Ensure a `bjw-s` HelmRepository exists in `flux-system`, and set the
   HelmRelease image repository and immutable tag/digest to the image built by
   this repository's GHCR workflow. Configure an image pull Secret if GHCR is
   private.
2. Set `SECRET_DOMAIN` in `ks.yaml` to your real domain, or replace its
   `postBuild.substitute` block with `substituteFrom` pointing at your existing
   cluster variable source. The sample uses the `internal` ingress class for
   `plaid-firefly.${SECRET_DOMAIN}` and the `external` class for
   `plaid-firefly-hooks.${SECRET_DOMAIN}`. Match `ADMIN_ORIGIN` and
   `PLAID_WEBHOOK_URL` in `app/configmap.yaml`; set the Authentik discovery URL
   and client ID there too. Your controllers already use the wildcard
   certificate in the `network` namespace as their default TLS certificate, so
   this app does not create separate TLS Secrets. `force-ssl-redirect` provides
   HTTPS redirects without an Ingress TLS stanza. Waitress still speaks HTTP
   behind ingress. Each Ingress carries an `ingress-class` label matching your
   admission webhook's object selector.
3. The external ingress includes only the exact `/webhooks/plaid` path, rejects
   other HTTP methods, and points external-dns to
   `external.${SECRET_DOMAIN}` for your cloudflared route. The webhook
   application verifies Plaid's signed request before queuing work. Keep the
   admin hostname in private LAN/VPN DNS; your external-dns instance watches
   only the `external` class. Verify that the external hostname reaches the
   webhook and that Cloudflare does not challenge Plaid's POST requests.
4. Register `https://plaid-firefly.<your-domain>/auth/oidc/callback` with Authentik.
   `AUTHENTIK_DISCOVERY_URL` supplies the exact issuer; `AUTHENTIK_ISSUER` is
   an optional extra pin. The sample uses SSO-only mode. For local or both
   mode, replace `admin_password_hash` in the admin Secret with the generated
   Werkzeug hash.
5. Create the key and password hash with `python src/connector_service.py init
   --directory config/secrets` on a trusted host. Copy the Fernet key into
   `secret-runtime.sops.yaml`, add the Plaid API secret there, and put the
   Authentik client secret in `secret-admin.sops.yaml`. Copy the two
   `.example.yaml` templates first, then encrypt with sops before committing
   them. The admin Secret is mounted only into the admin container; the
   webhook and worker receive the runtime key and Plaid API secret only.
6. Select storage classes and capacities in `app/pvc.yaml`. `/config` contains
   the SQLite database, encrypted connection state, cursors, jobs and backups.
   It needs a durable local filesystem compatible with SQLite WAL; do not use
   an NFS/network filesystem for this claim. `/exports` contains CSV/JSON
   Data Importer output and balance history. A separate Data Importer Pod can
   mount the export claim on the same node with RWO, or use an appropriate RWX
   storage class for exports. The SQLite claim stays single-Pod.
7. Adjust `ks.yaml` for your Flux GitRepository, target namespace and SOPS age
   Secret; change resource namespaces in the app manifests to match. The
   `app/kustomization.yaml` expects the two encrypted Secret files.
   The optional `app/maintenance-pod.example.yaml` is intentionally excluded.

The standalone [environment configurator](../../tools/env-config-generator.html)
can generate the matching non-secret ConfigMap and two Secret templates from
the same form used for `.env`. Enter the chosen admin and webhook URLs before
generation; the tool shows the hostnames to match in the HelmRelease. Review
the YAML, bootstrap the Fernet key and
password hash, and encrypt the Secret files before use. Dashboard profiles and
bank access tokens live encrypted in SQLite after Link; the legacy
`PLAID_ITEMS_JSON` is only for one-time migration.

## Backups and offline restore

Use the private dashboard for online SQLite snapshots and encrypted recovery
exports. A full database restore requires all three containers to stop. Suspend
the HelmRelease, scale its Deployment to zero, and confirm no older worker or
maintenance Pod still has the SQLite claim mounted. Start a one-off Pod based
on `app/maintenance-pod.example.yaml` with the same image, claims and runtime
Secret, then run:

```sh
kubectl exec -n default -it plaid-firefly-maintenance -- python /app/connector_service.py console
```

Choose **Restore database offline**, supply a recovery file already present
under `/config/backups`, and enter the recovery password interactively. Delete
the maintenance Pod before resuming the HelmRelease. Keep the recovery
password and key separate from backups. Test restores in a disposable namespace
before relying on this procedure. The running dashboard cannot replace its
own SQLite database.
