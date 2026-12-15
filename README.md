# rclone Backup for Home Assistant

Adds rclone remotes as backup locations in Home Assistant.

[rclone](https://rclone.org) talks to more than 60 kinds of storage: pCloud, Filen,
Drime, Mega, Koofr, Proton Drive, Google Drive, OneDrive, Dropbox, SFTP, WebDAV,
S3-compatible services and [many more](https://rclone.org/overview/). With this
integration, any of them can hold Home Assistant's own backups. A remote shows up
under **Settings → System → Backups** like any other location, and Home Assistant
still does the scheduling, encryption, retention and restoring.

> [!NOTE]
> This is early software. The test suite runs against rclone's local backend;
> testing against real providers is tracked in the
> [issues](https://github.com/oculusdrifts/HomeAssistant-rclone/issues).

## What it's for

- An offsite copy next to the local one: keep a week of backups on the Home
  Assistant machine and a month on pCloud, Dropbox or Google Drive.
- Your own NAS or server, over SFTP or WebDAV.
- Cheap object storage such as Backblaze B2, Cloudflare R2 or Wasabi.
- A `crypt` remote, so the provider doesn't see file names either.
- Several locations at once for a 3-2-1 setup: the local disk, a NAS and a cloud
  provider, each with its own number of copies.

## Requirements

- Home Assistant 2026.4 or newer.
- Linux on amd64, arm64 or armv7 if you want the integration to download rclone
  for you. That covers Home Assistant OS, Supervised, Container and Core installs on
  normal hardware. Anywhere else, point it at an rclone binary you've installed.

## Installation

### HACS

1. In HACS, open the menu and choose **Custom repositories**.
2. Add `https://github.com/oculusdrifts/HomeAssistant-rclone` with the type
   **Integration**.
3. Install **rclone Backup** and restart Home Assistant.

Or [open this repository in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=oculusdrifts&repository=HomeAssistant-rclone&category=integration)
on your own Home Assistant, which does steps 1 and 2 for you.

### Manually

Copy `custom_components/rclone_backup` into the `custom_components` folder of your
Home Assistant config directory and restart Home Assistant.

## Adding a remote

Go to **Settings → Devices & services → Add integration → rclone Backup** and pick
how to set up the remote:

- **SFTP server**, **WebDAV** (Nextcloud, ownCloud, Fastmail and others),
  **S3-compatible storage** (AWS, Cloudflare R2, Wasabi, IDrive e2, MinIO and
  others) and **Filen** are set up from a form in Home Assistant. Nothing needs
  installing anywhere else.
- **Dropbox, Box or pCloud** sign in through a web page, which Home Assistant
  can't show. On any computer with rclone and a browser, run
  `rclone authorize dropbox` (or `box`, or `pcloud`), sign in, and paste what it
  prints.
- **Paste config** works for every provider rclone supports. On any computer with
  rclone installed, run `rclone config` and create the remote, then print it with
  `rclone config show <name>` and paste the output. Use this for OneDrive and Google
  Drive: `rclone config` asks which drive to use, and Google Drive wants your own
  client ID now that rclone's shared one is being retired.

Each way checks the remote before saving, by creating the folder you chose and
listing it. Then, under **Settings → System → Backups → Backup settings**, tick the
new location and set how many copies to keep there.

If the remote is built on another one (`crypt`, `alias`, `union`, `combine`), paste
the sections for every remote it uses and enter the name of the one to back up to.

Add the integration again for each remote or folder you want as a separate location.

### Form fields

Every form has **Folder**: where backups go on the remote, created if it doesn't
exist (`HomeAssistant/Backups` unless you change it). Under **Advanced**,
**rclone binary** takes the path to an rclone you've installed; leave it empty
to have the integration download rclone.

| Form | Fields |
|---|---|
| Paste config | **rclone config**: the output of `rclone config show <name>`, with every remote it builds on. **Remote**: which one to use, if there's more than one. |
| SFTP server | **Host**, **Port** (22 unless the server says otherwise), **Username**, and a **Password**, a **Private key** (the whole PEM file) or both. **Key passphrase** only if the key is encrypted. **Host key** (optional): the server's public key, so rclone refuses any other server. |
| WebDAV | **URL** (for Nextcloud, `https://<server>/remote.php/dav/files/<user>`), **Server** (Nextcloud, ownCloud, Fastmail, or Other for anything else), **Username** and **Password** (an app password where the server has them). |
| S3-compatible storage | **Provider**, **Access key ID**, **Secret access key**, **Endpoint** (empty for AWS) and **Region** (AWS only: the bucket's region, such as `eu-west-2`). The folder starts with the bucket name. |
| Filen | **Email**, **Password** and **API key**. |
| Dropbox, Box or pCloud | **Provider** (for pCloud, the region your account was created in) and **Token**: what `rclone authorize` printed. |

Some things to know about the forms:

- **SFTP** takes a password, a private key, or both. Give the server's **Host key**
  too: without it rclone accepts whatever key the server presents, so anything
  that can intercept the connection could pose as the server and receive the
  backups and the password. Get the key with `ssh-keyscan -t ed25519 <server>`
  (paste the line it prints), or copy `/etc/ssh/ssh_host_ed25519_key.pub` from the
  server. Lines for several key types are fine. It can be added or changed later
  under **Configure**.
- **S3**: the folder is the bucket followed by a path inside it, such as
  `my-bucket/HomeAssistant/Backups`. The bucket is created if it doesn't exist and
  the key is allowed to. Keys are stored as they are, since rclone doesn't obscure
  them in its own config either.
- **Cloudflare R2**: create the bucket in the Cloudflare dashboard first, then
  give the form an API token with **Object Read & Write**. The token can be
  limited to that bucket. The form tells rclone not to check or create buckets
  (`no_check_bucket = true`), which such a token isn't allowed to do. Setup
  checks that the bucket exists. That also applies to pasted S3 config that sets
  `no_check_bucket`.
- **Filen** needs your account's API key as well as the password: run
  `export-api-key` in the Filen CLI. If you point the integration at your own
  rclone, use 1.76.1 or later: 1.76.0 can store a corrupt copy when it retries
  part of a Filen upload ([rclone#10440](https://github.com/rclone/rclone/issues/10440)).
- Passwords are stored obscured, the same way `rclone config` stores them.
  Obscuring isn't encryption: anyone with the config can reverse it.

### Changing a location

**Reconfigure** on the location's entry changes its remote, folder, rclone binary or
pasted config. Leave the config empty to keep the one already stored. Backups
already in the old folder aren't moved: they stay there and drop out of the
backup list.

### When credentials stop working

If the remote turns down the credentials (an expired token, a changed password,
a revoked key), Home Assistant shows a repair asking for them again. Run
`rclone config reconnect <name>:` or `rclone config` on a computer, then paste the
new `rclone config show <name>` output. rclone words these errors differently
for each backend, so the integration recognises the common ones; anything else
is treated as the remote being unreachable and retried.

## Options

Each location has options under **Settings → Devices & services → rclone Backup →
Configure**:

- **Extra rclone flags** for that location, such as `--bwlimit 2M` to cap upload
  speed. rclone is run once with them before they're saved, so a value it can't
  use is caught straight away. Only these are accepted:
  - `--bwlimit`, `--tpslimit`, `--tpslimit-burst`, `--timeout`, `--contimeout`,
    `--low-level-retries`, `--buffer-size`, `--max-connections`,
    `--expect-continue-timeout`, `--bind`, `--user-agent` and `--disable-http2`
  - backend flags ending in `-chunk-size`, `-upload-cutoff`, `-upload-concurrency`,
    `-pacer-min-sleep` or `-hard-delete`, such as `--drime-chunk-size 16M`

  Flags that would change which config, cache or log files rclone uses, or make
  it run a command, are refused. Other backend settings can go in the config you
  paste instead. A pasted config can set any backend option, including the few
  that run a program (such as SFTP's `ssh`), so treat it like any other admin
  setting: only administrators can add or change a location.
- **Stop rclone after no progress for**: 10 minutes by default. See below.
- **SFTP host key**, for locations on an SFTP server: as on the SFTP form. rclone
  is run once with it before it's saved, so a key the server doesn't have is
  caught straight away. It applies to every SFTP remote in the location's config
  and takes the place of a `known_hosts_file` set there.

## How it works

- Each backup is two files in the folder you chose: the `.tar` archive and a
  `.metadata.json` file of the same name next to it. Home Assistant lists backups
  from the metadata files. Each one only counts for the archive with its own name,
  so a metadata file copied in from elsewhere can't point at another backup's
  archive.
- An upload never writes over a file that's already in the folder: on some
  backends (SFTP, pCloud) a failed upload would take that file with it. If the
  name is taken (the same backup sent again, or a file copied in by hand), the
  new copy's names get a short suffix, such as `.4e5f6a7b.tar`, and the copy it
  replaces is deleted only once the new one is complete. The same backup sent
  again with the same size and encryption is left as it is.
- An upload or delete that's cut short (Home Assistant restarting, say) can leave
  a metadata file without its archive, and some backends leave a `.partial`
  file. These never show up as backups, so retention would never remove them.
  Every few hours the integration deletes any it finds that are more than a day
  old. It only touches files named the way Home Assistant names backups, and
  never an archive, so keep anything else you like in the folder. A backup
  archive copied in without its metadata file is left alone (and not listed).
- A backup is only listed if its archive is the size its metadata says, and a
  download that comes back shorter fails, so a damaged copy isn't restored.
- Uploads are streamed through `rclone rcat` with the exact size of the backup,
  so nothing is written to local disk first, even for providers that need the size
  before an upload starts.
- If rclone takes in or sends out no data for 10 minutes (or the time set in the
  options), it's stopped and the upload or download fails. A provider that hangs
  can't keep Home Assistant's backup manager busy and block the backups after it.
- Listing the folder, checking a form and the other short commands give up
  sooner: each connection attempt after 20 seconds, and the whole command after
  five minutes at most. Home Assistant waits for every location before it shows
  the backup list, so a remote that's down slows that page for at most that
  long.
- The first time it's needed, the integration downloads rclone from rclone's GitHub
  releases, checks it against SHA-256 checksums pinned in the integration, and keeps
  it in `/config/.cache/rclone_backup`. Home Assistant leaves `.cache` out of its
  backups, so the binary doesn't end up in every backup.
- The rclone config is stored in the integration's config entry. A copy is written
  to `/config/.cache/rclone_backup/config/` (readable only by Home Assistant's user)
  for rclone to use. When rclone refreshes an OAuth token, the new token is saved
  back to the config entry.

## Deleted backups and the provider's trash

When Home Assistant's retention deletes an old backup, rclone deletes it the way the
provider normally does. On many providers that means it goes to a trash or recycle
bin first. Whether the trash counts against your storage, and how long it's kept,
depends on the provider, so check before keeping many copies on a small plan. Some
rclone backends have an option to delete permanently instead; it can go in the
config you paste.

## Encryption

Home Assistant encrypts backups it sends to other locations with your backup
encryption key, unless you've turned that off for the location. An rclone `crypt`
remote works too if you also want file names hidden.

Keep encryption on for these locations. A Home Assistant backup includes its
integrations' settings, so an unencrypted backup holds the credentials of the
very remote it's stored on, along with everything else's.

## Restoring on a new installation

Install this integration and add the same remote first, then restore from it under
**Settings → System → Backups**. You'll need your backup encryption key.

## Removing

1. Delete each location under **Settings → Devices & services → rclone Backup**.
   Backups already on the remote stay there. Delete them with the provider's own
   app if you don't want them.
2. Deleting a location deletes its copy of the rclone config. Deleting the last
   one also removes the downloaded rclone and its cache from
   `/config/.cache/rclone_backup`.
3. If you made a token, app password or access key just for Home Assistant,
   revoke it at the provider.
4. Uninstall **rclone Backup** in HACS, or delete
   `custom_components/rclone_backup`, and restart Home Assistant.

## Troubleshooting

- **The location keeps retrying setup.** rclone couldn't reach the remote, or
  couldn't download rclone itself. The entry shows rclone's error. A server that
  stops answering after many attempts may have blocked Home Assistant's address
  (fail2ban and similar); unblock it there. It retries on its own.
- **An SFTP location works, then times out for a few minutes.** Each rclone
  command is a separate SSH login, so adding a location or making a backup
  opens several SSH connections within a minute or two. Intrusion prevention on
  your own router can take that for an SSH scan and block it for a few minutes:
  Suricata's "ET SCAN Potential SSH Scan OUTBOUND" rule, used by UniFi,
  pfSense and OPNsense among others, fires at about five connections in two
  minutes. Look for Home Assistant in the router's threat log and add an
  exception for it and the server. SSH rate limits on the server itself
  (fail2ban, CSF, `ufw limit`) do the same. [Issue 15](https://github.com/oculusdrifts/HomeAssistant-rclone/issues/15)
  has the details.
- **"AccessDenied" from S3 or Cloudflare R2.** The service won't let the key list
  the folder, so Home Assistant asks for new credentials. The key may have expired
  or been deleted, or it may not cover this bucket. Check that the bucket still
  exists too.
- **"knownhosts: key mismatch".** The SFTP server presented a host key other than
  the one set for the location, so nothing is sent to it and Home Assistant shows
  a repair. If the server's key has changed (after a reinstall, say), set the new
  one under **Configure**. If it hasn't, find out what's answering in its place
  before changing anything.
- **Setup failed and isn't retried.** Something only you can change: there's no
  rclone download for this machine, the **rclone binary** set under Advanced
  isn't a program, or rclone doesn't know a backend in the config or one of the
  extra flags. Fix it with **Reconfigure** or **Configure** on the entry.
- **"stopped after N seconds without progress".** rclone sent and received
  nothing for that long. Some backends upload in large chunks and go quiet while
  each one is sent: raise **Stop rclone after no progress for** in the options, or
  lower the chunk size with an extra flag such as `--drime-chunk-size 16M`.
- **"This remote and folder are already set up".** The forms name a remote after
  the provider or server, so a second Dropbox account gets the same name as the
  first. Choose a different folder for it, or use Paste config with a remote name
  of your own.
- **The backup list is slow to appear.** A location is down. See "How it works"
  for how long Home Assistant waits for it.

## Reporting a problem

Open an [issue](https://github.com/oculusdrifts/HomeAssistant-rclone/issues) and
attach the location's diagnostics: **Settings → Devices & services → rclone
Backup → ⋮ → Download diagnostics**. They include the rclone version, the folder,
what's in it, the last error rclone reported, and for each remote in the config
its type and the names of its settings. Setting values aren't included, so no
passwords, keys or tokens.

## Development

Tests use [pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)
and run the real rclone against its local backend, so rclone has to be on `PATH`.

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements_test.txt
pytest
mypy
```

`mypy` checks types in strict mode. CI also runs the tests against the oldest Home
Assistant release `hacs.json` allows, from `requirements_test_min.txt`; raise both
together.

To release, raise `version` in `manifest.json`, push, then push the tag
`v<version>`. The Release workflow checks the tag against `manifest.json` and drafts a
GitHub release. Write its notes with any breaking changes first, since HACS shows
them, then publish it. Never move a published tag: fix forward with a new version.

## License

MIT. This project isn't affiliated with rclone or Home Assistant.
