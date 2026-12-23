# choco-build

Builds your repository on **your own** GitHub Actions and hands the result to a ChocoHost site.
You need no Dockerfile, no secret in your repository, and no build server.

## Use it

ChocoHost adds this file to your repository when you connect an app. You do not have to write it yourself.

`.github/workflows/chocohost.yml`

```yaml
name: ChocoHost
on:
  push:
  workflow_dispatch:
permissions:
  contents: read
  id-token: write
concurrency:
  group: chocohost-<app id>-${{ github.ref }}
  cancel-in-progress: true
jobs:
  deploy:
    uses: Chocorot/choco-build/.github/workflows/deploy.yml@v1
    with:
      app: <app id>
      site: <address of your ChocoHost site>
```

Each push then builds and deploys. The check on the commit turns green when the new version **really runs**, and red with the
reason when it does not. The address is in the summary of the run. A branch that ChocoHost does not deploy ends green, without a build.

## Three types of apps

Nobody has to choose: with "How it runs" on `auto` (the normal setting) the builder looks at your repository and takes the first that fits:
a Dockerfile = Docker, only files after the build = Static, else Server. A bot or worker is never static. The rules:
[docs/settings.md](docs/settings.md#auto-how-the-type-is-found). The other values force a type.

| Type | For | What happens |
|---|---|---|
| Static | Vite, Next.js export, Astro, SvelteKit static, Create React App, plain HTML | install, build, and the output folder is sent |
| Server | Next.js, Express, Python, bots | [Railpack](https://railpack.com) finds out how to build and start it, and makes the image |
| Docker | A repository with a Dockerfile | Your Dockerfile is built for `linux/amd64` |

After a web app went live, the run opens its public address once in the runner's Chrome and sends ChocoHost a small picture of it for
the app's page. If that does not work, nothing else changes: the deploy stays green. There is no picture for bots and previews.

Everything is detected, and everything can be set in the app settings on ChocoHost: root folder, install, build and start command,
output folder, Node version, Dockerfile. How the detection works: [docs/settings.md](docs/settings.md).

## Good to know

- It uses the Actions minutes of your account. Public repositories are free.
- Values marked "needed for the build" on ChocoHost are given to the build only, and hidden in the log.
  In a web page, everything the browser gets is public: do not build a secret into a Vite or `NEXT_PUBLIC_` value.
- Pull requests never deploy.
- Git submodules and Git LFS files are not fetched.
- If your account only allows chosen actions (Settings > Actions > General), allow `Chocorot/choco-build`, `actions/checkout`,
  `actions/cache` and `actions/setup-node`.

## When it goes wrong

| Message | Do this |
|---|---|
| Is this repository still connected to the app | Connect it again on ChocoHost, or compare the app id in the workflow file |
| needs "permissions: id-token: write" | Put the `permissions` block above back into the file |
| No output folder with an index.html was found | Set the output folder, or choose the type Server |
| No start command found | Add a `start` script, or set the start command |
| The app did not answer | Listen on the port in the environment value `PORT`, on all addresses (`0.0.0.0`) |

## More

- [docs/how-it-works.md](docs/how-it-works.md): the steps, the upload, the cache
- [docs/settings.md](docs/settings.md): what is detected and what wins
- [docs/security.md](docs/security.md): what is guaranteed about your values, and what is not
- [docs/releasing.md](docs/releasing.md): for maintainers

## Tests

```sh
python3 -m unittest discover -s tests                                       # seconds, no network
CHOCO_REAL=1 python3 -m unittest discover -s tests -p 'test_builds.py'      # real builds, needs Docker and npm
```

## License

Not chosen yet.
