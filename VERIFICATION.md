# Panread v0.2.0 实测记录

[正式版下载](https://github.com/zongmoseu/baidu-netdisk-readonly/releases/tag/v0.2.0) · [使用说明](README.md) · [安全说明](SECURITY.md)

## 真实账号下载

| 环境 | 实际操作 | 核对结果 |
| --- | --- | --- |
| Windows 11 x64，官方 bdpan 3.9.0 | 通过浏览器授权，分别用环境代理和系统代理查询容量。进入公开分享的中文子目录，选择两个文件转存到网盘并下载。中断后用原编号恢复 | 两个文件均下载成功，与发布方原件逐字节一致 |
| macOS，官方 bdpan 3.9.0 | 分别通过系统 HTTP 代理和手动 SOCKS5 代理，从已有网盘副本下载同一公开样例。修改本地测试文件后复验 | 两次下载均为 4,972 字节，MD5 和 SHA-256 与预期一致。再次校验时拒绝覆盖被修改的文件 |
| Linux x86-64，官方 bdpan 3.9.0 | 在仅经带认证 HTTP 环境变量代理联网的容器中，完成官方安装器 SHA-256 校验、OAuth 授权、`share status --check-network`（容量查询）和 4 层中文目录的 `share list`（321 个文件）；随后复测 `share download` 与 `bdpan ls` | 授权、容量查询和多层分享列表均通过 `env` 模式成功。`bdpan ls`（`scene: mkdir check`）忽略 `HTTPS_PROXY` 直接解析 DNS 并失败，`share download` 停在 `unverified` 未完成下载；`graftcp` 0.12.0 模式按预期拒绝带认证的 HTTP 代理 |

Windows 下载结果由在该电脑上执行测试的维护者确认，详细范围见 [Windows 提交记录](https://github.com/zongmoseu/baidu-netdisk-readonly/commit/c84296642d054ef7b78d20ed2643d3c9552d0b82)。发布复核时没有在 Windows 上重跑真实账号下载。macOS 复核使用已有副本，没有再次发起转存。

## Windows 中断修复

在 `v0.2.0-alpha.4` 中，如果按 Ctrl+C 的时机恰好落在 `bdpan.exe` 启动期间，子进程可能在临时目录被清理后继续写入。`v0.2.0` 在取得子进程句柄后处理中断，等待进程退出再清理。超时也会等待子进程退出。

- 原生 Windows 测试覆盖进程启动时中断、等待退出、超时、启动失败和信号处理恢复。
- macOS 和 Linux 的发布测试用真实本地子进程模拟 Windows 中断处理，覆盖启动期间收到中断、终止时再次中断、超时、启动失败和自定义处理函数。Windows 专用的系统调用测试只在对应系统上运行。
- 从旧版恢复时，保留原下载目录和恢复编号。用 `share resume` 复验已完成文件并补齐缺失文件。单个未完成文件会从头下载。不要重复提交转存。

## 自动测试与发布复核

| 测试环境 | 通过 | 跳过 | 失败 |
| --- | ---: | ---: | ---: |
| macOS，Python 3.9 | 136 | 19 | 0 |
| macOS，Python 3.12 | 136 | 19 | 0 |
| Alpine Linux ARM64，Python 3.14，普通用户 | 138 | 17 | 0 |
| Debian Linux x86-64，Python 3.13，普通用户 | 133 | 22 | 0 |

每个环境发现 155 项测试。前三组都跳过了 17 项原生 Windows 测试，macOS 另跳过 2 项仅供隔离 Linux 环境运行的代理测试。前三组构建的单文件包逐字节一致；Debian Linux x86-64 另跳过依赖外部工具的 5 项测试（3 项 proxychains + 2 项隔离回环 graftcp）。

- **Linux**　测试环境只有回环网卡。官方 bdpan 3.9.0 的更新检查经 graftcp 0.12.0 到达本地 HTTP 和 SOCKS5 测试代理，尚未使用真实账号下载。另有 Linux x86-64 真实账号容器测试（带认证 HTTP 代理）：`bdpan 3.9.0` 的 `login`、`quota`、`transfer list` 可经环境变量代理成功，但 `bdpan ls`（`scene: mkdir check`）会忽略 `HTTPS_PROXY` 直接请求 DNS；在带认证代理环境中，`graftcp` 模式仍按设计拒绝转发，因此 `share download` 尚需在直连或免认证代理环境完成 Linux 真实账号下载复验。
- **升级**　在隔离的本地目录中用原版 `v0.1.0` 生成模拟只读登录，升级后仍可读取。尝试执行新建和删除操作时，客户端按只读权限拒绝执行，旧登录文件未改变。
- **写入范围**　真实账号验证包含 Windows 分享转存。个人目录的新建、上传、复制、移动、改名和删除仅用模拟数据验证。删除仍需本人单独确认。

## 本地复测

在 `v0.2.0` 源码目录运行以下命令。Windows 可将 `python3` 换成 `py -3`。

```sh
python3 -m unittest discover -s tests -v
python3 scripts/build_zipapp.py
python3 -I -S dist/panread.pyz --version
```

基础测试不需要百度账号。外部代理工具和官方客户端测试按[使用说明](README.md)中的环境变量选择启用。测试环境不同，跳过数量也会不同。检查单文件包时，请使用同一发布页中的 `SHA256SUMS`。
