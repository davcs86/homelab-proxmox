# Print server (`tag:print`)

An unprivileged Debian 13 LXC running CUPS, so tailnet devices can print to the driverless printers of the site's LAN from
anywhere (`playbooks/print.yml`, role `print_host`). Paths are the instance's (the config repository's) unless they say otherwise; every
value below is invented.

| Listens | Reached by |
|---|---|
| CUPS on its tailnet address, port 631; nothing on the LAN | the devices the policy grants 631, `tag:ci` on 22 |
| the agent on the same address, port 8631, once the instance gives it a token | the edge, for the queue page |
| the Beszel agent on the same address, port 45876 | the edge, whose hub reads the guest's usage |

- **Driverless network printers only:** AirPrint, Mopria or IPP Everywhere. No vendor driver, no USB.
- **Printers are data, not configuration.** CUPS keeps them in `/etc/cups/printers.conf` and no play adds, changes or removes
  one, so a converge leaves them as they are. They exist nowhere else: give the guest a `backup_jobs` entry.
- CUPS's web interface is off, and nothing on the guest looks for printers (`cups-browsed` and avahi are not installed).
- A job whose printer is off waits. A printed document is deleted; the last 100 job records stay.
- CUPS hides a job's title and user from everybody but its owner and administrators (group `lpadmin`).
- Its packages are Debian's, not version-pinned, so `mode: update` brings Debian's security fixes.

## Build one

Site file (the guest), then inventory. It is not `contained`: that blocks the LAN, the printers included.

```yaml
- name: print
  kind: lxc
  vmid: 121
  template: debian-13-standard_13.1-2_amd64.tar.zst
  cores: 1
  memory: 512
  disks: [{storage: local-zfs, size: 8}]
  network: [{name: eth0, bridge: vmbr0, ip: dhcp}]
  root_only: [tun]
  heartbeat_endpoint: home_guest-print
  options: {unprivileged: true, swap: 512}
```

```yaml
prints:
  hosts:
    print:
      tailnet_host_tag: tag:print
```

The guest is also in `guests`, and in `beszel_systems` as `{name: print, mode: pull}`: without that entry the play stops at
the Beszel agent, after CUPS. The policy needs `tag:print` in `tagOwners`, a grant of `tcp:22` to it from the CI tag and one of
`tcp:45876` from the edge's.
**add-guest** creates it, makes first contact and runs both its plays, **guest** and **print-host**. Later changes: run
**print-host** with `mode: check`, then `converge`.

## Add a printer

Give the printer an address that never changes, best set on the printer itself and outside the router's DHCP range. Then, on the guest:

```sh
sudo lpadmin -p office -E -v ipp://192.0.2.76/ipp/print -m everywhere -o print-quality-default=5
```

`everywhere` reads the printer's capabilities, so the printer must be on; over slow Wi-Fi it can take a minute, and a failed try
can simply be run again. It offers a printer's lowest and highest resolution only, and normal quality is the lowest (300 dpi on
many lasers): hence `print-quality-default=5`, high. `-o cupsPrintQuality=High` looks right and changes nothing.

Check it, then print one page:

```sh
lpstat -p office -v office
lp -d office /usr/share/cups/data/testprint
```

Remove one, with its waiting jobs: `sudo lpadmin -x office`. A printer that moved to another address: run the first command
again with the new one; devices keep working, since they use the name.

## The agent

`/usr/local/sbin/print-agent` lets a page list, add and remove printers, and print a test page on one, over HTTP
with a bearer token. It is installed once `print_host_agent_token` (32 characters or more) and `print_host_agent_subnet`
(the site's `lan.subnet`) are set for the group `prints`:

```yaml
prints:
  vars:
    print_host_agent_token: "{{ tenant_secrets['printqueue']['agent_token'] }}"
    print_host_agent_subnet: 192.0.2.0/24
```

| Call | Does |
|---|---|
| `GET /v1/printers` | every printer: state, warnings, toner, its waiting jobs and last 20 finished ones |
| `POST /v1/printers` `{"name": "office", "address": "192.0.2.76"}` | asks the device what it is, then makes the queue as above |
| `DELETE /v1/printers/office` | removes the queue and its waiting jobs |
| `POST /v1/printers/office/test-page` | prints CUPS's own test page (`/usr/share/cups/data/testprint`) on that queue |

- A name is 1 to 32 of `a-z 0-9 -`, not starting or ending with `-`; an address is an IPv4 host address of that subnet.
- It takes only a device that says AirPrint, Mopria or IPP Everywhere at `ipp://<address>/ipp/print`. Every other one gets
  the same answer, so the agent is no port scanner.
- A queue whose last test page still waits gets no second one, so a printer that was off prints one, not one per press.
- It is user `print-agent`, not root, in CUPS's administrator group. Whoever holds the token can read document titles, add
  or remove printers and print that test page; they cannot print anything else, read a document or log in.
- It logs each change and test page: `journalctl -u print-agent`.

## Add it to a device

The address is `ipp://print.ts.example.com/printers/office`. Finding printers by themselves does not cross a tailnet, and CUPS has
no short `/ipp/print` address, so the whole one is needed. The device must be on the tailnet.

| Device | Where |
|---|---|
| macOS | Printers & Scanners → Add → IP: address `print.ts.example.com`, protocol IPP, queue `printers/office` |
| Android | Settings → Printing → Default Print Service → Add printer: the whole address |
| Linux | `lpadmin -p office -E -v ipp://print.ts.example.com/printers/office -m everywhere` |

iOS has no way to add a printer by address without a configuration profile.

## When something fails

| Symptom | Look at |
|---|---|
| `lpstat -p` says the printer may not exist or is unavailable | it is off, asleep or at another address: `ipptool -tv ipp://<address>/ipp/print get-printer-attributes.test` |
| A client gets 400 | it used a name that is not in `ServerAlias` (`/etc/cups/cupsd.conf`): use the guest's MagicDNS name or address |
| A client gets 403 | it did not come through the tailnet |
| Nothing listens on 631 | `journalctl -u cups`: CUPS waits up to a minute for the tailnet address |
