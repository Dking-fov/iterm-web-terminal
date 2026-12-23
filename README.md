# iTerm Web Terminal

把 macOS 上的 iTerm2 会话变成手机和浏览器可访问的对话式终端：侧边栏管理 Tab，命令以聊天消息形式发送和展示，并支持工作目录显示、Tab 补全、登录密码与 IP 锁定。

> 适合在同一局域网内临时用手机查看或操作 Mac 终端。服务拥有当前用户的 shell 执行权限，请勿暴露到公网。

## 功能特性

- 按 iTerm2 窗口、Tab、分屏会话组织侧边栏，手机端为抽屉式导航。
- 对话式命令输入与输出展示，支持退出码、运行状态、输出复制。
- 输入框上方实时显示当前会话工作目录。
- 桌面端按 `Tab` 或手机端点“Tab 补全”，补全：
  - `PATH` 中的可执行文件；
  - 当前目录下的文件和目录；
  - 常见 shell 命令。
- 支持新建 Tab、在 iTerm2 中原生激活、查看当前屏幕、发送 `Ctrl-C`、`Esc`、方向键和回车。
- 密码登录与签名 Cookie 会话，支持明文密码或 SHA-256 密码哈希。
- 同一 IP 连续密码错误分级锁定：
  - 第 1 次：锁定 5 分钟；
  - 第 2 次：锁定 10 分钟；
  - 第 3 次：永久锁定。
- 锁定状态持久化，可通过命令行手动解除。
- 默认启用自签名 HTTPS，适合局域网手机访问。
- 仅依赖 Python 与官方 `iterm2` 包，不需要 Node.js 构建。

## 环境要求

- macOS
- [iTerm2](https://iterm2.com/) 3.x（已在 iTerm2 `3.7.11beta1` 验证）
- Python 3.9+
- iTerm2 → **Settings → General → Magic → Enable Python API**

## 快速开始

```bash
git clone https://github.com/Dking-fov/iterm-web-terminal.git
cd iterm-web-terminal

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp config.example.json config.json
# 编辑 config.json，修改密码

python server.py
```

也可以在 Finder 中双击：

```text
启动网页终端.command
```

首次启动时脚本会创建 `.venv` 并安装依赖。

启动后终端会输出：

```text
本机访问：https://127.0.0.1:8787/
手机访问：https://<局域网 IP>:8787/
```

手机和电脑连接同一 Wi-Fi，打开手机地址并输入密码。首次访问自签名证书时，在 Safari 中选择“显示详细信息 → 仍要访问”。

打开本机页面后，也可以点击右上角二维码按钮，用手机扫码访问。

## 配置文件

配置文件为项目根目录的 `config.json`：

```json
{
  "password": "change-me",
  "session_days": 7
}
```

- `password`：登录密码。
- `session_days`：登录 Cookie 有效天数。

如果不想保存明文密码，可以使用 SHA-256：

```json
{
  "password_sha256": "你的密码 SHA-256 十六进制值",
  "session_days": 7
}
```

生成密码哈希：

```bash
python3 -c 'import hashlib; print(hashlib.sha256("你的密码".encode()).hexdigest())'
```

修改密码后重启服务，已有登录会话会因密码指纹变化而失效。

## IP 锁定与解锁

锁定记录保存在：

```text
~/.iterm-web-terminal/login-lockout.json
```

手动解锁指定 IP：

```bash
python server.py --unlock-ip 192.168.1.20
```

清空全部锁定记录：

```bash
python server.py --unlock-all
```

## 常用启动参数

```bash
# 指定端口
python server.py --port 9000

# 使用 HTTP（仅建议完全可信网络）
python server.py --http

# 使所有登录会话签名密钥失效
python server.py --rotate-session-secret
```

## 工作原理

服务通过 iTerm2 Python API：

1. 枚举窗口、Tab、会话、TTY、当前目录和前台任务；
2. 向指定会话写入命令；
3. 在命令前后插入临时标记；
4. 轮询 iTerm 屏幕内容并提取命令输出；
5. 通过本地 HTTP/Web JSON 接口提供给浏览器。

前端是无构建步骤的原生 HTML、CSS 和 JavaScript。

## 使用限制

这不是完整的 PTY/WebSocket 终端流代理，而是“命令 + 屏幕文本”的对话式封装：

- 适合 `ls`、`git status`、`tail`、构建脚本等普通命令。
- `vim`、`top`、`claude` 等全屏 TUI 程序不能完美转换为聊天气泡，建议使用“原始屏幕”和快捷按键，或点击“在 iTerm 打开”回到原生终端。
- 超长输出如果把开始标记挤出 iTerm 可见区域，只能读取当前可见屏幕。
- SSH 到远端主机的会话可以发送命令，但远端目录不能使用本机文件系统补全。
- Tab 补全主要面向本地 zsh/POSIX 路径和 `PATH` 命令，不等价于完整的 zsh `compinit` 补全系统。

## 安全建议

- 务必修改默认密码，使用足够长的随机密码。
- 只在可信局域网运行，不要把端口转发到公网。
- 不需要手机访问时可绑定回环地址：

  ```bash
  python server.py --host 127.0.0.1
  ```

- 登录 Cookie 为 HttpOnly、SameSite=Lax；HTTPS 模式下带 Secure 属性。
- 服务可以操作你的终端和文件，请像保护 SSH 私钥一样保护配置文件与访问地址。

## 项目结构

```text
iterm-web-terminal/
├── server.py                 # HTTP 服务、iTerm API、登录、补全和锁定逻辑
├── static/
│   └── index.html            # 移动端优先的单页前端
├── config.example.json      # 配置示例
├── requirements.txt
├── 启动网页终端.command
└── README.md
```

运行时生成的证书、会话密钥和锁定记录位于：

```text
~/.iterm-web-terminal/
```

## 开发检查

```bash
python3 -m py_compile server.py
```

前端为单文件页面，可直接修改 `static/index.html` 后刷新浏览器。

## License

[MIT](LICENSE)
