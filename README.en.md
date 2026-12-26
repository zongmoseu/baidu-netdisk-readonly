# Panread · Baidu Netdisk CLI

**v0.2.0 · Windows, macOS and Linux** · [Release](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/tag/v0.2.0) · [Test report](VERIFICATION.md) · [中文文档](README.md) · [Security](SECURITY.md) · [MIT](LICENSE)

Search a selected directory, preview text, download originals or paste a Baidu share message. Folder access is read-only by default. File management requires explicit authorization. Deletion requires a separate confirmation.

> **Testing**　On Windows 11 the live test transferred a public share, interrupted the download and resumed it. Both files matched the publisher's originals byte for byte. On macOS we downloaded an existing public sample through HTTP and SOCKS5 proxies. Linux downloads with a live account remain unverified. Directory management writes have only been tested offline. [Test report](VERIFICATION.md)

**Upgrading**　Version 0.2.0 fixes a Windows issue where pressing Ctrl+C during `bdpan.exe` startup could leave temporary files in the output folder. Panread now waits for the child to exit before cleanup. Resume with the original ID and `--out` folder to avoid submitting a second transfer. Check any leftovers from alpha.4 individually.

[Read-only v0.1.0](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/tag/v0.1.0) remains available. Upgrading preserves existing read-only folder sessions. Share commands use a separate bdpan login.

## Download v0.2.0

Download [panread.pyz](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/download/v0.2.0/panread.pyz) and [SHA256SUMS](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/download/v0.2.0/SHA256SUMS) into a new folder. The same file runs on all three platforms. Verify it from that folder before use. The expected version is `panread 0.2.0`.

Use Python 3.9 or later on Windows, macOS or Linux. Prefer a supported Python version. The application uses the standard library. Only share commands require Baidu's CLI.

### Native Windows

Run in PowerShell. No WSL, administrator privileges or execution policy changes are needed. Use `python` in place of `py -3` if the launcher is unavailable.

```powershell
$expected = ((Get-Content -LiteralPath .\SHA256SUMS -Raw) -split '\s+')[0]
if ((Get-FileHash -LiteralPath .\panread.pyz -Algorithm SHA256).Hash -ne $expected) {
    throw 'SHA-256 mismatch'
}
py -3 .\panread.pyz --version
py -3 .\panread.pyz --help
```

In the examples below, replace `python3 panread.pyz` with `py -3 .\panread.pyz` in PowerShell. To install a `panread.exe` entry point in a virtual environment, use the source checkout instead.

```powershell
git clone --single-branch --branch v0.2.0 https://github.com/zongmoseu/baidu-netdisk-readonly.git
Set-Location baidu-netdisk-readonly
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\panread.exe --help
```

The examples use the single file. For a virtual environment installation, run `.\.venv\Scripts\panread.exe` from the checkout in place of `py -3 .\panread.pyz`.

