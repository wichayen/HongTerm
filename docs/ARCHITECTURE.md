# HongTerm Architecture and Module Contracts

Read together with `src/hongterm/core/models.py` and `src/hongterm/connections/base.py`. Signatures here are binding between modules.

## Threads

- **GUI thread:** Qt only. Never blocks, never touches a connection.
- **Core thread:** one asyncio loop that owns sessions, the arbiter and the MCP server (uvicorn).
- **Serial workers:** blocking pyserial reads and writes, handing data over with `loop.call_soon_threadsafe`.

GUI -> core: `runtime.submit(coro)`. Core -> GUI: the GUI polls its own event cursor on a ~16 ms `QTimer`; state, approval and AI changes arrive through listener callbacks **on the core thread**, which the GUI re-emits as queued Qt signals.

## Layout

```text
src/hongterm/
  core/         models, event_stream, echo, session, manager, runtime
  connections/  base, serial_conn, ssh_conn, telnet_conn, demo_conn, fake_board, factory
  mcp_server/   service, tools, completion (when a command is done), text (bytes -> plain text)
  storage/      settings, secrets, session_log
  ui/           main_window, terminal_view, render, monitor_view, dialogs, web/,
                controller (the only link between widgets and core), auto_reconnect (core loop, no Qt)
  app.py, __main__.py
tests/
```

## core

```python
# event_stream.py - thread-safe (lock); used from the core, GUI and logger
class EventStream:
    def __init__(self, session_id: str, max_events: int = 20000, max_bytes: int = 8_000_000)
    def publish(self, source, direction, data=b"", *, message="", spans=(), sensitive=False, error=False) -> Event
    def read(self, cursor: int = 0, limit: int = 1000) -> ReadResult   # events with seq > cursor; never consumes
    @property
    def last_seq(self) -> int
    def add_listener(self, cb: Callable[[Event], None]) -> Callable[[], None]  # sync, publisher thread; returns remove
    async def wait_beyond(self, cursor: int, timeout: float | None) -> bool    # core loop only
# When dropped > 0, events[0].seq == cursor + dropped + 1.

# echo.py - pure, no I/O, clock passed in
class EchoTracker:
    def sent(self, data: bytes, source: Source, now: float) -> None
    def received(self, data: bytes, now: float) -> tuple[EchoSpan, ...]
    def clear(self) -> None
# Matches RX with recently sent bytes in order, across chunk boundaries and multi-source input.
# Skips ANSI escapes. TX CR matches CR, LF or CRLF. Unmatched input expires (2 s). A span never
# splits an escape sequence or a UTF-8 character. Prefer missing an echo to colouring device output.

# session.py - core loop only, unless marked thread-safe
class Session:
    id: str; name: str; config: ConnectionConfig; stream: EventStream   # thread-safe to read
    state: SessionState; ai_mode: AiMode; ai_stopped: bool
    opened_by: Source               # HUMAN or AI, from SessionManager.open(source=...)
    last_human_seq: int             # seq of the latest HUMAN TX, 0 if none
    human_line_pending: bool        # unfinished text may be on the device's command line
    async def connect(self) -> None
    async def disconnect(self) -> None      # an explicit request: always notifies "disconnect_requested"
    async def reconnect(self, config=None) -> None   # callers outside core use SessionManager.reconnect()
    async def update_serial(self, config: SerialConfig) -> None
        # same port, new line settings: applied to the open port, else used by the next connect.
        # INVALID_ARGUMENT for another port, another kind of session or settings the driver refuses;
        # the old settings then stay. Publishes an EVENT and notifies "session_state".
    async def send_human(self, data: bytes) -> None
    async def send_terminal_reply(self, data: bytes) -> None
        # automatic xterm answers (cursor position, ...): SYSTEM TX, does not touch the human line.
        # Dropped while a password prompt is active and when not connected.
    async def send_ai(self, data: bytes, *, summary: str, wait_human: float = 10.0, on_state=...) -> int
        # on_state(AiState): APPROVAL while the user is asked, SENDING once they allowed it
    def reset_human_line(self) -> None      # user confirms the line is empty; also ends a hidden input
    def set_ai_mode(self, mode: AiMode) -> None
    def stop_ai(self) -> None               # cancels waiting AI writes and approvals, interrupts a running AI
        # write where the transport can (Connection.abort_write); blocks AI until resume_ai
    def resume_ai(self) -> None
    @property
    def ai_stop_event(self) -> asyncio.Event   # set while stopped; long MCP waits must abort on it.
        # resume_ai() replaces the event, so take the reference before sending
    async def resize(self, cols: int, rows: int) -> None
    async def send_break(self) -> None
    def text_tail(self, max_chars: int = 4000) -> str   # recent RX, ANSI stripped
    def current_line(self) -> str           # last unfinished RX line, ANSI stripped; used for the prompt
```

