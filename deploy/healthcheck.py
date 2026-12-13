import os
from urllib.request import Request, urlopen


allowed_hosts = os.environ['ALLOWED_HOSTS'].split(',')
host = next((entry.strip().lstrip('.') for entry in allowed_hosts if entry.strip()), 'localhost')
request = Request(
    'http://127.0.0.1:8000/',
    headers={'Host': 'localhost' if host == '*' else host, 'X-Forwarded-Proto': 'https'},
)
with urlopen(request, timeout=5):
    pass
