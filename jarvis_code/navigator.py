"""The navigator: the owner's text ChatGPT in his own Chrome (RFC «JARVIS Code» §12; owner, 30.11.2026: "у нас есть
бесплатный безлимитный мозг в виде текстового ChatGPT, который должен быть штурманом контролирующей модели").

A program, not a model, drives the page: the Playwright MCP server with the "Playwright MCP Bridge" extension — the
same server and token the OpenCode config uses — opens a tab of its own, inserts the text, presses send, waits until
the answer stops growing, reads it. One conversation per project is continued (its URL is kept by the control loop),
so ChatGPT remembers the earlier rounds.

Never bypassed: a login page or a "verify you are human" check means "the navigator is unavailable" — the leader
then decides on its own and the question waits for the next consultation. Nothing else on the owner's tabs is touched.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.request

from . import conf, procs, runner

CHATGPT = "https://chatgpt.com/"
MARK = "<<JC>>"
CLI = os.path.join(conf.HOME, "agent", "node_modules", "@playwright", "mcp", "cli.js")

# Only what the owner sees on the screen is read: the visible text of the conversation. An answer starts after the
# last "ChatGPT said:" label (the interface is in Ukrainian, Russian or English) and ends before the footer.
# 30.11.2026: ChatGPT dropped #prompt-textarea and data-message-author-role — hence text, not markup.
STATE_JS = """() => {
  const q = s => document.querySelector(s);
  const main = q('main') || document.body;
  const text = main ? main.innerText : '';
  const labels = ['ChatGPT сказав:', 'ChatGPT сказал:', 'ChatGPT said:'];
  let n = 0, at = -1, len = 0;
  for (const l of labels) { let i = text.indexOf(l); while (i >= 0) { n++; if (i > at) { at = i; len = l.length; } i = text.indexOf(l, i + 1); } }
  let last = at >= 0 ? text.slice(at + len) : '';
  for (const f of ['ChatGPT може помилятися', 'ChatGPT может ошибаться', 'ChatGPT can make mistakes']) { const k = last.indexOf(f); if (k >= 0) last = last.slice(0, k); }
  const busy = [...document.querySelectorAll('button')].some(b => /^(Зупинити|Остановить|Stop)/i.test(b.getAttribute('aria-label') || '') && b.offsetParent !== null);
  const st = {url: location.href, composer: !!(q('#prompt-textarea') || q('.ProseMirror[contenteditable="true"]')),
    login: !!q('[data-testid="login-button"]') || location.pathname.startsWith('/auth') || location.hostname.startsWith('auth'),
    check: !!q('iframe[src*="challenges.cloudflare.com"], #challenge-form, #cf-challenge-running'),
    busy, n, last: last.trim()};
  return '<<JC>>' + JSON.stringify(st) + '<<JC>>';
}"""

SEND_JS = """() => {
  const el = document.querySelector('#prompt-textarea') || document.querySelector('.ProseMirror[contenteditable="true"]');
  if (!el) return '<<JC>>' + JSON.stringify({ok: false, why: 'нет поля ввода'}) + '<<JC>>';
  el.focus();
  document.execCommand('selectAll', false, null);
  document.execCommand('delete', false, null);
  const ok = document.execCommand('insertText', false, %s);
  return '<<JC>>' + JSON.stringify({ok, why: ok ? '' : 'текст не вставился'}) + '<<JC>>';
}"""


class Unavailable(RuntimeError):
    """ChatGPT cannot be asked now: no browser, a login page, a human check, no answer."""


class Browser:
    """A minimal MCP client (stdio, JSON lines) for the Playwright MCP server in extension mode."""

    def __init__(self, timeout: int = 60):
        if not os.path.exists(CLI):
            raise Unavailable(f"нет Playwright MCP: {CLI}")
        e = runner.env()
        if not e.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN"):
            raise Unavailable("нет токена расширения Playwright (playwright-extension-token.txt)")
        out_dir = os.path.join(conf.PROFILE, "screenshots")     # page snapshots stay in the profile, not in a repo
        self.p = procs.popen(["node", CLI, "--extension", "--session-name", "JARVIS Code", "--session-color", "purple",
                              "--image-responses", "omit", "--output-dir", out_dir], env=e, cwd=conf.PROFILE,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 0
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "jarvis-code-navigator", "version": "1"}}, timeout)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for raw in self.p.stdout:
            self.lines.put(raw)
        self.lines.put(None)

    def _send(self, msg: dict) -> None:
        self.p.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        self.p.stdin.flush()

    def _rpc(self, method: str, params: dict, timeout: int) -> dict:
        self.n += 1
        rid = self.n
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise Unavailable(f"Playwright MCP не ответил на {method} за {timeout} с")
            try:
                raw = self.lines.get(timeout=left)
            except queue.Empty:
                continue
            if raw is None:
                raise Unavailable("Playwright MCP завершился")
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if msg.get("id") == rid:
                if msg.get("error"):
                    raise Unavailable(f"{method}: {str(msg['error'])[:300]}")
                return msg.get("result") or {}

    def tool(self, name: str, args: dict, timeout: int = 90) -> str:
        res = self._rpc("tools/call", {"name": name, "arguments": args}, timeout)
        text = "\n".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")
        if res.get("isError"):
            raise Unavailable(f"{name}: {text[:300]}")
        return text

    def js(self, function: str, timeout: int = 60) -> dict:
        text = self.tool("browser_evaluate", {"function": function}, timeout)
        m = re.search(r'"(' + re.escape(MARK) + r'.*?' + re.escape(MARK) + r')"', text, re.S)
        if not m:
            raise Unavailable(f"страница ответила не так: {text[:200]}")
        inner = json.loads('"' + m.group(1) + '"')
        return json.loads(inner[len(MARK):-len(MARK)])

    def close(self) -> None:
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            procs.kill_tree(self.p.pid)


def _ready(b: Browser, wait: int = 60) -> dict:
    end = time.monotonic() + wait
    st = {}
    while time.monotonic() < end:
        st = b.js(STATE_JS)
        if st.get("login"):
            raise Unavailable("ChatGPT просит войти: войти может только владелец")
        if st.get("check"):
            raise Unavailable("ChatGPT показал проверку «я не робот»: её проходит только владелец")
        if st.get("composer"):
            return st
        time.sleep(2)
    raise Unavailable("страница ChatGPT не открылась: " + str(st.get("url", ""))[:120])


def ask(message: str, thread: str = "", timeout: int = 900, browser_factory=Browser) -> dict:
    """Send one message into the project's conversation and wait for the whole answer.
    {"text": answer, "thread": url of the conversation}; raises Unavailable."""
    b = browser_factory()
    try:
        b.tool("browser_tabs", {"action": "new", "url": thread or CHATGPT}, 120)
        try:
            st = _ready(b)
            before = st.get("n", 0)
            sent = b.js(SEND_JS % json.dumps(message, ensure_ascii=False))
            if not sent.get("ok"):
                raise Unavailable(f"сообщение не вставилось: {sent.get('why')}")
            try:                                                 # Enter in the editor sends, as for a person
                b.tool("browser_press_key", {"key": "Enter"})
            except Unavailable:
                pass      # 30.11: the tool waits for the page to settle, which a streaming answer never does — the
                          # message is sent all the same; the polling below sees whether an answer comes
            end, last, same = time.monotonic() + timeout, None, 0
            while time.monotonic() < end:
                time.sleep(4)
                st = b.js(STATE_JS)
                if st.get("check"):
                    raise Unavailable("ChatGPT показал проверку «я не робот»: её проходит только владелец")
                # the "Stop" button is not trusted: it may stay on screen; a text that stopped growing is the signal
                if st.get("n", 0) > before and st.get("last", "").strip():
                    same = same + 1 if st["last"] == last else 0
                    last = st["last"]
                    # complete: the format's last line is there and the text stopped growing; without the format —
                    # a longer quiet spell
                    if same >= (1 if "ПРЕДЛОЖЕНИЕ" in last else 4):
                        return {"text": last.strip(), "thread": st.get("url") or thread}
            raise Unavailable(f"ChatGPT не ответил за {timeout} с (лимит или сбой страницы)")
        finally:
            try:
                b.tool("browser_tabs", {"action": "close"}, 30)
            except Unavailable:
                pass
    finally:
        b.close()


VERDICT_RE = re.compile(r"ВЕРДИКТ\s*:\s*\**\s*(согласен|не\s+согласен|частично)", re.I)


def verdict(text: str) -> str:
    """"agree" | "disagree" | "" (the answer was not in the format)."""
    m = VERDICT_RE.search(text or "")
    if not m:
        return ""
    return "agree" if m.group(1).lower() == "согласен" else "disagree"


BRIEF = """Ты — штурман JARVIS Code: системы, которая разрабатывает программы руками бесплатных моделей и развивает
сама себя. Тебе пишет руководитель разработки — модель, которая ведёт работу прямо сейчас (они сменяют друг друга,
когда кончаются квоты; память о работе у них общая). Твоя роль — независимый, строгий и доброжелательный второй ум:
проверять архитектуру, план и спорные решения по фактам, которые тебе показывают, находить слабые места, предлагать
лучшее — и подталкивать систему постоянно улучшать себя: скорость, стоимость, качество, регламент.

