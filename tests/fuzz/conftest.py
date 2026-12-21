import os

from hypothesis import HealthCheck, settings

# CI explores more cases; a local run stays quick. Failing examples are replayed
# from .hypothesis/ (ignored by Git) until fixed.
settings.register_profile(
    "ci",
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
settings.register_profile(
    "dev",
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
settings.load_profile("ci" if os.getenv("CI") else "dev")
