# Goal

The goals of this project are:

- Containerizing a multi-tier application with Docker, building small, secure and cache-friendly images.
- Orchestrating the whole stack locally with Docker Compose, including networking, persistent storage, health checks and horizontal scaling.
- Building a CI pipeline that builds, scans and publishes the application image, using GitHub Actions.

### Application

The application (URL Shortener) is a web API for shortening links: a user submits a long URL, gets back a short code, and anyone who opens the short link is redirected to the original address. Every redirect is counted, and the statistics of a given link are available on a dedicated endpoint. The application is made of one service, plus two data stores:

- `app`: a FastAPI service that exposes the API for creating short links, redirecting and reading statistics.
- `db`: a PostgreSQL database that stores the links persistently.
- `redis`: a Redis instance used as a cache for redirects and as the click counter.

The `app` service is stateless, so it can be scaled horizontally to several replicas behind the reverse proxy.

The API exposes the following endpoints:

| Method | Path            | Description                                                        |
|--------|-----------------|--------------------------------------------------------------------|
| POST   | `/shorten`      | Body `{"url": "https://..."}`, returns the short code and link     |
| GET    | `/{code}`       | Redirects (HTTP $302$) to the original URL                         |
| GET    | `/stats/{code}` | Returns the original URL, the number of clicks and the creation date |
| GET    | `/health`       | Returns $200$ if PostgreSQL and Redis are reachable, $503$ otherwise |
| GET    | `/docs`         | Interactive API documentation (Swagger UI)                         |

## Architecture

The architecture is the following:

```mermaid
flowchart LR
    client([Client]) -- ":80" --> nginx[nginx<br/>reverse proxy]
    nginx -- ":8000" --> app1[app #1]
    nginx -- ":8000" --> app2[app #2]
    nginx -- ":8000" --> app3[app #3]
    app1 & app2 & app3 -- ":5432" --> db[(PostgreSQL)]
    app1 & app2 & app3 -- ":6379" --> redis[(Redis)]
    db --- vdb[/volume: pgdata/]
    redis --- vredis[/volume: redisdata/]
```

The components are the following:

- **nginx**: the entry point to the application. It receives client requests on port $80$ and forwards them to the `app` replicas on port $8000$, balancing the load among them.
  * It is the only service that publishes a port on the host: the `app` replicas, PostgreSQL and Redis are reachable only from inside the Docker network.
- **app**: the FastAPI service, run by `uvicorn` as a non-root user. It reads all of its configuration from environment variables and creates the `links` table automatically on first start.
  * When resolving a short code it looks it up in Redis first and falls back to PostgreSQL on a cache miss, populating the cache with a configurable TTL.
- **PostgreSQL**: stores the links (`code`, `url`, `created_at`). Its data directory is mounted on the `pgdata` named volume, so the links survive `docker compose down`.
- **Redis**: caches the `code → url` mapping and holds the click counters. Since the counters live **only** in Redis, persistence is enabled through AOF on the `redisdata` named volume, otherwise they would be lost every time the container is recreated.
- **Docker network**: all services share a user-defined bridge network and reach each other by service name (`db`, `redis`, `app`) through Docker's embedded DNS, never through `localhost`.
- **Health checks**: PostgreSQL is checked with `pg_isready`, Redis with `redis-cli ping` and the application through its `/health` endpoint. The `app` service starts only once the databases are healthy (`depends_on: condition: service_healthy`).

Secrets such as the database password are never written in the code or in the Compose file: they are read from a `.env` file that is excluded from version control.

## Repository structure

```
├── .github
│   └── workflows
│       └── build_push.yml
├── app
│   └── main.py
├── nginx
│   └── nginx.conf
├── .dockerignore
├── .env.example
├── .gitignore
├── compose.override.yml
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
└── README.md
```

### app directory

The `app` directory contains the application source code. In particular:

- `main.py`: defines the FastAPI application, the connection pool to PostgreSQL (`psycopg_pool`), the Redis client and the endpoints. The configuration is read from the following environment variables:

