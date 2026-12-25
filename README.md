# pyTorrent

Modern single-page web UI for managing rTorrent through SCGI/XML-RPC. pyTorrent focuses on fast live updates, multi-profile support, automation, diagnostics and a clean browser-based workflow inspired by ruTorrent.

> pyTorrent is a controller for your own rTorrent instance. It does not include a BitTorrent engine and does not bypass tracker, copyright or network rules.

## Install pyTorrent only - recommended first path

Use this when rTorrent already exists and only the pyTorrent web UI should be installed. The installer creates the pyTorrent service, virtualenv, `.env`, database and a default rTorrent profile. It does **not** install or reconfigure rTorrent.

Supported systems for `scripts/install_pytorrent_only.sh`:

- Debian / Ubuntu
- RHEL-compatible distributions: RHEL, Rocky Linux, AlmaLinux, CentOS Stream and Fedora-like systems with `dnf` or `yum`
- Arch Linux

One-line install from the repository:

```bash
curl -fsSL https://raw.githubusercontent.com/pyTorrent/pyTorrent/master/scripts/install_pytorrent.sh | sudo bash
```

Local install after cloning:

```bash
git clone https://github.com/pyTorrent/pyTorrent
cd pyTorrent
sudo bash scripts/install_pytorrent_only.sh
```

Non-interactive example for an existing rTorrent SCGI endpoint:

```bash
sudo bash scripts/install_pytorrent_only.sh \
  --yes \
  --port 8090 \
  --scgi-url scgi://127.0.0.1:5000 \
  --auth enable \
  --auth-provider local \
  --auth-user pytorrent \
  --auth-password 'change-this-password'
```

Optional full stack install is described below. Use it only when the server should install and configure rTorrent together with pyTorrent.

Full installer documentation: [`scripts/INSTALL.md`](scripts/INSTALL.md).

## Highlights

- Live torrent table with WebSocket updates and patch-based refreshes.
- Multiple rTorrent profiles, including local and remote hosts.
- Profile-level permissions, user management and API tokens.
- Search filters such as `label:linux size:>10gb ratio:<1 -debian`, quick search with Ctrl+K and full keyboard control (press `?` for the list).
- Bulk torrent actions: start, pause, stop, resume, recheck, remove and move.
- Background move/remove jobs with operation history.
- Smart Queue with recent job status and expandable history.
- Download Planner with quiet hours, speed limits, CPU/disk protection and dry-run mode.
- Adaptive Poller with configurable intervals and diagnostics.
- Suggested rTorrent configurations for fast lines, thousands of torrents and small machines, with a check of the machine.
- Problems view: tracker errors, disk errors and missing data of all torrents grouped by reason.
- Alerts to a webhook, Discord, ntfy, Gotify, Telegram or Pushover.
- Works as a download client of Sonarr, Radarr and other programs made for qBittorrent.
- RSS tools, automation rules and cleanup helpers.
- Torrent details: general data, files, peers, trackers and logs.
- Peer GeoIP lookup with MaxMind GeoLite2 database support.
- Dashboard, global search, torrent health and notification center.
- OpenAPI docs available from the app.
- Offline frontend assets support for self-hosted deployments.

## Screenshots
![pyTorrent dashboard](docs/ss1.png)

## Requirements

### Application

- Python 3.10+
- rTorrent with SCGI/XML-RPC enabled
- Linux server recommended for production

### Python packages

The project uses Flask, Flask-SocketIO, python-dotenv, psutil, geoip2, gunicorn and related runtime dependencies listed in `requirements.txt`.

## Manual development quick start

Clone the repository and run the local development installer:

```bash
git clone https://github.com/pyTorrent/pyTorrent
cd pyTorrent
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python scripts/download_frontend_libs.py
cp .env.example .env
python app.py
```

Default URL:

```text
http://127.0.0.1:8090
```

Copy the example environment file before customizing the app:

```bash
cp .env.example .env
```

## rTorrent SCGI profile

Example pyTorrent profile URL:

```text
scgi://127.0.0.1:5000/RPC2
```

