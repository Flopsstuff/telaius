# The incoming SMS archive

The SIM holds 25 messages. When it is full, the network keeps new SMS (top-up confirmations
among them) until a slot is free, so nothing arrives. Telaius copies every received SMS to a
private archive on disk and then frees its slot, without anyone calling a tool.

## How it runs

A systemd user timer starts `telaius sms archive` every two minutes (`deploy/`):

```bash
cp deploy/telaius-sms-archive.service deploy/telaius-sms-archive.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now telaius-sms-archive.timer
loginctl enable-linger "$USER"      # once, so the timer runs without a login session
```

- **Stop it:** `systemctl --user disable --now telaius-sms-archive.timer`. Nothing else changes;
  the SIM fills up again.
- **Deleting from the SIM** is a separate switch in `telaius.toml`, off by default:

  ```toml
  [sms_archive]
  delete = true
  ```

  `TELAIUS_SMS_ARCHIVE_DELETE=0` overrides it for one run. `telaius sms archive --dry-run` and
  `--delete` force the mode for one pass.
- **Status:** `telaius sms archive --status` prints `messages/archiver.json`: used/total slots per
  storage, the last pass and the last successful one, archived/deleted totals, error counts and
  `alarms`. Log: `journalctl --user -u telaius-sms-archive`.
- **Alarms:** a pass exits 1, so the unit shows in `systemctl --user --failed`, when a storage is
  at least `warn_percent` (80 %) full, when no pass has succeeded for `stale_minutes` (60), or
  after three passes in a row with errors. To get notified, add `OnFailure=` in a drop-in.

### Why a timer

- An MCP stdio server is one per client and lives only as long as the client, so a polling loop
  inside it would run twice, or not at all.
- Waiting for `+CMTI` notifications needs a process that keeps the AT port open all the time, and
  the modem has one AT port, which a call holds for its whole duration.
- A short pass every two minutes under the existing modem lock needs no daemon. It skips when the
  modem is busy and does not block a call or an SMS.

## One pass

Everything happens under the modem lock (`purpose: "sms archive"`), so no call, `send_sms`,
`list_sms` or AT console runs in between.

1. `AT+CMGL=4` in `SM` and `ME` lists the slots. Only received messages (stat 0 *REC UNREAD* and
   1 *REC READ*) are taken.
2. The slots are grouped: a single SMS, every part of a long SMS, a PDU that does not decode, and
   parts of a long SMS still incomplete after `orphan_hours` (24 h). Incomplete parts younger than
   that stay on the SIM, are not archived, and `sms list` shows them with `complete: false`.
3. Each group is written to `messages/inbox/<date>-<hash>-<copy>.json`. The file goes to a
   temporary file first (0600, `O_EXCL`), then fsync, rename, and fsync of the directory. Then it
   is read back and its PDUs are compared with the SIM.
4. Only with `delete = true`: each slot is read again with `AT+CMGR`. It must still hold the
   byte-identical PDU (the modem reuses a freed index for the next message), and then it is
   deleted with `AT+CMGD=<index>`. The record gets `deleted_at`.

If any step fails for a group, nothing of that group is deleted. The pass counts an error and the
next pass tries again.

A message is identified by the SHA-256 of its raw PDUs, never by SIM index or sender/time/text.
A group already in the archive and not yet deleted is matched again, not archived twice. Two
byte-identical PDUs on the SIM at the same time are archived as two copies (`copy` 0, 1).

## What it deletes, and what it never deletes

Deleted (only with `delete = true`): received messages whose archive file is written, read back
and identical, and whose slot still holds exactly that PDU. The same holds for undecodable PDUs
(archived raw: hex, storage, index, error) and orphaned parts (archived raw).

Never deleted:

- sent, unsent and draft messages (stat 2 and 3); they are not even archived;
- a slot whose content changed since the scan;
- parts of a long message still waiting for the rest, until `orphan_hours`;
- anything when a write, fsync or read-back failed.

`telaius sms delete` is unchanged: an explicit deletion by the user.

## Privacy

- `messages/` is gitignored and kept 0700, and so is `messages/inbox/`. Archive files,
  `archiver.json` and `sms.jsonl` are kept 0600. Every pass sets these modes again, whatever the
  umask created.
- Received messages are no longer copied to `sms.jsonl`; the archive is their only record.
- Logs and the status file hold counts, slot numbers and file names (date and hash), never sender
  or text.

## Recovery

- **The archive is the source.** Each file has the message (`sender`, `timestamp`, `text`) and the
  raw PDUs in `parts`. `telaius.sms.decode_deliver(pdu)` decodes them again.
- **A pass stopped half way** (power loss, kill): a file without `deleted_at` whose slot is still on
  the SIM is matched and finished by the next pass. A slot deleted just before the record was
  marked stays `deleted_at: null` in the archive. The message is safe; only the mark is missing.
- **The SIM is full anyway:** `telaius sms archive --status` tells why (a call holding the modem,
  errors, `delete` off). `telaius sms archive --delete` runs one pass that frees the SIM now.
- **Older messages:** `telaius sms backfill` imports the received messages from `sms.jsonl` and the
  first one-off export in `messages/inbox/` once, as `kind: "journal"` records without PDUs. A
  second run adds nothing. A journal record whose PDU is archived too is not listed twice.
