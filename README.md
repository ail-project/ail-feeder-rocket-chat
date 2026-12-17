# ail-feeder-rocket-chat

Collect room history and new messages from Rocket.Chat for the [AIL framework](https://github.com/ail-project/ail-framework). This standalone Python client can run on any host that can reach both servers. It reads the Rocket.Chat REST API and sends messages through [PyAIL](https://github.com/ail-project/PyAIL) to AIL's existing `rocket-chat` importer. Each workspace URL identifies a separate chat instance in AIL.

## Setup

Create a virtual environment from the repository root. Python 3.12 is the tested version.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
umask 077
cp etc/conf.cfg.sample etc/conf.cfg
```

### Choose how to sign in to Rocket.Chat

In the `[Rocket.Chat]` section of `etc/conf.cfg`, set the workspace URL and fill in **one** credential pair. Leave the other pair blank or omit it. Existing token configurations work unchanged. Use HTTPS and keep the config private.

#### Option 1 — Personal access token

1. Sign in to Rocket.Chat with an account that has joined the rooms you want to collect.
2. Click your avatar, open your account settings and select **Personal access tokens**. You can also open `/account/tokens` on your workspace, for example `https://chat.example.org/account/tokens`.
3. Enter a token name such as `ail-feeder`. Keep the default two-factor authentication setting, click **Add** and complete any authentication prompt.
4. Before closing the confirmation dialog, copy **User ID** into `user_id` and **Token** into `auth_token` in `etc/conf.cfg`. Rocket.Chat shows the full token only once.

```ini
[Rocket.Chat]
url = https://chat.example.org
user_id = YOUR_USER_ID
auth_token = YOUR_PERSONAL_ACCESS_TOKEN
```

If **Personal access tokens** is missing, ask your workspace administrator to check the `create-personal-access-tokens` permission. If you lose the token, regenerate it and update `auth_token`.

An existing session token also works with `user_id` and `auth_token`. The feeder never renews or logs out a token you supply.

#### Option 2 — Username and password

Use this option if the account can sign in with a password through the Rocket.Chat REST API. It does not need permission to create personal access tokens.

```ini
[Rocket.Chat]
url = https://chat.example.org
username = YOUR_USERNAME
password = YOUR_PASSWORD
```

The feeder signs in at startup, keeps the session token in memory and logs out on exit. If the session expires, the feeder signs in again and retries the request once. If your workspace requires an interactive sign-in, such as SSO or a two-factor prompt, use a personal access token.

Run `python3 bin/feeder.py chats` to verify either method without contacting AIL. Switching methods for the same Rocket.Chat account preserves the feeder UUID and monitor position when you keep the same config path and server URLs.

### Configure AIL

In the `[AIL]` section of `etc/conf.cfg`, set `url` to your AIL server's base URL and `apikey` to an AIL user API key. For both servers, include any deployment subpath and omit the `/api/v1` suffix. Start AIL with the FeederImporter running. The optional `feeder_uuid` defaults to a stable UUID derived from the Rocket.Chat URL and user ID.

Set `REQUESTS_CA_BUNDLE` to a trusted CA bundle if either server uses a private certificate authority. Use `python3 bin/feeder.py --config /path/to/other.cfg chats` for a different configuration.

## Command-line options

| Option | Available with | Default | Description |
| --- | --- | --- | --- |
| `--config PATH` | All commands | `etc/conf.cfg` | Choose a configuration file. Place this option before the command. |
| `--since TIMESTAMP` | `messages`, `monitor` | All history for `messages`, current time for the first `monitor` poll per room | Start at this timestamp (inclusive). Use ISO 8601 with a time zone, e.g. `2025-01-01T00:00:00Z`. Saved monitoring progress takes precedence. |
| `--media` | `messages`, `monitor` | Off | Download and send supported attachments up to 5 MB each to AIL. |
| `--dry-run` | `messages` | Off | Print messages and metadata as JSON lines without contacting AIL or downloading attachments, even with `--media`. |
| `--interval SECONDS` | `monitor` | `30` | Wait this many seconds between polls. Use a positive integer. |
| `--once` | `monitor` | Off | Poll once, save progress and exit. |
| `--help`, `-h` | All commands | — | Show general help or use it after a command for specific help, e.g. `monitor --help`. |

## List rooms and preview data

```sh
python3 bin/feeder.py chats
python3 bin/feeder.py messages GENERAL --since 2025-01-01T00:00:00Z --dry-run
```

The first column of `chats` is the room ID. Replace `GENERAL` in the examples with an ID from that list. Both commands above work without AIL credentials. The preview prints message text and metadata as JSON lines and skips file downloads.

## Import or monitor

```sh
python3 bin/feeder.py messages GENERAL --media
python3 bin/feeder.py monitor GENERAL --since 2025-01-01T00:00:00Z --interval 60
```

* **One-time import** — `messages ROOM_ID` reads the entire available history, oldest first. Use `--since` to limit the time range. History pages are buffered in a temporary file before delivery. Repeating the command resends the selected history.
* **Continuous collection** — `monitor` polls all joined public channels and private groups every 30 seconds by default. Supply one or more room IDs to restrict collection. Direct messages require an explicit room ID. Use `--once` to run a single poll from a scheduler.
* **Backfill and continue** — On its first poll for a room, `monitor` starts at the current time or the inclusive `--since` timestamp. It then resumes from the room's saved position in `etc/conf.state.json` by default, next to the config. Run one monitor per config. The `messages` command leaves these positions unchanged.

AIL receives sender and room details, message timestamps, thread parents, quoted replies, mentions, reaction counts and filenames. To link a thread to its parent, include the parent in the import or import it first. Monitoring collects newly posted messages. It skips system events and encrypted messages and does not synchronize later edits or deletions.

Add `--media` to either import command to send the original JPEG, PNG, GIF, WebP, PDF or plain text upload up to 5,000,000 bytes. Downloads use the configured server's `/file-upload/` path. Unavailable files and redirects are skipped. AIL still receives the message and filename.

A successful submission means AIL queued the data. A failed submission leaves the room's position unchanged for retry. An interruption between submission and saving progress can cause a replay.

## Tests

The tests use simulated HTTP responses and need no credentials or running servers.

```sh
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

## License

[GNU Affero General Public License v3.0](LICENSE)
