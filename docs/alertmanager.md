# External operator alerts (Alertmanager)

Set `ALERTMANAGER_WEBHOOK_SOURCES` to a secret JSON object mapping publisher IDs to lists
of active bearer keys. An unset/empty value or `{}` disables `POST /webhooks/alertmanager`.
`ALERTMANAGER_WEBHOOK_HOST` defaults to `0.0.0.0` and `ALERTMANAGER_WEBHOOK_PORT` to `8081`.
Send a publisher's key as `Authorization: Bearer <key>`.

An infrastructure administrator generates each key using a cryptographic random generator:

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Store the generated values in your secret manager, not in the repository. Sentinel receives
the registry below; replace the placeholders with generated values. Each publisher receives
only its own key, for example through Alertmanager's `credentials_file`.

```dotenv
ALERTMANAGER_WEBHOOK_SOURCES='{"evm":["<generated-key>"],"other-monitor":["<another-generated-key>"]}'
```

Publisher IDs start with a lowercase letter and use lowercase letters, digits, `_` or `-`
(up to 64 characters). Configure up to 64 publishers, with one or two unique keys each.
Keys contain 32 to 512 printable ASCII characters without spaces; the command above generates
32 random bytes encoded as a URL-safe key. Keys cannot be reused across publishers.
No Telegram command or registration API is involved.

The registry is read at process startup. After updating a Kubernetes Secret injected into
the environment, restart the Pod or use your existing secret reloader. With the existing
`SECRETS_FILE_PATH` dotenv bundle, update the JSON value and increment `SECRET_VERSION` to
request a graceful restart. Merely changing a Secret does not update an existing environment.

For rotation, first register `["<old-key>", "<new-key>"]` under the same publisher ID and
restart Sentinel. Then switch the sender to the new key using its normal credential reload
procedure. Finally remove the old key and restart Sentinel again. Both keys identify the
same publisher and share receipts/limits. Removing a publisher rejects its credentials and
pauses its pending deliveries after restart; adding that ID back resumes them. Review queued
messages before re-enabling a compromised publisher. Changing a publisher ID creates a new
identity and does not transfer its pending queue.

Each registered publisher is trusted to send alerts for any subscribed operator of this
instance's chain/module. Identity comes from the authenticated key, never from payload labels.
The publisher ID appears in notifications and admission/delivery logs; keys are redacted.
When several tools share one Alertmanager, that Alertmanager is the authenticated publisher;
an upstream `source` label does not prove which tool originally produced an alert.

Expose a public listener through your HTTPS reverse proxy. For a local Docker proxy, publish
it with `-p 127.0.0.1:8081:8081` (or the equivalent Compose `ports` entry). In Kubernetes, add
a ClusterIP Service for `8081`; an in-cluster Alertmanager can use that Service directly.
An external sender needs a TLS Ingress/Gateway routing only `/webhooks/alertmanager` to that
Service and preserving `Authorization`. Keep health/metrics on `8080` internal. `/ready`
requires the Alertmanager component to finish `start()`, including its no-op when disabled.
The health response's `alertmanager_ready` is always a boolean; `/startup` and `/live` remain
independent of webhook startup/catch-up. Preserve the existing PVC and one active bot process
per instance, including during rollouts; overlapping processes are not supported.

The receiver accepts the standard Alertmanager version `4` webhook JSON. Each item in `alerts`
must contain these fixed labels with decimal integer **string** values:

| Label | Meaning |
| --- | --- |
| `chain_id` | Execution chain ID, checked against the RPC chain validated on startup |
| `staking_module_id` | Module ID, checked against the module discovered through Staking Router |
| `node_operator_id` | Node Operator ID within that module; `0` is valid |

There is no configurable label mapping or fallback to `commonLabels`, `nos_id`, or `nos_module_id`.
If no registered module ID is discovered, the application and webhook listener still start.
Authenticated valid webhooks return `503` without queuing messages.
Previously accepted notifications continue to be delivered from the runtime-owned database.
Once the module adapter discovers the registration ID (including a refresh on `Resumed`),
new webhooks can be validated and accepted without restarting Sentinel.
Application readiness is not blocked by the missing ID once the listener has started.
The entire request is validated before any notifications are queued, so a missing/invalid label
or a different chain/module rejects the whole batch. Route each chain/module to its own
Sentinel instance.

For example, the relevant fields of a webhook are:

```json
{
  "version": "4",
  "status": "firing",
  "alerts": [
    {
      "status": "firing",
      "labels": {
        "alertname": "MissedAttestations",
        "chain_id": "1",
        "staking_module_id": "3",
        "node_operator_id": "42"
      },
      "annotations": {
        "title": "Missed attestations",
        "description": "30 validators missed attestations in the last 3 epochs",
        "epoch": "450000"
      }
    }
  ]
}
```

Sentinel sends each alert only to existing subscribers of its Node Operator, in the same style
as on-chain notifications:

```text
🚨 Missed attestations

30 validators missed attestations in the last 3 epochs

nodeOperatorId: 42
Epoch 450000
Source: evm
```

