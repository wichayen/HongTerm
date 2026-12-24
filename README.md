# HongTerm

A desktop terminal for UART, SSH and Telnet that you and an AI agent use **in the same session**. HongTerm owns the port; you type in the window, and the AI connects through a built-in MCP server. A monitor pane records who sent what.

- Echo of your input is green, echo of AI input is blue.
- AI access per session: read-only, ask or automatic, with a **Stop AI** button for all sessions.
- A lost serial port can be reopened automatically when it is back (Setup > Settings, off by default).
- A simulated Linux board lets you try everything without hardware.

Status: version 0.1, not yet tested on a real UART. See [PLAN.md](PLAN.md) for the plan and hardware checklist, and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design.

## Install the application and MCP server with uv tool

One installation gives you both commands:

| Command | Purpose |
|---|---|
| `hongterm` | The application. It must be running for the AI to use it |
| `hongterm-mcp` | The MCP server that your AI client starts (stdio). It passes calls on to the application |

**1. Prerequisites:** Windows 10/11, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. uv downloads a suitable Python when needed.

**2. Install:**

```powershell
uv tool install git+https://github.com/wichayen/HongTerm
```

If the commands are not found afterwards, run `uv tool update-shell`, then open a new terminal and restart the AI client.

**3. Start the application** and leave it open. The first start creates the access token that `hongterm-mcp` uses.

```powershell
hongterm --demo   # with the simulated board; leave out --demo for normal use
```

**4. Register the MCP server** in your AI client. For Claude Code:

```powershell
claude mcp add --scope user hongterm -- hongterm-mcp
claude mcp get hongterm   # should show "Connected"
```

For other clients, see [Connect an AI client](#connect-an-ai-client).

**5. Try it:** open a new session in the AI client and ask *"Use hongterm to list the open sessions, then run `uname -a`"*. Click **Allow** in HongTerm when it asks.

### Update or remove

Close HongTerm and the AI client first, because Windows cannot replace running programs.

```powershell
uv tool upgrade hongterm              # update
uv tool uninstall hongterm            # remove
claude mcp remove hongterm -s user    # remove the entry from Claude Code
```

### Development

From a copy of this repository, `uv tool install --editable .` installs commands that follow your changes. To run the tests, use a virtual environment (Python 3.12 or newer):

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"   # "dev" adds the test tools
```

## Run

```powershell
hongterm          # normal start; use File > New connection...
hongterm --demo   # also opens the simulated board
```

On the demo board, try `help`, `ls -l`, `dmesg`, `flood 5000` or `sudo whoami`. The simulated account is `petalinux` with password `petalinux`.

Settings, SSH host keys, logs and the program's own log are in `%APPDATA%\HongTerm`. Set `HONGTERM_HOME` to use another folder. Saved SSH passwords and the MCP token are kept in Windows Credential Manager, never in a file.

## Connect an AI client

Install HongTerm with uv tool and start it once, as described above. Then register the command `hongterm-mcp`. It reads the token from Windows Credential Manager, so there is nothing to copy.

Claude Code:

```powershell
claude mcp add --scope user hongterm -- hongterm-mcp
```

OpenCode, in `opencode.json`:

```json
{
  "mcp": {
    "hongterm": { "type": "local", "command": ["hongterm-mcp"], "enabled": true }
  }
}
```

Most other clients:

```json
{
  "mcpServers": {
    "hongterm": { "command": "hongterm-mcp" }
  }
}
```

If HongTerm is closed, the tools answer `NOT_RUNNING`. They work again as soon as it is started. Any program running under your Windows account can use this command, so keep the `ASK` mode on systems that matter.

- If you use `HONGTERM_HOME`, set it for `hongterm-mcp` too, for example `claude mcp add --scope user hongterm -e HONGTERM_HOME=<folder> -- hongterm-mcp`.
- On a PC shared with other Windows accounts, a program of another account could take HongTerm's port while HongTerm is closed and receive the token. If in doubt, use **Rotate token...** in the MCP server panel.

### Over HTTP, without the command

The server listens on `http://127.0.0.1:8765/mcp` while HongTerm runs, and every request needs the token.

1. Open the **MCP server** panel (View menu) and click **Copy token**.
2. Put the token into an environment variable of the shell that starts the AI client:

   ```powershell
   $env:HONGTERM_MCP_TOKEN = Get-Clipboard   # this shell only; do not write the token into a file
   ```

3. Click **Copy configuration** and paste it into the client's MCP configuration, for example `.mcp.json` for Claude Code:

   ```json
   {
     "mcpServers": {
       "hongterm": {
         "type": "http",
         "url": "http://127.0.0.1:8765/mcp",
         "headers": { "Authorization": "Bearer ${HONGTERM_MCP_TOKEN}" }
       }
     }
   }
   ```

The client must expand environment variables. If the token may have leaked, use **Rotate token...**.

The main tools are `list_sessions`, `run_command` (sends, waits and returns the output), `send_command`, `read_terminal` and `wait_for_text`.

## AI permissions

| Mode | Reading | Sending |
|---|---|---|
| `READ_ONLY` | Yes | No |
| `ASK` (default) | Yes | After you click **Allow**; the bar shows the exact bytes |
| `AUTO` | Yes | Without asking |

- Opening or closing a connection needs your approval in every mode.
- The AI waits while you have unfinished input on the line, then gets `HUMAN_BUSY`. Only Enter or Ctrl-C ends the input. If the line is really empty, click the notice in the status bar.
- The unfinished input is remembered when a serial or Telnet connection is reopened, because the device still has it.
- After you enter a password, the AI waits until the device has answered, for up to 10 seconds.
- **Stop AI** (Ctrl+Shift+S) ends waiting AI calls and blocks new input until you resume. A long write to a serial port is interrupted. A command that was already sent keeps running on the device; press Ctrl-C to end it.
- The AI can start a log, but can stop only a log it started itself.

## Limits

- Real serial hardware has not been tested: baud rate, flow control, BREAK, USB unplugging and driver behaviour.
- Echo colours are best effort after Tab completion, history recall or line editing. The monitor is the exact record.
- Input at a recognised password prompt is not recorded. Rarely, this also hides an ordinary command, for example after output that looks like such a prompt. A password inside a command line, or typed at an unusual prompt, **is** recorded and visible to the AI.
- `run_command` recognises the end of a command by the returning prompt. For unusual prompts, use `expect` or `capture_exit_code`.
- Device output is untrusted and may try to instruct the AI. Use `ASK` on systems that matter.
- Telnet is not encrypted.
- Have the licences of the dependencies (notably PySide6 and AsyncSSH) reviewed by a qualified person before distributing HongTerm.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest -q                              # everything
.venv\Scripts\python.exe -m pytest -q tests\test_end_to_end.py     # complete chain without the GUI
```

The tests need no hardware, open no COM port, use only 127.0.0.1 and do not touch the credential store. For machines without a display, set `QT_QPA_PLATFORM=offscreen`.
