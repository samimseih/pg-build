#!/usr/bin/env python3

import os
import re
import sys
import shutil
import subprocess
import argparse
import logging
import glob
import shlex
from pathlib import Path
from typing import Optional, Union

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger(__name__)

# -----------------------------
# Utility runner
# -----------------------------
def run(command: Union[str, list], **kwargs) -> subprocess.CompletedProcess:
    if isinstance(command, list):
        log.info(f"🔀 {' '.join(shlex.quote(str(c)) for c in command)}")
    else:
        log.info(f"🔀 {command}")

    return subprocess.run(
        command,
        shell=isinstance(command, str),
        check=kwargs.get("check", True),
        cwd=kwargs.get("cwd"),
        env=kwargs.get("env"),
        stdout=subprocess.PIPE if kwargs.get("capture_output") else None,
        stderr=subprocess.PIPE if kwargs.get("capture_output") else None,
        text=True,
    )

# -----------------------------
# Stop any running PostgreSQL instance
# -----------------------------
def stop_postgres(pg_home: Path, pgdata: Path, port: int):
    if not pgdata.exists():
        return

    log.info(f"🛑 Stopping PostgreSQL cluster at {pgdata} (port {port}) if running...")
    pg_ctl_path = pg_home / "bin/pg_ctl"
    env = os.environ.copy()
    env["PGDATA"] = str(pgdata)

    try:
        if pg_ctl_path.exists():
            run([str(pg_ctl_path), "-D", str(pgdata), "stop", "-m", "fast"], env=env, check=False)
    except Exception:
        pass

    # Kill any remaining processes on the port (macOS compatible)
    try:
        result = subprocess.run(
            f"lsof -ti tcp:{port}",
            shell=True,
            capture_output=True,
            text=True,
            check=False
        )
        if result.stdout.strip():
            pids = result.stdout.strip().split('\n')
            for pid in pids:
                subprocess.run(f"kill -9 {pid}", shell=True, check=False)
    except Exception:
        pass

    # Remove stale PID file if it exists
    pid_file = pgdata / "postmaster.pid"
    if pid_file.exists():
        try:
            pid_file.unlink()
            log.info(f"🧹 Removed stale PID file: {pid_file}")
        except Exception:
            pass

# -----------------------------
# Worktree setup
# -----------------------------
CF_REMOTE = "commitfest"
CF_DEFAULT_URL = "https://github.com/postgresql-cfbot/postgresql.git"


def parse_cf_entry(entry: str) -> int:
    """Return the commitfest patch ID from an ID, a cf/N ref, or a commitfest URL.

    Accepts e.g. "7763", "cf/7763", "https://commitfest.postgresql.org/patch/7763/".
    """
    m = re.search(r"(\d+)/?$", entry.strip())
    if not m:
        raise ValueError(f"cannot parse commitfest entry from {entry!r}")
    return int(m.group(1))


def fetch_cf_branch(repo_root: Path, cf_id: int, cf_url: str) -> str:
    """Make sure the cfbot remote exists and fetch only its cf/<id> branch.

    The cfbot repository has thousands of branches, so the remote is added with
    skipFetchAll so that the "git fetch --all" done elsewhere never pulls them
    all; only the requested branch is fetched, into commitfest/cf/<id>.
    Returns the remote-tracking ref.
    """
    remotes = subprocess.run(["git", "remote"], cwd=repo_root,
                             capture_output=True, text=True).stdout.splitlines()
    if CF_REMOTE not in remotes:
        log.info(f"🔗 Adding {CF_REMOTE} remote ({cf_url})")
        run(["git", "remote", "add", "--no-tags", CF_REMOTE, cf_url], cwd=repo_root)
    else:
        current = subprocess.run(["git", "remote", "get-url", CF_REMOTE], cwd=repo_root,
                                 capture_output=True, text=True).stdout.strip()
        if current != cf_url:
            log.info(f"🔗 Updating {CF_REMOTE} URL: {current} → {cf_url}")
            run(["git", "remote", "set-url", CF_REMOTE, cf_url], cwd=repo_root)
    run(["git", "config", f"remote.{CF_REMOTE}.skipFetchAll", "true"], cwd=repo_root)

    branch = f"cf/{cf_id}"
    remote_ref = f"{CF_REMOTE}/{branch}"
    log.info(f"⬇️ Fetching {branch} from {CF_REMOTE}")
    run(["git", "fetch", "--no-tags", CF_REMOTE,
         f"+refs/heads/{branch}:refs/remotes/{remote_ref}"], cwd=repo_root)
    return remote_ref


def setup_worktree(repo_root: Path,
                   worktree_dir: Path,
                   branch: Optional[str],
                   tag: Optional[str],
                   commit: Optional[str],
                   repo_url: str,
                   upstream_url: Optional[str] = None,
                   cf_id: Optional[int] = None,
                   cf_url: str = CF_DEFAULT_URL) -> Path:
    repo_root = repo_root.resolve()
    worktree_dir = worktree_dir.resolve()
    repo_root.parent.mkdir(parents=True, exist_ok=True)

    # Clone repo if missing
    if not repo_root.exists() or not (repo_root / ".git").exists():
        if repo_root.exists():
            shutil.rmtree(repo_root)
        log.info(f"⬇️ Cloning repository into {repo_root}")
        run(["git", "clone", repo_url, str(repo_root)])

    # Ensure upstream remote exists
    upstream = upstream_url or repo_url
    existing_remotes = subprocess.run(
        ["git", "remote"], cwd=repo_root, capture_output=True, text=True
    ).stdout.splitlines()
    if "upstream" not in existing_remotes:
        log.info("🔗 Adding upstream remote")
        run(["git", "remote", "add", "upstream", upstream], cwd=repo_root)
        run(["git", "fetch", "upstream"], cwd=repo_root)

    # Verify and correct remote URLs if they don't match
    for remote, expected_url in [("origin", repo_url), ("upstream", upstream)]:
        if remote in existing_remotes:
            current_url = subprocess.run(
                ["git", "remote", "get-url", remote], cwd=repo_root, capture_output=True, text=True
            ).stdout.strip()
            if current_url != expected_url:
                log.info(f"🔗 Updating {remote} URL: {current_url} → {expected_url}")
                run(["git", "remote", "set-url", remote, expected_url], cwd=repo_root)

    checkout_ref = f"cf/{cf_id}" if cf_id is not None else (branch or tag or commit)
    if not checkout_ref:
        log.error("❌ Must supply branch, tag, commit, or commitfest entry.")
        sys.exit(1)

    # Ensure repo is ready
    run(["git", "status"], cwd=repo_root)
    run(["git", "fetch", "--all"], cwd=repo_root)
    run(["git", "worktree", "prune"], cwd=repo_root)

    cf_remote_ref = fetch_cf_branch(repo_root, cf_id, cf_url) if cf_id is not None else None

    # Remove existing worktree if present
    if worktree_dir.exists():
        run(["git", "worktree", "remove", "--force", str(worktree_dir)], cwd=repo_root, check=False)
        shutil.rmtree(worktree_dir, ignore_errors=True)

    # -----------------------------
    # Check if branch is already used in another worktree
    result = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True
    ).stdout.splitlines()

    branches_in_use = set()
    for line in result:
        if line.startswith("branch refs/heads/"):
            branches_in_use.add(line.split("/")[-1])

    # Determine the best remote base: prefer upstream, fall back to origin
    upstream_refs = subprocess.run(
        ["git", "branch", "-r", "--format", "%(refname:short)"],
        cwd=repo_root, capture_output=True, text=True
    ).stdout.splitlines()

    if f"upstream/{checkout_ref}" in upstream_refs:
        remote_base = f"upstream/{checkout_ref}"
    else:
        remote_base = f"origin/{checkout_ref}"
    if not cf_remote_ref:
        log.info(f"📌 Basing worktree on {remote_base}")

    # Commitfest entry: local branch cf/<id> reset to the cfbot branch
    if cf_remote_ref:
        cf_in_use = any(line == f"branch refs/heads/{checkout_ref}" for line in result)
        local_branch = f"{checkout_ref}_{worktree_dir.name}" if cf_in_use else checkout_ref
        if cf_in_use:
            log.info(f"⚠️ Branch {checkout_ref} is already used in another worktree, using {local_branch}")
        log.info(f"📌 Basing worktree on {cf_remote_ref}")
        run(["git", "worktree", "add", "-B", local_branch,
             str(worktree_dir), cf_remote_ref], cwd=repo_root)
    # For commits, create detached HEAD worktree
    elif commit:
        run(["git", "worktree", "add", "--detach", str(worktree_dir), checkout_ref], cwd=repo_root)
    elif checkout_ref in branches_in_use:
        unique_branch = f"{checkout_ref}_{worktree_dir.name}"
        log.info(f"⚠️ Branch {checkout_ref} is already used in another worktree, creating unique branch: {unique_branch}")

        # ---- FIX: delete existing local branch before recreating ----
        existing_branches = subprocess.run(
            ["git", "branch", "--format", "%(refname:short)"],
            cwd=repo_root,
            capture_output=True,
            text=True
        ).stdout.splitlines()

        if unique_branch in existing_branches:
            # Remove any worktree still using this branch before deleting it
            wt_porcelain = subprocess.run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=repo_root, capture_output=True, text=True
            ).stdout
            wt_path = None
            for block in wt_porcelain.split("\n\n"):
                if f"branch refs/heads/{unique_branch}" in block:
                    for bline in block.splitlines():
                        if bline.startswith("worktree "):
                            wt_path = bline[len("worktree "):]
                            break
                    break
            if wt_path:
                log.info(f"🧹 Removing worktree at {wt_path} (holds branch {unique_branch})")
                run(["git", "worktree", "remove", "--force", wt_path], cwd=repo_root, check=False)

            log.info(f"🧹 Deleting existing local branch {unique_branch}")
            run(["git", "branch", "-D", unique_branch], cwd=repo_root)
        # -------------------------------------------------------------

        run(["git", "worktree", "add", "-b", unique_branch,
             str(worktree_dir), remote_base], cwd=repo_root)
    else:
        # Reset local branch to latest upstream/origin before creating worktree
        run(["git", "branch", "-f", checkout_ref, remote_base], cwd=repo_root, check=False)
        run(["git", "worktree", "add", str(worktree_dir), checkout_ref], cwd=repo_root)

    log.info(f"🔀 Worktree ready at {worktree_dir}")
    return worktree_dir

