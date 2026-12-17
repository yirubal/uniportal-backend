"""The web role serves requests; schema changes belong to the release role."""
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = int(os.environ.get('GUNICORN_WORKERS', '2'))
# Human MCP confirmation holds at most two SSE responses while clients POST
# their decisions on other connections. Keep capacity for those callbacks.
activation_enabled = os.environ.get('MCP_ACTIVATION_ENABLED', '').lower() in ('1', 'true', 'yes', 'on')
worker_class = 'gthread' if activation_enabled else 'sync'
threads = 4 if activation_enabled else 1
worker_tmp_dir = '/dev/shm'
errorlog = '-'
# Request middleware logs route names, IDs, status and duration without URL tokens.
accesslog = None
