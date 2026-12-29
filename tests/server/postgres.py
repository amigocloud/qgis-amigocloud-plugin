"""One throwaway PostgreSQL 9.3 + PostGIS container per test run.

The container lives as long as this process holds its stdin open, so it goes
away (with its data, which is in memory) even if the test run is killed.
"""
import atexit
import os
import secrets
import subprocess
import threading
import time

try:
    import psycopg2
except ImportError:
    psycopg2 = None

IMAGE_SUFFIX = "postgresprojects:9.3"
IMAGE_VARIABLE = "AC_TEST_PG_IMAGE"
TEMPLATE = "ac_template"

SCRIPT = """
/docker-entrypoint.sh postgres -c fsync=off -c full_page_writes=off -c max_connections=200 &
cat > /dev/null
kill -INT $!
wait
"""


class Unavailable(Exception):
    """The test database cannot run on this machine."""


def find_image():
    """Name of the local image. Images are never pulled."""
    try:
        out = subprocess.run(
            ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unavailable("docker is not available (%s)" % type(exc).__name__)
    if out.returncode:
        raise Unavailable("docker is not usable: " + out.stderr.strip()[:200])
    names = out.stdout.split()
    wanted = os.environ.get(IMAGE_VARIABLE)
    for name in names:
        if name == wanted or (not wanted and name.endswith(IMAGE_SUFFIX)):
            return name
    raise Unavailable(
        "no local PostgreSQL 9.3 + PostGIS image (%s); set %s to use another one"
        % (wanted or "*" + IMAGE_SUFFIX, IMAGE_VARIABLE))


class Postgres:
    def __init__(self):
        if psycopg2 is None:
            raise Unavailable("psycopg2 is not installed")
        image = find_image()
        self.name = "ac-plugin-test-pg-%d-%s" % (os.getpid(), secrets.token_hex(3))
        self.password = secrets.token_hex(16)
        self.counter = 0
        self.lock = threading.Lock()
        self.process = subprocess.Popen(
            ["docker", "run", "--rm", "-i", "--pull=never", "--name", self.name,
             "-p", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data",
             "-e", "POSTGRES_PASSWORD", "--entrypoint", "bash", image, "-c", SCRIPT],
            env=dict(os.environ, POSTGRES_PASSWORD=self.password),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        atexit.register(self.stop)
        try:
            self.port = self._wait_ready(90)
            self._make_template()
        except BaseException:
            self.stop()
            raise

    def _wait_ready(self, seconds):
        deadline = time.monotonic() + seconds
        port = None
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise Unavailable("the PostgreSQL container stopped while starting")
            if port is None:
                out = subprocess.run(["docker", "port", self.name, "5432"],
                                     capture_output=True, text=True)
                if out.returncode == 0 and out.stdout.strip():
                    port = int(out.stdout.split()[0].rsplit(":", 1)[1])
            else:
                try:
                    psycopg2.connect(self.dsn("postgres", port)).close()
                    return port
                except psycopg2.OperationalError:
                    pass
            time.sleep(0.1)
        raise Unavailable("the PostgreSQL container did not start in %d s" % seconds)

    def dsn(self, database, port=None):
        return "host=127.0.0.1 port=%d user=postgres password=%s dbname=%s connect_timeout=5" % (
            port or self.port, self.password, database)

    def _admin(self, database, *statements):
        conn = psycopg2.connect(self.dsn(database))
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                for statement in statements:
                    cur.execute(statement)
        finally:
            conn.close()

    def _make_template(self):
        self._admin("postgres", "CREATE DATABASE " + TEMPLATE)
        self._admin(TEMPLATE, "CREATE EXTENSION postgis", 'CREATE EXTENSION "uuid-ossp"')

    def create_database(self):
        with self.lock:
            self.counter += 1
            name = "project_%d" % self.counter
            self._admin("postgres", "CREATE DATABASE %s TEMPLATE %s" % (name, TEMPLATE),
                        "ALTER DATABASE %s SET timezone TO 'UTC'" % name)
        return name

    def drop_database(self, name):
        self._admin(
            "postgres",
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='%s'" % name,
            "DROP DATABASE %s" % name)

    def stop(self):
        atexit.unregister(self.stop)
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(15)
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
                self.process.wait(15)


_shared = None
_failure = None
_shared_lock = threading.Lock()


def shared():
    """The container of this test run, started on first use."""
    global _shared, _failure
    with _shared_lock:
        if _failure:
            raise Unavailable(_failure)
        if _shared is None or _shared.process.poll() is not None:
            try:
                _shared = Postgres()
            except Unavailable as exc:
                _failure = str(exc)
                raise
        return _shared
