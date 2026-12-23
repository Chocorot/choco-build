# How it works

- `.github/workflows/deploy.yml` holds only the steps. All logic is in one file, `choco_build.py`: Python standard library, nothing to install.
- Why Python: it is always on the runner and does not change when your app asks for another Node version.

## The script has the version of the workflow

- A reusable workflow runs in the CALLER's repository. Its own files are not there.
- GitHub gives the job `job.workflow_repository` and `job.workflow_sha`: the repository and the exact commit of the reusable workflow file.
- The second step checks out exactly that. So `@v1`, `@main` or a commit always gets the script it was tested with, and no version is written down twice.
- These two values do not exist on GitHub Enterprise Server.

## Steps

| Step | What |
|---|---|
| begin | Says what this builder understands (`features`, today `auto`), asks the site what to build. Hides the build values in the log. Detects what is not set |
| cache, Node | `actions/cache` and `actions/setup-node`, only if needed |
| build | Runs the build and packs ONE file: `tar.gz` of the output folder, or a gzipped image archive |
| deliver | Uploads it, asks the site to start it, waits up to 5 minutes until it is live or failed |
| close | Runs always. If a step failed or the run was cancelled, the site gets the reason and the last 64 KB of the log |

| snap, picture | Only when the answer to `begin` says `picture` (a web app, not a preview) and the version is live: one picture of the app |

- The steps share a private folder on the runner.
- Every call to the site carries a new GitHub identity token (OIDC). It is never printed. Redirects are not followed.
- Calls are tried again after a lost connection, 408, 425, 429 or 5xx. Any other "no" ends the run at once.

## The picture

- `snap` asks the live address for a page first (no page, no picture), then runs `google-chrome --headless=new`, which GitHub's Ubuntu runners have, and takes a WebP of a 1280x800 window scaled to 960x600, or 640x400 when that is over 200 KB.
- `picture` posts it to `/api/deploy/<deployment>/picture` as `{"image": "<base64>"}`, with the same kind of token as every call.
- About 30 seconds at most (20 for looking, 10 for sending), the step has a 1 minute limit and `continue-on-error`. No failure here turns the check red.

## Upload

- Chunks of at most 32 MiB. The node says after each one how much it has.
- After a lost connection the script sends ONE byte. Either it is the right next byte, or the node answers `409` with what it has, and the upload goes on from there.
- The ticket ran out: the script asks for a new one.
- The checksum did not match: the file is sent once more, then it is an error.
- 8 failures in a row without a new byte: the upload gives up.

## Images

- Railpack runs as documented for platforms: `railpack prepare` writes a plan, `docker buildx build` builds it with Railpack's BuildKit frontend.
- Railpack, its frontend and BuildKit are pinned by checksum. Railpack itself still loads things by name: its base images and [mise](https://mise.jdx.dev), which gets Node, Python and so on.
- `.git` is removed before a Railpack build, because Railpack copies the whole folder into the image. With a Dockerfile, your `.dockerignore` decides.
- The archive has exactly one image, for `linux/amd64`, without attestations.

## Cache

| Type | Kept between runs | Key |
|---|---|---|
| Static | Downloads of the package manager | Lock file |
| Server, Docker | BuildKit layers | App and commit, else the newest one of the app |

- **No cache at all when the app has values for the build.** Anybody who can open a pull request can read the caches of a repository, and a layer may contain what the build made out of a value.
- `node_modules` and build output of static sites are never kept.
- The cache is in your repository and counts for its limit (10 GB, GitHub removes old ones by itself).

## What was tested

- With a fake site and node: lost connections in a chunk, lost answers, 409, wrong checksum, expired ticket, full disk, failed start, skip, cancel.
- For real, on a Mac with Docker: Vite with npm, pnpm, Yarn 1, Yarn 4 and Bun; a Node server with Railpack, alone and inside a monorepo; a Dockerfile.
- Not yet: a run on GitHub itself with a real site.
