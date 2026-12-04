"""CLI handler for ``lmer doctor`` (replaces ``bin/doctor`` bash script)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Optional, Sequence

from lmer_cli import resources

#: Baked into the session image; its presence means container mode.
CONTAINER_ENV_MARKER = Path("/etc/container-environment")
_SOURCES_ENV_OVERRIDE_VARS = ("LMER_TASKDEF_REPO", "LMER_NAPKIN_REPO")
_SOURCES_PRECEDENCE_RULE = "env override > _lmer.yaml sources: > legacy sources.yaml"
_BASH_QUOTE_UNSAFE = re.compile(r"([^A-Za-z0-9_./-])")


def _bash_quote(value: str) -> str:
    if not value:
        return "''"
    return _BASH_QUOTE_UNSAFE.sub(r"\\\1", value)


def _resolve_global_dir() -> Optional[Path]:
    legacy = Path("/Agents/global")
    if legacy.is_dir():
        return legacy
    env_dir = os.environ.get("LMER_GLOBAL_DIR", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir)
    try:
        return resources.resources_root()
    except FileNotFoundError:
        return None


def _resolve_resources_root() -> Optional[Path]:
    try:
        return resources.resources_root()
    except FileNotFoundError:
        return _resolve_global_dir()


def _probe_declared_sources(
    python_cmd: str,
    sources_yaml: Path,
    *,
    emit_clone_urls: bool = True,
) -> Optional[dict]:
    cmd = [python_cmd, "-m", "lmer_cli.container.sources", "doctor", "--json"]
    if emit_clone_urls:
        cmd.append("--emit-clone-urls")
    cmd.extend(["--path", str(sources_yaml)])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if not proc.stdout.strip():
        return None
    try:
        doc = json.loads(proc.stdout)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _probe_taskdef_schema(python_cmd: str, manifest_path: Path) -> str:
    snippet = (
        "import sys\n"
        "try:\n"
        "    import yaml\n"
        "except Exception:\n"
        "    print('NOYAML'); sys.exit(0)\n"
        "try:\n"
        "    with open(sys.argv[1]) as f:\n"
        "        data = yaml.safe_load(f)\n"
        "except Exception:\n"
        "    print('UNPARSEABLE'); sys.exit(0)\n"
        "schema = data.get('schema') if isinstance(data, dict) else None\n"
        "if isinstance(schema, bool) or not isinstance(schema, int):\n"
        "    print('INVALID'); sys.exit(0)\n"
        "print(schema)\n"
    )
    try:
        proc = subprocess.run(
            [python_cmd, "-c", snippet, str(manifest_path)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _ls_remote_source(
    repo_url: str,
    clone_url: str,
    mode: str,
) -> Optional[str]:
    base_count_raw = os.environ.get("GIT_CONFIG_COUNT", "0")
    cfg_n = int(base_count_raw) if base_count_raw.isdigit() else 0

    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=10"
    env[f"GIT_CONFIG_KEY_{cfg_n}"] = f"url.{clone_url}.insteadOf"
    env[f"GIT_CONFIG_VALUE_{cfg_n}"] = repo_url

    cred_probe_file: Optional[str] = None
    try:
        cred_src = os.environ.get("LMER_WORK_REPO_CREDENTIAL_FILE", "")
        if mode == "https-credential-file" and cred_src and Path(cred_src).is_file():
            tmp_dir = os.environ.get("TMPDIR") or "/tmp"
            fd, cred_probe_file = tempfile.mkstemp(prefix="lmer-doctor-credential.", dir=tmp_dir)
            os.close(fd)
            shutil.copyfile(cred_src, cred_probe_file)
            os.chmod(cred_probe_file, 0o600)
            cred_q = _bash_quote(cred_probe_file)
            env["GIT_CONFIG_COUNT"] = str(cfg_n + 4)
            env[f"GIT_CONFIG_KEY_{cfg_n + 1}"] = f"credential.{clone_url}.useHttpPath"
            env[f"GIT_CONFIG_VALUE_{cfg_n + 1}"] = "false"
            env[f"GIT_CONFIG_KEY_{cfg_n + 2}"] = f"credential.{clone_url}.helper"
            env[f"GIT_CONFIG_VALUE_{cfg_n + 2}"] = ""
            env[f"GIT_CONFIG_KEY_{cfg_n + 3}"] = f"credential.{clone_url}.helper"
            env[f"GIT_CONFIG_VALUE_{cfg_n + 3}"] = f"store --file={cred_q}"
        else:
            env["GIT_CONFIG_COUNT"] = str(cfg_n + 1)

        proc = subprocess.run(
            ["git", "ls-remote", "--", repo_url],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        if cred_probe_file:
            try:
                os.unlink(cred_probe_file)
            except OSError:
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run host/container environment and declared-source health checks."""
    args = list(sys.argv[1:] if argv is None else argv)
    quiet = False
    verbose = False
    for arg in args:
        if arg in ("-q", "--quiet"):
            quiet = True
        elif arg in ("-v", "--verbose"):
            verbose = True
        elif arg in ("-h", "--help"):
            print("Usage: lmer doctor [-q|--quiet] [-v|--verbose]")
            print("  -q  Quiet mode: show errors only")
            print("  -v  Verbose mode: show details for all checks")
            return 0
        else:
            print(f"Unknown option: {arg}")
            return 2

    errors = 0
    warnings = 0
    passes = 0

    def record_pass(msg: str) -> None:
        nonlocal passes
        passes += 1
        if not quiet:
            print(f"  ✓ {msg}")

    def record_warn(msg: str) -> None:
        nonlocal warnings
        warnings += 1
        if not quiet:
            print(f"  ⚠️  {msg}")

    def record_error(msg: str) -> None:
        nonlocal errors
        errors += 1
        print(f"  ✗ {msg}")

    def record_detail(msg: str) -> None:
        if verbose:
            print(f"    → {msg}")

    def section(title: str) -> None:
        if not quiet:
            print("")
            print(title)

    in_container = (
        os.environ.get("CLAUDE_CONTAINER", "").strip().lower() == "true"
        or CONTAINER_ENV_MARKER.exists()
    )
    global_dir = _resolve_global_dir()
    res_root = _resolve_resources_root()
    python_cmd = os.environ.get("LMER_PYTHON") or sys.executable
    home = Path.home()

    def container_issue(msg: str) -> None:
        if in_container:
            record_error(msg)
        else:
            record_warn(msg)

    if not quiet:
        print("============================================================")
        title = "🩺 DOCTOR — Container Health Check" if in_container else "🩺 DOCTOR — Environment Health Check"
        print(title)
        print("============================================================")
        record_detail(f"Resources dir: {res_root}")
        build_info = (global_dir / "BUILD_INFO") if global_dir else None
        if build_info is not None and build_info.is_file():
            print(f"  image build: {build_info.read_text(encoding='utf-8').strip()}")
        elif os.environ.get("LMER_BUILD_COMMIT"):
            print(f"  image build: {os.environ['LMER_BUILD_COMMIT']}")
        if os.environ.get("LMER_SOURCE_COMMIT"):
            print(f"  mounted source: {os.environ['LMER_SOURCE_COMMIT']}")

    # 1. Slash Commands
    section("📁 Slash Commands")
    claude_commands = home / ".claude" / "commands"
    if claude_commands.exists() or claude_commands.is_symlink():
        record_pass("~/.claude/commands exists")
        if claude_commands.is_symlink():
            target = os.readlink(claude_commands)
            if "agent-files/claude/commands" in target:
                record_pass(f"Symlink target correct: {target}")
            else:
                container_issue(f"Symlink points to unexpected target: {target}")
        else:
            record_detail("~/.claude/commands is a directory (not a symlink)")
        md_count = sum(1 for p in claude_commands.glob("*.md") if p.is_file())
        if md_count > 0:
            record_pass(f"Found {md_count} slash command(s)")
        else:
            container_issue("No .md files in ~/.claude/commands")
    else:
        container_issue("~/.claude/commands does not exist")

    # 2. Settings & Credentials
    section("⚙️  Settings & Credentials")
    settings_file = home / ".claude" / "settings.json"
    if settings_file.exists() or settings_file.is_symlink():
        record_pass("settings.json exists")
        if settings_file.is_symlink():
            record_detail(f"Symlink target: {os.readlink(settings_file)}")
    else:
        container_issue(f"settings.json missing at {settings_file}")

    creds_file = home / ".claude" / ".credentials.json"
    if creds_file.exists() or creds_file.is_symlink():
        record_pass(".credentials.json exists")
    else:
        container_issue(".credentials.json missing — authentication will fail")

    mcp_file = home / ".mcp.json"
    if mcp_file.exists() or mcp_file.is_symlink():
        record_pass(".mcp.json exists")
    else:
        record_warn(".mcp.json missing — MCP tools unavailable")

    # 3. Global Rules
    section("📜 Global Rules")
    if res_root is not None and (res_root / "AGENTS.md").is_file():
        record_pass("AGENTS.md accessible")
    else:
        record_error(f"AGENTS.md not found at {res_root / 'AGENTS.md' if res_root else 'resources'}")

    if res_root is not None and (res_root / "rules").is_dir():
        rule_count = sum(1 for p in (res_root / "rules").glob("*.md") if p.is_file())
        record_pass(f"rules/ directory exists ({rule_count} rule files)")
    else:
        record_error("rules/ directory missing")

    if res_root is not None and (res_root / "agent-files").is_dir():
        record_pass("agent-files/ directory exists")
    else:
        record_error("agent-files/ directory missing")

    # 4. Required Tools
    section("🔧 Required Tools")
    for tool in ("git", "python3", "claude", "node"):
        tool_path = shutil.which(tool)
        if tool_path:
            if verbose:
                record_pass(f"{tool} available ({tool_path})")
            else:
                record_pass(f"{tool} available")
        elif tool in ("claude", "node") and not in_container:
            record_warn(f"{tool} not found on PATH")
        else:
            record_error(f"{tool} not found on PATH")

    # 5. Gate Commands
    section("🔒 Gate Commands")
    if shutil.which("lmer"):
        record_pass("lmer CLI on PATH")
    elif res_root is None:
        record_warn("lmer CLI not found on PATH")

    if global_dir is not None and (global_dir / "bin").is_dir():
        for gate_rel in ("bin/gate-check", "bin/gate-commit", "bin/gate-push"):
            gate_path = global_dir / gate_rel
            if os.access(gate_path, os.X_OK):
                record_pass(f"{gate_rel} executable")
            elif gate_path.is_file():
                record_error(f"{gate_rel} exists but is not executable")
            else:
                container_issue(f"{gate_rel} not found")

    # 6. Environment
    section("🌍 Environment")
    if in_container:
        if str(home) == "/home/developer":
            record_pass("HOME=/home/developer")
        else:
            record_warn(f"HOME={home} (expected /home/developer in container)")
    else:
        record_pass(f"HOME={home} (host mode)")

    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if "/Agents/global/bin" in path_parts or (global_dir and str(global_dir / "bin") in path_parts):
        record_pass("PATH includes global bin directory")
    elif not in_container and shutil.which("lmer"):
        record_pass("PATH includes lmer binary")
    else:
        record_warn(f"PATH does not include {global_dir / 'bin' if global_dir else '/Agents/global/bin'}")
        record_detail(f"PATH={os.environ.get('PATH', '')}")

    # 7. Workspace
    section("📂 Workspace")
    workspace_dir = Path("/workspace") if in_container else Path.cwd()
    if workspace_dir.is_dir():
        record_pass(f"{workspace_dir} exists")
        probe = workspace_dir / f".doctor-write-test.{os.getpid()}"
        try:
            probe.touch()
            probe.unlink()
            record_pass(f"{workspace_dir} is writable")
        except OSError:
            record_warn(f"{workspace_dir} is not writable")
    else:
        record_warn(f"{workspace_dir} does not exist")

    # 8. SSH Agent
    section("🔑 SSH Agent")
    ssh_sock = os.environ.get("SSH_AUTH_SOCK", "")
    if ssh_sock:
        record_pass("SSH_AUTH_SOCK is set")
        if Path(ssh_sock).is_socket():
            record_pass("SSH socket is accessible")
        else:
            record_warn(f"SSH_AUTH_SOCK set but socket not accessible: {ssh_sock}")
    else:
        record_warn("SSH_AUTH_SOCK not set — git push over SSH will fail")

    # 9. Python Environment
    section("🐍 Python Environment")
    venv_val = os.environ.get("VIRTUAL_ENV", "")
    if venv_val:
        record_pass(f"Virtual environment active: {venv_val}")
    else:
        record_warn("No virtual environment active")

    py_check = subprocess.run(
        [python_cmd, "-c", "import lmer_cli"],
        capture_output=True,
        text=True,
        check=False,
    )
    if py_check.returncode == 0:
        record_pass("lmer_cli importable")
    else:
        record_warn("lmer_cli not importable")

    # 10. Declared Sources
    section("🔗 Declared Sources")
    work_root = Path(os.environ.get("LMER_WORK_REPO_PATH") or "/work")
    sources_yaml = work_root / "sources.yaml"
    plexus_manifest = work_root / "_lmer.yaml"

    env_in_effect = [v for v in _SOURCES_ENV_OVERRIDE_VARS if os.environ.get(v)]
    if env_in_effect:
        record_pass(
            f"env override tier in effect for: {', '.join(env_in_effect)} "
            f"(precedence: {_SOURCES_PRECEDENCE_RULE})"
        )

    present_names: list[str] = []
    if sources_yaml.is_file():
        present_names.append("sources.yaml")
    if plexus_manifest.exists() or plexus_manifest.is_symlink():
        present_names.append("_lmer.yaml")
    declared_files_present = " and ".join(present_names)

    supported_taskdef_schemas_csv = ""
    taskdef_decl_file = str(sources_yaml)

    if not declared_files_present:
        if not quiet:
            print(f"  - no sources.yaml at {sources_yaml} — silent legacy mode, checks skipped")
    else:
        doc = _probe_declared_sources(python_cmd, sources_yaml, emit_clone_urls=True)
        if doc is None:
            record_warn(
                f"{declared_files_present} present but the sources helper is unavailable "
                "or its output was unparseable — declared sources unchecked"
            )
            record_detail(f"tried: {python_cmd} -m lmer_cli.container.sources doctor --json --path {sources_yaml}")
        else:
            tiers = doc.get("tiers") if isinstance(doc.get("tiers"), dict) else {}
            if doc.get("present"):
                state = "declared"
            elif doc.get("warnings") or doc.get("errors"):
                state = "unread"
            else:
                state = "silent"

            supported_taskdef_schemas_csv = ",".join(
                str(s) for s in (doc.get("supported_taskdef_schemas") or [])
            )
            record_detail(f"supported taskdef schemas: {supported_taskdef_schemas_csv}")

            if state == "silent":
                if not quiet:
                    print(f"  - no sources.yaml at {sources_yaml} — silent legacy mode, checks skipped")
            elif state == "declared":
                if doc.get("ok") and doc.get("schema") is not None:
                    record_pass(f"sources.yaml valid (schema {doc.get('schema')})")
                manifest_keys = [str(k) for k, t in tiers.items() if t == "manifest"]
                if manifest_keys:
                    record_pass(
                        f"_lmer.yaml sources: tier in effect for: {', '.join(manifest_keys)} "
                        f"({plexus_manifest}) — precedence: {_SOURCES_PRECEDENCE_RULE}"
                    )
                legacy_keys = []
                for k, t in tiers.items():
                    if t != "legacy":
                        continue
                    override_var = f"LMER_{str(k).upper()}_REPO"
                    if override_var in _SOURCES_ENV_OVERRIDE_VARS and os.environ.get(override_var):
                        continue
                    legacy_keys.append(str(k))
                if legacy_keys:
                    record_warn(
                        f"legacy sources.yaml tier in effect for: {', '.join(legacy_keys)} "
                        f"({sources_yaml}) — precedence: {_SOURCES_PRECEDENCE_RULE}; "
                        "the standalone file retires when the tree migrates"
                    )

            for w in doc.get("warnings") or []:
                record_warn(str(w))
            for e in doc.get("errors") or []:
                record_warn(str(e))

            if state == "declared" and isinstance(doc.get("sources"), dict):
                for src_name, entry in doc["sources"].items():
                    if not isinstance(entry, dict):
                        continue
                    src_mode = str(entry.get("mode") or "")
                    src_anon = bool(entry.get("anonymous"))
                    src_ref = str(entry.get("ref") or "")
                    src_repo = str(entry.get("repo") or "")
                    src_clone_url = str(entry.get("clone_url") or "")
                    src_tier = str(tiers.get(src_name) or "unknown")
                    src_decl_file = str(plexus_manifest if src_tier == "manifest" else sources_yaml)
                    if src_name == "taskdef":
                        taskdef_decl_file = src_decl_file

                    if not src_clone_url:
                        record_detail(
                            f"{src_name}: clone URL not derived — reachability not checked (tier: {src_tier})"
                        )
                        continue

                    ls_out = _ls_remote_source(src_repo, src_clone_url, src_mode)
                    if ls_out is not None:
                        record_pass(f"{src_name} source reachable: {src_repo} (tier: {src_tier}, mode: {src_mode})")
                        if src_ref:
                            ref_present = False
                            for line in ls_out.splitlines():
                                parts = line.split("\t", 1)
                                if len(parts) != 2:
                                    continue
                                ls_sha, ls_ref = parts
                                if (
                                    ls_ref == f"refs/heads/{src_ref}"
                                    or ls_ref == f"refs/tags/{src_ref}"
                                    or ls_ref == src_ref
                                    or ls_sha == src_ref
                                ):
                                    ref_present = True
                                    break
                            if ref_present:
                                record_pass(f"{src_name} ref '{src_ref}' present on remote (tier: {src_tier})")
                            else:
                                record_warn(
                                    f"{src_name} ref '{src_ref}' not found on {src_repo} "
                                    f"(tier: {src_tier}) — fix sources.taskdef.ref in {src_decl_file} or push the ref"
                                )
                    else:
                        remedy = "check host reachability and that the work-repo credential grants read access"
                        if src_mode == "anonymous-other-port":
                            remedy = (
                                "the declaration names a different port than the work repo, so the work-repo "
                                "credential was withheld — the repo must be publicly readable on that port, or use the env var override"
                            )
                        elif src_anon:
                            remedy = (
                                "anonymous derivation (credential-less work-repo URL) — the repo must be "
                                "publicly readable, or use the env var override"
                            )
                        record_warn(
                            f"{src_name} source unreachable: {src_repo} (tier: {src_tier}, mode: {src_mode}) "
                            f"— git ls-remote failed; {remedy}"
                        )

    # Taskdef schema
    taskdef_clone_dir = Path(os.environ.get("LMER_DOCTOR_TASKDEF_DIR") or "/taskdef")
    taskdef_manifest = taskdef_clone_dir / "taskdef.yaml"
    if not taskdef_clone_dir.is_dir():
        if not quiet:
            print(f"  - no taskdef clone at {taskdef_clone_dir} — taskdef schema check skipped")
    elif not taskdef_manifest.is_file():
        record_pass("taskdef clone has no root taskdef.yaml — schema 1 (grandfather clause)")
    else:
        if not supported_taskdef_schemas_csv:
            re_doc = _probe_declared_sources(python_cmd, sources_yaml, emit_clone_urls=False)
            if re_doc is not None:
                supported_taskdef_schemas_csv = ",".join(
                    str(s) for s in (re_doc.get("supported_taskdef_schemas") or [])
                )

        taskdef_schema = _probe_taskdef_schema(python_cmd, taskdef_manifest)
        if not taskdef_schema:
            record_warn(f"{taskdef_manifest} present but python3 unavailable — taskdef schema not verified")
        elif taskdef_schema == "NOYAML":
            record_warn(f"{taskdef_manifest} present but PyYAML unavailable — taskdef schema not verified")
        elif taskdef_schema == "UNPARSEABLE":
            record_warn(
                f"{taskdef_manifest} is not readable/parseable YAML — the taskdef renderer will refuse it; fix or remove the manifest"
            )
        elif taskdef_schema == "INVALID":
            record_warn(
                f"{taskdef_manifest} must declare an integer `schema:` (a YAML bool like `schema: true` does not count) "
                f"— the renderer will refuse it; declare one of: {supported_taskdef_schemas_csv or 'unknown'}"
            )
        else:
            supported_set = {s for s in supported_taskdef_schemas_csv.split(",") if s}
            if not supported_set:
                record_warn(
                    f"taskdef declares schema {taskdef_schema} but the sources helper is unavailable "
                    "— supported set unknown, schema not verified"
                )
            elif taskdef_schema in supported_set:
                record_pass(
                    f"taskdef schema {taskdef_schema} supported by this renderer "
                    f"(supports: {supported_taskdef_schemas_csv})"
                )
            else:
                record_warn(
                    f"taskdef declares schema {taskdef_schema} but this renderer supports only: "
                    f"{supported_taskdef_schemas_csv} — upgrade the container image, or pin sources.taskdef.ref "
                    f"(in {taskdef_decl_file}) to a ref using a supported schema"
                )

    # Summary
    print("")
    print("============================================================")
    print("🎯 Summary")
    print("============================================================")
    total = passes + warnings + errors
    print(f"  ✓ Passed:   {passes}")
    print(f"  ⚠️  Warnings: {warnings}")
    print(f"  ✗ Errors:   {errors}")
    print(f"  Total:      {total} checks")
    print("")

    if errors > 0:
        print(f"❌ {errors} error(s) found — environment is NOT healthy")
        return 1
    if warnings > 0:
        print(f"✅ Healthy (with {warnings} warning(s))")
        return 0
    print("✅ All checks passed — environment is fully operational")
    return 0
