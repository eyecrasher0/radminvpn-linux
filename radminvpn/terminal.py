import curses
from dataclasses import dataclass
from datetime import datetime
import locale
import queue
import threading
import unicodedata

from .console import WATCH_SECONDS, Failure, chat_request, invoke, printable

HELP = (
    ("Up / Down", "Select a network or a member"),
    ("Enter", "Open the chat"),
    ("o", "Connect or disconnect"),
    ("j", "Join a private network"),
    ("g", "Find and join a gaming network"),
    ("c", "Create a network"),
    ("l", "Leave the network"),
    ("d", "Delete your network"),
    ("e", "Enable or disable the network"),
    ("p", "Ping the member"),
    ("a", "Grant or revoke administrator rights"),
    ("k", "Remove the member"),
    ("n", "Change your name"),
    ("q", "Close this window, the VPN stays connected"),
)


@dataclass(frozen=True)
class Row:
    network: dict
    peer: dict | None = None


def cells(text):
    return sum(
        0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text
    )


def fit(text, width):
    result, used = [], 0
    for char in printable(text):
        size = cells(char)
        if used + size > width:
            break
        result.append(char)
        used += size
    return "".join(result) + " " * (width - used)


def tail(text, width):
    while cells(text) > width:
        text = text[1:]
    return text


def wrap(text, width):
    line, used, lines = [], 0, []
    for word in printable(text).split(" "):
        size = cells(word)
        if used and used + 1 + size > width:
            lines.append(" ".join(line))
            line, used = [], 0
        while size > width:
            piece = fit(word, width).rstrip()
            lines.append(piece)
            word = word[len(piece):]
            size = cells(word)
        used += size + bool(line)
        line.append(word)
    lines.append(" ".join(line))
    return lines


