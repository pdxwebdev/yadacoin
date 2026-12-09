import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def _detect_compose_cmd():
    """Return the docker compose command list for the current environment.

    Prefers Compose V2 ('docker compose') when available, falls back to the
    legacy 'docker-compose' v1 binary so existing nodes are not broken.
    """
    try:
        subprocess.check_output(
            ["docker", "compose", "version"],
            stderr=subprocess.DEVNULL,
        )
        return ["docker", "compose"]
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ["docker-compose"]


class YadaNodeManager:
    def __init__(self):
        self.repo_path = os.path.dirname(os.path.abspath(__file__))
        self.service_name = "yada-node"
        self.update_interval_seconds = 3600  # how often to check for git updates
        self.health_check_interval_seconds = 30  # how often to check container health
        self.plugin_update_interval_seconds = 3600  # how often to check plugin tags
        self.compose_cmd = _detect_compose_cmd()

    def stop_previous_containers(self):
        try:
            output = (
                subprocess.check_output(
                    ["docker", "ps", "-aq", "-f", f"name={self.service_name}"]
                )
                .decode()
                .strip()
            )
            if output:
                subprocess.run(
                    [
                        "docker",
                        "rm",
                        "-f",
                        output,
                    ],  # Stop and remove previous containers
                    cwd=self.repo_path,
                )
        except Exception as e:
            print(f"Error while stopping previous containers: {e}")

    def ensure_container_running(self):
        try:
            output = (
                subprocess.check_output(
                    ["docker", "ps", "-q", "-f", f"name={self.service_name}"]
                )
                .decode()
                .strip()
            )
            return bool(output)
        except:
            return False

    def ensure_compose_v2(self):
        """Install Docker Compose V2 plugin if only v1 is present.

        Called automatically after a successful git update so that existing
        nodes migrate to V2 without requiring manual intervention.
        """
        try:
            subprocess.check_output(
                ["docker", "compose", "version"],
                stderr=subprocess.DEVNULL,
            )
            return  # V2 already available
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass

        print("Docker Compose V2 not found. Installing plugin...")
        plugin_dir = "/usr/local/lib/docker/cli-plugins"
        plugin_path = os.path.join(plugin_dir, "docker-compose")
        os.makedirs(plugin_dir, exist_ok=True)
        machine = os.uname().machine
        arch = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
        compose_url = (
            f"https://github.com/docker/compose/releases/latest/download/"
            f"docker-compose-linux-{arch}"
        )
        result = subprocess.run(
            [
                "curl",
                "-fsSL",
                compose_url,
                "-o",
                plugin_path,
            ]
        )
        if result.returncode == 0:
            os.chmod(plugin_path, 0o755)
            self.compose_cmd = ["docker", "compose"]
            print("Docker Compose V2 installed successfully.")
        else:
            print("Failed to install Docker Compose V2. Continuing with v1.")

    def get_latest_release_tag(self):
        """Return the tag_name of the latest GitHub Release, or None on failure.

        A GitHub Release only exists after CI has built and pushed the Docker
        image, so this naturally avoids the race condition of checking git tags
        directly.
        """
        try:
            url = "https://api.github.com/repos/pdxwebdev/yadacoin/releases/latest"
            req = urllib.request.Request(url)
            req.add_header("Accept", "application/vnd.github+json")
            req.add_header("X-GitHub-Api-Version", "2022-11-28")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())["tag_name"]
        except Exception as e:
            print(f"Warning: could not fetch latest release from GitHub: {e}")
            return None

    def git_pull_latest(self):
        os.chdir(self.repo_path)

        latest_tag = self.get_latest_release_tag()
        if not latest_tag:
            return False

        # Tag the node is currently running on (None if not on a tag)
        try:
            current_tag = (
                subprocess.check_output(
                    ["git", "describe", "--tags", "--exact-match", "HEAD"],
                    stderr=subprocess.DEVNULL,
                )
                .decode()
                .strip()
            )
        except subprocess.CalledProcessError:
            current_tag = None

        if latest_tag != current_tag:
            print(
                f"New release available: {latest_tag} (was: {current_tag}). Updating..."
            )
            fetched = subprocess.run(["git", "fetch", "origin", "--tags"])
            if fetched.returncode != 0:
                print("git fetch failed. Skipping update this cycle.")
                return False
            stashed = subprocess.run(["git", "stash"])
            if stashed.returncode != 0:
                print(
                    "git stash failed (unresolved local changes). "
                    "Skipping update until the checkout is fixed."
                )
                return False
            checked_out = subprocess.run(["git", "checkout", latest_tag])
            if checked_out.returncode != 0:
                print(
                    f"git checkout {latest_tag} failed. "
                    "Skipping update until the checkout is fixed."
                )
                subprocess.run(["git", "stash", "pop"])
                return False
            popped = subprocess.run(["git", "stash", "pop"])
            if popped.returncode != 0:
                print(
                    "Warning: git stash pop failed; local changes may need "
                    "manual restore."
                )
            self.ensure_compose_v2()
            return True

        return False

    def deduplicate_networks(self):
        """Remove duplicate Docker networks that cause 'ambiguous' errors.

        Uses exact label matching to find only networks created by this
        compose project, then removes all but the most recently created one.
        If label filtering returns nothing (older Docker), falls back to name
        filtering and removes all matches so compose can recreate cleanly.
        """
        try:
            # Prefer label-based lookup (exact project match, no substring hits)
            nets = (
                subprocess.check_output(
                    [
                        "docker",
                        "network",
                        "ls",
                        "--filter",
                        "label=com.docker.compose.project=yadacoin",
                        "--filter",
                        "label=com.docker.compose.network=default",
                        "-q",
                    ],
                    stderr=subprocess.DEVNULL,
                )
                .decode()
                .strip()
                .splitlines()
            )
            if not nets:
                # Fallback for older Docker without compose labels
                nets = (
                    subprocess.check_output(
                        [
                            "docker",
                            "network",
                            "ls",
                            "--filter",
                            "name=yadacoin_default",
                            "-q",
                        ],
                        stderr=subprocess.DEVNULL,
                    )
                    .decode()
                    .strip()
                    .splitlines()
                )
            if len(nets) > 1:
                print(
                    f"Found {len(nets)} duplicate networks. Removing all so compose can recreate."
                )
                for net_id in nets:
                    subprocess.run(
                        ["docker", "network", "rm", net_id],
                        stderr=subprocess.DEVNULL,
                    )
        except Exception as e:
            print(f"Warning: network deduplication error: {e}")

    def _legacy_plugin_image(self):
        try:
            rows = (
                subprocess.check_output(
                    ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"]
                )
                .decode()
                .splitlines()
            )
        except Exception:
            return None
        for name in ("yadacoin_yada-node:latest", "yadacoin-yada-node:latest"):
            if name in rows:
                return name
        for row in rows:
            if row.startswith("yadacoin_yada-node:"):
                return row
        return None

    def _plugin_catalog(self):
        path = os.path.join(self.repo_path, "plugins.txt")
        entries = []
        if not os.path.isfile(path):
            return entries
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "\t" not in line:
                    continue
                name, url = line.split("\t", 1)
                name = name.strip()
                url = url.strip()
                if not name or not url:
                    continue
                if url.startswith("git@github.com:"):
                    url = "https://github.com/" + url[len("git@github.com:") :]
                entries.append((name, url))
        return entries

    def _is_plugin_checkout(self, dest):
        return os.path.isdir(os.path.join(dest, ".git")) or os.path.isfile(
            os.path.join(dest, ".git")
        )

    def _latest_plugin_tag(self, url):
        try:
            output = subprocess.check_output(
                ["git", "ls-remote", "--tags", url],
                stderr=subprocess.DEVNULL,
                timeout=30,
            ).decode()
        except Exception:
            return None
        found = {}
        for line in output.splitlines():
            parts = line.split()
            if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
                continue
            ref = parts[1][:-3] if parts[1].endswith("^{}") else parts[1]
            name = ref.rsplit("/", 1)[-1]
            text = name[1:] if name.startswith("v") else name
            bits = text.split(".")
            if bits and all(bit.isdigit() for bit in bits):
                found[name] = tuple(int(bit) for bit in bits)
        if not found:
            return None
        return max(found, key=found.get)

    def _update_plugin_checkout(self, dest, url):
        subprocess.run(
            ["git", "-C", dest, "remote", "set-url", "origin", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        tag = self._latest_plugin_tag(url)
        if tag:
            fetched = subprocess.run(
                [
                    "git",
                    "-C",
                    dest,
                    "fetch",
                    "--depth",
                    "1",
                    "origin",
                    f"refs/tags/{tag}:refs/tags/{tag}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if fetched.returncode == 0:
                if self._current_plugin_tag(dest) == tag:
                    return False
                checked_out = subprocess.run(
                    ["git", "-C", dest, "checkout", "--detach", tag],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return checked_out.returncode == 0
        fetched = subprocess.run(
            ["git", "-C", dest, "fetch", "--depth", "1", "origin"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if fetched.returncode == 0:
            checked_out = subprocess.run(
                ["git", "-C", dest, "checkout", "--detach", "FETCH_HEAD"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return checked_out.returncode == 0
        return False

    def _current_plugin_tag(self, dest):
        try:
            return (
                subprocess.check_output(
                    ["git", "-C", dest, "describe", "--tags", "--exact-match", "HEAD"],
                    stderr=subprocess.DEVNULL,
                )
                .decode()
                .strip()
            )
        except Exception:
            return None

    def sync_plugin_checkouts(self):
        """Move catalog plugin checkouts to their latest published tags.

        Returns True when a checkout changed, so the caller can restart the
        node to load the new plugin code without a main repo release.
        """
        dest_root = os.path.join(self.repo_path, "plugins")
        if not os.path.isdir(dest_root):
            return False
        changed = False
        for name, url in self._plugin_catalog():
            dest = os.path.join(dest_root, name)
            if not self._is_plugin_checkout(dest):
                continue
            try:
                if self._update_plugin_checkout(dest, url):
                    print(f"updated plugin {name}")
                    changed = True
            except Exception as e:
                print(f"Warning: plugin update failed for {name}: {e}")
        return changed

    def restart_node(self):
        """Restart the node container so new plugin code is loaded."""
        subprocess.run(
            self.compose_cmd + ["restart", self.service_name],
            cwd=self.repo_path,
        )

    def ensure_plugin_repos(self):
        """Install every catalog plugin as a git checkout.

        A copied directory is not current just because it has handlers.py.
        A failed clone leaves the existing directory in place and does not
        stop the deploy.
        """
        dest_root = os.path.join(self.repo_path, "plugins")
        os.makedirs(dest_root, exist_ok=True)
        for name, url in self._plugin_catalog():
            dest = os.path.join(dest_root, name)
            if self._is_plugin_checkout(dest):
                self._update_plugin_checkout(dest, url)
                continue
            tmp = tempfile.mkdtemp()
            try:
                cloned = os.path.join(tmp, name)
                tag = self._latest_plugin_tag(url)
                clone_cmd = ["git", "clone", "--depth", "1"]
                if tag:
                    clone_cmd.extend(["--branch", tag])
                clone_cmd.extend([url, cloned])
                result = subprocess.run(
                    clone_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if result.returncode != 0 or not os.path.isfile(
                    os.path.join(cloned, "handlers.py")
                ):
                    print(f"skip {name} (clone failed)")
                    continue
                if os.path.isdir(dest):
                    shutil.rmtree(dest)
                shutil.copytree(cloned, dest)
                print(f"installed plugin {name}")
            except Exception as e:
                print(f"Warning: plugin {name} install failed: {e}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        self.install_plugin_requirements()

    def install_plugin_requirements(self):
        """Install each plugin requirements.txt inside the running node.

        Packages land in plugins/.pydeps, which the app adds to sys.path.
        A failed install does not stop the deploy.
        """
        try:
            cid = (
                subprocess.check_output(
                    ["docker", "ps", "-q", "-f", f"name={self.service_name}"]
                )
                .decode()
                .strip()
                .splitlines()
            )
        except Exception:
            return
        if not cid:
            return
        cid = cid[0]
        dest_root = os.path.join(self.repo_path, "plugins")
        if not os.path.isdir(dest_root):
            return
        subprocess.run(
            ["docker", "exec", cid, "mkdir", "-p", "/app/plugins/.pydeps"],
            stderr=subprocess.DEVNULL,
        )
        for name in os.listdir(dest_root):
            if not os.path.isfile(os.path.join(dest_root, name, "requirements.txt")):
                continue
            result = subprocess.run(
                [
                    "docker",
                    "exec",
                    cid,
                    "pip",
                    "install",
                    "-r",
                    f"/app/plugins/{name}/requirements.txt",
                    "--target",
                    "/app/plugins/.pydeps",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            if result.returncode != 0:
                print(f"Warning: plugin {name} requirements failed")
            else:
                print(f"installed requirements for {name}")

    def recover_legacy_plugins(self):
        """Copy /app/plugins out of the pre-split image before it is removed.

        Missing plugin directories are filled in. Existing directories are left
        alone. No old image, or a failed copy, does not stop the deploy.
        """
        image = self._legacy_plugin_image()
        if not image:
            return False
        dest = os.path.join(self.repo_path, "plugins")
        os.makedirs(dest, exist_ok=True)
        copied = False
        name = "yada-plugin-recover"
        try:
            subprocess.run(["docker", "rm", "-f", name], stderr=subprocess.DEVNULL)
            created = subprocess.run(
                ["docker", "create", "--name", name, image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if created.returncode != 0:
                return False
            with tempfile.TemporaryDirectory() as tmp:
                extracted = os.path.join(tmp, "plugins")
                copied_out = subprocess.run(
                    ["docker", "cp", name + ":/app/plugins", extracted],
                    stderr=subprocess.DEVNULL,
                )
                if copied_out.returncode != 0 or not os.path.isdir(extracted):
                    return False
                for plugin_name in os.listdir(extracted):
                    src = os.path.join(extracted, plugin_name)
                    target = os.path.join(dest, plugin_name)
                    if not os.path.isdir(src) or os.path.exists(target):
                        continue
                    shutil.copytree(src, target)
                    copied = True
                    print(f"Recovered plugin {plugin_name} from {image}")
        except Exception as e:
            print(f"Warning: legacy plugin recovery failed: {e}")
            return False
        finally:
            subprocess.run(["docker", "rm", "-f", name], stderr=subprocess.DEVNULL)
        return copied

    def pull_and_restart(self):
        self.recover_legacy_plugins()
        self.ensure_plugin_repos()
        self.deduplicate_networks()
        subprocess.run(
            self.compose_cmd + ["down", "--remove-orphans"],
            cwd=self.repo_path,
        )
        subprocess.run(
            self.compose_cmd + ["pull", self.service_name],
            cwd=self.repo_path,
        )
        subprocess.run(
            self.compose_cmd + ["up", "-d", self.service_name],
            cwd=self.repo_path,
        )
        self.install_plugin_requirements()
        subprocess.run(
            ["docker", "image", "prune", "-f"],
            cwd=self.repo_path,
        )

    def start_docker_image(self):
        self.ensure_plugin_repos()
        subprocess.run(
            self.compose_cmd + ["up", "-d", self.service_name],
            cwd=self.repo_path,
        )
        self.install_plugin_requirements()

    def is_mongodump_directory_present(self):
        mongodump_path = os.path.join(self.repo_path, "dump")
        return os.path.exists(mongodump_path)

    def start_restore_service(self):
        subprocess.run(
            self.compose_cmd + ["up", "restore"],
            cwd=self.repo_path,
        )
        mongodump_path = os.path.join(self.repo_path, "dump")
        subprocess.run(
            ["rm", "-rf", mongodump_path],
            cwd=self.repo_path,
        )
        print(f"Restore from bootstrap data complete.")

    def run(self):
        self.recover_legacy_plugins()
        self.ensure_plugin_repos()
        self.deduplicate_networks()  # Fix any duplicate networks before touching compose
        self.stop_previous_containers()  # Stop and remove previous containers
        if self.is_mongodump_directory_present():
            self.start_restore_service()  # Start the restore service if directory exists
            print(f"Restoring from bootstrap data")
        last_update_check = 0
        last_plugin_check = 0
        while True:
            if not self.ensure_container_running():
                print(
                    f"Container {self.service_name} is not running. Starting it up..."
                )
                self.start_docker_image()
            # Only check for git updates at the longer interval
            if time.time() - last_update_check >= self.update_interval_seconds:
                if self.git_pull_latest():
                    print(
                        "New release detected. Pulling image and restarting container..."
                    )
                    self.pull_and_restart()
                    print("Restarting node manager to pick up source changes...")
                    os.execv(sys.executable, [sys.executable] + sys.argv)
                else:
                    print(
                        "No updates found. Checking again in {} seconds.".format(
                            self.update_interval_seconds
                        )
                    )
                last_update_check = time.time()

            # Plugin tags ship without a main repo release. Check them on
            # their own interval and restart only when a checkout moved.
            if time.time() - last_plugin_check >= self.plugin_update_interval_seconds:
                if self.ensure_container_running() and self.sync_plugin_checkouts():
                    print("Plugin updates detected. Restarting container...")
                    self.restart_node()
                    self.install_plugin_requirements()
                last_plugin_check = time.time()

            time.sleep(self.health_check_interval_seconds)


if __name__ == "__main__":
    manager = YadaNodeManager()
    manager.run()
