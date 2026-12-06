"""Namespace generated Compose artifacts without changing SEED core.

Network address remapping is handled by the public Docker compiler option;
this adapter only namespaces container names and derived image tags.
"""
from pathlib import Path
import re


def namespace_compose(output, project):
    import yaml

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("invalid Compose project")
    output = Path(output)
    path = output / "docker-compose.yml"
    compose = yaml.safe_load(path.read_text())
    services = compose["services"]
    # Include the unique output name to avoid later builds moving an earlier
    # candidate's tags. Compose still uses the requested stable project name.
    tag = output.name.lower()
    tag = re.sub(r"[^a-z0-9_.-]", "-", tag)[:100]
    image_map = {
        value["image"]: f"{project}-{key}:{tag}"
        for key, value in services.items() if "build" in value and "image" in value
    }
    for key, value in services.items():
        if "build" in value:
            value["image"] = image_map.get(value.get("image"), f"{project}-{key}:{tag}")
        if "container_name" in value:
            previous = value["container_name"]
            current = project + "-" + previous
            value["container_name"] = current
            env = value.get("environment", {})
            if isinstance(env, dict):
                if env.get("CONTAINER_NAME") == previous:
                    env["CONTAINER_NAME"] = current
            else:
                value["environment"] = [
                    "CONTAINER_NAME=" + current if item == "CONTAINER_NAME=" + previous else item
                    for item in env
                ]
    # SEED's dummy images are referenced by FROM as well as Compose image.
    for dockerfile in output.glob("*/Dockerfile"):
        content = dockerfile.read_text()
        lines = content.splitlines(keepends=True)
        for index, line in enumerate(lines):
            if line.startswith("FROM "):
                words = line.split()
                if len(words) == 2 and words[1] in image_map:
                    lines[index] = "FROM " + image_map[words[1]] + "\n"
        dockerfile.write_text("".join(lines))
    path.write_text(yaml.safe_dump(compose, sort_keys=False))
    return {"project": project, "self_managed_network": True,
            "dummy_network_pool": "10.128.0.0/9", "image_tag": tag}