| Variable            | Default                                                     | Description                                   |
|---------------------|-------------------------------------------------------------|-----------------------------------------------|
| `DATABASE_URL`      | `postgresql://shortener:shortener@localhost:5432/shortener` | PostgreSQL connection string                  |
| `REDIS_URL`         | `redis://localhost:6379/0`                                  | Redis connection string                       |
| `BASE_URL`          | `http://localhost:8000`                                     | Public base address used to build `short_url` |
| `CODE_LENGTH`       | $6$                                                         | Length of the generated short codes           |
| `CACHE_TTL_SECONDS` | $3600$                                                      | TTL of the cached redirects                   |

### Docker files

- `Dockerfile`: builds the application image through a **multi-stage build**:
  * The `builder` stage installs the dependencies listed in `requirements.txt` into a virtual environment.
  * The final stage, based on `python:3.12-slim`, copies only the virtual environment and the source code, creates a dedicated non-root user and runs `uvicorn app.main:app --host 0.0.0.0 --port 8000`.
  * The layers are ordered so that dependencies are installed before the source code is copied: changing `main.py` does not invalidate the dependency layer, making rebuilds fast.
- `.dockerignore`: excludes from the build context everything that is not needed in the image (`.git`, `.env`, `__pycache__`, virtual environments), keeping the context small and preventing secrets from ending up in the image.
- `docker-compose.yml`: defines the `nginx`, `app`, `db` and `redis` services, the network, the `pgdata` and `redisdata` named volumes and the health checks.
- `compose.override.yml`: development-only overrides, applied automatically by `docker compose up`. It bind-mounts the `app` directory into the container and starts `uvicorn` with `--reload`, so code changes are picked up without rebuilding the image.
- `.env.example`: template of the `.env` file, listing every variable required by the stack without real values.

### nginx directory

- `nginx.conf`: configures nginx as a reverse proxy. It defines an `upstream` pointing to the `app` service on port $8000$: when the service is scaled, Docker's DNS returns the addresses of all replicas and nginx balances requests among them. The `resolver` directive points nginx to Docker's embedded DNS (`127.0.0.11`) and the `resolve` parameter makes it re-resolve the name periodically, so new replicas are picked up without restarting nginx.

### Workflows

The `.github/workflows` directory contains the workflow that implements the CI pipeline:

- `build_push.yml`: contains three steps:
  * `build`: builds the application image with Docker Buildx, using the GitHub Actions cache to speed up subsequent builds.
  * `scan`: scans the image for known vulnerabilities with Docker Scout, failing the job on critical CVEs that already have a fix. Docker Scout requires a Docker Hub account, whose credentials are read from the `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` repository secrets.
  * `push`: runs only on the `main` branch and publishes the image to the GitHub Container Registry (GHCR), tagged with both `latest` and the commit SHA. Authentication to GHCR uses the built-in `GITHUB_TOKEN`, so no extra secret is required for the push.

---

# Setup

### Installing Docker

Docker Engine and the Docker Compose plugin are required. On Windows and macOS, install **Docker Desktop**; on Linux, install Docker Engine and the `docker-compose-plugin` package. Verify the installation with:

```
docker --version
docker compose version
```

### Creating the environment file

Copy the template and set your own values, in particular the database password:

```
cp .env.example .env
```

### Starting the stack

To build the image and start every service:

```
docker compose up -d --build
```

To start the stack without the development overrides (that is, as it would run in production):

```
docker compose -f docker-compose.yml up -d --build
```

---

# Using the application

The application is reachable at `http://localhost` on port $80$. To create a short link, follow it and read its statistics:

```
curl -X POST http://localhost/shorten -H "Content-Type: application/json" -d '{"url": "https://www.docker.com"}'
curl -i http://localhost/<code>
curl http://localhost/stats/<code>
```

To test horizontal scaling, the `app` service can be scaled to three replicas, and the logs show requests being served by different containers:

```
docker compose up -d --scale app=3
docker compose logs -f app
```

To verify persistence, tear the stack down and bring it up again: the links and the click counters must still be there.

---

# Destroying the stack

To stop and remove the containers and the network, keeping the data:

```
docker compose down
```

To also delete the named volumes, and therefore every link and counter stored:

```
docker compose down -v
```
