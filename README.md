# su30mk2 MCP server

给 Gemini app 用的自定义 MCP 服务器：shell + 文件 + 联网抓取，跑在 NameOcean
免费服务器（Rocky Linux 10，1 核 1G）的 Docker 容器里，域名
`su30mk2.anthr0p1c.xyz`，nginx 反代到容器 `127.0.0.1:8000`。

纯 Python 标准库单文件实现（`server.py`），无第三方依赖。OAuth 2.0 保护，
支持 Dynamic Client Registration 和 PKCE S256，Gemini 自定义连接器可直接走
标准流程。客户端与 token 持久化在工作区的 `.mcp_state.json`。

## 工具

- `shell_exec` — 在工作区执行 shell 命令（timeout 默认 60s，最大 300s，输出截断 20000 字符）
- `read_file` / `write_file` / `list_dir` — 工作区内文件操作，防路径穿越
- `fetch_url` — 抓取 http(s) URL，返回状态码和正文（截断）

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `MCP_PASSWORD` | OAuth 授权页密码，必填，自己设一个强的，不要写进代码 |
| `BASE_URL` | 公开地址，默认 `https://su30mk2.anthr0p1c.xyz` |
| `PORT` | 监听端口，默认 8000 |
| `WORKSPACE` | 工作区目录，默认 `/workspace` |

## 部署（服务器上）

```bash
# 把本目录传到服务器后
cd gemini-mcp
docker build -t su30mk2-mcp .
mkdir -p /root/workspace
docker run -d --name su30mk2-mcp --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -e MCP_PASSWORD='换成你的强密码' \
  -e BASE_URL=https://su30mk2.anthr0p1c.xyz \
  -v /root/workspace:/workspace \
  --memory=512m \
  su30mk2-mcp
```

nginx 把域名反代到 `127.0.0.1:8000` 即可（NameOcean 的负载均衡已处理
HTTPS 证书，容器只监听 HTTP）。注意反代要透传 `Authorization` 头，默认
`proxy_pass` 就行，不要加会剥掉请求头的配置。

更新代码后重新 build 并 `docker rm -f su30mk2-mcp` 再 run；工作区和
`.mcp_state.json` 在挂载卷里，不受影响，已授权的客户端不用重新登录。

## 连接 Gemini app

1. 浏览器打开 gemini.google.com（手机浏览器也可以，Gemini 手机 app 内不能加）
2. 左侧 **Customize** → **Connectors** → **+ Custom**
   （有些账号在 Settings → Connected Apps → Custom apps → Add a custom app）
3. MCP Server URL 填 `https://su30mk2.anthr0p1c.xyz/mcp`，点 Next
4. 勾选同意风险提示，点 Connect，会跳到本服务器的授权页，输入
   `MCP_PASSWORD` 点 Authorize
5. 回到 Gemini 点 Connect 完成。之后聊天里输入 `@` 选中这个连接器，
   Gemini 就能调用 shell / 文件 / 抓取工具了

要求：个人 Google 账号、已满 18 岁、Gemini History（Keep Activity）开启；
自定义连接器目前以美国/英文账号为主，其他地区可能还没开放，找不到
+ Custom 就是账号还没轮到。

## 安全提醒

- `shell_exec` 等于把这台机的 shell 交给 Gemini，密码务必强且只自己用
- 容器以 root 运行、工作区挂载在宿主机目录，Gemini 能改工作区里所有文件；
  别往工作区放重要凭据
- 免费机规格小（1G 内存），跑重活会慢，`--memory=512m` 是给系统留余量
