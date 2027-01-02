# 0043: Test on Windows and Linux only

Status: Accepted. Amends 0004 and 0007.

## Decision

The maintainer discontinued macOS testing. Run unit, contract and packaging smoke
tests on Windows and Linux only. Skip manual macOS checks as well. No release or
merge requires a macOS result.

## Consequences

Hosted macOS runner availability can no longer delay CI. Existing macOS behavior
and historical verification reports remain in place. Treat current macOS behavior
as unverified.