# -----------------------------
# Activation script
# -----------------------------
def activate_script(pg_home: Path,
                    pgdata: Path,
                    port: int,
                    script_name: Path,
                    pg_bsd_indent_path: Path,
                    build_system: str = "meson",
                    build_dir: Optional[Path] = None) -> Path:

    exports = [
        f"export PGHOME={pg_home}",
        f"export PATH={pg_home}/bin:{pg_bsd_indent_path}:$PATH",
        f"export LD_LIBRARY_PATH={pg_home}/lib",
        f"export PGDATA={pgdata}",
        f"export PGUSER=postgres",
        f"export PGDATABASE=postgres",
        f"export PGPORT={port}",
        f"alias PG_START=\"pg_ctl -D {pgdata} start\"",
        f"alias PG_STOP=\"pg_ctl -D {pgdata} stop\"",
        "",
        "# Build/Test helper functions",
    ]

    if build_system == "meson":
        if build_dir is None:
            raise ValueError("build_dir is required for meson activation scripts")
        exports += [
            f"export PGBUILD_BUILD_DIR={build_dir}",
            "",
        ]

    if build_system == "make":
        exports += [
            'function pg_check_extension() {',
            '    make -C contrib/$1 check',
            '}',
            '',
            'function pg_check_world() {',
            '    make check-world -j$(nproc)',
            '}',
            '',
            'function pg_build_docs() {',
            '    make docs',
            '}',
            '',
            'function pg_build() {',
            '    if [ "$#" -eq 0 ]; then',
            '        make -j$(nproc) install',
            '    else',
            '        make "$@"',
            '    fi',
            '}',
            '',
            'function pg_run_suite() {',
            '    make check -C src/test/$1',
            '}',
            '',
            'function pg_list_tests() {',
            "    echo 'pg_list_tests is not available with make builds'",
            '}',
        ]
    else:
        exports += [
            'function pg_check_extension() {',
            '    meson test -q --print-errorlogs -C "$PGBUILD_BUILD_DIR" --suite setup --suite "$1"',
            '}',
            '',
            'function pg_check_world() {',
            '    meson test -q --print-errorlogs -C "$PGBUILD_BUILD_DIR" --no-rebuild',
            '}',
            '',
            'function pg_build_docs() {',
            '    ninja -C "$PGBUILD_BUILD_DIR" docs',
            '}',
            '',
            'function pg_build() {',
            '    if [ "$#" -eq 0 ]; then',
            '        ninja -C "$PGBUILD_BUILD_DIR" install install-test-files',
            '    else',
            '        ninja -C "$PGBUILD_BUILD_DIR" "$@"',
            '    fi',
            '}',
            '',
            'function pg_list_tests() {',
            '    meson test -C "$PGBUILD_BUILD_DIR" --list',
            '}',
            '',
            'function pg_test() {',
            '    if [ "$#" -eq 0 ]; then',
            '        meson test -v -C "$PGBUILD_BUILD_DIR" --no-rebuild',
            '    else',
            '        meson test -v -C "$PGBUILD_BUILD_DIR" --no-rebuild "$@"',
            '    fi',
            '}',
            '',
            'function pg_run_suite() {',
            '    # Force initdb-template regeneration. meson caches',
            '    # tmp_install/initdb-template and does not rebuild it after a',
            '    # git checkout, so a stale template yields false regress diffs',
            '    # (or false passes) when verifying a series per-commit.',
            '    rm -rf "$PGBUILD_BUILD_DIR/tmp_install"',
            '    meson test -v -C "$PGBUILD_BUILD_DIR" --suite setup',
            '    meson test -v -C "$PGBUILD_BUILD_DIR" --no-rebuild --suite "$1"',
            '}',
            '',
            'function pg_run_pg_regress_one() {',
            '    if [ "$#" -lt 2 ]; then',
            "        echo 'usage: pg_run_pg_regress_one <meson-test-name> <test> [test ...]' >&2",
            '        return 2',
            '    fi',
            '    local meson_test_name="$1"',
            '    shift',
            '    # Force initdb-template regeneration. meson caches',
            '    # tmp_install/initdb-template and does not rebuild it after a',
            '    # git checkout, so a stale template yields false regress diffs',
            '    # (or false passes) when verifying a series per-commit.',
            '    rm -rf "$PGBUILD_BUILD_DIR/tmp_install"',
            '    meson test -v -C "$PGBUILD_BUILD_DIR" --suite setup',
            '    python3 - "$meson_test_name" "$PGBUILD_BUILD_DIR" "$@" <<\'PY\'',
            'import json',
            'import os',
            'import hashlib',
            'import shutil',
            'import subprocess',
            'import sys',
            'from pathlib import Path',
            '',
            'meson_test_name = sys.argv[1]',
            'build_dir = Path(sys.argv[2])',
            'tests = sys.argv[3:]',
            '',
            "intro_tests = json.loads((build_dir / 'meson-info/intro-tests.json').read_text())",
            "entry = next((t for t in intro_tests if t.get('name') == meson_test_name), None)",
            'if entry is None:',
            "    raise SystemExit(f'unknown meson test entry: {meson_test_name}')",
            '',
            "cmd = entry.get('cmd', [])",
            "if '--' not in cmd:",
            "    raise SystemExit(f'meson test entry is not pg_regress-backed: {meson_test_name}')",
            "sep = cmd.index('--')",
            'tail = cmd[sep + 1:]',
            "if not tail or 'pg_regress' not in Path(tail[0]).name:",
            "    raise SystemExit(f'meson test entry is not pg_regress-backed: {meson_test_name}')",
            '',
            "safe_name = meson_test_name.replace('/', '_')",
            "test_suffix = '_'.join(tests)",
            "output_dir = build_dir / 'testrun' / safe_name / test_suffix",
            "temp_instance = output_dir / 'tmp_check'",
            "sock_dir = build_dir / '.pg_regress_sock' / hashlib.sha1(meson_test_name.encode()).hexdigest()[:12]",
            'shutil.rmtree(output_dir, ignore_errors=True)',
            'output_dir.parent.mkdir(parents=True, exist_ok=True)',
            'sock_dir.mkdir(parents=True, exist_ok=True)',
            '',
            'filtered = []',
            'port = None',
            'skip_next = False',
            'for i, arg in enumerate(tail):',
            '    if skip_next:',
            '        skip_next = False',
            '        continue',
            "    if arg == '--port':",
            '        port = tail[i + 1]',
            '        skip_next = True',
            '        continue',
            "    if arg in ('--outputdir', '--temp-instance'):",
            '        skip_next = True',
            '        continue',
            '    filtered.append(arg)',
            '',
            'run_cmd = filtered + [',
            "    '--outputdir', str(output_dir),",
            "    '--temp-instance', str(temp_instance),",
            ']',
            'if port is not None:',
            "    run_cmd.extend(['--port', port])",
            'run_cmd += tests',
            '',
            'env = os.environ.copy()',
            "env.update(entry.get('env', {}))",
            "env['PATH'] = env.get('PATH', '') + ':/usr/bin:/bin'",
            "env['PG_REGRESS_SOCK_DIR'] = str(sock_dir)",
            '',
            'subprocess.run(run_cmd, cwd=build_dir, env=env, check=True)',
            'PY',
            '}',
            '',
            'function pg_run_regress_one() {',
            '    pg_run_pg_regress_one regress/regress "$@"',
            '}',
            '',
            'function pg_run_isolation_one() {',
            '    pg_run_pg_regress_one isolation/isolation "$@"',
            '}',
            '',
            'function pg_coverage_report() {',
            '    ninja -C "$PGBUILD_BUILD_DIR" coverage-html',
            '    echo "Coverage report: $PGBUILD_BUILD_DIR/meson-logs/coveragereport/index.html"',
            '}',
            '',
            'function pg_coverage_reset() {',
            '    find "$PGBUILD_BUILD_DIR" -name "*.gcda" -delete',
            '    echo "Coverage counters reset."',
            '}',
        ]

    script_name.write_text("\n".join(exports) + "\n")
    log.info(f"✅ Wrote activation script: {script_name}")

    os.environ["PGHOME"] = str(pg_home)
    os.environ["PATH"] = f"{pg_home}/bin:{pg_bsd_indent_path}:" + os.environ.get("PATH", "")
    os.environ["LD_LIBRARY_PATH"] = f"{pg_home}/lib"
    os.environ["PGDATA"] = str(pgdata)
    os.environ["PGUSER"] = "postgres"
    os.environ["PGDATABASE"] = "postgres"
    os.environ["PGPORT"] = str(port)

    return script_name
