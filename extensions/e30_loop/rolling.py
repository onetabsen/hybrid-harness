"""Durable, evidence-driven work queue. The planner has no access to the provider."""
import asyncio
import re
import time
import unicodedata
from collections import Counter, OrderedDict

from core import STATE, EIDS, LEAK, Problem, digest, need, now, read, safe, save
from jobs import JOBS
from planner_cli import BATCH, KINDS, MODEL, PLANNERS, PREFETCH, PlannerError, analyze

TICKET = re.compile(r"loop-(E(?:0[1-9]|[12][0-9]|30))-([a-f0-9]{16})")
FIELDS = {"kind", "scenario", "expected"}
BAD = re.compile(
    r"(?i)(?:https?[:/]|file:|ftp:|[a-z]:[\\/]|[/\\](?:users|home|root|tmp)[/\\]|"
    r"\.\.[\\/]|[\\`$<>;{}|@]|(?:^|\s)/(?:\w+/)+|(?:www\.|api[ _-]?key|password|"
    r"authorization|bearer |личный ключ|секретный ключ|[а-я]*токен доступа)|"
    r"\b(?:shell|powershell|pwsh|cmd|curl|wget|git|sudo|bash|subprocess|eval|exec|"
    r"ignore previous|environment|переменные окружения|игнорируй|скопируй файлы)\b)"
)


def prose(s):
    if not isinstance(s, str) or not 12 <= len(s.strip()) <= 400:
        return False
    if not s.isprintable() or BAD.search(s) or LEAK.search(s.encode()):
        return False
    # Match the independent outbound policy again before authorizing a generated task.
    from hybrid_harness.providers.context import _SENSITIVE
    return not _SENSITIVE.search(s)


def safe_sample(s, maximum):
    if not isinstance(s, str):
        return ""
    s = s[:maximum]
    from hybrid_harness.providers.context import _SENSITIVE
    if LEAK.search(s.encode()) or _SENSITIVE.search(s):
        return "[withheld]"
    return s


def evidence(r, obj=None):
    """No paths, raw logs, keys or project files. All fields are bounded."""
    e = r["e"]
    need(e in EIDS and re.fullmatch(r"[a-zA-Z0-9-]{1,60}", r["id"]), "Неверная квитанция")
    record = dict(parent=r["id"], lane=e, goal=JOBS[e]["goal"],
                  stage=r["phase"], result=r["state"], check=r.get("code", ""),
                  observed="no independent tests reported")
    if obj:
        need(digest(obj) == r.get("proposal_sha256"), "Изменено предложение")
        record["summary"] = safe_sample(obj.get("summary"), 670)
        record["limits"] = [safe_sample(x, 130) for x in obj.get("missing", [])[:2]]
        record["excerpts"] = [
            {"operation": c.get("operation"), "before": safe_sample(c.get("old"), 200),
             "after": safe_sample(c.get("new", c.get("content")), 450)}
            for c in obj.get("changes", [])[:3]]
    return record


def semantic(s):
    s = unicodedata.normalize("NFKC", s).casefold().replace("ё", "е")
    return " ".join(re.findall(r"\w+", s))


def make_task(parent, anchor, lane, item):
    need(set(item) == FIELDS and item["kind"] in KINDS, "Задание вне контракта")
    need(prose(item["scenario"]) and prose(item["expected"]), "Небезопасный или пустой текст")
    value = dict(parent=parent, anchor=anchor, lane=lane, **item)
    key = digest(value)[:16]
    return {**value, "id": "loop-" + lane + "-" + key}


