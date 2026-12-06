"""Invoke the upstream lifecycle runner with this example's isolated project."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


@contextmanager
def national_manifest(args, output, artifacts):
    """Materialize runner inputs without changing manifest-relative script paths.

    The runner confines clean paths to the manifest's parent. Put the temporary
    manifest beside the selected output, and rebase every example-relative path
    before handing it to the unmodified upstream runner.
    """
    import yaml

    manifest = yaml.safe_load((ROOT / "example.yaml").read_text())
    manifest["script"] = str(ROOT / manifest["script"])
    compile_cfg = manifest["compile"]
    compile_cfg["output"] = str(output)
    compile_cfg["clean"] = [str(output)]
    compile_cfg["expected"] = [str(output / Path(p).name) for p in compile_cfg["expected"]]
    plan_index = compile_cfg["args"].index("--national-transport-plan") + 1
    compile_cfg["args"][plan_index] = str(args.national_transport_plan.resolve())
    compile_cfg["args"].extend([
        "--scion-binaries", str(args.scion_binaries.resolve()),
        "--scion-netcat", str(args.scion_netcat.resolve()),
    ])
    compose = str(output / "docker-compose.yml")
    manifest["runtime"]["compose"] = compose
    for test in manifest["test_programs"]:
        test["script"] = str(ROOT / test["script"])
        test["args"] = [
            "--compose", compose, "--project", args.project,
            "--report", str(artifacts / (Path(test["script"]).stem + ".json")),
        ] + test.get("args", [])
    unit = {"name": "Unit and compile checks", "script": str(ROOT / "test_unit.py"),
            "args": ["--seed-root", str(args.seed_root.resolve())] if args.seed_root else [],
            "timeout": 600}
    manifest["test_programs"].insert(0, unit)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", prefix=".national-lifecycle-", suffix=".yaml",
        dir=output.parent, delete=False,
    ) as stream:
        path = Path(stream.name)
        try:
            yaml.safe_dump(manifest, stream, sort_keys=False)
            stream.close()
            yield path
        finally:
            path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["all", "compile", "build", "up", "probe", "test", "down"]
    )
    parser.add_argument("--seed-root", type=Path)
    parser.add_argument("--project", default="seed-multimodal-ci")
    parser.add_argument("--artifact-dir", type=Path, default=ROOT / "artifacts/lifecycle")
    parser.add_argument("--national-transport-plan", type=Path,
                        help="Transport plan for the canonical 40-city, five-modality example")
    parser.add_argument("--scion-binaries", type=Path)
    parser.add_argument("--scion-netcat", type=Path)
    parser.add_argument("--output", type=Path,
                        help="National output directory (default: output-national-platform)")
    parser.add_argument("--baseline", action="store_true",
                        help="Run the static 40-city GeoNet compatibility baseline instead")
    parser.add_argument(
        "--faults", action="store_true",
        help="Explicitly run the disruptive elastic-routing acceptance after national up",
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("project must be a lowercase Compose project name")
    national = not args.baseline
    if national and args.national_transport_plan is None:
        args.national_transport_plan = ROOT / "data/national_transport_plan.json"
    if national and (not args.scion_binaries or not args.scion_netcat):
        parser.error("national five-modality mode requires --scion-binaries and --scion-netcat")
    if args.faults and args.command not in ("up", "test"):
        parser.error("--faults must run after up or during a separate test stage, never all/down")
    if args.baseline and (args.national_transport_plan or args.scion_binaries or args.scion_netcat or args.output or args.faults):
        parser.error("national transport options cannot be combined with --baseline")
    artifacts = args.artifact_dir.resolve()
    selected_manifest = ROOT / ("example.yaml" if national else "example-baseline.yaml")
    output_default = ROOT / ("output-national-platform" if national else "output-national")
    selected = args.output or output_default
    # Check before resolving: resolution otherwise hides symlinked output paths.
    if selected.is_symlink() or any(p.is_symlink() for p in selected.absolute().parents):
        parser.error("refusing to operate on a symlinked output path")
    output = selected.resolve()
    protected = [ROOT.resolve(), artifacts]
    if national:
        protected.extend(p.resolve() for p in (
            args.national_transport_plan, args.scion_binaries, args.scion_netcat
        ))
    if any(output == p or output in p.parents for p in protected):
        parser.error("output must not contain example sources, tools, inputs, or artifacts")
    if national and args.command in ("all", "compile") and output.exists():
        try:
            snapshot = json.loads((output / "resolved_topology.json").read_text())
            deployment = snapshot.get("national_deployment", {})
            recognized = (
                snapshot.get("profile") == "national"
                and len(snapshot.get("gateway_configurations", {})) == 40
                and len(deployment.get("transport_links", [])) == 130
            )
        except (OSError, ValueError, AttributeError, TypeError):
            recognized = False
        if not recognized:
            parser.error("refusing to clean or compile into an unrecognized national five-modality output directory")
    elif not national and args.command == "all" and output.exists():
        parser.error("refusing to clean an existing baseline output; choose another output or remove it manually")
    env = dict(os.environ)
    if args.seed_root:
        env["PYTHONPATH"] = str(args.seed_root.resolve())
    env["COMPOSE_PROJECT_NAME"] = args.project
    if national:
        env["MULTIMODAL_TEST_CONTROLLER"] = "0"
    else:
        env["MULTIMODAL_TEST_CONTROLLER"] = "0"
    env.setdefault("DOCKER_BUILDKIT", "1")
    if args.command in ("all", "compile", "up"):
        inspect = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{json .}}"],
            text=True, capture_output=True, check=True,
        )
        for line in inspect.stdout.splitlines():
            container = json.loads(line)
            labels = dict(item.split("=", 1) for item in container.get("Labels", "").split(",")
                          if "=" in item)
            if (container["Names"].startswith("as420000")
                    and labels.get("com.docker.compose.project") != args.project):
                parser.error("another city-AS Compose project has containers; finish its lifecycle first")

    def invoke(manifest):
        command = [sys.executable, "-m", "seedemu.testing.cli", args.command,
                   str(manifest), "--artifact-dir", str(artifacts)]
        return subprocess.run(command, env=env, cwd=ROOT, check=False).returncode

    if national:
        with national_manifest(args, output, artifacts) as manifest:
            result = invoke(manifest)
        if args.faults and args.command == "test":
            resilience = ROOT / "test_resilience.py"
            report = artifacts / "test_resilience.json"
            command = [sys.executable, str(resilience), "--faults", "--compose",
                       str(output / "docker-compose.yml"), "--project", args.project,
                       "--report", str(report)]
            return subprocess.run(command, env=env, cwd=ROOT, check=False).returncode
        return result
    return invoke(selected_manifest)


if __name__ == "__main__":
    raise SystemExit(main())
