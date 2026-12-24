# SM Sentinel

SM Sentinel (Staking Modules Sentinel) is a Telegram bot that sends notifications for Lido staking module Node Operator events.
It is designed as a multi-module watcher and currently supports both the Community Staking Module (CSM) and Curated Module deployments.

The project was originally created as CSM Sentinel by [@skhomuti](https://github.com/skhomuti), a member of the Lido Protocol community,
to simplify the process of [subscribing to the important events for CSM](https://docs.lido.fi/staking-modules/csm/guides/events/).
It now lives at [lidofinance/sm-sentinel](https://github.com/lidofinance/sm-sentinel) and covers multiple Lido staking modules.
You can either [run the bot yourself](https://github.com/lidofinance/sm-sentinel?tab=readme-ov-file#running-your-own-instance)
or use a [community-supported public instance](https://github.com/lidofinance/sm-sentinel?tab=readme-ov-file#public-instances), depending on your privacy preferences.

## Module support

The bot discovers the module type from `MODULE_ADDRESS` on startup and wires the matching notification adapter automatically:

- **Community Staking Module (CSM):** supports CSM v3 contracts.
- **Curated Module:** supports Curated Module events, MetaRegistry-based Node Operator labels, operator group notifications, and Curated-specific follow/unfollow buttons.

For CSM, subscriptions are managed by Node Operator ID. For Curated, the bot also shows Node Operator labels from the MetaRegistry when they are available.

Before Telegram polling starts, Sentinel reads the operator count and Curated names at a
single block. Startup requires the count. If a name is unavailable, the menu shows the
operator ID. Menu navigation and subscription validation use this in-memory directory
without RPC calls. `NodeOperatorAdded` and `OperatorMetadataSet` keep it current.

At startup Sentinel reads any intervening blocks that fall outside the configured
notification replay range solely to update the directory and module registration.
Historical alerts still use metadata at the event block. Replaying older events
cannot replace newer names in the menu.

## Public Instances
These bots are owned by [@skhomuti](https://t.me/skhomuti):

- Community Staking Module: [Ethereum](https://t.me/CSMSentinel_bot) and [Hoodi](https://t.me/CSMSentinelHoodi_bot)
- Curated Module: [Hoodi](https://t.me/CMSentinelHoodi_bot)

The [Holesky](https://t.me/CSMSentinelHolesky_bot) instance is no longer supported. 

Please note that no guarantee is given for the availability of the bot.
Also consider privacy concerns when using a public instance.

## Running your own instance 

**Upgrading an existing instance?** Stop the previous process and back up the entire
storage directory. Start the new image with the same bot and volume. [Revision 0004](docs/storage-plan.md)
automatically imports the old Telegram state into `FILESTORAGE_PATH/sentinel.sqlite3`.
Keep one trusted directory per bot.

First, you need to create a bot on Telegram. You can do this by talking to the [BotFather](https://t.me/botfather).

Then, create a `.env` by copying the sample matching the module and network you want to monitor:

- CSM: `.env.sample.ethereum` or `.env.sample.hoodi`
- Curated Module: `.env.sample.curated.ethereum` or `.env.sample.curated.hoodi`

Fill in the required fields:
- `TOKEN`: The token you received from the BotFather
- `WEB3_SOCKET_PROVIDERS`: A comma-separated list of websocket providers. The first URL is
the primary provider; SM Sentinel switches to the next healthy URL when the active
connection fails. `WEB3_SOCKET_PROVIDER` remains supported as an equivalent legacy alias;
`WEB3_SOCKET_PROVIDERS` takes precedence when both are set.
Preferably, use your own local node, for example the execution node you already run for validators.
But it is also possible to use a public node of any web3 providers.
- `MODULE_ADDRESS`: The staking module address to monitor. Use the CSM address for a CSM instance or the Curated Module address for a Curated instance.
- `MODULE_UI_URL`: Optional URL used in notification links. Use the matching CSM or Curated Module UI.

All other fields are pre-filled for the selected module and network. Dependent contract addresses, module type, staking module ID, and MetaRegistry address are discovered on startup.

SM Sentinel supports two dotenv files:

1. the application environment: the standard `.env` discovered by `python-dotenv`, or the file
   referenced by `ENV_FILE_PATH`;
2. an optional external secret bundle referenced by `SECRETS_FILE_PATH`.

Existing process environment variables take precedence over the application environment file.
Secret bundle values always take precedence. When `SECRETS_FILE_PATH` is configured, its file must
include a positive integer `SECRET_VERSION`. Sentinel checks that version periodically and shuts
down gracefully when it changes so the process supervisor can restart it with the new secrets.
Local setups that provide all values through `.env` or process environment do not need either file
path.

Application logs are emitted as one JSON object per line. The startup configuration event contains
only an explicit allowlist of non-secret settings; secret values, authorization headers, and RPC
credentials are redacted from messages, structured fields, and exception tracebacks.

Run the latest release with your configured `.env` and a volume for the bot's data.

```bash
docker run -d --name sm-sentinel --env-file .env \
  -v sm-sentinel-persistent:/app/.storage \
  ghcr.io/lidofinance/sm-sentinel:latest
```

To build and run your own checkout, sign in with a free Docker account and use Compose.

```bash
docker login dhi.io
docker compose up --build -d
```

## Container images

Public images are available from GitHub Container Registry. Use `latest` for the
current stable release or a version tag such as `1.2.3` to stay on a specific
release. See the [available image tags](https://github.com/lidofinance/sm-sentinel/pkgs/container/sm-sentinel).

A running instance reports its version, branch, and commit at `/build-info.json`.

## Local development

Install dependencies and run the bot with `uv`:

```bash
uv sync
uv run python -m sentinel.main
```

## Running alongside eth-docker
If you are running the bot on the same machine as the [eth-docker](https://github.com/eth-educators/eth-docker), 
you can use the execution client with no need to expose it outside the container.

You need to use a special docker-compose file that connects the Sentinel instance to the eth-docker network.

```bash
docker compose -f docker-compose-ethd.yml up -d
```

`WEB3_SOCKET_PROVIDERS` env variable is set to `ws://execution:8546` via docker-compose file,
so you don't need to specify it in the `.env` file.

## Extra configuration

An empty value (for example `BLOCK_FROM=`) is treated the same as an omitted variable:
the setting uses its default.

Pass the `BLOCK_FROM` environment variable to specify the block the bot should start monitoring events from.
Note that this may result in duplicate events if you set it to a block that the bot has already processed before.
`BLOCK_FROM=0` allows you to skip processing past blocks and always start from the head.
By default Sentinel resumes at the block after the last committed checkpoint. A fresh
instance starts at the head and commits the preceding block before marking startup complete.

`BLOCK_BATCH_SIZE` controls how many blocks are fetched per RPC request when processing historical events.
The default value is `5000`, which fits the default `--rpc-max-logs-range` of Besu.

`PROCESS_BLOCKS_REQUESTS_PER_SECOND` caps how many historical RPC requests `process_blocks_from`
issues per second when backfilling. Leave unset to disable throttling.

`DEPOSIT_DIGEST_TIME` sets the daily UTC delivery time for deposited signing key digests.
Use `HH:MM` format; the default is `09:00`.

## External operator alerts (Alertmanager)

See the [Alertmanager integration guide](docs/alertmanager.md) for setup, authentication,
payload requirements, delivery behavior, metrics, and SQLite storage.

## Admin access (ADMIN_IDS)

Some maintenance commands are restricted to admins. To enable them, set your Telegram user ID in the `ADMIN_IDS` environment variable.

How to find your Telegram user ID:
- Open a chat with `@userinfobot`, send `/start`, and copy the numeric `Id` value.

Configure the ID in your `.env`:

```
# Single admin
ADMIN_IDS=123456789

# Multiple admins (comma or space separated)
ADMIN_IDS=123456789,987654321
# or
ADMIN_IDS=123456789 987654321
```

### Admin broadcasts

Admins can broadcast messages via the in-bot Admin panel:

- Open `Admin` → `Broadcast`.
- Choose `All subscribers` to send a message to every chat subscribed to any node operator, then enter your message.
- Or choose `By node operator` and enter comma-separated node operator IDs (e.g., `1,2,3`), then enter your message.

Unconfirmed broadcasts expire when the process restarts. Membership, follows and
notification settings survive restarts.

### Dry run with Telegram previews

Set `DRY_RUN=true` at deployment and configure `ADMIN_IDS` to enable an additional admin
feed. The default is `false`. **Subscribers still receive notifications and confirmed
manual broadcasts are sent normally.** Both modes use the instance's configured
`FILESTORAGE_PATH`, including existing subscriptions, preferences, checkpoints and queue.

In a **private** chat, open `/start` → **Admin** → **Receive all alerts**. Use **Stop receiving
all alerts** to opt out. The button and its callback are only available in dry run. The choice
persists across restarts and is independent of operator subscriptions. An admin following an
operator can receive both the usual notification and a preview with a routing report.

Previews use the normal Telegram formatting and splitting rules. Each preview gets a separate
routing report as a reply. On-chain broadcasts appear once in the feed, operator-specific
messages once per operator, and personalized notifications (including digests) use all
affected operators together. Reports count ordinary recipients, messages and distinct texts
before Telegram splitting. They also show the number of Telegram parts for the preview.
Rendering and send failures are reported by error type when Telegram is reachable.

Alertmanager previews include alerts with zero eligible recipients and show how many chats
disabled the source. Counts reflect submission time. Subscriber deliveries retain their normal
durable queue and deduplication rules. Admin previews are best-effort, processed after subscriber
messages and discarded on restart or when the preview buffer is full. Webhook responses contain
no routing details.

## Integration test suite

End-to-end verification for on-chain events lives under `tests/integration`. Each
scenario replays a real transaction through a lightweight harness that exposes the
same `process_blocks_from` and `subscribe` entrypoints as the real subscription, allowing
the module event message engine to render the expected Markdown for every event.

To enable the suite:

1. Install a local fork provider:
   - [`anvil`](https://book.getfoundry.sh/anvil/)
2. Ensure `.env` contains a `WEB3_SOCKET_PROVIDERS` entry that can serve archive data;
   the tests reuse this value as the fork source (WebSocket URLs are
   translated to their HTTP equivalents automatically)

Each test spawns a dedicated local fork pinned to the case's block to keep state
deterministic. Run the suite with:

```
uv run pytest -m integration
```