For shares, use a trusted `bdpan.exe` 3.9.0 or later. [Baidu's installer script](https://github.com/baidu-netdisk/bdpan-storage/blob/68cf5c7ba3246036ca350af96d4123de459c22b3/skills/baidu-drive/scripts/install.sh) lists the [Windows x64 installer](https://issuecdn.baidupcs.com/issue/netdisk/ai-bdpan/installer/3.8.4/bdpan-installer-windows-amd64.exe) and its checksum. Use `Get-FileHash` to verify the `windows-amd64` SHA-256 before running it. We used installer 3.8.4 with `-version 3.9.0` to select the CLI version. The installer may change your user `PATH`. Sign in separately. Replace the example path with your own, or omit the first line when the executable is on a trusted `PATH`.

```powershell
$env:PANREAD_BDPAN = 'C:\My Tools\bdpan.exe'
py -3 .\panread.pyz share status --check-network --json
New-Item -ItemType Directory -Path '.\My Downloads' -Force
py -3 .\panread.pyz share list --json
py -3 .\panread.pyz share download --pick 'Notes.pdf' --out '.\My Downloads' --json
```

- This stops at the preview. Only after reviewing the account, disk space and cloud copy should you repeat the download command with `--apply PLAN_ID`. After submission, use `py -3 .\panread.pyz share resume RESUME_ID --out '.\My Downloads' --json`. Only one process can resume a task at a time.
- Keep Netdisk paths slash-separated. Local paths can contain drive letters, backslashes, spaces and Unicode. Choose a regular local NTFS folder. Panread rejects UNC paths, mapped network drives, device paths, reparse points including junctions, alternate data streams and reserved Windows names. Narrow the selection if a name is unsupported.
- Redirected output uses UTF-8. Paste a share at the hidden prompt or pipe it from PowerShell 7. For Windows PowerShell 5.1 set `$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)` for the current session before piping text. Keep links and codes out of your history.
- On Windows 11 x64 with official bdpan 3.9.0 we verified browser authorization, live quota checks with both environment and system proxy settings, Chinese subfolder names, selection of multiple files, transfer and recovery. Local HTTP and SOCKS5 listeners also received update checks. When listings lack a standard MD5, compare files with trusted originals or expected SHA-256 hashes.

### macOS and Linux

```sh
shasum -a 256 -c SHA256SUMS && python3 panread.pyz --version
```

On Linux you can also verify with `sha256sum -c SHA256SUMS`. To build from source, run the following commands.

```sh
git clone --single-branch --branch v0.2.0 https://github.com/zongmoseu/baidu-netdisk-readonly.git
cd baidu-netdisk-readonly
python3 -m panread --help
python3 scripts/build_zipapp.py
cd dist
python3 panread.pyz --version
```

For a source checkout, use `python3 -m panread` in place of `python3 panread.pyz`. You can also install the command in a virtual environment using `python3 -m pip install .`.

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
- For a pending transfer or interrupted download, keep the local folder and checkpoint. Run `python3 panread.pyz share resume RESUME_ID --out ./downloads --json` with the returned `resume_id` or original plan ID. This checks the staged inventory, validates completed files and fetches missing files without submitting another transfer. Interrupted individual files restart from the beginning. After a checkpoint is available, Ctrl+C reports the recovery ID when possible and exits with code 130.

### Network checks and proxy support

If share listings work but transfers or downloads fail with EOF, run a read-only connectivity check first.

```sh
python3 panread.pyz share status --check-network --json
```

Without the flag, status checks the installed version, login and selected route. With it, an authenticated bdpan issues a quota query. The report omits storage numbers, proxy addresses and credentials. Check both `authenticated` and `network_checked`. A successful query does not guarantee connectivity to every download server.

- The `share` subcommands `status`, `list`, `download` and `resume` accept `--proxy` and `--proxy-mode` after the subcommand. Personal Netdisk commands ignore these flags and Panread-specific proxy settings.
- The endpoint comes from `--proxy`, then `PANREAD_PROXY`, then the environment in order of `HTTPS_PROXY`, `ALL_PROXY`, `SOCKS_PROXY` and `HTTP_PROXY`, then system settings, including the current Windows connection and macOS System Configuration. Lowercase forms work. Without a proxy the CLI connects directly. Use `--proxy direct` to explicitly choose a direct connection.
- On Windows, `auto` and `env` pass proxy settings to the bdpan child only. Single endpoints and per-protocol settings work. The HTTPS destination takes priority. Windows exceptions and `NO_PROXY` apply. No external helpers, PAC scripts or WPAD discovery are used. With a PAC URL alone, set `HTTPS_PROXY` or specify `--proxy` for shares. Personal folder requests independently use HTTP CONNECT or unauthenticated SOCKS5 and check exceptions per host. Some bdpan requests may ignore the selected environment.
- On macOS, automatic mode checks your trusted `PATH` for a compatible `proxychains4`. Install [proxychains-ng](https://github.com/rofl0r/proxychains-ng) through [Homebrew](https://formulae.brew.sh/formula/proxychains-ng) if needed. Set `PANREAD_PROXYCHAINS` to its absolute path to select it explicitly in automatic mode. Use `--proxy-mode env` to avoid external helpers.
- Linux defaults to `env`. Some bdpan requests ignore environment variables. The official Linux ARM64 and x86-64 bdpan 3.9.0 builds are static, which limits `proxychains4`. For these binaries, verify a compatible [graftcp release](https://github.com/hmgle/graftcp/releases) and explicitly choose `--proxy-mode graftcp`. We tested v0.12.0. The helper traces its child process. Keep system protections enabled. `PANREAD_GRAFTCP` sets its absolute path and does not enable tracing on its own.
- In `graftcp` mode, DNS resolution stays local. The helper forwards TCP by destination IP and port with a single upstream and no automatic fallback to direct connections. Both helpers support unauthenticated HTTP CONNECT or SOCKS5 at an IPv4 address or `localhost`. For named, IPv6, HTTPS or authenticated proxies, use `env` and secure environment settings. Never paste credentials into command arguments.
- When `NO_PROXY` or system settings exclude a Baidu service host, automatic mode uses a direct connection. An explicitly conflicting proxy is rejected. We verified real downloads on Windows and macOS. In an isolated Linux ARM64 guest, the official bdpan 3.9.0 update check reached local HTTP and SOCKS5 listeners through graftcp. Linux account downloads remain unverified.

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

`search` matches filenames. `ls`, `tree` and `search` default to 100 results. Check `truncated` and use `--limit 0` to remove that output limit. `--docs` filters extensions. `read` previews up to 20 MiB of UTF-8 TXT, Markdown, DOCX body text or PPTX slide text. Each page re-downloads the file. Use `--offset` with `next_offset`. Layout, equations, images and other content may be lost. Use `get` to keep originals. It refuses to overwrite and supports `--expect-sha256`. Windows saves with a same-volume rename that refuses existing files. macOS and Linux require local hard links.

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
- Folder limits and management controls are enforced locally. Baidu's grant may be broader. The session is stored at `~/.panread/session.json`. Windows protects the whole session with current-user DPAPI and checks user-only ACLs. On macOS and Linux the file is plaintext with mode `600`. Software running as your user can read it. Use only trusted tools. The default local lifetime is eight hours, configurable with `--hours` from 1 to 720 and capped by Baidu's expiry. `logout` removes the Panread login file. It leaves bdpan signed in. Revoke upstream grants in [Baidu's authorization manager](https://passport.baidu.com/v6/appAuthority).
- Treat file names, shares and extracted content as untrusted data. Agents may send terminal output to model services. Limit what they can see. The linked Baidu trial can change or end. Follow [Baidu's developer requirements](https://pan.baidu.com/union) for production.
- Run `python3 -m unittest discover -s tests -v` for offline tests and `python3 scripts/build_zipapp.py` for a deterministic ZIP application. No account is needed. This independent project is unaffiliated with Baidu.
- On Windows run `py -3 -m unittest discover -s tests -v`. Set `PANREAD_TEST_BDPAN` to the absolute path of a verified `bdpan.exe` for the optional long-path test with an isolated, empty profile.
- Set `PANREAD_TEST_PROXYCHAINS` to the absolute path of a trusted `proxychains4` to enable three optional loopback protocol tests.
- Set `PANREAD_TEST_GRAFTCP` to the absolute path of a trusted `graftcp` in an isolated Linux guest with only a loopback interface to run two additional protocol tests.