The bold first line is `annotations.title`, or `alertname` when the title is missing or blank.
`annotations.description` is the message body. The footer has the Node Operator ID, links to
relevant explorer pages, and the authenticated publisher ID. Displayed text is escaped for
Telegram MarkdownV2. Group annotations are not forwarded. Long text is split to fit Telegram's message
limit. A `resolved` alert gets
`ℹ️` and a `(resolved)` suffix: this is the source's status, not proof of operator recovery.

Send optional reference values as strings in each alert's `annotations`. This lets the values
change between evaluations while the alert keeps its existing label identity.

| Field | Explorer page |
| --- | --- |
| `epoch`, `slot` | Epoch or slot on `BEACONCHAIN_URL` |
| `validator_index` or `validator_pubkey` | Validator on `BEACONCHAIN_URL` (index takes precedence) |
| `block_number` | Execution block on `ETHERSCAN_URL` |
| `tx_hash` | Transaction on `ETHERSCAN_URL` |
| `address` | Account or contract on `ETHERSCAN_URL` |

Use unsigned decimal values for numbers and fixed-length hex for hashes, pubkeys, and addresses.
Sentinel skips invalid values and links whose explorer is unconfigured.

Example Alertmanager configuration for one network/module (adapt the URL and existing routes):

```yaml
route:
  receiver: sentinel
  group_by: [chain_id, staking_module_id, node_operator_id, alertname]
  group_wait: 10s
  group_interval: 1m
  repeat_interval: 1h

receivers:
  - name: sentinel
    webhook_configs:
      - url: https://sentinel.example/webhooks/alertmanager
        send_resolved: false
        max_alerts: 0
        http_config:
          authorization:
            type: Bearer
            credentials_file: /run/secrets/sentinel_webhook_token
```

For Ethereum Validators Monitoring, add the required routing labels at the source. Critical
notifications that combine several operators into a textual description must first be split
into one alert per operator. Its epoch-gated Prometheus rules and short-lived critical alerts
can resolve without operator recovery; keep `send_resolved: false` for those rules. A new
firing occurrence is not necessarily throttled by Alertmanager's `repeat_interval`.

Sentinel does not recalculate metrics, sum snapshots, or aggregate alerts across requests.
Grouping, thresholds, and reminder cadence belong to the monitoring source/Alertmanager.
Repeated requests from the same publisher with the same JSON content (ignoring object key
order) are deduplicated for 60 seconds, and while their deliveries remain pending. Different
publishers have independent receipts. Later identical reminders are allowed; an alert
fingerprint is never treated as a permanent notification ID.

An HTTP `202` acknowledges that Sentinel processed the batch. The response reports whether
Sentinel accepted it as new and how many alerts it received. Sentinel accepts a new batch
even when it has no eligible recipients. Telegram delivery runs asynchronously.

In a private chat, group, or supergroup, open `/start` → **Alertmanager alerts** and tap a source
to turn its alerts off or on across the chat's operator subscriptions. Any group member can change
the group's settings. The bot posts each change in the same group or forum topic with the source,
its new state, and the member who changed it. On CSM and CSM 0x02, sources start on. On CM
(Curated Module), sources start off. The default comes from the on-chain module type and
applies to each source until the chat chooses a setting. While a source is off, the bot skips
its alerts, including messages already queued for the chat.

When upgrading an existing instance, including Hoodi, Sentinel preserves every saved opt-out.
The old schema stored only opt-outs, so a source previously switched back on has no saved
row. Such sources inherit the module default on upgrade. On CM, tap the source in
**Alertmanager alerts** to resume delivery. Subsequent choices of either state survive restarts.

Pending messages survive restarts and cancellation. The worker rechecks membership,
subscriptions and source preferences in the same SQLite snapshot before sending. PTB's
shared `AIORateLimiter(max_retries=5)` handles `RetryAfter` and may pause all bot sends.
Sentinel logs a final Telegram error, counts it as `failed` and removes the delivery.
Other worker errors, such as a temporarily unavailable database, are retried with a backoff
of up to 60 seconds. A crash after Telegram acceptance and before local acknowledgement
can produce a duplicate.

Keep the storage directory mounted and run one bot process per directory. The database
is bound to the chain, module and numeric Telegram bot ID. A group upgrade, detected by
an update or a `ChatMigrated` response, moves subscriptions, explicit settings and pending
deliveries in one transaction. The new chat's preference wins on conflicts. Queue IDs and
order stay intact. The worker acknowledges by delivery ID and chat ID so an in-flight
result for the old chat cannot delete a moved delivery. The `chat_migrations` table
redirects late callbacks to the current ID.

