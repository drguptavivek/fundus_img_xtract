# Docker Compose Deployment

This stack runs the Fundus Image Manager, PostgreSQL, and Redis in containers. The application container listens on port 5001 and is intended to sit behind an existing reverse proxy that terminates TLS.
For Docker-based development, `develop.config.env` can be used as an override and is loaded via `docker-compose.override.yml` when present.

## Architecture Overview (Runtime + Venv Builders)

The deployment is split into **runtime services** and **venv builder services** to keep images small and isolate heavy dependencies:

### Runtime Services
- **web**: Flask/Gunicorn app (no OCR libs; PII/OCR is queued to workers)
- **celery-ocr-worker**: ZIP/PDF OCR + PII detection (Tesseract/OpenCV/PyMuPDF)
- **celery-general-worker**: Thumbnails, metadata, exports, maintenance
- **celery-beat**: Scheduled tasks only (minimal deps)
- **db**: PostgreSQL 18
- **cache**: Redis 7

### Venv Builder Services (one-time population)
These populate named volumes so runtime containers don’t build deps at startup:
- **web-venv-builder** → `web_venv`
- **ocr-venv-builder** → `ocr_venv`
- **general-venv-builder** → `general_venv`
- **beat-venv-builder** → `beat_venv`

### Key Design Notes
- **No runtime `uv sync`**: runtime services use `SKIP_UV_SYNC=true` and rely on prebuilt venv volumes.
- **Task profiles**: `CELERY_TASKS_PROFILE` limits task imports per worker (general vs OCR).
- **OCR in workers only**: API endpoints enqueue OCR/PII; they no longer run OCR inside the web container.
- **Ordering**: ZIP pipeline runs thumbnails + PDF OCR first, then queues combined metadata/PII tasks.
- **Dependency split**: `pyproject.toml` is the full dependency set for the repo, while
  `requirements-*.txt` files define minimal per-service runtime deps (web/ocr/general/beat).
  This keeps images small by avoiding OCR/ML libs in services that don’t need them.

## Fixed-port cutovers with HAProxy

On hosts where the upstream is fixed to port 5001, [the HAProxy Compose overlay](../../docker-compose.haproxy.yml) publishes that port and leaves Gunicorn on the Compose network. Enable it after the first cutover by using it as the last Compose file, or by extending its HAProxy service and resetting the web ports in the host's local override. Keep the PostgreSQL and Redis services and the upload mounts shared between the old and new app containers. Give each release its own Python dependency volumes and retain the previous volumes until the rollback window closes.

The [HAProxy configuration](../../docker/haproxy.cfg) uses `web` as its primary backend and `fundus-web-next` as its standby. Start the standby on the app network and verify it before switching. The HAProxy Runtime API listens only on loopback inside the proxy container. Use it to check backend health and switch traffic while HAProxy keeps serving on port 5001:

```bash
docker compose exec -T haproxy sh -c 'printf "show stat\n" | nc -w 3 127.0.0.1 9999'
docker compose exec -T haproxy sh -c 'printf "set server fundus_web/current state drain\n" | nc -w 3 127.0.0.1 9999'
```

Once the primary is running the new release and passes health checks, switch it back to `ready` and check that requests reach it before retiring the standby. Celery updates use a Compose stop and recreate. Redis holds queued jobs during the handoff, and the old Beat stops before its replacement starts.

### Rolling web updates

Run from the deployment checkout with the local HAProxy override active:

```sh
make rollover-web UPDATE_ARGS=--check
make rollover-web
```

Both commands stage a snapshot of the selected Git commit. Set `WEB_REF=upstream/main` to use a fetched upstream commit without changing the checkout first. The builder uses the release's `requirements-web.txt` and reuses the dependency volume for identical requirements. Configuration, uploaded files, and logs remain mounted from the deployment checkout.

The check starts an isolated candidate on `127.0.0.1:5002`, verifies its HTTP health and database revision, and stops it without moving traffic. The live update stages the HAProxy standby, switches new connections to it, waits for the existing primary requests to finish, and replaces the primary. It returns traffic to the replacement before stopping the standby. HAProxy and Celery remain running. The command requires the selected release to match the live database revision. Schedule database migrations and any supporting runtime image or worker changes separately.

