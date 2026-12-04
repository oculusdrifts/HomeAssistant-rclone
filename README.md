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

Some things to know about the forms:

- **SFTP** takes a password, a private key, or both. rclone doesn't check the
  server's host key unless the config has a `known_hosts_file`, so on a network you
  don't trust, set the remote up with `rclone config` and paste it instead.
- **S3**: the folder is the bucket followed by a path inside it, such as
  `my-bucket/HomeAssistant/Backups`. The bucket is created if it doesn't exist and
  the key is allowed to. Keys are stored as they are, since rclone doesn't obscure
  them in its own config either.
- **Filen** needs your account's API key as well as the password: run
  `export-api-key` in the Filen CLI. In rclone 1.76.0, a Filen upload that retries
  part of a file can store a corrupt copy and still report success
  ([rclone#10440](https://github.com/rclone/rclone/issues/10440)), so don't make
  Filen your only offsite copy until the integration pins a fixed rclone.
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
  paste instead.
- **Stop rclone after no progress for**: 10 minutes by default. See below.

## How it works

- Each backup is two files in the folder you chose: the `.tar` archive and a
  `.metadata.json` file next to it. Home Assistant lists backups from the metadata
  files.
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
  options), it's stopped and the upload or download fails. A provider that hangs can't keep Home Assistant's
  backup manager busy and block the backups after it.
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

- **pCloud:** deleted backups go to the pCloud trash, which doesn't count against
  your quota. pCloud keeps them for 15 days on Free and 30 days on Premium and
  Lifetime plans. Don't use `rclone cleanup` to empty it: on pCloud it clears the
  whole trash, not just backups.
- **Drime:** deleted backups go to the Drime trash and still count against your
  storage, and rclone can't empty it. To delete backups for good instead, add
  `hard_delete = true` to the remote's section in the config you paste.
- **Filen:** deleted backups go to the Filen trash, and rclone has no option to
  delete them for good. Empty the trash in Filen's apps if you need the space;
  `rclone cleanup` would empty the whole trash, not just backups.

## Encryption

Home Assistant encrypts backups it sends to other locations with your backup
encryption key, unless you've turned that off for the location. An rclone `crypt`
remote works too if you also want file names hidden.

## Restoring on a new installation

Install this integration and add the same remote first, then restore from it under
**Settings → System → Backups**. You'll need your backup encryption key.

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
```

## License

MIT. This project isn't affiliated with rclone or Home Assistant.
