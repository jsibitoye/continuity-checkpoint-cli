# Preview acceptance and deployment gates

This public distribution is a technical preview. Publishing source does not
declare an operational deployment production-qualified.

## Public release acceptance

Record evidence for the exact public commit and artifact:

1. Confirm that only reviewed source, documentation and synthetic fixtures are
   included, with clean public Git ancestry.
2. Run source tests, JavaScript bridge contract tests and installed-wheel checks.
   Record resolved runtimes, dependencies and results.
3. Verify complete-store export/import and separate-job recovery using synthetic
   fixtures. Record transferred inputs and resulting checksums.
4. Run the independent-project pilot and application-specific acceptance checks.
   Identify upstream source by immutable revision and blob manifest.
5. Review reports, archives, source bundles and package metadata before public
   release. Exclude private operational records and unreviewed diagnostics.
6. Publish the tag and artifact after required checks pass. Retain checksums and
   durable release evidence; temporary CI artifacts alone are insufficient.

The first complete public pilot qualification is recorded in [the measured report](PILOT_REPORT.md).
Each release must still pass on its own exact source revision. Do not copy
historical outcomes onto a new source revision. Public pilot transfer artifacts may contain only the reviewed,
already-public scheduler files and generated synthetic state, never upstream
Git history or actual operational backups. Exclude transfer fixtures and keys
from permanent release assets.

## Optional adapter acceptance

Exercise the real authorized providers, authenticate exact source readback,
retrieve the exact saved backup version and verify it after import. Record
integration separately. Test interruption reconciliation without blindly
repeating completed effects.

## Unattended deployment

A separate host qualification must establish actual restart and reboot behavior,
delivered failure and stale-health alerts, backup transport and retention,
independent key recovery, clean-host restoration and protected-application
acceptance.

Filesystem probes and process-interruption tests cover narrower mechanisms.
Same-account backup/key storage does not establish independent custody.