`send_ai` order of checks: connected -> not stopped -> not READ_ONLY -> approval when ASK -> wait until `human_line_pending` is false and no password entry is in progress (else `HUMAN_BUSY`) -> **re-check all of the above** -> write. It returns the TX event's `seq`. Each call is one atomic write; writes from any source are FIFO. After approval, exactly the approved bytes are sent. A write that is still pending when the session reconnects fails with `NOT_CONNECTED`. `ApprovalRequest.detail` is already escaped.

TX is published when the write succeeds; a failed write publishes an error EVENT instead. A fast response can therefore have a **lower** `seq` than its TX event: take `stream.last_seq` before sending to be sure to read all of it. The echo tracker is armed *before* the write so a fast echo is not missed. If the current RX line looks like a password / passphrase / PIN prompt when input starts, the bytes up to and including Enter are published with `sensitive=True`, empty `data`, and `message="[hidden input]"` (one event, no length); the echo tracker is not armed for them. A human write that starts at such a prompt is hidden completely, because one paste can answer several prompts. For AI input only the part up to Enter is hidden, so that the rest stays on record.

**Password prompts.** A prompt stays open for human input until Enter, Ctrl-C or Ctrl-D is sent, a shell or login prompt appears, or 20 more lines arrive, so a message printed after it does not expose the password, whether it is received later or in the same chunk. A prompt followed directly by a newline in the same chunk counts as answered. Other output that contains, for example, `password: x` opens a prompt too; the next human command is then hidden unless a recognised shell prompt came first. For AI input the last line must still be the prompt, not counting kernel and systemd status messages, so that commands stay on record. After a password was entered, AI input waits until the device shows a new line followed by 0.2 s of silence (at most 10 s, because rejecting a password can take several seconds; that is also how long `send_ai` waits by default). AI input answers a password prompt only if that prompt was open when `send_ai` was called; input queued earlier waits and then fails with `HUMAN_BUSY`.

**Human line.** `human_line_pending` is set by typed text and by keys that can put text on the line (Tab, history recall, Alt+key). Only Enter, Ctrl-C or `reset_human_line()` clears it. Directly after Ctrl-V (quoted insert) Enter and Ctrl-C are text and do not. Backspace, Ctrl-D and Ctrl-U do not, because text may remain. It is also set when a human or AI write was sent only in part.

**Reconnecting.** A device behind a serial port or a Telnet console server does not notice a reconnect, so for `SerialConfig` and `TelnetConfig` the pending human line and an open password prompt are kept across disconnect, loss and failed attempts. A notice after "Connected" says so. If the device was restarted in the meantime, AI gets `HUMAN_BUSY` until the user presses Enter or confirms that the line is empty. SSH and the demo start a new shell and are reset.