Example rTorrent configuration:

```text
network.scgi.open_port = 127.0.0.1:5000
```

For production, keep SCGI bound to localhost or a private trusted network only.

## Optional stack installer

The repository also includes a stack installer for a clean server. It can install and configure rTorrent + pyTorrent together.

Supported systems:

- Debian / Ubuntu
- RHEL-compatible distributions: RHEL, Rocky Linux, AlmaLinux, CentOS Stream, Fedora-like systems with `dnf` or `yum`
- Arch Linux

After cloning the repository:

```bash
bash scripts/install_stack.sh
```

The default stack install creates:

| Component | Default |
| --- | --- |
| rTorrent user | `rtorrent` |
| rTorrent SCGI | `scgi://127.0.0.1:5000` |
| BitTorrent port | `51300` |
| pyTorrent app dir | `/opt/pytorrent` |
| pyTorrent HTTP port | `8090` |
| pyTorrent service | `pytorrent` |

The installed `/opt/pytorrent` directory is a Git working tree. After installation you can use `pytorrent update`, `pytorrent restart`, `pytorrent status`, and `pytorrent logs`.

### Optional one-line full stack install with rTorrent

```bash
curl -fsSL https://raw.githubusercontent.com/pyTorrent/pyTorrent/master/scripts/install_stack.sh \
  | PYTORRENT_PORT=8090 \
    RTORRENT_SCGI_PORT=5000 \
    PYTORRENT_PROFILE_NAME="Local rTorrent" \
    bash
```

## Installer variables

### Bootstrap

| Variable | Default | Description |
| --- | --- | --- |
| `PYTORRENT_REPO_URL` | repository URL | Git repository URL used for installation and updates. |
| `PYTORRENT_REPO_BRANCH` | `master` | Branch used by the bootstrap installer. |
| `PYTORRENT_BOOTSTRAP_DIR` | `/tmp/pytorrent-stack-installer` | Temporary bootstrap directory. |
| `PYTORRENT_KEEP_BOOTSTRAP_DIR` | `0` | Set to `1` to keep bootstrap files after install. |

### rTorrent

| Variable | Default | Description |
| --- | --- | --- |
| `RTORRENT_USER` | `rtorrent` | System user used to run rTorrent. |
| `RTORRENT_HOME` | `/home/${RTORRENT_USER}` | Home directory for the rTorrent user. |
| `RTORRENT_BASE_DIR` | `/opt/rtorrent_build` | Build/install directory for source installs. |
| `RTORRENT_SCGI_PORT` | `5000` | Local SCGI port. |
| `RTORRENT_TORRENT_PORT` | `51300` | Incoming BitTorrent port. |
| `RTORRENT_VERSION` | empty | Optional version preset. `0.9.8` selects rTorrent `0.9.8` + libtorrent `0.13.8` + xmlrpc-c; `0.15.7+` selects matching rTorrent/libtorrent tags + tinyxml2. |
| `RTORRENT_REF` | `v0.16.11` | rTorrent Git tag, branch or commit for source builds. |
| `LIBTORRENT_REF` | `v0.16.11` | libtorrent Git tag, branch or commit for source builds. |
| `RTORRENT_WITH_XMLRPC_C` | `0` | Set to `1` to build with classic xmlrpc-c. |
| `RTORRENT_BUILD_FROM_SOURCE` | distro-specific | On Arch, set to `1` to compile instead of using `pacman`. |
| `RTORRENT_FORCE_CONFIG` | `1` | Overwrite generated `.rtorrent.rc` when supported. |

### pyTorrent

| Variable | Default | Description |
| --- | --- | --- |
| `PYTORRENT_APP_DIR` | `/opt/pytorrent` | Installation directory. |
| `PYTORRENT_PORT` | `8090` | HTTP port. |
| `PYTORRENT_BASE_URL` | `http://127.0.0.1:${PYTORRENT_PORT}` | Base URL used by the API configurator. |
| `PYTORRENT_PROFILE_NAME` | `Local rTorrent` | rTorrent profile created in pyTorrent. |
| `PYTORRENT_API_TOKEN` | empty | Bearer token for authenticated API calls during setup. |
| `PYTORRENT_SERVICE_NAME` | `pytorrent` | systemd service name. |
| `PYTORRENT_RTORRENT_SCGI_URL` | `scgi://127.0.0.1:${RTORRENT_SCGI_PORT}` | SCGI URL saved in the generated profile. |

