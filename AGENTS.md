# Working on iroha

The README explains how the stack works. These are the rules that are easy to
break without noticing.

- This repository is public. Never commit `.env`, keys, tokens, or anything
  `setup.sh` renders. Edit the `*.tmpl` file, not its output.
- `renovate.json`, `ops/update.sh` and `ops/install.sh` are byte-identical in
  yaito3014/iroha, yaito3014/kaguya and yaito3014/yachiyo. Make the same change
  in all three. Stack-specific behavior goes in `ops/stack.sh`.
- Merging to `main` deploys: the host pulls it the next night. If a change needs
  manual steps on the host, put `[manual-deploy]` in the commit message;
  `ops/update.sh` reads commit messages, not PR descriptions.
- A change to `*.tmpl`, `.env.example` or `setup.sh` is always deployed by hand,
  and holds back every commit merged after it until then.
- A new required `.env` variable goes in `.env.example` and in `setup.sh`'s
  checks.
- `setup.sh` overwrites `headscale/config.yaml`, which on the host is merged by
  hand with the Headscale release's `config-example.yaml`. Back it up before
  running `setup.sh` there, and merge it again afterwards.
- `stack_health` must not depend on Authentik (on yachiyo): an outage there
  would roll back a good deploy here.
- Test the stream key service with `python3 -m unittest discover -s live/keys`.
