# Caller and Operator delivery

> **Applies to:** Agent PBX 2.9.x
> **Last reviewed:** 2026-12-16

## Keep actionable work tied to its assignment

Use the campaign assignment flow for requests that are expected to produce work. In an installation that enables managed messaging, a paired root Operator can also pass the exact `assignment_id` to `pbx_message_send` when sending an instruction to the assignment's bound recipient. Use the same message UUID for a status check or replay of the same request. Use `reply_to` for a conversation reply.

When a native campaign dispatch records that it stopped before paste, use the exact assignment delivery action to retry once. It requires the original command ID, payload digest, and retained recipient fork. A controller can record an owner relay or attest to a recipient acknowledgment. A fork can acknowledge directly using `pbx_operator_ack_assignment_delivery` with its current credential. The receipt labels each source of evidence. An ambiguous dispatch requires review before any new delivery.

The worker checks the registered sender and recipient threads, relationship, and work revision before deferred dispatch. Completed or revised assignments get a blocked delivery receipt. A message accepted by Codex has its own transport receipt. Operator acknowledgment and task completion are separate updates on the assignment. Historical plain conversational rows have no assignment binding. Review their pending status before an attended live restart if they contain task instructions.

A controller enables native scoped messaging with `AGENT_PBX_MESSAGING_ENABLED=1`. Once the daemon has registered the exact Codex thread, the authenticated controller can issue a scoped credential using `POST /v2/agents/{agent_id}/messaging-credential` with that `codex_session_id`. Configure that seat's MCP access using the issued bearer in a private environment. The credential permits its paired messaging surface and the named caller's reporting tools. Global controller endpoints require the controller credential.

## Request a DM outside a current pairing

Set `AGENT_PBX_DM_SCOPE_REQUESTS=1` on the messaging daemon and controller TUI to enable review. Set `AGENT_PBX_DM_SCOPE_AGENTS` to a comma-separated, case-sensitive set of permitted agent IDs to restrict eligibility. An empty set makes the active managed roster eligible to request review. Set `AGENT_PBX_DM_SCOPE_ACCENT` to a hex color on the controller TUI to customize its **DM SCOPE** banner.

The named sender uses `pbx_message_scope_request` with the recipient, reason, and a stable request UUID, then `pbx_message_scope_wait` for a bounded in-turn check. An authenticated controller can also start a request from **DM SCOPE** or `/dm scopes`. Use F8 to focus pending DM scopes in oldest-first order. Review the sender, recipient, retained threads, and optional campaign before deciding. **Once** permits the exact message UUID during the request window. **Until campaign end** additionally requires ongoing campaign membership. **Until revoked** keeps the exact directed pair eligible while both original threads and any selected campaign remain current. Use **Prompt sender** if a controller-started request needs to be delivered as an instruction to the sender.

Pass the approved `scope_request_id` on `pbx_message_send`. A revoked grant blocks dispatch that has yet to pass its final delivery check. The recipient uses `pbx_message_acknowledge` to explicitly acknowledge an already delivered message. Existing paired messages continue to use their configured route.

When approving a scope, select **Allow one reply per delivered message** to admit one return message from the original recipient. Reply with `pbx_message_send` and the delivered message ID in `reply_to`. An **Until revoked** approval gives each new delivered message its own reply. Each reply is bound to the original threads, expires after one hour or when the originating scope ceases to be valid, and does not grant another reply. Existing scopes retain their original decisions.

When a pairing refusal reports a permitted peer, use that peer or the existing owner-reviewed Operator handoff. The assigned fork can read an evidence note after acknowledgment when its artifact bundle contains a `joplin_note` entry with `note_id` and the exact `revision`. Use `pbx_joplin_get_shared_note` with the handoff and note IDs. Attach the note from the proposing operator's own note scope. Updating the note requires a newly reviewed attachment revision. Keep credential and login material in the receiving user's existing private scope.

A successful Joplin write returns the saved note's stable link. Sync queued and remote sync failed are separate statuses. Keep the saved link and wait for sync status before retrying a remote read or sharing to a client that depends on remote sync.

## Switch roster entries while editing

When you switch away from a managed terminal, the TUI parks its writer. It releases the lease after it verifies that the same pane has a visibly empty composer. Use `/tmux return to view` to keep the selected pane in capture mode. For a draft, use `/tmux take control` and submit or clear the draft. The TUI renews the parked lease while the recorded pane, process, and owning client still match. A retired pane or expired lease requires the regular managed runtime attach flow.

## Check the WorkerBee fixture from its actual seat

Run `python3 ops/workerbee/fixture-preflight.py --uid <uid> --artifact <wheel>=<sha256>` from the named fixture principal. Add `--user-manager`, `--mount`, `--device`, and the expected namespace arguments when the fixture contract requires them. Keep the output with the exact published package receipt. A successful host probe and a successful fixture probe are distinct observations.

For F10, verify the canonical Git checkout against the daemon's approved project roots. When a sealed fixture lives elsewhere, preserve its custody record and stage a freshly pinned equivalent under an approved root if the fixture owner allows it. The preview proves caller launch eligibility. WorkerBee native-direct project admission, the exact canonical workspace, derived engine namespace, and lease are separate owner readbacks. Pass the admitted checkout explicitly as `k1s_root` when the tool contract calls for it.

For an existing isolated project, record its scope, route revision, backend generation, and idle state. Drain the named owner, then verify its processes, sockets, mounts, and listener are retired. Use its supported project-only wake procedure, verify a fresh scope and authenticated status, and confirm rollback to the pinned artifact with the prior route and data intact. A newly scoped checkout needs initial admission before the existing-project wake flow applies. These checks can use an isolated fixture while the workstation continues serving.

## Hand off an authenticated application session

Confirm the full LAN origin with the owner and install the site's CA through the receiving browser or operating system's supported trust setup. Use a private browser profile and verify the connection to that exact origin. For a narrowly scoped test with an owner-provided certificate or verified public-key pin, keep the pin specific to the approved test origin and record its expiry.

After login, read back the selected project and role through the authenticated UI. Give the receiving operator the exact origin, project, role, and session expiry or reauthentication requirement. Use the receiving operator's scoped credential and keep passwords, tokens, and cookies out of PBX messages, note bodies, and exported evidence.
