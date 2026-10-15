"""Prepare the pinned open-source LEAN runtime in a private cache (Ubuntu/WSL)."""

import argparse
import json
import os
import subprocess
from pathlib import Path

COMMIT = "154e50720c430c14c83669d2ba7f9b715f0e76d2"
SDK = "10.0.402"


def run(args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cache", type=Path, default=Path.home() / ".cache/dsc-engine-spike")
    args = p.parse_args()
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    lean, sdk, icu = cache / "Lean", cache / "dotnet", cache / "icu"
    if not (lean / ".git").exists():
        run(["git", "init", lean])
        run(
            [
                "git",
                "-C",
                lean,
                "remote",
                "add",
                "origin",
                "https://github.com/QuantConnect/Lean.git",
            ]
        )
        run(["git", "-C", lean, "fetch", "--depth", "1", "origin", COMMIT])
        run(["git", "-C", lean, "checkout", "--detach", "FETCH_HEAD"])
    actual = subprocess.check_output(
        ["git", "-C", str(lean), "rev-parse", "HEAD"], text=True
    ).strip()
    if actual != COMMIT:
        raise RuntimeError(
            f"Refusing to alter existing checkout at {lean}: expected {COMMIT}, got {actual}"
        )
    changes = subprocess.check_output(
        ["git", "-C", str(lean), "status", "--porcelain", "--untracked-files=no"], text=True
    )
    if changes:
        raise RuntimeError("LEAN checkout has tracked modifications; use a separate clean cache")
    if not (sdk / "sdk" / SDK).exists():
        installer = cache / "dotnet-install.sh"
        run(["curl", "-fsSL", "https://dot.net/v1/dotnet-install.sh", "-o", installer])
        run(["bash", installer, "--version", SDK, "--install-dir", sdk, "--no-path"])
    # Ubuntu runtime dependency, extracted privately; no sudo or global package installation.
    icu_lib = icu / "usr/lib/x86_64-linux-gnu"
    if not list(icu_lib.glob("libicuuc.so.*")):
        run(["apt-get", "download", "libicu78=78.2-2ubuntu1"], cwd=cache)
        packages = list(cache.glob("libicu78_78.2-2ubuntu1_amd64.deb"))
        if len(packages) != 1:
            raise RuntimeError(
                "Expected pinned Ubuntu 26.04 ICU package; see README for other systems"
            )
        run(["dpkg-deb", "-x", packages[0], icu])
    sdk_pin = {"sdk": {"version": SDK, "rollForward": "disable"}}
    pin_path = cache / "global.json"
    if pin_path.exists() and json.loads(pin_path.read_text()) != sdk_pin:
        raise RuntimeError("Existing private SDK pin differs; use a separate cache")
    pin_path.write_text(json.dumps(sdk_pin) + "\n")
    env = os.environ.copy()
    env.update(
        LD_LIBRARY_PATH=str(icu_lib),
        DOTNET_CLI_TELEMETRY_OPTOUT="1",
        DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1",
    )
    build = lean / "Launcher/bin/Release"
    with (cache / "lean-build.log").open("w") as log:
        run(
            [
                sdk / "dotnet",
                "build",
                lean / "Launcher/QuantConnect.Lean.Launcher.csproj",
                "--configuration",
                "Release",
                "--nologo",
                "--verbosity",
                "quiet",
            ],
            env=env,
            cwd=lean,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    bridge = Path(__file__).parent / "lean_bridge/Probe.csproj"
    run(
        [
            sdk / "dotnet",
            "build",
            bridge.resolve(),
            f"-p:LeanBuild={build}",
            "--configuration",
            "Release",
            "--nologo",
            "--verbosity",
            "quiet",
        ],
        env=env,
        cwd=bridge.parent,
    )
    # The engine's native files are the source of calendar/symbol-property defaults,
    # not bundled/purchased market data.
    print(f"Ready: LEAN {COMMIT}, SDK {SDK}, cache {cache}")


if __name__ == "__main__":
    main()
