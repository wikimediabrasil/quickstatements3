web: cd src && python manage.py collectstatic --noinput && exec gunicorn qsts3.wsgi --bind "0.0.0.0:${PORT:-8000}" --workers "${GUNICORN_WORKERS:-2}" --access-logfile -
worker: cd src && exec python manage.py send_batches
migrate: cd src && exec python manage.py migrate --noinput