## Production run

Recommended production command:

```bash
. .venv/bin/activate
gunicorn --worker-class gthread \
  --workers 1 \
  --threads 32 \
  --bind 0.0.0.0:8090 \
  --access-logfile - \
  --error-logfile - \
  wsgi:app
```

pyTorrent uses Flask-SocketIO with threading mode. Multiple Gunicorn workers are not a drop-in replacement unless a Socket.IO message queue such as Redis, RabbitMQ or Kafka is configured.

## systemd

Useful service commands after stack installation:

```bash
systemctl status pytorrent
systemctl status rtorrent@rtorrent.service
journalctl -u pytorrent -f
journalctl -u rtorrent@rtorrent.service -f
```

Application logs may also be available in:

```text
data/logs/
```

## Reverse proxy

Enable proxy header handling only when pyTorrent is behind a trusted proxy:

```env
PYTORRENT_PROXY_FIX_ENABLE=true
PYTORRENT_SESSION_COOKIE_SECURE=true
```

Forward these headers from the proxy:

```text
X-Forwarded-For
X-Forwarded-Proto
X-Forwarded-Host
X-Forwarded-Port
```

If pyTorrent is mounted under a sub-path, also forward:

```text
X-Forwarded-Prefix
```

For HTTPS deployments, set allowed origins explicitly:

```env
PYTORRENT_SOCKETIO_CORS_ALLOWED_ORIGINS=https://pytorrent.example.com
PYTORRENT_API_ALLOWED_ORIGINS=https://pytorrent.example.com
```

## Authentication

pyTorrent supports five authentication modes:

| Provider | Description |
| --- | --- |
| `local` | Built-in pyTorrent login screen with username and password. |
| `tinyauth` | External authentication through Tinyauth and a trusted reverse proxy header. |
| `authelia` | Authelia Forward Auth using trusted `Remote-User` headers. |
| `authentik` | Authentik Forward Auth using trusted `X-authentik-username` and `X-authentik-uid` headers. |
| `proxy` | Generic external authentication through a trusted reverse proxy header. |

Enable authentication:

```env
PYTORRENT_AUTH_ENABLE=true
PYTORRENT_AUTH_PROVIDER=local
```

The first `admin` account gets the password from `PYTORRENT_ADMIN_PASSWORD`. When it is empty, pyTorrent generates a random password and writes it to `initial_admin_password.txt` in the data directory; change it after the first login and delete the file. After several wrong passwords the login of that user is blocked for a while. A password change ends all other sessions of the user.

What the rights mean:

- **Read-only**: see the profile and download data. Addresses of RSS feeds are shortened to the host, because they usually contain a personal key.
- **Full**: change everything in the profile, but store data only inside its download locations (the default directory and the additional locations). This also applies to RSS rules, ratio groups and automations.
- **Administrator**: also choose the download locations and use any other path that rTorrent can write to.

An automation that moves torrents to another profile has the rights of the person who saved it last. When this person loses the access or the account, the rule stops with an error until somebody with access saves it again.

Reset a local user's password:

```bash
. .venv/bin/activate
python -m pytorrent.cli reset-password admin new_password
```

Without the password argument, the command asks interactively:

```bash
python -m pytorrent.cli reset-password admin
```

### API tokens

When authentication is enabled, API requests can use a browser session cookie or a per-user API token. Admins can manage tokens for any user, while regular authenticated users can manage only their own token subresource. Admin users can generate tokens in:

```text
Tools -> Users -> Generate token
```

Use the token as a bearer token or API key:

```bash
curl -H "Authorization: Bearer pt_xxx" http://127.0.0.1:8090/api/system/status
curl -H "X-API-Key: pt_xxx" http://127.0.0.1:8090/api/system/status
```

