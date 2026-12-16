import { useState } from "react";

const terminals = [
  {
    name: "macOS · Terminal.app",
    click: "Enable View → Allow Mouse Reporting in Terminal.",
    copy: "For native selection, turn off Allow Mouse Reporting, select text and press ⌘C. Turn it back on for clicks.",
  },
  {
    name: "macOS · iTerm2",
    click: "Check mouse reporting in Profiles → Terminal. For context menus, enable right-click reporting in Settings → Pointer.",
    copy: "Hold Option while dragging, then press ⌘C. For automatic OSC 52 copy, check clipboard permission in iTerm2.",
  },
  {
    name: "Linux · Desktop terminal",
    click: "Enable mouse reporting if your terminal offers it. Try an unmodified click outside any nested tmux session.",
    copy: "Many Linux terminals use Shift-drag for selection and Ctrl+Shift+C for Copy. Check your terminal’s shortcuts.",
  },
  {
    name: "Windows Terminal · Native or WSL",
    click: "Use Windows Terminal 1.24.10621 or newer for native Windows. Release Shift before clicking.",
    copy: "Try Shift-drag and use Windows Terminal’s Copy action. In WSL, run Railmux and your agent inside the distro.",
  },
  {
    name: "VS Code / Cursor · Integrated terminal",
    click: "If the editor keeps right-clicks, try terminal.integrated.rightClickBehavior set to copyPaste, then nothing.",
    copy: "In VS Code use Alt-drag on Linux or Windows. On Mac enable terminal.integrated.macOptionClickForcesSelection and use Option-drag. Check your editor’s keybindings for Copy.",
  },
  {
    name: "Other terminal",
    click: "Check whether your terminal forwards mouse events to applications. Right-click forwarding can be a separate setting.",
    copy: "Use your terminal’s native selection override and Copy action. Check its settings for the selection modifier.",
  },
];

export default function TerminalGuide() {
  const [terminal, setTerminal] = useState(terminals[0]);
  const [mode, setMode] = useState("ssh");
  return (
    <section id="terminal-setup" className="terminal-guide" aria-labelledby="terminal-heading">
      <h3 id="terminal-heading">Try a click and a copy.</h3>
      <p>Choose the terminal in front of you, even when the agent runs on another machine.</p>
      <div className="guide-choices">
        <label>Local terminal
          <select value={terminal.name} onChange={event => setTerminal(terminals[event.target.selectedIndex])}>
            {terminals.map(item => <option key={item.name}>{item.name}</option>)}
          </select>
        </label>
        <label>How you start Railmux
          <select value={mode} onChange={event => setMode(event.target.value)}>
            <option value="ssh">railmux ssh · any client</option>
            <option value="direct">railmux · macOS, Linux or WSL</option>
            <option value="windows">railmux · native Windows</option>
            <option value="plain">ssh first, then railmux · Unix host</option>
          </select>
        </label>
      </div>
      <ol aria-live="polite">
        <li><strong>01 / Click Help in the sidebar</strong>
          Press Esc to close it. If nothing opens, press <kbd>?</kbd> in the sidebar. {terminal.click}
        </li>
        <li><strong>02 / Drag over a few words</strong>
          {mode === "ssh" || mode === "windows"
            ? "Drag inside one visible agent pane without modifiers. Railmux copies locally on release."
            : "Automatic drag-to-copy depends on your terminal allowing OSC 52 clipboard writes."}
          {" "}Paste into an empty editor to check.
        </li>
        <li><strong>03 / If the clipboard stays empty</strong>
          {terminal.copy}
          {mode === "ssh" && <> To give selection back to your terminal, reconnect with <code>railmux ssh HOST --no-mouse</code>. This disables Railmux clicks.</>}
          {mode === "plain" && <> For local drag-to-copy, start <code>railmux ssh HOST</code> on your own machine.</>}
        </li>
      </ol>
      <p>Keyboard only? Use <kbd>Tab</kbd> and <kbd>↑ ↓</kbd> in the sidebar, <kbd>Space</kbd> to preview and <kbd>Enter</kbd> to open. Press <kbd>Ctrl-B</kbd> then <kbd>Tab</kbd> to switch focus.</p>
    </section>
  );
}
