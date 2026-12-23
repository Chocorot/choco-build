# Settings and detection

A setting on ChocoHost always wins. An empty one is detected. Config files are only read, never run, so a value that is computed in them is not seen.

## auto: how the type is found

The first line that fits wins. Files are only read, never run. The run's log says which type was chosen and why.

| What the repository has (in the root folder of the app) | Type |
|---|---|
| A `Dockerfile`, or the Dockerfile setting is set | Docker |
| The app is a bot or worker | Server |
| The start command setting is set / the output folder setting is set | Server / Static |
| A `Procfile` | Server |
| No `package.json`: a `requirements.txt`, `go.mod`, `composer.json` and so on | Server |
| No `package.json`: an `index.html` at the top or in a usual output folder | Static |
| Next.js | Static only with `output: "export"` |
| Astro | Server with `@astrojs/node`, `output: "server"` or a start script that runs a program; else Static |
| SvelteKit | Static only with `@sveltejs/adapter-static` |
| Another framework of the table below | Static, unless the `start` script runs a program (`node`, `tsx`, `python`, `react-router-serve`, ...; not `vite`, `serve`, `react-scripts start`) |
| Anything else with a `package.json` | Server when the `start` script runs a program or it uses a server library (Express, Fastify, Hono, discord.js, ...); Static when there is an `index.html` or Parcel / webpack; else Server |

A wrong guess: set "How it runs" in the app settings.

## What is detected

| Setting | Detected from |
|---|---|
| Root folder | The top of the repository |
| Package manager | `packageManager` in package.json, then the lock file, then npm |
| Install | `npm ci`, `pnpm install --frozen-lockfile`, `yarn install --frozen-lockfile` / `--immutable`, `bun install --frozen-lockfile`. Without a lock file a plain install |
| Build | The `build` script, else the build command of the framework, else nothing |
| Output folder | The config file of the framework, its usual folder, then `dist`, `build`, `out`, `_site`, `www`, `public`. It must have an `index.html` that the build wrote |
| Node version | `.nvmrc`, `.node-version`, `engines.node`, else the newest LTS. For Server without a monorepo, Railpack looks by itself |
| Start | Railpack: the `start` script, `main`, `index.js` and so on for other languages |
| Dockerfile | `Dockerfile` in the root folder. The root folder is also the build context |

Frameworks for static sites: Next.js (`output: "export"`), Astro, SvelteKit (adapter-static), Create React App, Gatsby, Docusaurus, Vue CLI, Eleventy, Vite. A new one is one row in `FRAMEWORKS`.

## Plain HTML

- No build: the root folder itself is the site if it has an `index.html`.
- Then hidden files and `node_modules` are left out, but `.well-known` is kept.
- `.git` and `.env` files are never published, from no folder.
- Links are followed if they stay inside the repository. A link that leaves it is an error.

## Monorepo

- Set the root folder to the package, for example `apps/web`.
- The lock file is looked for from there upwards. The detected install runs where the lock file is. All other commands run in the root folder of the app.
- Server: if the lock file is above the root folder, the whole workspace goes into the image and the commands start with `cd apps/web`.
- Static sites that build other packages first need that in their build command, for example `npx turbo build --filter=web`.

## Small things that surprise

- `NODE_ENV` is not set during a static install, or the build tools in `devDependencies` would be missing.
- GitHub sets `CI=true`. Create React App then treats warnings as errors.