# -----------------------------
# Init & start DB
# -----------------------------
def init_db(pg_home: Path, pgdata: Path, port: int, env: dict):
    if pgdata.exists():
        shutil.rmtree(pgdata)
    pgdata.mkdir(parents=True, exist_ok=True)
    run([str(pg_home / "bin/initdb"), "-D", str(pgdata), "-U", "postgres"], env=env)
    conf_file = pgdata / "postgresql.conf"
    conf_file.write_text(conf_file.read_text() + f"\nport = {port}\nlogging_collector = 'on'\n")

def start_db(pg_home: Path, pgdata: Path, env: dict):
    run([str(pg_home / "bin/pg_ctl"), "-D", str(pgdata), "-l", str(pgdata / "logfile"), "start"], env=env)

# -----------------------------
# Setup postgres_fdw
# -----------------------------
def setup_fdw(primary_home: Path, primary_port: int):
    log.info("🔧 Setting up postgres_fdw (loopback)...")
    env = os.environ.copy()
    env["PATH"] = f"{primary_home}/bin:" + env.get("PATH", "")
    psql = [str(primary_home / "bin/psql"), "-h", "localhost",
            "-p", str(primary_port), "-U", "postgres", "-d", "postgres", "-c"]
    run(psql + ["CREATE EXTENSION IF NOT EXISTS postgres_fdw;"], env=env)
    run(psql + [f"CREATE SERVER loopback FOREIGN DATA WRAPPER postgres_fdw "
                f"OPTIONS (host 'localhost', port '{primary_port}', dbname 'postgres');"], env=env)
    run(psql + ["CREATE USER MAPPING FOR postgres SERVER loopback "
                "OPTIONS (user 'postgres');"], env=env)
    log.info(f"✅ Foreign server 'loopback' created (localhost:{primary_port})")

# -----------------------------
# Setup streaming replication
# -----------------------------
def setup_replication(primary_home: Path, primary_data: Path, primary_port: int,
                      replica_home: Path, replica_data: Path, replica_port: int):
    import time

    log.info("🔧 Setting up streaming replication...")

    # 1. Configure primary for replication
    log.info("📝 Configuring primary server for replication...")
    primary_conf = primary_data / "postgresql.conf"
    with open(primary_conf, "a") as f:
        f.write("\n# Replication settings\n")
        f.write("wal_level = replica\n")
        f.write("max_wal_senders = 3\n")
        f.write("wal_keep_size = 64MB\n")

    # Add replication entry to pg_hba.conf
    primary_hba = primary_data / "pg_hba.conf"
    hba_content = primary_hba.read_text()
    if "replication" not in hba_content:
        with open(primary_hba, "a") as f:
            f.write("host    replication     all             127.0.0.1/32            trust\n")

    # Restart primary to apply changes
    log.info("🔄 Restarting primary to apply replication settings...")
    env = os.environ.copy()
    env["PATH"] = f"{primary_home}/bin:" + env.get("PATH", "")
    run([str(primary_home / "bin/pg_ctl"), "-D", str(primary_data), "restart",
         "-l", str(primary_data / "logfile")], env=env)

    time.sleep(2)

    # 2. Stop replica and remove its data
    log.info("🛑 Stopping replica...")
    stop_postgres(replica_home, replica_data, replica_port)

    log.info("🧹 Cleaning replica data directory...")
    if replica_data.exists():
        shutil.rmtree(replica_data)
    replica_data.mkdir(parents=True, exist_ok=True)
    # Set proper permissions for PostgreSQL
    os.chmod(replica_data, 0o700)

    # 3. Create base backup from primary
    log.info("📦 Creating base backup from primary...")
    run([str(primary_home / "bin/pg_basebackup"),
         "-h", "localhost",
         "-p", str(primary_port),
         "-U", "postgres",
         "-D", str(replica_data),
         "-Fp", "-Xs", "-P", "-R"], env=env)

    # 4. Configure replica
    log.info("📝 Configuring replica server...")
    replica_conf = replica_data / "postgresql.conf"
    with open(replica_conf, "a") as f:
        f.write(f"\n# Replica-specific settings\n")
        f.write(f"port = {replica_port}\n")
        f.write("hot_standby = on\n")

    # 5. Start replica
    log.info("🚀 Starting replica...")
    env["PATH"] = f"{replica_home}/bin:" + env.get("PATH", "")
    try:
        run([str(replica_home / "bin/pg_ctl"), "-D", str(replica_data), "start",
             "-l", str(replica_data / "logfile")], env=env)
        time.sleep(2)
    except subprocess.CalledProcessError as e:
        log.error(f"❌ Failed to start replica. Check logfile at {replica_data / 'logfile'}")
        # Try to show the last few lines of the logfile
        logfile = replica_data / "logfile"
        if logfile.exists():
            log.error("Last 20 lines of replica logfile:")
            with open(logfile) as f:
                lines = f.readlines()
                for line in lines[-20:]:
                    log.error(f"  {line.rstrip()}")
        raise

    # 6. Verify replication
    log.info("")
    log.info("✅ Replication setup complete!")
    log.info("")
    log.info("Verification:")
    log.info("-------------")

    try:
        result = run([str(primary_home / "bin/psql"),
                     "-h", "localhost", "-p", str(primary_port),
                     "-U", "postgres", "-d", "postgres",
                     "-tAc", "SELECT CASE WHEN pg_is_in_recovery() THEN 'REPLICA' ELSE 'PRIMARY' END;"],
                    env=env, capture_output=True)
        log.info(f"Primary status: {result.stdout.strip()}")

        result = run([str(replica_home / "bin/psql"),
                     "-h", "localhost", "-p", str(replica_port),
                     "-U", "postgres", "-d", "postgres",
                     "-tAc", "SELECT CASE WHEN pg_is_in_recovery() THEN 'REPLICA' ELSE 'PRIMARY' END;"],
                    env=env, capture_output=True)
        log.info(f"Replica status: {result.stdout.strip()}")
    except Exception as e:
        log.warning(f"⚠️  Could not verify replication status: {e}")