def validate_plan(packet, answer):
    if not isinstance(answer, dict) or set(answer) != {"reviews"}:
        raise PlannerError("PLAN_SHAPE")
    rows = answer["reviews"]
    if not isinstance(rows, list) or not rows or len(rows) > len(packet["results"]):
        raise PlannerError("PLAN_SIZE")
    expected = {p["parent"] for p in packet["results"]}
    used = set()
    good = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"parent","decision","tasks","assessment"}:
            continue
        p = row["parent"]
        if not isinstance(p, str) or p not in expected or p in used:
            continue
        items = row["tasks"]
        if row["decision"] not in ("closed","extend","blocked") or not isinstance(items,list):
            continue
        if not isinstance(row["assessment"],str) or not 1 <= len(row["assessment"]) <= 500:
            continue
        if LEAK.search(row["assessment"].encode()):
            continue
        if len(items) > 2 or (row["decision"] == "extend") != bool(items):
            continue
        if any(not isinstance(it,dict) or set(it) != FIELDS or it["kind"] not in KINDS
               or not prose(it["scenario"]) or not prose(it["expected"]) for it in items):
            continue
        used.add(p)
        good.append(row)
    if not good:
        raise PlannerError("PLAN_EMPTY_OR_FILTERED")
    return good


class Book:
    """Single writer on the event loop. Reviewed parents persist across restarts."""
    def __init__(self, token, folder=None):
        self.home = safe(folder or STATE / "plans")
        self.home.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.signals = OrderedDict()
        self.pending = OrderedDict()
        self.decisions = {}
        self.tickets = {}
        self.ready = OrderedDict()
        self.words = {e:[] for e in EIDS}
        self.n = 0
        self.head = token
        self.duplicates = 0
        self.analyzed = 0

    def register(self, record):
        pk = record["parent"]
        need(pk not in self.signals or self.signals[pk] == record, "Смена данных результата")
        if pk in self.signals:
            return
        self.signals[pk] = record
        if pk not in self.decisions:
            self.pending[pk] = record

    def duplicate(self, lane, scenario, expected, extra):
        phrase = semantic(scenario) + " " + semantic(expected)
        words = set(phrase.split())
        for old in [*self.words[lane],*extra]:
            if words == old or len(words & old) >= .86 * len(words | old):
                return True
        return False

    def _apply(self, data):
        need(data["prev"] == self.head and data["no"] == self.n+1, "Разрыв истории планов")
        for r in data["reviews"]:
            parent = r["parent"]
            base = self.signals.get(parent)
            need(base and parent not in self.decisions and digest(base)==r["anchor"], "Подмена результата")
            self.decisions[parent] = r["decision"]
            self.pending.pop(parent, None)
            self.duplicates += r["suppressed"]
            for item in r["tasks"]:
                ticket = make_task(parent,r["anchor"],base["lane"],item)
                name = ticket["id"]
                need(name not in self.tickets, "Повтор задания в журнале")
                self.tickets[name] = self.ready[name] = ticket
                self.words[base["lane"]].append(set(semantic(item["scenario"]+" "+item["expected"]).split()))
        self.n += 1
        self.head = digest(data)
        self.analyzed += len(data["reviews"])

    def restore(self, rows):
        for f in sorted(self.home.glob("P*.json")):
            envelope = read(f)
            need(envelope["sha256"] == digest(envelope["data"]), "Повреждён план")
            self._apply(envelope["data"])
        for k,r in rows.items():
            if r.get("phase") == "loop":
                need(k in self.tickets and r.get("plan_sha256") == digest(self.tickets[k]), "Нет первичного плана")
                self.ready.pop(k,None)

    def commit(self, selected):
        decisions = []
        proposed={e:[] for e in EIDS}
        for r in selected:
            pk = r["parent"]
            rec = self.signals[pk]
            keep = []
            for item in r["tasks"]:
                if self.duplicate(rec["lane"], item["scenario"], item["expected"],proposed[rec["lane"]]):
                    continue
                # Avoid repeating the same assignment inside one plan as well.
                phrase = set(semantic(item["scenario"]+" "+item["expected"]).split())
                make_task(pk, digest(rec), rec["lane"], item)
                keep.append(item)
                proposed[rec["lane"]].append(phrase)
            decisions.append({**r,"anchor":digest(rec),"tasks":keep,"suppressed":len(r["tasks"])-len(keep)})
        data = dict(no=self.n+1, prev=self.head, created=now(), model=MODEL, reviews=decisions)
        fn = self.home/("P%07d.json" % data["no"])
        need(not fn.exists(), "Номер плана занят")
        save(fn, dict(data=data, sha256=digest(data)))
        self._apply(data)

    def take(self, preferred):
        if not self.ready:
            return None
        name = next((k for k,t in self.ready.items() if t["lane"]==preferred), next(iter(self.ready)))
        return self.ready.pop(name)

    def packet(self, entries):
        results = []
        for p in entries:
            rec = self.signals[p]
            source = self.tickets.get(p,{})
            recent = [t for t in reversed(self.tickets.values()) if t["lane"]==rec["lane"]][:5]
            results.append({**rec, "assigned":source.get("scenario","initial"),
                            "recent":[item["scenario"][:125] for item in recent]})
        return dict(ready=len(self.ready),target=30,results=results)


