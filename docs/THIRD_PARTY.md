# Runtime sources and licenses

The selected runtime is free Wolfi (glibc, not Alpine/musl), with Python 3.12, FFmpeg 9.0 and signed APK packages. The OCI base is pinned by digest in Dockerfile. Both Python build and runtime stages use that same base. No Ubuntu/Debian/Alpine packages or binaries are mixed into Wolfi.

Package sources/build recipes: https://github.com/wolfi-dev/os . The installed APK database and per-package SPDX SBOMs under /var/lib/db/sbom remain in the image. They identify package source origins/build commits; use those exact revisions to retrieve corresponding sources. Package license notices are retained. FFmpeg's GPL/LGPL and third-party codec license obligations apply to redistributed binaries; do not claim a proprietary license for those components.

Wolfi public project and repository documentation: https://github.com/wolfi-dev . The public base and signed package repository used by it require no subscription, ESM or account. Docker runtime does not need repository access; only image builds do.

The Ubuntu 24.04 and source-built FFmpeg alternatives were evaluated locally and rejected for the first release: distro CVE severity differences and obsolete packaging-tool dependencies made their results less robust. Their experimental files under reports/cicd are local diagnostics, not production build inputs.

Update the base digest regularly with review. Package branch/version floors in Dockerfile are minimum security versions, allowing signed patch updates. image_policy.py checks the real loaded libxml2 shared-library version as well as APK versions. Full native scanning and smoke tests are still required; the floors are not CVE exemptions. Wolfi is a rolling container distribution: rebuild regularly and publish immutable digests, not a permanently frozen package index. Python requirement wheels are fully locked and no source builds of Python dependencies are allowed.