Known limits: the kept state belongs to the session, so closing the tab and opening the port in a new one loses it. Enter counts as the end of the line even when the shell then waits at a continuation prompt (after `\` or an open quote), where an AI command would be joined to the unfinished one.

**Stop AI during a write.** `send_ai` fails with `AI_STOPPED` and an error EVENT tells how much was sent. Bytes already handed to the driver (about 50 ms of data), and SSH or Telnet data already written to the socket, cannot be recalled. A write that had finished anyway is recorded and succeeds.

Data received while `Connection.open()` is still running is published after the "Connected" event. A clean close by the remote side gives `DISCONNECTED`; an error gives `CONNECTION_LOST`.

```python
# manager.py - core loop only, except list snapshots
@dataclass(frozen=True)
class ApprovalRequest: id: str; session_id: str; session_name: str; summary: str; detail: str
class SessionManager:
    def __init__(self, connection_factory, *, max_events=20000, default_ai_mode=AiMode.ASK, approval_timeout=55.0)
    # connection_factory(config, on_data, on_closed) -> Connection
    async def open(self, config, *, name: str = "", source: Source = Source.HUMAN) -> Session
        # serial endpoint already open -> HongTermError(ALREADY_OPEN) whose message names the existing session id
        # failure -> the session is removed and the error raised
    async def reconnect(self, session_id: str, *, config=None) -> None
        # NOT_FOUND when the session was removed. config: new settings for the same endpoint;
        # ALREADY_OPEN when another session uses the port, with nothing changed
    async def close(self, session_id: str) -> None     # disconnect and remove; its open approvals fail with
        # NOT_FOUND, and the removed session can no longer connect
    async def close_all(self) -> None
    def get(self, session_id: str) -> Session           # NOT_FOUND
    def sessions(self) -> list[Session]                 # thread-safe copy
    async def request_approval(self, session: Session | None, summary: str, detail: str) -> None
        # returns when allowed; raises DENIED | APPROVAL_TIMEOUT | AI_STOPPED
    def resolve_approval(self, request_id: str, allow: bool) -> None
    def set_ai_activity(self, state: AiState, detail: str = "") -> None
    def add_listener(self, cb: Callable[[str, object], None]) -> Callable[[], None]
        # kinds: "session_added"(Session) "session_removed"(id) "session_state"(Session) "ai_mode"(Session)
        #        "disconnect_requested"(Session): in any state, also when nothing was connected
        #        "human_line"(Session) "approval"(ApprovalRequest) "approval_done"(id) "ai_activity"((AiState, str))
        # with no listener at all, approvals are denied; otherwise a listener must handle "approval"

# runtime.py
class CoreRuntime:
    def start(self) -> None
    def submit(self, coro) -> concurrent.futures.Future
    def call(self, fn, *args) -> None        # call_soon_threadsafe
    def stop(self, timeout: float = 5.0) -> None   # cancels tasks, closes the loop, joins
```

## connections

`base.py` defines `Connection`: `open`, `write`, `close`, `resize`, `send_break`, plus `abort_write()` (default: does nothing) and `reconfigure(config)` (default: `INVALID_ARGUMENT`). Only serial implements the last two.

Serial: received bytes are collected for 5 ms, so that a burst is one event and the history covers more time. Long writes go out in pieces of 50 ms. `open()` that is cancelled while the driver blocks returns at once; the next `open()` of that port waits up to 5 s for its release. The I/O thread is a daemon, so a blocked driver does not delay the exit.

```python
# factory.py
def make_factory(host_key_prompt: HostKeyPrompt | None, known_hosts_path: Path) -> Callable[[config, OnData, OnClosed], Connection]
def list_serial_ports() -> list[tuple[str, str]]    # (device, description); blocking, call off the GUI thread
# fake_board.py
class FakeBoard:                       # transport-independent simulated Linux shell
    def __init__(self, output: Callable[[bytes], None], *, require_login=False)
    def feed(self, data: bytes) -> None
    async def aclose(self) -> None
async def serve_fake_board(host="127.0.0.1", port=0, **kw) -> asyncio.Server   # raw TCP for socket:// tests
```

SSH: unknown or changed host keys go through `host_key_prompt`; with no prompt they are rejected. A changed key is never accepted silently. Accepted keys are saved in `known_hosts_path`. Never set `known_hosts=None`.

## mcp_server

```python
# service.py
class McpService:
    def __init__(self, manager, settings, secrets, log_controller, connection_factory_profiles=None)
    # connection_factory_profiles: saved profile -> ConnectionConfig without secrets
    #   (default tools.config_from_profile)
    async def start(self) -> None      # raises CONNECT_FAILED if the port is in use
    async def stop(self) -> None       # never touches terminal sessions
    @property
    def running(self) -> bool
    @property
    def url(self) -> str               # http://127.0.0.1:8765/mcp
    def clients(self) -> list[str]     # recently active client names
```

Every request needs `Authorization: Bearer <token>`, compared with `hmac.compare_digest`; anything else gets 401 before reaching the SDK. Host and Origin are validated. The server binds to 127.0.0.1 only. Tokens and passwords never appear in logs, errors or tool results.

Tools: `list_sessions`, `get_session_info`, `get_connection_status`, `list_serial_ports`, `list_profiles`, `connect_serial`, `connect_ssh` and `connect_telnet` (SSH takes a saved **profile name**, never a password), `disconnect`, `run_command`, `send_command`, `send_raw_data` (hex), `read_terminal` (cursor), `wait_for_text`, `get_recent_output`, `clear_terminal`, `start_logging`, `stop_logging`, `get_log_info`.

- `connect_*` and `disconnect` always need approval. `connect_serial` returns the session that already has the port open, also when the human opened it during the approval, with `settings_differ` when explicitly given settings do not match. Otherwise it reconnects the latest session of that port; settings that are left out keep the session's value. `connect_ssh` reads the password after the approval and refuses if the profile was changed meanwhile.
- `run_command(session_id, command, timeout=30, expect=None, capture_exit_code=False, abandon_running=False)` returns `{status, completed_by, output, start_cursor, next_cursor, exit_code?, expect_found?, transmitted, responded, human_input, interrupted, truncated, dropped}` with status `completed` (prompt returned or `expect` matched), `timeout` (still running; partial output returned) or `disconnected` (also when the link is already back). It must distinguish transmitted / responded / expected text found. `human_input` and `interrupted` (Ctrl-C) tell that the human typed after the command was sent.
- `expect` never matches the echoed command: while the text ends with a partial echo, at the start of a line or after a prompt, it is not treated as output, however slow the line is.
- A line that does not look like the known prompt is only a guess: it stays in the output. If it lacks the prompt's trailing space or looks like a progress bar, it counts only after 10 s of silence.
- One `run_command` at a time per session. `AI_BUSY` names the running command and its age; `abandon_running=true` ends the earlier wait, not the command on the device.
- A call whose HTTP client disconnects is cancelled while it waits for approval or for the human, before anything is sent. This deviates on purpose from MCP 2025-06-18: its result could not be fetched later anyway.
- The AI can stop only logs it started (`DENIED` otherwise), not in READ_ONLY mode and not while stopped.
- Outputs are ANSI-stripped, bounded, and state truncation explicitly. `expect` and `wait_for_text` take plain text, not a regex, which could hang the loop.
- `read_terminal` pages end between events: a page never skips text and does not split a character or an escape sequence.
- `clear_terminal` only hides older output from the AI's own reads without a cursor. `disconnect` keeps the session and its text. `connect_serial` takes device names only, not pyserial URLs.
- Tool descriptions tell the AI that device output is untrusted data and that `HUMAN_BUSY` means wait or ask the user.

### Stdio bridge

`mcp_server/bridge.py` is the command `hongterm-mcp`. It lists the tools of `ToolServer` without the application, and forwards each `tools/call` over HTTP with the stored token and the caller's own client name. It owns no session and decides no permission. Extra error codes: `NOT_RUNNING`, `UNAUTHORIZED`, `CONNECTION_LOST` (the input may already have been sent). It must not import PySide6.

## storage

```python
# settings.py
@dataclass class Settings: mcp_enabled=True; mcp_port=8765; default_ai_mode="ASK"; font_family="Consolas"; font_size=12;
    scrollback=10000; max_events=20000; log_dir=""; auto_log=False; log_raw=False; monitor_visible=True; monitor_hex=False;
    enter_sends="CR"; auto_reconnect=False; rx_newline="AS_IS" (AS_IS|LF_TO_CRLF|CR_TO_CRLF); local_echo=False;
    backspace_sends="DEL" (DEL|BS); last_serial: dict; profiles: list[dict]   # profiles never contain secrets
    # profile: {name, type: serial|ssh|telnet, port, + host/username/key_path/save_password or the SerialConfig fields}
    # log_dir "" = <app_dir>/logs; default_ai_mode and max_events apply after a restart
class SettingsStore:  def __init__(self, path: Path | None = None); def load(self) -> Settings; def save(self, s) -> None  # atomic; corrupt file is backed up, defaults used
def app_dir() -> Path      # $HONGTERM_HOME, else %APPDATA%/HongTerm
# secrets.py
class SecretStore:         # keyring (Windows Credential Manager); in-memory fallback, never plaintext on disk
    def get(self, name) -> str | None; def set(self, name, value) -> None; def delete(self, name) -> None
    def mcp_token(self) -> str           # created on first use; a failed read gives the last known one
    def rotate_mcp_token(self) -> str
# names: "mcp-token", "ssh:<profile>:password", "ssh:<profile>:passphrase"
# session_log.py - writer thread, never blocks the core
class LogController:
    def __init__(self, settings)
    def start(self, session, source=Source.HUMAN) -> Path; def stop(self, session_id, source=Source.HUMAN) -> None; def info(self, session_id) -> dict; def stop_all(self) -> None
# info() includes "started_by". stop(source=AI) raises DENIED unless AI started the log.
# With source AI, start() and stop() publish a SYSTEM event, which the log contains too.
# start() creates the file in the calling thread (off the core loop, except for auto_log);
# stop() does not wait: info()["finished"] tells when the file is complete.
# "2026-12-24 17:32:05.210 | HUMAN  | TX    | 000012  | uname -a"; session id in the header, sequence in the line,
# coalesces per-key TX and partial RX into lines, escapes control bytes so device output cannot forge a log line,
# optional .raw file with RX bytes, records dropped events, flushes at least every second.
```

## ui

- xterm.js assets are local under `ui/web/`; the page makes no network request and navigation away is blocked. Python and JS talk through `QWebChannel`; bytes are base64.
- TX is not printed. RX is written to xterm with colour added around `EchoSpan`s (human green, AI blue), restoring the device's own foreground colour afterwards. System messages are gray and errors red, on their own line.
- The GUI limits data in flight to xterm using write callbacks, and reports dropped events.
- Main window: menu, toolbar, session tabs, terminal, dockable monitor, status bar (connection, MCP, AI state), per-session AI mode, a prominent **Stop AI** button (all sessions, including ones opened later, until resumed), and a non-modal approval bar showing exactly what will be sent (control characters visible). Approval must never be triggered by a key press intended for the terminal.
- An approval request only flashes the taskbar button. It never activates the main window, because keys typed in a HongTerm dialog would then go to the device.
- Dialogs and message boxes are not modal, so Stop AI and approvals stay usable; New connection, Settings and Serial settings open once. File pickers are modal.
- The log button is refreshed every 250 ms, since the AI can start and stop logs too. A click does what the button says: "Start log" on a log the AI just started makes it the human's log.
- Counts in repeating escape sequences (REP, IL, DL, SU, SD, ICH, DCH, ECH, CHT, CBT) are limited to the screen size before xterm.js handles them. This uses `terminal._core`, so check it when xterm.js is updated.
- Automatic answers of xterm.js go through `send_terminal_reply` and are recorded as SYSTEM TX.
- The terminal is reset at each reconnect, so a dead full-screen program does not leave it unusable.
- `AutoReconnect` (off by default) retries a serial session only after CONNECTION_LOST and only while its port is listed: every second, and up to 30 s apart if the port cannot be opened. It sets Automatic AI mode to Ask first. It ends when someone asks to disconnect, connects or closes the session; changed serial settings are used by the next attempt.
- A profile is loaded only when it is chosen from the list, not when its name is typed. Overwriting a profile that was not loaded needs a second Save.
- Paste of multiple lines asks for confirmation.
