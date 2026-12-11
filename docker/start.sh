#!/bin/sh
# Container start: bring the database up to date, optionally seed the demo events
# and run the cron jobs in the background, then serve.
set -e

flask --app nexopay_core init-db
if [ "$SEED_DEMO" = "true" ]; then
    flask --app nexopay_core seed-demo
fi
if [ "$RUN_JOBS" = "true" ]; then
    # For hosts without cron. With cron, schedule the jobs instead (see README).
    flask --app nexopay_core run-jobs &
fi
exec gunicorn --bind "0.0.0.0:${PORT:-8000}" --workers "${WEB_CONCURRENCY:-3}" --access-logfile - wsgi:app
