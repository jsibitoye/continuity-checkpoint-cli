# Public preview release process

The public repository has its own root history. Export selected reviewed source;
never import private branches, Git bundles, operational records or conversation
archives. Runtime version and preview tag are distinct: this preview uses
package version 0.2.1 and tag v0.2.1-preview.1.

## Save and verify each batch

Use a unique batch identifier, inspect the current remote head, publish a
coherent commit with a guarded non-forced update, and read back the actual commit,
tree and parent. Keep pending work and completed operations explicit in the
continuation documents. Retain candidate branches until acceptance.

Run the release verifier on Ubuntu 24.04 with Python 3.12, 3.13 and 3.14. Pin the
build dependencies and action implementations; select Node explicitly for the
bridge contract suite. Record actual resolved runtime versions. The hosted
runner image and package registries still make this a non-hermetic build.

The source verifier must inventory LICENSE and public handoff documents.
Its wheel is installed outside the source checkout for acceptance. Separate
recovery jobs receive the wheel, verified harness and disposable backup inputs;
they do not check out the original source. Verify transfer digests before
executing transferred harnesses.

## Independent-project pilot

Use the immutable scheduler source identified by the pilot manifest. Inputs
contain generated task data and six reviewed already-public Python files.
Keep upstream history and identity metadata out of transfer inputs. Preserve
the original and corrected project snapshots and both requirement revisions,
then rerun application acceptance after recovery in another job.

Disposable keys and pilot backups are test inputs. Keep them out of permanent
release assets. Separate artifacts under the same account do not establish
independent key custody. Report observed results and timing boundaries without
claiming productivity benefits, real adoption or actual ChatGPT workspace loss.

## Publish the preview

Before creating a release, confirm the exact candidate commit's required jobs
passed and review their reports. Create the preview tag on that immutable commit.
The release workflow reruns verification on the tagged source. Only its dependent
publication job may upload reviewed assets after all gates pass.

Permanent assets consist of the built wheel, source archive, source-history
bundle containing only public ancestry, normalized reports and checksums.
Never upload a whole temporary directory without an explicit asset allowlist.

Read back the tag, release, asset sizes and digests. Save those identities in a
subsequent continuation batch; do not change the accepted tag to include later
receipts. If an operation's result is unknown, inspect the provider before retry.

No PyPI upload, upstream OpenAI acceptance or unattended production deployment
is implied by this release.
