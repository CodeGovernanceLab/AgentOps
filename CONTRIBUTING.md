# Contributing

## Workflow

1. Branch from `origin/main` with a short prefix (`feat/`, `fix/`, `docs/`,
   `chore/`); agents use the same prefixes and name themselves in the commit
   author and `## AI assistance`.
2. Keep pull requests focused and fill in every section of
   `.github/pull_request_template.md`, naming the agent in `AI assistance`.
3. Run the local checks before pushing:

```sh
bash tests/run.sh
```

## Pull Request Standards

- English Conventional Commits (`feat`, `fix`, `docs`, `refactor`, `test`,
  `chore`, `perf`, `ci`), headers at most 72 characters.
- No real credentials, hostnames, IP addresses, account names, or personal
  paths. Host-specific values belong in the local config, never in Git.
