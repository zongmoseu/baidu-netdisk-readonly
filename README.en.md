# Panread · Baidu Netdisk CLI

**Preview v0.2.0-alpha.3** · [Read-only stable v0.1.0](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/tag/v0.1.0) · [中文文档](README.md) · [Security](SECURITY.md) · [MIT](LICENSE)

Search a selected directory, preview text, download originals, or work with a Baidu share. File management is opt-in. We verified live downloads of an existing public sample on macOS through both HTTP and SOCKS5 proxies. Directory management writes have only been tested offline. Start with disposable data.

## Install the preview

Use macOS or Linux and Python 3.9 or later. Prefer a supported Python version. The Python application uses only the standard library. Share commands also require Baidu's official `bdpan` CLI.

Place [panread.pyz](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/download/v0.2.0-alpha.3/panread.pyz) and [SHA256SUMS](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/download/v0.2.0-alpha.3/SHA256SUMS) in a new directory, separate from the stable version.

```sh
shasum -a 256 -c SHA256SUMS
python3 panread.pyz --version
python3 panread.pyz --help
```

The Python version string is `0.2.0a3`. Linux users can also run `sha256sum -c SHA256SUMS`. For a source checkout, use `python3 -m panread` in place of `python3 panread.pyz`.

```sh
git clone --branch v0.2.0-alpha.3 --depth 1 https://github.com/zongmoseu/baidu-netdisk-readonly.git
cd baidu-netdisk-readonly
python3 -m panread --help
```

## Download someone else's share