class Terminal:
    def __init__(self, screen, directory):
        self.screen = screen
        self.directory = directory
        self.events = queue.Queue()
        self.status = {"state": "offline", "name": None, "ip": None, "networks": [], "message": None}
        self.conversations = []
        self.rows = []
        self.selected = 0
        self.message = "Press ? for help"
        self.busy = False
        self.conversation = None
        self.title = ""
        self.entries = []
        self.draft = ""
        self.scroll = 0
        self.closed = threading.Event()

    def run(self):
        curses.curs_set(0)
        curses.use_default_colors()
        for number, color in enumerate((curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_BLUE), 1):
            curses.init_pair(number, color, -1)
        self.screen.timeout(120)
        self.screen.keypad(True)
        threading.Thread(target=self.poll_status, daemon=True).start()
        threading.Thread(target=self.poll_chat, daemon=True).start()
        try:
            while True:
                self.drain()
                self.draw()
                try:
                    key = self.screen.get_wch()
                except curses.error:
                    continue
                if not (self.chat_key(key) if self.conversation else self.main_key(key)):
                    return
        finally:
            self.closed.set()

    def poll_status(self):
        while not self.closed.is_set():
            try:
                self.events.put(("status", invoke(self.directory, "status")))
            except (Failure, OSError, ValueError) as error:
                self.events.put(("message", str(error)))
            self.closed.wait(1.5)

    def poll_chat(self):
        session = revision = None
        while not self.closed.is_set():
            try:
                update = chat_request(
                    self.directory, "chat-watch", session=session, revision=revision,
                    wait=0 if session is None else WATCH_SECONDS,
                )
            except (Failure, OSError, ValueError):
                session = revision = None
                self.events.put(("conversations", []))
                self.closed.wait(1.5)
                continue
            session, revision = update["session"], update["revision"]
            self.events.put(("conversations", update["conversations"]))
            if self.conversation:
                self.load_history(self.conversation)

    def load_history(self, conversation):
        try:
            history = chat_request(self.directory, "chat-history", id=conversation)
            self.events.put(("history", (conversation, history["entries"])))
            if history["unread_through"] is not None and conversation == self.conversation:
                chat_request(self.directory, "chat-read", id=conversation, through=history["unread_through"])
        except (Failure, OSError, ValueError) as error:
            self.events.put(("message", str(error)))

    def drain(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                return
            if kind == "status":
                current = self.rows[self.selected] if self.selected < len(self.rows) else None
                self.status = value
                self.rows = [
                    row for network in value["networks"]
                    for row in (Row(network), *(Row(network, peer) for peer in network["peers"]))
                ]
                self.selected = next(
                    (index for index, row in enumerate(self.rows) if current and self.same(row, current)),
                    min(self.selected, max(0, len(self.rows) - 1)),
                )
            elif kind == "conversations":
                self.conversations = value
            elif kind == "history" and value[0] == self.conversation:
                self.entries = value[1]
            elif kind == "opened":
                self.conversation, self.title = value
                self.entries, self.draft, self.scroll = [], "", 0
                threading.Thread(target=self.load_history, args=(value[0],), daemon=True).start()
            elif kind == "message":
                self.message = value
            elif kind == "done":
                self.busy = False
                self.message = value

    @staticmethod
    def same(left, right):
        return left.network["name"] == right.network["name"] and (
            left.peer and left.peer["ip"]) == (right.peer and right.peer["ip"])

    def task(self, progress, action, success=""):
        if self.busy:
            return
        self.busy = True
        self.message = progress

        def work():
            try:
                result = action()
                self.events.put(("done", result if isinstance(result, str) else success))
                self.events.put(("status", invoke(self.directory, "status")))
            except (Failure, OSError, ValueError) as error:
                self.events.put(("done", str(error)))

        threading.Thread(target=work, daemon=True).start()

    def put(self, y, x, text, width, style=0):
        height, columns = self.screen.getmaxyx()
        if 0 <= y < height and x < columns and width > 0:
            try:
                self.screen.addstr(y, x, fit(text, min(width, columns - x)), style)
            except curses.error:
                pass

    def draw(self):
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        online = self.status["state"] == "online"
        self.put(0, 0, " Radmin VPN", width, curses.color_pair(1) | curses.A_BOLD | curses.A_REVERSE)
        state = self.status["state"].capitalize()
        details = "  ".join(filter(None, (self.status["name"], self.status["ip"])))
        self.put(1, 1, "●" if online else "○", 1, curses.color_pair(2 if online else 3))
        self.put(1, 3, f"{state}  {details}", width - 4, curses.A_BOLD)
        if self.conversation:
            self.draw_chat(height, width)
        else:
            self.draw_networks(height, width)
        self.screen.refresh()

    def unread(self, row):
        for entry in self.conversations:
            if row.peer is None and entry["kind"] == "group" and entry["name"] == row.network["name"]:
                return entry["unread"]
            if row.peer is not None and entry["kind"] == "private" and entry["address"] == row.peer["ip"]:
                return entry["unread"]
        return 0

    def draw_networks(self, height, width):
        space = max(1, height - 5)
        first = max(0, min(self.selected - space // 2, len(self.rows) - space))
        for line, row in enumerate(self.rows[first:first + space]):
            style = curses.A_REVERSE if first + line == self.selected else 0
            unread = f"  ✉ {count}" if (count := self.unread(row)) else ""
            if row.peer is None:
                notes = row.network["role"] + ("" if row.network["enabled"] else ", disabled")
                self.put(3 + line, 1, f"▾ {row.network['name']}  [{notes}]{unread}", width - 2, style | curses.A_BOLD)
            else:
                peer = row.peer
                name = max(12, min(32, width - 44))
                connection = peer["transport"] or ("Online" if peer["online"] else "Offline")
                role = f"  {peer['role']}" if peer["role"] != "member" else ""
                self.put(3 + line, 1, f"    {fit(peer['name'], name)} {peer['ip']:<15}  {connection}{role}{unread}",
                         width - 2, style)
                self.put(3 + line, 3, "●" if peer["online"] else "○", 1,
                         style | curses.color_pair(2 if peer["online"] else 0))
        if not self.rows:
            text = "No networks. Press j to join or c to create one." if self.status["state"] == "online" else (
                "Connecting…" if self.status["state"] == "connecting" else "Press o to connect.")
            self.put(4, 3, text, width - 4)
        self.put(height - 2, 1, self.message, width - 2, curses.color_pair(1))
        self.put(height - 1, 0, " Enter Chat  o On/Off  j Join  g Gaming  c Create  l Leave  ? Help  q Quit", width - 1,
                 curses.A_REVERSE)

    def draw_chat(self, height, width):
        self.put(2, 1, self.title, width - 2, curses.color_pair(1) | curses.A_BOLD)
        lines, day = [], None
        for entry in self.entries:
            moment = datetime.fromtimestamp(entry["time"])
            if moment.date() != day:
                day = moment.date()
                lines.append((f"── {day:%Y-%m-%d} ──", curses.A_DIM))
            if entry["kind"] != "message":
                event = "created the chat" if entry["kind"] == "started" else "joined"
                lines.append((f"* {printable(entry['author'])} {event}", curses.A_DIM))
                continue
            state = {"sent": " ✓", "delivered": " ✓✓", "read": " ✓✓ read"}.get(entry.get("state"), "")
            color = curses.color_pair(1 if entry["outgoing"] else 4)
            lines.append((f"{printable(entry['author'])}  {moment:%H:%M}{state}", color | curses.A_BOLD))
            lines.extend((f"  {part}", 0) for part in wrap(entry["text"], max(8, width - 6)))
        space = max(1, height - 7)
        self.scroll = max(0, min(self.scroll, len(lines) - space))
        end = len(lines) - self.scroll
        for line, (text, style) in enumerate(lines[max(0, end - space):end]):
            self.put(4 + line, 1, text, width - 2, style)
        self.put(height - 3, 1, self.message, width - 2, curses.color_pair(1))
        self.put(height - 2, 1, f"> {tail(self.draft, max(1, width - 6))}▏", width - 2, curses.A_BOLD)
        self.put(height - 1, 0, " Enter Send  PgUp/PgDn Scroll  Esc Back", width - 1, curses.A_REVERSE)

    def chat_key(self, key):
        if key == "\x1b":
            self.conversation, self.message = None, ""
        elif key == curses.KEY_PPAGE:
            self.scroll += 5
        elif key == curses.KEY_NPAGE:
            self.scroll -= 5
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.draft = self.draft[:-1]
        elif key in ("\n", "\r", curses.KEY_ENTER):
            text, conversation = self.draft, self.conversation
            if text.strip() and not self.busy:
                self.draft = ""
                self.scroll = 0

                def send():
                    try:
                        chat_request(self.directory, "chat-send", id=conversation, text=text)
                    except (Failure, OSError, ValueError):
                        if self.conversation == conversation and not self.draft:
                            self.draft = text
                        raise
                    self.load_history(conversation)

                self.task("Sending…", send)
        elif isinstance(key, str) and key.isprintable():
            self.draft += key
        return True

    def main_key(self, key):
        row = self.rows[self.selected] if self.selected < len(self.rows) else None
        if key == "q":
            return False
        if key == curses.KEY_UP:
            self.selected = max(0, self.selected - 1)
        elif key == curses.KEY_DOWN:
            self.selected = min(max(0, len(self.rows) - 1), self.selected + 1)
        elif key == "?":
            self.show_help()
        elif key == "o":
            self.toggle_connection()
        elif key == "n":
            if name := self.ask("Your name: ", self.status["name"] or ""):
                self.task("Saving…", lambda: invoke(self.directory, "rename", name=name), "Name changed")
        elif key == "j":
            if (name := self.ask("Network name: ")) and (password := self.ask("Password: ", hidden=True)):
                self.task("Joining…", lambda: invoke(self.directory, "join", name=name, password=password), "Joined")
        elif key == "c":
            if (name := self.ask("New network name: ")) and (password := self.ask("Password: ", hidden=True)):
                if password != self.ask("Repeat password: ", hidden=True):
                    self.message = "The passwords do not match"
                else:
                    self.task("Creating…", lambda: invoke(self.directory, "create", name=name, password=password), "Created")
        elif key == "g":
            if (query := self.ask("Gaming network: ")) is not None:
                self.choose_gaming(query)
        elif row is None:
            pass
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.open_chat(row)
        elif key == "l" and self.confirm(f"Leave {row.network['name']}?"):
            self.network_action("leave", row, "Left the network")
        elif key == "d" and self.confirm(f"Delete {row.network['name']} for everyone?"):
            self.network_action("delete", row, "Deleted the network")
        elif key == "e":
            self.network_action("disable" if row.network["enabled"] else "enable", row, "Saved")
        elif row.peer is None:
            pass
        elif key == "p":
            self.task("Pinging…", lambda: invoke(self.directory, "ping", ip=row.peer["ip"])["reply"])
        elif key == "a":
            command = "revoke-admin" if row.peer["role"] == "admin" else "grant-admin"
            if self.confirm(f"{'Revoke' if command == 'revoke-admin' else 'Grant'} administrator rights?"):
                self.member_action(command, row)
        elif key == "k" and self.confirm(f"Remove {row.peer['name']} from the network?"):
            self.member_action("kick", row)
        return True

    def network_action(self, command, row, success):
        self.task("Working…", lambda: invoke(self.directory, command, name=row.network["name"]), success)

    def member_action(self, command, row):
        self.task(
            "Working…",
            lambda: invoke(self.directory, command, name=row.network["name"], target=row.peer["ip"]), "Saved",
        )

    def toggle_connection(self):
        if self.busy:
            return
        if self.status["state"] in ("online", "connecting"):
            self.task("Disconnecting…", lambda: invoke(self.directory, "disconnect"), "Disconnected")
            return
        curses.def_prog_mode()
        curses.endwin()
        try:
            from .console import connect_service

            self.status = connect_service(self.directory)
            self.message = "Connected"
        except (Failure, OSError, ValueError, KeyboardInterrupt) as error:
            self.message = str(error) or "Cancelled"
        finally:
            curses.reset_prog_mode()
            self.screen.clear()

    def open_chat(self, row):
        def work():
            if row.peer is None:
                found = [
                    entry["id"] for entry in self.conversations
                    if entry["kind"] == "group" and entry["name"] == row.network["name"]
                ]
                if not found:
                    raise Failure("The conversation is not available yet")
                self.events.put(("opened", (found[0], row.network["name"])))
            else:
                opened = chat_request(self.directory, "chat-open", ip=row.peer["ip"])
                self.events.put(("opened", (opened["id"], row.peer["name"])))

        self.task("Opening the chat…", work)

    def choose_gaming(self, query):
        self.message = "Searching…"
        self.draw()
        try:
            networks = invoke(self.directory, "search", query=query, cursor=0)["networks"]
        except (Failure, OSError, ValueError) as error:
            self.message = str(error)
            return
        self.message = ""
        if not networks:
            self.message = "No networks found"
            return
        choice = 0
        while True:
            height, width = self.screen.getmaxyx()
            self.screen.erase()
            self.put(0, 0, " Gaming networks", width, curses.color_pair(1) | curses.A_BOLD | curses.A_REVERSE)
            space = max(1, height - 3)
            first = max(0, min(choice - space // 2, len(networks) - space))
            for line, network in enumerate(networks[first:first + space]):
                style = curses.A_REVERSE if first + line == choice else 0
                self.put(2 + line, 1, f"{network['members']:>5}  {network['name']}", width - 2, style)
            self.put(height - 1, 0, " Enter Join  Esc Back", width - 1, curses.A_REVERSE)
            key = self.wait_key()
            if key in ("\x1b", "q"):
                return
            if key == curses.KEY_UP:
                choice = max(0, choice - 1)
            elif key == curses.KEY_DOWN:
                choice = min(len(networks) - 1, choice + 1)
            elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
                step = space if key == curses.KEY_NPAGE else -space
                choice = max(0, min(len(networks) - 1, choice + step))
            elif key in ("\n", "\r", curses.KEY_ENTER):
                name = networks[choice]["name"]
                self.task("Joining…", lambda: invoke(self.directory, "join", name=name, public=True), "Joined")
                return

    def wait_key(self):
        while True:
            try:
                return self.screen.get_wch()
            except curses.error:
                continue

    def ask(self, prompt, value="", *, hidden=False):
        while True:
            height, width = self.screen.getmaxyx()
            shown = "•" * len(value) if hidden else value
            room = max(1, width - cells(prompt) - 4)
            self.put(height - 2, 1, f"{prompt}{tail(shown, room)}▏", width - 2, curses.A_BOLD)
            key = self.wait_key()
            if key == "\x1b":
                self.message = ""
                return None
            if key in ("\n", "\r", curses.KEY_ENTER):
                return value
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                value = value[:-1]
            elif isinstance(key, str) and key.isprintable():
                value += key

    def confirm(self, question):
        height, width = self.screen.getmaxyx()
        self.put(height - 2, 1, f"{question} [y/N]", width - 2, curses.color_pair(3) | curses.A_BOLD)
        return self.wait_key() in ("y", "Y")

    def show_help(self):
        height, width = self.screen.getmaxyx()
        self.screen.erase()
        self.put(0, 0, " Keys", width, curses.color_pair(1) | curses.A_BOLD | curses.A_REVERSE)
        for line, (key, text) in enumerate(HELP):
            self.put(2 + line, 2, f"{key:<12} {text}", width - 3)
        self.put(height - 1, 0, " Press any key", width - 1, curses.A_REVERSE)
        self.wait_key()


def run(directory):
    locale.setlocale(locale.LC_ALL, "")
    try:
        curses.wrapper(lambda screen: Terminal(screen, directory).run())
    except KeyboardInterrupt:
        pass