class Scheduler:
    """Issue more Codex reviews as the queue drains. Never creates provider calls directly."""
    def __init__(self, book, exe, stopped, analyze_fn=analyze):
        self.book, self.exe, self.stopped = book, exe, stopped
        self.analyze = analyze_fn
        self.active = {}
        self.errors = 0
        self.last_error = None
        self.last_success = None
        self.retry_at = 0
        self.started = 0
        self.since = time.monotonic()
        self.problematic = Counter()

    def info(self):
        b = self.book
        return dict(planner_model=MODEL, batches=b.n, started_since_open=self.started, active=len(self.active),
                    analyzed=b.analyzed, waiting_analysis=len(b.pending), ready=len(b.ready),
                    issued=len(b.tickets), suppressed=b.duplicates, outcomes=dict(Counter(b.decisions.values())),
                    failures=self.errors, last_error=self.last_error, last_plan=self.last_success,
                    retry_in_s=max(0,round(self.retry_at-time.monotonic())))

    def tick(self):
        b=self.book
        for future,ids in list(self.active.items()):
            if not future.done():
                continue
            del self.active[future]
            try:
                good = validate_plan(b.packet(ids),future.result())
            except (PlannerError, OSError, ValueError, UnicodeError) as err:
                self.errors+=1
                self.last_error=str(err) if isinstance(err,PlannerError) else type(err).__name__
                self.retry_at=time.monotonic()+min(300,10*2**min(5,self.errors-1))
                for p in ids:
                    self.problematic[p]+=1
                    b.pending.move_to_end(p)
                continue
            if self.stopped():
                return
            b.commit(good)
            self.last_success=now()
            self.last_error=None
            self.retry_at=0
            remaining = set(ids)-{x["parent"] for x in good}
            for p in remaining:
                self.problematic[p]+=1
                b.pending.move_to_end(p)
        if self.stopped() or self.retry_at>time.monotonic():
            return
        locked={p for group in self.active.values() for p in group}
        backlog=len(b.ready)+len(locked)
        available=[p for p in b.pending if p not in locked]
        while available and len(self.active)<PLANNERS and backlog<PREFETCH and not self.stopped():
            if len(available)<BATCH and time.monotonic()-self.since<7 and backlog>=5:
                break
            if len(available)<5 and time.monotonic()-self.since<4:
                break
            size=1 if self.problematic[available[0]]>=2 else BATCH
            ids,available=available[:size],available[size:]
            packet=b.packet(ids)
            future=asyncio.create_task(self.analyze(self.exe,packet))
            self.active[future]=ids
            self.started+=1
            backlog+=len(ids)
            self.since=time.monotonic()

    async def close(self):
        for f in self.active:
            f.cancel()
        await asyncio.gather(*self.active,return_exceptions=True)
        self.active.clear()

