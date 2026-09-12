"""状态机测试"""
import sys
from pathlib import Path
_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(_ROOT))

from src.orchestrator.state_machine import MatchStateMachine, MatchStatus


def test_initial_state():
    sm = MatchStateMachine()
    assert sm.get_status("nonexistent") == MatchStatus.UNKNOWN
    print("PASS: test_initial_state")


def test_valid_transitions():
    sm = MatchStateMachine()
    mid = "match_1"
    # UNKNOWN → UPCOMING
    assert sm.set_status(mid, MatchStatus.UPCOMING)
    assert sm.get_status(mid) == MatchStatus.UPCOMING
    # UPCOMING → PRE_10H
    assert sm.set_status(mid, MatchStatus.PRE_10H)
    assert sm.get_status(mid) == MatchStatus.PRE_10H
    # PRE_10H → LIVE
    assert sm.set_status(mid, MatchStatus.LIVE)
    assert sm.get_status(mid) == MatchStatus.LIVE
    # LIVE → FINISHED
    assert sm.set_status(mid, MatchStatus.FINISHED)
    assert sm.get_status(mid) == MatchStatus.FINISHED
    print("PASS: test_valid_transitions")


def test_invalid_transitions():
    sm = MatchStateMachine()
    mid = "match_2"
    # UNKNOWN → LIVE (invalid)
    assert not sm.set_status(mid, MatchStatus.LIVE)
    # LIVEN → UPCOMING (invalid)
    sm.set_status(mid, MatchStatus.UPCOMING)
    sm.set_status(mid, MatchStatus.LIVE)
    assert not sm.set_status(mid, MatchStatus.UPCOMING)
    print("PASS: test_invalid_transitions")


def test_should_enter_pre_10h():
    sm = MatchStateMachine()
    from datetime import datetime, timedelta
    future = (datetime.now() + timedelta(hours=5)).isoformat()
    assert sm.should_enter_pre_10h("m1", future, hours_before=10)
    future_far = (datetime.now() + timedelta(hours=50)).isoformat()
    assert not sm.should_enter_pre_10h("m1", future_far, hours_before=10)
    print("PASS: test_should_enter_pre_10h")


def test_should_enter_live():
    sm = MatchStateMachine()
    assert sm.should_enter_live("m1", "live")
    assert not sm.should_enter_live("m1", "upcoming")
    print("PASS: test_should_enter_live")


def test_should_mark_finished():
    sm = MatchStateMachine()
    assert sm.should_mark_finished("m1", "finished")
    assert sm.should_mark_finished("m1", "resolved")
    assert not sm.should_mark_finished("m1", "live")
    print("PASS: test_should_mark_finished")


if __name__ == "__main__":
    test_initial_state()
    test_valid_transitions()
    test_invalid_transitions()
    test_should_enter_pre_10h()
    test_should_enter_live()
    test_should_mark_finished()
    print("All state machine tests passed!")