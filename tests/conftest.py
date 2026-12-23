"""Settings for the whole test run."""

from main import _disable_power_throttling

# As the server does for itself: Windows slows a process without a visible window
# down about three times, which fails the tests that measure real time.
_disable_power_throttling()