Releases and previous local Compose settings are retained under `backups/web-deploy/`. If the replacement cannot be verified after the switch, the script keeps the verified standby serving and prints the path to the previous settings. To recover, restore that local override, recreate `web` while the standby serves, and set HAProxy's primary back to `ready` after it passes health checks. The loopback standby uses one Gunicorn worker while the primary is replaced.

### Cutover targets

| Target | What it replaces |
| --- | --- |
| `make rollover-web` | Web via the HAProxy standby. |
| `make rollover-workers` | The dedicated S3 worker, general worker, and OCR worker. Use this for task code changes when the schedule and web code stay the same. |
| `make update-celery` | The dedicated S3 worker, general worker, OCR worker, and Beat as one group. |
| `make update-all` | Celery first, then web, using the same commit and deployment lock. |

Set `RELEASE_REF=<commit>` to select a release. The targets default to `HEAD` and accept `UPDATE_ARGS=--check` to stage and verify without replacing live containers. They use the current runtime images and build or reuse dependency volumes by requirements checksum. Build any changed system images and apply compatible database migrations separately before the cutover. Use `update-celery` when Beat needs to load a changed schedule. A worker-only cutover keeps web serving as Redis holds queued jobs during the brief worker pause.

The `update-web` and `update-workers` names remain available for existing scripts.

The Celery cutover requires the dedicated S3 service to be the sole consumer of `s3_sync` in the proposed Compose settings. It prepares the environments, saves the Compose override, warm-stops the worker group and Beat, recreates them, and checks the replacement queues, task registration, and Beat startup. Use `make update-celery UPDATE_ARGS=--check` to verify imports before a live change. HAProxy and the standby checks are part of web cutovers. If the Celery cutover fails after changing the override, use the saved override path to identify the previous release settings.

### Application upgrade playbook

1. **Pin the live release and save the rollback assets before building.** Record the serving commit, live Alembic revision, local Compose override, and the source and dependency mounts for each service. Tag the exact running web, general worker, OCR worker, and Beat images under release-specific rollback tags before rebuilding their Compose image tags. Verify each rollback tag resolves locally and record it with the saved override and dependency volume name. A recorded image ID alone can become unusable after a rebuild. Keep the source of the live release pinned to its own snapshot or baked image. If a live container still uses `.:/app`, leave that checkout intact and build from a separate checkout or release archive. Gunicorn runs without automatic reload and Celery loads its task modules at startup. Templates, static files, and lazy imports can still be read from the source mount after startup.
2. **Build the replacement containers and environments.** Regenerate the locked dependency exports if dependencies changed. From the staged checkout, build `web`, `celery-general-worker`, `celery-ocr-worker`, `celery-beat`, and their four `*-venv-builder` images. Use release-specific or dependency-hash volume names for `web_venv`, `general_venv`, `ocr_venv`, and `beat_venv`. Populate them using the matching builders, for example `docker compose -f docker-compose.yml -f <candidate-override> run --rm --no-deps general-venv-builder`. Check the effective source, environment, upload, and log mounts before starting any candidate. The release snapshot or baked image supplies the application code. The upload and log mounts continue to use their existing storage.
3. **Verify the release in each environment.**
   - Run the focused pytest suite on `test-db` with a writable test media directory. Confirm Alembic applied the expected revision in the test output. The test fixture can fall back to creating tables from the models.
   - Smoke-test the backup entry point using the host's locked base environment, which can have different packages from web. Check startup imports in the fresh web, general, OCR, and Beat environments. For general and OCR, check that new tasks are registered and routed to the right queues. Verify Beat using `celery_beat_app` and its configured scheduler. Importing the worker task package exercises a different dependency profile from Beat's startup. Keep the production Beat as the only scheduler connected to the live broker during preflight.
