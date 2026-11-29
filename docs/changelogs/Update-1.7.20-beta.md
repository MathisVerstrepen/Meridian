# Meridian 1.7.20-beta

Meridian `1.7.20-beta` is a maintenance release that keeps the API on sentry-sdk 2.x. The new sentry-sdk 3.0 release removes APIs that Meridian uses, and fresh API image builds would otherwise fail.

## Highlights

### Fix for Fresh API Builds

- Cap `sentry-sdk[fastapi]` below 3. sentry-sdk 3.0 changed `start_span()` so that the `op` and `description` arguments raise a `TypeError`. Meridian uses these calls in authentication, chat, provider requests, Git, file storage, web search, and Neo4j operations.
- Without the cap, any API image or local install made after sentry-sdk 3.0 shipped got the incompatible version, even when Sentry is not configured, and most requests failed.

## Self-Hosting and Upgrade Notes

Meridian `1.7.20-beta` introduces no database migrations, new configuration keys, or new secrets. The only dependency change is the `sentry-sdk` version cap.

- Images published for `1.7.19-beta` and earlier were built before sentry-sdk 3.0 and are not affected. If you build the API image yourself or install `api/requirements.txt` directly, rebuild or reinstall from this release.
- Review release PR CI and merge manually. Release automation does not deploy or restart production services.