# -----------------------------
# Build helpers
# -----------------------------
def run_build(source_path: Path, pg_home: Path, args):
    """Run the build (configure/compile/install) in source_path."""
    if args.build_system == "make":
        configure_cmd = ["./configure", f"--prefix={pg_home}"]
        if args.configure_flags:
            configure_cmd.extend(shlex.split(args.configure_flags))
        run(configure_cmd, cwd=source_path, capture_output=args.capture_output)
        run(["make", "-j", str(os.cpu_count() or 4)], cwd=source_path, capture_output=args.capture_output)
        run(["make", "install"], cwd=source_path, capture_output=args.capture_output)
    else:
        build_dir = source_path / "build"
        if build_dir.exists():
            shutil.rmtree(build_dir)
        cmd = ["meson", "setup", "build", f"--prefix={pg_home}"]
        if args.meson_flags:
            cmd.extend(shlex.split(args.meson_flags))
        if args.coverage:
            cmd.append("-Db_coverage=true")
        run(cmd, cwd=source_path, capture_output=args.capture_output)
        run(["ninja"], cwd=build_dir, capture_output=args.capture_output)
        run(["ninja", "install"], cwd=build_dir, capture_output=args.capture_output)


def get_bsd_indent_path(source_path: Path, build_system: str) -> Path:
    """Return the pg_bsd_indent directory for the given build system."""
    if build_system == "make":
        return source_path / "src/tools/pg_bsd_indent"
    return source_path / "build/src/tools/pg_bsd_indent"


# -----------------------------
# Build logic
# -----------------------------
def build_instance(pg_home: Path,
                   branch: Optional[str],
                   tag: Optional[str],
                   commit: Optional[str],
                   name: str,
                   port: int,
                   skip_build: bool = False,
                   force_worktree: bool = False):

    worktrees_dir = prefix / "worktrees"
    worktrees_dir.mkdir(parents=True, exist_ok=True)
    worktree_name_final = name
    worktree_dir = worktrees_dir / worktree_name_final

    # Setup worktree if needed
    if not worktree_dir.exists() or (not skip_build and force_worktree) or args.force_worktree:
        source_path = setup_worktree(source_dir, worktree_dir, branch, tag, args.commit, args.repo_url, args.upstream_url,
                                     cf_id=getattr(args, "cf_id", None),
                                     cf_url=getattr(args, "cf_url", CF_DEFAULT_URL))
    else:
        source_path = worktree_dir
        log.info(f"⏭️  Using existing worktree at {source_path}")

    # If worktree-only, stop here
    if args.worktree_only:
        log.info(f"✅ Worktree created at {source_path}")
        return

    # Apply patches
    if args.patch and not skip_build:
        # Abort any stale git am session before applying new patches
        run(["git", "am", "--abort"], cwd=source_path, check=False)

        patch_files = []
        for p in args.patch:
            expanded = os.path.expanduser(p)
            matches = sorted(glob.glob(expanded))
            if matches:
                patch_files.extend(matches)
            else:
                # No glob match — treat as a literal path
                patch_files.append(expanded)
        if not patch_files:
            log.error(f"❌ No patch files found: {args.patch}")
            sys.exit(1)

        abs_patches = []
        for patch in sorted(patch_files):
            abs_patch = os.path.abspath(patch)
            if not os.path.isfile(abs_patch):
                log.error(f"❌ Patch file not found: {abs_patch}")
                sys.exit(1)
            abs_patches.append(abs_patch)

        log.info(f"📄 Applying {len(abs_patches)} patch(es) via git am --3way")
        run(["git", "am", "--3way"] + abs_patches, cwd=source_path)

    # Build
    if not skip_build:
        run_build(source_path, pg_home, args)

    # If build-only, stop here without initializing a cluster
    if args.build_only:
        log.info(f"✅ Build completed at {pg_home} (no cluster created)")
        return

    env = os.environ.copy()
    env["PATH"] = f"{pg_home}/bin:" + env.get("PATH", "")

    # PGDATA & activation script
    pgdata_name = name

    pgdata_dir = prefix / "pgdata" / pgdata_name
    script_file = prefix / f"activate_{pgdata_name}.sh"
    pg_bsd_indent_path = get_bsd_indent_path(source_path, args.build_system)
    activate_script(pg_home, pgdata_dir, port, script_file, pg_bsd_indent_path,
                    args.build_system, source_path / "build")

    # Stop & clean PGDATA
    stop_postgres(pg_home, pgdata_dir, port)
    if pgdata_dir.exists():
        shutil.rmtree(pgdata_dir)
    pgdata_dir.mkdir(parents=True, exist_ok=True)

    # Init & start
    init_db(pg_home, pgdata_dir, port, env)
    start_db(pg_home, pgdata_dir, env)

# -----------------------------
# Update source repository
# -----------------------------
def update_source(prefix: Path):
    source_dir = prefix / "source"

    if not source_dir.exists():
        log.info("📂 No source directory found.")
        return

    if not (source_dir / ".git").exists():
        log.info("❌ Source directory is not a git repository.")
        return

    log.info("🔄 Updating source repository...")

    try:
        # Fetch from all remotes
        run(["git", "fetch", "--all"], cwd=source_dir)

        # Prune stale remote branches
        run(["git", "remote", "prune", "origin"], cwd=source_dir, check=False)
        run(["git", "remote", "prune", "upstream"], cwd=source_dir, check=False)

        log.info("✅ Source repository updated.")
    except Exception as e:
        log.info(f"❌ Failed to update source: {e}")

# -----------------------------
# Sync fork with upstream
# -----------------------------
def sync_fork(prefix: Path):
    source_dir = prefix / "source"

    if not source_dir.exists() or not (source_dir / ".git").exists():
        log.error("❌ Source directory not found or not a git repository.")
        sys.exit(1)

    log.info("🔄 Syncing fork's master with upstream/master...")

    try:
        run(["git", "fetch", "upstream"], cwd=source_dir)
        run(["git", "checkout", "master"], cwd=source_dir)
        run(["git", "merge", "upstream/master", "--ff-only"], cwd=source_dir)
        run(["git", "push", "origin", "master"], cwd=source_dir)
        log.info("✅ Fork's master synced with upstream/master.")
    except Exception as e:
        log.error(f"❌ Failed to sync fork: {e}")
        sys.exit(1)