4. **Verify the backup and apply any compatible migration before the web preflight.** Check that the new backup archive passes its recorded checksum and that `tar -tzf` lists the SQL dump. If the backup command reports an error after writing the archive, use the traceback to identify the failed step and verify the local artifact independently. Record cloud-copy status separately if cloud sync is configured. If the old and new versions can both use the upgraded schema, apply the migration with a bounded lock wait and confirm the live revision. Defer schema cleanup until after the rollback window. If both versions cannot overlap safely, use a maintenance window and drain producers and workers before migrating. Run `make update-web WEB_REF=<commit> WEB_UPDATE_ARGS=--check` once the live revision matches the candidate's head. It starts the standby with startup migrations and maintenance schedules disabled and leaves public traffic on the primary.
5. **Replace Celery, then roll web through HAProxy.** Check active and reserved jobs before running `make update-all RELEASE_REF=<commit>`. The command verifies the web candidate, warm-stops and recreates the Celery workers and Beat together, then hands web traffic through the standby. It recreates app services with `--no-deps` so PostgreSQL, Redis, and HAProxy stay up. Sample the health endpoint on HAProxy's port `5001` throughout. If the replacement primary fails verification after the switch, keep the healthy standby serving while recovering the primary.
6. **Verify the cutover and retain the way back.** Confirm HAProxy routes to the healthy primary, and check representative routes through the proxy using the normal HTTPS forwarding behavior. Record the health-sample results, the live Alembic revision, both workers' queues and responses, Beat startup, and the source and environment mounts of all replacement containers. Keep the tagged prior images, source snapshot, dependency volumes, Compose override, and verified backup through the observation window. Roll application containers back to those assets while the schema supports the prior release. If the schema is incompatible, follow the approved database recovery plan.

## 1. Prepare environment variables

1. Copy `deploy.config.env.example` to `deploy.config.env` (non-sensitive runtime config).
2. Copy `deploy.secrets.env.example` to `deploy.secrets.env` and fill in strong credentials.
3. Keep `deploy.secrets.env` restricted (permissions 600) and out of version control.
4. (Development only) Copy `develop.config.env.example` to `develop.config.env` for dev overrides.




## Integration of Redis Configuration Components

The system implements a flexible Redis configuration system that integrates three key components: [`deploy.secrets.env`](deploy.secrets.env:1), [`docker-compose.yml`](docker-compose.yml:1), and [`utils/redis_connection.py`](utils/redis_connection.py:1). Here's how they work together:

### 1. Environment Variables Configuration (`deploy.secrets.env`)

The [`deploy.secrets.env`](deploy.secrets.env:17-21) file  contains all Redis configuration variables:
```bash
# Redis
REDIS_PASSWORD="Aemae6ca-moeFei3e-Ahk3Gua3-eew6pieC"
REDIS_HOST=redis
REDIS_HOST_LOCAL=127.0.0.1
REDIS_PORT=6379
REDIS_DB=0
```

This follows the same pattern as PostgreSQL, providing:
- **REDIS_HOST**: For Docker environments (set to "redis" to match the service name)
- **REDIS_HOST_LOCAL**: For local development (set to "127.0.0.1")
- **REDIS_PASSWORD**: Authentication credentials
- **REDIS_PORT** and **REDIS_DB**: Connection parameters

### 2. Docker Configuration (`docker-compose.yml`)

The [`docker-compose.yml`](docker-compose.yml:17-21)  passes these environment variables to the application container:
```yaml
environment:
  REDIS_HOST: ${REDIS_HOST}
  REDIS_PORT: ${REDIS_PORT}
  REDIS_DB: ${REDIS_DB}
  REDIS_PASSWORD: ${REDIS_PASSWORD}
```

This replaces the previous hardcoded `REDIS_URL` and allows the application to construct the Redis URL dynamically.

### 3. Centralized Connection Logic (`utils/redis_connection.py`)

The [`utils/redis_connection.py`](utils/redis_connection.py:15) module provides the [`build_redis_url()`](utils/redis_connection.py:15) function that:

1. **Implements Priority-Based Host Selection**:
   - First checks `REDIS_HOST_OVERRIDE` (for temporary overrides)
   - Then checks `REDIS_HOST_LOCAL` (for local development)
   - Then uses `REDIS_HOST` (for Docker environments)
   - Falls back to "127.0.0.1" if none are set

2. **Constructs the Redis URL**:
   ```python
   redis_url = f"redis://{password_part}{redis_host}:{redis_port}/{redis_db}"
   ```

3. **Handles Password Authentication**:
   - URL-encodes the password for safety
   - Only includes password if it exists

### 4. Integration with Rate Limiter

The [`utils/rate_limiter.py`](utils/rate_limiter.py:1) now imports and uses the centralized function:
```python
from utils.redis_connection import build_redis_url

app.config['RATELIMIT_REDIS_URL'] = build_redis_url()
```

### How It Works in Different Environments:

**Docker Environment**:
- `REDIS_HOST=redis` (matches the Redis service name in docker-compose)
- `build_redis_url()` returns: `redis://:password@redis:6379/0`

**Local Development**:
- `REDIS_HOST_LOCAL=127.0.0.1` (overrides the Docker host)
- `build_redis_url()` returns: `redis://:password@127.0.0.1:6379/0`

**Temporary Override**:
- Set `REDIS_HOST_OVERRIDE=custom-host` for testing
- `build_redis_url()` returns: `redis://:password@custom-host:6379/0`

This implementation provides the same flexible environment switching for Redis that PostgreSQL already had, allowing seamless transitions between Docker-based development and local development without changing code.




## DATABASE

The system implements a flexible PostgreSQL configuration system that integrates three key components: [`deploy.secrets.env`](deploy.secrets.env.example:1), [`docker-compose.yml`](docker-compose.yml:1), and [`models.py`](models.py:1). Here's how they work together:

### 1. Environment Variables Configuration (`deploy.secrets.env`)

The [`deploy.secrets.env.example`](deploy.secrets.env.example:7-12) file contains all PostgreSQL configuration variables:
```bash
# PostgreSQL
POSTGRES_APP_DB=fundus_app
POSTGRES_APP_USER=fundus_user
POSTGRES_APP_PASSWORD=change-this-password
POSTGRES_HOST=db
POSTGRES_PORT=5432
```

This provides:
- **POSTGRES_APP_DB**: Database name for the application
- **POSTGRES_APP_USER**: Database user for the application
- **POSTGRES_APP_PASSWORD**: Authentication credentials
- **POSTGRES_HOST**: For Docker environments (set to "db" to match the service name)
- **POSTGRES_PORT**: Connection port (default 5432)

### 2. Docker Configuration (`docker-compose.yml`)

The [`docker-compose.yml`](docker-compose.yml:28-49) configures the PostgreSQL service and passes environment variables:

### Database Service Configuration:
```yaml
db:
  image: postgres:18-alpine
  container_name: fundus-img-xtract-db
  env_file:
    - deploy.config.env
    - deploy.secrets.env
  environment:
    POSTGRES_DB: ${POSTGRES_APP_DB}
    POSTGRES_USER: ${POSTGRES_APP_USER}
    POSTGRES_PASSWORD: ${POSTGRES_APP_PASSWORD}
    POSTGRES_PORT: ${POSTGRES_PORT:-5432}
  ports:
    - "${POSTGRES_PORT:-5432}:5432"
  volumes:
    - postgres_data:/var/lib/postgresql
  healthcheck:
    test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_APP_USER} -d ${POSTGRES_APP_DB}"]
    interval: 10s
    timeout: 5s
    retries: 5
    start_period: 10s
  restart: unless-stopped
```

### Application Service Configuration:
```yaml
web:
  environment:
    DATABASE_URL: postgresql://${POSTGRES_APP_USER}:${POSTGRES_APP_PASSWORD}@db:5432/${POSTGRES_APP_DB}
```

This configuration:
- Creates a PostgreSQL container using the official Alpine image
- Passes credentials and database name from environment variables
- Exposes the port to the host for external access
- Includes health checks to ensure database readiness
- Persists data using a named volume
- Constructs the DATABASE_URL for the application container

