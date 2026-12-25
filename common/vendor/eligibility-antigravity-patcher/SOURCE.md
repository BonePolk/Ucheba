# eligibility-antigravity-patcher (vendored)

- Source: https://github.com/BonePolk/eligibility-antigravity-patcher
- Commit: `09cdfcfd64579e616efe7217da29a273456dc122`
- License: MIT (see `LICENSE`)

`manager.py` is copied verbatim from that commit. It is used in two places:

- **Build time** (`services/{ameba,arrodes,monocle,straus}/Dockerfile`): patch the
  installed `agy` CLI with the `cli` and `extension` targets
  (`--path-cli /usr/local/bin/agy patch cli` and `--path-extension /usr/local/bin/agy patch extension`),
  which disables the regional eligibility screen, the unified-login gate and the
  `PersonalAuthValidator` gate in the same binary.
- **Login time** (`common/agy_login.py`): reuse the patcher's classic OAuth helpers
  (PKCE, loopback callback, token exchange and classic token-slot storage) to sign in
  without relying on the CLI's built-in unified login.
