"""Source-checkout compatibility wrapper for ``ppcompare``."""

from promptpressure.compare import (  # noqa: F401
    DETERMINATE_VERDICTS,
    REQUIRED_MATCHES,
    assert_comparable,
    calculate_behavioral_diff,
    compare_artifacts,
    load_comparison_artifact,
    load_results,
    main,
)


if __name__ == "__main__":
    main()