Token permissions follow the owning user's role and profile permissions. Revoked tokens stop working immediately.

### External authentication providers with RustProxy

pyTorrent reads a verified identity from the reverse proxy. It does not implement OIDC itself: configure the protected Vhost in RustProxy with the same authentication provider selected in `PYTORRENT_AUTH_PROVIDER`. The supported providers are `tinyauth`, `authelia`, `authentik`, and generic `proxy`. The setting selects one provider for the running pyTorrent instance. Each provider has a separate identity adapter and all share the same pyTorrent user/permission management.

For Authentik (recommended when using a central identity service across different domains):

```env
PYTORRENT_AUTH_ENABLE=true
PYTORRENT_AUTH_PROVIDER=authentik
PYTORRENT_AUTH_PROXY_AUTO_CREATE=true
PYTORRENT_AUTH_PROXY_AUTO_CREATE_ROLE=user
PYTORRENT_AUTH_PROXY_AUTO_CREATE_PERMISSION=ro
PYTORRENT_AUTH_PROXY_LINK_EXISTING_USERS=false
```

The Authentik adapter requires `X-authentik-username` and `X-authentik-uid`. RustProxy 0.34.15 forwards both from the authenticated outpost by default. `X-authentik-email` and `X-authentik-name` are optional. The UID is the stable account identifier, so changing the upstream username does not cause a new account to be created.

For Authelia:

```env
PYTORRENT_AUTH_ENABLE=true
PYTORRENT_AUTH_PROVIDER=authelia
PYTORRENT_AUTH_PROXY_AUTO_CREATE=false
```

Authelia uses `Remote-User` as the external identifier; `Remote-Email` and `Remote-Name` are optional. Existing Tinyauth installations keep their current settings. The generic `proxy` mode continues using `PYTORRENT_AUTH_PROXY_USER_HEADER` (default `Remote-User`).

`PYTORRENT_AUTH_PROXY_AUTO_CREATE` controls whether a new identity gets a local account. New accounts inherit the configured default role and profile permissions. For automatically created accounts, the configured defaults are re-applied on subsequent logins, preserving the earlier pyTorrent behavior; disable auto-creation before customizing their roles and permissions in Tools -> Users. An existing account created manually in external-auth mode (without a local password or other provider binding) can be claimed by a matching verified username. Otherwise identities are matched by `(provider, subject)` rather than only by username. When two different identities share a username, pyTorrent assigns a distinct username to the new account instead of granting the earlier account's permissions.

Set `PYTORRENT_AUTH_PROXY_TRUSTED_IPS` to the addresses of the reverse proxy (comma-separated IP/CIDR). Login headers from other addresses are then ignored. Without this setting anybody who can reach the pyTorrent port directly can log in by sending the header, and pyTorrent writes a warning at start.

To explicitly associate an existing account with a second authentication provider, verify the usernames match in both identity services, then temporarily set `PYTORRENT_AUTH_PROXY_LINK_EXISTING_USERS=true` before the first login using the new provider. After the intended accounts have logged in, set it back to `false` and restart pyTorrent. The associations remain in `user_external_identities`, preserving existing profile permissions and API tokens. Do not enable username-based linking if users can choose their usernames or accounts are not equivalent across providers. The migration automatically imports existing Tinyauth identities without changing their user IDs.

Only RustProxy (or a trusted reverse proxy which performs authentication and overwrites all external identity headers) may reach the pyTorrent backend. Block direct client access to the backend, including local network access to the service port. Never trust `X-authentik-*` or `Remote-*` headers sent by a browser. Authentication is checked for each protected request rather than relying on a stale pyTorrent browser session; separately configured API tokens and trusted-IP bypasses still work.

### External auth through Tinyauth or proxy

Example Tinyauth configuration:

```env
PYTORRENT_AUTH_ENABLE=true
PYTORRENT_AUTH_PROVIDER=tinyauth
PYTORRENT_AUTH_PROXY_USER_HEADER=Remote-User
PYTORRENT_AUTH_PROXY_AUTO_CREATE=true
PYTORRENT_AUTH_PROXY_AUTO_CREATE_ROLE=admin
PYTORRENT_AUTH_PROXY_AUTO_CREATE_PERMISSION=rw
```

