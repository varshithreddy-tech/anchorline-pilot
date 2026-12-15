import pytest
from core import rules as r


def test_trust_up_full_step():
    assert r.update_trust(1.0, 5.0) == pytest.approx(1.1)


def test_trust_partial_step():
    assert r.update_trust(0.7, 1.0) == pytest.approx(0.75)


def test_trust_down():
    assert r.update_trust(0.7, -3.0) == pytest.approx(0.6)


def test_trust_clamps():
    assert r.update_trust(1.2, 10) == 1.2
    assert r.update_trust(0.1, -10) == 0.1


def test_zero_excess_no_change():
    assert r.update_trust(0.7, 0) == 0.7


def test_mute():
    assert r.is_muted(0.39)
    assert not r.is_muted(0.4)


def test_repeated_losses_mute_a_source():
    t = 0.7
    for _ in range(4):
        t = r.update_trust(t, -4)
    assert r.is_muted(t)
