"""Static checks for the container packaging (no Docker daemon needed).

These pin the security-relevant invariants of Dockerfile, compose.yaml and .dockerignore so a later edit
cannot silently publish the port on all interfaces, bake in secrets or run as root."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text()
COMPOSE: dict[str, Any] = yaml.safe_load((ROOT / "compose.yaml").read_text())
DOCKERIGNORE = (ROOT / ".dockerignore").read_text().split()


def _runtime_stage() -> str:
    return DOCKERFILE.split("AS runtime", 1)[1]


class TestDockerfile:
    def test_multi_stage_with_pinned_tags(self) -> None:
        for arg in ("NODE_IMAGE", "PYTHON_IMAGE", "UV_IMAGE"):
            match = re.search(rf"^ARG {arg}=(\S+)$", DOCKERFILE, re.M)
            assert match, arg
            image = match.group(1)
            assert ":" in image and not image.endswith((":latest", ":lts")), image
        assert DOCKERFILE.count("FROM ") >= 4
        # Every external base comes from one of those build args, so a release can pin it by digest.
        for line in re.findall(r"^FROM (\S+)", DOCKERFILE, re.M):
            assert line.startswith("${") or line in {"uv", "web", "builder"}, line

    def test_release_builds_pin_every_base_image_by_digest(self) -> None:
        """release.yml overrides each base-image build arg with the Dockerfile's tag plus a digest."""
        release = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())
        build = next(
            step
            for step in release["jobs"]["image"]["steps"]
            if str(step.get("uses", "")).startswith("docker/build-push-action@")
        )
        build_args = build["with"]["build-args"]
        for arg in ("NODE_IMAGE", "PYTHON_IMAGE", "UV_IMAGE"):
            default = re.search(rf"^ARG {arg}=(\S+)$", DOCKERFILE, re.M)
            assert default, arg
            pinned = release["env"][arg]
            assert re.fullmatch(re.escape(default.group(1)) + r"@sha256:[0-9a-f]{64}", pinned), (arg, pinned)
            assert f"{arg}=${{{{ env.{arg} }}}}" in build_args, arg
        assert "digest-pinned" in DOCKERFILE and "release.yml" in DOCKERFILE  # the comment says how

    def test_locked_install_without_dev_dependencies(self) -> None:
        assert "uv sync --locked --no-dev --extra postgres --no-install-project" in DOCKERFILE
        assert "uv sync --locked --no-dev --extra postgres --no-editable" in DOCKERFILE

    def test_runtime_is_non_root_with_private_data_volume(self) -> None:
        runtime = _runtime_stage()
        assert re.search(r"^USER keyladder", runtime, re.M)
        assert "chmod 0700 /data" in runtime and 'VOLUME ["/data"]' in runtime
        assert "KEYLADDER_DATA_DIR=/data" in runtime

    def test_no_secrets_baked_in(self) -> None:
        env_lines = " ".join(re.findall(r"^\s*(?:ENV|ARG)\s.*(?:\\\n.*)*", DOCKERFILE, re.M))
        for forbidden in ("MASTER_KEY=", "PASSWORD", "SECRET", "KEYLADDER_CREDENTIAL__", "TOKEN"):
            assert forbidden not in env_lines.upper(), forbidden
        assert "COPY .env" not in DOCKERFILE and "data/" not in re.findall(r"^COPY.*$", DOCKERFILE, re.M)

    def test_healthcheck_and_command(self) -> None:
        assert "HEALTHCHECK" in DOCKERFILE and "urllib.request.urlopen" in DOCKERFILE
        assert "/health/live" in DOCKERFILE
        assert 'ENTRYPOINT ["keyladder"]' in DOCKERFILE
        assert 'CMD ["serve", "--host", "0.0.0.0"]' in DOCKERFILE
        assert "EXPOSE 8787" in DOCKERFILE
        # Container-local trust is a deployment decision, never an image default.
        instructions = "\n".join(
            line for line in DOCKERFILE.splitlines() if not line.lstrip().startswith("#")
        )
        assert "CONTAINER_LOCAL" not in instructions and "LOCAL_PEERS" not in instructions


