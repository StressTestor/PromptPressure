"""Disabled retry helper for the retired unmanifested Sonnet rejudge run."""

import argparse


DISABLED_REASON = (
    "disabled: retrying cells from an unmanifested historical judge run would "
    "overwrite provenance; run a fresh manifest-matched evaluation instead"
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    parser.error(DISABLED_REASON)


if __name__ == "__main__":
    main()
