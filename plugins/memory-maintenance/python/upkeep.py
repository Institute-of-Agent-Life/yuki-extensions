"""The upkeep a normal install does by itself: self-reflection, and the night's Dream.

The Host decides what is due, keeps the material and applies the replies. This side keeps the clock, plans the
groups and asks for one model call at a time. It writes no memory to disk, so a restart asks the Host where it was.
"""
import math

from planning import plan
from prompts import request

KINDS = ("dream", "reflection")
# How often a call that never left the Host is tried before its item is given up for the night.
TRIES = 3
# How soon a run somebody asked for in chat is taken up, in seconds.
ASKED = 5
# A model may write for minutes, and the Host may go on to a fallback.
PATIENCE = 1800


def polls(env, dream):
    """How often each kind looks whether something is due, in seconds."""
    reflection = float(env.get("MEMORY_SELF_REFLECTION_POLL_SECONDS") or 60)
    if not math.isfinite(reflection) or reflection <= 0:
        raise ValueError("invalid reflection poll")
    return dict(dream=dream, reflection=reflection)


class Upkeep:
    def __init__(self, call, polls, clock, finished=lambda kind, report: None):
        self.call, self.polls, self.clock, self.finished = call, polls, clock, finished
        self.runs, self.tries = {}, {}
        self.due, self.asked = dict.fromkeys(KINDS, 0), 0

    def host(self, method, **params):
        return self.call("maintenance.upkeep." + method, params)

    def step(self, kinds=KINDS):
        """At most one model call for each kind, so that operator jobs and erasure requests come in between."""
        asked = self.clock() >= self.asked
        if asked:
            self.asked = self.clock() + ASKED
        for kind in KINDS:
            # An operator's own night schedule takes the clock's nights, not what a person asks for.
            late = kind in kinds and self.clock() >= self.due[kind]
            if kind not in self.runs and not late and not asked:
                continue
            try:
                more = self.advance(kind, late)
            except PermissionError:
                more = False
            if not more:
                self.runs.pop(kind, None)
                if late:
                    self.due[kind] = self.clock() + self.polls[kind]

    def advance(self, kind, late):
        """Whether the run goes on at once."""
        if kind not in self.runs:
            run = self.host("open", kind=kind, **({} if late else dict(asked=True)))["run"]
            if run is None:
                return False
            self.runs[kind] = run
        run = self.runs[kind]
        found = self.host("next", run=run)
        if found["item"] is not None:
            return self.ask(found["item"])
        if found["phase"] == "organize":
            self.organize(run)
            return True
        if found["phase"] != "finish":
            return False  # A plan that waits for somebody to start it.
        self.finished(kind, self.host("finish", run=run))
        self.tries.clear()
        return False

    def organize(self, run):
        partitions, after = [], {}
        while True:
            page = self.host("candidates", run=run, **after)
            partitions += page["partitions"]
            if page["next"] is None:
                break
            after = dict(after=page["next"])
        groups, reviewed = plan(partitions, page["cluster"])
        self.host("queue", run=run, clusters=groups[:4096], reviewed=reviewed[:50000])

    def ask(self, item):
        """Make the item's call and have the Host read its reply. The Host looks a call up before it buys one, so
        asking again after a crash or a lost answer costs nothing."""
        try:
            self.call("llm.complete", request(item), PATIENCE)
        except PermissionError:
            pass
        settled = self.host("settle", item=item["id"])
        if settled["state"] != "open" or settled["repair"]:
            self.tries.pop(item["id"], None)
            return True
        # Nothing was sent: people are talking, the day's limit is reached, or there is no credential.
        self.tries[item["id"]] = self.tries.get(item["id"], 0) + 1
        if self.tries[item["id"]] < TRIES:
            return False
        self.tries.pop(item["id"])
        # The Host keeps what only waits: a reflection while people talk or the day is spent, a request still out.
        return self.host("settle", item=item["id"], abandon=True)["state"] != "open"
