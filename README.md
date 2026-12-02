# ComfyUI-Save-With-IP

提交任务时记录客户端 IP，并把它加到最终保存文件名的前面。预览图和临时文件不加。

## 安装

将本目录放在 `custom_nodes/ComfyUI-Save-With-IP/`，重启一次 ComfyUI。本插件没有配置文件。

## 文件名

只改文件名最后一段，目录保持不变。例如前缀 `line3/000000300` 会存成 `line3/127.0.0.1_000000300`。已经带有同一 IP 前缀的文件名不会再加一次。

只要保存节点调用 ComfyUI 的保存路径函数，就会带上 IP，不限于原生 `SaveImage`。不走这个函数的节点仍然按原文件名保存。

## 任务日志

`POST /prompt` 和 `POST /api/prompt` 成功入队后，在插件目录的 `log.log` 追加一行 JSON，记录 UTC 时间 `timestamp`、响应中的任务 ID `prompt_id` 和按下述规则处理的 `client_ip`，例如：

```json
{"timestamp": "2026-12-02T08:00:00+00:00", "prompt_id": "task-id", "client_ip": "127.0.0.1"}
```

提交失败不写日志；此记录表示成功入队，不表示执行完成。写入失败时只输出警告，不影响提交响应。

## 客户端 IP

优先取请求头 `X-Forwarded-For` 的第一段，否则使用连接对端 `request.remote`。`::1` 记为 `127.0.0.1`，地址里的 `:` 换成 `_`，取不到时记为 `unknown`。

经 Nginx 等反代访问时，请由代理覆盖该头，不要沿用客户端自己传来的值，否则调用方可以伪造 IP：

```nginx
proxy_set_header X-Forwarded-For $remote_addr;
```