Example Angie/Nginx reverse proxy configuration:

```nginx
location / {
    auth_request /tinyauth;
    error_page 401 = @tinyauth_login;

    auth_request_set $auth_user $upstream_http_remote_user;
    auth_request_set $auth_email $upstream_http_remote_email;

    # Required for Socket.IO / WebSocket connections. 
    proxy_http_version 1.1; 
    proxy_set_header Upgrade $http_upgrade; 
    proxy_set_header Connection "upgrade"; 
    
    # Prevent long-lived WebSocket connections from timing out. 
    proxy_read_timeout 3600s; 
    proxy_send_timeout 3600s;

    proxy_set_header Remote-User $auth_user;
    proxy_set_header Remote-Email $auth_email;

    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Port $server_port;

    proxy_pass http://127.0.0.1:8090;
}

location = /tinyauth {
    internal;

    proxy_pass http://192.0.2.10:3000/api/auth/nginx;

    # The auth subrequest needs only headers and cookies. Do not forward
    # the original POST body, otherwise some proxy versions may wait for
    # the request body and eventually return 504.
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";

    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-URI $request_uri;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Real-IP $remote_addr;

    proxy_connect_timeout 5s;
    proxy_read_timeout 10s;
}

location @tinyauth_login {
    return 302 https://auth.example.com/login?redirect_uri=$scheme://$http_host$request_uri;
}
```

Replace `192.0.2.10:3000`, `127.0.0.1:8090` and `auth.example.com` with the addresses used in your deployment. The `192.0.2.0/24` range is reserved for documentation examples.

Example generic proxy configuration:

```env
PYTORRENT_AUTH_ENABLE=true
PYTORRENT_AUTH_PROVIDER=proxy
PYTORRENT_AUTH_PROXY_USER_HEADER=X-Forwarded-User
PYTORRENT_AUTH_PROXY_AUTO_CREATE=true
PYTORRENT_AUTH_PROXY_AUTO_CREATE_ROLE=user
PYTORRENT_AUTH_PROXY_AUTO_CREATE_PERMISSION=rw
```

`rw` is accepted as an alias for `full`. Admin users can access all profiles.

Auth bypass is based only on the trusted client IP address seen by pyTorrent. HTTP `Host` is never trusted for bypass decisions. Enable it only for explicitly trusted addresses or networks:

```env
PYTORRENT_AUTH_ENABLE=true
PYTORRENT_AUTH_BYPASS_IPS=127.0.0.1,10.11.1.0/24
PYTORRENT_AUTH_BYPASS_USER=admin
```

`PYTORRENT_AUTH_BYPASS_IPS` accepts comma-separated IPv4/IPv6 addresses and CIDRs. `PYTORRENT_AUTH_BYPASS_USER` must name an existing active pyTorrent user; an invalid or inactive account makes the bypass fail closed instead of falling back to another user. `PYTORRENT_AUTH_BYPASS_HOSTS` remains a backward-compatible variable name, but its values are also interpreted only as IP/CIDR entries; HTTP hostnames are never trusted. If both variables are set, their address lists are combined, so clear the legacy variable when migrating. Restart pyTorrent after changing these variables.

When pyTorrent is behind a trusted reverse proxy and bypass must use the original client address, enable `PYTORRENT_PROXY_FIX_ENABLE=true` and set `PYTORRENT_PROXY_FIX_X_FOR` to the exact number of trusted proxy hops. The application must not be directly reachable around that proxy, and the proxy must overwrite `X-Forwarded-For`; otherwise a client could spoof the address used by ProxyFix.

## GeoIP

The installer can download the GeoLite2 City database to:

```text
data/GeoLite2-City.mmdb
```

Manual download:

```bash
./scripts/download_geoip.sh
```

Configure the database path:

```env
PYTORRENT_GEOIP_DB=data/GeoLite2-City.mmdb
```

## OpenAPI