# -----------------------------
# Worktree branch cleanup
# -----------------------------
def worktree_branch(source_dir: Path, worktree_dir: Path) -> Optional[str]:
    """Return the local branch checked out in worktree_dir, or None.

    None covers a detached HEAD, a worktree git does not know about, or a
    failed git call.
    """
    result = run(["git", "worktree", "list", "--porcelain"],
                 cwd=source_dir, check=False, capture_output=True)
    if result.returncode != 0 or not result.stdout:
        return None
    target = worktree_dir.resolve()
    for block in result.stdout.split("\n\n"):
        path = None
        branch = None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = Path(line[len("worktree "):]).resolve()
            elif line.startswith("branch refs/heads/"):
                branch = line[len("branch refs/heads/"):]
        if path == target:
            return branch
    return None

def is_script_branch(branch: str, worktree_name: str) -> bool:
    """True if branch looks like one setup_worktree() created for this worktree.

    Those are <ref>_<worktree_name> (ref already used by another worktree)
    and cf/<id> or cf/<id>_<worktree_name> (commitfest entries).  A bare ref
    such as master or REL_17_STABLE is shared and never ours to delete.
    """
    return branch.endswith(f"_{worktree_name}") or branch.startswith("cf/")

def delete_cf_remote_ref(source_dir: Path, branch: str):
    """Drop the commitfest/cf/<id> remote-tracking ref of a deleted cf branch.

    fetch_cf_branch() fetches only the one cfbot branch needed, so once no
    local cf/<id> or cf/<id>_<worktree> branch is left, its remote-tracking
    ref is just clutter.  It is kept while another worktree's branch for the
    same entry still exists.
    """
    m = re.match(r"cf/(\d+)(?:_.*)?$", branch)
    if not m:
        return
    cf_branch = f"cf/{m.group(1)}"
    remaining = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)",
         f"refs/heads/{cf_branch}", f"refs/heads/{cf_branch}_*"],
        cwd=source_dir, capture_output=True, text=True).stdout.split()
    if remaining:
        return
    remote_ref = f"refs/remotes/{CF_REMOTE}/{cf_branch}"
    if subprocess.run(["git", "show-ref", "--verify", "--quiet", remote_ref],
                      cwd=source_dir).returncode != 0:
        return
    result = run(["git", "update-ref", "-d", remote_ref],
                 cwd=source_dir, check=False, capture_output=True)
    if result.returncode == 0:
        log.info(f"  Deleted remote-tracking ref {CF_REMOTE}/{cf_branch}")

def delete_worktree_branch(source_dir: Path, branch: Optional[str], worktree_name: str):
    """Delete a script-created branch after its worktree is gone.

    Uses git branch -d, so a branch with commits not merged into its
    upstream (or HEAD) is kept and reported instead of silently lost.
    """
    if not branch:
        return
    if not is_script_branch(branch, worktree_name):
        log.info(f"  Keeping branch {branch} (not created for this worktree)")
        return
    result = run(["git", "branch", "-d", branch],
                 cwd=source_dir, check=False, capture_output=True)
    if result.returncode == 0:
        log.info(f"  Deleted branch {branch}")
        delete_cf_remote_ref(source_dir, branch)
    else:
        log.info(f"  ⚠️ Keeping branch {branch} (unmerged commits or still checked out); "
                 f"run 'git branch -D {branch}' to drop it")

# -----------------------------
# Clean worktrees
# -----------------------------
def clean_worktrees(prefix: Path):
    worktrees_dir = prefix / "worktrees"
    source_dir = prefix / "source"

    if not worktrees_dir.exists():
        log.info("📂 No worktrees directory found.")
        return

    worktrees = [w for w in worktrees_dir.iterdir() if w.is_dir()]

    if not worktrees:
        log.info("📂 No worktrees to clean.")
        return

    log.info(f"🧹 Cleaning {len(worktrees)} worktree(s)...")

    # Stop any running clusters before cleanup
    for worktree in worktrees:
        wt_name = worktree.name
        inst_name = wt_name
        pghome_dir = prefix / "pghome" / inst_name
        pgdata_dir = prefix / "pgdata" / inst_name
        if pgdata_dir.exists():
            pg_ctl = pghome_dir / "bin" / "pg_ctl"
            if pg_ctl.exists() and (pgdata_dir / "postmaster.pid").exists():
                log.info(f"  Stopping cluster at {pgdata_dir}...")
                run([str(pg_ctl), "-D", str(pgdata_dir), "stop", "-m", "fast"], check=False)

    # Remove worktrees from git, then the branches created for them
    if source_dir.exists():
        branches = {w: worktree_branch(source_dir, w) for w in worktrees}
        for worktree in worktrees:
            log.info(f"  Removing {worktree.name}")
            try:
                run(["git", "worktree", "remove", "--force", str(worktree)],
                    cwd=source_dir, check=False)
            except Exception as e:
                log.info(f"    Warning: {e}")

        # Prune worktree references
        try:
            run(["git", "worktree", "prune"], cwd=source_dir, check=False)
        except Exception:
            pass

        for worktree in worktrees:
            delete_worktree_branch(source_dir, branches[worktree], worktree.name)

    # Remove pghome, pgdata, and activate scripts for each worktree
    for worktree in worktrees:
        instance_name = worktree.name
        pghome_dir = prefix / "pghome" / instance_name
        pgdata_dir = prefix / "pgdata" / instance_name
        script = prefix / f"activate_{instance_name}.sh"

        if pghome_dir.exists():
            log.info(f"  Removing {pghome_dir}")
            shutil.rmtree(pghome_dir, ignore_errors=True)
        if pgdata_dir.exists():
            log.info(f"  Removing {pgdata_dir}")
            shutil.rmtree(pgdata_dir, ignore_errors=True)
        if script.exists():
            log.info(f"  Removing {script}")
            script.unlink()

    # Remove worktrees directory
    if worktrees_dir.exists():
        shutil.rmtree(worktrees_dir, ignore_errors=True)

    log.info("✅ Worktrees cleaned.")

# -----------------------------
# Remove a single worktree
# -----------------------------
def resolve_worktree_dirs(prefix: Path, worktree_name: str) -> list:
    """Resolve a worktree prefix to matching directories under prefix/worktrees.

    Matches worktrees whose name equals worktree_name exactly or starts with
    worktree_name followed by '_' (e.g. "test" matches "test_primary" and
    "test_fdw" but not "testing_primary").
    """
    worktrees_dir = prefix / "worktrees"
    if not worktrees_dir.exists():
        return []
    return sorted([w for w in worktrees_dir.iterdir()
                   if w.is_dir() and (w.name == worktree_name or w.name.startswith(worktree_name + "_"))])

def remove_worktree(prefix: Path, worktree_name: str):
    source_dir = prefix / "source"

    matching = resolve_worktree_dirs(prefix, worktree_name)
    if not matching:
        log.error(f"❌ No worktrees found matching prefix: {worktree_name}")
        sys.exit(1)

    for worktree_dir in matching:
        actual_name = worktree_dir.name
        instance_name = actual_name

        log.info(f"🗑️  Removing worktree: {actual_name}")

        # Remove git worktree, then the branch created for it
        if source_dir.exists():
            branch = worktree_branch(source_dir, worktree_dir)
            run(["git", "worktree", "remove", "--force", str(worktree_dir)],
                cwd=source_dir, check=False)
            run(["git", "worktree", "prune"], cwd=source_dir, check=False)
            delete_worktree_branch(source_dir, branch, actual_name)

        # Fallback: remove directory if git worktree remove didn't
        if worktree_dir.exists():
            shutil.rmtree(worktree_dir, ignore_errors=True)

        # Stop the cluster if it is running
        pghome_dir = prefix / "pghome" / instance_name
        pgdata_dir = prefix / "pgdata" / instance_name
        if pgdata_dir.exists():
            pg_ctl = pghome_dir / "bin" / "pg_ctl"
            if pg_ctl.exists() and (pgdata_dir / "postmaster.pid").exists():
                log.info(f"  Stopping cluster at {pgdata_dir}...")
                run([str(pg_ctl), "-D", str(pgdata_dir), "stop", "-m", "fast"], check=False)

        # Remove pghome
        pghome_dir = prefix / "pghome" / instance_name
        if pghome_dir.exists():
            log.info(f"  Removing {pghome_dir}")
            shutil.rmtree(pghome_dir, ignore_errors=True)

        # Remove pgdata
        pgdata_dir = prefix / "pgdata" / instance_name
        if pgdata_dir.exists():
            log.info(f"  Removing {pgdata_dir}")
            shutil.rmtree(pgdata_dir, ignore_errors=True)

        # Remove activate scripts for this instance
        # Scripts are named activate_{instance_name}.sh
        script = prefix / f"activate_{instance_name}.sh"
        if script.exists():
            log.info(f"  Removing {script}")
            script.unlink()

        log.info(f"✅ Worktree '{actual_name}' removed.")

