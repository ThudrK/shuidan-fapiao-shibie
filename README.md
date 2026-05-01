# 回单与税票批量识别

这是一个精简版 Flask OCR 工具，参考 `invoice2contract` 的腾讯云 API v3 签名、账号轮换和上传处理方式，但删除了合同模板、Excel 生成和模板管理功能。

## 功能

- 一次上传多个图片或 PDF 文件。
- 银行回单和增值税发票统一使用腾讯云 `RecognizeGeneralInvoice` 通用票据识别（高级版）接口识别。
- 每个识别出的票据返回一行；PDF 使用接口多页识别能力，默认最多返回前 30 页。
- 结果字段包括：转账日期、金额、付方公司名称、收款公司名称、开票日期。
- 页面支持一键复制识别结果，复制内容为制表符分隔文本，可直接粘贴到表格。

每个文件只调用一次通用票据识别接口。系统会按 `api.csv` 中的多个腾讯云账号轮询调用，避免一直使用同一个密钥。
每个账号会独立限速，默认 `OCR_ACCOUNT_QPS_LIMIT=4`，即单个 `SecretId` 每秒最多发起 4 次 OCR 请求。

通用票据识别接口参考：<https://cloud.tencent.com/document/product/866/90802>

## 安装

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 配置

在 `api.csv` 中填入腾讯云凭证：

```csv
SecretId,SecretKey
你的SecretId,你的SecretKey
```

应用配置在 `config.json` 中：

- `APP_SECRET_KEY`：生产环境建议设置为固定随机值，不要留空。
- `APP_PORT`：默认 `5004`。
- `MAX_FILE_MB`：单个文件大小上限。
- `MAX_TOTAL_UPLOAD_MB`：单次请求总大小上限。
- `MAX_PDF_PAGES`：每个 PDF 最多返回页数，腾讯云接口最多支持 30 页。
- `OCR_ACCOUNT_QPS_LIMIT`：每个腾讯云账号的 OCR 调用频率上限，默认 4 QPS。
- `DAILY_LIMIT`：同一 IP 每日批量识别请求次数。

## 启动

开发环境：

```bash
python app.py
```

默认访问：

```text
http://127.0.0.1:5004
```

当前项目和你现有 Flask 项目保持一致，`python app.py` 会使用 gevent `pywsgi.WSGIServer` 启动。Supervisor 示例：

```ini
[program:shuidan_fapiao_shibie]
command=/mnt/flask/venv/bin/python app.py
directory=/mnt/flask/shuidan-fapiao-shibie
autostart=true
autorestart=true
stderr_logfile=/var/log/shuidan_fapiao_shibie.err.log
stdout_logfile=/var/log/shuidan_fapiao_shibie.out.log
```

服务器部署时需要把 `api.csv` 放到项目根目录。该文件包含腾讯云密钥，已被 `.gitignore` 忽略，不应提交到代码仓库。
