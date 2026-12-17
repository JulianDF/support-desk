# Webhook delivery and retries

## Delivery

Webhooks are sent as HTTPS POST requests with a JSON body. Your endpoint must answer with a 2xx status within 10 seconds.

## Retries

Failed deliveries are retried up to 5 times with growing delays. After the last retry the delivery is marked as failed and shown in the delivery log.

## Verifying signatures

Each request carries a signature header. Compute an HMAC of the raw body with your signing secret and compare it in constant time.
