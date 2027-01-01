"""The queue survives bad nights, and the simulator notices when it doesn't."""
import pytest
from conftest import ROOT, load

simulator = load("simulate", ROOT / "simulation" / "simulate.py")


def first_broken_seed(controller, seeds):
    return next((s for s in seeds if simulator.simulate(s, controller).broken), None)


def test_every_rule_holds():
    assert first_broken_seed(simulator.load_controller(), range(40)) is None


def test_the_same_seed_tells_the_same_story():
    first, second = simulator.simulate(7), simulator.simulate(7)
    assert first.faults and first.story == second.story


def forget_who_owns_a_task(source):
    return source.replace('or row["node"] != node:', "or False:")


def retry_for_ever(source):
    return source.replace('if task["attempts"] < task["max_attempts"]:', "if True:")


def forget_failed_merges(source):
    return source.replace("SET status='running' WHERE id=? AND status='merging'", "SET status='done' WHERE id=? AND status='merging'")


def ignore_the_morning(source):
    return source.replace("AND t.timeout + 60 <= ?", "AND 0 <= ?")


@pytest.mark.parametrize("damage", [forget_who_owns_a_task, retry_for_ever, forget_failed_merges, ignore_the_morning])
def test_a_damaged_controller_is_caught(damage, tmp_path):
    source = (ROOT / "controller" / "controller.py").read_text(encoding="utf-8")
    damaged = damage(source)
    assert damaged != source, "the code this test damages has moved"
    (tmp_path / "controller.py").write_text(damaged, encoding="utf-8")
    assert first_broken_seed(load("damaged", tmp_path / "controller.py"), range(200)) is not None
