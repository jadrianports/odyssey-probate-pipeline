"""Durable webhook delivery (API-08, D-18..D-23): a lifespan-managed
consumer-group subscriber that reads Plan 06's `webhooks:deliver` Redis
Stream and POSTs each completion event to the single env `WEBHOOK_URL`."""
