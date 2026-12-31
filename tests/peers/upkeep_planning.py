"""The planner and the clock of the automatic upkeep, without a Host. The planning cases are upstream 4.2.1's
tests/unit/test_dream_planning_cost.py and the chain case of tests/unit/test_memory_dream.py."""
from itertools import combinations
import math
import random

from planning import clusters, plan
from prompts import SCHEMAS, request
from upkeep import Upkeep, polls


def near(vectors, threshold):
    """What the Host answers with: the cosine of each pair at or above the threshold."""
    unit = {fact: [value / math.hypot(*row) for value in row] for fact, row in vectors.items()}
    found = {fact: {} for fact in vectors}
    for left, right in combinations(sorted(vectors), 2):
        score = sum(a * b for a, b in zip(unit[left], unit[right]))
        if score >= threshold:
            found[left][right] = found[right][left] = score
    return found


def groups(neighbors, changed, maximum=6):
    found, isolated = clusters(neighbors, set(changed), maximum)
    return [tuple(group) for _, group in sorted(found, key=lambda row: (-row[0], row[1]))], isolated


def unchanged_facts_cost_nothing():
    same = near({fact: (1.0, 0.0) for fact in range(1, 5)}, .7)
    assert groups(same, []) == ([], [])
    assert groups(same, [1]) == groups(same, [1, 2, 3, 4]) == ([(1, 2, 3, 4)], [])


def closest_pairs_first():
    rng = random.Random(20261026)
    for case in range(120):
        vectors = {fact: (1.0, 0.0) if case % 5 == 0 else (rng.uniform(-1, 1), rng.uniform(-1, 1))
                   for fact in range(1, rng.randrange(0, 16) + 1)}
        threshold, maximum = (-1.0, 0.0, .8, 1.0)[case % 4], 2 + case % 5
        close = near(vectors, threshold)
        for incremental in (False, True):
            changed = {fact for fact in vectors if not incremental or fact % 3 == 0}
            found, isolated = groups(close, changed, maximum)
            grouped = [fact for group in found for fact in group]
            assert len(grouped) == len(set(grouped))
            for group in found:
                assert 2 <= len(group) <= maximum and changed.intersection(group)
                assert all(right in close[left] for left, right in combinations(group, 2))
            wanted = {(a, b): close[a][b] for a in close for b in close[a] if a < b and changed.intersection((a, b))}
            strengths = [max(wanted[pair] for pair in combinations(group, 2) if pair in wanted) for group in found]
            assert strengths == sorted(strengths, reverse=True)
            assert not wanted or strengths[0] == max(wanted.values())
            assert all(set(pair).intersection(grouped) for pair in wanted)
            assert isolated == sorted(changed - {fact for pair in wanted for fact in pair})


def a_synonym_joins_what_it_repeats():
    new = (1.0, -.6, .3)
    close = near({1: (1.0, 0.0, 0.0), 2: (1.0, .5, 0.0), 3: new}, .7)
    assert groups(close, [3]) == ([(1, 3)], [])
    assert groups(close, [1, 2, 3]) == ([(1, 2)], [])
    # The same words in another partition never meet it.
    pairs = [[a, b, close[a][b]] for a in close for b in close[a] if a < b]
    parts = [dict(facts=[[1, False, None], [2, False, None], [3, True, None]], pairs=pairs),
             dict(facts=[[4, True, None]], pairs=[])]
    assert plan(parts, 6) == ([[1, 3]], [4])


def a_chain_is_split():
    chain = near({1: (1, 0), 2: (1, 1), 3: (0, 1), 4: (-1, 1), 5: (-1, 0)}, .6)
    assert groups(chain, [1, 2, 3, 4, 5], 2) == ([(1, 2), (3, 4)], [])
    assert groups(chain, [5], 2) == ([(4, 5)], [])


def those_never_asked_about_come_first():
    part = dict(facts=[[1, True, "2026-01-01"], [2, True, "2026-01-01"], [3, True, None], [4, True, None]],
                pairs=[[1, 2, .99], [3, 4, .8]])
    assert plan([part], 6)[0] == [[3, 4], [1, 2]]


