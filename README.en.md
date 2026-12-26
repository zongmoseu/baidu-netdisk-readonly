# Panread

[中文文档](README.md) · [Security](SECURITY.md) · [MIT](LICENSE)

A read-only Baidu Netdisk CLI for people and AI agents. Choose one directory, list or search its contents, preview supported text, and download individual originals. The program uses Python's standard library and has no model integration or cloud write commands.

## Quick start

Use a trusted personal computer with macOS or Linux and Python 3.9 or later. Prefer a supported Python release. The live verification was performed on macOS.

**Single file.** Download [panread.pyz](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/latest/download/panread.pyz) and [SHA256SUMS](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/latest/download/SHA256SUMS) into an empty directory. Run `shasum -a 256 -c SHA256SUMS` there and use `python3 panread.pyz` in place of `python3 -m panread` below. To build the same source-only ZIP application locally, run `python3 scripts/build_zipapp.py` in the source checkout.

**From source**

```sh
git clone https://github.com/zongmoseu/baidu-netdisk-readonly.git
cd baidu-netdisk-readonly
python3 -m panread --help
python3 -m panread login --root '/Example'
```

Replace `/Example` with an existing absolute directory in your Netdisk. Selecting the entire disk is disabled. The CLI prints a loopback URL that expires after ten minutes.

1. Open the loopback page on the same machine. Follow its link to [Baidu's personal trial instructions](https://github.com/baidu-netdisk/mcp/blob/main/README.md#21-发起授权请求) and use the official authorization link in section 2.1. Check the app, account, and requested permissions.
2. If you agree, copy the complete success URL into **only the password field on your local loopback page**. It contains a credential. Never paste it into chat, terminal history or an issue. Submit the form, close the tabs, and replace the contents of your clipboard.
3. Use `status` to verify the folder. Paths in all subsequent commands are relative to this folder. The examples below are fictional.

```sh
python3 -m panread status --json
python3 -m panread ls --json
python3 -m panread tree 'Notes' --docs --limit 25 --json
python3 -m panread search 'report' 'Notes' --json
python3 -m panread read 'Notes/report.docx' --max-chars 2000 --json
python3 -m panread get 'Notes/report.pdf' --out ./downloads --json
python3 -m panread logout
```

The primary UI and error messages are in Chinese. The JSON field names are English. For an optional console command, install with `python3 -m pip install .` inside a virtual environment and use `panread`.

## Limits and permissions

- Directory restrictions and read-only behavior are enforced by this client. The OAuth grant may be broader. Anyone with access to the same OS account, including an unrestricted local agent, could read the credential.
- The token is stored in plaintext in `~/.panread/session.json` with mode `600`. Local use expires after eight hours by default. The `--hours` option accepts 1 through 720, capped by the service's own lifetime. Expiration does not erase the file. `logout` removes the local file. To revoke the grant, use [Baidu's authorization manager](https://passport.baidu.com/v6/appAuthority).
- The linked Baidu personal authorization route is a limited trial. It can change or stop working. For production use, follow [Baidu's developer requirements](https://pan.baidu.com/union). This community project has no affiliation with Baidu.
- `search` matches filenames. `ls`, `tree` and `search` default to 100 results. Check `truncated`. Use `--limit 0` to remove the output limit. `--docs` is an extension filter.
- `read` downloads a file of up to 20 MiB to memory. It previews UTF-8 TXT and Markdown, DOCX body text, and PPTX slide text. Follow `next_offset` with `--offset` for subsequent pages. Each request fetches the file again. Images, layout, equations, comments, notes and other objects can be omitted. There is no OCR. For PDF or fidelity-sensitive material, use `get`.
- `get` refuses existing targets and needs local hard-link support. It checks the byte count and a standard MD5 if supplied, and reports the calculated SHA-256. Use `--expect-sha256` with an independently trusted hash for verification.
- Treat file names and extracted text as untrusted input. An agent's terminal output may be sent to its model provider. Share only the minimum data you are authorized to process.

Run `python3 -m unittest discover -s tests -v` for the offline test suite. No live account is needed.
