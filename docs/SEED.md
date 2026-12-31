# dciab seed

`dciab seed` builds the three things every later step needs, using only the archive's payload:

- **Seed DNS, or the site's record.** `registry.<network.domain>` resolving to `spec.bootstrap.address`, because cluster nodes reach the registry by that name: on `network.dnsServiceIPs` with DCiaB's DNS, or on the site's servers with its own. For a site without `spec.hypervisors`, seed runs `dciab services` in DNS-only mode: CoreDNS alone (the same zones and forwarding as the full services). Its image comes from root's container storage when `dciab media` preloaded it. Otherwise it is loaded from the payload and checked against its pinned digest. For a site with `spec.hypervisors`, `dciab services` already runs, and seed only checks that it answers. With the site's own DNS (`spec.dns.servedBy: site`), seed starts no DNS: it checks that every `spec.dns.servers` entry holds DCiaB's A records (`registry.<network.domain>` among them), and otherwise stops before the registry, printing the records the site's DNS must hold ([SERVICES.md](SERVICES.md)). A DNS-only pod an earlier seed started is then removed, unless `dciab mgmt` has run (MGMT's nodes still resolve through it); `spec.dns.servers` may not be that pod's own addresses while it runs. Either way `spec.bootstrap.interface` must already carry `spec.bootstrap.address`; with DCiaB's DNS, the DNS service IPs are added to it.

- **The seed registry.** Zot, on the bootstrap host at `spec.bootstrap.address:443`, serving every image in the payload under its upstream name (`registry.k8s.io/pause`, `docker.io/kindest/node`, ...), by tag and by digest. It is read-only: nobody can push to it. It runs as a systemd unit (Quadlet `dciab-registry.container`, generating `dciab-registry.service`), so it comes back after the bootstrap host reboots, and seed opens port 443 in the bootstrap interface's firewalld zone (runtime and permanent) when firewalld runs. Images get in only through `dciab seed` writing Zot's storage directly from the payload's OCI layout, with oras ([ADR 0003](adr/0003-archive-images-with-oras.md)).
- **The bootstrap cluster.** kind (`dciab-bootstrap`, on rootful podman). Its containerd pulls from every upstream registry through the seed registry, and trusts the platform CA. It runs cert-manager, Cluster API, the providers and the ClusterClasses, installed from the payload's manifests.

```console
$ sudo ./dciab seed dciab.yaml --state <state>
```

