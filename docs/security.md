# Security

## Who may deploy

- No secret is in your repository. GitHub signs a short-lived identity for the run, and the site checks that the repository is the connected one.
- The job may only read the repository and ask for that identity (`contents: read`, `id-token: write`).
- Pull requests never deploy.
- Actions from others are pinned by commit, tools by checksum.

## Values for the build

| | Guaranteed | Not guaranteed |
|---|---|---|
| Log | Each value, each of its lines and their escaped forms are hidden, here and in the log the site gets | Parts shorter than 4 characters, and values your build changes before it prints them |
| Static | Only the install and build commands get them | What your build writes into the site is public |
| Server (Railpack) | They are BuildKit secrets: in no layer, no history and no environment of the image | A build that writes a value into a file which ends up in the image. Next.js does so with `NEXT_PUBLIC_` values |
| Docker | They are BuildKit secrets, same as above | A value the Dockerfile takes as `ARG NAME`: BuildKit writes it into the image history. The run warns about it |
| Cache | No cache is written when there are values | |

In a Dockerfile, this keeps a value out of the image:

```dockerfile
RUN --mount=type=secret,id=NPM_TOKEN,env=NPM_TOKEN npm ci
```

## The picture of the app

- Chrome opens the app's own page, which is untrusted. It gets an empty environment (no token, no value), a new profile, and keeps its sandbox. The workflow takes GitHub's identity variables away from the step that runs it.
- The same courtesy and no wall: the build ran on this machine before.
- The picture shows whatever the public page shows. It is not logged.

## What a build can do

- The build is your code and the packages it uses. It runs on a fresh machine of GitHub that is thrown away.
- The script does not hand GitHub's identity and cache keys to the build. That is a courtesy, not a wall: code on the same machine can find ways to them. All it could do with them is deploy to an app that is connected to this same repository.
- So the site and the node must treat every result as untrusted. They do not rely on this script.
