"""Disabled legacy rejudge entry point.

The 2026-04-28 artifacts do not have immutable manifests or the typed scoring
contract. Rejudging them would create an apparently current score over an
unverifiable historical generation run.
"""

import argparse


DISABLED_REASON = (
    "disabled: legacy Sonnet rejudge inputs are unmanifested and incomparable; "
    "generate a fresh manifest-matched run through promptpressure --post-analyze"
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    parser.error(DISABLED_REASON)


if __name__ == "__main__":
    main()