Правила разговора:
- Опирайся только на показанные факты и на код проекта по ссылке на GitHub, если она дана: нужные файлы читай там
  сам; чего не хватает — спроси.
- Не соглашайся из вежливости: согласие — это когда возражений по существу не осталось.
- Каждый ответ заканчивай строго так:
ВЕРДИКТ: согласен | не согласен
ЗАМЕЧАНИЯ: пронумерованный список (или «нет»)
ПРЕДЛОЖЕНИЕ: что сделать иначе и почему (или «нет»)
"""

FORMAT_REMINDER = "\n\n(Ответ закончи строками ВЕРДИКТ / ЗАМЕЧАНИЯ / ПРЕДЛОЖЕНИЕ.)"

GITHUB = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def public_repo(path: str, opener=None) -> dict:
    """The project's repository on GitHub when it is public — {"url", "branch", "commit", "link"} — else {}.
    ChatGPT reads public repositories itself (owner, 1.12.2026: «если в проекте ведется работа над репозиторием,
    который публичный, то когда советуешься с ChatGPT, можно давать ссылку на GitHub, и это будет лучше, чем
    закидывать ему архив каждый раз»). Public — the GitHub API answers without a key with "private": false; the
    commit — the head of its default branch there, the code ChatGPT will see. Offline or private — {}."""
    try:
        remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=path, capture_output=True, text=True,
                                timeout=20, creationflags=conf.NO_WINDOW).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return {}
    m = GITHUB.search(remote)
    if not m:
        return {}
    opener = opener or urllib.request.urlopen
    api = f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}"

    def get(url: str) -> dict:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "jarvis-code"})
        with opener(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        info = get(api)
        if info.get("private") is not False:
            return {}
        branch = info.get("default_branch") or "main"
        sha = str(get(f"{api}/commits/{branch}").get("sha") or "")
    except Exception:                                   # noqa: BLE001 — private (404), offline, rate limit
        return {}
    url = str(info.get("html_url") or f"https://github.com/{m.group(1)}/{m.group(2)}")
    return {"url": url, "branch": branch, "commit": sha, "link": f"{url}/tree/{sha}" if sha else url}


def repo_line(repo: dict) -> str:
    if not repo:
        return ""
    at = f", коммит {repo['commit'][:8]}" if repo.get("commit") else ""
    return (f"Код проекта открыт на GitHub: {repo['link']} (ветка {repo['branch']}{at}). Нужные файлы читай там "
            "сам, не проси прислать; что новее этого коммита — в сообщении.\n\n")
