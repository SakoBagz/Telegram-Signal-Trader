"""Fail points: concurrency / max concurrent / existing position gates."""

from __future__ import annotations

from tests.conftest import make_position


def test_has_token_blocks_duplicate(manager):
    """FP8: Existing open position for mint is detected (ignore_existing)."""
    pos = make_position()
    manager.positions[pos.id] = pos
    assert manager.has_token(pos.token) is True
    assert manager.has_token("OtherMintxxxxxxxxxxxxxxxxxxxxxxxxxxpump") is False


def test_has_token_ignores_closed(manager):
    pos = make_position(closed=True)
    manager.positions[pos.id] = pos
    # closed positions are typically not kept in dict on load, but if present:
    assert manager.has_token(pos.token) is False


def test_open_count_respects_max_concurrent(manager, cfg):
    """FP8: open_count drives max_concurrent gate in main."""
    cfg.max_concurrent_positions = 1
    manager.positions["a"] = make_position(id="a", token="AAAApump")
    assert manager.open_count() == 1
    assert manager.open_count() >= cfg.max_concurrent_positions

    manager.positions["b"] = make_position(id="b", token="BBBBpump", closed=True)
    # closed still in dict — open_count should skip
    assert manager.open_count() == 1


def test_open_count_multiple(manager):
    manager.positions["a"] = make_position(id="a", token="AAAApump")
    manager.positions["b"] = make_position(id="b", token="BBBBpump")
    assert manager.open_count() == 2