Its options and their defaults: [CLI.md](CLI.md#dciab-seed).

It runs as root. Steps: `preflight`, `pki`, `dns`, `registry`, `kind`, `providers`. Each one is safe to rerun, and a finished run changes nothing: the `classes` Helm release, for example, is upgraded only when the chart renders something other than what is deployed. Each step starts with `== seed: <step>` and ends with `== seed: <step> done in <N>s`. `dciab services`, run on its own, prints the same lines for its steps. Then run `dciab mgmt` with the same `--state`: it picks up `<state>/bootstrap.kubeconfig` and `<state>/pki/trust-bundle.pem` by itself, and takes Cilium's chart and the provider manifests from the payload.

## The platform CA

| `spec.pki.mode` | What seed does |
| --- | --- |
| `generate-root` | Creates the platform root CA (ECDSA P-384, 10 years). The private key exists in plain text only in a private temporary folder (tmpfs when the host has `/dev/shm`) during that run. It is stored only encrypted with age to every key in `spec.bootstrap.recipients` (`<state>/pki/ca.key.age`). |
| `import-intermediate` | Uses the certificate, key and chain from the config's secret references. The key is never copied into the state. |

Seed then issues the registry's TLS certificate (ECDSA P-256, 30 days). It names `registry.<network.domain>` and `spec.bootstrap.address`, so both work. A rerun reissues it only when it is missing, no longer chains to the CA, names something else, or expires within a week. With `generate-root`, reissuing needs the CA key, so pass `--age-identity` with the identity of one of the recipients.

`<state>/pki/trust-bundle.pem` is what nodes and the bootstrap cluster trust: the root for `generate-root`, the configured chain for `import-intermediate`.

With `generate-root`, seed won't create a new root CA when the state shows one was issued before (`ca.crt`, the trust bundle, the registry certificate or a kubeconfig is there) but the CA itself is incomplete. Whatever trusts the old CA wouldn't trust a new one. Restore the state from a backup (seed names a `state.from-site-*` copy when there is one), or pass `--force-new-ca`. A `ca.key.age` left without its `ca.crt` is never overwritten: seed renames it to `ca.key.age.<time>.bak` before generating a new CA.

## Undoing a seed

```console
$ sudo ./dciab seed dciab.yaml --remove --state <state>
```

`--remove` undoes what seed changed on the host, so a test host or CI runner can be reused:

- deletes the kind cluster `dciab-bootstrap`;
- stops and removes the registry (its unit `/etc/containers/systemd/dciab-registry.container`, then the container `dciab-registry`), and closes port 443 if seed opened it;
- when DCiaB serves only DNS (no `spec.hypervisors`), undoes the DNS-only `dciab services` that seed ran: removes its units and pod, the DNS service IPs it added to `spec.bootstrap.interface`, and the firewalld ports it opened (runtime and permanent).

It touches only what seed recorded creating, in `<state>/seed-created.json` and `<state>/services/created`. Seed writes each record before the change it describes, so a crash can't leave a change unrecorded, and a recorded change that never happened is simply skipped. The registry container carries a token from the record (label `dciab.io/seed-token`); a `dciab-registry` without it isn't seed's. An address that was on the NIC before, or a port that was already open, was never recorded. A site with `spec.hypervisors` runs `dciab services` on its own, so seed leaves its pod, addresses and ports in place; `dciab services --down` removes them ([SERVICES.md](SERVICES.md)). A record that can't be read is kept aside (`seed-created.json.<time>.corrupt`) and counts as no record.

Each part is dropped from the record once it is undone, so `--remove` can be rerun after a failure, and a finished one changes nothing. It won't delete a bootstrap cluster that still holds Cluster API Clusters (MGMT not yet moved off it), or one it can't ask; `--force` deletes it anyway. Images stay in podman's storage.

Whatever `--remove` leaves, it checks the host for the kind cluster `dciab-bootstrap`, a `dciab-registry` container and the `dciab-services` pod, recorded or not, and prints each with the commands that remove it.

The state folder stays: it holds the platform CA, the registry's storage and the kubeconfigs. `--purge-state` deletes it too, but only after every recorded part was undone and none of those three is still on the host. Otherwise it refuses and keeps the folder.

> **Warning:** `--purge-state` deletes the CA's certificate and its encrypted key. Nothing that trusts that CA can be served a certificate from it again. Back up the state folder first unless the site is being thrown away.

### A host seeded before the record existed

Seed records nothing for these hosts, so `--remove` only lists what is left. Remove it by hand, as root, then run `--remove --purge-state` if the state should go too:

```console
$ sudo kubectl --kubeconfig <state>/bootstrap.kubeconfig get clusters.cluster.x-k8s.io -A   # must list nothing; otherwise move MGMT off it with dciab mgmt first
$ sudo KIND_EXPERIMENTAL_PROVIDER=podman kind delete cluster --name dciab-bootstrap
$ sudo podman rm -f dciab-registry
$ sudo podman kube down <state>/services/pod.yaml          # only when seed ran the DNS-only services
$ sudo ip addr del <dns-service-ip>/<prefix> dev <nic>     # each network.dnsServiceIPs entry, unless the host had it before
$ sudo firewall-cmd --zone=<zone> --remove-port=53/udp     # and 53/tcp (123/udp, 80/tcp with full services), unless open before
```

`firewall-cmd --get-zone-of-interface=<nic>` names the zone. The ports are open at runtime and permanently, so close each with `--permanent` too (`firewall-cmd --permanent --zone=<zone> --remove-port=<port>`), and remove the units seed and services installed: `systemctl stop dciab-registry.service dciab-services.service dciab-services-addresses.service`, then delete `/etc/containers/systemd/dciab-registry.container`, `/etc/containers/systemd/dciab-services.kube` and `/etc/systemd/system/dciab-services-addresses.service`, and run `systemctl daemon-reload`.

## After a reboot

The seed registry, the DNS-only services and their firewalld ports come back on their own (systemd and Quadlet units). The bootstrap kind cluster doesn't: kind doesn't restart its node containers with podman.

A rerun of `dciab seed` tries first: when the cluster's node container is stopped, the kind step starts it (`podman start`), refreshes `<state>/bootstrap.kubeconfig` and waits for the node to be ready. kind doesn't support restarting a cluster under podman, so this may not bring the API back. If the rerun fails at the kind step:

- **Before `dciab mgmt` has created anything in it** (it holds only Cluster API and its providers): delete the stopped cluster and run seed again, which builds it afresh and installs the providers; the CA, the registry and DNS are unchanged.
  ```console
  $ sudo KIND_EXPERIMENTAL_PROVIDER=podman kind delete cluster --name dciab-bootstrap
  $ sudo ./dciab seed <config> --payload <payload>
  ```
- **After `dciab mgmt` has started building MGMT, and before it has moved Cluster API**: don't delete it, it holds MGMT's Cluster objects. Start the node container (`podman start dciab-bootstrap-control-plane`), check the API answers (`kubectl --kubeconfig <state>/bootstrap.kubeconfig get nodes`), then rerun `dciab mgmt`. kind doesn't support restarting a cluster under podman, so if the API doesn't come back, stop and recover MGMT's objects from the kind node's etcd before going further.
- **After `dciab mgmt` has moved Cluster API**: nothing to do; the bootstrap cluster isn't needed any more.
