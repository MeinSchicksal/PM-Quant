"""Test package.

Legacy regression suites (v2.x ~ v3.6) assert the original `core/policy.py`
behaviour. v3.7 keeps that core as an A/B control and routes live runs through
the pm-live strategy. Tests default to the legacy control; suites that exercise
the pm-live path set `USE_LIVE_STRATEGY` explicitly.
"""
import config

config.PARAMS["USE_LIVE_STRATEGY"] = False
