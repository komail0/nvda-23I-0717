# Alertmanager to Slack: delivery evidence (redacted)

Captured 2026-12-05T07:33:43Z from the compose stack during the mock replay (project `nvda-mock`, same monitoring config as the main stack). The webhook is read from `SLACK_WEBHOOK_URL` in `.env` via `api_url_file`; it never appears in git, the Alertmanager UI/config or these logs.

## Slack notification counters (Alertmanager /metrics)
```
alertmanager_notifications_failed_total{integration="slack",reason="clientError"} 0
alertmanager_notifications_failed_total{integration="slack",reason="contextCanceled"} 0
alertmanager_notifications_failed_total{integration="slack",reason="contextDeadlineExceeded"} 0
alertmanager_notifications_failed_total{integration="slack",reason="other"} 0
alertmanager_notifications_failed_total{integration="slack",reason="serverError"} 0
alertmanager_notifications_total{integration="slack"} 3
```

## Alerts at capture time (Alertmanager /api/v2/alerts)
```
NvdaSubmissionFailures critical active since 2026-12-05T07:26:19 | NVDA prediction submissions are failing
NvdaDriftDetected warning active since 2026-12-05T07:30:34 | Drift detected on NVDA inputs or model performance
NvdaDataValidationFailures warning active since 2026-12-05T07:27:34 | NVDA bars rejected by data validation
```

## Rendered Alertmanager config contains no webhook
```
hooks.slack.com in config: False
['opsgenie_api_url: https://api.opsgenie.com/', 'wechat_api_url: https://qyapi.weixin.qq.com/cgi-bin/', 'victorops_api_url: https://alert.victorops.com/integrations/generic/20131114/alert/', 'telegram_api_url: https://api.telegram.org', 'webex_api_url: https://webexapis.com/v1/messages', 'rocketchat_api_url: https://open.rocket.chat/', 'api_url_file: /tmp/slack_webhook_url']
```

## Screenshot
`slack_alert.png`: channel #all-nvda, app `nvda-alerts`: `[FIRING:1] NvdaSubmissionFailures` (12:26 PKT, from the mock's injected 503s) and an earlier `NvdaAppDown` (app restarted during Step 7). The data-validation and drift alerts were delivered later in the same replay (counter above).
