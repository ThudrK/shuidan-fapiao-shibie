import base64
import csv
import hashlib
import hmac
import json
import os
import re
import time
import traceback
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.client import HTTPSConnection
from threading import Lock


GENERAL_INVOICE_ACTION = "RecognizeGeneralInvoice"
TENCENT_OCR_BASE64_LIMIT_BYTES = 10 * 1024 * 1024
TAX_INVOICE_TYPES = {3, 11, 16}
TAX_INVOICE_SUBTYPE_HINTS = (
    "Vat",
    "InvoiceFull",
)


def clean_text(value):
    if value is None:
        return ""
    normalized = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", " ", normalized).strip()


def normalize_field_name(value):
    return clean_text(value).replace(" ", "")


def normalize_date(value):
    text = clean_text(value)
    if not text:
        return ""

    match = re.search(r"(\d{4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})", text)
    if match:
        year, month, day = [int(part) for part in match.groups()]
        return f"{year:04d}-{month:02d}-{day:02d}"

    match = re.search(r"(\d{4})(\d{2})(\d{2})", text)
    if match:
        year, month, day = [int(part) for part in match.groups()]
        return f"{year:04d}-{month:02d}-{day:02d}"

    return text


def normalize_amount(value):
    text = clean_text(value)
    if not text:
        return ""

    cleaned = text.replace(",", "").replace("￥", "").replace("¥", "")
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        return text

    try:
        amount = Decimal(match.group(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return text
    return f"{amount:,.2f}"


def first_non_empty(*values):
    for value in values:
        cleaned = clean_text(value)
        if cleaned:
            return cleaned
    return ""


def _first_value(items, exact_names=None, name_patterns=None, excluded_name_patterns=None):
    exact_names = {normalize_field_name(name) for name in exact_names or []}
    name_patterns = name_patterns or []
    excluded_name_patterns = excluded_name_patterns or []

    normalized_items = []
    for item in items or []:
        name = normalize_field_name(item.get("Name"))
        value = clean_text(item.get("Value"))
        if not name or not value:
            continue
        if any(re.search(pattern, name) for pattern in excluded_name_patterns):
            continue
        normalized_items.append((name, value))

    for name, value in normalized_items:
        if name in exact_names:
            return value

    for name, value in normalized_items:
        if any(re.search(pattern, name) for pattern in name_patterns):
            return value

    return ""


def _has_any_value(data, keys):
    return any(clean_text(data.get(key)) for key in keys)


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


class TencentOcrService:
    RETRYABLE_ERROR_CODES = {
        "AuthFailure.SecretIdNotFound",
        "AuthFailure.SignatureFailure",
        "RequestLimitExceeded",
        "ResourceUnavailable.ChargeStatusException",
    }

    def __init__(
        self,
        api_status_timeout_seconds,
        ocr_api_timeout_seconds,
        refresh_interval_seconds,
        per_account_qps=4,
    ):
        self.api_status_timeout_seconds = api_status_timeout_seconds
        self.ocr_api_timeout_seconds = ocr_api_timeout_seconds
        self.refresh_interval_seconds = refresh_interval_seconds
        self.per_account_qps = max(1, int(per_account_qps or 1))
        self.min_account_call_interval_seconds = 1.0 / self.per_account_qps
        self.api_accounts = []
        self.current_api_account_index = 0
        self.last_api_check_time = 0
        self._account_lock = Lock()
        self._check_lock = Lock()
        self._rate_limit_lock = Lock()
        self._next_allowed_call_times = {}

    def load_api_credentials(self, filepath):
        accounts = []
        try:
            with open(filepath, mode="r", encoding="utf-8-sig") as infile:
                reader = csv.DictReader(infile)
                for row in reader:
                    if row.get("SecretId") and row.get("SecretKey"):
                        accounts.append({
                            "SecretId": row["SecretId"].strip(),
                            "SecretKey": row["SecretKey"].strip(),
                            "status": "unchecked",
                            "usage_info": "N/A",
                        })
            if not accounts:
                print("警告：未找到任何有效的API账户信息。")
            else:
                print(f"成功加载了 {len(accounts)} 个API账户。")
        except FileNotFoundError:
            print(f"错误：未找到API凭证文件 '{filepath}'。OCR功能将不可用。")
        except Exception as exc:
            print(f"加载 '{filepath}' 时发生错误: {exc}")

        with self._account_lock:
            self.api_accounts = accounts
            self.current_api_account_index = 0

    def refresh_if_needed(self, force=False):
        now = time.time()
        if not force and now - self.last_api_check_time <= self.refresh_interval_seconds:
            return

        with self._check_lock:
            now = time.time()
            if force or now - self.last_api_check_time > self.refresh_interval_seconds:
                self.check_api_accounts()
                self.last_api_check_time = now

    def has_valid_accounts(self):
        with self._account_lock:
            return any(account.get("status") == "valid" for account in self.api_accounts)

    def check_api_accounts(self):
        with self._account_lock:
            accounts = [account.copy() for account in self.api_accounts]

        if not accounts:
            return

        print("--- 开始检查API账户有效性 ---")
        for index, account in enumerate(accounts, 1):
            secret_id = account["SecretId"]
            secret_key = account["SecretKey"]
            service = "cvm"
            host = "cvm.tencentcloudapi.com"
            version = "2017-03-12"
            action = "DescribeInstances"
            payload = json.dumps({"Limit": 1})

            try:
                headers = self._generate_tencent_api_v3_headers(
                    service,
                    host,
                    action,
                    version,
                    payload,
                    secret_id,
                    secret_key,
                )
                conn = HTTPSConnection(host, timeout=self.api_status_timeout_seconds)
                conn.request("POST", "/", body=payload.encode("utf-8"), headers=headers)
                response = conn.getresponse()
                resp_body = json.loads(response.read().decode("utf-8"))
                conn.close()

                if "Response" in resp_body and "Error" in resp_body["Response"]:
                    error_code = resp_body["Response"]["Error"].get("Code", "Unknown")
                    if "AuthFailure" in error_code:
                        account["status"] = "invalid"
                        account["usage_info"] = f"凭证无效 ({error_code})"
                    else:
                        account["status"] = "valid"
                        account["usage_info"] = "凭证有效，但检查接口返回其他错误"
                else:
                    account["status"] = "valid"
                    account["usage_info"] = "凭证有效"
            except Exception as exc:
                account["status"] = "error"
                account["usage_info"] = f"检查时发生网络或未知错误: {exc}"

            print(f"账户 #{index} ({account['SecretId'][-4:]}): {account['status']} - {account['usage_info']}")

        print("--- API账户检查完成 ---")
        with self._account_lock:
            self.api_accounts = accounts
            valid_accounts = [account for account in accounts if account.get("status") == "valid"]
            self.current_api_account_index = 0 if valid_accounts else 0

    def recognize_file(self, file_path, filename, is_pdf=False, max_pdf_pages=30):
        try:
            with open(file_path, "rb") as infile:
                file_base64 = base64.b64encode(infile.read()).decode("utf-8")

            if len(file_base64.encode("utf-8")) > TENCENT_OCR_BASE64_LIMIT_BYTES:
                return [self.build_failed_row(
                    filename,
                    "",
                    "文件 Base64 编码后超过腾讯云通用票据识别 10M 限制。",
                )]

            response = self._try_general_invoice_with_failover(file_base64, is_pdf=is_pdf)
            return self.parse_general_invoice_response(response, filename, max_pdf_pages=max_pdf_pages)
        except Exception as exc:
            print(f"OCR处理过程中发生严重错误: {exc}")
            traceback.print_exc()
            return [self.build_failed_row(filename, "", f"程序内部错误: {exc}")]

    def parse_general_invoice_response(self, ocr_response, filename, max_pdf_pages=30):
        if not ocr_response:
            return [self.build_failed_row(filename, "", "通用票据 OCR 未返回结果。")]

        response_data = ocr_response.get("Response", {})
        if "Error" in response_data:
            error = response_data["Error"]
            message = f"{error.get('Code', 'Error')}: {error.get('Message', '')}"
            return [self.build_failed_row(filename, "", message)]

        mixed_items = response_data.get("MixedInvoiceItems") or []
        if not mixed_items:
            return [self.build_failed_row(filename, "", "通用票据 OCR 未识别出票据。")]

        rows = []
        for item in mixed_items:
            page = item.get("Page")
            try:
                page_number = int(page) if page else None
            except (TypeError, ValueError):
                page_number = None
            if page_number and max_pdf_pages and page_number > max_pdf_pages:
                continue
            rows.append(self.build_result_row(filename, item))

        if not rows:
            return [self.build_failed_row(filename, "", "未在页数限制内识别出票据。")]
        return rows

    def build_result_row(self, filename, item):
        page_label = str(item.get("Page") or "")
        item_code = clean_text(item.get("Code"))
        item_message = clean_text(item.get("Message"))
        doc_type = first_non_empty(item.get("SubTypeDescription"), item.get("TypeDescription"), item.get("SubType"))
        single_infos = item.get("SingleInvoiceInfos") or {}

        bank_data = self.extract_bank_slip_data(single_infos)
        invoice_data = self.extract_tax_invoice_data(single_infos, item)
        bank_has_values = _has_any_value(bank_data, ["transfer_date", "amount", "payer_company", "payee_company"])
        invoice_has_values = _has_any_value(invoice_data, ["invoice_date", "invoice_amount", "buyer_name", "seller_name"])

        row = {
            "filename": filename,
            "page": page_label,
            "document_type": doc_type or "未识别",
            "transfer_date": bank_data.get("transfer_date", ""),
            "amount": bank_data.get("amount") or invoice_data.get("invoice_amount", ""),
            "payer_company": bank_data.get("payer_company") or invoice_data.get("buyer_name", ""),
            "payee_company": bank_data.get("payee_company") or invoice_data.get("seller_name", ""),
            "invoice_date": invoice_data.get("invoice_date", ""),
            "status": "success" if bank_has_values or invoice_has_values else "failed",
            "message": "",
        }

        if row["status"] == "failed":
            row["message"] = item_message or item_code or "已识别票据，但未提取到目标字段。"
        elif bank_has_values:
            row["message"] = "已识别银行回单。" if row["amount"] else "已识别银行回单；金额未提取。"
        elif invoice_has_values:
            row["message"] = "已识别税票。"
        return row

    def extract_bank_slip_data(self, single_infos):
        bank_slip = self._get_single_invoice_payload(single_infos, "BankSlip")
        if not bank_slip:
            return {}

        common_infos = bank_slip.get("CommonBankSlipInfos") or []
        all_infos = bank_slip.get("BankSlipInfos") or []
        bank_infos = common_infos + all_infos
        if not bank_infos:
            return {}

        return {
            "transfer_date": normalize_date(_first_value(
                bank_infos,
                exact_names=["日期", "交易日期", "转账日期", "记账日期", "业务日期", "回单日期", "委托日期"],
                name_patterns=[r"(交易|转账|记账|业务|回单|委托)?日期$", r"(交易|记账|转账)时间"],
            )),
            "amount": normalize_amount(_first_value(
                bank_infos,
                exact_names=[
                    "交易金额",
                    "转账金额",
                    "汇款金额",
                    "付款金额",
                    "支付金额",
                    "实付金额",
                    "收款金额",
                    "入账金额",
                    "到账金额",
                    "人民币金额",
                    "小写金额",
                    "金额小写",
                    "借方发生额",
                    "贷方发生额",
                    "发生额",
                    "本次转账金额",
                    "金额",
                ],
                name_patterns=[
                    r"(交易|转账|汇款|付款|支付|收款|入账|到账|来账|往账|汇划|业务|结算|发生|借方|贷方|收入|支出|转入|转出|本次).{0,10}金额",
                    r"(借方|贷方)?发生额",
                    r"(人民币|小写)?金额(小写)?",
                ],
                excluded_name_patterns=[r"手续费", r"余额", r"大写"],
            )),
            "payer_company": _first_value(
                bank_infos,
                exact_names=[
                    "付款人户名",
                    "付款方户名",
                    "付款户名",
                    "付款人名称",
                    "付款方名称",
                    "付款账户名称",
                    "付方名称",
                    "付款单位",
                ],
                name_patterns=[r"付款.*(户名|名称|单位)$", r"付方.*(户名|名称|单位)$"],
                excluded_name_patterns=[r"账号", r"帐号", r"开户行"],
            ),
            "payee_company": _first_value(
                bank_infos,
                exact_names=[
                    "收款人户名",
                    "收款方户名",
                    "收款户名",
                    "收款人名称",
                    "收款方名称",
                    "收款账户名称",
                    "收方名称",
                    "收款单位",
                ],
                name_patterns=[r"收款.*(户名|名称|单位)$", r"收方.*(户名|名称|单位)$"],
                excluded_name_patterns=[r"账号", r"帐号", r"开户行"],
            ),
        }

    def extract_tax_invoice_data(self, single_infos, item):
        if not self._is_tax_invoice_item(item):
            return {}

        invoice_payload = self._find_tax_invoice_payload(single_infos)
        if not invoice_payload:
            return {}

        return {
            "invoice_date": normalize_date(first_non_empty(
                invoice_payload.get("Date"),
                invoice_payload.get("IssueDate"),
            )),
            "invoice_amount": normalize_amount(first_non_empty(
                invoice_payload.get("Total"),
                invoice_payload.get("Amount"),
                invoice_payload.get("SubTotal"),
            )),
            "buyer_name": first_non_empty(
                invoice_payload.get("Buyer"),
                invoice_payload.get("BuyerName"),
                invoice_payload.get("NameOfPurchaser"),
            ),
            "seller_name": first_non_empty(
                invoice_payload.get("Seller"),
                invoice_payload.get("SellerName"),
                invoice_payload.get("NameOfSeller"),
                invoice_payload.get("SellerCompany"),
            ),
        }

    def build_failed_row(self, filename, page, message):
        return {
            "filename": filename,
            "page": page,
            "document_type": "未识别",
            "transfer_date": "",
            "amount": "",
            "payer_company": "",
            "payee_company": "",
            "invoice_date": "",
            "status": "failed",
            "message": message,
        }

    def _get_single_invoice_payload(self, single_infos, key):
        for info in _as_list(single_infos):
            if isinstance(info, dict) and isinstance(info.get(key), dict):
                return info[key]
        return {}

    def _find_tax_invoice_payload(self, single_infos):
        for info in _as_list(single_infos):
            if not isinstance(info, dict):
                continue
            for key, payload in info.items():
                if not isinstance(payload, dict):
                    continue
                if key == "BankSlip":
                    continue
                if key.startswith(TAX_INVOICE_SUBTYPE_HINTS) or "InvoiceFull" in key:
                    return payload
        return {}

    def _is_tax_invoice_item(self, item):
        item_type = item.get("Type")
        subtype = clean_text(item.get("SubType"))
        type_description = clean_text(item.get("TypeDescription"))
        subtype_description = clean_text(item.get("SubTypeDescription"))
        try:
            item_type = int(item_type)
        except (TypeError, ValueError):
            item_type = None
        if isinstance(item_type, int) and item_type in TAX_INVOICE_TYPES:
            return True
        if subtype.startswith(TAX_INVOICE_SUBTYPE_HINTS) or "InvoiceFull" in subtype:
            return True
        return "增值税" in type_description or "增值税" in subtype_description or "电子发票" in subtype_description

    def _generate_tencent_api_v3_headers(self, service, host, action, version, payload_str, secret_id, secret_key):
        algorithm = "TC3-HMAC-SHA256"
        timestamp = int(time.time())
        date = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")
        canonical_headers = (
            "content-type:application/json; charset=utf-8\n"
            f"host:{host}\n"
            f"x-tc-action:{action.lower()}\n"
        )
        signed_headers = "content-type;host;x-tc-action"
        hashed_request_payload = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
        canonical_request = (
            "POST\n/\n\n"
            f"{canonical_headers}\n"
            f"{signed_headers}\n"
            f"{hashed_request_payload}"
        )

        credential_scope = f"{date}/{service}/tc3_request"
        hashed_canonical_request = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        string_to_sign = f"{algorithm}\n{timestamp}\n{credential_scope}\n{hashed_canonical_request}"

        def sign(key, message):
            return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

        secret_date = sign(("TC3" + secret_key).encode("utf-8"), date)
        secret_service = sign(secret_date, service)
        secret_signing = sign(secret_service, "tc3_request")
        signature = hmac.new(secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        authorization = (
            f"{algorithm} Credential={secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return {
            "Authorization": authorization,
            "Content-Type": "application/json; charset=utf-8",
            "Host": host,
            "X-TC-Action": action,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Version": version,
        }

    def _wait_for_account_rate_limit(self, secret_id):
        while True:
            with self._rate_limit_lock:
                now = time.monotonic()
                next_allowed = self._next_allowed_call_times.get(secret_id, 0.0)
                if now >= next_allowed:
                    self._next_allowed_call_times[secret_id] = now + self.min_account_call_interval_seconds
                    return
                wait_seconds = next_allowed - now

            time.sleep(min(wait_seconds, self.min_account_call_interval_seconds))

    def _call_tencent_general_invoice(self, file_base64_string, secret_id, secret_key, is_pdf=False):
        self._wait_for_account_rate_limit(secret_id)
        payload_dict = {
            "ImageBase64": file_base64_string,
            "EnableOther": True,
            "EnablePdf": True,
            "EnableMultiplePage": bool(is_pdf),
        }
        payload = json.dumps(payload_dict)

        service = "ocr"
        host = "ocr.tencentcloudapi.com"
        version = "2018-11-19"
        try:
            headers = self._generate_tencent_api_v3_headers(
                service,
                host,
                GENERAL_INVOICE_ACTION,
                version,
                payload,
                secret_id,
                secret_key,
            )
            conn = HTTPSConnection(host, timeout=self.ocr_api_timeout_seconds)
            conn.request("POST", "/", body=payload.encode("utf-8"), headers=headers)
            response = conn.getresponse()
            resp_body = response.read().decode("utf-8")
            conn.close()
            return json.loads(resp_body)
        except Exception as exc:
            print(f"调用 {GENERAL_INVOICE_ACTION} 时发生网络或签名错误: {exc}")
            traceback.print_exc()
            return None

    def _try_general_invoice_with_failover(self, file_base64_string, is_pdf=False):
        with self._account_lock:
            valid_accounts = [account.copy() for account in self.api_accounts if account.get("status") == "valid"]
            if not valid_accounts:
                return {
                    "Response": {
                        "Error": {
                            "Code": "NoValidAccounts",
                            "Message": "系统中未找到任何经过验证的有效API账户。",
                        }
                    }
                }
            num_valid = len(valid_accounts)
            start_index = self.current_api_account_index % num_valid
            ordered_accounts = [valid_accounts[(start_index + i) % num_valid] for i in range(num_valid)]

        for index, account in enumerate(ordered_accounts):
            print(f"--- {GENERAL_INVOICE_ACTION}: 正在尝试使用账户 ({account['SecretId'][-4:]}) ---")
            response = self._call_tencent_general_invoice(
                file_base64_string,
                account["SecretId"],
                account["SecretKey"],
                is_pdf,
            )
            if response and "Response" in response:
                if "Error" in response["Response"]:
                    error_code = response["Response"]["Error"].get("Code")
                    if error_code in self.RETRYABLE_ERROR_CODES:
                        print(f"账户 ({account['SecretId'][-4:]}) 失败 (代码: {error_code})，尝试下一个账户...")
                        continue
                    print(f"账户 ({account['SecretId'][-4:]}) 遇到不可恢复的错误，停止尝试。")
                    return response

                print(f"账户 ({account['SecretId'][-4:]}) 调用 {GENERAL_INVOICE_ACTION} 成功。")
                with self._account_lock:
                    self.current_api_account_index = (start_index + index + 1) % num_valid
                return response

            print(f"账户 ({account['SecretId'][-4:]}) 调用 {GENERAL_INVOICE_ACTION} 时发生严重错误，尝试下一个账户...")

        return {
            "Response": {
                "Error": {
                    "Code": "AllAccountsFailed",
                    "Message": "已尝试所有有效API账户，均调用失败。",
                }
            }
        }


def get_file_size(file_path):
    try:
        return os.path.getsize(file_path)
    except OSError:
        return 0
