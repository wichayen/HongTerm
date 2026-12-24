"""Simulated PetaLinux serial console, used by the demo connection and by tests."""

from __future__ import annotations

import asyncio
import posixpath
import re
import time
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

_HOST = "pynq-z2"
_USER = "petalinux"
_PASSWORD = "petalinux"  # public demo account of a simulated device, not a secret
_HOME = "/home/petalinux"
_BOOT_SECONDS = 754.0  # the board pretends to have been running for a while
_MAX_FLOOD = 1_000_000
_FLOOD_BATCH = 50
_MAX_HISTORY = 100

_KERNEL = "5.15.36-xilinx-v2022.2"
_KERNEL_BUILD = "#1 SMP PREEMPT Mon Oct 3 07:50:07 UTC 2022"

_FILES = {
    "/etc/hostname": f"{_HOST}\n",
    "/etc/os-release": (
        "ID=petalinux\n"
        'NAME="PetaLinux"\n'
        'VERSION="2022.2_release_S10071807 (honister)"\n'
        "VERSION_ID=2022.2\n"
        'PRETTY_NAME="PetaLinux 2022.2_release_S10071807 (honister)"\n'
    ),
    "/home/petalinux/README.txt": (
        "This is the HongTerm demo board. Nothing here is real hardware.\n"
        "Type 'help' to list the available commands.\n"
    ),
    "/home/petalinux/fb_test.py": (
        "import mmap\n\nFB_BASE = 0x1E000000\nWIDTH, HEIGHT = 1280, 720\n"
    ),
    "/proc/cmdline": "console=ttyPS0,115200 earlycon root=/dev/mmcblk0p2 rw rootwait\n",
    "/proc/cpuinfo": (
        "processor\t: 0\n"
        "model name\t: ARMv7 Processor rev 0 (v7l)\n"
        "BogoMIPS\t: 650.00\n"
        "Features\t: half thumb fastmult vfp edsp neon vfpv3 tls vfpd32\n\n"
        "processor\t: 1\n"
        "model name\t: ARMv7 Processor rev 0 (v7l)\n"
        "BogoMIPS\t: 650.00\n"
        "Features\t: half thumb fastmult vfp edsp neon vfpv3 tls vfpd32\n\n"
        "Hardware\t: Xilinx Zynq Platform\n"
    ),
    "/proc/interrupts": (
        "           CPU0       CPU1       \n"
        " 24:          0          0 GIC-0  27 Edge      gt\n"
        " 25:      75512      69034 GIC-0  29 Edge      twd\n"
        " 34:       1873          0 GIC-0  82 Level     xuartps\n"
        " 38:       9145          0 GIC-0  56 Level     mmc0\n"
        " 42:        211          0 GIC-0  54 Level     eth0\n"
        " 46:          0          0 GIC-0  61 Level     axi_vdma_0\n"
        "IPI0:          0          0  CPU wakeup interrupts\n"
        "IPI2:       2817       3390  Rescheduling interrupts\n"
        "Err:          0\n"
    ),
    "/proc/version": f"Linux version {_KERNEL} (oe-user@oe-host) {_KERNEL_BUILD}\n",
    "/usr/bin/python3": "",
}
_EXECUTABLES = {"/usr/bin/python3"}

_BOOT_LOG = (
    (0.0, "Booting Linux on physical CPU 0x0"),
    (0.0, f"Linux version {_KERNEL} (oe-user@oe-host) {_KERNEL_BUILD}"),
    (0.0, "CPU: ARMv7 Processor [413fc090] revision 0 (ARMv7), cr=18c5387d"),
    (0.0, "OF: fdt: Machine model: TUL PYNQ-Z2"),
    (0.004212, "Console: colour dummy device 80x30"),
    (0.812904, "e0000000.serial: ttyPS0 at MMIO 0xe0000000 (irq = 34) is a xuartps"),
    (1.350118, "macb e000b000.ethernet eth0: Cadence GEM rev 0x00020118 (00:05:6b:00:00:02)"),
    (1.702455, "mmc0: new high speed SDHC card at address aaaa"),
    (2.418830, "EXT4-fs (mmcblk0p2): mounted filesystem with ordered data mode"),
    (7.905271, "macb e000b000.ethernet eth0: link up (1000/Full)"),
)


class _Interrupted(Exception):
    """Ctrl-C was typed while editing a line."""