OpenAPI documentation is available at:

```text
/docs
/api/openapi.json
```

The API includes profile management, torrent actions, preferences, port checks, system status, planner, poller, RSS, backups and diagnostics endpoints.

## Configuration reference

Common environment variables:

```env
PYTORRENT_SECRET_KEY=
PYTORRENT_DB_PATH=data/pytorrent.sqlite3
PYTORRENT_HOST=0.0.0.0
PYTORRENT_PORT=8090
PYTORRENT_DEBUG=0
PYTORRENT_POLL_INTERVAL=1
PYTORRENT_WORKERS=16
PYTORRENT_USE_OFFLINE_LIBS=true
PYTORRENT_LOG_ENABLE=false
PYTORRENT_LOG_DIR=data/logs
```

Retention settings:

```env
PYTORRENT_TRAFFIC_HISTORY_RETENTION_DAYS=90
PYTORRENT_JOBS_RETENTION_DAYS=30
PYTORRENT_SMART_QUEUE_HISTORY_RETENTION_DAYS=30
PYTORRENT_LOG_RETENTION_DAYS=30
```

Database maintenance:

```env
PYTORRENT_DB_VACUUM_ENABLE=true
PYTORRENT_DB_VACUUM_EVERY_SECONDS=86400
PYTORRENT_DB_VACUUM_MIN_FREE_MB=512
PYTORRENT_DB_VACUUM_MIN_FREE_RATIO=0.25
```

See `.env.example` for the full list.

## Suggested rTorrent configurations

**Tools > rTorrent config** starts with a check of the machine that rTorrent runs on (limit of open files, memory, kernel buffers, type and free space of the disks, an SCGI port open to the network) and four configurations: balanced, high transfer speed, thousands of torrents, and small machine. The values are fitted to the machine. "Fill in the form" only fills in the settings below, so you can review them before saving. The limits of open files and sockets are suggested only when the process may open at least 4096 files; raise the limit first with `LimitNOFILE=65536` in the rTorrent service.

The session save interval can also be set there, without a restart. rTorrent forgets it when it restarts, so keep "Apply saved changes" enabled.

## Alerts

**Tools > Alerts** sends messages of a profile to a webhook, Discord, ntfy, Gotify, Telegram or Pushover when a torrent finishes or fails, rTorrent stops answering for more than 3 minutes or answers again, a job fails, or the planner stops downloads because the disk is almost full. Several events within a few seconds are one message, and a failed delivery is repeated three times.

Addresses and tokens are stored in the pyTorrent database and in application backups, and are never shown again in the browser. Only users with write access to the profile see the targets. Addresses in the local network are blocked unless `PYTORRENT_ALERTS_ALLOW_PRIVATE=true` is set. A webhook with a signing key gets the header `X-PyTorrent-Signature: sha256=<HMAC of the body>`.

## Sonarr, Radarr and other programs

pyTorrent offers the Web API of qBittorrent (version 4.6), so programs made for qBittorrent can use it directly. Add a download client of the type **qBittorrent**; **Tools > Sonarr / Radarr** shows the values for the selected profile:

| Field | Value |
| --- | --- |
| Host, Port, Use SSL | the address of pyTorrent |
| URL Base | `qbt/<profile id>`, or empty for the default profile |
| Username, Password | a pyTorrent login with write access to the profile. An API token also works as the password, with any username |
| API Key (newer versions) | an API token instead of username and password |
| Category | one for each program, for example `tv-sonarr` |

With an external authentication provider there are no local passwords, so use an API token. A reverse proxy with its own login page must let `/qbt/` and `/api/v2/` through without that page, or the program must connect to the port of pyTorrent directly. These paths always require a pyTorrent login or token when authentication is enabled.

