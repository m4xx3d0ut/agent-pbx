# 0002 — Tmux terminal topology

Status: accepted for Agent PBX v2

The v1 left/right composition and right-side tab bar remain. `Latest` gains a
focusable `PbxTerminalSurface` backed by a child PTY running a normal tmux
client. The selected runtime tmux server owns the real Codex pane, persistence,
and scrollback; Textual renders the client grid inside `Latest`.

The committed server mode is `dedicated`. `outer_if_present` may reuse a
validated outer tmux server and is the preferred local workstation override.
`outer_required` is available for managed environments. Same-server attachment
must reject recursive attachment to the PBX TUI and target client switches to a
single recorded client.

Plain configured function keys always invoke PBX navigation. The configured
passthrough modifier, initially Shift, sends the corresponding unmodified
function key to the child terminal. Thus F2 opens Events and Shift+F2 sends F2
to Codex warnings.

For the opt-in local `AGENT_PBX_TUI_VISIBLE_IDLE_TERMINAL` mode, typing or
pasting in a focused, ready Latest pane takes input automatically. When
selecting a different agent or operator, PBX releases the writer after it
verifies an empty composer in the currently bound pane. If the pane may still
contain a draft, PBX detaches its viewer and retains the writer lease for
that exact runtime. Select the original Latest pane to continue the draft.
The live Codex process holds the draft text.

Only the selected Latest terminal receives keyboard input. A parked pane's
writer lease protects it from ordinary tmux message delivery while the TUI
is running. If PBX loses that lease or the runtime changes, Latest opens
read-only and calls out the paused draft. The `/tmux return to view` palette
action remains available after you confirm that the composer is clear.

Managed PBX delivery sends the submit character to the exact pane under its
writer lease. This works with a read-only tmux viewer attached. The delivery
receipt records paste and submit progress and suppresses replay when either
step may have taken effect. If a matching interrupted delivery may still be
in the selected composer, Latest shows an amber notice with the
`/tmux take input` recovery action.

