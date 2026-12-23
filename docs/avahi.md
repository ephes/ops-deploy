# avahi

`infra.avahi` restricts an installed avahi-daemon to chosen interfaces.

```python
from ops_deploy.infra import AvahiConfig, deploy_avahi

deploy_avahi(AvahiConfig(allow_interfaces=("enp4s0",)))
```

| Field | Default | Meaning |
|---|---|---|
| `allow_interfaces` | `()` | interfaces avahi uses (`allow-interfaces` in `/etc/avahi/avahi-daemon.conf`); empty means all of them, as packaged |

## Why

Without the setting avahi announces `<host>.local` on every interface, on a
Docker host also on each bridge and veth pair. When the addresses of one
interface change, avahi withdraws its records and probes the name again. A
packet that seems to come from another host with the same name in that moment
makes it rename itself:

```
avahi-daemon: Host name conflict, retrying with macmini-2
```

It then answers as `macmini-2.local` until it is restarted, and
`macmini.local` no longer resolves. Another effect: a lookup of
`<host>.local` on the host itself can return a bridge address.

The restriction leaves one interface where this can happen instead of dozens.
It does not rule it out: address changes on the allowed interface still make
avahi probe again. Watch the name with `ddns_local_name` of
[dns](services/dns.md) or a check of your own.

## What the deploy does

- It replaces the one `allow-interfaces` line of the packaged file, active or
  commented, and keeps everything else. avahi reads no drop-in directory. With
  no such line or more than one it refuses.
- It refuses an interface the host does not have: avahi would run but answer
  nobody.
- A running avahi restarts, and only when the line changed; a stopped or disabled one
  stays that way. Its name is gone for about a
  second. Programs that publish through avahi (CUPS, for example) register
  again; programs with an mDNS responder of their own (Home Assistant, the
  Matter server, OpenThread's border router) are not involved.
- It does not install avahi.

The file is a dpkg conffile. A package update that ships a new version of it
keeps the edited one or asks, depending on the dpkg options.

## Rollback

Deploy once with an empty `allow_interfaces`. That puts the packaged line
(`#allow-interfaces=eth0`) back and restarts avahi.