# -----------------------------
# List worktrees
# -----------------------------
def list_worktrees(prefix: Path):
    worktrees_dir = prefix / "worktrees"
    pgdata_dir = prefix / "pgdata"
    pghome_dirs = list(prefix.glob("pghome_*"))

    if not worktrees_dir.exists() or not any(worktrees_dir.iterdir()):
        log.info("📂 No worktrees found.")
        return

    log.info("📂 Existing worktrees:\n")

    for worktree in sorted(worktrees_dir.iterdir()):
        if not worktree.is_dir():
            continue

        name = worktree.name
        instance_name = name

        # Check if corresponding pghome exists
        pghome = prefix / "pghome" / instance_name
        pghome_exists = pghome.exists()

        # Check if pgdata exists
        pgdata = pgdata_dir / instance_name
        pgdata_exists = pgdata.exists()

        # Get git branch info
        try:
            result = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=worktree,
                capture_output=True,
                text=True,
                check=False
            )
            branch = result.stdout.strip() or "detached HEAD"
        except Exception:
            branch = "unknown"

        # Get last commit
        try:
            result = subprocess.run(
                ["git", "log", "-1", "--oneline"],
                cwd=worktree,
                capture_output=True,
                text=True,
                check=False
            )
            commit = result.stdout.strip()
        except Exception:
            commit = "unknown"

        log.info(f"  {name}")
        log.info(f"    Path: {worktree}")
        log.info(f"    Branch: {branch}")
        log.info(f"    Commit: {commit}")
        log.info(f"    Built: {'✓' if pghome_exists else '✗'}")
        log.info(f"    DB initialized: {'✓' if pgdata_exists else '✗'}")
        log.info("")

