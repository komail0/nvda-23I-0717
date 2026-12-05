#!/bin/sh
# Alertmanager does not expand env vars in its config, so the Slack webhook is
# written to a file read via slack_configs.api_url_file (never shown in the UI).
set -eu
URL_FILE=/tmp/slack_webhook_url
umask 077
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
  printf '%s' "$SLACK_WEBHOOK_URL" > "$URL_FILE"
  echo "alertmanager-entrypoint: Slack webhook configured"
else
  # unroutable placeholder keeps the config valid; notifications will fail and be logged
  printf '%s' "http://127.0.0.1:9/slack-webhook-not-configured" > "$URL_FILE"
  echo "alertmanager-entrypoint: WARNING SLACK_WEBHOOK_URL is empty; Slack notifications are disabled" >&2
fi
exec /bin/alertmanager "$@"