class _EndOfInput(Exception):
    """Ctrl-D was typed on an empty line."""


class _SyntaxError(Exception):
    pass


class _Logout(Exception):
    pass


class FakeBoard:
    """Transport-independent simulated Linux shell. Must be created on a running event loop."""

    def __init__(self, output: Callable[[bytes], None], *, require_login: bool = False) -> None:
        self._output = output
        self._require_login = require_login
        self._input: deque[int] = deque()
        self._input_ready = asyncio.Event()
        self._history: list[str] = []
        self._kernel_log = list(_BOOT_LOG)
        self._started = time.monotonic()
        self._cwd = _HOME
        self._user = _USER
        self._status = 0
        self._closed = False
        self._foreground: asyncio.Task[int] | None = None
        self._background: set[asyncio.Task[None]] = set()
        self._commands: dict[str, Callable[[list[str]], Awaitable[int]]] = {
            name.removeprefix("_cmd_"): getattr(self, name)
            for name in dir(self)
            if name.startswith("_cmd_")
        }
        self._main = asyncio.create_task(self._run())

    def feed(self, data: bytes) -> None:
        if self._closed:
            return
        if self._foreground is not None and 0x03 in data:
            data = data[data.rindex(0x03) + 1 :]  # like a tty, Ctrl-C discards pending input
            self._input.clear()
            self._foreground.cancel()
        self._input.extend(data)
        self._input_ready.set()

    async def aclose(self) -> None:
        self._closed = True
        tasks: list[asyncio.Task[Any]] = [self._main, *self._background]
        if self._foreground is not None:
            tasks.append(self._foreground)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- output ------------------------------------------------------------------------

    def _send(self, data: bytes) -> None:
        if not self._closed:
            self._output(data)

    def _print(self, text: str) -> None:
        self._send(text.replace("\n", "\r\n").encode())

    # -- main loop ---------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            if self._require_login:
                await self._login()
            try:
                while True:
                    await self._prompt_once()
            except _Logout:
                self._cwd, self._status = _HOME, 0

    async def _login(self) -> None:
        while True:
            self._print(f"\nPetaLinux 2022.2_release_S10071807 {_HOST} ttyPS0\n\n")
            try:
                name = await self._read_line(f"{_HOST} login: ")
                password = await self._read_line("Password: ", echo=False)
            except (_Interrupted, _EndOfInput):
                self._print("\n")
                continue
            if (name.strip(), password) == (_USER, _PASSWORD):
                return
            self._print("\nLogin incorrect\n")

    async def _prompt_once(self) -> None:
        directory = "~" if self._cwd == _HOME else self._cwd
        try:
            line = await self._read_line(f"{_USER}@{_HOST}:{directory}$ ", history=True)
        except _Interrupted:
            self._print("^C\n")
            self._status = 130
            return
        except _EndOfInput:
            self._print("logout\n")
            raise _Logout from None
        if line.strip():
            self._history = [*self._history, line][-_MAX_HISTORY:]
            await self._run_line(line)

    async def _run_line(self, line: str) -> None:
        if 0x03 in self._input:  # typed ahead together with the command
            while self._input.popleft() != 0x03:
                pass
            self._print("^C\n")
            self._status = 130
            return
        self._foreground = asyncio.create_task(self._execute(line))
        try:
            await asyncio.wait({self._foreground})
            if self._foreground.cancelled():
                self._print("^C\n")
                self._status = 130
            else:
                self._foreground.result()
        finally:
            self._foreground.cancel()
            self._foreground = None

    # -- line editing ------------------------------------------------------------------

    async def _next_byte(self) -> int:
        while not self._input:
            self._input_ready.clear()
            await self._input_ready.wait()
        return self._input.popleft()

    async def _read_line(self, prompt: str, *, echo: bool = True, history: bool = False) -> str:
        editor = _LineEditor(self._send if echo else lambda data: None)
        recall = [*self._history, ""] if history else [""]
        position = len(recall) - 1
        self._print(prompt)
        while True:
            byte = await self._next_byte()
            if byte in (0x0D, 0x0A):
                self._send(b"\r\n")
                return editor.text
            if byte == 0x03:
                raise _Interrupted
            if byte == 0x04 and not editor.text:
                raise _EndOfInput
            if byte in (0x7F, 0x08):
                editor.erase_last()
            elif byte == 0x15:
                editor.replace("")
            elif byte == 0x0C and echo:
                self._print(f"\x1b[H\x1b[2J{prompt}{editor.text}")
            elif byte == 0x1B:
                step = {"A": -1, "B": 1}.get(await self._read_escape(), 0)
                if step and 0 <= position + step < len(recall):
                    recall[position] = editor.text
                    position += step
                    editor.replace(recall[position])
            elif byte >= 0x20:
                editor.insert(byte)

    async def _read_escape(self) -> str:
        """Consume an escape sequence and return its final character."""
        introducer = await self._next_byte()
        if introducer == ord("O"):
            return chr(await self._next_byte())
        if introducer == ord("["):
            while not 0x40 <= (byte := await self._next_byte()) <= 0x7E:
                pass
            return chr(byte)
        return ""

    # -- shell -------------------------------------------------------------------------

    async def _execute(self, line: str) -> int:
        try:
            commands = _split_commands(line)
        except _SyntaxError as exc:
            self._print(f"-sh: {exc}\n")
            self._status = 2
            return self._status
        for operator, text in commands:
            if (operator == "&&" and self._status) or (operator == "||" and not self._status):
                continue
            if words := _expand(text, self._variable):
                self._status = await self._dispatch(words)
        return self._status

    def _variable(self, name: str) -> str:
        values = {"?": str(self._status), "USER": self._user, "HOME": _HOME, "PWD": self._cwd}
        return values.get(name, "")

    async def _dispatch(self, words: list[str]) -> int:
        command = self._commands.get(words[0])
        if command is None:
            self._print(f"-sh: {words[0]}: command not found\n")
            return 127
        return await command(words[1:])

    def _start_background(self, job: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(job)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _uptime(self) -> float:
        return _BOOT_SECONDS + time.monotonic() - self._started

    def _resolve(self, path: str) -> str:
        if path == "~" or path.startswith("~/"):
            path = _HOME + path[1:]
        return posixpath.normpath(posixpath.join(self._cwd, path))

    # -- commands: _cmd_<name>(args) -> exit code ----------------------------------------

    async def _cmd_help(self, args: list[str]) -> int:
        self._print("Simulated commands:\n  " + " ".join(sorted(self._commands)) + "\n")
        self._print("  flood N            print N lines\n")
        self._print("  printk [SEC] TEXT  kernel message after SEC seconds (default 0.05)\n")
        return 0

    async def _cmd_true(self, args: list[str]) -> int:
        return 0

    async def _cmd_false(self, args: list[str]) -> int:
        return 1

    async def _cmd_exit(self, args: list[str]) -> int:
        self._print("logout\n")
        raise _Logout

    async def _cmd_echo(self, args: list[str]) -> int:
        newline = args[:1] != ["-n"]
        self._print(" ".join(args if newline else args[1:]) + ("\n" if newline else ""))
        return 0

    async def _cmd_whoami(self, args: list[str]) -> int:
        self._print(f"{self._user}\n")
        return 0

    async def _cmd_hostname(self, args: list[str]) -> int:
        self._print(f"{_HOST}\n")
        return 0

    async def _cmd_pwd(self, args: list[str]) -> int:
        self._print(f"{self._cwd}\n")
        return 0

    async def _cmd_clear(self, args: list[str]) -> int:
        self._print("\x1b[H\x1b[2J\x1b[3J")
        return 0

    async def _cmd_uname(self, args: list[str]) -> int:
        fields = {
            "s": "Linux",
            "n": _HOST,
            "r": _KERNEL,
            "v": _KERNEL_BUILD,
            "m": "armv7l",
            "o": "GNU/Linux",
        }
        flags = "".join(arg.removeprefix("-") for arg in args) or "s"
        if unknown := set(flags) - set(fields) - {"a"}:
            self._print(f"uname: invalid option -- '{min(unknown)}'\n")
            return 1
        self._print(" ".join(v for k, v in fields.items() if k in flags or "a" in flags) + "\n")
        return 0

    async def _cmd_python3(self, args: list[str]) -> int:
        if args in (["--version"], ["-V"]):
            self._print("Python 3.9.9\n")
            return 0
        self._print("python3: only --version is available on the simulated board\n")
        return 1

    async def _cmd_uptime(self, args: list[str]) -> int:
        minutes = int(self._uptime() // 60)
        clock = time.strftime("%H:%M:%S")
        self._print(f" {clock} up {minutes} min,  1 user,  load average: 0.08, 0.03, 0.01\n")
        return 0

    async def _cmd_dmesg(self, args: list[str]) -> int:
        for seconds, message in self._kernel_log:
            self._print(f"[{seconds:12.6f}] {message}\n")
        return 0

    async def _cmd_cd(self, args: list[str]) -> int:
        path = self._resolve(args[0] if args else "~")
        if path not in _DIRECTORIES:
            reason = "Not a directory" if path in _FILES else "No such file or directory"
            self._print(f"-sh: cd: {args[0]}: {reason}\n")
            return 1
        self._cwd = path
        return 0

    async def _cmd_ls(self, args: list[str]) -> int:
        path = next((arg for arg in args if not arg.startswith("-")), ".")
        long_format = any(arg.startswith("-") and "l" in arg for arg in args)
        target = self._resolve(path)
        if target in _FILES:
            self._print(f"{path}\n")
            return 0
        if target not in _DIRECTORIES:
            self._print(f"ls: cannot access '{path}': No such file or directory\n")
            return 2
        entries = [(name, posixpath.join(target, name)) for name in sorted(_DIRECTORIES[target])]
        if long_format:
            for name, full in entries:
                self._print(f"{_long_entry(full)} {_coloured(name, full)}\n")
        elif entries:
            self._print("  ".join(_coloured(name, full) for name, full in entries) + "\n")
        return 0

    async def _cmd_cat(self, args: list[str]) -> int:
        status = 0
        for arg in args:
            path = self._resolve(arg)
            if path in _FILES:
                self._print(_FILES[path])
                continue
            reason = "Is a directory" if path in _DIRECTORIES else "No such file or directory"
            self._print(f"cat: {arg}: {reason}\n")
            status = 1
        return status

    async def _cmd_sleep(self, args: list[str]) -> int:
        seconds = _number(args[0]) if len(args) == 1 else None
        if seconds is None:
            self._print("sleep: invalid time interval\n")
            return 1
        await asyncio.sleep(seconds)
        return 0

    async def _cmd_flood(self, args: list[str]) -> int:
        if len(args) != 1 or not (args[0].isascii() and args[0].isdigit()):
            self._print("usage: flood N\n")
            return 2
        count = min(int(args[0][:9]), _MAX_FLOOD)
        for start in range(1, count + 1, _FLOOD_BATCH):
            end = min(start + _FLOOD_BATCH, count + 1)
            self._print("".join(f"flood line {n} of {count}\n" for n in range(start, end)))
            await asyncio.sleep(0)
        return 0

    async def _cmd_printk(self, args: list[str]) -> int:
        delay = _number(args[0]) if args else None
        words = args if delay is None else args[1:]
        message = " ".join(words) or "xilinx-vdma 43000000.dma: Channel halted, errors 10"
        self._start_background(self._kernel_message(0.05 if delay is None else delay, message))
        return 0

    async def _kernel_message(self, delay: float, message: str) -> None:
        await asyncio.sleep(delay)
        now = self._uptime()
        self._kernel_log.append((now, message))
        # Like the real console driver, print at the cursor without redrawing the prompt.
        self._print(f"[{now:12.6f}] {message}\n")

    async def _cmd_sudo(self, args: list[str]) -> int:
        if not args:
            self._print("usage: sudo command\n")
            return 1
        for attempt in range(3):
            if attempt:
                self._print("Sorry, try again.\n")
            try:
                password = await self._read_line(f"[sudo] password for {_USER}: ", echo=False)
            except _EndOfInput:
                self._print("\nsudo: no password was provided\n")
                return 1
            if password == _PASSWORD:
                return await self._run_as_root(args)
        self._print("sudo: 3 incorrect password attempts\n")
        return 1

    async def _run_as_root(self, args: list[str]) -> int:
        previous, self._user = self._user, "root"
        try:
            return await self._dispatch(args)
        finally:
            self._user = previous


class _LineEditor:
    """One input line with cursor always at the end, as raw UTF-8 bytes."""

    def __init__(self, echo: Callable[[bytes], None]) -> None:
        self._echo = echo
        self._line = bytearray()

    @property
    def text(self) -> str:
        return self._line.decode(errors="replace")

    def insert(self, byte: int) -> None:
        self._line.append(byte)
        self._echo(bytes((byte,)))

    def erase_last(self) -> None:
        if text := self.text:
            self._echo(b"\b \b" * _width(text[-1]))
            self._line = bytearray(text[:-1].encode())

    def replace(self, text: str) -> None:
        self._echo(b"\b \b" * sum(map(_width, self.text)) + text.encode())
        self._line = bytearray(text.encode())


def _width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _number(text: str) -> float | None:
    return float(text) if re.fullmatch(r"\d{1,6}(\.\d{1,6})?", text, re.ASCII) else None


def _directory_tree() -> dict[str, set[str]]:
    tree: dict[str, set[str]] = {"/": set()}
    for path in _FILES:
        while path != "/":
            parent, name = posixpath.split(path)
            tree.setdefault(parent, set()).add(name)
            path = parent
    return tree


_DIRECTORIES = _directory_tree()


def _coloured(name: str, path: str) -> str:
    if path in _DIRECTORIES:
        return f"\x1b[1;34m{name}\x1b[0m"
    return f"\x1b[1;32m{name}\x1b[0m" if path in _EXECUTABLES else name


def _long_entry(path: str) -> str:
    owner = _USER if path.startswith(_HOME) else "root"
    if path in _DIRECTORIES:
        mode, size = "drwxr-xr-x", 4096
    else:
        mode = "-rwxr-xr-x" if path in _EXECUTABLES else "-rw-r--r--"
        size = len(_FILES[path])
    return f"{mode} 1 {owner:<9} {owner:<9} {size:>5} Oct  3 07:50"


# A word piece is one of: escaped character, single quotes, double quotes, plain text.
_PIECE = re.compile(r"""\\(.)|'([^']*)'|"((?:\\.|[^"\\])*)"|([^\s'"\\;&|<>`()#]+|\#)""")
_VARIABLE = re.compile(r"\$(?:(\?|[A-Za-z_]\w*)|\{(\?|[A-Za-z_]\w*)\})")
_OPERATORS = ("&&", "||", ";")


def _split_commands(line: str) -> list[tuple[str, str]]:
    """Split into (preceding operator, command text), leaving quotes in place."""
    commands: list[tuple[str, str]] = []
    operator, start, index = ";", 0, 0
    while index < len(line):
        if line[index] == "#" and (index == 0 or line[index - 1].isspace()):
            line = line[:index]
            break
        found = next((op for op in _OPERATORS if line.startswith(op, index)), None)
        if found:
            commands.append((operator, line[start:index]))
            operator = found
            index += len(found)
            start = index
        elif line[index].isspace():
            index += 1
        elif piece := _PIECE.match(line, index):
            index = piece.end()
        elif line[index] in "'\"\\":
            raise _SyntaxError("syntax error: unterminated quoted string")
        else:
            raise _SyntaxError(f"'{line[index]}' is not supported by the simulated shell")
    commands.append((operator, line[start:]))
    return commands


def _expand(text: str, variable: Callable[[str], str]) -> list[str]:
    """Split into words, remove quotes and substitute variables."""

    def substitute(part: str) -> str:
        return _VARIABLE.sub(lambda match: variable(match[1] or match[2]), part)

    words: list[str] = []
    end_of_previous = -1
    for piece in _PIECE.finditer(text):
        escaped, single, double, plain = piece.groups()
        if escaped is not None:
            value = escaped
        elif single is not None:
            value = single
        elif double is not None:
            value = re.sub(r'\\(["\\$`])', r"\1", substitute(double))
        else:
            value = substitute(plain)
        if piece.start() == end_of_previous:
            words[-1] += value
        else:
            words.append(value)
        end_of_previous = piece.end()
    return words


async def serve_fake_board(
    host: str = "127.0.0.1", port: int = 0, *, require_login: bool = False
) -> asyncio.Server:
    """Raw TCP console, one board per client. Unauthenticated, therefore loopback only."""
    if host != "127.0.0.1":
        raise ValueError("the fake board only listens on 127.0.0.1")

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        board = FakeBoard(writer.write, require_login=require_login)
        try:
            while data := await reader.read(4096):
                board.feed(data)
        except ConnectionError:
            pass  # the client went away
        finally:
            await board.aclose()
            writer.close()

    return await asyncio.start_server(handle, host, port)
