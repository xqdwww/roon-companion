# Security

The service binds to loopback by default. Non-loopback binding requires a bearer access token of at least 24 characters. Provide TLS through a trusted reverse proxy if using it beyond the local machine; plain HTTP exposes the token to anyone able to observe the network.

The Roon authorization token is stored in the configured state directory with owner-only permissions. Do not commit `config.json`, state directories, catalogues, logs, or music files. The built-in privacy gate checks the current candidate and reachable Git history, and CI repeats it.

The concert hall is disabled by default and only reads the configured local catalogue. No private desktop automation, DRM conversion, or local third-party client database integration is included.

Report vulnerabilities through a private GitHub Security Advisory after the repository is published.
