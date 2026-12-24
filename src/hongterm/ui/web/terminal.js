"use strict";

(() => {
  const THEME = {
    background: "#000000",
    foreground: "#d8d8d8",
    cursor: "#d8d8d8",
    selectionBackground: "#4a6a8a",
    brightGreen: "#5fd75f", // echo of human input
    brightBlue: "#5fafff", // echo of AI input
    brightBlack: "#8a8a8a", // notices
    brightRed: "#ff6b6b", // errors
  };
  // xterm.js performs these sequences step by step (or allocates that much text), so large counts
  // from the device would block or kill the page. More than fits on the screen has no use.
  const LINE_COUNTS = ["L", "M", "S", "T"];
  const COLUMN_COUNTS = ["@", "P", "X", "I", "Z"];
  const REPEAT_CHARACTER = "b";

  const terminal = new Terminal({ theme: THEME, cursorBlink: true, rightClickSelectsWord: false });
  const fit = new FitAddon.FitAddon();
  const search = new SearchAddon.SearchAddon();
  const container = document.getElementById("terminal");

  terminal.loadAddon(fit);
  terminal.loadAddon(search);
  terminal.open(container);

  function toBase64(bytes) {
    const parts = [];
    for (let i = 0; i < bytes.length; i += 8192) {
      parts.push(String.fromCharCode(...bytes.subarray(i, i + 8192)));
    }
    return btoa(parts.join(""));
  }

  function fromBase64(text) {
    return Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
  }

  function refit() {
    // A hidden page has no size; fitting then would shrink the terminal to nothing.
    if (container.clientWidth > 0 && container.clientHeight > 0) {
      fit.fit();
    }
  }

  function limitCounts() {
    const limit = (final, most) => {
      // Not terminal.parser: its handlers get a copy of the parameters. This one changes them
      // and leaves the work to the built-in handler. Internal to xterm.js, whose version is fixed.
      terminal._core.registerCsiHandler({ final }, ({ params }) => {
        params[0] = Math.min(params[0], most());
        return false;
      });
    };
    LINE_COUNTS.forEach((final) => limit(final, () => terminal.rows));
    COLUMN_COUNTS.forEach((final) => limit(final, () => terminal.cols));
    limit(REPEAT_CHARACTER, () => terminal.rows * terminal.cols);
  }

  // Tells xterm.js answers to device queries from keys: the answer is produced by the built-in
  // handler, which runs directly after ours and before any key event can be processed.
  function watchForReplies() {
    let replying = false;
    const mark = () => {
      replying = true;
      queueMicrotask(() => { replying = false; });
      return false; // not handled here
    };
    const parser = terminal.parser;
    for (const id of [
      { final: "c" }, { prefix: ">", final: "c" }, // device attributes
      { final: "n" }, { prefix: "?", final: "n" }, // status and cursor position
      { intermediates: "$", final: "p" }, { prefix: "?", intermediates: "$", final: "p" }, // modes
    ]) {
      parser.registerCsiHandler(id, mark);
    }
    parser.registerDcsHandler({ intermediates: "$", final: "q" }, mark); // settings
    for (const colour of [4, 10, 11, 12]) {
      parser.registerOscHandler(colour, mark);
    }
    const focusReports = ["\x1b[I", "\x1b[O"];
    return (text) => replying || focusReports.includes(text);
  }

  function connect(bridge) {
    let backspace = "\x7f";
    const commands = {
      clear: () => terminal.clear(),
      focus: () => terminal.focus(),
      selectAll: () => terminal.selectAll(),
      copy: () => bridge.copyText(terminal.getSelection()),
      paste: (text) => terminal.paste(text),
      findNext: (text) => bridge.searched(search.findNext(text)),
      findPrevious: (text) => bridge.searched(search.findPrevious(text)),
      endSearch: () => {
        search.clearDecorations();
        terminal.focus();
      },
    };

    bridge.write.connect((data, size) => {
      terminal.write(fromBase64(data), () => bridge.written(size));
    });
    bridge.command.connect((name, argument) => commands[name](argument));
    bridge.configure.connect((options) => {
      const { backspaceSends, ...rest } = JSON.parse(options);
      backspace = backspaceSends === "BS" ? "\b" : "\x7f";
      Object.assign(terminal.options, rest);
      refit();
    });

    limitCounts();
    const isReply = watchForReplies();
    terminal.onData((text) => {
      const data = toBase64(new TextEncoder().encode(text));
      if (isReply(text)) {
        bridge.reply(data);
      } else {
        bridge.input(data);
      }
    });
    terminal.onBinary((text) => bridge.input(btoa(text))); // legacy mouse reports
    terminal.onResize(({ cols, rows }) => bridge.resized(cols, rows));

    function ownAction(event) {
      if (event.ctrlKey && event.shiftKey && !event.altKey) {
        return { KeyC: commands.copy, KeyV: bridge.requestPaste }[event.code];
      }
      const plain = !event.ctrlKey && !event.altKey && !event.metaKey && !event.isComposing;
      if (event.key === "Backspace" && plain && backspace !== "\x7f") {
        return () => terminal.input(backspace);
      }
      return undefined;
    }

    terminal.attachCustomKeyEventHandler((event) => {
      const action = ownAction(event);
      if (!action) {
        return true;
      }
      event.preventDefault();
      if (event.type === "keydown") {
        action();
      }
      return false;
    });
    // Every other way to paste (Shift+Insert) must also go through the confirmation.
    window.addEventListener("paste", (event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
      bridge.requestPaste();
    }, true);
    window.addEventListener("drop", (event) => event.preventDefault(), true);
    window.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
      bridge.openMenu(terminal.hasSelection());
    }, true);

    new ResizeObserver(refit).observe(container);
    refit();
    bridge.ready(terminal.cols, terminal.rows);
  }

  new QWebChannel(qt.webChannelTransport, (channel) => connect(channel.objects.bridge));
})();
