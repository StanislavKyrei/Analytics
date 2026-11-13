"""Mapping of trial purposes to the working ones (no imports: usable from registry and stats)."""

# Trial calls are priced and routed like the real ones: statistics and routes use the base purpose.
BASE_PURPOSE = {
    "extraction_trial": "extraction",
    "metric_trial": "metric_run",
    "digest_trial": "digest",
    "profile_trial": "profile",
    "draft_trial": "draft",
}


def base_purpose(purpose: str) -> str:
    return BASE_PURPOSE.get(purpose, purpose)
