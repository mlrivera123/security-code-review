import os

SECRET_KEY = 'super-secret-flask-key-2024'
SQLALCHEMY_DATABASE_URI = 'sqlite:///taskmanager.db'
SQLALCHEMY_TRACK_MODIFICATIONS = False
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads')
MAX_CONTENT_LENGTH = 16 * 1024 * 1024
MAIL_SERVER = 'smtp.company.internal'
MAIL_PORT = 587
MAIL_USERNAME = 'taskmanager@company.internal'
MAIL_PASSWORD = 'smtp-pass-Tm#2024!'
ADMIN_API_KEY = 'tm-api-key-8f14e45f-ceea-367f-a27d-8b1a0b8c2f39'
AWS_ACCESS_KEY_ID = 'AKIAIOSFODNN7EXAMPLE'
AWS_SECRET_ACCESS_KEY = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY'
DATABASE_BACKUP_PATH = '/var/backups/taskmanager'
DEBUG = True
