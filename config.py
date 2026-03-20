import os
import secrets


def _get_bool_env(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.lower() in {'1', 'true', 'yes', 'on'}

SECRET_KEY = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', 'sqlite:///taskmanager.db')
SQLALCHEMY_TRACK_MODIFICATIONS = False
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads')
MAX_CONTENT_LENGTH = 16 * 1024 * 1024
MAIL_SERVER = os.environ.get('MAIL_SERVER', 'smtp.company.internal')
MAIL_PORT = int(os.environ.get('MAIL_PORT', '587'))
MAIL_USERNAME = os.environ.get('MAIL_USERNAME', 'taskmanager@company.internal')
MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD', '')
ADMIN_API_KEY = os.environ.get('ADMIN_API_KEY', '')
AWS_ACCESS_KEY_ID = os.environ.get('AWS_ACCESS_KEY_ID', '')
AWS_SECRET_ACCESS_KEY = os.environ.get('AWS_SECRET_ACCESS_KEY', '')
DATABASE_BACKUP_PATH = os.environ.get('DATABASE_BACKUP_PATH', '/var/backups/taskmanager')
DEBUG = _get_bool_env('FLASK_DEBUG', False)
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_SECURE = _get_bool_env('SESSION_COOKIE_SECURE', False)