The request limit is 1 MiB and 1000 alerts. There are at most 120 authenticated requests per
publisher per rolling minute, 4 in-flight requests per publisher, and 16 in-flight requests
overall. Reading a request body has a 5-second deadline. The outbox holds up to 1000 pending
message deliveries per publisher and 10,000 overall. The complete batch must fit an empty
queue after subscriber fan-out and text splitting; exceeding this capacity returns `422`
without queuing any messages. Reduce the alert group size or annotation length before
resubmitting; an unchanged oversized batch will not succeed on retry. Use Alertmanager
grouping to reduce batches, not `max_alerts`, which truncates notifications.
A retry of an already accepted batch acknowledges its original recipient snapshot, even if
subscriptions have changed.
A malformed body returns `400`, invalid routing/payload or a truncated batch `422`,
missing/incorrect authorization `401`, an oversized body `413`, and an unsupported content type
`415`. Temporary request/concurrency limits, body-read timeouts, and a temporarily
full/unavailable outbox return `503` so Alertmanager can retry. Its generic webhook retries
`5xx`, not ordinary `429` or `401` responses: account for this in proxy rate limits and
rotate keys with overlap.
Set `max_alerts: 0` to avoid dropping alerts from webhook batches.

The existing `/metrics` endpoint also exports these feature metrics:

| Metric | Labels | Meaning |
| --- | --- | --- |
| `sentinel_alertmanager_webhooks_total` | `source_id`, `status` | Webhook responses by HTTP status, including rejections |
| `sentinel_alertmanager_batches_total` | `source_id`, `outcome` | Acknowledged batches: `accepted` or `duplicate` |
| `sentinel_alertmanager_pending_deliveries` | `source_id` | Persisted messages awaiting completion, including paused sources |
| `sentinel_alertmanager_oldest_pending_age_seconds` | `source_id` | Age since enqueue of the oldest pending message; zero when empty |
| `sentinel_alertmanager_deliveries_total` | `source_id`, `outcome` | Outbox outcomes: `sent`, `failed`, `migrated`, or `unsubscribed` (chat no longer eligible, including source opt-outs) |

Source labels come from authenticated identities; unauthenticated requests use an empty
`source_id`. Keys, chat IDs, and payload labels are never metric labels. Queue gauges are
restored from SQLite at startup, and retries do not reset message age. Counters reset on
process restart. The delivery worker refreshes queue gauges at most once every five seconds
after the queue changes, so they can lag the outbox by up to five seconds. If the SQL read
fails, the previous values remain and the worker retries five seconds later, even when the
queue is empty. Committed requests and delivery continue. Delivery outcomes count calls after
PTB returns, while the existing
`sentinel_telegram_*` metrics continue to measure individual HTTP attempts within PTB.

## Shared SQLite storage

`BotRuntime.database` owns the SQLAlchemy async engine for `sentinel.sqlite3`, SQLite settings,
and installation identity. [Revision 0004](storage-plan.md) imports legacy Telegram state
on the first upgrade. Startup checks ownership
before running Alembic. Upgrades and initial binding share one transaction even when the
webhook receiver is disabled. Alertmanager uses `alertmanager_requests` and
`alertmanager_deliveries` for the outbox and `alertmanager_preferences` for explicit
settings. Resolve chat IDs inside the transaction. Include any new chat-scoped rows in
`sentinel.app.chats.migrate_chat`.
Stopping the webhook listener does not close the application database.

Use `async with database.transaction() as session` and pass the same session to participating
repositories to atomically commit or roll back their writes. This reserves the SQLite writer
with `BEGIN IMMEDIATE` before checking deduplication or queue quotas. Use
`session.begin_nested()` for explicit savepoints. Each concurrent operation gets its own
session. Close transactions before Telegram/RPC calls; the worker sends detached delivery
snapshots. SQLite I/O uses aiosqlite background threads, so lock waits do not block the event loop.
Connections set `temp_store=MEMORY`: sort spills, statement journals, and temporary tables stay in
process memory, so a read-only root filesystem needs no writable `/tmp`. The database, WAL, and
shared-memory files stay in `FILESTORAGE_PATH`.

Schema revisions live in `sentinel/migrations/versions`; do not create tables in repositories
or edit a revision after release. Generate a revision with
`uv run alembic revision --autogenerate -m "describe schema change"`, review it, and test both
upgrade and rollback behavior. Initialize a new database by starting Sentinel: it validates the
RPC identity and binds that identity atomically with the initial schema. The Alembic CLI only
operates on an already-bound database. Revision 0004 requires the verified bot ID from
Sentinel startup. Standalone CLI upgrades and offline SQL generation stop at this revision.
The CLI defaults to `.storage/sentinel.sqlite3`; for another
path, supply an Alembic config with the corresponding `sqlalchemy.url`. Runtime startup uses
`FILESTORAGE_PATH` and does not depend on the CLI config. SQLite table alterations use Alembic
batch migrations. The unreleased pre-Alembic prototype schema is not a supported migration source.
The Docker image includes the CLI config; `docker compose exec csm-sentinel alembic current`
reports the revision of the default database. Normal startup applies migrations automatically.

Chain checkpoints and buffers share the same database. The chain notification queue
and admin previews remain in memory. See [runtime behavior](storage-plan.md#runtime-behavior)
for delivery and restart boundaries.

Environment configuration uses a Pydantic `Config` and an `ExplorerLinks` dataclass.
The loader reads the environment explicitly. The module adapter receives discovered
`ContractAddresses` separately.

[Back to README](../README.md#external-operator-alerts-alertmanager)
