# HongTerm - Development Plan

Supersedes the phase plan and the design points listed below of the original specification, which is not part of this repository.

**Goal:** one desktop terminal that owns the UART / SSH / Telnet connection, where a human and an AI agent (via MCP) work in the same session, with a built-in monitor showing exactly who sent what.

## 1. Changes from the original specification

| # | Original | Now | Reason |
|---|---|---|---|
| 1 | Print TX in colour | Colour the device's **echo** of the TX | Printing TX and the echo would show every command twice |
| 2 | No monitor view | **Monitor pane**: time, source, direction, text/HEX | This replaces the external Serial Port Monitor; it is the exact record, terminal colour is best effort |
| 3 | `logging/`, `mcp/` packages at the root | `src/hongterm/...`, `mcp_server/`, `storage/` | The original names shadow the standard library and the MCP SDK |
| 4 | Write queue only | Queue **plus** human-line guard | A queue does not stop an AI command being appended to a half-typed human line |
| 5 | AI permissions in Phase 4 | Phase 1: Read-only / Ask / Auto and **Stop AI** | An agent can run `sudo` on real hardware |
| 6 | Log all TX | Input at a password prompt is never published | It would otherwise reach logs, the monitor and the AI |
| 7 | `send_command` + `read_terminal` | Adds `run_command` (send, wait, return output) | The agent otherwise cannot tell when a command finished |
| 8 | "AI connected" state | Derived from recent MCP activity | Streamable HTTP has no guaranteed persistent connection |
| 9 | qasync | Core and MCP on their own asyncio thread | A slow GUI cannot stall serial RX or MCP, and vice versa |
| 10 | Terminal widget unspecified | xterm.js in `QWebEngineView` | Complete VT emulation, scrollback, selection and Unicode |

## 2. Phases

| Phase | Content | Needs hardware? |
|---|---|---|
| 0 | Contracts, simulated Linux board | No |
| 1 | Core, Serial, MCP, permissions, terminal, monitor, logging | Only for final acceptance |
| 2 | SSH (host-key check, saved profiles) | No, tested with an in-process server |
| 3 | Telnet | No, tested with an in-process server |
| 4 | **Hardware acceptance** on PYNQ-Z2 | **Yes** |
| 5 | PyInstaller package, session replay, log export | No |

## 3. Testing without a UART

- `FakeBoard` simulates a Linux console: login, echo, no-echo password, prompt, coloured output, kernel messages, long output.
- The **real** `SerialConnection` runs against it through pyserial's `socket://` URL, so the worker threads and write path are exercised.
- **Demo board** is available in the application so the whole flow can be tried without hardware.

Not covered until Phase 4: real baud rate and parity, USB unplug behaviour, driver-specific errors, flow control, BREAK, real boot-log throughput.

## 4. Hardware acceptance checklist (Phase 4)

1. Correct COM port is listed and opens at 115200 8N1.
2. Boot log is complete from power-on; the GUI stays responsive.
3. Human and AI commands show in the right colour, without duplicates.
4. AI cannot append to a half-typed human line.
5. Unplugging USB gives CONNECTION_LOST; reconnecting works, by hand and with automatic reconnect, and does not reset the board unexpectedly (DTR/RTS).
6. Another program cannot open the port, and HongTerm never opens it twice.
7. A password typed at the login and `sudo` prompts, also while kernel messages arrive, appears neither in the monitor nor in the log. After a wrong password, a waiting AI command is not used as the next one.
8. A half-typed line still blocks the AI after unplugging and reconnecting.
9. Stop AI interrupts a long AI write; the monitor shows how much was sent.
10. Changing the baud rate of the open port works without closing it.
11. Typing feels immediate, although received data is collected for 5 ms.
12. While you type in a HongTerm dialog, an AI approval request does not take the keyboard (Windows focus behaviour).
13. Repeat the framebuffer debugging task from the SPM article using HongTerm alone.

## 5. Known limits

- Echo colouring can be wrong after Tab completion, history recall or line editing on the device. The monitor is authoritative.
- Password protection depends on recognising the prompt. A secret inside a command line (for example `echo pw | sudo -S`) is recorded.
- Password prompts are recognised by their text. Similar text in ordinary output can hide one human command and make the AI wait until a shell prompt appears.
- The guard for half-typed input cannot see the device. Enter ends the line even if the shell then waits for more (after `\` or an open quote), and closing the tab forgets the line. After a board restart it can block the AI until Enter is pressed.
- If the device needs more than 10 s to reject a password and prints nothing until then, AI input sent after that time can still become the next password.
- A command counts as finished when a prompt-like line appears. A transfer that stalls for 10 s on such a line is reported as completed; the line stays in the output.
- `run_command` cannot separate the echo from the output when a kernel message lands inside the echoed command.
- Stop AI cannot recall data already given to the serial driver (about 50 ms) or to an SSH or Telnet socket.
- Automatic reconnect is off by default: opening a port can reset some boards, and it can take the port from another tool such as a flasher.
- Device output is untrusted text and may try to instruct the AI. Use **Ask** mode on boards that matter.
- PySide6 and AsyncSSH licences need review by a qualified person before distribution.
