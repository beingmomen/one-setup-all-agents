"""The drift classifier (docs/decisions/0024): how one tool's items differ from the shared config.

Pure and tool-neutral: no I/O and no tool names. `commands/_drift.py` observes the items and hands
them over; the direction of a change always comes from the finalized plan.
"""