# -----------------------------
# Verify a patch series per-commit
# -----------------------------
def verify_series(prefix: Path, worktree_name: str, base: Optional[str], build_system: str):
    """Build and test every commit in base..HEAD standalone.

    A reviewer confirms each commit in a series builds clean and passes tests
    on its own (the classic `git rebase <base> --exec 'ninja && meson test'`).
    This iterates the commits in a detached HEAD -- it does NOT rewrite history
    -- building and testing each, then restores the original ref. Stops at the
    first failing commit, since that is the one to fix.
    """
    worktree_dir = (prefix / "worktrees" / worktree_name).resolve()
    if not worktree_dir.exists():
        log.error(f"❌ Worktree not found: {worktree_dir}")
        sys.exit(1)

    def git_out(cmd_args, check=True):
        return subprocess.run(["git"] + cmd_args, cwd=worktree_dir,
                              capture_output=True, text=True, check=check).stdout.strip()

    # Refuse tracked modifications or an in-progress rebase/am -- either makes
    # the per-commit result meaningless. Untracked files are fine: git checkout
    # carries them across without affecting the build.
    tracked_dirty = subprocess.run(["git", "diff", "--quiet"], cwd=worktree_dir).returncode != 0
    staged_dirty = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=worktree_dir).returncode != 0
    if tracked_dirty or staged_dirty:
        log.error("❌ Working tree has uncommitted tracked changes. Commit or stash before verifying.")
        sys.exit(1)
    git_path = worktree_dir / git_out(["rev-parse", "--git-dir"])
    if (git_path / "rebase-merge").exists() or (git_path / "rebase-apply").exists():
        log.error("❌ A rebase or git am is in progress. Resolve it first.")
        sys.exit(1)

    build_dir = worktree_dir / "build"
    if build_system != "make" and not build_dir.exists():
        log.error(f"❌ No configured build dir at {build_dir}. Build the worktree first.")
        sys.exit(1)

    # Resolve base: explicit --base, else merge-base with origin/master (isolates
    # the series from unrelated upstream churn).
    if not base:
        try:
            base = git_out(["merge-base", "HEAD", "origin/master"])
        except subprocess.CalledProcessError:
            log.error("❌ Could not compute merge-base with origin/master. Pass --base <ref>.")
            sys.exit(1)
        log.info(f"📌 Using merge-base with origin/master: {base}")

    # Remember where to return: branch name if on one, else the current SHA.
    original_ref = git_out(["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    if not original_ref:
        original_ref = git_out(["rev-parse", "HEAD"])

    commits = git_out(["rev-list", "--reverse", f"{base}..HEAD"]).splitlines()
    if not commits:
        log.info("No commits between base and HEAD; nothing to verify.")
        return

    log.info(f"🔍 Verifying {len(commits)} commit(s) in {base}..HEAD (build system: {build_system})")

    results = []
    try:
        for sha in commits:
            subject = git_out(["log", "-1", "--format=%s", sha])
            log.info(f"\n━━━ {sha[:12]} {subject} ━━━")
            run(["git", "checkout", "--quiet", "--detach", sha], cwd=worktree_dir)

            ok = True
            try:
                if build_system == "make":
                    run(["make", "-j", str(os.cpu_count() or 4)], cwd=worktree_dir)
                    run(["make", "check"], cwd=worktree_dir)
                else:
                    # Force initdb-template regeneration: meson does not rebuild
                    # tmp_install/initdb-template after a checkout, so a stale
                    # template yields false diffs or false passes.
                    shutil.rmtree(build_dir / "tmp_install", ignore_errors=True)
                    run(["ninja", "-C", "build"], cwd=worktree_dir)
                    run(["meson", "test", "-C", "build", "--suite", "setup"], cwd=worktree_dir)
                    run(["meson", "test", "-C", "build"], cwd=worktree_dir)
            except subprocess.CalledProcessError:
                ok = False
            results.append((sha, subject, ok))
            log.info(f"{'✅' if ok else '❌'} {sha[:12]} {subject}")
            if not ok:
                break
    finally:
        log.info(f"↩️  Restoring {original_ref}")
        run(["git", "checkout", "--quiet", original_ref], cwd=worktree_dir, check=False)

    log.info("\n═══ Series verification summary ═══")
    for sha, subject, ok in results:
        log.info(f"  {'PASS' if ok else 'FAIL'}  {sha[:12]}  {subject}")
    failed = [r for r in results if not r[2]]
    if failed:
        log.error(f"❌ {len(failed)} commit(s) failed. First failure: {failed[0][0][:12]}")
        sys.exit(1)
    log.info(f"✅ All {len(results)} commit(s) build clean and pass tests standalone.")

# -----------------------------
# Main
# -----------------------------
def main():
    parser = argparse.ArgumentParser(description="Build and manage PostgreSQL development instances")
    parser.add_argument("--prefix", type=Path, default=Path.home() / "pgdev/installations",
                        help="Root directory for build artifacts, data, and scripts (default: ~/pgdev/installations)")
    parser.add_argument("--repo-url", type=str, default="https://github.com/postgres/postgres.git",
                        help="Git repository URL to clone from (origin remote)")
    parser.add_argument("--upstream-url", type=str,
                        help="Upstream repository URL for the upstream remote (defaults to --repo-url if not specified)")
    parser.add_argument("--sync-fork", action="store_true",
                        help="Sync fork's master with upstream/master (fetch upstream, fast-forward merge, push to origin) and exit")
    parser.add_argument("--branch", type=str,
                        help="Branch to check out (mutually exclusive with --tag and --commit)")
    parser.add_argument("--tag", type=str,
                        help="Tag to check out (mutually exclusive with --branch and --commit)")
    parser.add_argument("--commit", type=str,
                        help="Commit hash to check out (mutually exclusive with --branch and --tag)")
    parser.add_argument("--cf", type=str, metavar="ENTRY",
                        help="Commitfest entry to check out from the cfbot repo: an ID (7763), "
                             "cf/7763, or https://commitfest.postgresql.org/patch/7763/. "
                             "Mutually exclusive with --branch/--tag/--commit; "
                             "--worktree-name defaults to cf<ID>")
    parser.add_argument("--cf-url", type=str, default=CF_DEFAULT_URL,
                        help=f"cfbot repository URL for the '{CF_REMOTE}' remote (default: {CF_DEFAULT_URL})")
    parser.add_argument("--patch", type=str, nargs="+",
                        help="Patch file(s) or glob pattern to apply via git am")
    parser.add_argument("--meson-flags", type=str,
                        help="Extra flags passed to meson setup")
    parser.add_argument("--configure-flags", type=str,
                        help="Extra flags passed to ./configure (for --build-system make)")
    parser.add_argument("--build-system", choices=["meson", "make"], default="meson",
                        help="Build system to use (default: meson)")
    parser.add_argument("--worktree-name", type=str,
                        help="Name for the worktree, installation, data directory, and activation script (required for build operations)")
    parser.add_argument("--create-pg-fdw", action="store_true", default=False,
                        help="Set up postgres_fdw with a loopback foreign server on the primary instance")
    parser.add_argument("--create-replica", type=str, default=None, metavar="NAME",
                        help="Also build and start a replica instance with the given NAME (port + 20)")
    parser.add_argument("--skip-build", action="store_true",
                        help="Skip the build step (re-init DB only)")
    parser.add_argument("--worktree-only", action="store_true",
                        help="Only create worktree, skip build and DB initialization")
    parser.add_argument("--build-only", action="store_true",
                        help="Build the source but skip DB initialization and startup (no cluster)")
    parser.add_argument("--force-worktree", action="store_true",
                        help="Force recreation of worktree even if it exists")
    parser.add_argument("--capture-output", action="store_true",
                        help="Suppress stdout/stderr from build commands")
    parser.add_argument("--port", type=int, default=5432,
                        help="Port for the primary instance (default: 5432)")
    parser.add_argument("-l", "--list-worktrees", action="store_true",
                        help="List existing worktrees and exit")
    parser.add_argument("--clean-worktrees", action="store_true",
                        help="Delete all worktrees and exit")
    parser.add_argument("--remove-worktree", metavar="NAME",
                        help="Remove a single worktree by name (as shown by --list-worktrees) and exit")
    parser.add_argument("--update-source", action="store_true",
                        help="Fetch latest changes from all remotes in source directory and exit")
    parser.add_argument("--recreate-activate-script", action="store_true",
                        help="Only recreate the activation script (cannot be used with other options)")
    parser.add_argument("--verify-series", action="store_true",
                        help="Build and test every commit in base..HEAD standalone (per-commit "
                             "verification for a patch series) and exit. Requires --worktree-name.")
    parser.add_argument("--base", type=str,
                        help="Base ref for --verify-series (default: merge-base with origin/master)")
    parser.add_argument("--continue", dest="continue_am", action="store_true",
                        help="Continue a previously failed git am and proceed with the build")
    parser.add_argument("--coverage", action="store_true",
                        help="Enable test coverage instrumentation (adds -Db_coverage=true to meson)")
    parser.add_argument("--indent",
                        help="Run pgindent on changed files. Options: head, staged, unstaged, "
                             "a number N to run on the last N commits individually (amending each), "
                             "or a commit hash")

    global args
    args = parser.parse_args()

    global prefix
    global source_dir

    # Handle list-worktrees flag (must be used alone)
    if args.list_worktrees:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch or args.recreate_activate_script or
            args.branch or args.tag or args.clean_worktrees or args.update_source or
            args.remove_worktree):
            parser.error("-l/--list-worktrees cannot be used with other options")

        prefix = args.prefix.expanduser().resolve()
        list_worktrees(prefix)
        return

    # Handle clean-worktrees flag (must be used alone)
    if args.clean_worktrees:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch or args.recreate_activate_script or
            args.branch or args.tag or args.list_worktrees or args.update_source or
            args.remove_worktree):
            parser.error("--clean-worktrees cannot be used with other options")

        prefix = args.prefix.expanduser().resolve()
        clean_worktrees(prefix)
        return

    # Handle remove-worktree flag (must be used alone)
    if args.remove_worktree:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch or args.recreate_activate_script or
            args.branch or args.tag or args.list_worktrees or args.clean_worktrees or
            args.update_source):
            parser.error("--remove-worktree cannot be used with other options")

        prefix = args.prefix.expanduser().resolve()
        remove_worktree(prefix, args.remove_worktree)
        return

    # Handle update-source flag (must be used alone)
    if args.update_source:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch or args.recreate_activate_script or
            args.branch or args.tag or args.list_worktrees or args.clean_worktrees or
            args.remove_worktree):
            parser.error("--update-source cannot be used with other options")

        prefix = args.prefix.expanduser().resolve()
        update_source(prefix)
        return

    # Handle sync-fork flag (must be used alone)
    if args.sync_fork:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch or args.recreate_activate_script or
            args.branch or args.tag or args.list_worktrees or args.clean_worktrees or
            args.remove_worktree or args.update_source):
            parser.error("--sync-fork cannot be used with other options")

        prefix = args.prefix.expanduser().resolve()
        sync_fork(prefix)
        return

    # Handle --indent: run pgindent on changed files
    if args.indent:
        prefix = args.prefix.expanduser().resolve()
        worktrees_dir = prefix / "worktrees"

        if not args.worktree_name:
            parser.error("--worktree-name is required with --indent")
        worktree_name_final = args.worktree_name
        worktree_dir = worktrees_dir / worktree_name_final

        if not worktree_dir.exists():
            log.error(f"❌ Worktree not found: {worktree_dir}")
            sys.exit(1)

        pgindent = worktree_dir / "src/tools/pgindent/pgindent"
        if not pgindent.exists():
            log.error(f"❌ pgindent not found: {pgindent}")
            sys.exit(1)

        pg_bsd_indent_dir = worktree_dir / "build/src/tools/pg_bsd_indent"
        env = os.environ.copy()
        env["PATH"] = f"{pg_bsd_indent_dir}:{env.get('PATH', '')}"

        # Numeric argument: run pgindent on last N commits individually
        if args.indent.isdigit():
            n = int(args.indent)
            if n < 1:
                parser.error("--indent N must be >= 1")

            # Get the N commit SHAs in oldest-first order
            result = run(["git", "log", "--oneline", f"-{n}", "--reverse"],
                         cwd=worktree_dir, capture_output=True, text=True)
            commits = [line.split()[0] for line in result.stdout.strip().splitlines()]
            if len(commits) < n:
                log.error(f"❌ Only {len(commits)} commits available, requested {n}")
                sys.exit(1)

            # Build sed expression to mark all commits for edit
            sed_expr = "".join(f"s/^pick {sha}/edit {sha}/;" for sha in commits)
            base_result = run(["git", "rev-parse", f"HEAD~{n}"],
                              cwd=worktree_dir, capture_output=True, text=True)
            base = base_result.stdout.strip()

            # Start interactive rebase with all commits marked for edit
            rebase_env = env.copy()
            sed_inplace = "sed -i ''" if sys.platform == "darwin" else "sed -i"
            rebase_env["GIT_SEQUENCE_EDITOR"] = f"{sed_inplace} '{sed_expr}'"
            result = run(["git", "rebase", "-i", base],
                         cwd=worktree_dir, env=rebase_env, capture_output=True, text=True,
                         check=False)
            if result.returncode != 0 and "Stopped at" not in (result.stdout or "") + (result.stderr or ""):
                log.error(f"❌ Failed to start rebase: {result.stderr}")
                sys.exit(1)

            # Process each commit
            amended = 0
            while True:
                # Get C/H files changed in current commit
                result = run(["git", "diff", "--name-only", "HEAD^..HEAD"],
                             cwd=worktree_dir, capture_output=True, text=True)
                files = [f for f in result.stdout.strip().splitlines() if f.endswith((".c", ".h"))]

                if files:
                    run([str(pgindent)] + files, cwd=worktree_dir, env=env, check=False)
                    # Check if pgindent made changes
                    result = run(["git", "diff", "--stat"],
                                 cwd=worktree_dir, capture_output=True, text=True)
                    if result.stdout.strip():
                        log.info(f"pgindent fixed:\n{result.stdout.strip()}")
                        run(["git", "add", "-u"], cwd=worktree_dir)
                        run(["git", "commit", "--amend", "--no-edit"], cwd=worktree_dir)
                        amended += 1

                # Continue to next commit
                result = run(["git", "rebase", "--continue"],
                             cwd=worktree_dir, capture_output=True, text=True,
                             check=False)
                if result.returncode != 0 and "Stopped at" not in (result.stdout or "") + (result.stderr or ""):
                    break

            log.info(f"✅ pgindent completed: {amended} commit(s) amended.")
            return

        if args.indent == "head":
            diff_cmd = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
        elif args.indent == "staged":
            diff_cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=d"]
        elif args.indent == "unstaged":
            diff_cmd = ["git", "diff", "--name-only", "--diff-filter=d"]
        else:
            # Treat as a commit hash
            diff_cmd = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", args.indent]

        result = run(diff_cmd, cwd=worktree_dir, capture_output=True, text=True)
        files = [f for f in result.stdout.strip().splitlines() if f.endswith((".c", ".h"))]

        if not files:
            log.info("No .c/.h files found to indent.")
            return

        log.info(f"Running pgindent on {len(files)} file(s)...")
        run([str(pgindent)] + files, cwd=worktree_dir, env=env)
        log.info("✅ pgindent completed successfully.")
        return

    # Handle --continue: resume git am and proceed with build
    if args.continue_am:
        prefix = args.prefix.expanduser().resolve()
        source_dir = prefix / "source"
        worktrees_dir = prefix / "worktrees"

        if not args.worktree_name:
            parser.error("--worktree-name is required with --continue")
        worktree_name_final = args.worktree_name
        worktree_dir = worktrees_dir / worktree_name_final

        if not worktree_dir.exists():
            log.error(f"❌ Worktree not found: {worktree_dir}")
            sys.exit(1)

        log.info(f"▶️  Continuing git am in {worktree_dir}")
        run(["git", "am", "--continue"], cwd=worktree_dir)

        # Proceed with build
        pg_home = prefix / "pghome" / args.worktree_name

        run_build(worktree_dir, pg_home, args)

        env = os.environ.copy()
        env["PATH"] = f"{pg_home}/bin:" + env.get("PATH", "")

        pgdata_name = args.worktree_name

        pgdata_dir = prefix / "pgdata" / pgdata_name
        script_file = prefix / f"activate_{pgdata_name}.sh"
        pg_bsd_indent_path = get_bsd_indent_path(worktree_dir, args.build_system)
        activate_script(pg_home, pgdata_dir, args.port, script_file, pg_bsd_indent_path,
                        args.build_system, worktree_dir / "build")

        stop_postgres(pg_home, pgdata_dir, args.port)
        if pgdata_dir.exists():
            shutil.rmtree(pgdata_dir)
        pgdata_dir.mkdir(parents=True, exist_ok=True)

        init_db(pg_home, pgdata_dir, args.port, env)
        start_db(pg_home, pgdata_dir, env)

        log.info("✅ Continue completed successfully.")
        return

    # Handle verify-series flag (must be used alone)
    if args.verify_series:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch or args.recreate_activate_script or
            args.branch or args.tag or args.commit or args.list_worktrees or
            args.clean_worktrees or args.remove_worktree or args.update_source):
            parser.error("--verify-series cannot be used with other build options")

        prefix = args.prefix.expanduser().resolve()
        if not args.worktree_name:
            parser.error("--worktree-name is required with --verify-series")
        verify_series(prefix, args.worktree_name, args.base, args.build_system)
        return

    # Check for mutually exclusive option
    if args.recreate_activate_script:
        if (args.create_pg_fdw or args.create_replica or args.skip_build or
            args.force_worktree or args.patch):
            parser.error("--recreate-activate-script cannot be used with other build options")

        # Recreate activation script only
        prefix = args.prefix.expanduser().resolve()

        if not args.worktree_name:
            parser.error("--worktree-name is required with --recreate-activate-script")
        pg_home = prefix / "pghome" / args.worktree_name
        worktree_dir = prefix / "worktrees" / args.worktree_name
        pgdata_dir = prefix / "pgdata" / args.worktree_name
        script_file = prefix / f"activate_{args.worktree_name}.sh"
        pg_bsd_indent_path = get_bsd_indent_path(worktree_dir, args.build_system)

        activate_script(pg_home, pgdata_dir, args.port, script_file, pg_bsd_indent_path,
                        args.build_system, worktree_dir / "build")
        log.info("✅ Activation script recreated successfully.")
        return

    prefix = args.prefix.expanduser().resolve()
    prefix.mkdir(parents=True, exist_ok=True)

    source_dir = prefix / "source"

    # Commitfest entry
    args.cf_id = None
    if args.cf:
        try:
            args.cf_id = parse_cf_entry(args.cf)
        except ValueError as e:
            parser.error(f"--cf: {e}")
        if not args.worktree_name:
            args.worktree_name = f"cf{args.cf_id}"

    # Validate mutually exclusive options
    ref_count = sum([bool(args.branch), bool(args.tag), bool(args.commit), args.cf_id is not None])
    if ref_count == 0:
        parser.error("One of --branch, --tag, --commit, or --cf is required")
    if ref_count > 1:
        parser.error("--branch, --tag, --commit, and --cf are mutually exclusive")

    if args.coverage and args.build_system != "meson":
        parser.error("--coverage is only supported with --build-system meson")

    if args.meson_flags and args.build_system == "make":
        log.warning("⚠️  --meson-flags ignored when --build-system is make")
    if args.configure_flags and args.build_system == "meson":
        log.warning("⚠️  --configure-flags ignored when --build-system is meson")

    # Require --worktree-name for build operations
    if not args.worktree_name:
        parser.error("--worktree-name is required")

    # Validate instance name collisions
    instance_names = [args.worktree_name]
    if args.create_replica:
        if args.create_replica in instance_names:
            parser.error(f"--create-replica name '{args.create_replica}' collides with another instance name")

    # Primary
    pg_home_primary = prefix / "pghome" / args.worktree_name
    build_instance(pg_home_primary, args.branch, args.tag, args.commit, args.worktree_name, args.port, skip_build=args.skip_build)

    # FDW (loopback)
    if args.create_pg_fdw:
        setup_fdw(pg_home_primary, args.port)

    # Replica
    if args.create_replica:
        replica_name = args.create_replica
        pg_home_replica = prefix / "pghome" / replica_name
        build_instance(pg_home_replica, args.branch, args.tag, args.commit, replica_name, args.port + 20, skip_build=args.skip_build, force_worktree=True)

        # Setup replication between primary and replica
        pgdata_primary = prefix / "pgdata" / args.worktree_name
        pgdata_replica = prefix / "pgdata" / replica_name
        setup_replication(pg_home_primary, pgdata_primary, args.port,
                         pg_home_replica, pgdata_replica, args.port + 20)

    log.info("✅ Build/init/start completed successfully.")

if __name__ == "__main__":
    main()
