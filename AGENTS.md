# Working on choco-build

## How to talk to me

- Ask when you do not have the context. Never assume.
- Tell me plainly when something is broken, unfinished, or was already broken before you touched it. Do not soften it.

---

## Documentation rule (For all repos)

- **Docs first**: before any task, read `README.md` and the doc in `docs/` for the area you are about to change, even when the change looks small. Start at [`docs/README.md`](docs/README.md).
- **Keep the docs true**: change behaviour a doc describes -> update that doc in the same commit. Learn something the hard way -> write it down. A stale doc is worse than none.
- **Feature-split docs**: one doc per feature in `docs/`, NOT a single monolithic file or giant log. A new doc gets a row in `docs/README.md`.

---

## Design rule: scalable, expandable, data driven

- Behaviour comes from data (a table row, something reported, a setting) read by small generic code. Adding the next one = adding a row, not editing logic in several places.
- Never name a specific node, person, domain or id in UI or logic code. An unknown value degrades, it never crashes.
- Example here: a new framework for static sites is one row in `FRAMEWORKS` (`choco_build.py`).

---

## Rules of this repo

- **This repository is public**, and `@v1` runs in other people's repositories on their next push. Never move or push a tag unless asked. Steps: [`docs/releasing.md`](docs/releasing.md).
- No server names, addresses or personal details in code, docs or tests.
- Python standard library only. All logic is in `choco_build.py`; `.github/workflows/deploy.yml` holds only the steps.
- Never print a value for the build, an identity token or an upload ticket. What is guaranteed is written in [`docs/security.md`](docs/security.md): keep it true.
- Pinned tools change together: version, checksums and digest in one commit.
- When the site will send something new, the builder says so in `FEATURES` and is released before the site.
- The picture steps (`snap`, `picture`) must never turn a deploy red.

---

## Tests

```sh
python3 -m unittest discover -s tests                                       # seconds, no network
CHOCO_REAL=1 python3 -m unittest discover -s tests -p 'test_builds.py'      # real builds, needs Docker and npm
```

- Run the real builds after changing a pinned tool.