### 3. Database Connection Logic (`models.py`)

The [`models.py`](models.py:19-50) file provides the [`_build_database_url()`](models.py:19) function that constructs the database URL:

### Priority-Based Host Selection:
1. **Explicit DATABASE_URL**: If set, uses it directly
2. **Host Override**: Checks `POSTGRES_HOST_OVERRIDE` or `POSTGRES_HOST_LOCAL` for local development
3. **Docker Host**: Uses `POSTGRES_HOST` (for Docker environments)
4. **Fallback**: Defaults to "127.0.0.1" if none are set

### URL Construction:
```python
def _build_database_url(base_dir: Path) -> str:
    """Construct a database URL from available environment variables."""
    
    explicit_url = os.getenv("DATABASE_URL")
    if explicit_url:
        return explicit_url
    
    postgres_db = (os.getenv("POSTGRES_APP_DB") or "").strip()
    postgres_user = (os.getenv("POSTGRES_APP_USER") or "").strip()
    host_override = os.getenv("POSTGRES_HOST_OVERRIDE") or os.getenv("POSTGRES_HOST_LOCAL")
    postgres_host_raw = host_override if host_override and host_override.strip() else os.getenv("POSTGRES_HOST")
    postgres_host = (postgres_host_raw or "127.0.0.1").strip()
    postgres_password = os.getenv("POSTGRES_APP_PASSWORD")
    raw_port = os.getenv("POSTGRES_PORT")
    postgres_port = raw_port.strip() if raw_port else "5432"
    
    if postgres_db and postgres_user:
        user_part = quote(postgres_user, safe="")
        password_part = ""
        if postgres_password and postgres_password.strip():
            password_part = f":{quote(postgres_password.strip(), safe='')}"
        
        host_part = postgres_host or "127.0.0.1"
        port_part = f":{postgres_port}" if postgres_port else ""
        return f"postgresql://{user_part}{password_part}@{host_part}{port_part}/{postgres_db}"
    
    _LOGGER.warning("DATABASE_URL not configured")
```


## How It Works in Different Environments:

### Docker Environment:
- `POSTGRES_HOST=db` (matches the PostgreSQL service name in docker-compose)
- `_build_database_url()` returns: `postgresql://fundus_user:password@db:5432/fundus_app`

### Local Development:
- `POSTGRES_HOST_LOCAL=127.0.0.1` (overrides the Docker host)
- `_build_database_url()` returns: `postgresql://fundus_user:password@127.0.0.1:5432/fundus_app`

### Temporary Override:
- Set `POSTGRES_HOST_OVERRIDE=custom-host` for testing
- `_build_database_url()` returns: `postgresql://fundus_user:password@custom-host:5432/fundus_app`


## Network
The docker compose file will connect all containers to a Docker network titled `fundus_img_xtract_default`

## Application Availability

The application is available on `http://localhost:5001` by default. 


## 3. Reverse proxy integration

Configure your existing proxy to forward HTTPS traffic to `http://<docker-host>:5001`. Ensure the proxy forwards `X-Forwarded-Proto=https` so Flask recognises secure requests.

## COOKIEs

Ensure that HTTP_SECURE is set to true once SSL has been set up. 
 - SESSION_COOKIE_SECURE=true

On localhost / 127.0.0.1 development, set 
 - SESSION_COOKIE_SECURE=false


## 4. Persistent data

- Application uploads/logs: bind-mounts (`./files`, `./logs`).
- PostgreSQL data: named volume `postgres_data`.
- Redis data: named volume `redis_data`.

## 5. Maintenance

- View logs: `docker compose logs -f web`.
- Rotate secrets: update `deploy.secrets.env`, then `docker compose up -d` to recreate containers.
- Database access: connect pgAdmin to `host=<docker-host> port=${POSTGRES_PORT}` using the credentials from `deploy.secrets.env`.

## 6. Cleanup

```bash
docker compose down
docker volume rm fundus-img-xtract_postgres_data fundus-img-xtract_redis_data
```

Remove bind-mounted directories only if you no longer need the data.