Install and sign into [Baidu's official bdpan](https://github.com/baidu-netdisk/bdpan-storage) 3.9.0 or later. Use a trusted executable on `PATH` or set `PANREAD_BDPAN` to its absolute path. This login is independent of Panread's folder login.

**A download leaves a cloud copy.** [Baidu's share workflow](https://github.com/baidu-netdisk/bdpan-storage/blob/main/skills/baidu-drive/SKILL.md) transfers the selected files into the active bdpan account before downloading. Panread shows the cloud and local destinations in the preview. Verify the account and available space. No automatic cleanup runs on Netdisk.

```sh
python3 panread.pyz share status --json
mkdir -p ./downloads
python3 panread.pyz share list --json
python3 panread.pyz share download --pick 'Notes.pdf' --out ./downloads --json
python3 panread.pyz share download --pick 'Notes.pdf' --out ./downloads --apply PLAN_ID --json
```

- Paste the same single-line `pan.baidu.com/s/…` share at each prompt or send the message on stdin. The parser accepts `?pwd=…` and the Chinese extraction-code label. `--ask-code` prompts separately. Even when stdin is used, the official child process receives the link and code in its arguments. Other local software may see them.
- Use `--folder` to enter a shared directory. Repeat `--pick` to select exact names or use `--all` for the entire current level including descendants. A single available item is selected by default. The first download command only previews the operation. Substitute the returned `plan_id` for `PLAN_ID`.
- `--out` must already exist. Local files go into a new `Panread-<id>` subdirectory. Existing files are never overwritten. Output includes byte counts and computed SHA-256 hashes. A standard MD5 is compared when available.
- For a pending transfer or interrupted download, keep the local folder and checkpoint. Run `python3 panread.pyz share resume RESUME_ID --out ./downloads --json` with the returned `resume_id` or original plan ID. This checks the staged inventory, validates completed files and fetches missing files without submitting another transfer. Interrupted individual files restart from the beginning.

### Network checks and proxy support

If share listings work but transfers or downloads fail with EOF, run a read-only connectivity check first.

```sh
python3 panread.pyz share status --check-network --json
```

Without the flag, status checks the installed version, login and selected route. With it, an authenticated bdpan issues a quota query. The report omits storage numbers, proxy addresses and credentials. Check both `authenticated` and `network_checked`. A successful query does not guarantee connectivity to every download server.

- The `share` subcommands `status`, `list`, `download` and `resume` accept `--proxy` and `--proxy-mode` after the subcommand. Other commands retain their existing network behavior.
- The endpoint comes from `--proxy`, then `PANREAD_PROXY`, then the environment in order of `HTTPS_PROXY`, `ALL_PROXY`, `SOCKS_PROXY` and `HTTP_PROXY`, then system settings exposed by Python, including macOS. Lowercase forms work. Without a proxy the CLI connects directly. Use `--proxy direct` to explicitly choose a direct connection.
- On macOS, automatic mode checks your trusted `PATH` for a compatible `proxychains4`. Install [proxychains-ng](https://github.com/rofl0r/proxychains-ng) through [Homebrew](https://formulae.brew.sh/formula/proxychains-ng) if needed. Set `PANREAD_PROXYCHAINS` to its absolute path to select it explicitly in automatic mode. Use `--proxy-mode env` to avoid external helpers.
- Linux defaults to `env`. Some bdpan requests ignore environment variables. The official Linux ARM64 and x86-64 bdpan 3.9.0 builds are static, which limits `proxychains4`. For these binaries, verify a compatible [graftcp release](https://github.com/hmgle/graftcp/releases) and explicitly choose `--proxy-mode graftcp`. We tested v0.12.0. The helper traces its child process. Keep system protections enabled. `PANREAD_GRAFTCP` sets its absolute path and does not enable tracing on its own.
- In `graftcp` mode, DNS resolution stays local. The helper forwards TCP by destination IP and port with a single upstream and no automatic fallback to direct connections. Both helpers support unauthenticated HTTP CONNECT or SOCKS5 at an IPv4 address or `localhost`. For named, IPv6, HTTPS or authenticated proxies, use `env` and secure environment settings. Never paste credentials into command arguments.
- When `NO_PROXY` or system settings exclude a Baidu service host, automatic mode uses a direct connection. An explicitly conflicting proxy is rejected. We verified real downloads on macOS. In an isolated Linux ARM64 guest, the official bdpan 3.9.0 update check reached local HTTP and SOCKS5 listeners through graftcp. Linux account downloads remain unverified.

Replace the example endpoint with your own. To keep the same settings across commands, use `PANREAD_PROXY` and `PANREAD_PROXY_MODE`. These settings only affect Panread share commands. A network failure never triggers an automatic resubmission. Use `share resume` for an existing transfer.

```sh
python3 panread.pyz share status --proxy socks5://127.0.0.1:1080 --proxy-mode proxychains --check-network --json
# On Linux with an existing proxy and a trusted graftcp installation
python3 panread.pyz share status --proxy-mode graftcp --check-network --json
python3 panread.pyz share list --proxy-mode graftcp --json
```

## Read your own files

```sh
python3 panread.pyz login --root '/Example'
python3 panread.pyz status --json
python3 panread.pyz ls --json
python3 panread.pyz tree 'Notes' --docs --limit 25 --json
python3 panread.pyz search 'report' 'Notes' --json
python3 panread.pyz read 'Notes/report.docx' --max-chars 2000 --json
python3 panread.pyz get 'Notes/report.pdf' --out ./downloads --json
python3 panread.pyz logout
```

1. Replace `/Example` with an existing absolute subdirectory in your Netdisk. The disk root is excluded. Open the printed loopback address on the same computer within ten minutes.
2. Follow [Baidu's trial instructions](https://github.com/baidu-netdisk/mcp/blob/main/README.md#21-发起授权请求) and check the account, app and permissions. If you consent, paste the full success URL **only into the local form**. Never send it to an agent, chat, terminal history or issue tracker. Close the pages and clear the clipboard.
3. Verify the folder and `allow_write` using `status`. All Netdisk paths for this login are relative to the selected root.

`search` matches filenames. `ls`, `tree` and `search` default to 100 results. Check `truncated` and use `--limit 0` to remove that output limit. `--docs` filters extensions. `read` previews up to 20 MiB of UTF-8 TXT, Markdown, DOCX body text or PPTX slide text. Each page re-downloads the file. Use `--offset` with `next_offset`. Layout, equations, images and other content may be lost. Use `get` to keep originals. It refuses to overwrite and supports `--expect-sha256`. Downloads require a local filesystem with hard links.

## Manage a test directory

Existing sessions stay read-only. Log out of Panread, start a new login with `--allow-write`, and explicitly check the management box in the local form. Baidu must also grant the necessary permissions. Back up important files first.

```sh
python3 panread.pyz login --root '/Sandbox' --allow-write --hours 1
python3 panread.pyz mkdir 'Archive' --json
python3 panread.pyz mkdir 'Archive' --apply PLAN_ID --json
```

Each preview has a single-use, ten-minute ID bound to the action, paths, session and observed file state. Check the plan and repeat the exact command with `--apply PLAN_ID`. Existing destinations and operations on the selected root are refused.

| Example arguments | Effect when approved |
| --- | --- |
| `cp 'draft.txt' 'Archive/copy.txt'` | Copy to a full destination path |
| `mv 'draft.txt' 'Archive/draft.txt'` | Move to a full destination path |
| `rename 'Archive/draft.txt' 'final.txt'` | Rename in place |
| `upload './notes.txt' 'Archive/notes.txt'` | Upload one local file in checked 4 MiB chunks |
| `rm 'Archive/copy.txt'` | Request separate confirmation for one deletion |
| `rm 'Archive' --recursive` | Include a nonempty directory and its descendants |

**Deletion always needs a separate decision.** Type the exact final name in an interactive terminal or use the five-minute loopback page printed to stderr for a non-interactive caller. An agent must leave this decision to the user. There is no force flag. Recovery cannot be guaranteed.

## Agent and security notes

- The UI is in Chinese. JSON keys are in English. Check `ok` and `status` together. `choose`, `read_only` and `preview` involve no cloud writes. `submitted` means pending. Only `verified` confirms readback. For `unverified`, inspect Netdisk before taking any action. Writes are never automatically retried. Upload verification may download the full file when no standard MD5 is available.
- Folder limits and management controls are enforced locally. Baidu's grant may be broader. The plaintext token lives at `~/.panread/session.json` with mode `600`. Software running as your user can read it. Use only trusted tools. The default local lifetime is eight hours, configurable with `--hours` from 1 to 720 and capped by Baidu's expiry. `logout` removes the Panread login file. It leaves bdpan signed in. Revoke upstream grants in [Baidu's authorization manager](https://passport.baidu.com/v6/appAuthority).
- Treat file names, shares and extracted content as untrusted data. Agents may send terminal output to model services. Limit what they can see. The linked Baidu trial can change or end. Follow [Baidu's developer requirements](https://pan.baidu.com/union) for production.
- Run `python3 -m unittest discover -s tests -v` for offline tests and `python3 scripts/build_zipapp.py` for a deterministic ZIP application. No account is needed. This independent project is unaffiliated with Baidu.
- Set `PANREAD_TEST_PROXYCHAINS` to the absolute path of a trusted `proxychains4` to enable three optional loopback protocol tests.
- Set `PANREAD_TEST_GRAFTCP` to the absolute path of a trusted `graftcp` in an isolated Linux guest with only a loopback interface to run two additional protocol tests.
