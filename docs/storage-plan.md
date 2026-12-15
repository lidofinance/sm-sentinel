# SQLite storage and startup migration

Sentinel stores durable state in `FILESTORAGE_PATH/sentinel.sqlite3`. Use a separate,
trusted directory for each bot, including a dry-run deployment. A token rotation for the
same bot keeps the numeric bot ID and the existing state.

## Upgrade an existing instance

1. Stop the old process and back up the entire storage directory. Include
   `persistence.pkl`, `sentinel.sqlite3` and any matching `-wal` and `-shm` files.
   Keep the previous image for rollback.
2. Start one replica of the new image using the same bot, network, module, volume and
   `FILESTORAGE_PATH`. In Kubernetes, preserve the existing PVC and any subdirectory
   under its mount point. Wait for the old pod to exit before starting the new one.
   The old files cannot identify the original Telegram bot, so verify this pairing
   before the first upgrade.
3. Check `/ready`, the processed block, pending windows, follow menu and admin counts.
   Review the migration log for skipped malformed legacy records.

Startup obtains the bot ID from Telegram and the chain and module identity from RPC.
Before polling, it checks any existing SQLite identity and runs Alembic. Revision
`0004` reads a trusted sibling `persistence.pkl` once if present. It verifies the
pickle manifest, reconciles both subscription indexes and transfers pending state.
The schema, bot binding, imported rows and revision number commit together. With no
pickle, the new tables start empty and existing Alertmanager data is retained.
A fresh installation follows the same startup path.

For example, upgrading from v1.9.5 applies `0003` and `0004` in one startup. No
migration flag, Kubernetes Job or manual Alembic command is needed. A standalone
Alembic upgrade cannot perform `0004` because it lacks the verified Telegram identity.

## Recovery

Unreadable files, missing or mismatched identities and conflicting subscriptions
stop startup and roll back the upgrade. Check the mounted directory and restore a
consistent backup before retrying. For conflicting subscriptions, compare the
operator routes in `bot_data.no_ids_to_chats` with each chat's `node_operators`
after decimal ID normalization and group redirects. The migration never chooses
between contradictory records. As in the previous reader, malformed individual
digest events, windows and job timestamps are skipped and counted in the log.

After a successful upgrade the old pickle stays untouched. Subsequent starts skip
`0004` and never read it. Archive the file with the old backup. To roll back before
accepting new writes, stop the new process and restore the entire matching backup
with the old image. A schema downgrade cannot rebuild the pickle. After accepting
writes, reconcile the changes before restoring a backup or fix forward.

## Runtime behavior

- `chats` stores membership and preview opt-in. `subscriptions` stores one row per chat
  and canonical decimal operator ID. A departure suspends routing and retains follows
  and settings for rejoining. Global chain notices reach active chats. Manual broadcasts
  reach distinct active subscribers. Admin previews are independent of both.
- `chat_migrations` retains redirects for callbacks that finish after a group upgrade.
  One transaction moves follows, preferences and queued deliveries. Destination preferences
  win conflicts. Revision `0004` applies the same aliases to the two old subscription indexes.
- `chain_state` stores the processed block and the last completed UTC deposit digest
  boundary. An absent checkpoint starts at the head. A stored zero resumes at block one.
  Explicit `BLOCK_FROM` overrides either behavior.
- `pending_events` stores digest and aggregation inputs. Historical logs are written in
  batches of at most 500. Live logs are written as they arrive. Replaying a pending log
  is idempotent within its buffer. The first log for a key anchors a multi-block window.
  Revision `0004` combines legacy enabled and disabled top-up windows by block.
- Telegram conversations, unfinished admin broadcasts and pending previews expire at
  restart. The allowlist comes from `ADMIN_IDS` on each start.

After a successful handoff, SQLite removes the selected inputs and updates the checkpoint
or scheduled digest boundary in one transaction. A failed handoff retains the inputs.
The chain notification queue remains in memory. A crash can repeat a handoff or lose a
queued notification before Telegram delivery. Live head/log ordering and access to
historical RPC data still depend on the provider. Alertmanager has its own
[durable outbox and retry policy](alertmanager.md#shared-sqlite-storage).