class TestDockerignore:
    @pytest.mark.parametrize(
        "pattern",
        [".internal", "data", ".env", ".env.*", "*.db", "*.key", "**/node_modules", ".venv", ".git"],
    )
    def test_excludes(self, pattern: str) -> None:
        assert pattern in DOCKERIGNORE

    def test_keeps_build_inputs(self) -> None:
        for needed in ("src", "web", "pyproject.toml", "uv.lock", "README.md"):
            assert needed not in DOCKERIGNORE
        assert "!.env.example" in DOCKERIGNORE


class TestCompose:
    def test_gateway_published_on_host_loopback_only(self) -> None:
        gateway = COMPOSE["services"]["gateway"]
        assert gateway["ports"] == ["127.0.0.1:8787:8787"]
        for name, service in COMPOSE["services"].items():
            if name != "gateway":
                assert "ports" not in service, name

    def test_container_local_only_with_loopback_publish(self) -> None:
        for service in COMPOSE["services"].values():
            env = service.get("environment") or {}
            if str(env.get("KEYLADDER_CONTAINER_LOCAL", "")).lower() == "true" or env.get(
                "KEYLADDER_LOCAL_PEERS"
            ):
                assert all(str(p).startswith("127.0.0.1:") for p in service.get("ports", [])), service

    def test_no_hardcoded_secrets(self) -> None:
        text = (ROOT / "compose.yaml").read_text()
        assert "KEYLADDER_MASTER_KEY:" not in text
        pg = COMPOSE["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"]
        # read from the environment, never a literal and never a non-empty default; not ":?" because compose
        # interpolates profile-disabled services too (that broke `docker compose up -d` without a .env)
        assert pg == "${KEYLADDER_PG_PASSWORD:-}", pg

    def test_profiles_and_volumes(self) -> None:
        services = COMPOSE["services"]
        assert services["postgres"]["profiles"] == ["postgres"]
        assert services["postgres"]["image"].startswith("postgres:16")
        assert services["mock"]["profiles"] == ["mock"]
        assert services["mock"]["network_mode"] == "service:gateway"
        assert "--host" in services["mock"]["command"] and "127.0.0.1" in services["mock"]["command"]
        assert "keyladder-data:/data" in services["gateway"]["volumes"]
        assert (
            services["gateway"]["environment"]["KEYLADDER_DATABASE_URL"]
            == "${KEYLADDER_COMPOSE_DATABASE_URL:-}"
        )

    def test_fixed_gateway_matches_local_peer_rules(self) -> None:
        from keyladder.security.local_peers import parse_network

        gateway = COMPOSE["networks"]["keyladder"]["ipam"]["config"][0]["gateway"]
        assert parse_network(f"{gateway}/32").prefixlen == 32

    def test_hardening(self) -> None:
        gateway = COMPOSE["services"]["gateway"]
        assert gateway["read_only"] is True and gateway["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in gateway["security_opt"]


def test_env_example_has_placeholders_only() -> None:
    text = (ROOT / ".env.example").read_text()
    for line in text.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if any(word in key for word in ("SECRET", "PASSWORD", "MASTER_KEY", "CREDENTIAL__")) and key not in (
            "KEYLADDER_MASTER_KEY_FILE",
        ):
            assert value in ("",), (key, value)


def test_python_distributions_carry_the_built_dashboard() -> None:
    """The dashboard build is git-ignored, and `uv build` makes the wheel from the sdist: both targets must
    name it as an artifact, or the published wheel ships without a dashboard (caught by the first release)."""
    import tomllib

    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]
    for target in ("wheel", "sdist"):
        assert "src/keyladder/static/app/**" in build[target]["artifacts"], target


def test_pypi_readme_has_no_links_that_only_work_on_github() -> None:
    """PyPI shows the README with the substitutions from pyproject.toml applied. Relative links break there,
    and GitHub answers a folder link under /blob/ with 400 (the 0.1.2 page had both)."""
    import tomllib

    hooks = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["metadata"]["hooks"]
    text = (ROOT / "README.md").read_text()
    for sub in hooks["fancy-pypi-readme"]["substitutions"]:
        text = re.sub(sub["pattern"], sub["replacement"], text)
    targets = re.findall(r'(?:src|srcset|href)="([^"]+)"', text) + re.findall(r"\]\(([^)\s]+)\)", text)
    assert targets
    relative = [t for t in targets if not t.startswith(("https://", "http://", "#", "mailto:"))]
    assert relative == []
    folder_links = [t for t in targets if t.startswith("https://github.com/") and t.endswith("/")]
    assert folder_links == []
