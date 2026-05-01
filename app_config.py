import json
import os


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

DEFAULT_CONFIG = {
    "APP_SECRET_KEY": "",
    "APP_HOST": "0.0.0.0",
    "APP_PORT": 5004,
    "DAILY_LIMIT": 20,
    "MAX_FILE_MB": 5,
    "MAX_TOTAL_UPLOAD_MB": 30,
    "MAX_PDF_PAGES": 30,
    "OCR_ACCOUNT_QPS_LIMIT": 4,
    "OCR_API_TIMEOUT_SECONDS": 15,
    "API_STATUS_TIMEOUT_SECONDS": 5,
    "API_ACCOUNT_REFRESH_INTERVAL_SECONDS": 21600,
    "CLEANUP_ENABLED": True,
    "CLEANUP_INTERVAL_SECONDS": 3600,
    "CLEANUP_FILE_RETENTION_SECONDS": 86400,
}


def coerce_config_int(value, default_value, minimum=1):
    try:
        coerced = int(value)
        return max(minimum, coerced)
    except (TypeError, ValueError):
        return default_value


def coerce_config_bool(value, default_value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off"}:
            return False
    return default_value


def load_app_settings(config_path=CONFIG_PATH):
    config = DEFAULT_CONFIG.copy()
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as infile:
                loaded = json.load(infile)
            if not isinstance(loaded, dict):
                raise ValueError("配置文件根节点必须是 JSON 对象。")
            for key in DEFAULT_CONFIG:
                if key in loaded:
                    config[key] = loaded[key]
        except Exception as exc:
            print(f"警告：读取配置文件 {config_path} 失败，将使用默认配置。错误: {exc}")
    else:
        print(f"警告：未找到配置文件 {config_path}，将使用默认配置。")

    config["APP_SECRET_KEY"] = str(config.get("APP_SECRET_KEY", "") or "").strip()
    config["APP_HOST"] = str(config.get("APP_HOST", DEFAULT_CONFIG["APP_HOST"]) or DEFAULT_CONFIG["APP_HOST"]).strip()
    config["APP_PORT"] = coerce_config_int(config.get("APP_PORT"), DEFAULT_CONFIG["APP_PORT"])
    config["DAILY_LIMIT"] = coerce_config_int(config.get("DAILY_LIMIT"), DEFAULT_CONFIG["DAILY_LIMIT"])
    config["MAX_FILE_MB"] = coerce_config_int(config.get("MAX_FILE_MB"), DEFAULT_CONFIG["MAX_FILE_MB"])
    config["MAX_TOTAL_UPLOAD_MB"] = coerce_config_int(
        config.get("MAX_TOTAL_UPLOAD_MB"),
        DEFAULT_CONFIG["MAX_TOTAL_UPLOAD_MB"],
    )
    config["MAX_PDF_PAGES"] = coerce_config_int(config.get("MAX_PDF_PAGES"), DEFAULT_CONFIG["MAX_PDF_PAGES"])
    config["OCR_ACCOUNT_QPS_LIMIT"] = coerce_config_int(
        config.get("OCR_ACCOUNT_QPS_LIMIT"),
        DEFAULT_CONFIG["OCR_ACCOUNT_QPS_LIMIT"],
    )
    config["OCR_API_TIMEOUT_SECONDS"] = coerce_config_int(
        config.get("OCR_API_TIMEOUT_SECONDS"),
        DEFAULT_CONFIG["OCR_API_TIMEOUT_SECONDS"],
    )
    config["API_STATUS_TIMEOUT_SECONDS"] = coerce_config_int(
        config.get("API_STATUS_TIMEOUT_SECONDS"),
        DEFAULT_CONFIG["API_STATUS_TIMEOUT_SECONDS"],
    )
    config["API_ACCOUNT_REFRESH_INTERVAL_SECONDS"] = coerce_config_int(
        config.get("API_ACCOUNT_REFRESH_INTERVAL_SECONDS"),
        DEFAULT_CONFIG["API_ACCOUNT_REFRESH_INTERVAL_SECONDS"],
    )
    config["CLEANUP_ENABLED"] = coerce_config_bool(
        config.get("CLEANUP_ENABLED"),
        DEFAULT_CONFIG["CLEANUP_ENABLED"],
    )
    config["CLEANUP_INTERVAL_SECONDS"] = coerce_config_int(
        config.get("CLEANUP_INTERVAL_SECONDS"),
        DEFAULT_CONFIG["CLEANUP_INTERVAL_SECONDS"],
    )
    config["CLEANUP_FILE_RETENTION_SECONDS"] = coerce_config_int(
        config.get("CLEANUP_FILE_RETENTION_SECONDS"),
        DEFAULT_CONFIG["CLEANUP_FILE_RETENTION_SECONDS"],
    )
    config["MAX_CONTENT_LENGTH"] = config["MAX_TOTAL_UPLOAD_MB"] * 1024 * 1024
    config["MAX_FILE_BYTES"] = config["MAX_FILE_MB"] * 1024 * 1024
    return config
