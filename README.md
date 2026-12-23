# rpow2 miner archive

Archived iterations of the RPOW2 mining, balance and send scripts.

Sensitive/runtime files are intentionally excluded:

- cookies.txt / browser session cookies
- private keys / env files
- logs / pycache
- compiled miner binaries

Main files:

- mine_pool.py and timestamped backups
- mine_loop.py and timestamped backups
- rpow2_miner.c
- rpow2_miner_opt.c
- autotune_mine.py
- balance.py
- send_all_rpow2.py
- send_rpow2.py

## Runtime configuration

By default scripts read `cookies.txt` from the repository directory. Override paths with:

- `RPOW2_HOME=/path/to/runtime-dir`
- `RPOW2_COOKIE_PATH=/path/to/cookies.txt`
- `RPOW2_DEFAULT_RECIPIENT=<recipient>` for `send_all_rpow2.py`

Do not commit real cookies or environment files.

## License

Original code in this repository is licensed under [MIT + NO CLAUDE (MITNC-1.0)](LICENSE).
