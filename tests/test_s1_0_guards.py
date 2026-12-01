"""Regression tests for s1.0 anti-overfit structural fixes & bug guards."""
import unittest

import config
from core.policy import plan_decision
from core.types import OrderBook, Position, SpotState


def _book(bid: float, ask: float, sz: float = 50.0, t: float = 1800000150.0) -> OrderBook:
    return OrderBook(
        bids=[(bid, sz)],
        asks=[(ask, sz)],
        source_t=t,
        received_at=t,
    )


def _spot(price: float = 100000.0, open_price: float = 100000.0, vol: float = 14.0, vel: float = 0.0, t: float = 1800000150.0) -> SpotState:
    return SpotState(
        timestamp=t,
        price=price,
        open_price=open_price,
        realized_vol_bps=vol,
        velocity_bps=vel,
        is_toxic_shock=False,
        is_stale=False,
    )


class TestS10StructuralGuards(unittest.TestCase):
    def test_partial_flip_cannot_pyramid_back_into_abandoned_side(self):
        """Bugfix: after a partial-fill Flip (held Down 10 -> Flip Up fills only 5 -> net Down 5),
        _plan_inventory_management MUST NOT pyramid back into the abandoned Down side,
        even if PYRAMID_ALLOW_AFTER_FLIP is explicitly enabled."""
        pos_up = Position(5.0, 2.75)
        pos_dn = Position(10.0, 4.50)
        p = dict(
            config.PARAMS,
            AVAILABLE_CAPITAL=80.0,
            PYRAMID_ALLOW_AFTER_FLIP=True,  # Even if explicitly turned ON, abandoned side is forbidden
            ALLOW_REENTRY_AFTER_PAIR=True,
            PYRAMID_NO_AVERAGE_DOWN=False,
            FLIPS_USED=1,
            LAST_FLIP_SIDE="Up",
            SECONDS_SINCE_LAST_ENTRY=25.0,
            ENTRY_SIDE_PROB=0.56,
            COMMITTED_WINDOW_COST=7.25,
            HELD_LEG_COST=4.50,
            BASIS_READY=True,
        )
        # p_fair(Up) = 0.25 => p_fair(Down) = 0.75 (Down looks very attractive again)
        dec = plan_decision(
            pos_up, pos_dn, _book(0.47, 0.49), _book(0.50, 0.52),
            _spot(price=99920.0, vel=-0.2), tau_s=150.0, params=p, p_fair=0.25, entries_count=2,
        )
        self.assertNotEqual(
            dec.intent,
            "pyramid_add",
            f"Must never pyramid back into abandoned side Down after Flip->Up, got: {dec}",
        )

    def test_pyramid_disabled_after_flip_by_default(self):
        """s1.0 disables PYRAMID_ALLOW_AFTER_FLIP to prevent turning breakeven Flip rescues into whipsaw losses."""
        # Held Up 5 -> Flipped to Down 10 (net Down 5, LAST_FLIP_SIDE="Down")
        pos_up = Position(5.0, 2.50)
        pos_dn = Position(10.0, 5.00)
        p = dict(
            config.PARAMS,
            AVAILABLE_CAPITAL=80.0,
            FLIPS_USED=1,
            LAST_FLIP_SIDE="Down",
            SECONDS_SINCE_LAST_ENTRY=25.0,
            ENTRY_SIDE_PROB=0.58,
            COMMITTED_WINDOW_COST=7.50,
            HELD_LEG_COST=5.00,
            BASIS_READY=True,
        )
        dec = plan_decision(
            pos_up, pos_dn, _book(0.42, 0.44), _book(0.55, 0.57),
            _spot(price=99900.0, vel=-0.2), tau_s=150.0, params=p, p_fair=0.22, entries_count=2,
        )
        self.assertEqual(dec.action, "wait")

    def test_pyramid_blocks_averaging_down_and_respects_060_cap(self):
        """s1.0 PYRAMID_NO_AVERAGE_DOWN blocks adding below entry basis, allows trend-confirming adds <= $0.60,
        and blocks overpriced adds > $0.60."""
        pos_up = Position(5.0, 2.60)  # Entry basis = $0.52
        pos_dn = Position()
        base_p = dict(
            config.PARAMS,
            AVAILABLE_CAPITAL=80.0,
            FLIPS_USED=0,
            SECONDS_SINCE_LAST_ENTRY=20.0,
            ENTRY_SIDE_PROB=0.58,
            COMMITTED_WINDOW_COST=2.60,
            HELD_LEG_COST=2.60,
            BASIS_READY=True,
        )
        spot = _spot(price=100090.0, vel=0.2)

        # Case 1: Ask $0.48 < basis $0.52 -> MUST be blocked (no averaging down)
        dec_down = plan_decision(
            pos_up, pos_dn, _book(0.46, 0.48), _book(0.51, 0.53),
            spot, tau_s=150.0, params=base_p, p_fair=0.72, entries_count=1,
        )
        self.assertEqual(dec_down.action, "wait")

        # Case 2: Ask $0.55 >= basis $0.52 and <= $0.60 -> MUST allow pyramid_add
        dec_ok = plan_decision(
            pos_up, pos_dn, _book(0.53, 0.55), _book(0.44, 0.46),
            spot, tau_s=150.0, params=base_p, p_fair=0.72, entries_count=1,
        )
        self.assertEqual(dec_ok.action, "taker_buy")
        self.assertEqual(dec_ok.side, "Up")
        self.assertEqual(dec_ok.intent, "pyramid_add")

        # Case 3: Ask $0.62 > PYRAMID_MAX_PRICE ($0.60) -> MUST be blocked
        dec_high = plan_decision(
            pos_up, pos_dn, _book(0.60, 0.62), _book(0.37, 0.39),
            spot, tau_s=150.0, params=base_p, p_fair=0.75, entries_count=1,
        )
        self.assertEqual(dec_high.action, "wait")


if __name__ == "__main__":
    unittest.main()
