# Send to Kindle CSV 流程

## 0) 先配置 `config.yaml`

编辑 `config.yaml`：

```yaml
smtp:
  host: smtp.gmail.com
  port: 465
  user: your_email@gmail.com
  pass: your_app_password

sender: your_email@gmail.com
kindle_to: your_name_xxx@kindle.com
```

说明：
- `sender` 必须在 Amazon 的 `Approved Personal Document E-mail List` 里。
- 如果不想把密码写入文件，可以留空 `smtp.pass`，运行时输入，或使用环境变量 `KINDLE_SMTP_PASS`。

## 1) 生成待校对 CSV

```bash
./kindle_pipeline.py scan --root books --csv kindle_books.csv
```

会生成 `kindle_books.csv`，字段含义：
- `enabled`: `1` 表示上传，`0` 表示跳过
- `file_path`: 相对路径（不要改错）
- `file_name`: 文件名
- `title`: 书名（可手工改）
- `author`: 作者（可手工改）
- `status`: 上传结果（脚本自动写）
- `last_error`: 失败原因（脚本自动写）

## 2) 手工编辑 CSV

建议只改这几列：
- `enabled`
- `title`
- `author`

## 3) 演练上传（不真实发送）

```bash
./kindle_pipeline.py upload \
  --root books \
  --csv kindle_books.csv \
  --config config.yaml \
  --rewrite-epub-metadata \
  --dry-run
```

## 4) 一键上传

```bash
./upload_kindle.sh books kindle_books.csv config.yaml
```

或直接：

```bash
./kindle_pipeline.py upload \
  --root books \
  --csv kindle_books.csv \
  --config config.yaml \
  --rewrite-epub-metadata
```

可选：命令行参数会覆盖 `config.yaml`（例如 `--smtp-port 465`）。

## 常见问题

- 如果报 `File not found`，通常是你改坏了 `file_path`。
- 如果 SMTP 登录失败，检查邮箱是否开启 SMTP 或应用专用密码。
- 如果 Kindle 收不到，检查 Amazon 后台是否已批准发件邮箱。
- 如果出现 `Connection unexpectedly closed`，重跑同一命令即可；脚本会自动跳过 `status=sent`，只处理未成功项。
