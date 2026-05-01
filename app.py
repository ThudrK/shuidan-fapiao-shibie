import os
import re
import secrets
import time
from threading import Event, Lock, Thread

from flask import Flask, jsonify, render_template, request
from gevent import pywsgi
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

from app_config import BASE_DIR, load_app_settings
from ocr_processing import TencentOcrService, get_file_size


APP_SETTINGS = load_app_settings()
API_CREDENTIALS_PATH = os.path.join(BASE_DIR, "api.csv")
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "bmp"}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = APP_SETTINGS["MAX_CONTENT_LENGTH"]
app.config["SECRET_KEY"] = APP_SETTINGS["APP_SECRET_KEY"] or secrets.token_hex(32)
app.config["UPLOAD_FOLDER"] = os.path.join(BASE_DIR, "uploads")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

if not APP_SETTINGS["APP_SECRET_KEY"]:
    print("警告：config.json 中未配置 APP_SECRET_KEY，将在本次启动时临时生成 SECRET_KEY。")

upload_counts = {}
counter_lock = Lock()
cleanup_stop_event = Event()
cleanup_start_lock = Lock()
cleanup_start_decided = False

ocr_service = TencentOcrService(
    api_status_timeout_seconds=APP_SETTINGS["API_STATUS_TIMEOUT_SECONDS"],
    ocr_api_timeout_seconds=APP_SETTINGS["OCR_API_TIMEOUT_SECONDS"],
    refresh_interval_seconds=APP_SETTINGS["API_ACCOUNT_REFRESH_INTERVAL_SECONDS"],
    per_account_qps=APP_SETTINGS["OCR_ACCOUNT_QPS_LIMIT"],
)
ocr_service.load_api_credentials(API_CREDENTIALS_PATH)


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def current_day_key():
    return time.strftime("%Y-%m-%d")


def prune_stale_day_buckets(today):
    stale_days = [day for day in upload_counts if day != today]
    for day in stale_days:
        upload_counts.pop(day, None)


def get_daily_count(ip_addr, today):
    with counter_lock:
        prune_stale_day_buckets(today)
        day_bucket = upload_counts.setdefault(today, {})
        return day_bucket.get(ip_addr, 0)


def increment_daily_count(ip_addr, today):
    with counter_lock:
        prune_stale_day_buckets(today)
        day_bucket = upload_counts.setdefault(today, {})
        day_bucket[ip_addr] = day_bucket.get(ip_addr, 0) + 1
        return day_bucket[ip_addr]


def is_safe_client_filename(filename):
    return (
        bool(filename)
        and "/" not in filename
        and "\\" not in filename
        and ".." not in filename
        and not re.search(r'[<>:"|?*]', filename)
    )


def ensure_unique_upload_path(directory, filename):
    _, ext = os.path.splitext(filename)
    safe_name = f"{int(time.time() * 1000)}_{secrets.token_hex(6)}{ext.lower()}"
    return os.path.join(directory, safe_name)


def cleanup_old_files_once(folder_paths, retention_seconds):
    cutoff_timestamp = time.time() - retention_seconds
    deleted_count = 0
    for folder_path in folder_paths:
        try:
            with os.scandir(folder_path) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if entry.stat(follow_symlinks=False).st_mtime >= cutoff_timestamp:
                            continue
                        os.remove(entry.path)
                        deleted_count += 1
                    except FileNotFoundError:
                        continue
                    except Exception as exc:
                        print(f"清理文件失败 {entry.path}: {exc}")
        except FileNotFoundError:
            os.makedirs(folder_path, exist_ok=True)
        except Exception as exc:
            print(f"扫描清理目录失败 {folder_path}: {exc}")

    if deleted_count:
        print(f"定期清理完成，已删除 {deleted_count} 个过期文件。")
    return deleted_count


def cleanup_worker():
    cleanup_folders = [app.config["UPLOAD_FOLDER"]]
    print(
        "文件清理线程已启动："
        f"保留 {APP_SETTINGS['CLEANUP_FILE_RETENTION_SECONDS']} 秒，"
        f"每 {APP_SETTINGS['CLEANUP_INTERVAL_SECONDS']} 秒检查一次。"
    )
    while not cleanup_stop_event.is_set():
        cleanup_old_files_once(cleanup_folders, APP_SETTINGS["CLEANUP_FILE_RETENTION_SECONDS"])
        cleanup_stop_event.wait(APP_SETTINGS["CLEANUP_INTERVAL_SECONDS"])