- The category is the first label of a torrent, other labels are tags. A category can have its own directory (`createCategory` with `savePath`); without one the default directory of the profile is used.
- Seed ratio and seed time set in the program are kept by pyTorrent. It stops the torrent at the limit, checked every minute, and the program then removes it. A torrent that was stopped by a ratio group also counts as finished.
- When rTorrent is slow or restarting, an added torrent waits in the job queue and is listed as queued. When the torrent list is unknown, the API answers with an error instead of an empty list.
- "First" priority sets the rTorrent priority to high, which Smart Queue starts first. "Force start" also excludes the torrent from Smart Queue.
- rTorrent has no sequential download, so this option is ignored. Options that change the running qBittorrent program are not offered.

## Troubleshooting

### Service does not start

```bash
journalctl -u pytorrent -n 100 --no-pager
systemctl status pytorrent
```

### rTorrent connection fails

Check that rTorrent exposes SCGI locally and that the pyTorrent profile uses the same port:

```text
scgi://127.0.0.1:5000/RPC2
```

### rTorrent does not answer for minutes

While rTorrent is silent, a bar under the toolbar tells what it is doing (starting, saving its session, waiting for the disk, busy, suspended, not running or hung), how far it is, and which jobs wait for it. The details need rTorrent on the same machine as pyTorrent. Outages longer than a minute are kept in the operation log. The last known torrent list stays visible and waiting jobs run by themselves afterwards.

With tens of thousands of torrents on slow disks the usual reason is the periodic session save: rTorrent rewrites the files of every torrent and answers nothing meanwhile. Put the session directory on an SSD and save it less often:

```text
schedule = session_save,3600,3600,((session.save))
```

rTorrent still saves a single torrent at once when it is added, started or stopped.

### External auth creates users without profiles

Use admin auto-create mode:

```env
PYTORRENT_AUTH_PROXY_AUTO_CREATE_ROLE=admin
```

Or grant read-write profile permissions to non-admin users:

```env
PYTORRENT_AUTH_PROXY_AUTO_CREATE_ROLE=user
PYTORRENT_AUTH_PROXY_AUTO_CREATE_PERMISSION=rw
```

### Socket.IO badge stays offline behind reverse proxy

Forward the same authenticated user header to all pyTorrent paths, including `/socket.io/`:

```nginx
auth_request_set $auth_user $upstream_http_remote_user;
proxy_set_header Remote-User $auth_user;
```

### Build logs

Source-build installers write logs to:

```text
/var/log/pytorrent-installer
```

Enable verbose installer output:

```bash
PYTORRENT_DEBUG_INSTALL=1 bash scripts/install_stack.sh
```

## Security notes

- Do not expose rTorrent SCGI directly to the public internet.
- Use HTTPS and authentication for remote access.
- Set a strong `PYTORRENT_SECRET_KEY` before production use.
- Keep auth bypass disabled unless trusted client IP/CIDR rules are required; never use HTTP hostnames as bypass identities.
- Keep `.env` out of Git. Use `.env.example` for public defaults.

## Development

```bash
. .venv/bin/activate
python app.py
```

Run a quick Python compile check:

```bash
python -m compileall pytorrent app.py wsgi.py
```

Download offline frontend assets when needed:

```bash
python scripts/download_frontend_libs.py
```

## Project structure

```text
pytorrent/                 Application package
pytorrent/routes/          Flask routes and API modules
pytorrent/services/        rTorrent, planner, queue and helper services
pytorrent/static/          Frontend JavaScript and CSS
pytorrent/templates/       HTML templates
scripts/                   Installers and maintenance tools
systemd/                   systemd service files
data/                      Runtime data directory
```

## Docker / Podman

Container deployment files are available in [`docker/`](docker/). They include:

- pyTorrent-only mode for an existing rTorrent SCGI endpoint.
- Full pyTorrent + rTorrent stack on a private container network.
- Alpine-first images with optional Debian slim variants.
- rTorrent stable-source build using upstream `v0.16.11`, plus optional Alpine/Debian package modes.

Quick full-stack start:

```bash
cd docker && cp -n .env.stack.example .env && docker compose --env-file .env -f docker-compose.stack.yml up -d --build
```

Quick pyTorrent-only start:

```bash
cd docker && cp -n .env.pytorrent.example .env && docker compose --env-file .env -f docker-compose.pytorrent.yml up -d --build
```

## License

AGPL-3