class Host:
    """The Host's side of the protocol: one night of two items, whose replies can be lost."""
    def __init__(self):
        self.now, self.log, self.bought = 0, [], set()
        self.states, self.refuse, self.lose, self.repair, self.phase = {"a": "open", "b": "open"}, 0, 0, set(), "episodes"
        self.waits, self.asked = False, None

    def call(self, method, params, patience=180):
        name = method.rsplit(".", 1)[1]
        self.log.append(name)
        if name == "complete":
            assert patience > 180 and params["call_id"] not in self.bought | {None}
            if self.refuse:
                self.refuse -= 1
                raise PermissionError
            self.bought.add(params["call_id"])
            if self.lose:
                self.lose -= 1
                raise PermissionError
            return {}
        if name == "open" and params.get("asked"):
            run = self.asked if params["kind"] == "dream" else None
            return dict(run=run, phase=run and "organize", reason=None)
        if name == "open":
            return dict(run="night" if params["kind"] == "dream" and self.phase != "over" else None, phase=None, reason=None)
        if name == "next" and params["run"] == "plan":
            return dict(phase="organize" if self.asked else "planned", item=None)
        if name == "next":
            waiting = [item for item, state in self.states.items() if state == "open"]
            if self.phase == "episodes" and waiting:
                attempt = 2 if waiting[0] in self.repair else 1
                return dict(phase="items", item=dict(id=waiting[0], kind="distill", attempt=attempt, self=False, audience=None,
                    origin=dict(maintenance="x"), route="dream", purpose="distill", call_id=f"{waiting[0]}:{attempt}",
                    timezone="Asia/Shanghai", name="Yuki", persona=""))
            if self.phase == "episodes":
                self.phase = "organize"
            return dict(phase=self.phase, item=None)
        if name == "candidates":
            second = params.get("after") == "first"
            return dict(partitions=[] if second else [dict(key="first", facts=[[1, True, None], [2, True, None], [3, True, None]],
                        pairs=[[1, 2, .9]])], next=None if second else "first", cluster=6)
        if name == "queue" and params["run"] == "plan":
            self.asked = None
            return dict(queued=1)
        if name == "queue":
            assert (params["clusters"], params["reviewed"]) == ([[1, 2]], [3])
            self.phase = "finish"
            return dict(queued=1)
        if name == "settle":
            item = params["item"]
            if params.get("abandon") and not self.waits:
                self.states[item] = "failed"
            elif item + ":2" in self.bought or (item + ":1" in self.bought and item != "b"):
                self.states[item] = "applied"
            elif item + ":1" in self.bought:
                self.repair.add(item)
                return dict(item=item, state="open", reason=None, repair=True)
            return dict(item=item, state=self.states[item], reason=None, repair=False)
        assert name == "finish"
        self.phase = "over"
        return dict(run="night", state="completed", items={})


def drive(host, finished):
    upkeep = Upkeep(host.call, polls({}, 60), lambda: host.now, lambda kind, report: finished.append((kind, report["state"])))
    for _ in range(40):
        upkeep.step()
        host.now += 30


def the_night_is_driven():
    # The first reply is lost on its way, the second item needs its repair: three calls in all.
    host, finished = Host(), []
    host.lose = 1
    drive(host, finished)
    assert finished == [("dream", "completed")] and host.states == dict(a="applied", b="applied")
    assert host.bought == {"a:1", "b:1", "b:2"} and host.log.count("complete") == 3
    # A call that never leaves is tried again later and given up in the end.
    host, finished = Host(), []
    host.refuse = 3
    drive(host, finished)
    assert host.states == dict(a="failed", b="applied") and finished == [("dream", "completed")]
    # Unless the Host says that it only waits: then it stays the next one, and nothing after it is asked.
    host, finished = Host(), []
    host.refuse, host.waits = 100, True
    drive(host, finished)
    assert host.states == dict(a="open", b="open") and not finished and not host.bought


def a_plan_somebody_asked_for_is_taken_up_and_waits():
    host, finished = Host(), []
    host.asked = "plan"
    upkeep = Upkeep(host.call, polls({}, 86400), lambda: host.now, lambda kind, report: finished.append(kind))
    upkeep.due = dict(dream=86400, reflection=86400)
    for _ in range(4):
        upkeep.step(("reflection",))
        host.now += 5
    assert host.log.count("queue") == 1 and not finished and not host.bought and not upkeep.runs


def the_material_stays_with_the_host():
    for kind in SCHEMAS:
        item = dict(id="i", kind=kind, attempt=1, audience="private", origin=dict(maintenance="x"), route="dream",
                    purpose="dream", call_id="i:1", timezone="Asia/Shanghai", name="Yuki", persona="p" * 40000)
        item["self"] = True
        asked = request(item)
        assert asked["text"] == "" and all(len(piece) <= 16000 for piece in asked["context"])
        assert request(dict(item, attempt=2))["text"]


def exercise():
    cases = (unchanged_facts_cost_nothing, closest_pairs_first, a_synonym_joins_what_it_repeats, a_chain_is_split,
             those_never_asked_about_come_first, the_night_is_driven, a_plan_somebody_asked_for_is_taken_up_and_waits, the_material_stays_with_the_host)
    for case in cases:
        case()
    return [case.__name__ for case in cases]
