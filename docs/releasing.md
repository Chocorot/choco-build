# Releasing (for maintainers)

- Users call `@v1`. That is a tag that moves: whatever it points at runs in their repositories on the next push.
- The repository must stay public: only then can other accounts call the workflow, and only then can their runs fetch the script.
- Test first: the workflow "Test" must be green, then deploy one app of your own with `@main`.
- Then move the tag:

```sh
git tag v1.2.0
git tag --force v1
git push origin v1.2.0
git push --force origin v1
```

- A new value the site may send (like `auto`) needs the builder released **before** the site: move `v1`, then roll out ChocoHost. The builder
  says what it understands in `begin` (`features`), and the site refuses to deploy with a message when a needed one is missing.
  A "Re-run" on GitHub uses the builder of the first run.
- Back to the version before: move `v1` to the older tag in the same way.
- A change that breaks existing workflow files (another input, another permission) gets `v2`. `v1` stays.
- Protect the tags with a ruleset (Settings > Rules > Rulesets), so that only maintainers can move `v*`.

## Updating pinned things

| What | Where |
|---|---|
| Railpack: version, checksums, frontend digest, always together | top of `choco_build.py` |
| BuildKit image | top of `choco_build.py` |
| Actions, runner version | `.github/workflows/*.yml` |
| pnpm, Yarn, Bun when the repository names no version | `TOOL_PACKAGE`, `PNPM_FOR_LOCK` in `choco_build.py` |

- Checksums of Railpack: `gh api repos/railwayapp/railpack/releases/tags/<tag> --jq '.assets[] | [.name, .digest]'`
- Digest of an image: `docker buildx imagetools inspect <image>:<tag>`
- Run the real builds after each change.

## Actionlint

- Version 1.7.12 does not know `job.workflow_repository` and `job.workflow_sha`. `.github/actionlint.yaml` silences exactly these two. Remove it when a newer version knows them.
