# SENTINEL Staging Synthetic Gate

**Status:** ACTIVE  
**Tracking issue:** #388

A green repository build does not prove that deployed staging surfaces are connected.

The `Staging Synthetic Runtime` workflow checks pushes to protected `main` and can also be started manually. A push whose final commit message contains `[skip render]` skips both staging jobs without creating staging evidence. Reserve this marker for changes that do not need a staging deploy, such as documentation-only edits. A manual run still requires the selected commit to be deployed.

When the check runs, it waits for the exact source SHA on Control Bridge and then verifies:

- Core `/healthz` is UP and reports repository VERSION;
- authenticated Web root is reachable;
- Web `/api/session/login` actually reaches Core, using a unique nonexistent `@example.invalid` identity and requiring the canonical authoritative `401` error envelope with `code=INVALID_CREDENTIALS` and matching request correlation;
- Public Website root is reachable;
- the pre-release robots guard still disallows indexing.

The check creates no account and uses no real user identity, payment, email, federated provider or device binding. Its JSON artifact is exact-SHA runtime evidence, not visual acceptance or production readiness.
