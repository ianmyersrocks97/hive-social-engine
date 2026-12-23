import random
from datetime import datetime, timedelta, timezone

from hive_pulse import collect, tune

CFG = {"version": 1, "weights": {"hook": .4, "pacing": .2, "energy": .15, "marker": .15, "motion": .1}, "tag_bias": {}}


def clips(n, drives):
    rnd = random.Random(1)
    out = []
    for i in range(n):
        f = {k: rnd.random() for k in CFG["weights"]}
        out.append({"clip_id": str(i), "features": f, "tags": ["pacing:fast"] if f[drives] > .5 else ["pacing:slow"], "outcome": f[drives]})
    return out


def test_weight_moves_towards_what_works_and_is_bounded():
    new = tune.retune(clips(40, "motion"), CFG)
    assert new["weights"]["motion"] > CFG["weights"]["motion"]
    assert abs(sum(new["weights"].values()) - 1) < .001
    assert all(v / CFG["weights"][f] < 1.35 for f, v in new["weights"].items())
    assert new["tag_bias"]["pacing:fast"] > 0 > new["tag_bias"]["pacing:slow"]
    for _ in range(100):      # never runs away
        new = tune.retune(clips(40, "motion"), new)
    assert min(new["weights"].values()) > .01 and max(abs(b) for b in new["tag_bias"].values()) <= .1


def test_too_little_evidence_changes_nothing():
    assert tune.retune(clips(9, "motion"), CFG) == CFG


def test_outcomes_ignore_missing_metrics_and_platform_scale():
    row = lambda c, p, v: {"clip_id": c, "platform": p, "horizon": "24h", "views": v, "hold_3s_rate": None, "likes": None, "shares": None, "comments": None}
    o = tune.outcomes([row("a", "yt", 10), row("b", "yt", 20), row("c", "yt", 30), row("d", "tt", 1000), row("e", "tt", 2000), row("f", "tt", 9000), row("g", "yt", None)])
    assert o["c"] == o["f"] == 1 and o["a"] == o["d"] == 0 and "g" not in o


class Con:
    def __init__(self, rows): self.rows, self.ran = rows, []
    def execute(self, q, a=None): self.ran.append((q, a)); return self
    def fetchall(self): return self.rows


def test_due_windows_and_null_metrics():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    post = {"post_id": 1, "platform": "youtube", "published_at": now - timedelta(hours=30), "have": []}
    con = Con([post])
    assert [h for _, h in collect.due(con, now)] == ["24h"]          # 1h is too late, 7d not reached
    r = collect.collect(con, now, {"youtube": lambda p: {"views": 0}, "default": None}, reconcile_first=False)
    assert r["stored"] == 1 and con.ran[-1][1][4:] == (0, None, None, None, None, None, None)
    assert collect.collect(con, now, {"youtube": lambda p: None, "default": None}, reconcile_first=False)["unavailable"] == 1


def test_postiz_labels():
    rest = lambda *_a, **_k: [{"label": "Likes", "data": [{"total": "2"}, {"total": "3"}]}, {"label": "Mystery", "data": [{"total": "9"}]}]
    assert collect.postiz_analytics({"postiz_post_id": "x"}, rest) == {"likes": 5}
