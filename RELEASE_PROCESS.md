# Release process

The Release workflow publishes through [PyPI trusted publishing](https://docs.pypi.org/trusted-publishers/).
PyPI verifies the workflow's identity, so no API token is stored in the repository.

## One-time setup

1. On PyPI, add a trusted publisher for `combustion_cloud`. Before the first release, add it
   as a *pending* publisher from your account's Publishing page. Use owner `legrego`,
   repository `combustion_cloud`, workflow `release.yml` and environment `pypi`.
2. In the GitHub repository settings, create the `pypi` environment. Requiring a reviewer
   adds an approval step before each upload.

A pending publisher does not reserve the project name until the first upload. The workflow
must be on the default branch before GitHub shows the **Run workflow** button.

## Prepare and publish

1. Update `version` in `pyproject.toml`.
2. Move the unreleased changelog entries into a dated section, for example
   `## [v0.1.0](https://github.com/legrego/combustion_cloud/releases/tag/v0.1.0) - 2026-11-30`,
   then commit and push to `main`. No tag is needed yet.
3. In GitHub, open **Actions → Release → Run workflow**. Enter the tag and leave **publish**
   unchecked for a dry run. It runs every check, confirms the tag matches the version and a
   dated changelog entry, builds the packages and shows the release notes. Nothing is published.
4. Run it again with **publish** checked. It uploads that run's packages to PyPI, then creates
   the tag and the GitHub release.

An existing tag must point at the commit being released; tags are never moved. If the PyPI
upload succeeds but the GitHub release fails, re-run only the failed job. Published versions
can't be replaced: prepare a new version instead.
