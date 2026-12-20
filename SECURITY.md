# Security policy

## Supported versions

Only the current `main` branch is supported. There are no maintained release branches yet.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability reporting instead:
go to the repository's **Security** tab, choose **Report a vulnerability**, and describe the issue, the affected
version or commit, and steps to reproduce it.

Reports are handled on a best-effort basis. Please give a reasonable time to fix a problem before disclosing it.

## Scope notes

The app is designed to run on a trusted network or behind HTTPS. Real webhooks need a public HTTPS address, and the
`APP_BIND` setting in `docker-compose.yml` defaults to this computer only. Never commit `.env` files or real
credentials; report an accidental exposure through the same channel.