def start_cleanup_worker():
    global cleanup_start_decided
    with cleanup_start_lock:
        if cleanup_start_decided:
            return
        cleanup_start_decided = True
        if not APP_SETTINGS["CLEANUP_ENABLED"]:
            print("文件定期清理未启用。")
            return
        cleanup_thread = Thread(target=cleanup_worker, name="file-cleanup-worker", daemon=True)
        cleanup_thread.start()


@app.before_request
def ensure_cleanup_worker_started():
    start_cleanup_worker()


@app.errorhandler(413)
@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(_exc):
    message = f"本次上传总大小不能超过 {APP_SETTINGS['MAX_TOTAL_UPLOAD_MB']}MB。"
    return jsonify(error="file_too_large", message=message), 413


@app.route("/")
def index():
    ocr_service.refresh_if_needed()
    return render_template(
        "index.html",
        ocr_enabled=ocr_service.has_valid_accounts(),
        upload_url="/upload",
        max_file_mb=APP_SETTINGS["MAX_FILE_MB"],
        max_pdf_pages=APP_SETTINGS["MAX_PDF_PAGES"],
        allowed_extensions=", ".join(sorted(ALLOWED_EXTENSIONS)),
    )


@app.route("/upload", methods=["POST"])
def upload_and_process():
    files = [file for file in request.files.getlist("files") if file and file.filename]
    if not files:
        return jsonify({"error": "no_file", "message": "未选择任何文件。"}), 400

    ip_addr = request.remote_addr or "unknown"
    today = current_day_key()
    if get_daily_count(ip_addr, today) >= APP_SETTINGS["DAILY_LIMIT"]:
        return jsonify({
            "error": "limit_exceeded",
            "message": f"您今日的批量识别次数已达上限（{APP_SETTINGS['DAILY_LIMIT']}次）。",
        }), 429

    ocr_service.refresh_if_needed()
    if not ocr_service.has_valid_accounts():
        return jsonify({
            "error": "ocr_disabled",
            "message": "OCR功能当前不可用：系统中未配置任何有效的API账户。",
        }), 503

    rows = []
    for uploaded_file in files:
        original_filename = uploaded_file.filename
        if not allowed_file(original_filename):
            rows.append(build_failed_row(original_filename, "", "文件类型不支持。"))
            continue
        if not is_safe_client_filename(original_filename):
            rows.append(build_failed_row(original_filename, "", "文件名包含非法字符。"))
            continue

        upload_path = ensure_unique_upload_path(app.config["UPLOAD_FOLDER"], original_filename)
        try:
            uploaded_file.save(upload_path)

            if get_file_size(upload_path) > APP_SETTINGS["MAX_FILE_BYTES"]:
                rows.append(build_failed_row(
                    original_filename,
                    "",
                    f"单个文件不能超过 {APP_SETTINGS['MAX_FILE_MB']}MB。",
                ))
                continue

            is_pdf = original_filename.rsplit(".", 1)[1].lower() == "pdf"
            rows.extend(ocr_service.recognize_file(
                upload_path,
                original_filename,
                is_pdf=is_pdf,
                max_pdf_pages=APP_SETTINGS["MAX_PDF_PAGES"],
            ))
        finally:
            try:
                if os.path.exists(upload_path):
                    os.remove(upload_path)
            except Exception as exc:
                print(f"删除上传临时文件失败 {upload_path}: {exc}")

    increment_daily_count(ip_addr, today)
    return jsonify({
        "success": True,
        "message": f"已处理 {len(files)} 个文件，返回 {len(rows)} 行结果。",
        "rows": rows,
    })


def build_failed_row(filename, page, message):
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


if __name__ == "__main__":
    start_cleanup_worker()
    ocr_service.refresh_if_needed(force=True)
    host = APP_SETTINGS["APP_HOST"]
    port = APP_SETTINGS["APP_PORT"]
    print(f"Flask应用已启动，请访问 http://127.0.0.1:{port}")
    server = pywsgi.WSGIServer((host, port), app)
    server.serve_forever()
